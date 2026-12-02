# core/llm_pick.py
"""让模型读消息内容，从候选表情里挑一个最合适的"""

from __future__ import annotations

import re

from astrbot.api import logger

from .._ledger_shim import billed_text_chat  # ledger patch
from .emoji import name_of, resolve

DEFAULT_TEMPLATE = (
    "群里{sender}刚发了一条消息，你要用 QQ 的「贴表情」功能给它一个回应，"
    "就像群友长按消息贴个表情那样，不用说话。\n"
    "消息：「{message}」\n"
    "候选表情：{candidates}\n"
    "按你的人设和消息内容，从候选表情里挑一个最贴切的。只输出这个表情本身，不要任何解释。"
)


class LLMPicker:
    def __init__(self, context, cfg):
        self.context = context
        self.cfg = cfg

    async def _persona(self, event) -> str:
        try:
            mgr = getattr(self.context, "persona_manager", None)
            if not mgr:
                return ""
            persona = await mgr.get_default_persona_v3(umo=event.unified_msg_origin)
            if isinstance(persona, dict):
                return str(persona.get("prompt", "") or "").strip()
        except Exception as e:
            logger.warning(f"[贴表情] 读取人设失败: {e}")
        return ""

    def _provider(self):
        pid = self.cfg.llm_provider_id
        try:
            if pid:
                provider = self.context.get_provider_by_id(pid)
                if provider:
                    return provider
                logger.warning(f"[贴表情] 找不到模型 {pid}，改用默认模型")
            return self.context.get_using_provider()
        except Exception as e:
            logger.warning(f"[贴表情] 获取模型失败: {e}")
            return None

    @staticmethod
    def _parse(text: str, candidates: dict[str, str]) -> str | None:
        """从模型输出里找出候选表情，找不到返回 None"""
        text = str(text or "").strip()
        if not text:
            return None
        cleaned = re.sub(r"[「」『』\"'“”‘’\[\]【】()（）:：。.,，!！/]", " ", text).strip()
        for token in [cleaned, *cleaned.split()]:
            eid = resolve(token)
            if eid in candidates.values():
                return eid
        # 输出里夹带了候选名字（长的先匹配，避免"哦"抢了"哦哟"）
        for label in sorted(candidates, key=len, reverse=True):
            if label in text:
                return candidates[label]
        return None

    async def pick(self, event, text: str, sender_name: str, pool_ids: list[str]) -> str | None:
        provider = self._provider()
        if not provider or not pool_ids:
            return None
        candidates = {name_of(eid): eid for eid in dict.fromkeys(pool_ids)}
        prompt = (
            (self.cfg.llm_template or DEFAULT_TEMPLATE)
            .replace("{sender}", sender_name or "有人")
            .replace("{message}", text[:300])
            .replace("{candidates}", "、".join(candidates))
        )
        kwargs = dict(prompt=prompt, system_prompt=await self._persona(event), contexts=[])
        try:
            if self.cfg.llm_bill_sender:
                # 走 bill：按消息发送人扣费，余额不足时返回 None
                resp = await billed_text_chat(provider, event, "react", silent=True, **kwargs)
            else:
                resp = await provider.text_chat(**kwargs)
        except Exception as e:
            logger.warning(f"[贴表情] 模型挑表情失败: {e}")
            return None
        if resp is None:
            return None
        out = str(getattr(resp, "completion_text", "") or "")
        eid = self._parse(out, candidates)
        if eid is None:
            logger.info(f"[贴表情] 模型回答「{out[:30]}」不在候选里，改为随机")
        return eid
