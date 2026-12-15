# -*- coding: utf-8 -*-
"""拟人分段引擎 V6：结构感知 + 自适应段长 + 聊天软切。

设计依据（本地群聊语料，2026-12-15 重新统计；详见仓库 ``docs/DESIGN.md``）：

1. **真人短消息为主，且句长变异极大**：清理引用/@ 后的 100,274 条真人消息
   长度中位 9 字、P75 15、P90 25、P95 36、P99 76；但按"连续几条合起来"的
   总长分桶，真人单条平均长度会随总长线性增长——总长 21–40 时单条约 12.6 字，
   111–150 时约 46–58 字，151–220 时约 63–85 字。所以**不能用固定段长**，
   段长目标要随文本总长缩放：``target ≈ 0.40 × 总长``（限 8~90 字）。
2. **聊天吹水在逗号/分号/冒号处换气泡并省掉标点**：真人气泡 84% 不以任何标点
   结尾，以「，；：」结尾仅 0.1%；连续多发时约 46% 的边界前一条没有句末标点、
   后一条直接接文字。因此普通聊天允许在 `，；：` 处软切（切点处吃掉标点）。
3. **真正的问答/阐述长消息依靠结构与语义段落**：列表项、标题、表格行、代码块、
   空行是硬语义边界；列表项的「标题 + 链接 + 正文」是一个语义单元，可以保留
   换行；长句优先在句末（语义段落）断开；只有单个子句超过「段长目标 × 1.3」
   时才继续按 `，；：` 软切。

流程：
1. ``protect()``   把 URL / 代码 / 引号 / 括号 / 小数缩写 / 列表编号 / 数字区间
   替换成占位符，保证不会被误切；
2. 结构感知：有列表/标题/表格/代码块时按结构切 unit（硬边界，不跨 unit 合并）；
   其余按行（换行）切块；块内按句末切句、按 `，；：` 切子句；
3. 自适应打包：把子句合并到「目标段长」；句末句子达到阈值才独立成条；
   最后按段数上限合并（只在同一块内合并，不破坏结构边界）。

段数上限：短回复保底 ``max_segments``（默认 3），长回复/结构化回复最多
``max_segments_structured``（默认 16）；上限随总长 / 目标段长自然放大。
"""

from __future__ import annotations

import math
import re

ENGINE_VERSION = "v6-adaptive-20261215"

# ---------------------------------------------------------------- 受保护片段

_PH = "\u0000"
_PH_RE = re.compile(_PH + r"(\d+)" + _PH)

_OPENERS = "（("
_CLOSERS = "）)"

PROTECT_PATTERNS = [
    # meme_manager 的语义图片标记整段保护：任何情况下都不能被拆断。
    ("meme_marker", re.compile(r"&&[^&\n]{1,256}&&")),
    ("code_fence", re.compile(r"```[\s\S]*?```")),
    ("inline_code", re.compile(r"`[^`\n]+`")),
    ("url", re.compile(r"https?://[^\s\u4e00-\u9fff（）()\[\]<>\"'，。！？]+")),
    ("md_link", re.compile(r"\[[^\]\n]{0,80}\]\([^)\n]{0,200}\)")),
    ("full_quote", re.compile(r"“[^”]*”")),
    ("ascii_dquote", re.compile(r'"[^"\n]*"')),
    ("corner", re.compile(r"「[^」]*」")),
    ("white_corner", re.compile(r"『[^』]*』")),
    (
        "abbrev",
        re.compile(
            r"\b(?:Mr|Mrs|Ms|Dr|Prof|St|Jr|Sr|vs|etc|e\.g|i\.e|U\.S|a\.m|p\.m)\.",
            re.I,
        ),
    ),
    # 英文式缩写/首字母词：A.R.O.N.A / R.I.P / U.S. 这类「字母+点」的连写
    # 中间的点不是句末，SENT_END 的「. 后接大写字母」会把它们切开，
    # 所以整段保护成一个原子。（至少两个「字母.」才算，避免误伤正常句号）
    ("dotted_acronym", re.compile(r"(?:[A-Za-z]\.){2,}")),
    # 行首/空白后的列表编号（"1. 标题" / "1.标题" / "1、标题" / "1) 标题"）整体保护：
    # find_cuts 的 ". 后接空白/中文" 规则会把 "1." 当句末，导致编号与标题被拆开；
    # 无空格的 "1.标题" 同样要保护，(?!\d) 避免误伤 "1.5 倍" 这类小数。
    ("list_marker", re.compile(r"(?m)(?:^|(?<=\s))\d{1,2}[.、)）](?!\d)[ \t]*")),
    # 数字/字母区间（1~3、10 ~ 20、1.5~2.5、v1~v2）整段保护，
    # 否则「~」会被当句末切开，出现「速度就 1~」/「3 tok/s」这种断句。
    (
        "num_range",
        re.compile(
            r"(?:[0-9]+(?:\.[0-9]+)?|[A-Za-z][0-9]*)\s*[~～]\s*"
            r"(?:[0-9]+(?:\.[0-9]+)?|[A-Za-z][0-9]*)"
        ),
    ),
]


