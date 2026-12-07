"""配对码：聊天软件里不认识的人来找这个助手时，先给他一个一次性的码，由电脑前的主人在"设置 → 多端"里输入这个码批准。

照 Hermes 的 gateway/pairing.py（它参照 OWASP 和 NIST SP 800-63-4）：码 8 位，取自 32 个不易看错的字符（没有 0/O、1/I），用 secrets 生成；
1 小时过期；每个平台最多 3 个等着批准的；同一个人 10 分钟只给一次；连着输错 5 次锁 1 小时。
数据在 <数据目录>/gateway/pairing.json（权限 0600）。码不写日志。"""
from __future__ import annotations
import json, os, secrets, threading, time

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8
CODE_TTL = 3600
RATE_LIMIT = 600
LOCKOUT = 3600
MAX_PENDING = 3
MAX_FAILED = 5


class PairingError(Exception):
    """批准不了：码不对、过期了、输错太多次被锁了。文字给界面看。"""


class Pairing:
    def __init__(self, home, clock=time.time):
        self.path = os.path.join(home, "gateway", "pairing.json")
        self.clock = clock
        self.lock = threading.Lock()

    # ---- 存取 ----
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                v = json.load(f)
            v = v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            v = {}
        v.setdefault("pending", [])       # [{platform, code, user_id, user_name, chat_id, ts}]
        v.setdefault("approved", [])      # [{platform, user_id, user_name, ts}]
        v.setdefault("asked", {})         # "平台:用户" → 上次要码的时间
        v.setdefault("failed", {})        # 平台 → {n, until}
        return v

    def _save(self, v):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(v, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _prune(self, v):
        t = self.clock()
        v["pending"] = [p for p in v["pending"] if t - p.get("ts", 0) < CODE_TTL]
        v["asked"] = {k: ts for k, ts in v["asked"].items() if t - ts < RATE_LIMIT}

    # ---- 查 ----
    def is_approved(self, platform, user_id):
        with self.lock:
            v = self._load()
        return any(a["platform"] == platform and str(a["user_id"]) == str(user_id) for a in v["approved"])

    def listing(self):
        """给界面：等着批准的（不带码——码只在对方的聊天窗口里）和已经批准的。"""
        with self.lock:
            v = self._load()
            self._prune(v)
        return {"pending": [{"platform": p["platform"], "user_id": str(p["user_id"]), "user_name": p.get("user_name") or "",
                             "ts": p.get("ts"), "expires": p.get("ts", 0) + CODE_TTL} for p in v["pending"]],
                "approved": [{"platform": a["platform"], "user_id": str(a["user_id"]), "user_name": a.get("user_name") or "",
                              "ts": a.get("ts")} for a in v["approved"]]}

    # ---- 要码 ----
    def request(self, platform, user_id, user_name="", chat_id=None):
        """不认识的人来了：给一个码。返回 (码, None)；这时给不了返回 (None, 原因)：
        recent（10 分钟内给过了，不重复给）| full（这个平台等着批准的已经有 3 个）。"""
        key = "%s:%s" % (platform, user_id)
        with self.lock:
            v = self._load()
            self._prune(v)
            if key in v["asked"]:
                return None, "recent"
            if sum(1 for p in v["pending"] if p["platform"] == platform) >= MAX_PENDING:
                return None, "full"
            code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
            v["pending"] = [p for p in v["pending"] if not (p["platform"] == platform and str(p["user_id"]) == str(user_id))]
            v["pending"].append({"platform": platform, "code": code, "user_id": str(user_id), "user_name": user_name or "",
                                 "chat_id": None if chat_id is None else str(chat_id), "ts": self.clock()})
            v["asked"][key] = self.clock()
            self._save(v)
        return code, None

    # ---- 批准、取消 ----
    def approve(self, platform, code):
        """主人输入对方拿到的码。对了：记成已批准，返回那个人 {platform, user_id, user_name, chat_id}；不对抛 PairingError。"""
        code = "".join(ch for ch in str(code or "").upper() if not ch.isspace())
        with self.lock:
            v = self._load()
            self._prune(v)
            t = self.clock()
            f = v["failed"].get(platform) or {}
            if f.get("until", 0) > t:
                raise PairingError("输错太多次了，%d 分钟以后再试。" % max(1, int((f["until"] - t) / 60 + 0.99)))
            hit = next((p for p in v["pending"] if p["platform"] == platform and secrets.compare_digest(p["code"], code)), None)
            if hit is None:
                n = int(f.get("n") or 0) + 1
                v["failed"][platform] = {"n": 0, "until": t + LOCKOUT} if n >= MAX_FAILED else {"n": n, "until": 0}
                self._save(v)
                if n >= MAX_FAILED:
                    raise PairingError("输错 %d 次了，先锁 1 小时。" % MAX_FAILED)
                raise PairingError("这个码不对，或者已经过期（码 1 小时内有效）。让对方再发一句话，会拿到新的码。")
            v["pending"] = [p for p in v["pending"] if p is not hit]
            v["approved"] = [a for a in v["approved"] if not (a["platform"] == platform and str(a["user_id"]) == str(hit["user_id"]))]
            v["approved"].append({"platform": platform, "user_id": str(hit["user_id"]), "user_name": hit.get("user_name") or "", "ts": t})
            v["failed"].pop(platform, None)
            self._save(v)
        return {"platform": platform, "user_id": str(hit["user_id"]), "user_name": hit.get("user_name") or "", "chat_id": hit.get("chat_id")}

    def revoke(self, platform, user_id):
        with self.lock:
            v = self._load()
            n = len(v["approved"])
            v["approved"] = [a for a in v["approved"] if not (a["platform"] == platform and str(a["user_id"]) == str(user_id))]
            if len(v["approved"]) != n:
                self._save(v)
                return True
        return False
