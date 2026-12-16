"""探测：另一个线程卡在读一个不出声的连接上时，哪种做法能把它叫醒（只用回环连接，和程序无关）。"""
import ctypes, http.client, socket, sys, threading, time

print("python", sys.version.split()[0], sys.platform)
for name in ("time", "monotonic", "perf_counter"):
    info = time.get_clock_info(name)
    print("clock %-12s resolution=%s impl=%s" % (name, info.resolution, info.implementation))
ticks = sorted({time.time() for _ in range(200000)})
print("time.time 相邻两个不同取值的最小间隔: %.6f 秒" % min(b - a for a, b in zip(ticks, ticks[1:])) if len(ticks) > 1 else "time.time 没变过")


def silent_server():
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(8)
    held = []
    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            held.append(c)                      # 接进来就不出声，也不读
    threading.Thread(target=loop, daemon=True).start()
    return srv, held


def case(label, block, wake):
    srv, held = silent_server()
    sock = socket.create_connection(srv.getsockname())
    out = {}
    def reader():
        t = time.perf_counter()
        try:
            out["got"] = repr(block(sock))[:60]
        except Exception as e:
            out["got"] = "%s: %s" % (type(e).__name__, str(e)[:70])
        out["after"] = time.perf_counter() - t
    th = threading.Thread(target=reader, daemon=True); th.start()
    time.sleep(0.5)
    t0 = time.perf_counter()
    try:
        note = wake(sock)
    except Exception as e:
        note = "叫醒的做法自己出错 %s: %s" % (type(e).__name__, str(e)[:60])
    th.join(3)
    woke = not th.is_alive()
    print("%-34s 醒了=%-5s 用时=%.3f 秒  读的那边得到: %s  %s" % (label, woke, time.perf_counter() - t0, out.get("got"), note or ""))
    for c in held:
        try: c.close()
        except OSError: pass
    srv.close()
    return woke


def recv(sock): return sock.recv(100)
def readline(sock):
    f = sock.makefile("rb"); return f.readline()
def http_wait(sock):
    conn = http.client.HTTPConnection("127.0.0.1", 1); conn.sock = sock
    conn.request("POST", "/x", body=b"{}"); return conn.getresponse().status

def shutdown(sock): sock.shutdown(socket.SHUT_RDWR)
def close(sock): sock.close()
def detach_close(sock): socket.close(sock.detach())
def cancel_io(sock):
    if sys.platform != "win32":
        return "（不是 Windows，跳过）"
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CancelIoEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]; k.CancelIoEx.restype = ctypes.c_int
    ok = k.CancelIoEx(ctypes.c_void_p(sock.fileno()), None)
    return "CancelIoEx 返回 %s 错误码 %s" % (ok, ctypes.get_last_error())
def shutdown_then_cancel(sock):
    shutdown(sock); return cancel_io(sock)

for bname, block in (("recv", recv), ("makefile.readline", readline), ("http 等响应头", http_wait)):
    for wname, wake in (("shutdown", shutdown), ("close", close), ("detach+close", detach_close), ("CancelIoEx", cancel_io), ("shutdown+CancelIoEx", shutdown_then_cancel)):
        case("%s / %s" % (bname, wname), block, wake)
