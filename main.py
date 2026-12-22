from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.star import Context, Star, register
from astrbot.api import logger
from astrbot.api.message_components import Plain, Image, At, AtAll, File, Reply, BaseMessageComponent
import asyncio
import copy
import fnmatch
import uuid
import time
from astrbot.api.platform import AstrBotMessage
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.star_handler import star_handlers_registry
from astrbot.api import AstrBotConfig

from . import quote


# 图片只在文本中占位；实际图片数据通过 Image 组件交给 AstrBot。
async def recognize_image_content(image: Image) -> str:
    # 不把本地路径、签名 URL 或 base64 内容写进提示词和日志。
    return "[图片]"


async def snapshot_component(component: BaseMessageComponent) -> BaseMessageComponent:
    """在原事件结束前保存图片字节，避免合并时引用已被清理的临时文件。"""
    cloned = copy.deepcopy(component)
    if isinstance(component, Image):
        try:
            encoded = await component.convert_to_base64()
        except Exception as exc:
            logger.warning(f"图片缓存失败: {type(exc).__name__}")
            encoded = ""
        if not encoded:
            # 不能因为一张图就把整条退回原流程，否则它和正在等的那批会各回复一遍。
            # 网络图片留给核心再试一次，本地临时图等到合并时已经没了，用文字占位。
            source = component.url or component.file or ""
            return cloned if source.startswith(("http://", "https://")) else Plain("[图片]")
        cloned.file = f"base64://{encoded}"
        # convert_to_file_path 优先使用 url，不能留下原来的临时路径。
        cloned.url = None
        cloned.path = None
    elif isinstance(component, Reply) and component.chain:
        cloned.chain = [await snapshot_component(part) for part in component.chain]
    return cloned


# 文件内容识别接口
async def recognize_file_content(file: File) -> str:
    """
    识别文件内容并返回描述信息
    根据文件URL和名称生成文件描述
    """
    file_url = getattr(file, 'url', '') or getattr(file, 'file_', '') or getattr(file, 'file', '')
    file_name = getattr(file, 'name', '') or '未知文件'
    
    if file_url:
        # 从URL中提取文件名（如果name为空）
        if not file_name or file_name == '未知文件':
            try:
                import urllib.parse
                parsed_url = urllib.parse.urlparse(file_url)
                # 尝试从URL参数中获取文件名
                if 'fname=' in parsed_url.query:
                    fname_param = urllib.parse.parse_qs(parsed_url.query).get('fname', [''])[0]
                    if fname_param:
                        file_name = urllib.parse.unquote(fname_param)
                elif parsed_url.path:
                    file_name = parsed_url.path.split('/')[-1] or '未知文件'
            except Exception:
                pass
    
    return f"[文件:{file_name}]({file_url})" if file_url else f"[文件:{file_name}]"


DUPLICATE_SECONDS = 60


