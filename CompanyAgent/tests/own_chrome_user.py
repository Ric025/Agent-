"""测试用：假装是用户自己的 Chrome。带"本机办公助手"扩展启动 Chromium，打开扩展的弹出页贴配对码。
然后从标准输入读命令：ungroup（把「助手」组里的标签页都拖出组）、tabs（列出标签页的网址）、state、quit。
用法：python3 own_chrome_user.py <扩展文件夹> <配对码>"""
import sys, tempfile, time
from playwright.sync_api import sync_playwright

ext, code = sys.argv[1], sys.argv[2]
with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(tempfile.mkdtemp(), headless=True, channel="chromium",
                                               args=["--disable-extensions-except=" + ext, "--load-extension=" + ext, "--no-sandbox"])
    sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker", timeout=15000)
    ext_id = sw.url.split("/")[2]
    pop = ctx.new_page()
    pop.goto("chrome-extension://%s/popup.html" % ext_id)
    pop.fill("#code", code)
    pop.click("#pair")
    state = ""
    for _ in range(60):
        state = pop.inner_text("#state")
        if "已连上" in state:
            break
        time.sleep(0.25)
    print("STATE " + state, flush=True)
    for line in sys.stdin:
        cmd = line.strip()
        if cmd == "ungroup":
            n = sw.evaluate("""async () => {
                const gs = await chrome.tabGroups.query({ title: '助手' });
                const ids = (await chrome.tabs.query({})).filter(t => gs.some(g => g.id === t.groupId)).map(t => t.id);
                if (ids.length) await chrome.tabs.ungroup(ids);
                return ids.length; }""")
            print("UNGROUPED %d" % n, flush=True)
        elif cmd == "tabs":
            urls = sw.evaluate("async () => (await chrome.tabs.query({})).map(t => t.url || t.pendingUrl || '')")
            print("TABS " + " ".join(u for u in urls if u.startswith("http")), flush=True)
        elif cmd == "state":
            print("STATE " + pop.inner_text("#state"), flush=True)
        elif cmd == "quit":
            break
    ctx.close()
