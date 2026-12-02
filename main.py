import asyncio
import hashlib
from collections import deque
import random
import time

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .core.config import ReactConfig
from .core.emoji import name_of, pick, resolve
from .core.llm_pick import LLMPicker
from .core.picker import chosen, decide
from .core.sender import ReactSender

# 时间桶：各 bot 收到同一条消息/通知的时间可能有零点几秒差异
_TIME_BUCKET = 10
# 给 LLM 看的常用表情名
_LLM_HINT_NAMES = (
    "赞、爱心、玫瑰、笑哭、doge、托腮、暗中观察、吃瓜、抱拳、OK、鼓掌、比心、捂脸、委屈、喵喵、"
    "太阳、月亮、666、贴贴、打call、裂开、偷感、摸鱼、我酸了、收到、敬礼、🔥、✨、🍞、🎉"
)


class TiebiaoqingPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = ReactConfig(config)
        self.sender = ReactSender()
        self.picker = LLMPicker(context, self.cfg)
        self._last_passerby: dict[tuple[str, str], float] = {}
        self._tasks: set[asyncio.Task] = set()
        # 排查用：最近几条消息的路过贴判断
        self._trace: deque = deque(maxlen=12)
        self._seen = 0

    async def terminate(self):
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

    # ========= 工具 =========

    @staticmethod
    def _plain_text(event: AiocqhttpMessageEvent) -> str:
        """取消息里的纯文本（各 bot 看到的一样，用来算共享骰子）"""
        parts = []
        for seg in getattr(event.message_obj, "message", None) or []:
            if type(seg).__name__ == "Plain":
                parts.append(str(getattr(seg, "text", "") or ""))
        text = "".join(parts).strip()
        return text or str(event.message_str or "").strip()

    @staticmethod
    def _event_time(event: AiocqhttpMessageEvent) -> int:
        raw = getattr(event.message_obj, "raw_message", None)
        ts = None
        if isinstance(raw, dict):
            ts = raw.get("time")
        if not ts:
            ts = getattr(event.message_obj, "timestamp", None)
        try:
            return int(ts) if ts else int(time.time())
        except (TypeError, ValueError):
            return int(time.time())

    def _cd_ok(self, table: dict, key: tuple[str, str], cd: float) -> bool:
        last = table.get(key)
        return last is None or time.monotonic() - last >= cd

    def _schedule(self, client, self_id: str, gid: str, mid, emoji_id: str, why: str):
        delay = random.uniform(self.cfg.delay_min, self.cfg.delay_max)

        async def run():
            try:
                await asyncio.sleep(delay)
                ok = await self.sender.react(client, self_id, gid, mid, emoji_id)
                if ok:
                    logger.info(f"[贴表情] {why}：群 {gid} 贴了「{name_of(emoji_id)}」")
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"[贴表情] {why}失败: {e}")

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ========= 事件入口 =========

    # 优先级要高：消息合并插件会把普通群消息先缓存再 stop_event，排在它后面就永远收不到。
    # 本插件只看不拦，不会 stop 普通消息，排在前面不影响其他插件。
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.ALL, priority=100000)
    async def on_event(self, event: AiocqhttpMessageEvent):
        if not self.cfg.enabled:
            return

        raw = getattr(event.message_obj, "raw_message", None)
        if isinstance(raw, dict) and raw.get("post_type") == "notice":
            if raw.get("notice_type") in ("group_msg_emoji_like", "reaction"):
                event.stop_event()
                self._on_reaction_notice(event, raw)
            return

        self._on_group_message(event)

    # ----- 普通群消息：路过贴 -----

    def _note(self, text: str, reason: str):
        snippet = (text or "[非文字]").replace("\n", " ")[:12]
        self._trace.append((time.strftime("%H:%M:%S"), snippet, reason))
        if self.cfg.debug_log:
            logger.info(f"[贴表情][排查] 「{snippet}」→ {reason}")

    def _on_group_message(self, event: AiocqhttpMessageEvent):
        gid = str(event.get_group_id() or "")
        if not gid:
            return
        self._seen += 1
        text = self._plain_text(event)
        if not self.cfg.group_allowed(gid):
            return self._note(text, "不在生效群")

        self_id = str(event.get_self_id())
        sender = str(event.get_sender_id())
        # 所有消息都算：群友、其他 bot、唤醒本 bot 的、本 bot 自己发的
        if sender in self.cfg.ignore_ids:
            return self._note(text, "发送人在不贴名单")
        if self.cfg.in_quiet_hours():
            return self._note(text, "安静时段")
        if self.cfg.skip_wake and getattr(event, "is_at_or_wake_command", False):
            return self._note(text, "唤醒本bot的消息，已设置跳过")

        mid = getattr(event.message_obj, "message_id", None)
        if mid in (None, "", 0, "0"):
            return self._note(text, "拿不到消息ID")
        if self.sender.already(self_id, mid):
            return self._note(text, "这条已经贴过")

        # 路过贴：全群共享骰子决定贴不贴、谁来贴
        key = (self_id, gid)
        if not self._cd_ok(self._last_passerby, key, self.cfg.passerby_cd):
            left = self.cfg.passerby_cd - (time.monotonic() - self._last_passerby[key])
            return self._note(text, f"冷却中，还剩{left:.0f}秒")
        digest = hashlib.md5(text.encode("utf-8")).hexdigest()[:12]
        seed = f"msg|{gid}|{sender}|{self._event_time(event) // _TIME_BUCKET}|{digest}"
        ok, reason = decide(
            seed,
            self_id,
            self.cfg.peer_ids,
            self.cfg.passerby_prob,
            self.cfg.passerby_max,
        )
        if not ok:
            return self._note(text, "没轮到：" + reason)
        self._last_passerby[key] = time.monotonic()
        self._note(text, "选中：" + reason)

        # 选中后：一部分交给模型读内容挑表情，其余随机
        if text and random.random() < self.cfg.llm_ratio:
            self._schedule_llm(event, self_id, gid, mid, text)
            return
        emoji_id = pick(self.cfg.pool)
        if emoji_id:
            self._schedule(event.bot, self_id, gid, mid, emoji_id, "路过贴·随机")

    def _schedule_llm(self, event, self_id: str, gid: str, mid, text: str):
        delay = random.uniform(self.cfg.delay_min, self.cfg.delay_max)
        pool_ids = [eid for eid, _ in self.cfg.pool]
        sender_name = ""
        try:
            sender_name = str(event.get_sender_name() or "")
        except Exception:
            pass
        if str(event.get_sender_id()) == self_id:
            sender_name = "你自己"

        async def run():
            try:
                started = time.monotonic()
                emoji_id = await self.picker.pick(event, text, sender_name, pool_ids)
                how = "路过贴·模型"
                if emoji_id is None or emoji_id in self.cfg.reserved:
                    emoji_id, how = pick(self.cfg.pool), "路过贴·模型失败改随机"
                # 模型本身就要花时间，只补足剩下的延迟
                await asyncio.sleep(max(0.0, delay - (time.monotonic() - started)))
                if emoji_id and await self.sender.react(event.bot, self_id, gid, mid, emoji_id):
                    logger.info(f"[贴表情] {how}：群 {gid} 贴了「{name_of(emoji_id)}」")
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"[贴表情] 模型路过贴失败: {e}")

        task = asyncio.create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ----- 别人贴了表情：跟贴 -----

    @staticmethod
    def _added_emojis(raw: dict) -> list[str]:
        if raw.get("notice_type") == "reaction":  # Lagrange 风格
            if raw.get("sub_type") == "add" and raw.get("code") is not None:
                return [str(raw["code"])]
            return []
        is_add = raw.get("is_add")
        if is_add is False:
            return []
        out = []
        for like in raw.get("likes") or []:
            if not isinstance(like, dict) or like.get("emoji_id") is None:
                continue
            count = like.get("count", 1)
            if is_add is True or (isinstance(count, int) and count > 0):
                out.append(str(like["emoji_id"]))
        return out

    def _on_reaction_notice(self, event: AiocqhttpMessageEvent, raw: dict):
        gid = str(raw.get("group_id") or "")
        if not gid or not self.cfg.group_allowed(gid):
            return
        self_id = str(raw.get("self_id") or event.get_self_id())
        operator = str(raw.get("user_id") or raw.get("operator_id") or "")
        # 自己贴的、同伴 bot 贴的都不跟，这样不会 bot 之间互相接力
        if not operator or operator == self_id:
            return
        if operator in self.cfg.peer_ids or operator in self.cfg.ignore_ids:
            return
        if self.cfg.in_quiet_hours():
            return

        mid = raw.get("message_id")
        ts = int(raw.get("time") or time.time())
        for emoji_id in self._added_emojis(raw)[:1]:
            if emoji_id in self.cfg.reserved:
                continue  # 保留表情（如欠费的「可怜」）不跟
            if self.sender.already(self_id, mid, emoji_id):
                continue
            seed = f"like|{gid}|{operator}|{emoji_id}|{ts // _TIME_BUCKET}"
            if chosen(
                seed,
                self_id,
                self.cfg.peer_ids,
                self.cfg.follow_prob,
                self.cfg.follow_max,
                exclude={operator},
            ):
                self._schedule(event.bot, self_id, gid, mid, emoji_id, "跟贴")

    # ========= 管理员测试命令 =========

    @staticmethod
    def _target_message_id(event: AiocqhttpMessageEvent):
        """命令引用了别的消息就贴那条，否则贴命令本身"""
        for seg in getattr(event.message_obj, "message", None) or []:
            if type(seg).__name__ == "Reply" and getattr(seg, "id", None):
                return seg.id
        return getattr(event.message_obj, "message_id", None)

    @staticmethod
    def _args(event: AiocqhttpMessageEvent, cmd: str) -> list[str]:
        text = str(event.message_str or "").strip().lstrip("/")
        if text.startswith(cmd):
            text = text[len(cmd):]
        return text.split()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("贴表情状态")
    async def cmd_react_status(self, event: AiocqhttpMessageEvent):
        """贴表情状态：看这个 bot 的关键配置，以及最近几条消息为什么贴/没贴"""
        event.stop_event()
        c = self.cfg
        self_id = str(event.get_self_id())
        peers = c.peer_ids
        lines = [
            f"【{c.character}】QQ {self_id}",
            f"总开关：{'开' if c.enabled else '关'}　路过贴概率：{c.passerby_prob}　最多几个bot：{c.passerby_max}",
            f"冷却：{c.passerby_cd:.0f}秒　模型比例：{c.llm_ratio}　跳过唤醒消息：{'是' if c.skip_wake else '否'}",
            f"同伴名单：{len(peers)} 个" + ("（单bot模式）" if not (peers - {self_id}) else "")
            + ("" if not peers or self_id in peers else "　⚠ 名单里没有自己"),
            f"表情池：{len(c.pool)} 个　生效群：{'全部' if not c.groups else '、'.join(sorted(c.groups))}",
            f"启动以来收到群消息：{self._seen} 条",
            "最近的判断：" if self._trace else "最近的判断：还没有（插件一条群消息都没收到的话，先查 AstrBot 是否把普通消息转给了插件）",
        ]
        for t, snippet, reason in list(self._trace)[-8:]:
            lines.append(f"{t}「{snippet}」{reason}")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("贴表情测试")
    async def cmd_react_test(self, event: AiocqhttpMessageEvent):
        """贴表情测试 [表情...]：把表情池（或指定的表情）挨个贴到这条消息上，报告成败"""
        event.stop_event()
        gid = str(event.get_group_id() or "")
        if not gid:
            yield event.plain_result("请在群里用这个命令。")
            return
        args = self._args(event, "贴表情测试")
        if args:
            items = [(a, resolve(a)) for a in args]
        else:
            items = [(name_of(eid), eid) for eid, _ in self.cfg.pool]
        mid = self._target_message_id(event)
        self_id = str(event.get_self_id())
        ok, bad = [], []
        for label, eid in items:
            if eid is None:
                bad.append(f"{label}（不认识或不在贴表情面板里）")
                continue
            if eid in self.cfg.reserved:
                bad.append(f"{label}（保留表情，不贴）")
                continue
            if self.sender.already(self_id, mid, eid):
                bad.append(f"{label}（这条消息上已经贴过了）")
                continue
            if await self.sender.react(event.bot, self_id, gid, mid, eid):
                ok.append(f"{label}({eid})")
            else:
                bad.append(f"{label}({eid})")
            await asyncio.sleep(1.0)
        lines = [f"角色：{self.cfg.character}，共测 {len(items)} 个"]
        lines.append("接口返回成功：" + ("、".join(ok) if ok else "无"))
        lines.append("失败：" + ("、".join(bad) if bad else "无"))
        lines.append("提示：接口返回成功但消息上没出现的，说明不在 QQ 白名单里，建议从表情池删掉。")
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("贴表情")
    async def cmd_react(self, event: AiocqhttpMessageEvent):
        """贴表情 [表情]：给这条命令（或它引用的消息）贴一个表情，不填就从表情池随机"""
        event.stop_event()
        gid = str(event.get_group_id() or "")
        if not gid:
            yield event.plain_result("请在群里用这个命令。")
            return
        args = self._args(event, "贴表情")
        if args:
            eid = resolve(args[0])
            if eid is None:
                yield event.plain_result(f"不认识「{args[0]}」，或者它不在贴表情面板里。")
                return
        else:
            eid = pick(self.cfg.pool)
        if eid in self.cfg.reserved:
            yield event.plain_result(f"「{name_of(eid)}」是保留表情，本插件不贴。")
            return
        mid = self._target_message_id(event)
        ok = await self.sender.react(event.bot, str(event.get_self_id()), gid, mid, eid)
        if not ok:
            yield event.plain_result(f"「{name_of(eid)}」({eid}) 没贴上，详情看日志。")

    # ========= LLM 工具 =========

    @filter.llm_tool(name="react_emoji")
    async def llm_react_emoji(self, event: AiocqhttpMessageEvent, emoji: str):
        """
        给用户刚发的这条消息贴一个表情回应（就像在 QQ 里长按消息贴表情）。适合想表达态度但不必多说的时候，也可以贴完再正常回复。
        Args:
            emoji(string): 表情名字，例如 赞、爱心、玫瑰、笑哭、doge、托腮、暗中观察、吃瓜、抱拳、OK、鼓掌、比心、捂脸、委屈、喵喵、太阳、月亮、666、贴贴、打call、裂开、偷感、摸鱼、我酸了；也可以直接给一个 emoji 字符，如 🔥 ✨ 🍞 🎉
        """
        if not self.cfg.enabled or not self.cfg.llm_tool_enabled:
            return "现在不能贴表情。"
        gid = str(event.get_group_id() or "")
        if not gid:
            return "私聊里不能贴表情。"
        emoji_id = resolve(emoji)
        if emoji_id is None:
            return f"没有「{emoji}」这个表情，可以用：{_LLM_HINT_NAMES}。"
        if emoji_id in self.cfg.reserved:
            return f"「{emoji}」这个表情不能用，换一个，可以用：{_LLM_HINT_NAMES}。"
        mid = getattr(event.message_obj, "message_id", None)
        ok = await self.sender.react(event.bot, str(event.get_self_id()), gid, mid, emoji_id)
        if not ok:
            return "这次没贴上，不用再试，直接正常回复就好。"
        return f"已经给这条消息贴上了「{name_of(emoji_id)}」。回复里不用提到贴表情这件事。"

