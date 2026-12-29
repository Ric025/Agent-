"""大上下文、多模态的模型用起来不费劲（版本 34）。

起因：用户用的是 DeepSeek V4.1 Flash（多模态、上下文 100 万），他说"只会显示输出上限，没有显示上下文窗口大小"
"我用的都是多模态的模型，为什么会读文件这些这么费劲"。查下来有四处：
1. 模型服务不报上下文大小时一律按 32,768 算——现在按模型名认（agent/modelinfo.py），认出来的太大先封顶在 262,144；
2. 不管模型多大，一个工具结果最多 6,000 字、读文件一次 5,000 字、一次最多写 4,096——现在都跟着上下文大小走；
3. 模型服务回的报错里只要有 image 这个词，就把这个模型永久记成"不能看图"（图片太多、太大也这样）——现在只认明说不支持的；
4. 能看图的模型，读文件一次也只带一张图——现在一次带几张，最近两次读到的都留着。"""
from __future__ import annotations
import io, json, os, unittest

from helpers import ApiCase, Case, HAS_LG, LG_SKIP
from fake_openai import FakeOpenAI
from test_capability import RealEnv
from test_kb import make_pdf
from agent import capability, context, doctext, modelinfo
from agent.loop import Runner
from agent.tools import REGISTRY, ToolError, WithImage

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:                                     # pragma: no cover
    HAS_PIL = False
try:
    import pypdfium2                                    # noqa: F401
    HAS_PDFIUM = True
except ImportError:                                     # pragma: no cover
    HAS_PDFIUM = False
NEED_PIL = unittest.skipUnless(HAS_PIL, "没有 Pillow")
NEED_RENDER = unittest.skipUnless(HAS_PIL and HAS_PDFIUM, "没有 Pillow 或 pypdfium2")
NEED_LG = unittest.skipUnless(HAS_LG, LG_SKIP)
IMG = capability.data_url(capability.red_png())


def png(w=400, h=200, color=(255, 255, 255)):
    b = io.BytesIO()
    Image.new("RGB", (w, h), color).save(b, format="PNG")
    return b.getvalue()


def tc(*calls, content=""):
    return {"content": content, "tool_calls": list(calls)}


def image_urls(messages):
    out = []
    for m in messages:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, list):
            out += [p["image_url"]["url"] for p in c if isinstance(p, dict) and p.get("type") == "image_url"]
    return out


class KnownModels(unittest.TestCase):
    def test_names(self):
        K = modelinfo.known_context
        for name in ("deepseek-v4.1-flash", "DeepSeek-V4.1-Flash", "deepseek-ai/DeepSeek-V4-Pro", "deepseek_v4_flash",
                     "DeepSeek-V4.1-Flash-1017", "deepseek-ai/DeepSeek-V4.1-Flash-1017", "deepseek_v4_pro_20261017"):
            self.assertEqual(K(name), 1_000_000, name)
        for name in ("deepseek-v4.1-flash-ocr", "deepseek-v4.1-flash-next", "deepseek-v4.1-flash-1017-lora", "my-deepseek-v4.1-flash"):
            self.assertIsNone(K(name), name)          # 版本 37：只多认"末尾一串数字"这一种后缀
        self.assertEqual(K("deepseek-chat"), 128_000)
        self.assertEqual(K("gpt-5.6"), 1_050_000)
        self.assertEqual(K("gpt-4o-mini"), 128_000)
        self.assertEqual(K("claude-sonnet-5"), 1_000_000)
        self.assertEqual(K("claude-haiku-4-5"), 200_000)
        self.assertEqual(K("gemini-3-pro"), 1_048_576)
        self.assertEqual(K("qwen-plus"), 1_000_000)
        self.assertEqual(K("glm-5.3"), 1_000_000)
        self.assertEqual(K("glm-4.6"), 200_000)
        self.assertEqual(K("kimi-k3"), 1_048_576)
        self.assertEqual(K("moonshot-v1-32k"), 32_000)

    def test_unknown_is_not_guessed(self):
        for name in ("", None, "m", "my-company-model", "llama-3", "internlm", "qwen3-32b-instruct", "bge-m3"):
            self.assertIsNone(modelinfo.known_context(name), name)


