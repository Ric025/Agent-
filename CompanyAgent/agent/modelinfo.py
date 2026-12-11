"""常见模型的上下文大小（版本 34）：模型服务自己不报的时候，按模型的名字认。

起因：用户用的是 DeepSeek V4.1 Flash（多模态，上下文 100 万），程序里显示不出上下文大小——很多模型服务
（各家云上的接口、公司自己的网关）的模型列表里不带这个数，我们就按设置里的 32,768 算。结果是：一次只读几千字、
很早就开始压缩对话，"读文件这么费劲"。

这里是一张按名字认的表。先后：模型自己写的（设置里填的）> 模型服务报的 > 这张表 > 全局默认。
表里的数是各家公开文档上写的上限；同一个名字自己部署时可能开得更小——那种情况模型服务一般会报，
没报而且装不下时，程序会从报错里学到真正的上限（capability.learn_overflow）。

只列有把握的；认不出来就返回 None，不猜。"""
from __future__ import annotations
import re

# (名字里要有的样子, 上下文大小)。从上往下第一个对上的算数，所以具体的写在前面。
KNOWN = (
    # DeepSeek：V4、V4.1 一代是 100 万；更早的是 128K
    (r"deepseek[-_/. ]?v?4", 1_000_000),
    (r"deepseek", 128_000),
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
