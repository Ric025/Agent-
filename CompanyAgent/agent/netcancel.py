"""任务私有的阻塞 I/O 取消。保留各调用方的代理、跳转、主机授权和证书策略。"""
from __future__ import annotations

from contextvars import ContextVar, copy_context
from functools import partial, wraps
import http.client
import threading
import urllib.request

from .cancellation import tool_request
from .llm import Cancelled

_active = ContextVar("web_request", default=None)
# 系统解析函数没有可移植的强制停止接口。限制挂起的 DNS / 建连总数，且它们拿不到正文和凭据。
_slots = threading.BoundedSemaphore(16)
# LangGraph 的摘要调用可能在同步解析、连接阶段等待。它与下层建连不能互相占满对方的名额。
_summary_slots = threading.BoundedSemaphore(16)


def check(event=None):
    if event is None:
        event = _active.get()
    if event is not None and event.is_set():
        raise Cancelled()


def web_call(fn):
    @wraps(fn)
    def run(ctx, *args, **kwargs):
        from .tools import ToolError
        with tool_request(ctx) as event:
            token = _active.set(event)
            try:
                check()
                result = fn(ctx, *args, **kwargs)
                check()
                return result
            except Exception:
                if event is not None and event.is_set():
                    raise ToolError("已中断本次网页请求。") from None
                raise
            finally:
                _active.reset(token)
    return run


def connecting(fn, *args, event=None, discard=None, **kwargs):
    """只等待无请求体的系统调用。晚到的连接直接关闭，不会在后台继续发 HTTP 请求。"""
    if event is None:
        event = _active.get()
    if event is None:
        return fn(*args, **kwargs)
    return _wait(partial(fn, *args, **kwargs), event, _slots, "agent-connect", discard)


def summary_text(generate, messages, event):
    """只在工作线程求摘要字符串。保留当前调用的停止信号，迟到的连接不能继续送出请求。
    结果采纳、记账与队列交接仍在原线程进行。
    """
    if event is None:
        return generate(messages)
    return _wait(partial(copy_context().run, generate, messages), event, _summary_slots, "agent-summary")


def _wait(call, event, slots, name, discard=None):
    check(event)
    while not slots.acquire(timeout=.05):
        check(event)
    done, lock = threading.Event(), threading.Lock()
    abandoned = False
    result = error = None

    def work():
        nonlocal result, error
        try:
            check(event)
            result = call()
        except BaseException as exc:
            error = exc
        finally:
            slots.release()
            with lock:
                done.set()
                if abandoned and discard and result is not None:
                    discard(result)

    try:
        threading.Thread(target=work, name=name, daemon=True).start()
    except BaseException:
        slots.release()
        raise
    while not done.wait(.05):
        if event.is_set():
            with lock:
                if not done.is_set():
                    abandoned = True
                    raise Cancelled()
    if event.is_set():
        if discard and result is not None:
            discard(result)
        raise Cancelled()
    if error is not None:
        raise error
    return result


def build_opener(*handlers, cancel=None, tls_context=None):
    if cancel is None:
        cancel = _active.get()
    if not hasattr(cancel, "watch"):
        if tls_context is not None:
            handlers += (urllib.request.HTTPSHandler(context=tls_context),)
        return urllib.request.build_opener(*handlers)

    class BindConnection:
        def do_open(self, http_class, req, **kwargs):
            class Bound(http_class):
                def connect(self):
                    check(cancel)
                    create = self._create_connection
                    guard = None

                    def dial(*a, **kw):
                        nonlocal guard
                        sock = connecting(create, *a, event=cancel, discard=lambda s: s.close(), **kw)
                        try:
                            cancel.watch(sock)
                            if isinstance(self, http.client.HTTPSConnection):
                                guard = cancel.tls_guard(sock)
                        except Cancelled:
                            sock.close()
                            raise
                        return sock

                    self._create_connection = dial
                    try:
                        super().connect()
                        cancel.watch(self.sock)
                    finally:
                        self._create_connection = create
                        if guard is not None:
                            guard.close()

            return super().do_open(Bound, req, **kwargs)

    class Http(BindConnection, urllib.request.HTTPHandler):
        pass

    class Https(BindConnection, urllib.request.HTTPSHandler):
        pass

    return urllib.request.build_opener(*handlers, Http(), Https(context=tls_context))