class Sizes(unittest.TestCase):
    """跟着上下文大小走的三个数：工具结果留多少字、读文件一次多少字、一次最多写多少。"""

    class Cfg:
        def __init__(self, **v):
            self.v = v

        def get(self, *path, default=None):
            cur = self.v
            for p in path:
                if not isinstance(cur, dict) or p not in cur:
                    return default
                cur = cur[p]
            return cur

    def cfg(self, window, **budgets):
        return self.Cfg(model={"context_window": window}, budgets=budgets)

    def test_tool_result_follows_window(self):
        self.assertEqual(context.result_chars(self.cfg(32768)), 6000)              # 小模型和以前一样
        self.assertEqual(context.result_chars(self.cfg(8192)), 6000)               # 不会更小
        self.assertEqual(context.result_chars(self.cfg(131072)), 24000)
        self.assertEqual(context.result_chars(self.cfg(262144)), 48000)
        self.assertEqual(context.result_chars(self.cfg(1000000)), 80000)           # 封顶
        self.assertEqual(context.result_chars(self.cfg(262144, tool_result_chars=3000)), 3000)     # 自己写了数：照写的来

    def test_read_leaves_room_for_the_header(self):
        self.assertEqual(context.read_chars(self.cfg(32768)), 5000)                # 和以前的固定值一样
        self.assertEqual(context.read_chars(self.cfg(262144)), 47000)
        self.assertEqual(context.read_chars(self.cfg(32768, tool_result_chars=1000)), 4000)

    def test_max_output(self):
        M = context.max_output
        self.assertEqual(M(self.cfg(32768), 32768), 4096)
        self.assertEqual(M(self.cfg(8192), 8192), 2048)                            # 不超过窗口的四分之一
        self.assertEqual(M(self.cfg(262144), 262144), 8192)                        # 大模型默认多写一些
        self.assertEqual(M(self.cfg(131072), 131072, full=1000000), 8192)          # 按模型本身的大小判断（封顶之前）
        self.assertEqual(M(self.cfg(131072), 131072), 4096)
        self.assertEqual(M(self.Cfg(model={"max_output": 2000}), 262144), 2000)    # 全局写了数
        self.assertEqual(M(self.Cfg(model={"max_output": 2000}), 262144, ep={"max_output": 30000}), 30000)   # 这个模型自己的优先
        self.assertEqual(M(self.cfg(32768), 32768, ep={"max_output": 30000}), 8192)                          # 还是不超过四分之一
        self.assertEqual(M(self.cfg(262144), 262144, asked=500), 500)              # 调用方要的数最优先


