#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主动消息（定时任务 / send_message_to_user / context.send_message）分段与节奏接管器。

背景：
- AstrBot 的 Cron 主动唤醒（``AgentWakeupEvent(source="cron")``）与 ``background_task``
  在流水线中 ``emit_output=False``，强制模型通过 ``send_message_to_user`` 工具发消息；
- ``send_message_to_user`` 与插件定时器最终都调用 ``Context.send_message`` 直达
  ``platform.send_by_session``，不经过 ``on_decorating_result`` 与 ``RespondStage``；
- QQ（aiocqhttp）会把一条 ``MessageChain`` 里的所有 ``Plain`` 拼进同一个 OneBot 消息包，
  即使模型传了多个 ``plain`` 项用户看到的仍是一整条长气泡。

本模块方案：
- 插件级类级包装 ``Context.send_message``（普通回复走 ``event.send`` 不经过此方法，
  因此与普通回复分段/打字间隔天然互不重叠，热重载绝不叠加包装）；
- 用 AstrBot 在唤醒检查之前执行的全量 ``CustomFilter``（始终返回 False、不唤醒 LLM）
  记录每个 UMO 的最新人类消息时间与「明确找 Bot 说话（@ / 引用回复 / 唤醒词）」时间；
- 私聊插话：通过 ``asyncio.Event`` 唤醒立即停发剩余段（先写入未发摘要，再让新 LLM 回合
  在 ``on_llm_request`` 里通过 ``TextPart.mark_as_temp()`` 读到事实备注）；
- 群聊：普通未 @ 的闲聊不打断；有人 @Bot 或引用回复 Bot 时把剩余段合并成一条立即发完；
- 非文本保护：含语音/文件/视频/转发/卡片等链一律原样直发；纯文本达到阈值（默认 25 字）
  才切；带图消息按配置可把文字切好段发、图片作为最后一条发出。
