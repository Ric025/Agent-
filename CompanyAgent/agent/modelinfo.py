"""常见模型的上下文大小（版本 34）：模型服务自己不报的时候，按模型的名字认。

这里描述公开型号的参考值。自部署服务的实际窗口、视觉和工具能力均可不同，所以这张表排在"服务报的"后面，
认出来的数还要过 model.context_use_max 这道封顶。版本 37 起自己部署的模型默认也按这张表认
（capability.use_catalog）；某个模型不想按名字认，在它的卡片上选"仅按服务或手填"。

这里是一张按名字认的表。先后：模型自己写的（设置里填的）> 模型服务报的 > 这张表 > 全局默认。
表里的数是各家公开文档上写的上限；同一个名字自己部署时可能开得更小——那种情况模型服务一般会报，
没报而且装不下时，程序会从报错里学到真正的上限（capability.learn_overflow）。

只列有把握的；认不出来就返回 None，不猜。"""
from __future__ import annotations
import re

# (名字里要有的样子, 上下文大小)。从上往下第一个对上的算数，所以具体的写在前面。
KNOWN = (
    # 不把包含 deepseek 的私有别名、OCR 模型、未知版本当成公开的对话型号。
    # 末尾可以带发布日期那样的一串数字（deepseek-ai/DeepSeek-V4.1-Flash-1017），别的后缀不认。
    (r"^(?:deepseek-ai/)?deepseek[-_]v4(?:\.1)?[-_](?:flash|pro)(?:[-_]\d{3,8})?$", 1_000_000),
    (r"^(?:deepseek-ai/)?deepseek[-_](?:chat|reasoner|v3(?:\.\d)?|r1)$", 128_000),
    # OpenAI
    (r"gpt-?(5\.[4-9]|[6-9])", 1_050_000),
    (r"gpt-?5", 400_000),
    (r"gpt-?4\.1", 1_047_576),
    (r"gpt-?4o|gpt-?4-turbo", 128_000),
    (r"(^|[/:_-])o[34](-mini|-pro)?($|[-_:])", 200_000),
    # Anthropic
    (r"claude.*(fable|mythos|opus|sonnet)[-_ ]?5", 1_000_000),
    (r"claude", 200_000),
    # Google
    (r"gemini", 1_048_576),
    # 通义千问：云上的 Max / Plus / Flash / Turbo / Long 是 100 万；开源权重各不相同，不猜
    (r"qwen[-_ ]?long", 1_000_000),
    (r"qwen[-_ ]?3\.[5-9][-_ ]?(max|plus|flash|turbo)|qwen[-_ ]?(max|plus|flash|turbo)", 1_000_000),
    # 智谱
    (r"glm[-_ ]?5\.[2-9]", 1_000_000),
    (r"glm[-_ ]?(5|4\.[5-9])", 200_000),
    (r"glm[-_ ]?4", 128_000),
    # 月之暗面
    (r"kimi[-_ ]?k3", 1_048_576),
    (r"kimi[-_ ]?k2", 256_000),
    (r"moonshot-v1-128k", 128_000),
    (r"moonshot-v1-32k", 32_000),
    (r"moonshot-v1-8k", 8_000),
    # 其他
    (r"minimax[-_ ]?m3", 1_000_000),
    (r"grok[-_ ]?4\.1", 2_000_000),
    (r"grok[-_ ]?4", 256_000),
)
_COMPILED = tuple((re.compile(p), n) for p, n in KNOWN)


def known_context(model):
    """按模型名认上下文大小。认不出来返回 None。"""
    name = str(model or "").strip().lower()
    if not name:
        return None
    for rx, n in _COMPILED:
        if rx.search(name):
            return n
    return None
