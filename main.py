#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AstrBot 拟人分段插件（V8 硬边界骨架 + 方案选择题贝叶斯边际软切）。

- 硬边界决定骨架，永不合并：换行、结构化单元（列表/标题/表格/代码块）、句末 `。！？!?`、
  英文句点、省略号（`…`/`……` 整体匹配防劈断，且停顿含义不合并）以及波浪号 `~`（支持 `~` 前极短语气词宽容合并）。
- 取消一切配额制与字数凑段：废除 V6 `0.40×总长` 目标段长与 `_cap_merge` 段数上限合并，
  绝不把完整句号句或换行缝合进同一个气泡。
- 软切只在普通聊天的硬单元内部发生：软候选仅限 `，` 和 `；`（顿号/冒号不切），
  由 Jev 方案选择题（choice）返回各切法概率并汇总贝叶斯边际支持率，过半支持（默认 0.50）才切；
  每个硬单元最多软切 `max_cuts_per_unit` 刀（默认 2）。
- 降级铁律：Jev 关闭/超时/异常时一律只走纯硬边界，绝不退回本地字数软切。

接入方式：本插件在 on_decorating_result 钩子里把 Plain 拆成多个 Plain 组件，
内置分段仍需保留（负责逐段发送与间隔），但正则必须改成直通式 `(?s).+`，
否则会对本插件已经切好的段再切一遍。插件启动时会检查并告警。

发送间隔（0.3.0 起）：默认由本插件 TypingPacer 接管「拟人打字间隔」——
第 1 条微顿即发，后续按「构思停顿 + 等效字数线性打字 + 少量长尾走神」建模，
支持松弛摸鱼/标准拟人/专注打字三档与 inner_habitat 昼夜节律联动；
不改动 AstrBot 核心文件，关闭 typing_interval_enabled 或卸载插件即恢复内置间隔。