class MessageBuffer:
    def __init__(self, context=None):
        self.buffer_pool: dict[str, dict] = {}
        self.lock = asyncio.Lock()
        self.interval_time = 3
        self.initial_delay = 0.5  # 新增初始强制延迟
        self.context = context
        self._merged_keys: dict[tuple, float] = {}  # 最近合并过的消息，防止平台重复上报

    @staticmethod
    def message_key(event: AstrMessageEvent) -> tuple | None:
        msg_id = str(getattr(event.message_obj, "message_id", "") or "")
        if not msg_id:
            return None
        return (str(event.get_self_id()), str(event.get_group_id() or ""),
                str(event.get_sender_id()), msg_id)

    def is_duplicate(self, event: AstrMessageEvent) -> bool:
        """同一条消息一分钟内又来一次。登记和检查一起做，两条同时到也只放行一条。"""
        now = time.time()
        self._merged_keys = {
            k: t for k, t in self._merged_keys.items() if now - t < DUPLICATE_SECONDS
        }
        key = self.message_key(event)
        if key is None:
            return False
        if key in self._merged_keys:
            return True
        self._merged_keys[key] = now
        return False

    def forget(self, event: AstrMessageEvent) -> None:
        self._merged_keys.pop(self.message_key(event), None)

    def drop_group_records(self, entries: list[dict]) -> None:
        """AstrBot 的群聊上下文已经逐条记过这批原消息，合并后的又会再记一条。
        把逐条的撤掉，不然模型会在群聊记录和提问里各看到一遍。"""
        ids = {e["event"].get_extra("_group_context_record_id") for e in entries} - {None}
        if not ids or not self.context:
            return
        try:
            for star in self.context.get_all_stars():
                group_context = getattr(getattr(star, "star_cls", None), "group_chat_context", None)
                if group_context is None:
                    continue
                umo = entries[-1]["event"].unified_msg_origin
                records = group_context.raw_records.get(umo)
                record_ids = group_context._record_ids.get(umo)
                if not records or not record_ids or len(records) != len(record_ids):
                    continue
                for i in range(len(record_ids) - 1, -1, -1):
                    if record_ids[i] in ids:
                        del records[i]
                        del record_ids[i]
        except Exception as exc:
            logger.debug(f"整理群聊上下文失败，不影响合并: {exc}")

    def get_session_id(self, event: AstrMessageEvent) -> str:
        # 同一个人给不同平台实例发图时，不能共享同一个合并缓存。
        return f"{event.unified_msg_origin}:{event.get_sender_id()}"

    async def add_component(
        self, event: AstrMessageEvent, component: BaseMessageComponent
    ) -> None:
        await self.add_components(event, [component])

    async def add_components(
        self, event: AstrMessageEvent, components: list[BaseMessageComponent],
        should_wake: bool | None = None,
    ) -> None:
        sid = self.get_session_id(event)
        async with self.lock:
            # 整条消息准备成功才入缓存，失败时不留下半条消息。
            snapshots = [await snapshot_component(comp) for comp in components]
            if sid not in self.buffer_pool:
                self.buffer_pool[sid] = {
                    "entries": [],
                    "timer": None,
                    "event": event,
                    "delay_task": None,
                }
            if should_wake is None:
                should_wake = bool(event.is_at_or_wake_command)
            # 每条原消息单独存一份，这样撤回某一条时可以只把它摘掉。
            # 唤醒属于整个批次，结算时按剩下的消息重新判断。
            self.buffer_pool[sid]["entries"].append({
                "id": str(getattr(event.message_obj, "message_id", "") or ""),
                "self_id": str(event.get_self_id()),
                "components": snapshots,
                "wake": bool(should_wake),
                "event": event,
            })
            # Reset timer
            if self.buffer_pool[sid]["timer"]:
                self.buffer_pool[sid]["timer"].cancel()
                try:
                    await self.buffer_pool[sid]["timer"]
                except asyncio.CancelledError:
                    pass
            if self.buffer_pool[sid]["delay_task"]:
                self.buffer_pool[sid]["delay_task"].cancel()
                try:
                    await self.buffer_pool[sid]["delay_task"]
                except asyncio.CancelledError:
                    pass
            self.buffer_pool[sid]["delay_task"] = asyncio.create_task(
                self._wait_and_start_merge(sid)
            )
            self.buffer_pool[sid]["event"] = event

    async def _wait_and_start_merge(self, sid: str) -> None:
        await asyncio.sleep(self.initial_delay)
        async with self.lock:
            if sid in self.buffer_pool:
                if self.buffer_pool[sid]["timer"]:
                    self.buffer_pool[sid]["timer"].cancel()
                    try:
                        await self.buffer_pool[sid]["timer"]
                    except asyncio.CancelledError:
                        pass
                self.buffer_pool[sid]["timer"] = asyncio.create_task(
                    self._wait_and_merge(sid)
                )

    async def _wait_and_merge(self, sid: str) -> None:
        await asyncio.sleep(self.interval_time)
        async with self.lock:
            buf = self.buffer_pool.get(sid)
            if not buf:
                return
            entries = buf.get("entries", [])
            if not entries:
                self.buffer_pool.pop(sid, None)
                return
            # 以最后一条还没撤回的消息作为新事件的模板。
            event = entries[-1]["event"]
            should_wake = any(e["wake"] for e in entries)
            msg_ids = [e["id"] for e in entries if e["id"]]
            # 只合并缓存副本，不修改原消息的 Plain 或 Image 组件。
            components = []
            for entry in entries:
                for component in entry["components"]:
                    component = copy.copy(component)
                    if (
                        isinstance(component, Plain)
                        and components
                        and isinstance(components[-1], Plain)
                    ):
                        components[-1].text += f"，{component.text}"
                    else:
                        components.append(component)
            if not event or not components:
                self.buffer_pool.pop(sid, None)
                return
            if not should_wake:
                # 普通群聊/仅引用只短暂缓存，用于同一用户随后的唤醒消息。
                # 没有有效唤醒就直接释放，绝不把 Reply 再送回内置唤醒检查。
                self.buffer_pool.pop(sid, None)
                return
            merged_str_parts = []
            for comp in components:
                if isinstance(comp, Plain):
                    merged_str_parts.append(comp.text.strip())
                elif isinstance(comp, Image):
                    # 调用图片识别接口
                    merged_str_parts.append(await recognize_image_content(comp))
                elif isinstance(comp, At):
                    # 保留At信息的文本表示
                    merged_str_parts.append(f"@{comp.qq}")
                elif isinstance(comp, AtAll):
                    merged_str_parts.append("@all")
                elif isinstance(comp, File):
                    # 调用文件识别接口
                    merged_str_parts.append(await recognize_file_content(comp))
                elif isinstance(comp, Reply):
                    # 引用正文及图片由原样保留的 Reply 组件提供。
                    merged_str_parts.append("[引用消息]")
            merged_str = " ".join(merged_str_parts)
            if not merged_str.strip():
                self.buffer_pool.pop(sid, None)
                return
            logger.info(f"合并多媒体消息: {merged_str[:50]}...")
            try:
                new_message_obj = AstrBotMessage()
                new_message_obj.type = event.message_obj.type
                new_message_obj.self_id = event.message_obj.self_id
                new_message_obj.session_id = event.message_obj.session_id
                new_message_obj.group_id = getattr(event.message_obj, "group_id", "")
                new_message_obj.sender = event.message_obj.sender
                # 保留平台原始消息结构，不能用普通字符串覆盖引用等元数据。
                new_message_obj.raw_message = copy.deepcopy(event.message_obj.raw_message)
                new_message_obj.message_str = merged_str
                new_message_obj.message = components
                new_message_obj.timestamp = int(time.time())
                # 用最后一条的真实编号，核心的引用回复、贴表情这些功能才找得到原消息。
                new_message_obj.message_id = entries[-1]["id"]
                event_args = {
                    "message_str": merged_str,
                    "message_obj": new_message_obj,
                    "platform_meta": event.platform_meta,
                    "session_id": event.session_id,
                }
                if hasattr(event, "bot"):
                    event_args["bot"] = event.bot
                new_event = type(event)(**event_args)
                new_event.is_wake = True
                # 保留权限和插件启用范围；不继承原事件的临时文件清理清单。
                for attr in ("role", "plugins_name"):
                    if hasattr(event, attr):
                        setattr(new_event, attr, copy.deepcopy(getattr(event, attr)))
                new_event.is_at_or_wake_command = should_wake
                if hasattr(new_event, "set_extra"):
                    new_event.set_extra("is_combined_message", True)
                    new_event.set_extra("combine_authorized_wake", should_wake)
                    # 撤回同步插件靠它把回复和原消息对上。
                    new_event.set_extra("combined_message_ids", msg_ids)
                    # 智能引用靠它挑出最值得引用的那条。
                    new_event.set_extra("combined_said", [
                        quote.Said(e["id"], quote.plain_text(e["components"]), quote.sent_time(e["event"]))
                        for e in entries
                    ])
                if self.context:
                    self.drop_group_records(entries)
                    self.context.get_event_queue().put_nowait(new_event)
                    logger.info("已将合并的多媒体消息推入事件队列以供LLM处理。")
                else:
                    logger.error("无法推送合并消息，因为Context丢失。")
            except Exception as e:
                logger.error(f"创建或推送合并多媒体消息事件失败: {e}", exc_info=True)
            finally:
                self.buffer_pool.pop(sid, None)

    async def remove_message(self, self_id: str, msg_id: str) -> bool:
        """撤回的消息如果还在等待合并，就把它从这一批里摘掉，其余照常合并。"""
        async with self.lock:
            for sid, buf in list(self.buffer_pool.items()):
                entries = buf.get("entries", [])
                kept = [
                    e for e in entries
                    if not (e["id"] == msg_id and e["self_id"] == self_id)
                ]
                if len(kept) == len(entries):
                    continue
                buf["entries"] = kept
                if not kept:
                    # 整批都撤光了，直接作废，不再回复。
                    for key in ("timer", "delay_task"):
                        task = buf.get(key)
                        if task:
                            task.cancel()
                    self.buffer_pool.pop(sid, None)
                return True
        return False

    async def shutdown(self) -> None:
        async with self.lock:
            for sid, buf in list(self.buffer_pool.items()):
                for key in ("timer", "delay_task"):
                    task = buf.get(key)
                    if task:
                        task.cancel()
                        try:
                            await task
                        except asyncio.CancelledError:
                            pass
            self.buffer_pool.clear()


