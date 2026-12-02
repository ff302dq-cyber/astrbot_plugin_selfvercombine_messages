# core/sender.py
from __future__ import annotations

import time

from astrbot.api import logger


def _norm_mid(message_id):
    """message_id 可能是负数（SnowLuma 用的是有符号 int32 哈希），不能当成非法值"""
    text = str(message_id).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    return message_id


class ReactSender:
    """调用协议端的贴表情接口，并记住已经贴过的，避免同一条消息重复贴"""

    TTL = 600  # 秒

    def __init__(self):
        self._done: dict[tuple[str, str, str], float] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        for k in [k for k, t in self._done.items() if now - t > self.TTL]:
            self._done.pop(k, None)

    def already(self, self_id: str, message_id, emoji_id: str | None = None) -> bool:
        self._prune()
        mid = str(message_id)
        if emoji_id is None:
            return any(k[0] == self_id and k[1] == mid for k in self._done)
        return (self_id, mid, emoji_id) in self._done

    async def react(self, client, self_id: str, group_id, message_id, emoji_id: str) -> bool:
        if message_id in (None, "", 0, "0"):
            return False
        mid = _norm_mid(message_id)
        key = (self_id, str(message_id), str(emoji_id))
        if key in self._done:
            return False
        self._done[key] = time.monotonic()

        # NapCat / LLOneBot / SnowLuma
        try:
            await client.call_action(
                "set_msg_emoji_like", message_id=mid, emoji_id=str(emoji_id), set=True
            )
            return True
        except Exception as e:
            first_err = e

        # Lagrange
        try:
            await client.call_action(
                "set_group_reaction",
                group_id=int(group_id),
                message_id=mid,
                code=str(emoji_id),
                is_add=True,
            )
            return True
        except Exception:
            pass

        self._done.pop(key, None)
        logger.warning(f"[贴表情] 贴表情失败 message_id={message_id} emoji={emoji_id}: {first_err}")
        return False
