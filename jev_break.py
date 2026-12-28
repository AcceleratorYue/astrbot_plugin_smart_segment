# -*- coding: utf-8 -*-
"""Jev 语义辅助分段（V2，走 AstrBot DecisionService）。

在纯规则分段之外，通过 AstrBot 的判断模型接口（``context.decision``，支持
``system_one_decision`` / ``openai_decision``，不再读取其它插件配置）提供两项增强：

1. **聊天软边界语义打分**（``score_soft_cuts_async``）：
   对含多个 `，；：` 的普通聊天回复，一次请求为各个软边界打分：
   - 高置信语义切换（``>= jev_break_threshold``）提前独立成条；
   - 强关联搭配（``<= jev_veto_threshold``，如「虽然…但是」「如果…就」）不主动切断，
     交给后续更自然的边界再断。
2. **过长无标点段安全多刀切分**（``split_overlong_pieces_async``）：
   对规则切完后仍然过长（``>= jev_piece_len``）的纯文本段，先用 ``protect()`` 遮蔽
   URL/代码/引号/括号/时间/缩写，只在安全位置生成候选断点，一次请求选出自然停顿
   并允许最多切多刀；失败/超时静默回退规则结果。

约束：
- 仅走 AstrBot ``context.decision``（或显式配置的 ``jev_break_url`` 兜底），绝不耦合
  ``attention_gate`` 等其它插件的配置文件；
- 任何异常/超时均静默回退，不拖慢也不阻断消息发送。
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import urllib.request
from typing import Any

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover - 单测环境
    import logging

    logger = logging.getLogger(__name__)

try:
    from astrbot.core.provider.entities import DecisionBooleanQuestion, ProviderType

    DECISION_ENTITIES_AVAILABLE = True
except Exception:  # pragma: no cover - 单测或旧版本环境
    DecisionBooleanQuestion = None  # type: ignore[assignment]
    ProviderType = None  # type: ignore[assignment]
    DECISION_ENTITIES_AVAILABLE = False

try:
    from . import segmenter
except ImportError:  # pragma: no cover - 独立导入兜底
    import segmenter

MARKERS = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫"
SOFT_CHARS = "，、；："
# 无标点气口只看真正的句末语气助词；定语助词「的」去掉，避免在「…的标题/…的东西」偏正词组中间劈开
PARTICLE_CHARS = "了啊吧呢嘛哦呀哈啦诶噢喔呗咯嘞"
CONJ_WORDS = (
    "然后", "所以", "但是", "而且", "不过", "可是", "因为", "其实", "反正", "只是",
    "还有", "或者", "要是", "于是", "结果", "问题是", "重点是", "就是说", "所以说",
)
DEFAULT_MODEL = "NeoHorse-Jev-4B"
MAX_OVERLONG_CANDIDATES = 4
MAX_SOFT_CANDIDATES = 6
MIN_LEFT = 6
MIN_RIGHT = 5
CACHE_LIMIT = 256

_PH = "\u0000"
_PH_RE = re.compile(r"\u0000(\d+)\u0000")

_soft_cache: dict[str, dict[int, float] | None] = {}
_overlong_cache: dict[str, list[str] | None] = {}
_cache_lock = threading.Lock()


def _clean(text: str) -> str:
    return (text or "").replace("\u200b", "").strip()


def _cfg_get(cfg: Any, key: str, default: Any = None) -> Any:
    if cfg is None:
        return default
    try:
        return cfg.get(key, default)
    except Exception:
        return default


def _cfg_bool(cfg: Any, key: str, default: bool) -> bool:
    v = _cfg_get(cfg, key, default)
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(v, (int, float)):
        return bool(v)
    return default


def _cfg_int(cfg: Any, key: str, default: int, low: int, high: int) -> int:
    try:
        val = int(_cfg_get(cfg, key, default))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, val))


def _cfg_float(cfg: Any, key: str, default: float) -> float:
    try:
        return float(_cfg_get(cfg, key, default))
    except (TypeError, ValueError):
        return default


def clear_cache() -> None:
    """清空内存缓存（供测试或配置变更后使用）。"""
    with _cache_lock:
        _soft_cache.clear()
        _overlong_cache.clear()


# ---------------------------------------------------------------- 保护区间感知的候选点

def _placeholder_ranges(masked: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _PH_RE.finditer(masked)]


def _in_placeholder(pos: int, ph_ranges: list[tuple[int, int]]) -> bool:
    for s, e in ph_ranges:
        if s < pos < e:
            return True
    return False


def _candidates_masked(text: str, limit: int = MAX_OVERLONG_CANDIDATES) -> tuple[str, list[str], list[int]]:
    """在 ``protect(text)`` 后的文本上挑选安全的候选断点（避开 URL/代码/引号/括号/时间）。

    Returns:
        (masked, spans, masked_positions)
    """
    masked, spans = segmenter.protect(text)
    ph_ranges = _placeholder_ranges(masked)
    scored: list[tuple[float, int]] = []
    n = len(masked)
    for i in range(1, n):
        if _in_placeholder(i, ph_ranges):
            continue
        # 跳过占位符本身的边界紧邻前一个字符的内部：i 必须在占位符外部或边界外
        left_raw = masked[:i]
        right_raw = masked[i:]
        if not left_raw.strip() or not right_raw.strip():
            continue
        left = segmenter.restore(left_raw, spans)
        right = segmenter.restore(right_raw, spans)
        if len(left.strip()) < MIN_LEFT or len(right.strip()) < MIN_RIGHT:
            continue
        score = 0.0
        if left[-1] in SOFT_CHARS:
            score += 3.0
        elif left[-1] in PARTICLE_CHARS:
            score += 2.0
        if any(right.lstrip().startswith(w) for w in CONJ_WORDS):
            score += 2.5
        if score <= 0:
            continue
        # 越靠近中段越优先（避免 6 字切尾巴）
        mid_bonus = 1.0 - abs(len(left) / max(1, len(text)) - 0.5)
        scored.append((score + mid_bonus * 0.5, i))

    scored.sort(key=lambda item: (-item[0], item[1]))
    picked: list[int] = []
    for _, pos in scored:
        # 还原后相邻切点至少隔 5 个真实字符
        ok = True
        for other in picked:
            lo, hi = min(pos, other), max(pos, other)
            between = segmenter.restore(masked[lo:hi], spans).strip()
            if segmenter._body_len(between) < 4:
                ok = False
                break
        if ok:
            picked.append(pos)
        if len(picked) >= limit:
            break
    return masked, spans, sorted(picked)


def candidates(text: str, limit: int = MAX_OVERLONG_CANDIDATES) -> list[int]:
    """兼容旧接口：返回原文安全候选下标列表（避开受保护片段）。"""
    body = _clean(text)
    if len(body) < MIN_LEFT + MIN_RIGHT:
        return []
    masked, spans, mpos = _candidates_masked(body, limit=limit)
    out: list[int] = []
    for pos in mpos:
        left = segmenter.restore(masked[:pos], spans)
        out.append(len(left))
    return out


# ---------------------------------------------------------------- AstrBot Decision 调用层

async def _decision_provider_ready(context: Any, provider_id: str) -> bool:
    """确认 AstrBot 里是否有可用的判断模型 Provider。"""
    if context is None or getattr(context, "decision", None) is None:
        return False
    manager = getattr(context, "provider_manager", None)
    if manager is None:
        # 若调用方注入了自定义/桩 context.decision 但未提供 provider_manager，仍放行
        return True
    try:
        if provider_id:
            prov = await manager.get_provider_by_id(provider_id)
            return prov is not None
        if getattr(manager, "curr_decision_provider_inst", None) is not None:
            return True
        insts = getattr(manager, "decision_provider_insts", None) or ()
        return len(insts) > 0
    except Exception:
        return False


def _make_boolean_question(instructions: str, criteria: dict[str, str]) -> Any:
    if DECISION_ENTITIES_AVAILABLE and DecisionBooleanQuestion is not None:
        return DecisionBooleanQuestion(instructions=instructions, criteria=criteria)
    return {"type": "noul", "instructions": instructions, "criteria": criteria}


async def _ask_via_astrbot(
    context: Any,
    questions_spec: dict[str, tuple[str, dict[str, str]]],
    state: str,
    *,
    provider_id: str,
    timeout_s: float,
) -> dict[str, float]:
    """通过 AstrBot ``context.decision.ask`` 批量提问。"""
    service = getattr(context, "decision", None)
    if service is None:
        raise RuntimeError("AstrBot context.decision 不可用")
    payload = {
        head: _make_boolean_question(instr, crit)
        for head, (instr, crit) in questions_spec.items()
    }
    answers = await asyncio.wait_for(
        service.ask(payload, state, provider_id=provider_id or None),
        timeout=timeout_s,
    )
    scores: dict[str, float] = {}
    for head in questions_spec:
        ans = (answers or {}).get(head)
        if ans is None:
            continue
        prob = getattr(ans, "probability", None)
        if prob is None and isinstance(ans, dict):
            prob = ans.get("noul", ans.get("probability"))
        try:
            scores[head] = float(prob)
        except (TypeError, ValueError):
            continue
    return scores


def _ask_via_http(
    questions_spec: dict[str, tuple[str, dict[str, str]]],
    state: str,
    *,
    url: str,
    model: str,
    key: str,
    timeout_s: float,
) -> dict[str, float]:
    """显式配置了外部 jev_break_url 时的兼容兜底（不依赖其它插件）。"""
    q_body = {
        head: {"type": "noul", "instructions": instr, "criteria": crit}
        for head, (instr, crit) in questions_spec.items()
    }
    body = json.dumps(
        {"model": model or DEFAULT_MODEL, "state": state, "questions": q_body},
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "astrbot-plugin-smart-segment/jev"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    last_err: Exception | None = None
    for attempt in range(2):
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            answers = (data or {}).get("answers") or {}
            scores: dict[str, float] = {}
            for head in questions_spec:
                item = answers.get(head) or {}
                try:
                    scores[head] = float(item.get("noul"))
                except (TypeError, ValueError):
                    continue
            return scores
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt == 0:
                time.sleep(0.2)
    raise RuntimeError(f"外部 Jev 请求失败: {last_err}")


async def _ask_decision(
    questions_spec: dict[str, tuple[str, dict[str, str]]],
    state: str,
    cfg: Any,
    *,
    context: Any = None,
) -> dict[str, float] | None:
    """优先走 AstrBot 判断模型；不可用且未配自定义 URL 时返回 None。"""
    timeout_s = max(0.3, _cfg_int(cfg, "jev_break_timeout_ms", 1200, 300, 10000) / 1000.0)
    provider_id = str(_cfg_get(cfg, "decision_provider_id", "") or "").strip()

    if await _decision_provider_ready(context, provider_id):
        try:
            return await _ask_via_astrbot(
                context,
                questions_spec,
                state,
                provider_id=provider_id,
                timeout_s=timeout_s,
            )
        except Exception:
            logger.debug("[SmartSegment] AstrBot 判断模型调用失败，回退规则切分", exc_info=True)
            return None

    url = str(_cfg_get(cfg, "jev_break_url", "") or "").strip()
    if not url:
        return None
    model = str(_cfg_get(cfg, "jev_break_model", "") or "").strip() or DEFAULT_MODEL
    key = str(_cfg_get(cfg, "jev_break_api_key", "") or "").strip()
    try:
        return await asyncio.to_thread(
            _ask_via_http,
            questions_spec,
            state,
            url=url,
            model=model,
            key=key,
            timeout_s=timeout_s,
        )
    except Exception:
        logger.debug("[SmartSegment] 外部 Jev 断句不可用，回退规则切分", exc_info=True)
        return None


# ---------------------------------------------------------------- 能力 1：聊天软边界语义打分

def _soft_boundary_state(clauses: list[list[Any]], candidate_indices: list[int]) -> str:
    parts: list[str] = []
    mark_map = {idx: MARKERS[k] for k, idx in enumerate(candidate_indices)}
    for i, (text, _kind) in enumerate(clauses):
        parts.append(text)
        if i in mark_map:
            parts.append(f" {mark_map[i]} ")
    return "".join(parts)


async def score_soft_cuts_async(
    text: str,
    cfg: Any,
    *,
    context: Any = None,
) -> dict[int, float] | None:
    """为普通单行聊天文本里的 `，；：` 候选边界做语义打分。

    Returns:
        ``{clause_idx: prob}`` 映射；未触发、未启用或异常时返回 ``None``。
    """
    if not _cfg_bool(cfg, "jev_break_enabled", False):
        return None
    mode = str(_cfg_get(cfg, "jev_mode", "smart") or "smart").strip().lower()
    if mode != "smart":
        return None
    body = _clean(text)
    min_len = _cfg_int(cfg, "jev_min_len", 20, 10, 120)
    if not body or "\n" in body or len(body) < min_len or len(body) > 160:
        return None
    if segmenter.is_structured(body):
        return None

    provider_id = str(_cfg_get(cfg, "decision_provider_id", "") or "").strip()
    cache_key = f"{provider_id}|{body}"
    with _cache_lock:
        if cache_key in _soft_cache:
            return _soft_cache[cache_key]

    masked, spans = segmenter.protect(body)
    clauses = segmenter._line_clauses(masked, spans)
    soft_indices = [
        i for i in range(len(clauses) - 1)
        if clauses[i][1] in ("weak", "strong", "soft")
    ]
    # V7：只要有 >=1 处候选软边界就交由 Jev 判定是否过关（不再要求至少 2 处，避免单逗号长句裸奔硬切）
    if not soft_indices:
        return None
    if len(soft_indices) > MAX_SOFT_CANDIDATES:
        soft_indices = soft_indices[:MAX_SOFT_CANDIDATES]

    state = _soft_boundary_state(clauses, soft_indices)
    questions_spec: dict[str, tuple[str, dict[str, str]]] = {}
    for k, _idx in enumerate(soft_indices):
        marker = MARKERS[k]
        questions_spec[f"s{k}"] = (
            (
                f"下面是一条准备发给群友的聊天回复，标号 ①②… 标出了标点后的候选拆分位置。"
                f"只判断标号 {marker} 这一处：在这里拆成前后两条独立发送的聊天气泡是否自然？"
                f"要求：前后各自语意完整、属于自然停顿/补充/话题或视角切换时判 true；"
                f"若会把「虽然…但是」「如果…就」「因为…所以」「不仅…还」或动宾/修饰短语截断，"
                f"或拆开后一截像半句话没说完，判 false。不要评判其它标号。"
            ),
            {
                "true": f"在 {marker} 处拆成两条气泡自然",
                "false": f"在 {marker} 处拆开不自然或截断语义",
            },
        )

    raw_scores = await _ask_decision(questions_spec, state, cfg, context=context)
    if not raw_scores:
        return None

    mapped: dict[int, float] = {}
    for k, clause_idx in enumerate(soft_indices):
        sc = raw_scores.get(f"s{k}")
        if sc is not None:
            mapped[clause_idx] = sc
    if not mapped:
        return None

    with _cache_lock:
        if len(_soft_cache) >= CACHE_LIMIT:
            _soft_cache.clear()
        _soft_cache[cache_key] = mapped

    if _cfg_bool(cfg, "debug_log", False):
        summary = ", ".join(f"{MARKERS[k]}={mapped[idx]:.2f}" for k, idx in enumerate(soft_indices) if idx in mapped)
        logger.info("[SmartSegment] Jev 软边界打分: %s", summary)
    return mapped


# ---------------------------------------------------------------- 能力 2：过长无标点段安全切分

def _apply_masked_cuts(masked: str, spans: list[str], accepted_pos: list[int]) -> list[str]:
    """按遮蔽下标切分并还原，清理末尾软标点并兜底合并极短片段。"""
    if not accepted_pos:
        return [segmenter.restore(masked, spans).strip()]
    parts: list[str] = []
    prev = 0
    for pos in sorted(accepted_pos):
        seg = segmenter.restore(masked[prev:pos], spans).strip().rstrip("，、；： ")
        prev = pos
        if seg:
            parts.append(seg)
    tail = segmenter.restore(masked[prev:], spans).strip()
    if tail:
        parts.append(tail)

    merged: list[str] = []
    for piece in parts:
        if merged and len(piece) < 5:
            merged[-1] += piece
        else:
            merged.append(piece)
    return merged


_URL_RE = re.compile(r"https?://\S+")


def _overlong_eligible(piece: str, min_len: int) -> bool:
    if not piece or "\n" in piece or len(piece) < min_len:
        return False
    if "```" in piece:
        return False
    # 去掉 URL 后的可读文字仍达到阈值才切，避免短文配长链接误触发
    plain = _URL_RE.sub("", piece).strip()
    return len(plain) >= min_len


# 仅防止切出孤字/残词碎片（不设 14 字这类会误杀真人短原子句的高下限：真人消息近一半 <=14 字）
MIN_OVERLONG_SEG_BODY_CHARS = 3


def _prefix_matches_blocked(right_text: str, blocked_prefixes: list[str]) -> bool:
    """判断候选切点右侧文本是否紧接主分段已处理过的标点软边界（避免与主分段重复切割）。"""
    rt = str(right_text or "").lstrip("，、；： \t").strip()
    if len(rt) < 3:
        return False
    for bp in blocked_prefixes or []:
        b_norm = str(bp or "").lstrip("，、；： \t").strip()
        if len(b_norm) < 3:
            continue
        k = min(6, len(b_norm))
        if rt[:k] == b_norm[:k]:
            return True
    return False


def _split_respects_min_crumb_guard(masked: str, spans: list[str], positions: list[int]) -> list[str] | None:
    """切分并仅做「孤字/残词」级防碎片校验（正文 >=3 字即可，允许 4~13 字的自然短原子句）。"""
    res = _apply_masked_cuts(masked, spans, positions)
    if len(res) <= 1:
        return None
    for s in res:
        if segmenter._body_len(s) < MIN_OVERLONG_SEG_BODY_CHARS:
            return None
    return res


async def split_overlong_pieces_async(
    pieces: list[str],
    cfg: Any,
    *,
    context: Any = None,
    cap_max: int = 16,
    blocked_prefixes: list[str] | None = None,
) -> list[str]:
    """对真正超长的无换行片段做 Jev 语义补刀（V7.2：不碰主分段标点边界、不设短句字数禁令）。

    设计原则（依据真人语料标定：47% 真人消息 <=14 字，81% 连续连发序列含 <=13 字短气泡）：
    1. **边界归属分工，不推翻主分段**：`blocked_prefixes` 传入主分段已处理过的标点软边界右侧前缀
       （无论主分段当时判过关已切、还是判不过关保留），补刀一律不再碰这些标点位置，只评估
       主分段未覆盖的**无标点气口**（语气助词后、连词前等），自然杜绝「换宽松题重问同一批逗号」；
    2. **不拿字数卡短原子句**：取消 `<14 字放弃切分` 的硬限制——真人短句（4~13 字甚至 2~4 字完整短句）
       只要 Jev 判定边界语义自然（`score >= jev_threshold`）就允许切出；本地只保留最低「≥3 字」
       防孤字/残词兜底，绝不用长度下限杀掉正常短气泡；
    3. **补刀 prompt 明确承认短原子句合法**：要求拆开处语义停顿自然、每段是独立完整的表达，
       但明确「自然完整的短句/短反应句同样允许，不因字数短而判 false」，只禁截断与残缺承接。
    """
    if not pieces or not _cfg_bool(cfg, "jev_break_enabled", False):
        return pieces
    min_piece_len = _cfg_int(cfg, "jev_piece_len", 72, 20, 200)
    threshold = _cfg_int(cfg, "jev_break_threshold", 82, 50, 99) / 100.0
    provider_id = str(_cfg_get(cfg, "decision_provider_id", "") or "").strip()
    blocked_key = "|".join(sorted(str(b or "")[:8] for b in (blocked_prefixes or [])))

    out: list[str] = []
    asked_count = 0
    for piece in pieces:
        if not _overlong_eligible(piece, min_piece_len) or asked_count >= 2 or len(out) >= cap_max:
            out.append(piece)
            continue

        body = _clean(piece)
        cache_key = f"{provider_id}|overlong_v7_2|{int(threshold * 100)}|{blocked_key}|{body}"
        with _cache_lock:
            cached = _overlong_cache.get(cache_key)
            has_cache = cache_key in _overlong_cache
        if has_cache:
            out.extend(cached if cached else [piece])
            continue

        masked, spans, mpos = _candidates_masked(body, limit=MAX_OVERLONG_CANDIDATES)
        if blocked_prefixes and mpos:
            mpos = [
                pos for pos in mpos
                if not _prefix_matches_blocked(segmenter.restore(masked[pos:], spans), blocked_prefixes)
            ]
        if not mpos:
            out.append(piece)
            continue

        asked_count += 1
        state_parts, prev = [], 0
        for idx, pos in enumerate(mpos):
            state_parts.append(segmenter.restore(masked[prev:pos], spans))
            state_parts.append(f" {MARKERS[idx]} ")
            prev = pos
        state_parts.append(segmenter.restore(masked[prev:], spans))
        state = "".join(state_parts)

        questions_spec: dict[str, tuple[str, dict[str, str]]] = {}
        for idx in range(len(mpos)):
            marker = MARKERS[idx]
            questions_spec[f"c{idx}"] = (
                (
                    f"下面是一段较长的聊天文字，用 ①②③ 标出了若干候选断开位置。只判断标号 {marker} 这一处："
                    f"在这里把原话拆成前后两条独立发送的聊天气泡是否自然？"
                    f"要求：拆开处是自然的气口停顿，前后各自意思完整、不截断词或固定搭配，也不是承接上文才听得懂的半截句；"
                    f"注意：自然完整的短句或短反应句（哪怕只有几个字）完全可以单独发成一条，不要仅因为字数短就判 false；"
                    f"但如果拆出来像半句话没说完或缺主语谓语意思不全，则判 false。不要评判其它标号。"
                ),
                {
                    "true": f"在 {marker} 处断开自然且各自意思完整",
                    "false": f"在 {marker} 处拆开截断语义或成半句话",
                },
            )

        raw_scores = await _ask_decision(questions_spec, state, cfg, context=context)
        if not raw_scores:
            out.append(piece)
            continue

        hits = []
        for idx, pos in enumerate(mpos):
            sc = raw_scores.get(f"c{idx}", 0.0)
            if sc >= threshold:
                hits.append((sc, pos, MARKERS[idx]))

        # 贪心按分数从高到低挑选切点：仅拒绝会产生 <3 字孤字残渣的组合（允许正常短句气泡）
        hits.sort(key=lambda x: -x[0])
        max_new_cuts = max(1, min(3, cap_max - len(out)))
        accepted_pos: list[int] = []
        hit_by_pos = {pos: (sc, mk) for sc, pos, mk in hits}
        for _sc, pos, _mk in hits:
            if len(accepted_pos) >= max_new_cuts:
                break
            trial = sorted(accepted_pos + [pos])
            if _split_respects_min_crumb_guard(masked, spans, trial) is not None:
                accepted_pos = trial

        split_result = (
            _split_respects_min_crumb_guard(masked, spans, accepted_pos) if accepted_pos else None
        )
        if split_result is None:
            with _cache_lock:
                if len(_overlong_cache) >= CACHE_LIMIT:
                    _overlong_cache.clear()
                _overlong_cache[cache_key] = None
            out.append(piece)
            continue

        with _cache_lock:
            if len(_overlong_cache) >= CACHE_LIMIT:
                _overlong_cache.clear()
            _overlong_cache[cache_key] = split_result

        if _cfg_bool(cfg, "debug_log", False):
            chosen = [hit_by_pos[p] for p in sorted(accepted_pos) if p in hit_by_pos]
            logger.info(
                "[SmartSegment] Jev 过长段切分 %s -> %s",
                ", ".join(f"{mk}={sc:.2f}" for sc, mk in chosen),
                [s[:24] for s in split_result],
            )
        out.extend(split_result)

    return out


# 兼容旧调用名的同步封装
def refine(text: str, base_pieces: list[str], cfg: Any) -> list[str]:
    """仅保留兼容；主流程请用 ``score_soft_cuts_async`` 与 ``split_overlong_pieces_async``。"""
    if not _cfg_bool(cfg, "jev_break_enabled", False):
        return base_pieces
    url = str(_cfg_get(cfg, "jev_break_url", "") or "").strip()
    if not url:
        return base_pieces
    try:
        return asyncio.run(split_overlong_pieces_async(base_pieces, cfg, context=None))
    except Exception:
        return base_pieces


MAX_MULTILINE_CANDIDATES = 12


async def score_lines_soft_cuts_async(
    text: str,
    cfg: Any,
    *,
    context: Any = None,
) -> list[dict[int, float] | None] | None:
    """V7 多行聊天软边界批量打分：**合并成一次 Jev `ask` 请求**完成所有非空行的候选评分。

    返回与「非空行序列」一一对应的列表 `line_scores`：
    - 某行元素为 `dict`（含 `{}`）：表示该行已进入 Jev 准入模式，`segment` 只切该行分数达标的软边界；
      行内候选为空时也返回 `{}`，保证不会退化到字数硬切；
    - 某行元素为 `None`：表示该行因异常未获得有效结果（由调用方决定是否降级到保守本地准入）；
    - 返回顶层 `None` 仅当 Jev 未启用或整次调用失败（调用方统一走保守本地降级）。
    """
    if not _cfg_bool(cfg, "jev_break_enabled", False):
        return None
    mode = str(_cfg_get(cfg, "jev_mode", "smart") or "smart").strip().lower()
    if mode != "smart":
        return None
    body = str(text or "").strip()
    if not body or "\n" not in body or segmenter.is_structured(body):
        return None

    provider_id = str(_cfg_get(cfg, "decision_provider_id", "") or "").strip()
    cache_key = f"{provider_id}|multiline_v7|{body}"
    with _cache_lock:
        if cache_key in _soft_cache:
            return _soft_cache[cache_key]

    min_len = _cfg_int(cfg, "jev_min_len", 20, 10, 120)
    raw_lines = body.replace("\r\n", "\n").split("\n")
    non_empty = [ln.strip() for ln in raw_lines if ln.strip()]
    line_clause_map: list[list[list[Any]]] = []
    candidates_per_line: list[list[int]] = []
    total_cands = 0
    for ln in non_empty:
        masked, spans = segmenter.protect(ln)
        clauses = segmenter._line_clauses(masked, spans)
        soft_indices = [i for i in range(len(clauses) - 1) if clauses[i][1] in ("weak", "strong", "soft")]
        if len(ln) < min_len:
            soft_indices = []
        soft_indices = soft_indices[:MAX_SOFT_CANDIDATES]
        # 全局候选数预算限制（最多 MAX_MULTILINE_CANDIDATES），按行前顺序优先；被预算截断的行返回 {} 进入严格 Jev 准入（不乱切）
        if total_cands + len(soft_indices) > MAX_MULTILINE_CANDIDATES:
            soft_indices = soft_indices[: max(0, MAX_MULTILINE_CANDIDATES - total_cands)]
        total_cands += len(soft_indices)
        line_clause_map.append(clauses)
        candidates_per_line.append(soft_indices)

    # 全局编号 ①.. 拼进一段多行 state，一次 ask 完成所有问题
    flat: list[tuple[int, int]] = []  # (line_idx, clause_idx)
    state_lines: list[str] = []
    for li, (ln, clauses, s_idx) in enumerate(zip(non_empty, line_clause_map, candidates_per_line)):
        if not s_idx:
            state_lines.append(ln)
            continue
        parts: list[str] = []
        # 按当前行内候选在 flat 中的全局序号分配标号
        line_mark = {}
        for c_idx in s_idx:
            line_mark[c_idx] = MARKERS[len(flat)]
            flat.append((li, c_idx))
        for ci, (txt, _k) in enumerate(clauses):
            parts.append(txt)
            if ci in line_mark:
                parts.append(f" {line_mark[ci]} ")
        state_lines.append("".join(parts))

    state = "\n".join(state_lines)
    questions_spec: dict[str, tuple[str, dict[str, str]]] = {}
    for k in range(len(flat)):
        marker = MARKERS[k]
        questions_spec[f"s{k}"] = (
            (
                f"下面是一条准备发给群友的多行聊天回复（按换行分段），标号 ①②… 标出了某一行内的候选拆分位置。"
                f"只判断标号 {marker} 这一处：在同一行内，把标号前后的内容拆成两条独立发送的聊天气泡是否自然？"
                f"要求：前后各自语意完整、属于自然停顿/补充/话题或视角切换时判 true；"
                f"若会把「虽然…但是」「如果…就」「因为…所以」或动宾/修饰短语截断，或拆开后像半句话没说完，判 false。不要评判其它标号。"
            ),
            {
                "true": f"在 {marker} 处拆成两条气泡自然",
                "false": f"在 {marker} 处拆开不自然或截断语义",
            },
        )

    if not flat:
        # 全部行统一返回 {} 进入严格 Jev 准入模式（不乱切）
        out_empty = [{} for _ in non_empty]
        with _cache_lock:
            if len(_soft_cache) >= CACHE_LIMIT:
                _soft_cache.clear()
            _soft_cache[cache_key] = out_empty
        return out_empty

    raw_scores = await _ask_decision(questions_spec, state, cfg, context=context)
    if not raw_scores:
        return None

    out_scores: list[dict[int, float] | None] = [dict() for _ in non_empty]
    for k, (li, c_idx) in enumerate(flat):
        val = raw_scores.get(f"s{k}")
        if val is not None and li < len(out_scores) and out_scores[li] is not None:
            out_scores[li][c_idx] = val

    with _cache_lock:
        if len(_soft_cache) >= CACHE_LIMIT:
            _soft_cache.clear()
        _soft_cache[cache_key] = out_scores
    return out_scores