@register("combine_messages", "合并消息", "合并连发的消息，挑着引用回复", "2.6.1")
class CombineMessagesPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.message_buffer = MessageBuffer(context)  # 改为实例属性
        self._last_said: dict[str, str] = {}  # 每个人最近发的一条消息，用来判断后面有没有新话
        self._just_quoted: dict[str, bool] = {}  # 上一次回复有没有引用，避免条条都引用
        self._sync_settings()

    def _number(self, key: str, default: float, low: float, high: float) -> float:
        try:
            return min(max(float(self.config.get(key, default)), low), high)
        except (TypeError, ValueError):
            return default

    def _sync_settings(self) -> None:
        """每次都读后台的最新设置"""
        self.enabled = bool(self.config.get("enabled", True))
        self.interval_time = self._number("interval_time", 3, 0.1, 60)
        self.initial_delay = self._number("initial_delay", 0.5, 0, 10)
        self.message_buffer.interval_time = self.interval_time
        self.message_buffer.initial_delay = self.initial_delay

    def _save_setting(self, key: str, value) -> None:
        """指令改的设置写回后台，重启后也还在"""
        self.config[key] = value
        self.config.save_config()
        self._sync_settings()

    async def initialize(self):
        self.message_buffer.context = self.context
        logger.info("消息合并插件已初始化")

    async def shutdown(self):
        await self.message_buffer.shutdown()

    async def terminate(self):
        # AstrBot 重载/卸载插件时释放尚未结算的图片快照和定时任务。
        await self.shutdown()

    def has_explicit_group_wake(self, event: AstrMessageEvent) -> bool:
        """只认本条正文的唤醒前缀/顶层 @，绝不把引用链当作唤醒来源。"""
        config = self.context.get_config(umo=event.unified_msg_origin)
        messages = event.message_obj.message
        # waking_check 已从 event.message_str 移除唤醒词，原始 message_str 仍保留。
        original_text = (event.message_obj.message_str or "").strip()
        # 被引用语音的转写可能被核心追加进 message_str，只允许顶层正文提供前缀。
        body_text = "".join(comp.text for comp in messages if isinstance(comp, Plain)).strip()
        prefixes = config.get("wake_prefix", [])
        if isinstance(prefixes, str):
            prefixes = [prefixes]
        first_at_other = bool(
            messages and isinstance(messages[0], At)
            and str(messages[0].qq) not in (str(event.get_self_id()), "all")
        )
        if not first_at_other and any(
            isinstance(prefix, str) and original_text.startswith(prefix) and body_text.startswith(prefix)
            for prefix in prefixes
        ):
            # 空前缀意味着用户主动配置了无前缀唤醒，遵循该设置。
            return True
        ignore_at_all = config.get("platform_settings", {}).get("ignore_at_all", False)
        return any(
            (isinstance(comp, At) and str(comp.qq) == str(event.get_self_id()))
            or (isinstance(comp, AtAll) and not ignore_at_all)
            for comp in messages
        )

    def get_all_command_names(self) -> set[str]:
        # ---- 安全初始化，防止未经过 __init__ 时访问报错 ----
        if not hasattr(self, "_command_names_cache"):
            self._command_names_cache = set()
            self._command_names_cache_time = 0
            self._command_names_cache_ttl = 60
        # -----------------------------------------------
        now = time.time()
        if (
            self._command_names_cache
            and now - self._command_names_cache_time < self._command_names_cache_ttl
        ):
            return self._command_names_cache
        command_names = set()
        try:
            for star in self.context.get_all_stars():
                if not getattr(star, "activated", False):
                    continue
                module_path = getattr(star, "module_path", None)
                for handler in star_handlers_registry:
                    if getattr(handler, "handler_module_path", None) != module_path:
                        continue
                    for f in getattr(handler, "event_filters", []):
                        if isinstance(f, CommandFilter):
                            command_names.update([f.command_name, *(f.alias or ())])
                            break
                        elif isinstance(f, CommandGroupFilter):
                            command_names.update([f.group_name, *(f.alias or ())])
                            break
        except Exception as e:
            logger.error(f"获取命令名失败: {e}")
        # 实时读取最新配置
        extra_commands = set(self.config.get("extra_commands", ["llm"]))
        command_names.update(extra_commands)
        self._command_names_cache = command_names
        self._command_names_cache_time = now
        return command_names

    def _matches_command(self, text: str, command_patterns: set[str]) -> bool:
        text = (text or "").strip()
        if not text:
            return False

        first_token = text.split()[0]
        candidates = {text.casefold(), first_token.casefold()}

        for pattern in command_patterns:
            pattern = str(pattern or "").strip()
            if not pattern:
                continue
            pattern_norm = pattern.casefold()
            has_wildcard = any(ch in pattern_norm for ch in "*?[")

            for candidate in candidates:
                if has_wildcard:
                    if fnmatch.fnmatchcase(candidate, pattern_norm):
                        return True
                elif candidate == pattern_norm:
                    return True
        return False

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("combine_on")
    async def enable_combine(self, event: AstrMessageEvent):
        self._save_setting("enabled", True)
        logger.info("已开启消息合并功能")
        try:
            await event.send(MessageChain([Plain("已开启消息合并功能")]))
        except Exception as e:
            logger.error(f"回复消息失败: {e}")
            yield event.plain_result("已开启消息合并功能")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("combine_off")
    async def disable_combine(self, event: AstrMessageEvent):
        self._save_setting("enabled", False)
        logger.info("已关闭消息合并功能")
        try:
            await event.send(MessageChain([Plain("已关闭消息合并功能")]))
        except Exception as e:
            logger.error(f"回复消息失败: {e}")
            yield event.plain_result("已关闭消息合并功能")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("combine_interval")
    async def set_interval(self, event: AstrMessageEvent):
        try:
            args = event.message_str.split()
            if len(args) > 1:
                interval = float(args[1])
                interval = min(max(interval, 0.1), 10)
                self._save_setting("interval_time", interval)
                response = f"已设置消息合并间隔为 {interval} 秒"
            else:
                response = f"当前消息合并间隔为 {self.interval_time} 秒"

            logger.info(response)
            try:
                await event.send(MessageChain([Plain(response)]))
            except Exception as e:
                logger.error(f"回复消息失败: {e}")
                yield event.plain_result(response)
        except Exception as e:
            error_msg = f"设置失败: {str(e)}"
            logger.error(error_msg)
            try:
                await event.send(MessageChain([Plain(error_msg)]))
            except Exception as e2:
                logger.error(f"回复消息失败: {e2}")
                yield event.plain_result(error_msg)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("combine_delay")
    async def set_delay(self, event: AstrMessageEvent):
        try:
            args = event.message_str.split()
            if len(args) > 1:
                delay = float(args[1])
                delay = min(max(delay, 0.1), 2)
                self._save_setting("initial_delay", delay)
                response = f"已设置初始强制延迟为 {delay} 秒"
            else:
                response = (
                    f"当前初始强制延迟为 {getattr(self, 'initial_delay', 0.5)} 秒"
                )

            logger.info(response)
            try:
                await event.send(MessageChain([Plain(response)]))
            except Exception as e:
                logger.error(f"回复消息失败: {e}")
                yield event.plain_result(response)
        except Exception as e:
            error_msg = f"设置失败: {str(e)}"
            logger.error(error_msg)
            try:
                await event.send(MessageChain([Plain(error_msg)]))
            except Exception as e2:
                logger.error(f"回复消息失败: {e2}")
                yield event.plain_result(error_msg)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=200000)
    async def on_recall(self, event: AstrMessageEvent, *args, **kwargs):
        """撤回通知：把还在等待合并的那条消息摘掉。不 stop_event，留给撤回同步插件继续处理。"""
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, dict) or raw.get("post_type") != "notice":
            return
        if raw.get("notice_type") not in ("group_recall", "friend_recall"):
            return
        if not self.config.get("drop_recalled", True):
            return
        self_id = str(raw.get("self_id") or event.get_self_id())
        if str(raw.get("user_id")) == self_id:
            return
        msg_id = str(raw.get("message_id"))
        if await self.message_buffer.remove_message(self_id, msg_id):
            logger.info(f"撤回的消息已从合并缓存中移除: {msg_id}")

    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE | filter.EventMessageType.PRIVATE_MESSAGE
    )
    async def on_message(self, event: AstrMessageEvent, *args, **kwargs):
        if hasattr(event, "get_extra") and event.get_extra("is_combined_message"):
            # 二次入队会重新经过内置 Reply 唤醒检查，最终以本插件记录的授权为准。
            allowed = event.get_extra("combine_authorized_wake") is True
            event.is_at_or_wake_command = allowed
            if not allowed:
                event.stop_event()
            return
        self._sync_settings()
        self._last_said[self.message_buffer.get_session_id(event)] = str(event.message_obj.message_id or "")
        if (
            hasattr(event.message_obj, "message_id")
            and isinstance(event.message_obj.message_id, str)
            and event.message_obj.message_id.startswith("combined-")
        ) or not self.enabled:
            return

        should_wake = bool(event.is_at_or_wake_command)
        if not event.is_private_chat():
            try:
                should_wake = self.has_explicit_group_wake(event)
            except Exception as exc:
                logger.warning("无法检查群聊唤醒（%s），本条不触发合并回复。", type(exc).__name__)
                should_wake = False
            # 命令/前缀跳过合并和缓存失败的分支也不能沿用引用唤醒标记。
            # 已注册命令仍由核心选中的 handler 正常执行。
            event.is_at_or_wake_command = should_wake

        # 别的插件已经回过这条了，再合并推一次就会说两遍。
        result = event.get_result()
        if getattr(event, "_has_send_oper", False) or (result is not None and result.chain):
            return
        # 核心已经认出这是指令（别名、指令组都算），交给对应插件处理。
        if any(
            isinstance(f, (CommandFilter, CommandGroupFilter))
            for handler in event.get_extra("activated_handlers") or []
            for f in handler.event_filters
        ):
            return

        msg_text = event.message_str.strip()
        all_commands = self.get_all_command_names()
        first_token = msg_text.split()[0] if msg_text else ""

        # 实时读取 block_prefixes
        block_prefixes = tuple(
            self.config.get("block_prefixes", ["/", "!", "！", ".", "。", "#", "%"])
        )

        if (
            msg_text.startswith(block_prefixes)
            or self._matches_command(msg_text, all_commands)
            or "[SYS_PROMPT]" in msg_text
        ):
            logger.debug(f"跳过指令或特殊消息：{msg_text[:20]}...")
            return

        first_plain_text = ""
        for comp in getattr(event.message_obj, "message", []):
            if isinstance(comp, Plain) and comp.text and comp.text.strip():
                first_plain_text = comp.text.strip()
                break
        if (
            first_plain_text
            and (
                first_plain_text.startswith(block_prefixes)
                or self._matches_command(first_plain_text, all_commands)
            )
        ):
            logger.debug(f"跳过首个组件前缀或命令：{first_plain_text[:20]}...")
            return

        components_to_merge = []
        for comp in getattr(event.message_obj, "message", []):
            if isinstance(comp, Plain) and comp.text and comp.text.strip():
                plain_text = comp.text.strip()
                if plain_text.startswith(block_prefixes) or self._matches_command(plain_text, all_commands):
                    logger.debug(f"跳过组件前缀或命令：{plain_text[:20]}...")
                    continue
                components_to_merge.append(comp)
            elif isinstance(comp, (Image, At, AtAll, File, Reply)):
                components_to_merge.append(comp)

        if components_to_merge:
            if self.message_buffer.is_duplicate(event):
                logger.info(f"平台重复上报了同一条消息，已忽略: {event.message_obj.message_id}")
                event.stop_event()
                return
            try:
                await self.message_buffer.add_components(event, components_to_merge, should_wake)
            except Exception as exc:
                self.message_buffer.forget(event)
                # 不终止原事件，让 AstrBot 继续处理，避免合并失败时吞掉消息。
                logger.warning(
                    "消息合并缓存失败（%s），本条消息交回原流程处理。",
                    type(exc).__name__,
                )
                return
            logger.info(f"消息已缓存用于合并: {event.get_message_outline()[:30]}...")
            event.stop_event()

    @filter.on_decorating_result(priority=100000)
    async def smart_quote(self, event: AstrMessageEvent, *args, **kwargs):
        """模型的回复发出去之前，看看要不要引用用户的话"""
        cfg = self.config.get("quote_config") or {}
        result = event.get_result()
        if result is None or not result.is_llm_result():
            return
        if not cfg.get("enabled", True) or (
            not event.is_private_chat() and not cfg.get("include_group", False)
        ):
            # 引不引用听 AstrBot 的，只在合并过的一批里挑信息最多的那条来引用。
            batch = event.get_extra("combined_said")
            if batch:
                quote.install(event, lambda: quote.best_id(batch, cfg), follow_core=True)
            return
        said = event.get_extra("combined_said") or [quote.Said(
            str(event.message_obj.message_id or ""),
            quote.plain_text(event.message_obj.message),
            quote.sent_time(event),
        )]
        session = self.message_buffer.get_session_id(event)

        def decide() -> str:
            newer = self._last_said.get(session) not in (None, *(s.id for s in said))
            quote_id = quote.choose_quote(said, cfg, newer, self._just_quoted.get(session, False))
            self._just_quoted[session] = bool(quote_id)
            return quote_id

        quote.install(event, decide)