"""

from __future__ import annotations

import asyncio
import contextvars
import time
from typing import Any, Protocol

from astrbot.api import logger
from astrbot.api.message_components import Plain

try:  # 真实 AstrBot 环境；极简测试桩可能只导出 Plain
    from astrbot.api.message_components import At, Image, Reply
except ImportError:  # pragma: no cover
    class At:  # type: ignore[no-redef]
        pass

    class Image:  # type: ignore[no-redef]
        pass

    class Reply:  # type: ignore[no-redef]
        pass

try:
    from astrbot.core.message.message_event_result import MessageChain
except ImportError:  # pragma: no cover - 极简测试桩兜底
    class MessageChain:  # type: ignore[no-redef]
        def __init__(self, chain: list[Any] | None = None) -> None:
            self.chain = list(chain or [])

try:
    from astrbot.core.platform.astr_message_event import current_message_event
except ImportError:  # pragma: no cover
    import contextvars as _cv

    current_message_event = _cv.ContextVar("fallback_current_message_event", default=None)

try:
    from astrbot.core.star.filter.custom_filter import CustomFilter
except ImportError:  # pragma: no cover - 极简测试桩兜底
    class CustomFilter:  # type: ignore[no-redef]
        def __init__(self, raise_error: bool = False, **kwargs: Any) -> None:
            self.raise_error = raise_error

try:
    from .typing_pacer import habitat_speed_scale
except ImportError:  # pragma: no cover
    from typing_pacer import habitat_speed_scale  # type: ignore[no-redef]

LOG = "[SmartSegment]"

# 防止我们自己的逐段原生发送再次进入包装器（存于核心 Context 类上，模块重复导入也共享）
_DEPTH_ATTR = "_ss_proactive_depth_var"
_STATE_ATTR = "_ss_proactive_state"

# 单次未发备注保留多久# 单次未发备注保留多久（秒）：覆盖门控重试、流式重建等延迟，过期自动清理
_UNSENT_NOTE_TTL_SECONDS = 300.0


class _PluginLike(Protocol):
    context: Any

    def _cfg(self, key: str, default: Any = None) -> Any: ...
    def _bool(self, key: str, default: bool) -> bool: ...
    def _int(self, key: str, default: int, low: int, high: int) -> int: ...
    async def _segment_with_jev(self, text: str) -> tuple[list[str], bool]: ...


class ProactiveActivityFilter(CustomFilter):
    """在唤醒检查前捕获所有人类消息活动时间；永远返回 False 不触发任何唤醒。"""

    def __init__(self, raise_error: bool = False, **kwargs: Any) -> None:
        super().__init__(raise_error=raise_error, **kwargs)

    def filter(self, event: Any, cfg_data: Any) -> bool:
        try:
            from astrbot.core.star.context import Context as CoreContext

            st = getattr(CoreContext, _STATE_ATTR, None)
            ctrl = st.get("active") if isinstance(st, dict) else None
            if ctrl is not None and getattr(ctrl, "_installed", False):
                ctrl.record_human_activity(event)
        except Exception:
            pass
        return False


class ProactiveDeliveryController:
    """管理 ``Context.send_message`` 包装、插话感知与未发内容临时备注。"""

    def __init__(self, plugin: _PluginLike) -> None:
        self._plugin = plugin
        self._installed = False
        self._last_human_ts: dict[str, float] = {}
        self._last_explicit_ts: dict[str, float] = {}
        self._last_send_finish_ts: dict[str, float] = {}
        self._unsent_notes: dict[str, tuple[float, str, bool]] = {}
        self._wake_events: dict[str, asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------ 生命周期

    def install(self) -> bool:
        """挂载 Context.send_message 包装（共享状态槽 + 深度防重入 + 安全卸载）。

        彻底避免与 voice_reply / AstrNa 等同样包装 Context.send_message 的插件在
        交错热重载时形成相互引用环（A 存 B、B 又回调 A）：
        - 共享 state 存在核心 ``Context`` 类上，模块即使被重复 import 也只共享一份 wrapper 与状态；
        - ``ContextVar`` 深度计数：进入本 wrapper 后 ``depth >= 1`` 的任何嵌套回调直接走原生底层发送
          ``direct_send``（不经过 ``Context.send_message`` 类属性），从根上杜绝无限递归；
        - 卸载时只有当 ``Context.send_message`` 当前确实还是本 wrapper 时才恢复类属性，
          绝不覆盖其它插件后续挂上的包装；卸载后残留的引用因 ``active=None`` 也只会做纯透传。
        """
        try:
            from astrbot.core.star.context import Context as CoreContext
        except Exception as exc:  # pragma: no cover
            logger.warning(f"{LOG} 无法导入核心 Context，主动消息分段未挂载: {exc}")
            return False

        import contextvars as _cv

        state = getattr(CoreContext, _STATE_ATTR, None)
        if not isinstance(state, dict) or not state.get("wrapper"):
            depth_var = _cv.ContextVar("smart_segment_ctx_send_depth", default=0)
            direct_send = self._make_direct_core_send()

            async def _wrapper(ctx_self: Any, session: Any, message_chain: Any) -> bool:
                st = getattr(CoreContext, _STATE_ATTR, None) or {}
                dvar = st.get("depth_var") or depth_var
                cur_depth = int(dvar.get(0) or 0)
                if cur_depth >= 1:
                    return await st["direct_send"](ctx_self, session, message_chain)
                tok = dvar.set(cur_depth + 1)
                try:
                    active = st.get("active")
                    down = st.get("downstream")
                    if active is None or not getattr(active, "_installed", False) or down is None or down is _wrapper:
                        return await st["direct_send"](ctx_self, session, message_chain)
                    try:
                        return await active.handle_send(
                            ctx_self, down, session, message_chain
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(f"{LOG} 主动消息分段异常，按原生方式直发: {exc}")
                        return await st["direct_send"](ctx_self, session, message_chain)
                finally:
                    dvar.reset(tok)

            state = {
                "depth_var": depth_var,
                "wrapper": _wrapper,
                "base": direct_send,
                "downstream": direct_send,
                "direct_send": direct_send,
                "active": None,
            }
            setattr(CoreContext, _STATE_ATTR, state)

        wrapper = state["wrapper"]
        direct_send = state["direct_send"]
        cur = CoreContext.send_message
        vr_orig = getattr(CoreContext, "_voice_reply_original_send", None)

        if vr_orig is wrapper:
            # voice_reply 外层包着我们：保持 voice_reply 在外（先整体处理语音，再把文字交给我们分段），
            # 我们作为其 original 时下游直接用 direct_send，绝不反调 voice_reply 形成回路。
            state["base"] = direct_send
            state["downstream"] = direct_send
            if cur is wrapper:
                # 当前类属性是我们的 wrapper 且 voice_reply 指向我们（外部曾覆盖类属性）：恢复为类属性原样直发由 voice 管
                pass
        else:
            if cur is wrapper:
                # 当前类属性已经是我们的 wrapper：保留原下游（若原下游自身也是本 wrapper 则降为 direct）
                down = state.get("downstream")
                if down is None or down is wrapper:
                    state["downstream"] = direct_send
            else:
                # 我们是新装到 Context.send_message 上：把当前的 cur 作为下游（如 voice_reply 在内层时保留其语音处理）
                state["base"] = cur
                state["downstream"] = cur if cur is not wrapper else direct_send
            CoreContext.send_message = wrapper  # type: ignore[method-assign]

        state["active"] = self
        self._direct_send = direct_send
        self._installed = True
        return True

    def uninstall(self) -> None:
        """摘除 active 指针；绝不盲目覆盖其它插件后来挂上的 Context.send_message。"""
        self._installed = False
        try:
            from astrbot.core.star.context import Context as CoreContext

            state = getattr(CoreContext, _STATE_ATTR, None)
            if not isinstance(state, dict):
                return
            active = state.get("active")
            if active is not None and active is not self:
                # 新实例已经接管，旧实例 terminate 只做自身标记清理，绝不碰共享状态
                return
            state["active"] = None
            direct_send = state["direct_send"]
            if CoreContext.send_message is state.get("wrapper"):
                target = state.get("base")
                if target is None or target is state["wrapper"]:
                    target = direct_send
                CoreContext.send_message = target  # type: ignore[method-assign]
            # 残留引用（如 voice_reply._voice_reply_original_send 还指着我们的 wrapper）一律纯透传
            state["downstream"] = direct_send
        except Exception as exc:  # pragma: no cover
            logger.debug(f"{LOG} 还原 Context.send_message 异常: {exc}")

    @staticmethod
    def _make_direct_core_send():
        """返回与原生 Context.send_message 等价的底层发送函数（不经过 Context.send_message 类属性）。"""

        async def _direct_core_send(core_context: Any, session: Any, message_chain: Any) -> bool:
            from astrbot.core.platform.astr_message_event import (
                MessageSesion,
                current_message_event,
                streaming_response_event,
            )
            from astrbot.core.platform.message_type import MessageType

            if isinstance(session, str):
                session = MessageSesion.from_str(session)
            for platform in core_context.platform_manager.platform_insts:
                if platform.meta().id != session.platform_name:
                    continue
                await platform.send_by_session(session, message_chain)
                try:
                    event = current_message_event.get()
                    if (
                        event is not None
                        and getattr(event, "_execution_active", False)
                        and getattr(message_chain, "chain", None)
                        and streaming_response_event.get() is not event
                    ):
                        event.trace.record(
                            "response_sent",
                            kind="response",
                            message=event._outline_chain(message_chain.chain),
                            component_types=[str(c.type) for c in message_chain.chain],
                            component_count=len(message_chain.chain),
                            message_type=message_chain.type,
                            target_umo=str(session),
                        )
                except Exception:
                    pass
                try:
                    settings = (
                        core_context.get_config(umo=str(session)).get("provider_ltm_settings", {})
                        if callable(getattr(core_context, "get_config", None))
                        else {}
                    )
                    if (
                        getattr(session, "message_type", None) == MessageType.GROUP_MESSAGE
                        and platform.meta().name != "webchat"
                        and settings.get("group_message_history_enable", False)
                        and getattr(core_context, "message_history_manager", None) is not None
                    ):
                        await core_context.message_history_manager.insert_message_chain(
                            platform_id=session.platform_id,
                            user_id=str(session),
                            message_chain=message_chain,
                            role="bot",
                            sender_id="bot",
                            sender_name="bot",
                            max_messages=max(
                                1,
                                int(settings.get("group_message_history_max_cnt", 700)),
                            ),
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"Failed to persist a proactive group message: {exc}")
                return True
            logger.warning(f"cannot find platform for session {str(session)}, message not sent")
            return False

        return _direct_core_send

    # ------------------------------------------------------------ 活动感知

    def _get_event(self, umo: str) -> asyncio.Event:
        ev = self._wake_events.get(umo)
        if ev is None:
            ev = asyncio.Event()
            self._wake_events[umo] = ev
        return ev

    def _get_lock(self, umo: str) -> asyncio.Lock:
        lk = self._locks.get(umo)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[umo] = lk
        return lk

    def record_human_activity(self, event: Any) -> None:
        """由 CustomFilter 同步调用；零 I/O、零唤醒。忽略程序唤醒/定时事件本身。"""
        try:
            if (
                getattr(event, "event_kind", "") == "agent_wakeup"
                or event.__class__.__name__ in ("AgentWakeupEvent", "CronMessageEvent")
                or getattr(event, "source", None) in ("cron", "background_task", "plugin")
            ):
                return
            get_pn = getattr(event, "get_platform_name", None)
            if callable(get_pn) and str(get_pn() or "") == "cron":
                return
        except Exception:
            pass
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        # 忽略 Bot 自己发出的消息回声
        try:
            sender_id = str(event.get_sender_id() or "")
            self_id = str(event.get_self_id() or "")
        except Exception:
            sender_id, self_id = "", ""
        if sender_id and self_id and sender_id == self_id:
            return

        now = time.time()
        self._last_human_ts[umo] = now
        if self._is_explicit_to_bot(event, self_id):
            self._last_explicit_ts[umo] = now

        ev = self._get_event(umo)
        ev.set()
        # 同一个 Event 在下一次等待前由具体 burst 自己 clear；为避免多等待者竞争，
        # 这里保留 Event 状态并在短暂 tick 后由读取方根据时间戳判断真实新旧。
        if len(self._last_human_ts) > 1024:
            oldest = sorted(self._last_human_ts.items(), key=lambda kv: kv[1])[:256]
            for k, _ in oldest:
                self._last_human_ts.pop(k, None)
                self._last_explicit_ts.pop(k, None)
                self._wake_events.pop(k, None)

    @staticmethod
    def _is_explicit_to_bot(event: Any, self_id: str) -> bool:
        try:
            if bool(getattr(event, "is_at_or_wake_command", False)):
                return True
        except Exception:
            pass
        msg_obj = getattr(event, "message_obj", None)
        comps = getattr(msg_obj, "message", None) or []
        for c in comps:
            try:
                if isinstance(c, At) and self_id and str(c.qq) == str(self_id):
                    return True
                if isinstance(c, Reply) and self_id and str(getattr(c, "sender_id", "") or "") == str(self_id):
                    return True
            except Exception:
                continue
        return False

    # ------------------------------------------------------------ 未发备注存取

    def _save_unsent_note(self, umo: str, remaining_texts: list[str], has_image: bool) -> None:
        text = "\n".join(t for t in remaining_texts if t.strip()).strip()
        self._unsent_notes[umo] = (time.time(), text, has_image)
        logger.info(
            f"{LOG} 主动消息因私聊插话停发 {len(remaining_texts)} 段"
            f"（含未发配图={has_image}），已暂存供下一轮 LLM 临时参考"
        )

    def clear_unsent_note(self, umo: str) -> None:
        """模型成功产出回复后清除备注，避免后续无关话题还重复附带。"""
        self._unsent_notes.pop(umo, None)

    def build_unsent_context_note(self, umo: str) -> str | None:
        """为 ``on_llm_request`` 生成临时备注文本（带 TTL，覆盖门控重发场景）。"""
        entry = self._unsent_notes.get(umo)
        if entry is None:
            return None
        ts, unsent_text, has_image = entry
        if time.time() - ts > _UNSENT_NOTE_TTL_SECONDS:
            self._unsent_notes.pop(umo, None)
            return None
        lines = [
            "<system_note>",
            "上一轮定时/主动消息被用户的新消息打断，只发出了前面一部分，后续内容尚未送达用户。",
        ]
        if unsent_text:
            preview = unsent_text if len(unsent_text) <= 600 else unsent_text[:600] + "…"
            lines.append(f"【用户尚未看到的后续文字】\n{preview}")
        if has_image:
            lines.append("【用户尚未收到的配图】还有一张配图未发出。")
        lines.extend(
            [
                "请优先自然回应用户当前的话：不要假装这些未发内容已经讲过，也不要突兀地把整篇旧内容原样重发；",
                "若用户追问、催更或话题顺承，可在合适时自然续讲或补发。",
                "</system_note>",
            ]
        )
        return "\n".join(lines)

    # ------------------------------------------------------------ 发送主流程

    def should_handle_session(self, umo_str: str, is_group: bool) -> bool:
        p = self._plugin
        if not p._bool("enable", True) or not p._bool("proactive_segment_enabled", True):
            return False
        if is_group and not p._bool("proactive_enable_in_groups", True):
            return False
        if not is_group and not p._bool("proactive_enable_in_private", True):
            return False
        return True

    async def _pass_through(self, orig_send: Any, core_context: Any, session: Any, message_chain: Any) -> bool:
        """向下游传递（走 voice_reply 的语音接管等），若下游指向自己或 None 则直接走原生底层发送。"""
        st = getattr(type(core_context), "_ss_proactive_state", None) or {}
        our_wrapper = st.get("wrapper")
        direct = st.get("direct_send") or getattr(self, "_direct_send", None)
        if orig_send is None or orig_send is our_wrapper or getattr(orig_send, "_ss_is_our_wrapper", False):
            if callable(direct):
                return await direct(core_context, session, message_chain)
        # voice_reply 的 _patched_send 会读 Context._voice_reply_original_send；若该指针指回我们的 wrapper，
        # 深度守卫（depth>=1 -> direct_send）会自动落地，不会形成循环。
        return await orig_send(core_context, session, message_chain)

    async def handle_send(
        self,
        core_context: Any,
        orig_send: Any,
        session: Any,
        message_chain: Any,
    ) -> bool:
        direct_send = getattr(self, "_direct_send", None) or orig_send
        chain_items = list(getattr(message_chain, "chain", None) or [])
        if not chain_items:
            return await self._pass_through(orig_send, core_context, session, message_chain)

        umo_str = str(session or "")
        if not umo_str:
            return await self._pass_through(orig_send, core_context, session, message_chain)
        is_group = "GroupMessage" in umo_str or getattr(getattr(session, "message_type", None), "value", "") == "GroupMessage"

        if not self.should_handle_session(umo_str, is_group):
            return await self._pass_through(orig_send, core_context, session, message_chain)

        # 含非纯文本/图片组件（语音、文件、视频、合并转发、卡片等）直接原样发送
        allowed_types = (Plain, At, Reply, Image)
        if any(not isinstance(c, allowed_types) for c in chain_items):
            return await self._pass_through(orig_send, core_context, session, message_chain)

        prefix_comps = [c for c in chain_items if isinstance(c, (At, Reply))]
        image_comps = [c for c in chain_items if isinstance(c, Image)]
        text_parts = [
            (c.text or "").strip()
            for c in chain_items
            if isinstance(c, Plain) and (c.text or "").strip()
        ]
        full_text = "\n".join(text_parts).strip()

        # V8 防二次分段：若本链文本正是本事件刚刚在 on_decorating_result 切好产出的结果，
        # 直接按原样交给下游发送（由内置 RespondStage 逐段发送），绝不再拼回全文重切/重问 Jev。
        try:
            cur_event = self._safe_current_event()
            done_texts = cur_event.get_extra("_smart_segment_done_texts", None) if cur_event is not None else None
            if isinstance(done_texts, list) and text_parts:
                remaining_done = list(done_texts)
                matched_all = True
                for tp in text_parts:
                    if tp in remaining_done:
                        remaining_done.remove(tp)
                    else:
                        matched_all = False
                        break
                if matched_all:
                    return await self._pass_through(orig_send, core_context, session, message_chain)
        except Exception:
            pass

        # 连续工具纯文本调用之间（20s 内）即使文本较短，也补一个打字衔接间隔避免零间隔连发
        if (
            full_text
            and not image_comps
            and self._should_pace_tool_chain(umo_str)
            and self._plugin._bool("proactive_pace_tool_chain", True)
        ):
            pace_ctx = {
                "scale": habitat_speed_scale(
                    self._safe_current_event(), self._plugin._bool("typing_habitat_sync", True)
                )
            }
            trans_delay = self._plugin._pacer.compute_interval(Plain(full_text[:30]), {**pace_ctx, "seen": 1})
            await self._sleep_or_wakeup(umo_str, trans_delay, interruptible=False)
            if True:
                ok_t = await orig_send(core_context, session, message_chain)
            if ok_t:
                self._last_send_finish_ts[umo_str] = time.time()
            return ok_t

        min_chars = self._plugin._int("proactive_min_chars", 25, 1, 500)
        if not full_text or len(full_text) < min_chars:
            # 短提醒或纯图：原样立即发出，不拆也不加打字延迟
            return await self._pass_through(orig_send, core_context, session, message_chain)

        if image_comps and not self._plugin._bool("proactive_split_with_image", True):
            return await self._pass_through(orig_send, core_context, session, message_chain)

        # 调用现有同款分段引擎
        pieces, _jev_used = await self._plugin._segment_with_jev(full_text)
        pieces = [p.strip() for p in (pieces or []) if p and p.strip()]
        if not pieces:
            return await self._pass_through(orig_send, core_context, session, message_chain)

        if not image_comps and len(pieces) <= 1 and not self._should_pace_tool_chain(umo_str):
            # 无需切分且不在连续工具连发窗口内：原样直发，零额外延迟（记录完成时间供后续连调检测）
            ok_single = await orig_send(core_context, session, message_chain)
            if ok_single:
                self._last_send_finish_ts[umo_str] = time.time()
            return ok_single

        # 同一 UMO 串行执行，防止两个工具并发交叉发送或互相清空 Event
        async with self._get_lock(umo_str):
            return await self._deliver_segments(
                core_context,
                orig_send,
                session,
                umo_str,
                is_group,
                prefix_comps,
                pieces,
                image_comps,
                direct_send=direct_send,
            )

    def _should_pace_tool_chain(self, umo: str) -> bool:
        if not self._plugin._bool("proactive_pace_tool_chain", True):
            return False
        last_ts = self._last_send_finish_ts.get(umo, 0.0)
        return last_ts > 0 and (time.time() - last_ts) < 20.0

    async def _sleep_or_wakeup(
        self, umo: str, delay: float, *, interruptible: bool = True, explicit_only: bool = False
    ) -> bool:
        """睡眠 delay 秒，返回是否被目标插话提前唤醒（True=被打断，False=未被打断）。"""
        if delay <= 0:
            return False
        if not interruptible:
            await asyncio.sleep(delay)
            return False

        loop = asyncio.get_running_loop()
        deadline = loop.time() + delay
        ev = self._get_event(umo)
        t0_wall = time.time()
        while True:
            ev.clear()
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(ev.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return False
            # 若是我关心的插话，让 WakingCheckStage 入口分发完成后再结束等待
            if not explicit_only:
                await asyncio.sleep(0.05)
                return True
            if self._last_explicit_ts.get(umo, 0.0) >= t0_wall:
                await asyncio.sleep(0.05)
                return True
            # 普通群友闲聊不中断，继续睡到 deadline

    async def _deliver_segments(
        self,
        core_context: Any,
        orig_send: Any,
        session: Any,
        umo_str: str,
        is_group: bool,
        prefix_comps: list[Any],
        pieces: list[str],
        image_comps: list[Any],
        *,
        direct_send: Any = None,
    ) -> bool:
        if direct_send is None:
            direct_send = getattr(self, "_direct_send", None) or orig_send
        pacer = self._plugin._pacer
        scale = habitat_speed_scale(
            self._safe_current_event(), self._plugin._bool("typing_habitat_sync", True)
        )
        pace_ctx: dict[str, Any] = {"seen": 0, "scale": scale}
        interrupt_mode = str(self._plugin._cfg("proactive_interrupt_mode", "smart") or "smart").strip().lower()
        interrupt_on = interrupt_mode != "off"

        # 连续工具调用之间的衔接延迟
        if self._should_pace_tool_chain(umo_str):
            trans_delay = pacer.compute_interval(Plain(pieces[0]), {"seen": 1, "scale": scale})
            woke = await self._sleep_or_wakeup(
                umo_str, trans_delay, interruptible=interrupt_on, explicit_only=is_group
            )
            if woke and not is_group:
                self._save_unsent_note(umo_str, pieces, bool(image_comps))
                return True

        sent_any_text = False
        for i, piece in enumerate(pieces):
            delay = pacer.compute_interval(Plain(piece), pace_ctx)
            woke = await self._sleep_or_wakeup(
                umo_str, delay, interruptible=interrupt_on, explicit_only=is_group
            )

            if woke:
                if not is_group:
                    self._save_unsent_note(umo_str, pieces[i:], bool(image_comps))
                    return True
                rest_text = "\n".join(pieces[i:])
                comps = ([*(prefix_comps if not sent_any_text else [])]) + [
                    Plain(rest_text),
                    *image_comps,
                ]
                res = await direct_send(core_context, session, MessageChain(chain=comps))
                self._last_send_finish_ts[umo_str] = time.time()
                logger.info(
                    f"{LOG} 群聊主动消息被 @Bot/引用插话，已将剩余 {len(pieces) - i} 段合并收口发出"
                )
                return bool(res)

            chain_out = MessageChain(chain=([*(prefix_comps if i == 0 else [])] + [Plain(piece)]))
            ok = await direct_send(core_context, session, chain_out)
            if not ok:
                return False
            sent_any_text = True

        # 所有文字段发完后，末尾图片作为最后一条发出
        if image_comps:
            d_img = pacer.compute_interval(image_comps[0], pace_ctx)
            woke = await self._sleep_or_wakeup(
                umo_str, d_img, interruptible=interrupt_on, explicit_only=is_group
            )
            if woke and not is_group:
                self._save_unsent_note(umo_str, [], True)
                return True
            ok = await direct_send(core_context, session, MessageChain(chain=list(image_comps)))
            if not ok:
                return False

        self._last_send_finish_ts[umo_str] = time.time()
        return True

    @staticmethod
    def _safe_current_event() -> Any | None:
        try:
            return current_message_event.get()
        except Exception:
            return None