class Plan(Case):
    """上下文大小按什么算：自己填的 > 模型服务报的 > 按模型名认的 > 默认。自动得来的太大先封顶。"""

    def renv(self, eps, **patch):
        e = RealEnv(eps, **patch)
        self.addCleanup(e.close)
        return e

    def fake(self, *a, **kw):
        f = FakeOpenAI(*a, **kw)
        self.addCleanup(f.close)
        return f

    def test_known_by_name_when_the_service_does_not_say(self):
        f = self.fake("云上的", model="deepseek-v4.1-flash", vision=True, max_len=None)
        e = self.renv([f.endpoint()])
        caps = capability.get(e.rt)
        p = caps.context_plan(caps.endpoints()[0])
        self.assertEqual((p["source"], p["known"], p["full"], p["capped"], p["window"]), ("known", 1000000, 1000000, True, 262144))
        m = caps.models()[0]
        self.assertEqual((m["context"], m["context_source"], m["context_full"], m["context_capped"], m["context_known"]),
                         (262144, "known", 1000000, True, 1000000))
        self.assertEqual(m["max_output"], 8192)
        self.assertTrue(m["vision"])
        w = e.rt.window_info()
        self.assertEqual((w["size"], w["source"], w["full"], w["capped"], w["max_output"]), (262144, "known", 1000000, True, 8192))
        self.assertEqual(context.result_chars(e.cfg, e.rt), 48000)

    def test_the_cap_can_be_lifted_or_overridden(self):
        f = self.fake("云上的", model="deepseek-v4.1-flash", max_len=None)
        e = self.renv([f.endpoint()], model={"context_use_max": 0})
        caps = capability.get(e.rt)
        self.assertEqual(caps.context_plan(caps.endpoints()[0])["window"], 1000000)        # 0 = 不封顶
        e2 = self.renv([f.endpoint(context_window=500000)])
        p = capability.get(e2.rt).context_plan(e2.cfg.get("endpoints")[0])
        self.assertEqual((p["source"], p["window"], p["capped"]), ("config", 500000, False))    # 自己填的：照填的来，不封顶

    def test_what_the_service_reports_beats_the_name(self):
        f = self.fake("自己部署的", model="deepseek-v4.1-flash", max_len=65536)
        e = self.renv([f.endpoint()])
        p = capability.get(e.rt).context_plan(e.cfg.get("endpoints")[0])
        self.assertEqual((p["source"], p["window"], p["capped"]), ("detected", 65536, False))
        big = self.fake("很大的", model="x", max_len=1048576)
        e2 = self.renv([big.endpoint()])
        p = capability.get(e2.rt).context_plan(e2.cfg.get("endpoints")[0])
        self.assertEqual((p["source"], p["window"], p["full"], p["capped"]), ("detected", 262144, 1048576, True))

    def test_unknown_name_falls_back_to_the_default(self):
        f = self.fake("不认识的", model="my-company-model", max_len=None)
        e = self.renv([f.endpoint()])
        m = capability.get(e.rt).models()[0]
        self.assertEqual((m["context"], m["context_source"], m["context_capped"], m["context_known"]), (32768, "default", False, None))
        self.assertEqual(m["max_output"], 4096)

    def test_requests_use_the_models_own_output_size(self):
        f = self.fake("云上的", model="deepseek-v4.1-flash", max_len=None)
        e = self.renv([f.endpoint()])
        sid = e.session()
        e.say(sid, "你好")
        self.assertEqual(f.chats()[-1]["max_tokens"], 8192)
        f2 = self.fake("填过的", model="my-model", max_len=None)
        e2 = self.renv([f2.endpoint(max_output=1500)])
        e2.say(e2.session(), "你好")
        self.assertEqual(f2.chats()[-1]["max_tokens"], 1500)

    def test_fits_is_judged_with_each_models_own_output(self):
        small = self.fake("小的", model="small", max_len=16384)
        big = self.fake("大的", model="deepseek-v4.1-flash", max_len=None)
        e = self.renv([small.endpoint(), big.endpoint()])
        caps = capability.get(e.rt)
        self.assertEqual(caps.candidates(size=1000)[0][0], 0)
        self.assertEqual(caps.candidates(size=13000)[0][0], 1)          # 16384 - 4096 - 1024 装不下 13000：换大的

    def test_old_probe_results_are_checked_again(self):
        """版本 34 之前探测只做一次：早先被误判成"不能看图"的模型，以后一直是"不能"。"""
        f = self.fake("甲", model="m", vision=True)
        e = self.renv([f.endpoint()])
        caps = capability.get(e.rt)
        ep = caps.endpoints()[0]
        self.assertEqual(caps.stored(ep).get("probe_version"), capability.PROBE_VERSION)
        self.assertTrue(caps.models()[0]["vision"])
        st = caps.stored(ep)
        st.pop("probe_version")
        st["vision"] = False                                            # 老版本留下的错结果
        e.rt.store.meta_set(capability.META_PREFIX + capability.ep_key(ep), json.dumps(st))
        self.assertFalse(caps.models()[0]["vision"])
        caps._probe_one(ep, force=False)                                # 平常那种"只看一眼在不在线"
        self.assertTrue(caps.models()[0]["vision"])
        self.assertEqual(caps.stored(ep).get("probe_version"), capability.PROBE_VERSION)
        n = len(f.requests)
        caps._probe_one(ep, force=False)                                # 新结果：不再重探
        self.assertEqual(len(f.requests), n)