def _paren_spans(text):
    """扫描配对括号的区间，全角/半角可互换配对（真实语料常见混用）。"""
    stack, spans = [], []
    for i, ch in enumerate(text):
        if ch in _OPENERS:
            stack.append(i)
        elif ch in _CLOSERS and stack:
            spans.append((stack.pop(), i + 1))
    return spans


def protect(text):
    """把受保护片段替换成占位符。

    Returns:
        (遮蔽后文本, 还原表)
    """
    spans, out = [], text
    # 括号由内向外替换，保证嵌套正确（必须按起点倒序，否则偏移错位）
    for start, end in sorted(_paren_spans(text), key=lambda x: x[0], reverse=True):
        spans.append(out[start:end])
        out = out[:start] + f"{_PH}{len(spans) - 1}{_PH}" + out[end:]

    for _name, pattern in PROTECT_PATTERNS:

        def repl(match):
            spans.append(match.group(0))
            return f"{_PH}{len(spans) - 1}{_PH}"

        new = pattern.sub(repl, out)
        while new != out:
            out = new
            new = pattern.sub(repl, out)

    return out, spans


def restore(text, spans):
    """递归还原占位符——受保护片段内部可能又含占位符。"""
    prev = None
    for _ in range(8):
        if prev == text:
            break
        prev = text
        text = _PH_RE.sub(lambda m: spans[int(m.group(1))], text)
    return text.replace(_PH, "")


# ---------------------------------------------------------------- 句末扫描

SENT_END = re.compile(
    r"[。！？]+"
    r"|[!?]+(?=\s|$|[\u4e00-\u9fff])"
    r"|(?<![0-9A-Za-z])[~～]+(?![0-9A-Za-z])"
    r"|[—]{2,}"
    r"|[…]+|[.]{3,}"
    r"|\.(?=\s|$)|\.(?=[A-Z\u4e00-\u9fff])"
)

TAIL_CHARS = "”’」』）)】》〕］｝\"]}"
QUOTE_CLOSERS = "”’」』"

# 软切点：中文从句标点。真人在这些位置直接换气泡并省掉标点（语料里气泡以
# 「，；：」结尾的仅 0.1%）；顿号「、」不切——它是枚举内部连接
# （配口型、PhysBone、表情菜单…），语料里以顿号结尾的气泡只有 1/23767。
SOFT_END = re.compile(r"[，；：]")
# 软切点被吃掉后，用于清理气泡末尾残留标点的集合（顿号只清不切）。
SOFT_STRIP = "，；：、,;: \t"

# 句末标点：真人聊天里这些位置基本都会换气泡（即使总长很短）。
SENT_TAIL = "。！？~～…—"
# 句末闭合引号/括号也视为句末尾缀。
SENT_PUNCT = SENT_TAIL + "”’」』）)】》"

