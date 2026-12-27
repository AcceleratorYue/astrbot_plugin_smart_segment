#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拟人打字发送间隔引擎（AstrBot 内置分段逐段间隔接管器）。

设计要点：
- 不修改 AstrBot 核心文件；在 ``initialize()`` 中类级包装 ``RespondStage`` 的
  ``process`` 与 ``_calc_comp_interval``，在 ``terminate()`` 中完整还原；
- 只在「内置分段确实会逐条发送」的事件上介入（``is_seg_reply_required`` 为 True），
  非 LLM 结果、关闭分段的会话或命令回复原封不动走内置逻辑；
- 使用 ``ContextVar`` 记录当前回复内已发到的气泡序号与作息倍率，多会话并发互不干扰；
- 第 1 条气泡微顿即发（默认 0.2~0.8s），后续文本气泡按「构思停顿 + 等效字数 / 打字速度
  + 少量走神长尾」线性建模，非文本组件（表情包/小表情/语音/文件）单独给范围；
- 支持联动 ``inner_habitat`` 写在事件 ``extra`` 上的昼夜节律标记，零额外模型调用。
"""

from __future__ import annotations

import contextvars
import random
from typing import Any, Protocol

from astrbot.api import logger
from astrbot.api.message_components import Plain

try:  # 真实 AstrBot 导出完整组件；极简测试桩可能只导出 Plain
    from astrbot.api.message_components import Face, Image, Record
except ImportError:  # pragma: no cover - 极简测试桩兜底（占位类型永不误匹配 Plain）
    class Image:  # type: ignore[no-redef]
        pass

    class Face:  # type: ignore[no-redef]
        pass

    class Record:  # type: ignore[no-redef]
        pass

LOG = "[SmartSegment]"

# 当前协程上下文里的气泡间隔状态（仅在本插件接管的 process 调用期间非 None）
_PACE_CONTEXT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "smart_segment_typing_pace", default=None
)

# 当前生效的 pacer 实例（热重载时由新实例替换；旧实例 terminate 时安全摘除）
_ACTIVE_PACER: "TypingPacer | None" = None

# RespondStage 上的原始方法缓存属性名（确保多次热重载绝不叠加包装）
_ORIG_PROCESS_ATTR = "_ss_pacer_orig_process"
_ORIG_CALC_ATTR = "_ss_pacer_orig_calc_interval"
_INSTALLED_ATTR = "_ss_pacer_wrapped"

# 三套速度档位参数（均在本地 21,082 段真人连发串实测分布上标定）
PRESETS: dict[str, dict[str, Any]] = {
    # 松弛摸鱼档（默认）：9 字气泡均值约 6.4s，25 字约 11.5s
    "relaxed": {
        "cpm": 188.0,
        "think_tri": (1.5, 4.8, 2.4),
        "tail_prob": 0.10,
        "tail_range": (3.0, 6.0),
        "long_discount": 0.80,
        "min_interval": 2.2,
        "max_interval": 22.0,
    },
    # 标准拟人档：9 字气泡均值约 4.1s，25 字约 7.7s
    "standard": {
        "cpm": 275.0,
        "think_tri": (0.9, 3.0, 1.4),
        "tail_prob": 0.08,
        "tail_range": (2.0, 4.0),
        "long_discount": 0.85,
        "min_interval": 1.4,
        "max_interval": 18.0,
    },
    # 专注打字档：9 字气泡均值约 3.2s，25 字约 6.3s
    "focused": {
        "cpm": 330.0,
        "think_tri": (0.7, 2.4, 1.1),
        "tail_prob": 0.06,
        "tail_range": (1.5, 3.0),
        "long_discount": 0.85,
        "min_interval": 1.0,
        "max_interval": 15.0,
    },
}

# inner_habitat 昼夜节律阶段 -> 打字/反应速度倍率（>1 更快，<1 更慢）
# 阶段名对应 inner_habitat/core/biorhythm.py BiorhythmState.phase
HABITAT_PHASE_SCALE: dict[str, float] = {
    "deep_sleep": 0.76,       # 深睡被叫醒：迷糊、打字慢
    "wind_down": 0.84,        # 睡前困倦收尾
    "dark_phase_rest": 0.86,  # 夜间低电量
    "wake_inertia": 0.88,     # 刚睡醒惯性迷糊
    "afternoon_dip": 0.92,    # 午后犯困
    "morning_clear": 1.08,    # 晨间清醒
    "evening_bright": 1.05,   # 晚间活跃
}


class _PluginLike(Protocol):
    context: Any

    def _cfg(self, key: str, default: Any = None) -> Any: ...
    def _bool(self, key: str, default: bool) -> bool: ...
    def _float(self, key: str, default: float, low: float, high: float) -> float: ...


def parse_range(raw: Any, default_lo: float, default_hi: float) -> tuple[float, float]:
    """解析 ``"min,max"`` 形式的秒数范围；容错回退并保证 ``0 <= lo <= hi``。"""
    lo, hi = default_lo, default_hi
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        parts = [raw[0], raw[1]]
    else:
        parts = str(raw or "").replace("，", ",").split(",")
    try:
        if len(parts) >= 2:
            lo = float(str(parts[0]).strip())
            hi = float(str(parts[1]).strip())
    except (TypeError, ValueError):
        lo, hi = default_lo, default_hi
    if not (lo == lo and hi == hi):  # NaN 防御
        lo, hi = default_lo, default_hi
    lo = max(0.0, min(120.0, lo))
    hi = max(0.0, min(120.0, hi))
    if hi < lo:
        lo, hi = hi, lo
    return lo, hi


def effective_char_length(text: str) -> float:
    """计算等效打字字数：中文全权重，英文/数字按字母数折算，标点轻量折算，表情按 1 字计。

    例如 ``"哈哈哈 https://b23.tv/abc"`` 中 23 个 ASCII 字符不应按 23 个汉字计费。
    """
    if not text:
        return 1.0
    weight = 0.0
    for ch in text:
        if ch.isspace():
            continue
        code = ord(ch)
        if (
            0x3400 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
            or 0x3040 <= code <= 0x30FF
            or 0xAC00 <= code <= 0xD7AF
        ):
            weight += 1.0
        elif ch.isascii() and (ch.isalnum() or ch in "_-:/.%#@+"):
            weight += 0.45
        elif code >= 0x1F000:
            weight += 1.0
        else:
            weight += 0.55
    return max(1.0, weight)


def habitat_speed_scale(event: Any, enabled: bool) -> float:
    """从 ``inner_habitat`` 注入事件的 extra 标记读取作息速度倍率。

    - ``_habitat_is_emergency_or_task=True``：紧急/任务回合，优先于困倦限速（倍率 1.28）；
    - ``_habitat_biorhythm_phase``：按昼夜节律查表；
    - 无任何标记或关闭联动时返回 1.0。
    """
    if not enabled or event is None:
        return 1.0
    get_extra = getattr(event, "get_extra", None)
    if not callable(get_extra):
        return 1.0
    try:
        if get_extra("_habitat_is_emergency_or_task", False):
            return 1.28
        phase = str(get_extra("_habitat_biorhythm_phase", "") or "").strip().lower()
        return HABITAT_PHASE_SCALE.get(phase, 1.0)
    except Exception:
        return 1.0


class TypingPacer:
    """按真人打字节奏计算各分段发送间隔，并负责 ``RespondStage`` 的安全挂载与还原。"""

    def __init__(self, plugin: _PluginLike) -> None:
        self._plugin = plugin
        self._installed = False

    # ------------------------------------------------------------ 生命周期

    def install(self) -> bool:
        """在插件 ``initialize()`` 内挂载；多次热重载不会叠加包装。"""
        global _ACTIVE_PACER
        try:
            from astrbot.core.pipeline.respond.stage import RespondStage
        except Exception as exc:  # pragma: no cover - 测试桩环境无核心 RespondStage 时容错
            logger.warning(f"{LOG} 无法导入内置 RespondStage，拟人打字间隔未挂载: {exc}")
            return False

        if not getattr(RespondStage, _INSTALLED_ATTR, False):
            setattr(RespondStage, _ORIG_PROCESS_ATTR, RespondStage.process)
            setattr(RespondStage, _ORIG_CALC_ATTR, RespondStage._calc_comp_interval)

            orig_process = getattr(RespondStage, _ORIG_PROCESS_ATTR)
            orig_calc = getattr(RespondStage, _ORIG_CALC_ATTR)

            async def _wrapped_process(self_stage: Any, event: Any) -> Any:
                pacer = _ACTIVE_PACER
                if (
                    pacer is None
                    or not pacer._installed
                    or not pacer.should_pace(self_stage, event)
                ):
                    return await orig_process(self_stage, event)
                scale = habitat_speed_scale(
                    event, pacer._plugin._bool("typing_habitat_sync", True)
                )
                ctx = {
                    "seen": 0,
                    "scale": scale,
                    "phase": pacer._read_phase_name(event),
                    "urgent": pacer._read_urgent(event),
                    "event": event,
                }
                token = _PACE_CONTEXT.set(ctx)
                try:
                    return await orig_process(self_stage, event)
                finally:
                    _PACE_CONTEXT.reset(token)

            async def _wrapped_calc(self_stage: Any, comp: Any) -> float:
                pacer = _ACTIVE_PACER
                ctx = _PACE_CONTEXT.get()
                if pacer is None or not pacer._installed or ctx is None:
                    return await orig_calc(self_stage, comp)
                try:
                    # 可选联动：私聊打字等待开始前发一次「对方正在输入…」（官方服务 QQChatService，失败静默忽略）
                    ev = ctx.get("event")
                    if ev is not None and pacer._plugin._bool("typing_input_status_link_enabled", True):
                        try:
                            is_priv = ev.is_private_chat()
                        except Exception:  # noqa: BLE001
                            is_priv = False
                        if is_priv:
                            uid = str(ev.get_sender_id() or "")
                            if uid:
                                async def _fire() -> None:
                                    try:
                                        from .service_compat import require_service
                                        svc = await require_service(pacer._plugin.context, "acceleratoryue/astrbot_plugin_better_qq_chat", "qq-chat", timeout=0)
                                        if svc is not None and hasattr(svc, "send_typing_status"):
                                            await svc.send_typing_status(uid, 1)
                                    except Exception:  # noqa: BLE001
                                        pass
                                import asyncio as _aio
                                _aio.create_task(_fire())
                except Exception:  # noqa: BLE001
                    pass
                try:
                    return pacer.compute_interval(comp, ctx)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"{LOG} 拟人间隔计算异常，回退内置间隔: {exc}")
                    return await orig_calc(self_stage, comp)

            RespondStage.process = _wrapped_process  # type: ignore[method-assign]
            RespondStage._calc_comp_interval = _wrapped_calc  # type: ignore[method-assign]
            setattr(RespondStage, _INSTALLED_ATTR, True)

        _ACTIVE_PACER = self
        self._installed = True
        return True

    def uninstall(self) -> None:
        """在插件 ``terminate()`` 内摘除；若新实例已接手则不破坏新实例。"""
        global _ACTIVE_PACER
        self._installed = False
        if _ACTIVE_PACER is not self:
            return
        _ACTIVE_PACER = None
        try:
            from astrbot.core.pipeline.respond.stage import RespondStage

            if getattr(RespondStage, _INSTALLED_ATTR, False):
                RespondStage.process = getattr(RespondStage, _ORIG_PROCESS_ATTR)  # type: ignore[method-assign]
                RespondStage._calc_comp_interval = getattr(RespondStage, _ORIG_CALC_ATTR)  # type: ignore[method-assign]
                setattr(RespondStage, _INSTALLED_ATTR, False)
        except Exception as exc:  # pragma: no cover
            logger.debug(f"{LOG} 还原 RespondStage 间隔方法异常: {exc}")

    # ------------------------------------------------------------ 判定与参数

    def should_pace(self, stage: Any, event: Any) -> bool:
        """仅在「内置分段确实会逐组件发送」且插件总开关/范围允许时接管。"""
        try:
            if not self._plugin._bool("typing_interval_enabled", True):
                return False
            result = getattr(event, "get_result", lambda: None)()
            if result is None or not getattr(result, "chain", None):
                return False
            content_type = getattr(result, "result_content_type", None)
            if content_type is not None and getattr(content_type, "name", "") in (
                "STREAMING_RESULT",
                "STREAMING_FINISH",
            ):
                return False
            # 与核心 process() 逐段分支完全一致的判定
            if not stage.is_seg_reply_required(event):
                return False
            return True
        except Exception:
            return False

    def preset(self) -> dict[str, Any]:
        name = str(self._plugin._cfg("typing_speed_profile", "relaxed") or "relaxed").strip().lower()
        return PRESETS.get(name, PRESETS["relaxed"])

    def _max_interval(self) -> float:
        override = self._plugin._float("typing_max_interval", 0.0, 0.0, 120.0)
        if override > 0:
            return max(override, 1.0)
        return float(self.preset()["max_interval"])

    def _base_cpm(self) -> float:
        custom = self._plugin._float("typing_custom_cpm", 0.0, 0.0, 1000.0)
        if custom >= 40.0:
            return custom
        return float(self.preset()["cpm"])

    def _read_phase_name(self, event: Any) -> str:
        get_extra = getattr(event, "get_extra", None)
        if not callable(get_extra):
            return ""
        try:
            return str(get_extra("_habitat_biorhythm_phase", "") or "")
        except Exception:
            return ""

    def _read_urgent(self, event: Any) -> bool:
        get_extra = getattr(event, "get_extra", None)
        if not callable(get_extra):
            return False
        try:
            return bool(get_extra("_habitat_is_emergency_or_task", False))
        except Exception:
            return False

    # ------------------------------------------------------------ 间隔计算

    def compute_interval(self, comp: Any, ctx: dict[str, Any]) -> float:
        """计算当前气泡发出前需要 ``sleep`` 的秒数。"""
        idx = int(ctx.get("seen", 0))
        ctx["seen"] = idx + 1
        p = self.preset()

        if idx == 0:
            lo = self._plugin._float("typing_first_delay_min", 0.2, 0.0, 10.0)
            hi = self._plugin._float("typing_first_delay_max", 0.8, 0.0, 15.0)
            if hi < lo:
                lo, hi = hi, lo
            delay = random.uniform(lo, hi)
            self._debug_log(idx, comp, delay, "首条微顿", ctx)
            return delay

        scale = float(ctx.get("scale", 1.0) or 1.0)
        if isinstance(comp, Plain):
            delay = self._calc_text_delay(comp.text or "", p, scale)
            self._debug_log(idx, comp, delay, "打字模型", ctx)
            return delay

        if isinstance(comp, Image):
            lo, hi = parse_range(self._plugin._cfg("typing_image_range", "2.5,4.8"), 2.5, 4.8)
            kind = "图片/表情"
        elif isinstance(comp, Face):
            lo, hi = parse_range(self._plugin._cfg("typing_face_range", "0.8,1.6"), 0.8, 1.6)
            kind = "QQ小表情"
        elif isinstance(comp, Record):
            lo, hi = parse_range(self._plugin._cfg("typing_voice_range", "0.5,1.2"), 0.5, 1.2)
            kind = "语音"
        else:
            lo, hi = parse_range(self._plugin._cfg("typing_other_range", "2.0,4.0"), 2.0, 4.0)
            kind = "其他组件"
        # 困倦/低速状态下非文本组件也轻微放慢，但幅度比打字小（半倍率折算）
        non_text_scale = max(0.75, scale ** 0.5) if scale > 0 else 1.0
        delay = random.uniform(lo, hi) / non_text_scale
        delay = max(0.2, min(self._max_interval(), delay))
        self._debug_log(idx, comp, delay, kind, ctx)
        return delay

    def _calc_text_delay(self, text: str, p: dict[str, Any], scale: float) -> float:
        leff = effective_char_length(text)
        t_a, t_b, t_mode = p["think_tri"]
        t_think = random.triangular(t_a, t_b, t_mode)
        if random.random() < p["tail_prob"]:
            t_think += random.uniform(p["tail_range"][0], p["tail_range"][1])
        cpm = self._base_cpm()
        v = max(1.6, random.gauss(cpm / 60.0, cpm / 60.0 * 0.20))
        disc = float(p["long_discount"])
        leff_adj = leff if leff <= 25.0 else 25.0 + (leff - 25.0) * disc
        raw = (t_think + leff_adj / v) / max(0.3, scale)
        return max(float(p["min_interval"]), min(self._max_interval(), raw))

    def estimate_mean_interval(self, text: str, index: int, scale: float = 1.0) -> float:
        """计算确定性的平均间隔估值（用于 ``/分段测试`` 预览，不产生随机数）。"""
        p = self.preset()
        if index == 0:
            lo = self._plugin._float("typing_first_delay_min", 0.2, 0.0, 10.0)
            hi = self._plugin._float("typing_first_delay_max", 0.8, 0.0, 15.0)
            return round((lo + hi) / 2.0, 2)
        t_a, t_b, t_mode = p["think_tri"]
        t_think_mean = (t_a + t_b + t_mode) / 3.0
        tr = p["tail_range"]
        tail_mean = float(p["tail_prob"]) * (tr[0] + tr[1]) / 2.0
        cpm = self._base_cpm()
        leff = effective_char_length(text)
        disc = float(p["long_discount"])
        leff_adj = leff if leff <= 25.0 else 25.0 + (leff - 25.0) * disc
        raw = (t_think_mean + tail_mean + leff_adj / (cpm / 60.0)) / max(0.3, scale)
        return round(max(float(p["min_interval"]), min(self._max_interval(), raw)), 2)

    def _debug_log(self, idx: int, comp: Any, delay: float, reason: str, ctx: dict[str, Any]) -> None:
        if not self._plugin._bool("typing_debug_log", False):
            return
        preview = (comp.text or "")[:20] if isinstance(comp, Plain) else type(comp).__name__
        logger.info(
            f"{LOG} 间隔 #{idx + 1} ({reason}) -> {delay:.2f}s | scale={ctx.get('scale', 1.0):.2f} "
            f"phase={ctx.get('phase') or '-'} | {preview}"
        )