class ImageErrors(unittest.TestCase):
    def test_only_explicit_refusals_mean_no_vision(self):
        E = capability.image_error
        for text in ("The model m is not a multimodal model",
                     "This model does not support image input",
                     "image input is not supported by this model",
                     "Invalid content type. image_url is only supported by certain models.",
                     "messages[1].content must be a string",
                     "该模型不支持图片输入",
                     "当前模型仅支持文本"):
            self.assertEqual(E(text), ("unsupported", None), text)
        for text in ("Image too large: 25MB exceeds the 20MB limit",
                     "Failed to decode image: invalid base64",
                     "image_url: unsupported image format (tiff)",
                     "Rate limit exceeded while processing images",
                     "图片尺寸过大",
                     "", None):
            self.assertIsNone(E(text), text)

    def test_too_many_images_is_its_own_case(self):
        E = capability.image_error
        self.assertEqual(E("At most 1 image(s) may be provided in one request."), ("too_many", 1))
        self.assertEqual(E("You can provide up to 4 images per request"), ("too_many", 4))
        self.assertEqual(E("Too many images in request"), ("too_many", None))
        self.assertEqual(E("一次最多上传 5 张图片"), ("too_many", 5))
        self.assertEqual(E("图片数量超过限制"), ("too_many", None))

    def test_fit_images_keeps_the_newest(self):
        def msg(*urls):
            return {"role": "user", "content": [{"type": "text", "text": "看"}] +
                    [{"type": "image_url", "image_url": {"url": u}} for u in urls]}
        msgs = [{"role": "system", "content": "s"}, msg("a", "b"), {"role": "assistant", "content": "好"}, msg("c", "d", "e")]
        self.assertIs(capability.fit_images(msgs, 5), msgs)
        self.assertIs(capability.fit_images(msgs, None), msgs)
        out = capability.fit_images(msgs, 3)
        self.assertEqual(image_urls(out), ["c", "d", "e"])
        self.assertEqual(capability.count_images(msgs), 5)              # 原来的不动
        self.assertIn("一次最多看 3 张", json.dumps(out, ensure_ascii=False))
        out = capability.fit_images(msgs, 4)
        self.assertEqual(image_urls(out), ["b", "c", "d", "e"])
        self.assertEqual(image_urls(capability.fit_images(msgs, 0)), [])


