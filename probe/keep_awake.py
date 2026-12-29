"""在真的 Windows 上核对：任务在跑时系统里确实登记了“先别睡”，做完以后确实放开了。
用 powercfg /requests 看（要管理员权限，构建机有）。--strict：对不上就失败。"""
import subprocess
import sys
import threading
import time
import types

sys.path.insert(0, "CompanyAgent")
from agent import power


def requests():
    r = subprocess.run(["powercfg", "/requests"], capture_output=True)
    for enc in ("utf-8", "oem", "mbcs"):
        try:
            return r.stdout.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return r.stdout.decode("utf-8", "replace")


def mine(text):
    return "python" in text.lower()


state = {"status": "running", "alive": True}
store = types.SimpleNamespace(one=lambda sql, a=(): {"x": 1} if state["status"] == "running" else None, q=lambda sql, a=(): [])
cfg = types.SimpleNamespace(get=lambda *path, default=None: True if path == ("power", "keep_awake") else default)
rt = types.SimpleNamespace(cv=threading.Condition(), lives={"s": types.SimpleNamespace(alive=True)}, store=store, cfg=cfg,
                           closing=False, kb=None)

print("后端：", type(power.backend()).__name__)
before = requests()
print("---- 开始之前 ----\n" + before)
keeper = power.KeepAwake(rt, tick=0.5)
keeper.start()
time.sleep(3)
during = requests()
print("---- 任务在跑 ----\n" + during)
state["status"] = "waiting_approval"
time.sleep(3)
waiting = requests()
print("---- 等人批准 ----\n" + waiting)
state["status"] = "running"
time.sleep(3)
again = requests()
state["status"] = "done"
rt.lives["s"].alive = False
time.sleep(3)
after = requests()
print("---- 做完以后 ----\n" + after)
keeper.stop.set()
keeper.join(5)

result = {"开始之前没有登记": not mine(before), "任务在跑时登记了": mine(during), "等人批准时放开了": not mine(waiting),
          "接着跑又登记了": mine(again), "做完以后放开了": not mine(after), "线程退出了": not keeper.is_alive()}
for k, v in result.items():
    print("%s：%s" % (k, "是" if v else "不是"))
ok = all(result.values())
print("全部符合预期" if ok else "有对不上的")
sys.exit(0 if ok or "--strict" not in sys.argv else 1)