# 起首的极短语气/拟声词（如「唔……」「嗯！」），单独成条更自然。
_INTERJECTION_ELLIPSIS_RE = re.compile(
    r"^[唔嗯啊诶唉哦哈咦呵哎额呃噢喔嘿嗐]{1,3}(?:……|…{2,})"
)
INTERJECTION_RE = re.compile(r"^[唔嗯啊诶唉哦哈咦呵哎额呃噢喔嘿嗐]{1,2}(?:……|…|。|！|？|，|~|～)?$")

# 结构元素（问答/阐述类长消息）：列表项 / 标题 / 表格 / 代码块。
_STRUCT_LIST_LINE_RE = re.compile(
    r"^[ \t]*(?:\d{1,2}[.、)）](?!\d)[ \t]*|[（(]\d{1,2}[)）][ \t]*|[-*•](?:[ \t]+|(?=[^\d\s])))"
)
_HEADING_RE = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\S")
_TABLE_RE = re.compile(r"(?m)^[ \t]*\|.*\|[ \t]*$")
_BLANK_RE = re.compile(r"\n[ \t]*\n+")


def _ends_with_sentence(text):
    """判断片段是否以句末标点（含“。”/「！」等带引号结尾）收尾。"""
    t = text.rstrip()
    if not t:
        return False
    if t[-1] in SENT_TAIL:
        return True
    return len(t) >= 2 and t[-1] in QUOTE_CLOSERS and t[-2] in SENT_TAIL


def find_cuts(masked, spans=None):
    """在遮蔽文本上找句末切点，返回每段结束下标。"""
    cuts = []
    for match in SENT_END.finditer(masked):
        end = match.end()
        while end < len(masked):
            ch = masked[end]
            if ch in TAIL_CHARS:
                end += 1
            elif ch == _PH:
                nxt = masked.find(_PH, end + 1)
                if nxt == -1:
                    break
                end = nxt + 1
            else:
                break
        cuts.append(end)

    # 被 protect() 整段遮蔽的引文若自身以句末标点收尾（如「“快睡吧。”明天再聊」），
    # 允许在引号闭合处之后断开，既不拆开引号本身，也不把引文后文粘成一整条。
    if spans:
        for match in _PH_RE.finditer(masked):
            orig = spans[int(match.group(1))]
            if len(orig) >= 4 and orig[-1] in QUOTE_CLOSERS and orig[-2] in SENT_TAIL:
                end = match.end()
                nxt = masked[end : end + 1]
                if not nxt or nxt not in "，、；：”’」』）)】》〕］｝\"]}" + SENT_TAIL:
                    cuts.append(end)

    return sorted(set(cuts))


# ---------------------------------------------------------------- 自适应参数


def _clamp(value, low, high):
    return max(low, min(high, value))


def target_for(total, *, ratio=0.40, target_min=8, target_max=90):
    """目标段长：随总长线性缩放（真人语料：总长 21–40 → ~12–17 字，151–220 → ~63–85 字）。"""
    return int(_clamp(round(total * ratio), target_min, target_max))


def is_structured(text):
    """是否带问答/阐述类结构：列表项 / 标题 / 表格 / 代码块。"""
    if "```" in text or _HEADING_RE.search(text) or _TABLE_RE.search(text):
        return True
    return any(_STRUCT_LIST_LINE_RE.match(line) for line in text.split("\n"))


def _split_by_cuts(masked, spans):
    """按句末切块（遮蔽文本），返回遮蔽片段列表。"""
    cuts = find_cuts(masked, spans=spans)
    out, prev = [], 0
    for end in cuts:
        piece = masked[prev:end]
        prev = end
        if piece.strip():
            out.append(piece)
    if masked[prev:].strip():
        out.append(masked[prev:])
    return out


