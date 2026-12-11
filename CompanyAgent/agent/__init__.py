"""CompanyAgent 运行时：本机办公 Agent 的内核。"""
__version__ = "0.34.0"


def _quiet():
    """一引入这个包，就把第三方库往外上报的开关都关掉（LangSmith 的调用记录、Chroma 的使用统计……，见 agent/egress.py）。
    要早于引入 LangChain、Chroma，所以放在这里。"""
    import os
    from . import egress
    egress.harden_env(os.environ)


_quiet()
