"""单次推理的停止信号。每条连接只属于这次调用，不用端点地址或线程名去找连接。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import errno
import os
import signal
import socket
import subprocess
import threading
import time
import weakref

from .llm import Cancelled

_owner = ContextVar("tool_owner", default=None)
_deadline = ContextVar("tool_deadline", default=None)


def _expired():
    at = _deadline.get()
    return at is not None and time.monotonic() >= at


def invoke(handler, ctx, args, *, tool=None):
    """两内核共用。让解析器在文档页、表格行或外部转换命令的边界检查本次停止。"""
    from .tools import ToolError
    seconds = getattr(tool, "timeout", None)
    if seconds is not None:
        settings = ctx.cfg.get("tools", "timeouts", default={})
        value = settings.get(tool.name) if isinstance(settings, dict) else None
        if type(value) in (float, int) and 0 < value <= 86400:
            seconds = value
    token = _owner.set(ctx)
    deadline = _deadline.set(time.monotonic() + seconds if seconds else None)
    try:
        checkpoint()
        result = handler(ctx, **args)
        if tool is not None:
            from .toolflow import check_output
            check_output(tool, result)
        # 不启动孤儿线程。阻塞解析器返回后，过期内容也不能计作已核对。
        if _expired():
            raise Cancelled()
        return result
    except Cancelled:
        if _expired():
            raise ToolError("工具 %s 执行超时（%g 秒）。请缩小本次范围并核对未读部分。" % (tool.name, seconds),
                            code="timeout") from None
        raise ToolError("本次操作已中断。", code="cancelled") from None
    finally:
        _deadline.reset(deadline)
        _owner.reset(token)


def checkpoint():
    ctx = _owner.get()
    if ctx is not None and stopped(ctx):
        raise Cancelled()


@contextmanager
def interruptible_lock(lock):
    """允许排队等 OCR / 渲染的工具离开，正在使用共享引擎的任务自行释放锁。"""
    checkpoint()
    while not lock.acquire(timeout=.1):
        checkpoint()
    try:
        checkpoint()
        yield
    finally:
        lock.release()


def stopped(ctx):
    """工具和钩子看所属主任务。子会话没有单独的控制线程，也不能停止同一端点上的别的任务。"""
    rt = getattr(ctx, "rt", None)
    if getattr(rt, "closing", False) or (ctx is _owner.get() and _expired()):
        return True
    runner = getattr(ctx, "runner", None)
    sid = getattr(runner, "ctl", None) or getattr(ctx, "sid", None)
    lv = getattr(rt, "lives", {}).get(sid)
    return bool(lv and (lv.cancel or lv.pause))


@contextmanager
def tool_request(ctx):
    """仅覆盖一次连接器请求。注册和停止互斥，工具回收自己的资源。"""
    runner = getattr(ctx, "runner", None)
    if not hasattr(runner, "live"):
        yield None
        return
    event = ModelCancel()
    with ctx.rt.cv:
        lv = runner.live()
        if stopped(ctx):
            event.set()
        lv.tool_cancels.add(event)
    try:
        yield event
    finally:
        with ctx.rt.cv:
            lv.tool_cancels.discard(event)


def child_options():
    if os.name == "posix":
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def kill_child(p):
    """仅用于以 child_options 新建的脚本和钩子，不用于共享服务或员工打开的程序。"""
    try:
        if os.name == "posix":
            os.killpg(p.pid, signal.SIGKILL)
        elif p.poll() is None:
            exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
            subprocess.run([exe, "/T", "/F", "/PID", str(p.pid)], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=2, **child_options())
    except (OSError, subprocess.SubprocessError):
        pass
    if p.poll() is None:
        try:
            p.kill()
        except OSError:
            pass


def _windows_input(p, data):
    """Python 3.11/3.12 的 Windows communicate 会先同步写管道，堵住时还没进入超时等待。"""
    pipe, p.stdin = p.stdin, None  # 只有写线程拥有此句柄，后续 communicate 仅排空输出。
    errors = []

    def send():
        try:
            with pipe:
                pipe.write(data)
        except BrokenPipeError:
            pass  # 对端已退出，和 subprocess 一样由调用方检查退出码与回执。
        except OSError as exc:
            if exc.errno != errno.EINVAL:
                errors.append(exc)

    thread = threading.Thread(target=send, name="child-stdin", daemon=True)
    try:
        thread.start()
    except Exception:
        pipe.close()
        raise
    return thread, errors


def communicate(p, data, timeout, should_stop=None):
    """超时后可继续读原管道。只在第一次送输入，停止和超时由调用方按所属关系回收子进程。"""
    deadline = time.monotonic() + timeout
    writer = None
    if should_stop and should_stop():
        raise Cancelled()
    if os.name == "nt" and data and p.stdin is not None:
        writer, errors = _windows_input(p, data)
        data = None
    while True:
        if should_stop and should_stop():
            raise Cancelled()
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(p.args, timeout)
        try:
            result = p.communicate(data, timeout=min(.1, left) if should_stop else left)
            break
        except subprocess.TimeoutExpired:
            data = None
    if writer is not None:
        # 正常退出时读取端已经关闭。若第三方仍持有管道，等待期间也可随时停止。
        while writer.is_alive():
            if should_stop and should_stop():
                raise Cancelled()
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(p.args, timeout)
            writer.join(min(.1, left))
        if errors:
            raise errors[0]
    return result


def run_local(cmd, *, timeout, **opts):
    """只运行本工具独占、支持随时终止的查询或转换程序。"""
    ctx = _owner.get()
    checkpoint()
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, **child_options(), **opts)
    try:
        out, err = communicate(p, None, timeout, (lambda: stopped(ctx)) if ctx is not None else None)
        checkpoint()
        return subprocess.CompletedProcess(cmd, p.returncode, out, err)
    finally:
        if p.poll() is None:
            kill_child(p)
            try:
                p.communicate(timeout=2)
            except (OSError, subprocess.SubprocessError):
                pass


def _interrupt(sock):
    try:
        handle = sock.fileno()
    except (OSError, ValueError):
        handle = -1
    try:
        # close() 不一定能唤醒另一个线程上阻塞的 read，且 makefile 持有引用。
        # 这里只中断传输，连接的所有者仍负责正常 close。
        sock.shutdown(socket.SHUT_RDWR)
    except (OSError, ValueError):
        pass  # 可能恰好收完、关闭，或已升级为 TLS
    if os.name == "nt" and handle is not None and handle >= 0:
        _cancel_pending(handle)


def _cancel_pending(handle):
    """Windows：对方一直不出声时，shutdown 叫不醒另一个线程上卡着的读——模型还没开始吐字时点停止就是这种情况
    （版本 37 在 Windows 构建机上实测：recv、makefile 读行、等 HTTP 响应头三种都醒不了）。
    shutdown 之后再取消这个句柄上挂着的读写，那个线程立刻带着错误返回；单用取消不行，读会被自动重试。
    只取消，不关闭：连接仍由它的所有者关。"""
    try:
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel.CancelIoEx.restype = ctypes.c_int
        kernel.CancelIoEx(ctypes.c_void_p(handle), None)
    except Exception:
        pass  # 没有挂着的读写、句柄刚好关了：都不用管


class ModelCancel(threading.Event):
    def __init__(self):
        super().__init__()
        self._guard = threading.Lock()
        self._sockets = weakref.WeakSet()

    def watch(self, sock):
        if sock is None:
            return
        with self._guard:
            if not self.is_set():
                self._sockets.add(sock)
                return
        # 停止发生在连接建立之前。绝不能把请求等到下一轮才补发。
        _interrupt(sock)
        raise Cancelled()

    def set(self):
        with self._guard:
            super().set()
            active = list(self._sockets)
            self._sockets.clear()
        for sock in active:
            _interrupt(sock)

    def tls_guard(self, sock):
        """wrap_socket 会先 detach 原 socket，再阻塞等证书。仅在此期间保留可 shutdown 的句柄。"""
        if self.is_set():
            raise Cancelled()
        try:
            alias = sock.dup()
        except (OSError, AttributeError, NotImplementedError):
            return None   # 部分代理已包过一层 TLS，不支持再次复制。
        try:
            self.watch(alias)
        except Cancelled:
            alias.close()
            raise
        return alias

    def bind_httpx(self, request):
        """同步 httpcore 在收到响应头前就通知连接就绪。TLS 会替换原始套接字。"""
        original = request.extensions.get("trace")
        if getattr(original, "_cancel", None) is self:
            return
        sock = guard = None

        def trace(event, info):
            nonlocal sock, guard
            try:
                if event.endswith(".start_tls.started"):
                    guard = self.tls_guard(sock)
                elif event == "connection.connect_tcp.complete" or event.endswith(".start_tls.complete"):
                    stream = info.get("return_value")
                    if hasattr(stream, "get_extra_info"):
                        sock = stream.get_extra_info("socket")
                        self.watch(sock)
                elif event.endswith(".send_request_headers.started") and self.is_set():
                    raise Cancelled()
                if original:
                    original(event, info)
            except Cancelled:
                # 此处在连接所属线程执行。建连回调抛出时 httpcore 还没有接管这个句柄，
                # 仅 shutdown 会留下未关闭的套接字。不要等到垃圾回收才释放。
                if sock is not None and event.endswith((".connect_tcp.complete", ".start_tls.started", ".start_tls.complete")):
                    try:
                        sock.close()
                    except (OSError, ValueError):
                        pass
                raise
            finally:
                if guard is not None and event.endswith((".start_tls.complete", ".start_tls.failed")):
                    guard.close()
                    guard = None

        trace._cancel = self
        request.extensions["trace"] = trace