def _split_clauses(masked_piece):
    """按 `，；：` 切子句（标点跟随左子句），不拆换行。"""
    parts, start = [], 0
    for m in SOFT_END.finditer(masked_piece):
        parts.append(masked_piece[start : m.end()])
        start = m.end()
    if masked_piece[start:]:
        parts.append(masked_piece[start:])
    return parts or [masked_piece]


def _line_clauses(masked_piece, spans):
    """一块文本（行或结构化 unit）→ [[还原后文本, 是否句末], ...]。

    块内先按句末切句，句内再按 `，；：` 切子句；句子最后一条标 ``is_sentence_end``。
    """
    chunks = _split_by_cuts(masked_piece, spans)
    items = []
    for ci, ch in enumerate(chunks):
        parts = _split_clauses(ch)
        restored = [restore(p, spans).strip() for p in parts]
        restored = [r for r in restored if r]
        for k, r in enumerate(restored):
            is_sent = k == len(restored) - 1 and (
                ci < len(chunks) - 1 or _ends_with_sentence(r)
            )
            items.append([r, is_sent])
    return items


def _structure_units(masked_text, spans=None):
    """结构文本 → 语义单元（unit）列表，每个 unit 为一段遮蔽文本。

    - 空行分大块；
    - 每个列表项起始行、每个表格行、每个标题行另起 unit；
    - 列表项内其余行（标题 / 链接 / 正文）并入该 unit（可保留换行）。
    """
    def restored(line):
        return restore(line, spans) if spans is not None else line

    blocks = re.split(r"\n[ \t]*\n+", masked_text.strip())
    units = []
    for block in blocks:
        cur = []
        for line in block.split("\n"):
            if not line.strip():
                continue
            plain = restored(line)
            is_list = bool(_STRUCT_LIST_LINE_RE.match(plain))
            is_table = bool(_TABLE_RE.match(plain))
            is_heading = bool(_HEADING_RE.match(plain))
            if (is_list or is_table or is_heading) and cur:
                units.append("\n".join(cur))
                cur = []
            cur.append(line)
            if is_table or is_heading:
                units.append("\n".join(cur))
                cur = []
        if cur:
            units.append("\n".join(cur))
    return units


def _merge_pair(a, b):
    """段数上限触发合并时的连接：尽量补回被吃掉的标点，不硬拼成病句。"""
    la = a.rstrip()[-1:] if a.strip() else ""
    lb = b.lstrip()[:1] if b.strip() else ""
    if la and (la in SENT_PUNCT or la in "，；：、"):
        return a + b
    if lb and lb in "，。！？；：、":
        return a + b
    return a + "，" + b


def _pack_line_items(items, *, target, max_len, sentence_flush):
    """同一行/unit 内的子句打包成 raw bubbles（保留原始标点，末尾统一清理）。

    规则：
    - 句末句子：长度达到 ``sentence_flush``（或语气省略号）时独立成条，否则
      并入下一句一起凑到目标段长（长消息里短句聚合，短消息里句子够短就太小、
      不会被无意义拆开）；
    - 子句：累计长度达到 ``target`` 就封口；再拼下去会超过 ``max_len`` 也封口；
    - 这样短消息（target≈8–15）会在 `，；：` 处大量软切出短气泡，长消息
      （target≈60–90）则以句末/语义段落为主，气泡自然变长。
    """
    bubbles, buf = [], ""
    for text, is_sent in items:
        if not buf:
            buf = text
        else:
            blen = len(buf.rstrip())
            clen = len(text)
            flush = False
            if is_sent and _ends_with_sentence(buf) and (
                blen >= sentence_flush or _INTERJECTION_ELLIPSIS_RE.match(buf.strip())
            ):
                flush = True
            elif blen >= target or blen + clen > max_len:
                flush = True
            if flush:
                bubbles.append(buf)
                buf = text
            else:
                buf += text
        if is_sent and buf:
            tail = buf.rstrip()
            if _ends_with_sentence(tail) and (
                len(tail) >= sentence_flush or _INTERJECTION_ELLIPSIS_RE.match(tail.strip())
            ):
                bubbles.append(buf)
                buf = ""
    if buf.strip():
        bubbles.append(buf)
    return bubbles


