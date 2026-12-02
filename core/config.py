# core/config.py
from __future__ import annotations

from datetime import datetime

from astrbot.api import logger

from .emoji import parse_pool

# 没选角色、也没填自定义表情池时用的通用池
GENERIC_POOL = ["赞", "爱心", "笑哭", "doge", "托腮", "暗中观察", "吃瓜", "鼓掌"]


def _parse_table(lines) -> dict[str, list[str]]:
    """'甲木=甲,老甲,牢甲' → {'甲木': ['甲', '老甲', '牢甲']}"""
    table: dict[str, list[str]] = {}
    for raw in lines or []:
        text = str(raw).strip()
        if "=" not in text:
            continue
        key, _, value = text.partition("=")
        items = [v.strip() for v in value.replace("，", ",").split(",") if v.strip()]
        if key.strip():
            table[key.strip()] = items
    return table


def _id_set(items) -> set[str]:
    out = set()
    for raw in items or []:
        text = str(raw).strip()
        if text.lstrip("-").isdigit():
            out.add(text)
    return out


class ReactConfig:
    """插件配置的只读包装，热重载时 AstrBot 会重建插件，所以这里只在启动时解析一次"""

    def __init__(self, cfg: dict):
        self.raw = cfg
        self.enabled: bool = bool(cfg.get("enabled", True))
        self.debug_log: bool = bool(cfg.get("debug_log", False))
        self.character: str = str(cfg.get("character", "自定义") or "自定义")
        self.groups: set[str] = _id_set(cfg.get("groups"))
        self.peer_ids: set[str] = _id_set(cfg.get("peer_ids"))
        self.ignore_ids: set[str] = _id_set(cfg.get("ignore_ids"))
        self.delay_min: float = max(0.0, float(cfg.get("delay_min", 1.0) or 0))
        self.delay_max: float = max(self.delay_min, float(cfg.get("delay_max", 6.0) or 0))
        self.quiet = self._parse_quiet(str(cfg.get("quiet_hours", "") or ""))

        # 保留表情：留给别的插件当信号用（比如 bill 欠费贴「可怜」），本插件任何情况下都不贴
        self.reserved: set[str] = {
            eid for eid, _ in parse_pool(cfg.get("reserved_emojis", ["可怜"]))
        }
        self.skip_wake: bool = bool(cfg.get("skip_wake_msgs", False))

        # 表情池：自定义 > 角色预设 > 通用，并剔除保留表情
        def clean(items):
            return [(e, w) for e, w in parse_pool(items) if e not in self.reserved]

        custom = clean(cfg.get("emoji_pool"))
        presets = _parse_table(cfg.get("pool_table"))
        if custom:
            self.pool = custom
        elif self.character in presets and clean(presets[self.character]):
            self.pool = clean(presets[self.character])
        else:
            self.pool = clean(GENERIC_POOL)

        p = cfg.get("passerby", {}) or {}
        self.passerby_prob = float(p.get("prob", 0.05) or 0)
        self.passerby_max = max(1, int(p.get("max_bots", 2) or 1))
        self.passerby_cd = float(p.get("cd", 30) or 0)
        self.llm_ratio = float(p.get("llm_ratio", 0.5) or 0)
        self.llm_provider_id = str(p.get("llm_provider_id", "") or "").strip()
        self.llm_bill_sender = bool(p.get("llm_bill_sender", False))
        self.llm_template = str(p.get("llm_template", "") or "")

        f = cfg.get("follow", {}) or {}
        self.follow_prob = float(f.get("prob", 0.3) or 0)
        self.follow_max = max(1, int(f.get("max_bots", 2) or 1))

        self.llm_tool_enabled = bool((cfg.get("llm_tool", {}) or {}).get("enabled", True))

        logger.info(
            f"[贴表情] 角色={self.character} "
            f"表情池={len(self.pool)}个 同伴bot={len(self.peer_ids)}个"
        )

    # ========= 辅助 =========

    @staticmethod
    def _parse_quiet(text: str):
        text = text.replace("：", ":").replace("~", "-").replace("～", "-").strip()
        if "-" not in text:
            return None
        try:
            a, b = (s.strip() for s in text.split("-", 1))
            ha, ma = (int(x) for x in a.split(":"))
            hb, mb = (int(x) for x in b.split(":"))
            return ha * 60 + ma, hb * 60 + mb
        except Exception:
            logger.warning(f"[贴表情] 安静时段格式不对，已忽略：{text}")
            return None

    def in_quiet_hours(self) -> bool:
        if not self.quiet:
            return False
        start, end = self.quiet
        now = datetime.now()
        cur = now.hour * 60 + now.minute
        if start <= end:
            return start <= cur < end
        return cur >= start or cur < end  # 跨午夜

    def group_allowed(self, group_id: str) -> bool:
        return not self.groups or group_id in self.groups
