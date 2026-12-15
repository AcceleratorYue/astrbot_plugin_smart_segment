# -*- coding: utf-8 -*-
"""Jev 辅助断句（P1）：一次请求判定整句里的多个候选断点。

为什么做成独立模块：
- 分段发生在发送前（on_decorating_result），不能让外部服务拖慢每条消息；
- Jev 接口实测有速率限制（200 次顺序调用后半段全部失败），必须一批问完；
- 失败/超时必须静默回退到 segmenter 的纯规则切分。

用法：
    pieces = refine(text, base_pieces, cfg)
其中 cfg 为插件配置（见 _conf_schema.json 的 jev_* 项）。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Any

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - 单测环境
    import logging

    logger = logging.getLogger(__name__)

MARKERS = "①②③④⑤⑥⑦⑧⑨"
SOFT_CHARS = "，、；："
PARTICLE_CHARS = "的了啊吧呢嘛哦呀哈啦诶噢喔呗咯嘞"
CONJ_WORDS = (
    "然后", "所以", "但是", "而且", "不过", "可是", "因为", "其实", "反正", "只是",
    "还有", "或者", "要是", "于是", "结果", "问题是", "重点是", "就是说", "所以说",
)
DEFAULT_URL = "https://tokenrhythm.studio/v1/decision"
DEFAULT_MODEL = "NeoHorse-Jev-4B"
MAX_CANDIDATES = 4
MIN_LEFT = 4
MIN_RIGHT = 3
CACHE_LIMIT = 256

_cache: dict[str, list[str] | None] = {}
_cache_lock = threading.Lock()


def _clean(text: str) -> str:
    return (text or "").replace("\u200b", "").strip()


def candidates(text: str, limit: int = MAX_CANDIDATES) -> list[int]:
    """规则给出候选断点（相对位置越靠前的语义边界越优先）。"""
    scored: list[tuple[float, int]] = []
    for i in range(MIN_LEFT, len(text) - MIN_RIGHT + 1):
        left, right = text[:i], text[i:]
        if not left.strip() or not right.strip():
            continue
        score = 0.0
        if left[-1] in SOFT_CHARS:
            score += 3
        if left[-1] in PARTICLE_CHARS:
            score += 2
        if any(right.startswith(w) for w in CONJ_WORDS):
            score += 2
        if len(right) <= 4:
            score += 1
        if score <= 0:
            continue
        scored.append((score, i))
    scored.sort(key=lambda item: (-item[0], item[1]))
    picked: list[int] = []
    for _, pos in scored:
        if all(abs(pos - other) >= 4 for other in picked):
            picked.append(pos)
        if len(picked) >= limit:
            break
    return sorted(picked)


def _resolver(cfg: Any) -> tuple[str, str, str, float]:
    """读取 endpoint / model / key / 超时（秒）。缺省时回退到 attention_gate 的配置。"""
    url = str(cfg.get("jev_break_url") or "").strip()
    model = str(cfg.get("jev_break_model") or "").strip()
    key = str(cfg.get("jev_break_api_key") or "").strip()
    timeout = max(0.3, float(cfg.get("jev_break_timeout_ms") or 1200) / 1000.0)
    if not url or not key:
        try:
            from pathlib import Path

            for name in ("astrbot_plugin_attention_gate_config.json",):
                path = Path(__file__).resolve().parents[2] / "config" / name
                if path.is_file():
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                    url = url or str(data.get("jev_provider_url") or "")
                    model = model or str(data.get("model") or "")
                    key = key or str(data.get("api_key") or "")
                    break
        except Exception:  # noqa: BLE001 - 读不到就用默认
            pass
    return (url or DEFAULT_URL, model or DEFAULT_MODEL, key, timeout)


def _ask(text: str, cuts: list[int], url: str, model: str, key: str, timeout: float) -> dict[str, float]:
    state_parts, prev = [], 0
    for idx, pos in enumerate(cuts):
        state_parts.append(text[prev:pos])
        state_parts.append(f" {MARKERS[idx]} ")
        prev = pos
    state_parts.append(text[prev:])
    state = "".join(state_parts)
    questions = {}
    for idx in range(len(cuts)):
        marker = MARKERS[idx]
        questions[f"c{idx}"] = {
            "type": "noul",
            "instructions": (
                f"文本里有若干用 ①②③ 标出的位置。只判断标号 {marker} 这一处："
                "把它拆成两条独立聊天消息是否自然。要求：标号前后各自是能独立成句的语义单元，"
                "且没有把词或固定搭配拆开（如「只|能」「这|个」都不行）。满足判 true，否则 false。"
                "不要评判其它标号。"
            ),
            "criteria": {
                "true": f"在 {marker} 处断开自然",
                "false": f"在 {marker} 处断开不自然",
            },
        }
    body = json.dumps({"model": model, "state": state, "questions": questions}, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "astrbot-plugin-smart-segment/jev"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    last_error: Exception | None = None
    for attempt in range(2):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode())
            answers = (data or {}).get("answers") or {}
            scores: dict[str, float] = {}
            for idx in range(len(cuts)):
                item = answers.get(f"c{idx}") or {}
                try:
                    scores[MARKERS[idx]] = float(item.get("noul"))
                except (TypeError, ValueError):
                    continue
            return scores
        except Exception as exc:  # noqa: BLE001 - 统一重试一次
            last_error = exc
            if attempt == 0:
                time.sleep(0.3)
    raise RuntimeError(f"jev 调用失败: {last_error}")


def _apply(text: str, cut: int) -> list[str]:
    left, right = text[:cut].rstrip("，、；： "), text[cut:].strip()
    pieces = [left] if left else []
    if right:
        pieces.append(right)
    merged: list[str] = []
    for piece in pieces:
        if merged and len(piece) < 4:
            merged[-1] += piece
        else:
            merged.append(piece)
    return merged or [text]


def refine(text: str, base_pieces: list[str], cfg: Any) -> list[str]:
    """在规则切分基础上，用 Jev 高置信判定补一刀。

    Args:
        text: 原始回复文本（未切分）。
        base_pieces: segmenter 已经切好的段（回退用）。
        cfg: 插件配置对象（支持 .get）。

    Returns:
        最终分段列表；任何异常都返回 base_pieces。
    """
    if not bool(cfg.get("jev_break_enabled", False)):
        return base_pieces
    body = _clean(text)
    if len(body) < 24:
        return base_pieces
    threshold = float(cfg.get("jev_break_threshold", 85)) / 100.0
    cuts = candidates(body)
    if not cuts:
        return base_pieces

    cache_key = f"{int(threshold * 100)}|{body}"
    with _cache_lock:
        if cache_key in _cache:
            cached = _cache[cache_key]
            return cached or base_pieces

    url, model, key, timeout = _resolver(cfg)
    try:
        scores = _ask(body, cuts, url, model, key, timeout)
    except Exception:
        logger.debug("[SmartSegment] Jev 断句不可用，回退规则切分", exc_info=True)
        return base_pieces

    best_marker, best_score = "", 0.0
    for marker, score in scores.items():
        if score > best_score:
            best_marker, best_score = marker, score
    if not best_marker or best_score < threshold:
        with _cache_lock:
            _cache[cache_key] = None
        return base_pieces

    pos = cuts[MARKERS.index(best_marker)]
    result = _apply(body, pos)
    if len(result) <= 1:
        return base_pieces
    with _cache_lock:
        if len(_cache) >= CACHE_LIMIT:
            _cache.clear()
        _cache[cache_key] = result
    if bool(cfg.get("debug_log", False)):
        logger.info(
            "[SmartSegment] Jev 断句 score=%.2f @%s -> %s",
            best_score,
            best_marker,
            [piece[:20] for piece in result],
        )
    return result
