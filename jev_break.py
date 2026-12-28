# -*- coding: utf-8 -*-
"""V8 语义辅助分段：基于方案选择题（Choice）的贝叶斯边际软切判定。

设计要点（2026-12-28 校准实验标定）：
1. **方案选择题（路线 1）**：为每个含软候选的硬单元列出代表性切法方案（含「不拆开」保底项），
   让判断模型直接比较具体分段效果并给出各方案概率分布，而不是逐点问抽象的是非概率。
2. **贝叶斯边际支持率（BMA marginal）**：某软切点 ``k`` 的支持率 ``mA[k]`` = 所有包含该切点的
   候选方案概率之和；``mA[k] >= soft_threshold``（默认 0.50，即过半方案支持在此下刀）才准入。
3. **一次请求问完全部硬单元**：把各硬单元的方案题放入同一个 ``questions`` 字典一次发完。
   候选超预算（默认 48 个全局候选）时**按硬单元轮询均摊名额**，绝不只喂前两行饿死后面。
4. **绕过 AstrBot 4.30.5 的 choice 解析缺陷（不改系统文件）**：
   官方 ``SystemOneDecisionProvider.ask`` 对 ``choice`` 答案强制要求 ``confidence`` 字段，
   而 Moark ``/systemone`` 的 ``choice`` 响应只返回 ``choice`` 与 ``probabilities``，导致全部报
   ``Invalid choice answer``。本模块直接复用该 provider 实例自带的 ``httpx.AsyncClient``
   （自带鉴权 header、连接池与并发信号量）发送完全一致的 ``systemone`` payload，本地直接解析
   ``choice`` + ``probabilities``，不修改任何 site-packages 文件。
   若 provider 非 systemone HTTP 形态（例如测试桩 ``context.decision``），自动回退 ``context.decision.ask``。
5. **降级安全铁律**：任何超时、异常、缺失配置或返回不完整，统一返回 ``None``。
   上层收到 ``None`` 只做硬边界切分，绝不退回任何按字数切逗号/分号的本地规则。
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import re
import threading
from typing import Any

from astrbot.api import logger

try:
    from astrbot.core.provider.entities import (
        DecisionBooleanQuestion,
        DecisionChoiceQuestion,
    )
except Exception:  # pragma: no cover - 极简测试桩环境
    class DecisionChoiceQuestion:  # type: ignore[no-redef]
        def __init__(self, instructions: str, criteria: dict[str, str]) -> None:
            self.instructions = instructions
            self.criteria = criteria

    class DecisionBooleanQuestion:  # type: ignore[no-redef]
        def __init__(self, instructions: str, criteria: dict[str, str] | None = None) -> None:
            self.instructions = instructions
            self.criteria = criteria

from . import segmenter

LOG = "[SmartSegment]"
MARKERS = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"

_CACHE_LIMIT = 256
# provider_id|model|body -> {global_cand_idx: marginal_prob} | None
_plan_cache: dict[str, dict[int, float] | None] = {}
_cache_lock = threading.Lock()

# 单次请求最大软候选数上限（限制 payload 体量与题目数，按硬单元均匀分配名额）
MAX_PLAN_CANDIDATES_TOTAL = 48
# 单个硬单元方案题的最大选项数（含「不拆开」保底项）
MAX_PLAN_OPTIONS_PER_UNIT = 8


def clear_cache() -> None:
    with _cache_lock:
        _plan_cache.clear()


def _cfg_get(cfg: Any, key: str, default: Any = None) -> Any:
    if cfg is None:
        return default
    if isinstance(cfg, dict):
        return cfg.get(key, default)
    try:
        return cfg.get(key, default)
    except Exception:
        return getattr(cfg, key, default)


def _cfg_bool(cfg: Any, key: str, default: bool) -> bool:
    val = _cfg_get(cfg, key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val) if val is not None else default


def _cfg_int(cfg: Any, key: str, default: int, low: int, high: int) -> int:
    try:
        v = int(_cfg_get(cfg, key, default))
    except (TypeError, ValueError):
        v = default
    return max(low, min(high, v))


def _clean(text: str) -> str:
    return str(text or "").strip()


def _soft_strip(s: str) -> str:
    return str(s or "").strip().rstrip(segmenter.SOFT_STRIP).strip()


# ---------------------------------------------------------------- 方案选项构造（与校准实验严格一致）

def _unit_clause_map(unit_text: str) -> list[str]:
    masked, spans = segmenter.protect(unit_text)
    ph_spans = segmenter._placeholder_spans(masked)
    ms = [m for m in segmenter.SOFT_PUNCT_RE.finditer(masked) if not segmenter._in_spans(m.start(), ph_spans)]
    bounds = [0] + [m.end() for m in ms] + [len(masked)]
    out = []
    for i in range(len(bounds) - 1):
        raw = segmenter.restore(masked[bounds[i]:bounds[i + 1]], spans).strip()
        if raw:
            out.append(raw)
    return out


def _all_cut_combos(n: int, max_options: int = MAX_PLAN_OPTIONS_PER_UNIT) -> list[tuple[int, ...]]:
    """为含 n 个可切软候选的硬单元挑选最多 max_options-1 个代表性切法组合（不含空集）。"""
    if n <= 0:
        return []
    if n <= 3:
        combos: list[tuple[int, ...]] = []
        for r in range(1, n + 1):
            for c in itertools.combinations(range(n), r):
                combos.append(c)
        return combos[: max(0, max_options - 1)]

    ordered: list[tuple[int, ...]] = []
    singles = sorted([(abs(i - (n - 1) / 2.0), i) for i in range(n)])
    for _, i in singles:
        ordered.append((i,))
    for i in range(n - 1):
        ordered.append((i, i + 1))
    ordered.append(tuple(range(n)))
    seen: set[tuple[int, ...]] = set()
    out: list[tuple[int, ...]] = []
    for c in ordered:
        if c not in seen:
            seen.add(c)
            out.append(c)
        if len(out) >= max_options - 1:
            break
    return out


def _select_balanced_cands(cands: list[dict], limit: int) -> list[dict]:
    """按硬单元轮询均摊名额，保证每个硬单元都有代表候选，而不是按全文顺序截断饿死后面的行。"""
    if len(cands) <= limit:
        return list(cands)
    by_unit: dict[int, list[dict]] = {}
    for c in cands:
        by_unit.setdefault(c["unit_idx"], []).append(c)
    selected: list[dict] = []
    round_idx = 0
    while len(selected) < limit:
        added_this_round = False
        for ui in sorted(by_unit.keys()):
            bucket = by_unit[ui]
            if round_idx < len(bucket):
                selected.append(bucket[round_idx])
                added_this_round = True
                if len(selected) >= limit:
                    break
        if not added_this_round:
            break
        round_idx += 1
    selected.sort(key=lambda c: c["idx"])
    # 重新映射连续全局标号，保证标号连续可读
    remap = {old["idx"]: new_i for new_i, old in enumerate(selected)}
    for new_i, c in enumerate(selected):
        c["plan_idx"] = new_i
    for old_idx, new_i in remap.items():
        pass
    return selected


def build_plan_questions(text: str, cfg: Any) -> tuple[dict[str, Any], dict[str, dict], str, list[dict]] | None:
    """为整篇文本构造方案选择题集合。

    Returns:
        ``(questions, meta_by_head, state_text, ordered_selected_cands)``；无软候选时返回 ``None``。
        ``meta_by_head[head]["opt_map"]`` 的值为选中的候选对象列表（每个含原 ``idx`` 与 ``plan_idx``）。
    """
    tilde_min = _cfg_int(cfg, "tilde_merge_min_chars", 5, 0, 12)
    struct_enabled = _cfg_bool(cfg, "structured_enabled", True)
    hunits, cands = segmenter.extract_soft_candidates(
        text,
        tilde_merge_min_chars=tilde_min,
        structured_enabled=struct_enabled,
    )
    if not cands:
        return None

    budget = _cfg_int(cfg, "max_plan_candidates_total", MAX_PLAN_CANDIDATES_TOTAL, 6, 120)
    selected = _select_balanced_cands(cands, budget)
    for pi, c in enumerate(selected):
        c["plan_idx"] = pi

    by_unit: dict[int, list[dict]] = {}
    for c in selected:
        by_unit.setdefault(c["unit_idx"], []).append(c)

    questions: dict[str, DecisionChoiceQuestion] = {}
    meta_by_head: dict[str, dict] = {}
    unit_order = sorted(by_unit.keys())

    for order_i, ui in enumerate(unit_order, start=1):
        u_cands = by_unit[ui]
        unit_text = hunits[ui]["text"]
        all_clauses = _unit_clause_map(unit_text)
        if len(all_clauses) < 2:
            continue

        # 将每个候选映射到它在 all_clauses 中对应的切缝位置（第几个子句之后）
        clause_end_map: dict[int, int] = {}  # plan_idx -> clause_end
        used_ce: set[int] = set()
        for c in u_cands:
            found = None
            for ai, ac in enumerate(all_clauses):
                if ai in used_ce:
                    continue
                if ac == c["left_clause"]:
                    found = ai
                    break
            if found is None:
                # 按顺序找最近可用的切缝
                for ai in range(len(all_clauses) - 1):
                    if ai not in used_ce:
                        found = ai
                        break
            if found is not None:
                used_ce.add(found)
                clause_end_map[c["plan_idx"]] = found

        # 在原始子句（含软标点）上做拼接预览
        combos = _all_cut_combos(len(u_cands), max_options=MAX_PLAN_OPTIONS_PER_UNIT)
        criteria: dict[str, str] = {}
        opt_map: dict[str, list[int]] = {}  # option_id -> 选中候选在原 text 中的全局 cand idx

        full_preview = _soft_strip(unit_text)
        criteria["o1"] = f"不拆开，整段作为一条气泡发：「{full_preview}」"
        opt_map["o1"] = []

        for oi, combo in enumerate(combos, start=2):
            chosen_local = list(combo)
            cut_ces = sorted({clause_end_map[c["plan_idx"]] for c in (u_cands[li] for li in chosen_local) if c["plan_idx"] in clause_end_map})
            pieces: list[str] = []
            prev = 0
            for ce in cut_ces:
                if ce + 1 > prev:
                    seg = "".join(all_clauses[prev:ce + 1])
                    pieces.append(_soft_strip(seg))
                    prev = ce + 1
            if prev < len(all_clauses):
                tail_seg = "".join(all_clauses[prev:]).strip()
                if tail_seg:
                    pieces.append(tail_seg)

            p_marks = "".join(MARKERS[c["plan_idx"]] if c["plan_idx"] < len(MARKERS) else f"#{c['plan_idx']}" for c in (u_cands[li] for li in chosen_local))
            all_unit_marks = {MARKERS[c["plan_idx"]] for c in u_cands if c["plan_idx"] < len(MARKERS)}
            p_mark_set = {m for m in p_marks}
            if len(u_cands) > 1 and p_mark_set and p_mark_set == all_unit_marks:
                label_desc = "本句内所有标号处都切"
            elif len(chosen_local) == 1:
                label_desc = f"只切标号 {p_marks} 处"
            else:
                label_desc = f"只切标号 {p_marks} 这几处"

            preview_str = " / ".join(f"「{p}」" for p in pieces if p)
            criteria[f"o{oi}"] = f"{label_desc}，分成 {len(pieces)} 条气泡：{preview_str}"
            opt_map[f"o{oi}"] = [u_cands[li]["idx"] for li in chosen_local]

        head = f"u{ui}"
        questions[head] = DecisionChoiceQuestion(
            instructions=(
                f"下面是一条准备发给 QQ 群友的完整回复，其中第 {order_i} 个语句单元是要判断的对象"
                f"（标号 ①②… 是全文统一的候选拆点位置）。"
                f"只针对第 {order_i} 个语句单元选择拆分方案：把它拆成多条连续发送的聊天气泡，哪个方案最自然、最像真人群友说话？"
                f"要求每条气泡读起来都是通顺完整的表达，不能把词组、修饰语或「如果…就」「虽然…但」等搭配从中间劈开。"
                f"如果整段连在一起一口气读完最自然、或者拆开后会显得零碎生硬，就选「不拆开」。"
            ),
            criteria=criteria,
        )
        meta_by_head[head] = {
            "unit_idx": ui,
            "unit_text": unit_text,
            "opt_map": opt_map,
            "order_idx": order_i,
        }

    if not questions:
        return None

    # 构造带全局标号的 state 文本
    state_parts: list[str] = []
    selected_by_unit: dict[int, list[dict]] = {}
    for c in selected:
        selected_by_unit.setdefault(c["unit_idx"], []).append(c)

    for ui, u in enumerate(hunits):
        utext = u["text"]
        if ui in selected_by_unit:
            uc_sorted = sorted(selected_by_unit[ui], key=lambda x: x["idx"])
            pos = 0
            for c in uc_sorted:
                fl = c["full_left"]
                rel = utext.find(fl, pos)
                if rel == -1:
                    rel = utext.find(fl)
                if rel != -1:
                    endpos = rel + len(fl)
                    state_parts.append(utext[pos:endpos])
                    mark = MARKERS[c["plan_idx"]] if c["plan_idx"] < len(MARKERS) else f"({c['plan_idx'] + 1})"
                    state_parts.append(f" {mark} ")
                    pos = endpos
            state_parts.append(utext[pos:])
        else:
            state_parts.append(utext)
        state_parts.append("\n")
    state = "".join(state_parts).rstrip("\n")

    return questions, meta_by_head, state, selected


def compute_marginal_scores(
    answers: dict[str, dict],
    meta_by_head: dict[str, dict],
) -> dict[int, float] | None:
    """把方案题的各方案概率汇总为每个全局候选下标的贝叶斯边际支持率 mA。"""
    if not answers:
        return None
    marginal: dict[int, float] = {}
    any_valid = False
    for head, meta in meta_by_head.items():
        ans = answers.get(head)
        if not isinstance(ans, dict):
            continue
        probs = ans.get("probabilities")
        if not isinstance(probs, dict):
            continue
        # 校验概率合法性
        clean_probs = {}
        for oid, pv in probs.items():
            try:
                fv = float(pv)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fv) and 0.0 <= fv <= 1.0:
                clean_probs[oid] = fv
        if not clean_probs:
            continue
        total_p = sum(clean_probs.values())
        if total_p <= 0:
            continue
        # 归一化避免浮点舍入误差导致总和 0.999999
        norm_factor = 1.0 / total_p if abs(total_p - 1.0) > 1e-6 and total_p > 0.5 else 1.0
        any_valid = True
        opt_map = meta["opt_map"]
        for oid, prob in clean_probs.items():
            p_norm = prob * norm_factor
            for gidx in opt_map.get(oid, []):
                marginal[gidx] = marginal.get(gidx, 0.0) + p_norm

    if not any_valid:
        return None
    return {k: round(v, 6) for k, v in marginal.items() if v > 0.0}


# ---------------------------------------------------------------- systemone HTTP 通道（容错解析 choice）与桩通道兼容

async def _find_systemone_provider(context: Any, provider_id: str) -> Any:
    """在 AstrBot 运行时中定位带 httpx.AsyncClient 的 systemone 判断模型实例。"""
    if context is None:
        return None
    pm = getattr(context, "provider_manager", None)
    if pm is None:
        return None

    prov = None
    try:
        if provider_id:
            inst_map = getattr(pm, "inst_map", None)
            if isinstance(inst_map, dict) and provider_id in inst_map:
                prov = inst_map[provider_id]
            else:
                getter = getattr(pm, "get_provider_by_id", None)
                if callable(getter):
                    prov = await getter(provider_id)
    except Exception:
        prov = None

    if prov is None:
        # 未显式指定或找不到指定 id：取默认启用的 decision provider
        try:
            insts = getattr(pm, "decision_provider_insts", None) or []
            if insts:
                prov = insts[0]
        except Exception:
            prov = None

    # 判断是否是 SystemOne HTTP provider（特征：有 base_url、model、client.post）
    if prov is not None and getattr(prov, "base_url", None) and getattr(prov, "model", None) and hasattr(getattr(prov, "client", None), "post"):
        return prov
    return None


def _to_systemone_payload_questions(questions: dict[str, Any]) -> dict[str, dict]:
    payload_q: dict[str, dict] = {}
    for head, q in questions.items():
        payload_q[head] = {
            "type": "choice",
            "instructions": str(q.instructions).strip(),
            "criteria": dict(q.criteria),
        }
    return payload_q


async def _ask_plan_via_http_client(
    provider: Any,
    questions: dict[str, Any],
    state: str,
    timeout_s: float,
) -> dict[str, dict] | None:
    """复用 systemone provider 自带的 httpx.AsyncClient 与并发信号量发请求，容错解析 choice 响应。"""

    async def _do() -> dict[str, dict] | None:
        payload = {
            "model": provider.model,
            "state": state,
            "questions": _to_systemone_payload_questions(questions),
        }
        resp = await provider.client.post(provider.base_url, json=payload)
        resp.raise_for_status()
        body = resp.json()
        raw_answers = body.get("answers") if isinstance(body, dict) else None
        if not isinstance(raw_answers, dict):
            logger.warning(f"{LOG} 判断模型返回缺少 answers 字段，回退硬边界")
            return None

        out: dict[str, dict] = {}
        for head in questions:
            ra = raw_answers.get(head)
            if not isinstance(ra, dict):
                logger.warning(f"{LOG} 判断模型缺少题目 {head} 的答案，回退硬边界")
                return None
            probs = ra.get("probabilities")
            choice = ra.get("choice")
            if not isinstance(probs, dict) or not probs or not isinstance(choice, str) or choice not in probs:
                logger.warning(f"{LOG} 题目 {head} 概率格式无效，回退硬边界")
                return None
            # 不强制要求服务端返回 confidence（Moark choice 不返回该字段）
            out[head] = {
                "type": "choice",
                "choice": choice,
                "probabilities": {str(k): float(v) for k, v in probs.items()},
            }
        return out

    try:
        sem = getattr(provider, "request_semaphore", None)
        if sem is not None and hasattr(sem, "__aenter__"):
            async with sem:
                return await asyncio.wait_for(_do(), timeout=timeout_s)
        return await asyncio.wait_for(_do(), timeout=timeout_s)
    except Exception as exc:
        logger.debug(f"{LOG} 方案选择题 HTTP 调用失败/超时（{exc!r}），回退纯硬边界")
        return None


async def _ask_plan_via_context_decision(
    context: Any,
    questions: dict[str, Any],
    state: str,
    provider_id: str,
    timeout_s: float,
) -> dict[str, dict] | None:
    """回退通道：当环境提供 `context.decision.ask`（如单元测试桩或非 systemone 决策接口）时调用。"""
    dec = getattr(context, "decision", None)
    if dec is None or not callable(getattr(dec, "ask", None)):
        return None

    async def _do():
        kwargs = {}
        if provider_id:
            kwargs["provider_id"] = provider_id
        return await dec.ask(questions, state, **kwargs)

    try:
        raw = await asyncio.wait_for(_do(), timeout=timeout_s)
        if not isinstance(raw, dict):
            return None
        out: dict[str, dict] = {}
        for head, ans in raw.items():
            if isinstance(ans, dict):
                # 已是字典格式（兼容简单测试桩直接返回 {"u0": {"probabilities": {...}}}）
                out[head] = ans
                continue
            probs = getattr(ans, "probabilities", None)
            choice = getattr(ans, "choice", None)
            if isinstance(probs, dict):
                out[head] = {"type": "choice", "choice": choice, "probabilities": dict(probs)}
        return out if out else None
    except Exception as exc:
        logger.debug(f"{LOG} context.decision.ask 方案题调用失败（{exc!r}），回退纯硬边界")
        return None


# ---------------------------------------------------------------- 主入口：软切边际支持率计算

async def score_soft_cuts_async(
    text: str,
    cfg: Any,
    *,
    context: Any = None,
) -> dict[int, float] | None:
    """V8 唯一软切打分入口：方案选择题 → 贝叶斯边际支持率。

    Returns:
        ``{cand_idx: mA}``；``mA`` 为支持在该下标切开的方案总概率（0~1）。
        未开启、无软候选、超时或异常时返回 ``None``（上层只做纯硬边界切分）。
    """
    if not _cfg_bool(cfg, "jev_break_enabled", False):
        return None
    body = _clean(text)
    if not body:
        return None
    min_len = _cfg_int(cfg, "jev_min_len", 6, 0, 40)
    if len(body) < min_len:
        # 极短句本身几乎没有多子句意义，但仍先走 extract_soft_candidates 看有没有合格软候选
        pass

    provider_id = str(_cfg_get(cfg, "decision_provider_id", "") or "").strip()
    tilde_min = _cfg_int(cfg, "tilde_merge_min_chars", 5, 0, 12)
    struct_enabled = _cfg_bool(cfg, "structured_enabled", True)
    budget = _cfg_int(cfg, "max_plan_candidates_total", MAX_PLAN_CANDIDATES_TOTAL, 6, 120)
    cache_key = f"{provider_id}|v8_bma|{tilde_min}|{struct_enabled}|{budget}|{body}"

    with _cache_lock:
        if cache_key in _plan_cache:
            return _plan_cache[cache_key]

    built = build_plan_questions(body, cfg)
    if built is None:
        return {}
    questions, meta_by_head, state, _selected = built

    timeout_ms = _cfg_int(cfg, "jev_break_timeout_ms", 2500, 300, 15000)
    timeout_s = timeout_ms / 1000.0

    raw_answers = None
    sysone_prov = await _find_systemone_provider(context, provider_id)
    if sysone_prov is not None:
        raw_answers = await _ask_plan_via_http_client(sysone_prov, questions, state, timeout_s)

    if raw_answers is None:
        # HTTP 通道不可用/失败时，尝试 context.decision 回退通道（测试桩或非 systemone provider）
        raw_answers = await _ask_plan_via_context_decision(
            context, questions, state, provider_id, timeout_s
        )

    if raw_answers is None:
        with _cache_lock:
            if len(_plan_cache) >= _CACHE_LIMIT:
                _plan_cache.clear()
            _plan_cache[cache_key] = None
        return None

    marginal = compute_marginal_scores(raw_answers, meta_by_head)
    if marginal is None:
        with _cache_lock:
            if len(_plan_cache) >= _CACHE_LIMIT:
                _plan_cache.clear()
            _plan_cache[cache_key] = None
        return None

    with _cache_lock:
        if len(_plan_cache) >= _CACHE_LIMIT:
            _plan_cache.clear()
        _plan_cache[cache_key] = marginal

    if _cfg_bool(cfg, "debug_log", False):
        try:
            summary = ", ".join(
                f"#{idx}={sc:.2f}" for idx, sc in sorted(marginal.items(), key=lambda x: -x[1])[:6]
            )
            logger.info(f"{LOG} V8 软切边际支持率: {summary}")
        except Exception:
            pass
    return marginal


__all__ = [
    "build_plan_questions",
    "clear_cache",
    "compute_marginal_scores",
    "score_soft_cuts_async",
]