def _cap_merge(items, limit, *, allow_cross_group=True):
    """段数上限：优先在同一块/unit 内合并最短的相邻段，不破坏结构边界。"""
    while len(items) > limit:
        same = [i for i in range(len(items) - 1) if items[i][1] == items[i + 1][1]]
        pool = same or (list(range(len(items) - 1)) if allow_cross_group else [])
        if not pool:
            break
        i = min(pool, key=lambda k: len(items[k][0]) + len(items[k + 1][0]))
        items[i] = (_merge_pair(items[i][0], items[i + 1][0]), items[i][1])
        del items[i + 1]
    return items


def segment(
    text,
    *,
    ratio=0.40,
    target_min=8,
    target_max=90,
    max_ratio=1.3,
    sentence_ratio=0.5,
    cap_min=3,
    cap_max=16,
    structured_enabled=True,
):
    """把一段回复切成若干条消息。

    Args:
        text: 原始回复文本。
        ratio: 目标段长系数（目标 ≈ 总长 × ratio，限 target_min~target_max）。
        target_min: 目标段长下限（字）。
        target_max: 目标段长上限（字）。
        max_ratio: 单段硬上限系数（max_len = max(32, 目标 × max_ratio)）。
        sentence_ratio: 句末独立成条的阈值系数（限 5~24 字）。
        cap_min: 短回复保底段数上限（默认 3）。
        cap_max: 长回复/结构化回复最多段数（默认 16）。
        structured_enabled: 是否启用结构感知（列表/标题/表格/代码块边界）。

    Returns:
        分段列表；空输入返回空列表。
    """
    stripped = str(text or "").strip().replace("\r\n", "\n").replace("\r", "\n")
    if not stripped:
        return []

    total = len(stripped)
    target = target_for(total, ratio=ratio, target_min=target_min, target_max=target_max)
    max_len = max(32, int(round(target * max_ratio)))
    sentence_flush = int(_clamp(round(target * sentence_ratio), 5, 24))

    masked, spans = protect(stripped)
    structured = bool(structured_enabled) and is_structured(stripped)

    items = []  # (raw_bubble, group_id)

    if structured:
        for gi, unit_masked in enumerate(_structure_units(masked, spans)):
            clauses = _line_clauses(unit_masked, spans)
            if not clauses:
                continue
            for bubble in _pack_line_items(
                clauses, target=target, max_len=max_len, sentence_flush=sentence_flush
            ):
                items.append((bubble, gi))
        # 结构边界不跨 unit 合并；只有 unit 数本身超过上限时才跨 unit
        items = _cap_merge(items, cap_max, allow_cross_group=len({g for _, g in items}) > cap_max)
    else:
        # 聊天：换行是硬边界（每个非空行独立打包）；行内按句末 + 软标点切
        lines = [ln for ln in masked.split("\n") if ln.strip()]
        for gi, line in enumerate(lines):
            clauses = _line_clauses(line, spans)
            if not clauses:
                continue
            for bubble in _pack_line_items(
                clauses, target=target, max_len=max_len, sentence_flush=sentence_flush
            ):
                items.append((bubble, gi))
        limit = int(_clamp(math.ceil(total / max(1, target * 0.9)), cap_min, cap_max))
        items = _cap_merge(items, limit, allow_cross_group=True)

    out = []
    for bubble, _ in items:
        bubble = bubble.strip().rstrip(SOFT_STRIP).strip()
        if bubble:
            out.append(bubble)
    return out


__all__ = [
    "ENGINE_VERSION",
    "INTERJECTION_RE",
    "PROTECT_PATTERNS",
    "SENT_END",
    "SOFT_END",
    "SENT_TAIL",
    "find_cuts",
    "is_structured",
    "protect",
    "restore",
    "segment",
    "target_for",
]
