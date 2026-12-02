# core/emoji.py
"""表情名 → QQ 表情 ID 对照，以及表情池解析"""

from __future__ import annotations

import random

from astrbot.api import logger

# 常用 QQ 黄脸表情 ID（贴表情接口用的就是这套 ID）
# 已和 NapCat face_config.json 的编号核对过，并去掉了默认面板不显示的隐藏表情
FACE_IDS: dict[str, str] = {
    "惊讶": "0", "撇嘴": "1", "色": "2", "发呆": "3", "得意": "4",
    "流泪": "5", "害羞": "6", "闭嘴": "7", "睡": "8", "大哭": "9",
    "尴尬": "10", "发怒": "11", "调皮": "12", "呲牙": "13", "微笑": "14",
    "难过": "15", "酷": "16", "可爱": "21", "傲慢": "23", "饥饿": "24",
    "困": "25", "惊恐": "26", "流汗": "27", "憨笑": "28", "悠闲": "29",
    "奋斗": "30", "疑问": "32", "嘘": "33", "晕": "34", "敲打": "38",
    "再见": "39", "发抖": "41", "爱情": "42", "跳跳": "43", "拥抱": "49",
    "蛋糕": "53", "咖啡": "60", "玫瑰": "63", "爱心": "66", "太阳": "74",
    "月亮": "75", "赞": "76", "握手": "78", "胜利": "79", "飞吻": "85",
    "西瓜": "89", "冷汗": "96", "擦汗": "97", "抠鼻": "98", "鼓掌": "99",
    "坏笑": "101", "哈欠": "104", "委屈": "106", "可怜": "111", "抱拳": "118",
    "拳头": "120", "OK": "124", "挥手": "129", "喝彩": "144", "棒棒糖": "147",
    "茶": "171", "泪奔": "173", "无奈": "174", "卖萌": "175", "doge": "179",
    "笑哭": "182", "托腮": "212", 
    "捂脸": "264", "辣眼睛": "265", "哦哟": "266", "头秃": "267", "问号脸": "268",
    "暗中观察": "269", "emm": "270", "吃瓜": "271", "呵呵哒": "272", "我酸了": "273",
    "汪汪": "277", "敬礼": "282", "面无表情": "284", "摸鱼": "285", "期待": "294",
    "拜谢": "297", "喵喵": "307", "崇拜": "318", "比心": "319",
    "庆祝": "320", "生气": "326",
    # 扩充：编号取自 NapCat face_config.json，已排除隐藏表情
    "你真棒棒": "346", "收到": "428", "666": "356", "花朵脸": "337", "贴贴": "350",
    "偷笑": "20", "吃糖": "324", "狂笑": "283", "打call": "311", "耶": "355",
    "仔细分析": "314", "哦": "287", "坚强": "349", "牛啊": "299", "嫌弃": "323",
    "斜眼笑": "178", "魔鬼笑": "286", "菜汪": "317", "尊嘟假嘟": "354", "白眼": "22",
    "裂开": "357", "打招呼": "341", "无眼笑": "281", "我想开了": "338", "大怨种": "344",
    "偷感": "427", "求放过": "425", "拜托": "353", "睁眼": "289", "牛气冲天": "306",
    "摸锦鲤": "293", "举牌牌": "332", "咦": "352", "惊吓": "325",
}

# QQ 贴表情面板里的 emoji（贴表情只支持这一批，面板外的 emoji 贴不上）
ALLOWED_EMOJI = set(
    "😊😌😚😓😰😝😁😜☺😔😄😏😒😳😘😭😂💪👊👍👏👌🍜🍧🍞🍺🍻☕"
    "🍎🍓🍉🌹🎉💝✨💨💦🔥💤📫👧👦🐵🐮🐛🐳☀❓💗"
)

# 少量常用 emoji 别名（emoji 的 ID 是它的 Unicode 码位十进制）
EMOJI_ALIAS: dict[str, str] = {
    "火": "🔥", "闪光": "✨", "大拇指": "👍", "面包": "🍞", "礼花": "🎉",
    "粉心": "💗", "礼物心": "💝", "鲸鱼": "🐳", "晚安": "💤", "肌肉": "💪",
}


def resolve(token: str) -> str | None:
    """把 '赞' / '76' / '👍' / '火' 统一解析成贴表情用的 emoji_id 字符串"""
    token = str(token or "").strip()
    if not token:
        return None
    if token in FACE_IDS:
        return FACE_IDS[token]
    if token.lower() in {k.lower() for k in FACE_IDS}:
        for k, v in FACE_IDS.items():
            if k.lower() == token.lower():
                return v
    if token in EMOJI_ALIAS:
        token = EMOJI_ALIAS[token]
    if token.isdigit():
        return token
    # 单个 emoji 字符（去掉变体选择符后只剩一个字符）
    chars = [c for c in token if c not in "️‍"]
    if len(chars) == 1 and ord(chars[0]) > 0x2000:
        if chars[0] not in ALLOWED_EMOJI:
            logger.warning(f"[贴表情] {token} 不在 QQ 贴表情面板里，贴不上，已跳过")
            return None
        return str(ord(chars[0]))
    return None


def parse_pool(items) -> list[tuple[str, int]]:
    """解析表情池：每项是 '名字' 或 '名字*权重'，返回 [(emoji_id, 权重)]"""
    pool: list[tuple[str, int]] = []
    for raw in items or []:
        text = str(raw).strip()
        if not text:
            continue
        weight = 1
        if "*" in text:
            name, _, w = text.rpartition("*")
            if w.strip().isdigit():
                text, weight = name.strip(), max(1, int(w.strip()))
        eid = resolve(text)
        if eid is not None:
            pool.append((eid, weight))
    return pool


def pick(pool: list[tuple[str, int]]) -> str | None:
    if not pool:
        return None
    ids, weights = zip(*pool)
    return random.choices(ids, weights, k=1)[0]


def name_of(emoji_id: str) -> str:
    for k, v in FACE_IDS.items():
        if v == emoji_id:
            return k
    if emoji_id.isdigit() and int(emoji_id) > 0x2000:
        try:
            return chr(int(emoji_id))
        except ValueError:
            pass
    return emoji_id
