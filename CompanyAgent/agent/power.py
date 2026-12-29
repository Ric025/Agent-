"""任务在跑的时候，不让电脑自己睡着（版本 39）。

长任务跑到一半，人走开了，电脑到点自动睡眠，任务就断在那里——回来看到的是"模型不可用，点继续"。
这里只做一件事：有任务正在做（或者资料库正在整理）的时候，告诉系统"先别自动睡"；做完了就放开。

- Windows：SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)。这个状态跟着调用它的线程走，
  所以专门留一个线程管它，开和关都在这个线程里做。只拦"闲置自动睡眠"，屏幕照常可以关。
- macOS：开一个 caffeinate -i 子进程，绑在本程序的进程号上，本程序退了它也退。
- 其他系统：什么都不做。

拦不住的：合上笔记本盖子、手动点睡眠、电池快没电。这些醒来以后由模型重连接着做（agent/persistent.py）。
等人批准、等人回答的时候不算在忙：卡片没人点，不能让电脑整夜开着。
设置里 power.keep_awake 可以关掉。只用标准库。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def enabled(cfg):
    try:
        return cfg.get("power", "keep_awake", default=True) is not False
    except Exception:
        return True


def working(rt):
    """有任务正在做（不含等人的），或者资料库正在整理。查不出来按没有算（不该因为查错了让电脑一直醒着）。"""
    try:
        with rt.cv:
            alive = [sid for sid, lv in rt.lives.items() if lv.alive]
        if alive:
            marks = ",".join("?" for _ in alive)
            if rt.store.one("SELECT 1 FROM sessions WHERE status='running' AND id IN (%s) LIMIT 1" % marks, tuple(alive)):
                return True
        kb = getattr(rt, "kb", None)
        if kb is not None and any(kb.indexer.progress(l["id"])["active"] for l in rt.store.q("SELECT id FROM kb_libraries")):
            return True
    except Exception:
        return False
    return False


class _Windows:
    def hold(self):
        import ctypes
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))

    def release(self):
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)


class _Mac:
    def __init__(self):
        self.proc = None

    def hold(self):
        if self.proc is not None and self.proc.poll() is None:
            return True
        self.proc = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True

    def release(self):
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(3)
            except Exception:
                proc.kill()


def backend():
    if sys.platform == "win32":
        return _Windows()
    if sys.platform == "darwin" and os.path.exists("/usr/bin/caffeinate"):
        return _Mac()
    return None


class KeepAwake(threading.Thread):
    """每隔 tick 秒看一眼：在忙就拦着自动睡眠，不忙就放开。开和关都在这一个线程里做。"""

    def __init__(self, rt, tick=15.0, impl=None):
        super().__init__(daemon=True, name="keep-awake")
        self.rt, self.tick = rt, tick
        self.impl = backend() if impl is None else impl
        self.stop = threading.Event()
        self.on = False

    def step(self):
        want = bool(self.impl) and enabled(self.rt.cfg) and not getattr(self.rt, "closing", False) and working(self.rt)
        if want == self.on:
            return self.on
        try:
            if want:
                self.on = bool(self.impl.hold())
            else:
                self.impl.release()
                self.on = False
        except Exception:
            self.on = False             # 拦不成不影响任务本身
        return self.on

    def run(self):
        if not self.impl:
            return
        try:
            while not self.stop.wait(self.tick):
                self.step()
        finally:
            if self.on:
                try:
                    self.impl.release()
                except Exception:
                    pass
                self.on = False
