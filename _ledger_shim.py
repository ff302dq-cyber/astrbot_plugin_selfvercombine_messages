"""话费小账本计费垫片（ledger patch）。没装话费小账本时，行为和原来完全一样。"""
import sys


class LedgerInsufficient(Exception):
    """发起人话费不足，这次不调用模型"""


def _ns():
    return sys.modules.get("astrbot_ledger")


async def billed_generate(context, event, kind, silent=False, **kwargs):
    """代替 context.llm_generate：先扣发起人的话费，不足时返回 None"""
    m = _ns()
    f = getattr(m, "billed_generate", None) if m else None
    if f:
        return await f(context, event, kind, silent=silent, **kwargs)
    return await context.llm_generate(**kwargs)


async def billed_text_chat(provider, event, kind, silent=False, **kwargs):
    """代替 provider.text_chat：先扣发起人的话费，不足时返回 None"""
    m = _ns()
    f = getattr(m, "billed_text_chat", None) if m else None
    if f:
        return await f(provider, event, kind, silent=silent, **kwargs)
    return await provider.text_chat(**kwargs)
