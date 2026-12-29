"""启动入口：python3 -m agent [--port 8765] [--home 目录] [--mock] [--no-open] [--app] [--stop]"""
from __future__ import annotations
import argparse, os, signal, sys, threading


def stop_running(home_arg):
    """--stop：请这个数据目录正在运行的程序退出（安装包升级、卸载之前用）。没有在运行也算成功。"""
    from . import config, instance, appwin
    home = home_arg or os.environ.get("COMPANYAGENT_HOME") or config.standard_dir()
    if not os.path.isdir(home):
        return 0
    try:
        instance.replace_previous(home, say=lambda *_: None)
    except instance.InUse:
        return 1
    appwin.close_window(home)       # 它是被强行结束的话，窗口还留着
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m agent", description="CompanyAgent 本机办公 Agent")
    ap.add_argument("--port", type=int, default=None, help="端口，默认 8765；被占用时自动往后找")
    ap.add_argument("--home", default=None, help="数据目录，默认 ~/.companyagent（Windows 为 %%LOCALAPPDATA%%\\CompanyAgent）")
    ap.add_argument("--mock", action="store_true", help="用假模型启动，不连真实模型，方便看界面")
    ap.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--app", action="store_true",
                    help="装成 app 用：独立窗口、先出启动页；已经开着时只把窗口叫出来，不重启；窗口关了又没事做时自己退出")
    ap.add_argument("--stop", action="store_true", help="请正在运行的程序退出，然后结束（升级、卸载之前用）")
    a = ap.parse_args(argv)
    if a.stop:
        return stop_running(a.home)

    from . import appwin
    if not appwin.has_console():
        # pythonw：没有地方显示输出。在读设置之前就把输出接到一个不会出错的地方，数据目录定下来之后换成日志文件
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
        a.quiet = True
    else:
        a.quiet = False

    from .config import Config
    cfg = Config(a.home)
    if a.quiet:
        appwin.setup_log(cfg.home)
        appwin.hide_child_consoles()
    splash = False
    if a.app:
        url = appwin.running_url(cfg.home)
        if url:                             # 已经开着：只把窗口叫出来
            print("已经在运行：%s" % ("no-open" if a.no_open else appwin.show(cfg.home, url)), flush=True)
            return 0
        if appwin.starting_elsewhere(cfg.home):
            print("另一个正在启动，这一次不重复启动。")
            return 0
        appwin.mark_starting(cfg.home)
        app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        page = None if a.no_open else appwin.begin_splash(cfg.home, app_dir)
        splash = bool(page and appwin.open_window(cfg.home, page))
    try:
        return run(a, cfg, splash)
    except BaseException as e:              # 没启动起来：在启动页上说明，别让窗口一直转
        if a.app and not isinstance(e, (KeyboardInterrupt, SystemExit)):
            import traceback
            traceback.print_exc()
            appwin.splash_failed(cfg.home, "%s：%s" % (type(e).__name__, e))
        raise
    finally:
        if a.app:
            appwin.clear_starting(cfg.home)


def run(a, cfg, splash=False):
    from .runtime import Runtime
    from .server import make_server
    from . import instance, appwin

    def failed(msg):
        print("启动失败：%s" % msg, file=sys.stderr)
        if a.app:
            appwin.splash_failed(cfg.home, msg)
        return 1

    try:
        # 又启动了一次：让上一次的先退出。两个程序同时用一个数据目录会抢账本，也会抢浏览器的资料目录
        # （--app 时走到这里说明上一次的已经答应不上了）
        instance.replace_previous(cfg.home)
    except instance.InUse as e:
        return failed(e)
    factory = None
    if a.mock:
        from .llm import MockLLM, demo_script
        try:
            delay = max(0.0, min(60.0, float(os.environ.get("CA_MOCK_DELAY") or 0)))    # 演示时假装模型要想几秒（看进度显示用）
        except ValueError:
            delay = 0.0
        factory = lambda: MockLLM([demo_script] * 100000, delay=delay)   # noqa: E731
    try:
        rt = Runtime(cfg, factory)
    except RuntimeError as e:
        return failed(e)
    rt.mock = a.mock
    rt.recover()
    try:
        dws = rt.ensure_default_workspace()
    except Exception as e:      # 默认空间建不了不影响启动：界面会退回"先选文件夹"
        dws = None
        print("提示：没能准备默认文件夹：%s" % e, file=sys.stderr)
    srv = make_server(rt, a.port or cfg.get("port") or 8765)
    url = srv.url()
    stop = threading.Event()

    def on_signal(*_):
        stop.set()
    rt.request_quit = stop.set
    instance.mark_running(cfg.home, srv.port)
    # 先登记实例、安装信号处理、启动本地服务，再通知界面可以连接。
    for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None), getattr(signal, "SIGHUP", None)):
        if sig is not None:
            try:
                signal.signal(sig, on_signal)
            except (ValueError, OSError):
                pass
    srv.start()
    try:
        from . import power
        awake = power.KeepAwake(rt)     # 任务在跑的时候不让电脑自动睡眠（版本 39）
        awake.start()
    except Exception as e:
        awake = None
        print("提示：没能开启“任务运行时不自动睡眠”：%s" % e, file=sys.stderr)
    print("CompanyAgent 已启动%s。" % ("（演示模式：假模型）" if a.mock else ""))
    # 输出进了日志文件时不把令牌写进去（日志可能会发给管理员看）
    print("在浏览器打开：" + (url.split("?")[0] + "?t=…" if a.quiet else url), flush=True)
    print("数据目录：" + cfg.home)
    if dws:
        print("默认文件夹：" + dws["path"])
    if getattr(rt, "kernel_name", "builtin") == "langgraph":
        print("执行内核：LangChain / LangGraph")
    elif getattr(rt, "kernel_notice", None):
        print("提示：" + rt.kernel_notice)
        if getattr(rt, "kernel_why", ""):
            print("      原因：" + rt.kernel_why)
    if not a.quiet:
        print("按 Ctrl+C 退出。", flush=True)

    # 界面：--app 时让启动页跳过去（窗口已经开着）；没开成窗口、或者不是 --app，用默认浏览器打开
    if a.app:
        appwin.clear_starting(cfg.home)
        if splash:
            appwin.splash_ready(cfg.home, url)
        elif not a.no_open:
            appwin.show(cfg.home, url)
        idle = appwin.IdleExit(rt, stop.set, appwin.idle_minutes(cfg))
        idle.start()
    elif not a.no_open:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass
    try:
        rt.gateway.start()          # 多端接入：设置里开着才会去连（版本 28）
        from . import chrome_relay
        err = chrome_relay.sync(rt)  # 用你自己的 Chrome：选了才起本机中转（版本 30）
        if err:
            print("你自己的 Chrome：" + err)
    except Exception as e:
        print("多端接入没有启动：%s" % e, flush=True)
    try:
        while not stop.wait(0.5):
            pass
    finally:
        print("正在退出……", flush=True)
        if awake is not None:
            awake.stop.set()
        srv.stop()
        rt.shutdown()
        instance.clear_running(cfg.home)
        if a.app:
            appwin.splash_state(cfg.home, {"s": "gone"})
            appwin.close_window(cfg.home)       # 界面连不上了，窗口不留着
    return 0


if __name__ == "__main__":
    sys.exit(main())
