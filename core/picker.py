# core/picker.py
"""
多 bot 协调：决定"这条消息哪几个 bot 来贴"

难点：协议端（NapCat 等）通常只把"贴在 bot 自己消息上的表情"上报给 bot，
bot 之间看不到彼此给别人的消息贴了什么，没法"看到有人贴了就放弃"。

所以这里不靠观察，靠"大家算出同一个答案"：
1. 共享骰子：用所有 bot 都看得到、而且一模一样的信息（群号、发送人、消息时间、内容）算哈希，
   得到同一个随机数，决定这条消息"贴不贴"（概率 = prob）。
2. 共享名额：再用同一个种子算出这次有几个名额（1 ~ max_bots）。
3. 共享排序：同伴 bot 名单 + 自己组成花名册，按同一个种子排序，排在名额内的 bot 出手。

每个 bot 独立计算，但结果天然一致：要么没人贴，要么正好 1 ~ max_bots 个 bot 贴。
同伴名单为空时（单 bot 场景），退化成普通的独立随机。
"""

from __future__ import annotations

import hashlib
import random


def hash_unit(text: str) -> float:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def chosen(
    seed: str,
    self_id: str,
    peers: set[str],
    prob: float,
    max_bots: int,
    exclude: set[str] | None = None,
) -> bool:
    """这个 bot 是否被选中出手"""
    if prob <= 0:
        return False
    exclude = exclude or set()

    others = peers - {self_id}
    if not others:
        # 单 bot：普通独立随机
        return random.random() < prob

    roster = (peers | {self_id}) - exclude
    if self_id not in roster:
        return False

    if hash_unit(seed) >= prob:
        return False

    quota = 1 + int(hash_unit(f"{seed}|quota") * max(1, max_bots))
    order = sorted(roster, key=lambda qq: hash_unit(f"{seed}|{qq}"))
    return order.index(self_id) < quota


def decide(
    seed: str,
    self_id: str,
    peers: set[str],
    prob: float,
    max_bots: int,
) -> tuple[bool, str]:
    """和 chosen 一样的判断，额外返回原因，方便排查"""
    if prob <= 0:
        return False, "概率为 0"
    others = peers - {self_id}
    if not others:
        roll = random.random()
        if roll < prob:
            return True, f"单bot模式 骰子{roll:.2f}<{prob}"
        return False, f"单bot模式 骰子{roll:.2f}≥{prob}"
    roster = peers | {self_id}
    roll = hash_unit(seed)
    if roll >= prob:
        return False, f"共享骰子{roll:.2f}≥{prob}"
    quota = 1 + int(hash_unit(f"{seed}|quota") * max(1, max_bots))
    order = sorted(roster, key=lambda qq: hash_unit(f"{seed}|{qq}"))
    rank = order.index(self_id)
    head = "、".join(order[:quota])
    if rank < quota:
        return True, f"排第{rank + 1}/{len(order)}，名额{quota}"
    return False, f"排第{rank + 1}/{len(order)}，名额{quota}（轮到 {head}）"