作者：AcceleratorYue
"""

from __future__ import annotations

import re
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star

try:
    from .service_compat import provide_services
    from .service_protocol import SmartSegmentService
except ImportError:  # pragma: no cover
    from service_compat import provide_services  # type: ignore[no-redef]
    from service_protocol import SmartSegmentService  # type: ignore[no-redef]


class _SmartSegmentServiceImpl:
    def __init__(self, plugin: "SmartSegmentPlugin") -> None:
        self._plugin = plugin

    async def segment_text(self, text: str, *, use_jev: bool = False) -> list[str]:
        if use_jev:
            pieces, _used = await self._plugin._segment_with_jev(str(text or ""))
            return list(pieces)
        return list(segment(str(text or ""), **self._plugin._segment_kwargs()))
from astrbot.core.star.filter.command import GreedyStr

from . import jev_break
from .segmenter import ENGINE_VERSION, is_structured_text, segment
from .typing_pacer import TypingPacer, habitat_speed_scale
from .proactive_delivery import ProactiveActivityFilter, ProactiveDeliveryController

try:
    from astrbot.core.agent.message import TextPart
except ImportError:  # pragma: no cover - 极简测试桩环境
    TextPart = None  # type: ignore[assignment]

VERSION = "0.5.0"
LOG = "[SmartSegment]"

# 高优先级的插件先跑。本插件要处理"最终真的会被发出去"的文本，所以排在
# smart_reply_tag(100000)、表情包(99999)、语音接管(99000)、沉默拦截(90)
# 之后，取 80：前面几步若已把文本换成语音或清空，这里直接跳过。
DECORATE_PRIORITY = 80

# 判定内置正则是否"直通"（完全不切）。常见写法都视为不切。
PASSTHROUGH_HINTS = (
    r"(?s).+",
    r"[\s\S]+",
    r"^[\s\S]+$",
)


class SmartSegmentPlugin(Star):
    """拟人分段插件主类。"""

    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self._config = config
        self._warned_builtin = False
        self._pacer = TypingPacer(self)
        self._proactive_ctrl = ProactiveDeliveryController(self)
        logger.info(f"{LOG} 插件 v{VERSION} 已加载（引擎 {ENGINE_VERSION}）")

    async def initialize(self) -> None:
        """发布 smart-segment 官方插件间服务并挂载拟人打字发送间隔。"""
        provide_services(self.context, (SmartSegmentService, _SmartSegmentServiceImpl(self)))
        if self._bool("typing_interval_enabled", True):
            mounted = self._pacer.install()
            if mounted:
                logger.info(
                    f"{LOG} 拟人打字间隔已接管内置分段: profile={self._cfg('typing_speed_profile', 'relaxed')} "
                    f"| 首条微顿 {self._float('typing_first_delay_min', 0.2, 0.0, 10.0)}~{self._float('typing_first_delay_max', 0.8, 0.0, 15.0)}s "
                    f"| 作息联动={self._bool('typing_habitat_sync', True)}"
                )
        if self._bool("proactive_segment_enabled", True):
            if self._proactive_ctrl.install():
                split_img_mode = "文字切分+图片置末" if self._bool("proactive_split_with_image", True) else "整链保留"
                logger.info(
                    f"{LOG} 主动消息分段已接管 Context.send_message: 阈值={self._int('proactive_min_chars', 25, 1, 500)}字 "
                    f"| 带图={split_img_mode} | 插话处理={self._cfg('proactive_interrupt_mode', 'smart')}"
                )

    # ------------------------------------------------------------ 配置读取

    def _cfg(self, key: str, default: Any = None) -> Any:
        if self._config is None:
            return default
        try:
            return self._config.get(key, default)
        except Exception:
            return default

    def _bool(self, key: str, default: bool) -> bool:
        value = self._cfg(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        if isinstance(value, (int, float)):
            return bool(value)
        return default

    def _int(self, key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self._cfg(key, default))
        except (TypeError, ValueError):
            return default
        return max(low, min(high, value))

    def _float(self, key: str, default: float, low: float, high: float) -> float:
        try:
            value = float(self._cfg(key, default))
        except (TypeError, ValueError):
            return default
        return max(low, min(high, value))

    def _segment_kwargs(self) -> dict[str, Any]:
        """从配置取 V8 分段引擎参数（仅硬边界与结构参数，无配额/凑段长参数）。"""
        return {
            "tilde_merge_min_chars": self._int("tilde_merge_min_chars", 5, 0, 12),
            "structured_enabled": self._bool("structured_enabled", True),
        }

    def _platform_enabled(self, event: AstrMessageEvent) -> bool:
        if event.is_private_chat():
            return self._bool("enable_in_private", True)
        return self._bool("enable_in_groups", True)

    # ------------------------------------------------------------ 内置正则检查

    def _check_builtin_regex(self, umo: str | None = None) -> None:
        """内置分段若仍在按标点切，会与本插件叠加切分，需要告警。

        Args:
            umo: 会话标识，用于读取该会话实际生效的配置。
        """
        if not self._bool("warn_on_builtin_regex", True) or self._warned_builtin:
            return
        try:
            config = self.context.get_config(umo=umo)
            seg = config["platform_settings"]["segmented_reply"]
        except Exception:
            return
        self._warned_builtin = True
        if not seg.get("enable", False):
            logger.info(f"{LOG} 内置分段已关闭，逐段发送与间隔将不由内置逻辑负责")
            return
        regex = str(seg.get("regex", "") or "")
        if regex.strip() in PASSTHROUGH_HINTS:
            logger.info(f"{LOG} 内置分段正则已是直通式，接线正常")
            return
        logger.warning(
            f"{LOG} 内置分段正则不是直通式（当前 {regex[:40]!r}），"
            "会对本插件切好的段再切一遍。请把 platform_settings.segmented_reply.regex "
            "改成 (?s).+ 并把 content_cleanup_rule 置空。"
        )

    # ------------------------------------------------------------ 钩子

    @filter.on_decorating_result(priority=DECORATE_PRIORITY)
    async def split_reply(self, event: AstrMessageEvent) -> None:
        """把 LLM 回复的 Plain 文本替换成按真人节奏切好的多段。"""
        try:
            await self._split_reply(event)
        except Exception:
            logger.exception(f"{LOG} 分段失败，本次按原样发送")

    async def _split_reply(self, event: AstrMessageEvent) -> None:
        if not self._bool("enable", True):
            return
        if not self._platform_enabled(event):
            return

        result = event.get_result()
        if result is None or not result.chain:
            return
        if not result.is_llm_result():
            return

        umo = ""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
        except Exception:
            umo = ""
        self._check_builtin_regex(umo or None)

        # 流式结果的分段在流式阶段处理，这里不介入
        content_type = getattr(result, "result_content_type", None)
        if content_type is not None and getattr(content_type, "name", "") in (
            "STREAMING_RESULT",
            "STREAMING_FINISH",
        ):
            return

        max_len_guard = self._int("skip_if_over_chars", 0, 0, 100000)

        new_chain = []
        changed = False
        for comp in result.chain:
            if not isinstance(comp, Plain):
                new_chain.append(comp)
                continue
            text = comp.text or ""
            if not text.strip():
                new_chain.append(comp)
                continue
            if max_len_guard and len(text) > max_len_guard:
                new_chain.append(comp)
                continue
            try:
                pieces, _jev_used = await self._segment_with_jev(text)
            except Exception:
                logger.exception(f"{LOG} 引擎异常，保留原段")
                new_chain.append(comp)
                continue
            if not pieces or len(pieces) == 1:
                new_chain.append(comp)
                continue
            changed = True
            new_chain.extend(Plain(piece) for piece in pieces)

        # 记录本 event 已经过分段处理的最终文本，防止后续 Context.send_message 包装层
        # 把同一批 Plain 拼回全文二次切分或重复调用判断模型。
        try:
            out_texts = [(c.text or "").strip() for c in new_chain if isinstance(c, Plain) and (c.text or "").strip()]
            event.set_extra("_smart_segment_done_texts", out_texts)
        except Exception:
            pass

        if not changed:
            return

        result.chain = new_chain
        if self._bool("debug_log", False):
            try:
                joined = [c.text for c in new_chain if isinstance(c, Plain)]
                logger.info(f"{LOG} 分段 {len(joined)} 条: {joined}")
            except Exception:
                pass

    async def _segment_with_jev(self, text: str) -> tuple[list[str], bool]:
        """V8 主分段：纯硬边界骨架 + 可选 Jev 方案选择题贝叶斯边际软切。

        - Jev 关闭、超时或异常时，``soft_scores`` 为 None，引擎只做硬边界切分，绝不本地软切；
        - 绝不跨硬句末或换行合并，因此长汇报里的完整句子永远不会缝成一团；
        - 不再单独运行旧「无标点过长补刀」层（避免与主分段边界归属冲突、二次切碎完整句）。
        """
        seg_kwargs = self._segment_kwargs()
        jev_on = self._bool("jev_break_enabled", False)
        jev_used = False
        soft_scores: dict[int, float] | None = None

        if jev_on:
            try:
                soft_scores = await jev_break.score_soft_cuts_async(
                    text, self._config, context=self.context
                )
                if soft_scores is not None:
                    jev_used = True
            except Exception:
                logger.debug(f"{LOG} Jev 方案题打分异常，回退纯硬边界", exc_info=True)
                soft_scores = None

        pieces = segment(
            text,
            **seg_kwargs,
            soft_scores=soft_scores,
            soft_threshold=self._float("soft_cut_marginal_threshold", 0.50, 0.05, 0.95),
            max_cuts_per_unit=self._int("max_cuts_per_unit", 2, 0, 6),
        )
        return pieces, jev_used

    # ------------------------------------------------------------ 主动消息分段钩子

    @filter.custom_filter(ProactiveActivityFilter, False)
    async def track_proactive_activity(self, event: AstrMessageEvent):
        """全量消息活动时间感知（过滤函数始终返回 False，不会触发唤醒）。"""
        return

    @filter.on_llm_request(priority=200)
    async def inject_proactive_unsent_note(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """私聊主动串被打断后，把尚未发出的内容作为临时备注挂给这一轮 LLM 请求。"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return
        note = self._proactive_ctrl.build_unsent_context_note(umo)
        if not note:
            return
        try:
            if TextPart is not None and hasattr(req, "extra_user_content_parts"):
                parts = getattr(req, "extra_user_content_parts", None)
                if parts is None:
                    req.extra_user_content_parts = []
                req.extra_user_content_parts.append(TextPart(text=note).mark_as_temp())
                return
            base = str(getattr(req, "prompt", "") or "")
            req.prompt = f"{base}\n\n{note}" if base else note
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"{LOG} 注入主动未发备注失败: {exc}")

    @filter.on_llm_response(priority=-200)
    async def clear_proactive_unsent_note(self, event: AstrMessageEvent, resp: Any) -> None:
        """模型已带着未发备注生成回复后清除备注，避免后续无关轮次继续附带。"""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if umo:
                self._proactive_ctrl.clear_unsent_note(umo)
        except Exception:
            pass

    # ------------------------------------------------------------ 调试命令

    @filter.command("分段测试")
    async def segment_test(self, event: AstrMessageEvent, text: str = GreedyStr) -> None:
        """预览分段结果：/分段测试 一段文本。"""
        if not event.is_admin():
            return
        raw = "" if text is GreedyStr else str(text or "").strip()
        if not raw:
            yield event.plain_result("用法：/分段测试 <要测试的文本>")
            return
        pieces, jev_used = await self._segment_with_jev(raw)
        tag = "（硬边界+Jev方案题）" if jev_used else "（纯硬边界）"
        lines = [f"原文 {len(raw)} 字 → {len(pieces)} 段{tag}"]
        pacing_on = self._bool("typing_interval_enabled", True) and len(pieces) > 1
        scale = habitat_speed_scale(event, self._bool("typing_habitat_sync", True))
        for i, piece in enumerate(pieces, 1):
            suffix = ""
            if pacing_on:
                est = self._pacer.estimate_mean_interval(piece, i - 1, scale)
                suffix = f"（首条微顿约 {est}s）" if i == 1 else f"（预计间隔约 {est}s）"
            lines.append(f"{i}. [{len(piece)}字] {piece}{suffix}")
        if pacing_on:
            sync_note = f"，作息倍率 {scale:.2f}" if self._bool("typing_habitat_sync", True) and scale != 1.0 else ""
            lines.append(f"间隔档位：{self._cfg('typing_speed_profile', 'relaxed')}{sync_note}（以上为均值预估）")
        yield event.plain_result("\n".join(lines))

    async def terminate(self) -> None:
        self._proactive_ctrl.uninstall()
        self._pacer.uninstall()
        logger.info(f"{LOG} 插件已卸载")