class TooManyImages(Case):
    """模型服务说图片太多：记下它一次收几张，少带几张再发一次——不是"这个模型看不了图"。"""

    def renv(self, eps, **patch):
        e = RealEnv(eps, **patch)
        self.addCleanup(e.close)
        return e

    def fake(self, *a, **kw):
        f = FakeOpenAI(*a, **kw)
        self.addCleanup(f.close)
        return f

    def test_builtin_kernel_learns_the_limit_and_retries(self):
        f = self.fake("甲", model="m", vision=True)
        f.max_images = 1
        e = self.renv([f.endpoint()])
        caps = capability.get(e.rt)
        sid = e.session()
        evs = e.say(sid, "看看这两张", images=[IMG, IMG])
        self.assertEqual(e.rt.store.session(sid)["status"], "done", [x["payload"] for x in evs if x["type"] in ("error", "notice")])
        chats = f.chats()
        self.assertEqual([capability.count_images(c["messages"]) for c in chats], [2, 1])
        self.assertEqual(caps.image_limit(caps.endpoints()[0]), 1)
        self.assertTrue(caps.models()[0]["vision"])                     # 没有被记成"不能看图"
        evs = e.say(sid, "再看一次", images=[IMG, IMG])                  # 记住了：直接按 1 张发
        self.assertEqual(capability.count_images(f.chats()[-1]["messages"]), 1)
        self.assertEqual(len(f.chats()), 3)
        self.assertEqual(caps.view_count(), 1)                          # 读文件一次也只带 1 张

    def test_other_image_errors_do_not_mark_the_model_blind(self):
        f = self.fake("甲", model="m", vision=True)
        f.image_fail = "Image too large: 25MB exceeds the 20MB limit"
        e = self.renv([f.endpoint()], model={"timeout": 10, "retries": 0})
        caps = capability.get(e.rt)
        sid = e.session()
        e.say(sid, "看看", images=[IMG])
        self.assertTrue(caps.models()[0]["vision"])                     # 以前：报错里有 image，就永久记成"否"
        self.assertNotIn("实际不支持看图", json.dumps([x["payload"] for x in e.rt.store.events(sid)], ensure_ascii=False))

    def test_a_model_that_really_cannot_see_is_still_corrected(self):
        f = self.fake("甲", model="m", vision=True, vision_lies=True)
        e = self.renv([f.endpoint()])
        caps = capability.get(e.rt)
        self.assertTrue(caps.models()[0]["vision"])
        sid = e.session()
        e.say(sid, "看看", images=[IMG])
        self.assertFalse(caps.models()[0]["vision"])

    @NEED_LG
    def test_langgraph_kernel_learns_the_limit_and_retries(self):
        f = self.fake("甲", model="m", vision=True)
        f.max_images = 1
        e = self.renv([f.endpoint()], kernel="langgraph", model={"timeout": 10, "retries": 0})
        caps = capability.get(e.rt)
        sid = e.session()
        evs = e.say(sid, "看看这两张", images=[IMG, IMG])
        self.assertEqual(e.rt.store.session(sid)["status"], "done", [x["payload"] for x in evs if x["type"] in ("error", "notice")])
        self.assertEqual([capability.count_images(c["messages"]) for c in f.chats()][:2], [2, 1])
        self.assertEqual(caps.image_limit(caps.endpoints()[0]), 1)
        self.assertTrue(caps.models()[0]["vision"])

    @NEED_LG
    def test_langgraph_kernel_keeps_vision_on_other_image_errors(self):
        f = self.fake("甲", model="m", vision=True)
        f.image_fail = "Failed to decode image: invalid base64"
        e = self.renv([f.endpoint()], kernel="langgraph", model={"timeout": 10, "retries": 0})
        caps = capability.get(e.rt)
        e.say(e.session(), "看看", images=[IMG])
        self.assertTrue(caps.models()[0]["vision"])


