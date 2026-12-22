"""智能引用：按隔了多久、说得多长、信息多不多，带点随机地决定要不要引用。只看规则，不调用模型。"""
import random
import re
import time
from dataclasses import dataclass

from astrbot.api import logger
from astrbot.api.message_components import At, Image, Plain, Reply

# 每一分信息量相当于多说了几个字，越大越爱引用
POINT_CHARS = {"少": 2, "中": 4, "多": 7}
NEWER_CHARS = 8  # 对方后面又说了别的，相当于多说这么多字
REPEAT_CHARS = 6  # 上一次回复刚引用过，这次的门槛提高这么多字
# 水消息隔了这么久才得到回复时还是引用一下，不然看不出在回哪句
STALE_SECONDS = 1800

_URL = re.compile(r"https?://\S+", re.I)
_LAUGH = re.compile(r"(?:哈|嘿|嘻|呵|嘎|啊|呜|嗷|额|呃|哦|噢|喔|嗯|唔|草|艹|6|w|h|z|e|m|o|k)+", re.I)
_FILLER = re.compile(
    r"(?:好的?|行|可以|收到|知道了?|是的?|对的?|不是|没有?|在吗?|早安?|晚安|午安|拜拜|谢谢|笑死|确实|真的|绝了|牛|来了|吧|呀|啦|了|嘛|呢|哇|诶|欸)+"
)
_QUESTION = re.compile(
    r"[?？]|为什么|为啥|怎么|怎样|如何|什么|啥|哪|谁|几[点个号次天]|多少|能不能|要不要|是不是|有没有|吗$"
)


@dataclass
class Said:
    """用户说的一条原消息"""
    id: str
    text: str
    time: float


def sent_time(event) -> float:
    """原消息的发送时间，优先用平台给的"""
    raw = getattr(event.message_obj, "raw_message", None)
    try:
        value = float(raw.get("time") or 0)
    except (AttributeError, TypeError, ValueError):
        value = 0
    return value or float(getattr(event.message_obj, "timestamp", 0) or time.time())


def plain_text(components) -> str:
    return " ".join(c.text.strip() for c in components if isinstance(c, Plain) and c.text).strip()


def _core(text: str) -> str:
    """去掉标点、表情和空白，只留真正的字"""
    return re.sub(r"[\W_]+", "", _URL.sub("", text))


def is_water(text: str) -> bool:
    """哈哈、嗯嗯、好的、纯表情这类没什么内容的话"""
    if _URL.search(text):
        return False
    core = _core(text)
    return len(core) <= 1 or bool(_LAUGH.fullmatch(core) or _FILLER.fullmatch(core))


def info_score(text: str) -> int:
    """信息密度：有链接加 2 分，有提问、有数字或英文、分了好几句各加 1 分"""
    clauses = [c for c in re.split(r"[，。！？；、,.!?;\n]+", _URL.sub("", text)) if len(_core(c)) >= 2]
    return (
        2 * bool(_URL.search(text))
        + bool(_QUESTION.search(text.strip()))
        + bool(re.search(r"\d{2,}|\d[点号月日块元个次%]|[A-Za-z]{3,}", _URL.sub("", text)))
        + (len(clauses) >= 3)
    )


def _chars_range(cfg):
    low, high = int(cfg.get("text_chars_min", 8)), int(cfg.get("text_chars_max", 30))
    return min(low, high), max(low, high)


def _best(said, cfg):
    """一批消息里信息最多的那条"""
    point = POINT_CHARS.get(cfg.get("sensitivity", "中"), 4)
    return max(said, key=lambda s: (not is_water(s.text), len(_core(s.text)) + point * info_score(s.text)))


def best_id(said, cfg) -> str:
    said = [s for s in said if s.id]
    return _best(said, cfg).id if said else ""


def choose_quote(said, cfg, newer=False, just_quoted=False, now=None, rng=random):
    """返回要引用的消息 ID，不引用返回空。said 是这次回复对应的一条或几条原消息，
    newer 表示这之后用户又发了别的话，just_quoted 表示上一次回复刚引用过。
    每次都重新抽一个字数门槛，所以话越长、信息越多越容易引用，但没有固定的界线"""
    said = [s for s in said if s.id]
    if not said:
        return ""
    now = time.time() if now is None else now
    # 合并过的一批里，挑信息最多的那条来判断
    point = POINT_CHARS.get(cfg.get("sensitivity", "中"), 4)
    best = _best(said, cfg)
    waited = now - max(s.time for s in said)
    if is_water(best.text):
        return best.id if waited >= STALE_SECONDS else ""
    if waited >= float(cfg.get("long_wait_seconds", 60)) * rng.uniform(0.7, 1.5):
        return best.id
    need = rng.uniform(*_chars_range(cfg)) + REPEAT_CHARS * bool(just_quoted)
    return best.id if len(_core(best.text)) + point * info_score(best.text) + NEWER_CHARS * bool(newer) >= need else ""


def install(event, decide, follow_core=False) -> None:
    """接管这次回复的引用：第一条文字或图片发出去之前才判断，之后的分段不再引用。
    核心自带的引用回复也在这里一起拿掉，由插件说了算。
    follow_core 为真时只换引用的对象，引不引用仍听核心的。"""
    if event.get_extra("smart_quote_installed"):
        return
    event.set_extra("smart_quote_installed", True)
    send = event.send
    own_id = str(getattr(event.message_obj, "message_id", "") or "")
    done = False

    async def send_with_quote(message):
        nonlocal done
        chain = getattr(message, "chain", None)
        if chain and all(isinstance(c, (Plain, Image, Reply, At)) for c in chain):
            core_quoted = any(isinstance(c, Reply) and str(c.id) in ("", own_id) for c in chain)
            chain = [c for c in chain if not (isinstance(c, Reply) and str(c.id) in ("", own_id))]
            if not done and any(isinstance(c, (Plain, Image)) for c in chain):
                done = True
                try:
                    quote_id = decide() if core_quoted or not follow_core else ""
                except Exception as e:
                    logger.warning(f"[消息合并] 判断是否引用时出错，这次不引用: {e}")
                    quote_id = ""
                if quote_id and not any(isinstance(c, Reply) for c in chain):
                    chain.insert(0, Reply(id=quote_id))
            message.chain = chain
        return await send(message)

    event.send = send_with_quote
