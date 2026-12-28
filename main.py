#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AstrBot 拟人分段插件（V6 自适应引擎）。

用「结构感知 + 自适应段长 + 聊天软切」替代单条正则分段：
- 目标段长随回复总长缩放（默认 0.40×总长，限 8~90 字）：短聊天切出短气泡，
  长问答/阐述气泡自然变长（真人语料实测：总长 21–40 字时单条约 12–17 字，
  151–220 字时约 63–85 字）；
- 普通聊天允许在 `，；：` 处软切并省掉切点标点（真人气泡 84% 不以标点结尾，
  以「，；：」结尾仅 0.1%）；
- 语义边界分级：`。！？` 硬句末直接成条；`；：` 强语义点累计够长成条；`~ … —` 软收尾；
  逗号只用于凑段长（不会在并列语义的逗号处提前切，也不会切开时间/比例里的冒号）；
- 列表/标题/表格/代码块按结构切成语义单元（列表项的标题+链接+正文保留在一起），
  结构边界不跨单元合并；长句优先在句末断开。

接入方式：本插件在 on_decorating_result 钩子里把 Plain 拆成多个 Plain 组件，
内置分段仍需保留（它负责逐段发送），但必须把它的正则改成直通式，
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

VERSION = "0.4.4"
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
        """从配置取分段引擎参数（V6 自适应参数）。"""
        cap_min = self._int("max_segments", 3, 1, 10)
        cap_max = self._int("max_segments_structured", 16, 1, 40)
        if cap_max < cap_min:
            cap_max = cap_min
        return {
            "ratio": self._float("adaptive_target_ratio", 0.40, 0.10, 1.00),
            "target_min": self._int("target_min_len", 8, 4, 80),
            "target_max": self._int("target_max_len", 90, 16, 200),
            "max_ratio": self._float("max_len_ratio", 1.3, 1.0, 3.0),
            "sentence_ratio": self._float("sentence_flush_ratio", 0.5, 0.1, 1.0),
            "cap_min": cap_min,
            "cap_max": cap_max,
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
        """规则分段 + 可选的 AstrBot DecisionService（Jev）语义辅助。"""
        seg_kwargs = self._segment_kwargs()
        jev_on = self._bool("jev_break_enabled", False)
        jev_used = False
        soft_scores = None
        if jev_on:
            try:
                soft_scores = await jev_break.score_soft_cuts_async(
                    text, self._config, context=self.context
                )
                if soft_scores:
                    jev_used = True
            except Exception:
                logger.debug(f"{LOG} Jev 软边界打分异常，回退规则", exc_info=True)
                soft_scores = None

        soft_scores_by_line = None
        if jev_on and "\n" in text and not is_structured_text(text):
            try:
                soft_scores_by_line = await jev_break.score_lines_soft_cuts_async(
                    text, self._config, context=self.context
                )
                if soft_scores_by_line is not None:
                    jev_used = True
            except Exception:
                logger.debug(f"{LOG} 多行 Jev 软边界打分异常，回退保守本地准入", exc_info=True)
                soft_scores_by_line = None

        jev_thr = self._int("jev_break_threshold", 82, 50, 99) / 100.0
        pieces = segment(
            text,
            **seg_kwargs,
            soft_scores=soft_scores,
            soft_scores_by_line=soft_scores_by_line,
            jev_threshold=jev_thr,
            jev_veto=self._int("jev_veto_threshold", 35, 0, 70) / 100.0,
        )

        # 收集本轮 Jev 已明确判低分（未过关）的软边界「后一子句前缀」，禁止过长补刀器对同一批位置重问后切开
        blocked_prefixes: list[str] = []
        if soft_scores is not None or soft_scores_by_line is not None:
            try:
                from . import segmenter as _seg_mod  # type: ignore
            except Exception:
                import segmenter as _seg_mod  # type: ignore
            lines_for_block = [ln for ln in str(text or "").replace("\r\n", "\n").split("\n") if ln.strip()]
            for li, ln in enumerate(lines_for_block):
                sc_map = (
                    soft_scores_by_line[li]
                    if soft_scores_by_line is not None and li < len(soft_scores_by_line)
                    else (soft_scores if len(lines_for_block) == 1 else None)
                )
                if not sc_map:
                    continue
                _m, _sp = _seg_mod.protect(ln)
                cls = _seg_mod._line_clauses(_m, _sp)
                for c_idx, prob in sc_map.items():
                    try:
                        is_low = float(prob) < jev_thr
                    except Exception:
                        is_low = False
                    if is_low and 0 <= int(c_idx) < len(cls) - 1:
                        right_clause = str(cls[int(c_idx) + 1][0] or "").strip()
                        if len(right_clause) >= 4:
                            blocked_prefixes.append(right_clause)

        # 结构化回复按分点/语义单元分段，不再交给 Jev 按语气词拆散
        if jev_on and pieces and not (seg_kwargs.get("structured_enabled", True) and is_structured_text(text)):
            try:
                refined = await jev_break.split_overlong_pieces_async(
                    pieces,
                    self._config,
                    context=self.context,
                    cap_max=seg_kwargs["cap_max"],
                    blocked_prefixes=blocked_prefixes or None,
                )
                if refined != pieces:
                    pieces = refined
                    jev_used = True
            except Exception:
                logger.debug(f"{LOG} Jev 过长段切分异常，沿用规则结果", exc_info=True)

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
        tag = "（规则+Jev）" if jev_used else "（纯规则）"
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