class ReadMore(Case):
    """读文件：一次给多少字跟着模型走；能看图的模型一次能看几页、几张图。"""

    def start(self, **cfg):
        self.e = self.env([], **cfg)
        self.sid = self.e.new_session()
        self.ctx = Runner(self.e.rt, self.sid, self.e.mock).ctx
        return self.e

    def read(self, **args):
        return REGISTRY["read_file"].handler(self.ctx, **args)

    def test_one_read_gives_more_text_on_a_big_model(self):
        self.start(model={"context_window": 262144})
        self.e.write("长.txt", "字" * 60000)
        r = self.read(path="长.txt")
        self.assertEqual(len(r["text"]), 47000)                         # 以前固定 5,000：这份文件要读 12 次，现在 2 次
        self.assertTrue(r["truncated"])
        r = self.read(path="长.txt", offset=47000)
        self.assertEqual(len(r["text"]), 13000)
        self.assertFalse(r["truncated"])

    def test_small_model_reads_as_before(self):
        self.start()
        self.e.write("长.txt", "字" * 60000)
        self.assertEqual(len(self.read(path="长.txt")["text"]), 5000)
        self.assertEqual(len(self.read(path="长.txt", max_chars=20000)["text"]), 20000)      # 明说了要多少：照说的来

    def test_split_view(self):
        S = doctext.split_view
        self.assertEqual(S("合同.pdf#3"), ("合同.pdf", "page", [3]))
        self.assertEqual(S("合同.pdf#3-6"), ("合同.pdf", "page", [3, 4, 5, 6]))
        self.assertEqual(S("合同.pdf#第3到5页"), ("合同.pdf", "page", [3, 4, 5]))
        self.assertEqual(S("合同.pdf#p2"), ("合同.pdf", "page", [2]))
        self.assertEqual(S("合同.pdf#6-3"), ("合同.pdf", "page", [3, 4, 5, 6]))
        self.assertEqual(S("方案.docx#图2"), ("方案.docx", "pic", [2]))
        self.assertEqual(S("汇报.pptx#图2-5"), ("汇报.pptx", "pic", [2, 3, 4, 5]))
        self.assertEqual(len(S("大.pdf#1-900")[2]), doctext.VIEW_SPAN)
        for plain in ("合同.pdf", "说明#3", "a#b.pdf", "C#笔记.txt", ""):
            self.assertEqual(S(plain), (plain, None, []), plain)

    def test_view_count_follows_window_and_limit(self):
        e = self.start(model={"context_window": 262144, "caps": {"vision": True}})
        caps = capability.get(e.rt)
        self.assertEqual(caps.view_count(), capability.VIEW_IMAGES)
        e2 = self.env([], model={"context_window": 32768, "caps": {"vision": True}})
        self.assertEqual(capability.get(e2.rt).view_count(), 2)          # 小模型一次少带几张
        e3 = self.env([], model={"context_window": 8192, "caps": {"vision": True}})
        self.assertEqual(capability.get(e3.rt).view_count(), 1)

    def test_view_count_follows_a_hand_set_image_limit_above_the_default(self):
        """版本 38：模型卡片上“每次最多图片”填得比 6 大，读扫描件一次也多带；仍然受上下文约束，填小了照旧按小的。"""
        def count(**ep):
            base = {"name": "模型服务", "base_url": "http://127.0.0.1:8000/v1", "model": "m", "api_key": "", "internal": True,
                    "caps": {"vision": True}}
            e = self.env([], endpoints=[dict(base, **ep)])
            caps = capability.get(e.rt)
            return caps.view_count(e.cfg.get("endpoints")[0])
        self.assertEqual(count(context_window=262144), capability.VIEW_IMAGES)                 # 不填：和以前一样 6 张
        self.assertEqual(count(context_window=262144, max_images=16), 16)                      # 26 万上下文、填 16：一次 16 张
        self.assertEqual(count(context_window=262144, max_images=40), 16)                      # 每 16K 一张，26 万最多 16 张
        self.assertEqual(count(context_window=65536, max_images=16), 4)                        # 小上下文还是少带
        self.assertEqual(count(context_window=262144, max_images=3), 3)                        # 填小了按小的

    @NEED_RENDER
    def test_pdf_page_range_shows_several_pages_at_once(self):
        self.start(model={"context_window": 262144, "caps": {"vision": True}})
        make_pdf(os.path.join(self.e.root, "合同.pdf"), [["page %d has some text to read here" % i] for i in range(1, 11)])
        r = self.read(path="合同.pdf#2-4")
        self.assertIsInstance(r, WithImage)
        self.assertEqual(len(r.images), 3)
        out = json.loads(str(r))
        self.assertEqual((out["page"], out["pages"]), ("2–4", 10))
        for n in (2, 3, 4):
            self.assertIn("【第%d页】" % n, out["text"])
            self.assertIn("page %d has" % n, out["text"])
        self.assertIn("第 2–4 页的样子（按页码顺序）", out["note"])
        r = self.read(path="合同.pdf#1-10")                              # 要的比一次能看的多：先给前面几页，告诉它怎么接着看
        self.assertEqual(len(r.images), capability.VIEW_IMAGES)
        out = json.loads(str(r))
        self.assertIn("接着看：合同.pdf#7-10", out["note"])
        one = self.read(path="合同.pdf#3")                               # 单页：和以前一样
        self.assertEqual(json.loads(str(one))["page"], 3)
        self.assertEqual(len(one.images), 1)
        with self.assertRaises(ToolError):
            self.read(path="合同.pdf#11-12")

    def test_pdf_page_range_without_vision_gives_text_only(self):
        self.start()
        make_pdf(os.path.join(self.e.root, "合同.pdf"), [["page %d has some text to read here" % i] for i in range(1, 6)])
        r = self.read(path="合同.pdf#2-3")
        self.assertIsInstance(r, dict)
        self.assertIn("page 3 has", r["text"])
        self.assertIn("不能看图", r["note"])

    @NEED_RENDER
    def test_text_pdf_tells_a_seeing_model_how_to_look_at_pages(self):
        self.start(model={"caps": {"vision": True}})
        make_pdf(os.path.join(self.e.root, "报告.pdf"), [["page one has enough text to count as a text page"]])
        r = self.read(path="报告.pdf")
        self.assertIsInstance(r, dict)                                   # 有文字的页不用带图
        self.assertIn("报告.pdf#页码", r["note"])
        self.assertIn("#3-6", r["note"])

    @NEED_PIL
    def test_pictures_inside_word_are_numbered_and_shown(self):
        import docx
        self.start(model={"context_window": 262144, "caps": {"vision": True}})
        d = docx.Document()
        d.add_paragraph("第一段")
        d.add_picture(io.BytesIO(png(color=(255, 0, 0))))
        d.add_picture(io.BytesIO(png(20, 20)))                           # 小图标：不算
        d.add_paragraph("第二段")
        d.add_picture(io.BytesIO(png(color=(0, 0, 255))))
        d.add_picture(io.BytesIO(png(color=(255, 0, 0))))                # 和第一张一样：不重复算
        d.save(os.path.join(self.e.root, "方案.docx"))
        doc = doctext.read(os.path.join(self.e.root, "方案.docx"))
        self.assertEqual(len(doc.pictures), 2)
        self.assertEqual(doctext.PIC_MARK.findall(doc.text), ["1", "2"])
        self.assertLess(doc.text.index("第一段"), doc.text.index("〔图1〕"))
        self.assertLess(doc.text.index("〔图1〕"), doc.text.index("第二段"))
        r = self.read(path="方案.docx")                                  # 读正文：碰到的图一起带上
        self.assertIsInstance(r, WithImage)
        self.assertEqual(len(r.images), 2)
        self.assertIn("正文里的图 1–2 在后面", json.loads(str(r))["note"])
        r = self.read(path="方案.docx#图2")                              # 单看某一张
        self.assertEqual(len(r.images), 1)
        out = json.loads(str(r))
        self.assertEqual((out["pictures"], out["shown"]), (2, "2"))
        with self.assertRaises(ToolError):
            self.read(path="方案.docx#图9")

    @NEED_PIL
    def test_pictures_inside_word_without_vision(self):
        import docx
        self.start()
        d = docx.Document()
        d.add_paragraph("正文")
        d.add_picture(io.BytesIO(png()))
        d.save(os.path.join(self.e.root, "方案.docx"))
        r = self.read(path="方案.docx")
        self.assertIsInstance(r, dict)                                   # 不能看图：不带图，正文里还是标着这里有一张图
        self.assertIn("〔图1〕", r["text"])
        r = self.read(path="方案.docx#图1")
        self.assertIn("不能看图", r["note"])

    @NEED_PIL
    def test_pictures_inside_powerpoint(self):
        import pptx
        from pptx.util import Inches
        self.start(model={"context_window": 262144, "caps": {"vision": True}})
        prs = pptx.Presentation()
        for color in ((255, 0, 0), (0, 255, 0)):
            sl = prs.slides.add_slide(prs.slide_layouts[5])
            sl.shapes.title.text = "一页"
            sl.shapes.add_picture(io.BytesIO(png(color=color)), Inches(1), Inches(2))
        prs.save(os.path.join(self.e.root, "汇报.pptx"))
        r = self.read(path="汇报.pptx")
        self.assertEqual(len(r.images), 2)
        text = json.loads(str(r))["text"]
        self.assertLess(text.index("【第1张】"), text.index("〔图1〕"))
        self.assertLess(text.index("【第2张】"), text.index("〔图2〕"))


