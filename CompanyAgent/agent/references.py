"""工作区文件引用。列出元数据，提交时再检查路径，不在这里读取文件内容。"""
from collections import deque
import json
import os
import re
import stat
import unicodedata

from . import policy

MAX_SUGGESTIONS = 12
MAX_ENTRIES = 12000
MAX_DIRECTORIES = 500


def _key(text):
    return unicodedata.normalize("NFC", text).casefold()


def _visible(name):
    return (name and not name.startswith((".", "~$")) and name == name.strip()
            and not any(c in name for c in "\0\r\n\\") and name.casefold() not in policy.SECRET_NAMES)


def _regular(info):
    # Windows junction 和隐藏、系统文件也不进入候选列表。
    attributes = getattr(info, "st_file_attributes", 0)
    return (not attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM)
            and (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)))


def _registered_root(root):
    # lstat 只检查末级。上级目录被换成链接时，末级依然可能是普通目录。
    saved = os.path.abspath(root)
    if os.path.normcase(os.path.realpath(saved)) != os.path.normcase(saved):
        raise policy.PathError("工作区位置已更改，请重新选择。")
    return saved


def attached_path(ctx, path):
    """本轮附带的文件始终从登记的工作区重新解析，不能在审批或排队后换成同名资料库文件。"""
    ws = getattr(ctx, "ws", None)
    if not isinstance(ws, dict) or not ws.get("path"):
        return None
    root = _registered_root(ws["path"])
    files = getattr(ctx, "read_scope", ())
    if not files and getattr(ctx, "sid", None):
        row = ctx.store.one("SELECT json_extract(payload,'$.files') AS files FROM events "
                            "WHERE session_id=? AND type='user_message' ORDER BY seq DESC LIMIT 1", (ctx.sid,))
        if row and row["files"]:
            files = json.loads(row["files"])
    if not files:
        return None
    raw = path.strip().replace("\\", "/")
    try:
        rel = os.path.relpath(raw, root) if os.path.isabs(raw) else os.path.normpath(raw)
    except ValueError:  # Windows 跨盘，仍交给通常的外部路径批准流程
        return None
    rel = rel.replace("\\", "/")
    key = _key(rel)
    if any(isinstance(name, str) and _key(name) == key for name in files):
        # 规范化只用于判断是否需要复查，按工具实际请求的路径解析，不合并大小写敏感卷上的同名文件。
        home = getattr(getattr(ctx, "cfg", None), "home", None)
        return Workspace(root, home).resolve(rel)
    return None


class Workspace:
    def __init__(self, root, home=None):
        # 存储的是用户选择时的真实位置。目录被移走并换成链接时，不能跟到新目标。
        try:
            info = os.lstat(root)
        except (OSError, ValueError):
            raise policy.PathError("工作区已不可用，请重新选择。") from None
        if not stat.S_ISDIR(info.st_mode) or not _regular(info):
            raise policy.PathError("工作区位置已更改，请重新选择。")
        self.root = _registered_root(root)
        self.protected = set(policy.secret_roots())
        if home:
            home = os.path.realpath(home)
            relative = policy._parts_under(self.root, home)
            if relative is not None and relative[:1] != ["files"]:
                raise policy.PathError("不能引用程序数据目录。")
            self.protected.add(os.path.normcase(home))
        if policy.is_secret(self.root) or policy.INTERNAL_DIR in self.root.replace("\\", "/").casefold().split("/"):
            raise policy.PathError("不能引用这个目录。")

    def resolve(self, rel, *, folder=False):
        if folder and rel in ("", "."):
            return self.root
        raw = rel.replace("\\", "/")
        if folder:
            raw = raw.removesuffix("/")
        if not raw or raw.startswith("/") or re.match(r"^[a-zA-Z]:", raw):
            raise policy.PathError("请指定当前工作区内的相对路径。")
        if policy.WINDOWS:
            policy.check_windows_path(raw)
        current = self.root
        for part in raw.split("/"):
            if not _visible(part):
                raise policy.PathError("请选择工作区里的普通文件或文件夹。")
            current = os.path.join(current, part)
            try:
                info = os.lstat(current)
            except (OSError, ValueError):
                raise policy.PathError("工作区中找不到「%s」，请重新选择。" % rel) from None
            if not _regular(info) or os.path.normcase(current) in self.protected:
                raise policy.PathError("不能引用链接、隐藏文件或受保护的位置。")
        if folder != stat.S_ISDIR(info.st_mode):
            raise policy.PathError("请重新选择文件夹。" if folder else "请选择文件，不能直接引用文件夹。")
        if os.path.normcase(policy.resolve(self.root, raw)) != os.path.normcase(current):
            raise policy.PathError("文件位置有变化，请重新选择。")
        return current

    def suggest(self, rel, query):
        """空查询只浏览一层。键入后按文件名递归搜索，显式报告搜索或返回数量受限。"""
        start = self.resolve(rel, folder=True)
        needle = _key(query)
        pending = deque([start])
        matches = []
        visited = scanned = 0
        partial = False
        while pending and visited < MAX_DIRECTORIES and scanned < MAX_ENTRIES:
            directory = pending.popleft()
            visited += 1
            children = []
            try:
                if directory != start:
                    self.resolve(os.path.relpath(directory, self.root), folder=True)
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if scanned >= MAX_ENTRIES:
                            partial = True
                            break
                        scanned += 1
                        name = entry.name
                        if not _visible(name) or os.path.normcase(entry.path) in self.protected:
                            continue
                        key = _key(name)
                        try:
                            if needle not in key and not entry.is_dir(follow_symlinks=False):
                                continue
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            partial = True
                            continue
                        if not _regular(info):
                            continue
                        is_dir = stat.S_ISDIR(info.st_mode)
                        if needle and is_dir:
                            children.append(entry.path)
                        if needle not in key:
                            continue
                        path = os.path.relpath(entry.path, self.root).replace("\\", "/")
                        score = (key != needle, not key.startswith(needle), path.count("/"), key, path)
                        matches.append((score, dict(path=path, name=name, dir=is_dir, modified=info.st_mtime,
                                                    size=None if is_dir else info.st_size)))
            except (OSError, policy.PathError):
                if directory == start:
                    raise policy.PathError("这个文件夹无法访问，请重新选择。") from None
                partial = True
            pending.extend(sorted(children))
        incomplete = bool(pending) or partial
        # 目录特别大时，用户输入的完整文件名可能排在枚举上限之后。
        # 只复查指定目录中的这一个普通文件，仍用提交时的路径校验，不扩大遍历范围。
        if incomplete and _visible(query) and "/" not in query:
            prefix = os.path.relpath(start, self.root).replace("\\", "/")
            path = query if prefix == "." else prefix + "/" + query
            target = _key(path)
            if not any(_key(item["path"]) == target for _, item in matches):
                try:
                    info = os.lstat(self.resolve(path))
                except (OSError, policy.PathError):
                    pass
                else:
                    if _regular(info) and stat.S_ISREG(info.st_mode):
                        score = (False, False, path.count("/"), needle, path)
                        matches.append((score, dict(path=path, name=query, dir=False,
                                                    modified=info.st_mtime, size=info.st_size)))
        items = [row for _, row in sorted(matches)[:MAX_SUGGESTIONS]]
        return dict(path=policy.relpath(self.root, start), items=items, incomplete=incomplete,
                    truncated=incomplete or len(matches) > len(items))