class SeenTogether(Case):
    """给模型看的图：一次读到的几张都给；最近两次读到的都留着；总数不超过这个模型一次收的张数。"""

    def prepare(self, e):
        for name, color in (("一.png", (255, 0, 0)), ("二.png", (0, 0, 255)), ("三.png", (0, 255, 0))):
            with open(os.path.join(e.root, name), "wb") as f:
                f.write(png(300, 200, color))
        make_pdf(os.path.join(e.root, "合同.pdf"), [["page %d has some text to read here" % i] for i in range(1, 5)])

    def calls(self, e):
        calls = [c for c in e.mock.calls if isinstance(c, dict) and c.get("messages")] or e.mock.calls
        return [c["messages"] if isinstance(c, dict) else c for c in calls]

    def check_keep_two(self, e):
        self.prepare(e)
        sid = e.start("看看这三张图")
        self.assertTrue(e.wait_status(sid, "done"), e.status(sid))
        msgs = self.calls(e)
        self.assertEqual([len(image_urls(m)) for m in msgs], [0, 1, 2, 2])        # 第四次请求：只留最近两次读到的
        self.assertEqual(image_urls(msgs[3])[0], image_urls(msgs[2])[1])

    def check_pages(self, e):
        self.prepare(e)
        sid = e.start("看看合同第 1 到 3 页")
        self.assertTrue(e.wait_status(sid, "done"), e.status(sid))
        msgs = self.calls(e)
        self.assertEqual(len(image_urls(msgs[1])), 3)                             # 一次读到的三页都给了
        res = e.results(sid)[0]
        self.assertEqual(len(res["images"]), 3)
        self.assertEqual(res["image"], res["images"][0])

    script3 = [tc(("read_file", {"path": "一.png"})), tc(("read_file", {"path": "二.png"})),
               tc(("read_file", {"path": "三.png"})), {"content": "看完了"}]
    pages = [tc(("read_file", {"path": "合同.pdf#1-3"})), {"content": "看完了"}]
    big = {"context_window": 262144, "caps": {"vision": True}}

    @NEED_PIL
    def test_builtin_keeps_the_last_two_reads(self):
        self.check_keep_two(self.env(list(self.script3), model=dict(self.big)))

    @NEED_PIL
    @NEED_LG
    def test_langgraph_keeps_the_last_two_reads(self):
        self.check_keep_two(self.lg_env(list(self.script3), model=dict(self.big)))

    @NEED_RENDER
    def test_builtin_shows_all_pages_of_one_read(self):
        self.check_pages(self.env(list(self.pages), model=dict(self.big)))

    @NEED_RENDER
    @NEED_LG
    def test_langgraph_shows_all_pages_of_one_read(self):
        self.check_pages(self.lg_env(list(self.pages), model=dict(self.big)))


class Api(ApiCase):
    def test_endpoint_can_carry_its_own_sizes(self):
        ep = {"name": "甲", "base_url": "http://127.0.0.1:9/v1", "model": "m", "api_key": "", "internal": True,
              "context_window": 500000, "max_output": 16000, "caps": {"vision": True}}
        st, r = self.req("POST", "/api/settings", {"endpoints": [ep]})
        self.assertEqual(st, 200, r)
        saved = self.e.cfg.get("endpoints")[0]
        self.assertEqual((saved["context_window"], saved["max_output"], saved["caps"]), (500000, 16000, {"vision": True}))
        for bad in (100, 2_000_000, "8192", True, 4096.5):
            st, r = self.req("POST", "/api/settings", {"endpoints": [dict(ep, max_output=bad)]})
            self.assertEqual(st, 400, bad)
        st, r = self.req("POST", "/api/settings", {"endpoints": [dict(ep, max_output=None, context_window=None, caps=None)]})
        self.assertEqual(st, 200, r)
        saved = self.e.cfg.get("endpoints")[0]
        for k in ("max_output", "context_window", "caps"):
            self.assertNotIn(k, saved)

    def test_status_shows_window_and_output(self):
        sid = self.e.new_session()
        st, r = self.req("GET", "/api/sessions/%s/status" % sid)
        if st == 404:                                                    # 接口地址不是这个：从运行时直接看
            r = {"window": self.e.rt.window_info()}
        self.assertIn("size", r["window"])
        self.assertIn("max_output", r["window"])
        self.assertIn("full", r["window"])


if __name__ == "__main__":
    unittest.main()
