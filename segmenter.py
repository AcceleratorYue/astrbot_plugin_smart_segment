# -*- coding: utf-8 -*-
"""拟人分段引擎 V6.1：结构感知 + 自适应段长 + 聊天软切 + 分级语义边界。

设计依据（本地群聊语料，2026-12-15 重新统计；详见仓库 ``docs/DESIGN.md``）：

1. **真人短消息为主，且句长变异极大**：清理引用/@ 后的 100,274 条真人消息
   长度中位 9 字、P75 15、P90 25、P95 36、P99 76；但按"连续几条合起来"的
   总长分桶，真人单条平均长度会随总长线性增长——总长 21–40 时单条约 12.6 字，
   111–150 时约 46–58 字，151–220 时约 63–85 字。所以**不能用固定段长**，
   段长目标要随文本总长缩放：``target ≈ 0.40 × 总长``（限 8~90 字）。
2. **聊天吹水在逗号/分号/冒号处换气泡并省掉标点**：真人气泡 84% 不以任何标点
   结尾，以「，；：」结尾仅 0.1%；连续多发时约 46% 的边界前一条没有句末标点、
   后一条直接接文字。因此普通聊天允许在 `，；：` 处软切（切点处吃掉标点）。
3. **语义边界分级**（V6.1）：`。！？!?` 与英文句点是硬句末，直接成条；`；：` 是强
   语义点（并列/总分），累计够长就成条；`~ ～ … —` 是软收尾，够长才独立；逗号软切须经边界判定
   过关（V7 起）——下一条以 `；：` 结尾时优先补完当前语义单元再断。
4. **真正的问答/阐述长消息依靠结构与语义段落**：列表项、标题、表格行、代码块、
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

ENGINE_VERSION = "v7.1-overlong-aligned-20261228"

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
            r"(?<![A-Za-z])(?:Mr|Mrs|Ms|Miss|Dr|Prof|St|Jr|Sr|vs|etc|e\.g|i\.e|U\.S|a\.m|p\.m)\.",
            re.I,
        ),
    ),
    # 点分英文昵称/标识符（如 F.Adestein、Ricklos.N.Z）：末段至少 2 个字母或后接数字/连字符，
    # 避免把 R.I.P. / A.R.O.N.A 这类单字母缩写末尾的「.」吞进保护段导致后续断句失效。
    (
        "dotted_name",
        re.compile(r"(?<![A-Za-z])(?:[A-Za-z]{1,12}\.)+(?:[A-Za-z]{2,12}|[A-Za-z]{1,12}[0-9_-][A-Za-z0-9_-]*)(?![A-Za-z])"),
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
    # 比例/时间里的冒号（3：1、12:00、9:30）不是语义分隔点，整段保护，避免在「：」处切断
    ("ratio", re.compile(r"(?<![0-9])\d{1,2}(?:\.[0-9]+)?\s*[：:]\s*\d{1,2}(?:\.[0-9]+)?")),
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
# 空格编号（如 "1 立意：..."、"2 析爆火：..."）：仅当全文形成 1, 2, ... 序列时才算列表项，
# 避免把 "30 项榜单..." / "24 小时的趋势..." 误判为分点。
_SPACE_LIST_LINE_RE = re.compile(r"^[ \t]*(\d{1,2})[ \t]+[^\d\s]")
# 中文数字编号（如 "一、香巴拉..." / "（一）..."）：同样需成对/序列出现才算。
_CN_LIST_LINE_RE = re.compile(
    r"^[ \t]*(?:([一二三四五六七八九十]{1,2})[、.．)）]|[（(]([一二三四五六七八九十]{1,2})[)）])[ \t]*"
)
# 行内连续编号（模型在冒号或句末后未换行直接写 "：1 立意：... 2 析爆火：..." / "：1. ... 2. ..."）
_INLINE_DOT_SEQ_RE = re.compile(
    r"([：:。！？；;][ \t]*)(?<!\d)([1-9]\d?)(?=[.、)）](?!\d)[ \t]*[^\s\d。！？；;])"
)
_INLINE_SP_SEQ_RE = re.compile(
    r"([：:。！？；;][ \t]*)(?<!\d)([1-9]\d?)(?=[ \t]+[^\d\s\u0000，。！？；;：:]{1,12}[：:])"
)
_HEADING_RE = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\S")
_TABLE_RE = re.compile(r"(?m)^[ \t]*\|.*\|[ \t]*$")
_BLANK_RE = re.compile(r"\n[ \t]*\n+")


def _valid_space_list_nums(lines):
    """返回行首空格编号里构成 1, 2, ... 序列的编号集合。"""
    nums = []
    for ln in lines:
        m = _SPACE_LIST_LINE_RE.match(ln)
        if m:
            nums.append(int(m.group(1)))
    if len(nums) >= 2 and 1 in nums and 2 in nums:
        seq = set()
        expect = 1
        for n in nums:
            if n == expect:
                seq.add(n)
                expect += 1
        if len(seq) >= 2:
            return seq
    return set()


def _has_cn_list(lines):
    """是否含成对出现的中文编号项（一、二、...）。"""
    hits = []
    for ln in lines:
        m = _CN_LIST_LINE_RE.match(ln)
        if m:
            hits.append(m.group(1) or m.group(2))
    return len(hits) >= 2 and "一" in hits


def _is_list_line(plain_line, valid_space_nums, cn_list_active):
    if _STRUCT_LIST_LINE_RE.match(plain_line):
        return True
    if valid_space_nums:
        m = _SPACE_LIST_LINE_RE.match(plain_line)
        if m and int(m.group(1)) in valid_space_nums:
            return True
    if cn_list_active and _CN_LIST_LINE_RE.match(plain_line):
        return True
    return False


def _normalize_inline_lists(masked, spans):
    """把行内紧跟在冒号/句末后的连续分点（：1 xxx：... 2 xxx：... / ：1. ... 2. ...）拆出换行。

    只在保护占位符还原后仍非已有列表、且确认为 1..2 连续编号时插入换行；
    不触碰保护片段内部（URL/代码/引号/括号/时间等已遮蔽）。
    """
    if "\n" in masked and is_structured(restore(masked, spans)):
        return masked

    def _split_inline_with(pattern):
        # 收集每个非空行里的候选起点
        lines = masked.split("\n")
        out_lines = []
        changed = False
        for ln in lines:
            matches = list(pattern.finditer(ln))
            nums = [int(m.group(2)) for m in matches]
            # 允许 1 已经在行首、行内从 2 开始，或行内有 1 和 2
            line_starts_1 = bool(
                re.match(r"^[ \t]*(?:\u0000\d+\u0000|1(?:[.、)）]|\s+[^\d\s]{1,12}[：:]))", ln)
            )
            valid = (1 in nums and 2 in nums) or (line_starts_1 and 2 in nums)
            if not valid:
                out_lines.append(ln)
                continue
            # 确认严格递增序列
            expect = 2 if (line_starts_1 and 1 not in nums) else 1
            cut_offsets = []
            for m in matches:
                val = int(m.group(2))
                if val == expect:
                    cut_offsets.append(m.start(2))
                    expect += 1
            if not cut_offsets or (len(cut_offsets) < 2 and not line_starts_1):
                out_lines.append(ln)
                continue
            parts, prev = [], 0
            for pos in cut_offsets:
                seg = ln[prev:pos].rstrip()
                if seg:
                    parts.append(seg)
                prev = pos
            if ln[prev:].strip():
                parts.append(ln[prev:])
            out_lines.extend(parts)
            changed = True
        return "\n".join(out_lines) if changed else masked

    out = _split_inline_with(_INLINE_SP_SEQ_RE)
    if out == masked:
        out = _split_inline_with(_INLINE_DOT_SEQ_RE)
    if out != masked:
        list_pat = next((pat for name, pat in PROTECT_PATTERNS if name == "list_marker"), None)
        if list_pat is not None:
            def _mask_new_lm(m):
                spans.append(m.group(0))
                return f"{_PH}{len(spans) - 1}{_PH}"
            out = list_pat.sub(_mask_new_lm, out)
    return out


def _ends_with_sentence(text):
    """判断片段是否以句末标点（含“。”/「！」等带引号结尾）收尾。"""
    t = text.rstrip()
    if not t:
        return False
    if t[-1] in SENT_TAIL:
        return True
    return len(t) >= 2 and t[-1] in QUOTE_CLOSERS and t[-2] in SENT_TAIL


def _cut_kind(match_text):
    """把 SENT_END 命中的标点串分成 hard（。！？!? / 英文句点）或 soft（~ ～ … — / ...）。"""
    t = (match_text or "").strip()
    if not t:
        return "soft"
    if t == "." or any(ch in "。！？" for ch in t):
        return "hard"
    if all(ch in "!?" for ch in t):
        return "hard"
    return "soft"


def _find_cuts(masked, spans=None):
    """在遮蔽文本上找句末切点，返回 [(结束下标, 边界类型)]；类型为 hard 或 soft。"""
    cuts = {}  # end -> kind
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
                idx = int(masked[end + 1 : nxt]) if spans else -1
                orig = spans[idx] if 0 <= idx < len(spans) else ""
                # 句末后紧跟的括号注/颜文字/语义标记算句尾一部分（好。（笑）、好。&&meme:…&&）；
                # URL、行内代码、引文、时间（~22:56）等不吞进来，避免把切点挪到片段后面
                if orig.startswith(("（", "(", "&&")):
                    end = nxt + 1
                else:
                    break
            else:
                break
        kind = _cut_kind(match.group(0))
        prev = cuts.get(end)
        cuts[end] = "hard" if (kind == "hard" or prev == "hard") else (prev or kind)

    # 被 protect() 整段遮蔽的引文若自身以句末标点收尾（如「“快睡吧。”明天再聊」），
    # 允许在引号闭合处之后断开，既不拆开引号本身，也不把引文后文粘成一整条。
    if spans:
        for match in _PH_RE.finditer(masked):
            orig = spans[int(match.group(1))]
            if len(orig) >= 4 and orig[-1] in QUOTE_CLOSERS and orig[-2] in SENT_TAIL:
                end = match.end()
                nxt = masked[end : end + 1]
                if not nxt or nxt not in "，、；：”’」』）)】》〕］｝\"]}" + SENT_TAIL:
                    kind = _cut_kind(orig[-2])
                    prev = cuts.get(end)
                    cuts[end] = "hard" if (kind == "hard" or prev == "hard") else (prev or kind)

    return sorted(cuts.items())


def find_cuts(masked, spans=None):
    """在遮蔽文本上找句末切点，返回每段结束下标。"""
    return [end for end, _ in _find_cuts(masked, spans=spans)]


# ---------------------------------------------------------------- 自适应参数


def _clamp(value, low, high):
    return max(low, min(high, value))


def target_for(total, *, ratio=0.40, target_min=8, target_max=90):
    """目标段长：随总长线性缩放（真人语料：总长 21–40 → ~12–17 字，151–220 → ~63–85 字）。"""
    return int(_clamp(round(total * ratio), target_min, target_max))


def is_structured(text):
    """是否带问答/阐述类结构：列表项 / 空格编号序列 / 中文编号序列 / 标题 / 表格 / 代码块。"""
    if "```" in text or _HEADING_RE.search(text) or _TABLE_RE.search(text):
        return True
    lines = text.split("\n")
    if any(_STRUCT_LIST_LINE_RE.match(line) for line in lines):
        return True
    if _valid_space_list_nums(lines) or _has_cn_list(lines):
        return True
    return False


def is_structured_text(text):
    """含行内分点归一化的结构判断（用于主插件决定是否跳过纯聊天 Jev 补刀）。"""
    stripped = str(text or "").strip().replace("\r\n", "\n").replace("\r", "\n")
    if not stripped:
        return False
    if is_structured(stripped):
        return True
    masked, spans = protect(stripped)
    normed = _normalize_inline_lists(masked, spans)
    if normed == masked:
        return False
    return is_structured(restore(normed, spans))


def _split_by_cuts(masked, spans):
    """按句末切块（遮蔽文本），返回 [(遮蔽片段, 该块结尾类型 hard/soft/"")]。"""
    out, prev = [], 0
    for end, kind in _find_cuts(masked, spans=spans):
        piece = masked[prev:end]
        prev = end
        if piece.strip():
            out.append((piece, kind))
    if masked[prev:].strip():
        out.append((masked[prev:], ""))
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


_HARD_SENT_CHARS = "。！？!?"
_CLOSER_CHARS = "”’」』）)】》〕］｝\"]}"


def _sentence_kind(text):
    """子句/句尾的边界类型（供打包时决定是否成条）。

    - ``hard``：`。！？!?` 或英文句点 → 句子结束，直接成条，不再并入下一句；
    - ``soft``：`~ ～ … —` → 语气收尾，够长（≥ sentence_flush）或语气省略号才独立；
    - ``strong``：`；：` → 并列/总分语义点，缓冲达到 sentence_flush 就独立；
    - ``weak``：`，` → 只用于凑段长，不主动成条；
    - ``""``：无标点（句子/行尾）。
    """
    t = (text or "").rstrip()
    while t and t[-1] in _CLOSER_CHARS:
        t = t[:-1].rstrip()
    if not t:
        return ""
    if t.endswith("..."):
        return "soft"
    ch = t[-1]
    if ch in _HARD_SENT_CHARS or ch == ".":
        return "hard"
    if ch in "~～…—":
        return "soft"
    if ch in "；：":
        return "strong"
    if ch in "，":
        return "weak"
    return ""


def _line_clauses(masked_piece, spans):
    """一块文本（行或结构化 unit）→ [[还原后文本, 边界类型], ...]。

    块内先按句末切句；句内再按 `，；：` 切子句；每条子句带上自己的结尾类型
    （weak/strong/soft/hard/""），供打包时决定是否成条。
    非末块直接用切点类型（hard/soft，来自命中的句末标点），即使句末后面还挂着
    括号注/语义标记（如「好。（笑）」「好。&&meme:…&&」）也按句末处理。
    """
    chunks = _split_by_cuts(masked_piece, spans)
    items = []
    for ci, (ch, chunk_kind) in enumerate(chunks):
        parts = _split_clauses(ch)
        restored = [restore(p, spans).strip() for p in parts]
        restored = [r for r in restored if r]
        for k, r in enumerate(restored):
            if k == len(restored) - 1:
                kind = chunk_kind if chunk_kind else _sentence_kind(r)
            else:
                kind = _sentence_kind(r)
                if kind not in ("weak", "strong"):
                    kind = "weak"
            items.append([r, kind])
    return items


def _structure_units(masked_text, spans=None):
    """结构文本 → 语义单元（unit）列表，每个 unit 为一段遮蔽文本。

    - 空行分大块；
    - 每个列表项起始行、每个表格行、每个标题行另起 unit；
    - 列表项内其余行（标题 / 链接 / 正文）并入该 unit（可保留换行）。
    """
    def restored(line):
        return restore(line, spans) if spans is not None else line

    all_plain_lines = [restored(ln) for ln in masked_text.split("\n") if ln.strip()]
    valid_space_nums = _valid_space_list_nums(all_plain_lines)
    cn_list_active = _has_cn_list(all_plain_lines)

    blocks = re.split(r"\n[ \t]*\n+", masked_text.strip())
    units = []
    for block in blocks:
        cur = []
        for line in block.split("\n"):
            if not line.strip():
                continue
            plain = restored(line)
            is_list = _is_list_line(plain, valid_space_nums, cn_list_active)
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


# V7 保守本地软边界准入阈值（只在无 Jev 分数时生效；绝不按 target 凑字数切）
FALLBACK_SEMI_MIN_LEFT = 18      # 分号「；」左侧正文至少 18 字才视为本地并列强停顿过关
FALLBACK_TILDE_MIN_LEFT = 12     # 波浪/省略号收尾左侧正文至少 12 字（或开头感叹省略号独立单元）
FALLBACK_COMMA_MIN_LEFT = 45     # 普通逗号「，」仅在长流水句累计正文 >=45 字时才兜底过关
MIN_SOFT_BUBBLE_CHARS = 4        # 切出的软气泡正文至少 4 字（防极短碎渣泡）

_TRAIL_SOFT_CHARS = "，；：、,;:  \t~～…—。！？.!?"


def _body_len(text: str) -> int:
    """正文有效字数（去掉首尾软/硬标点与空白后）。"""
    return len(str(text or "").strip().strip(_TRAIL_SOFT_CHARS).strip())


def _is_interj_soft_tail(text: str) -> bool:
    """是否属于开头感叹省略号语气单元（如「唔……」，本身独立成泡自然）。"""
    return bool(_INTERJECTION_ELLIPSIS_RE.match(str(text or "").strip()))


def _approved_soft_boundaries(items, *, jev_threshold=0.82, scores):
    """V7 严格 Jev 软边界准入集合（下标 i 表示「在第 i 个子句后断」）。

    仅当 `scores` 不为 None 时调用（`scores` 为 `{}` 也表示 Jev 模式生效）：
    - 该边界必须**有 Jev 分数且 `>= jev_threshold`** 才过关；未评到的下标一律不过关；
    - 左泡正文至少 `MIN_SOFT_BUBBLE_CHARS` 字（开头感叹省略号语气单元除外），右侧非空。
    """
    approved = set()
    for i in range(len(items) - 1):
        _t, kind = items[i]
        if kind not in ("soft", "strong", "weak"):
            continue
        sc = scores.get(i)
        if sc is None or sc < jev_threshold:
            continue
        left_text = "".join(t for t, _ in items[: i + 1])
        if not _is_interj_soft_tail(left_text) and _body_len(left_text) < MIN_SOFT_BUBBLE_CHARS:
            continue
        approved.add(i)
    return approved


def _local_boundary_ok(kind_prev: str, prev_text: str, cur_buf: str, next_text: str) -> bool:
    """V7 无 Jev 分数时的保守本地动态准入（按「当前气泡 buf」判断，绝不按行首累计）。"""
    if kind_prev not in ("soft", "strong", "weak"):
        return False
    buf_len = _body_len(cur_buf)
    rest_len = _body_len(next_text)
    if kind_prev == "weak":
        # 普通逗号：只在当前气泡已累积 >=45 字的长流水句里兜底切一刀，且右侧剩余内容完整
        return buf_len >= FALLBACK_COMMA_MIN_LEFT and rest_len >= 6
    if kind_prev == "strong":
        t_stripped = str(prev_text or "").rstrip().rstrip(_CLOSER_CHARS).strip()
        if not t_stripped.endswith("；"):
            # 冒号「：」常引出解释（原因：解释），不在本地规则下无条件切开
            return False
        return buf_len >= FALLBACK_SEMI_MIN_LEFT and rest_len >= 5
    # soft（~ ～ … —）：语气收尾，开头感叹省略号本身是完整语气单元；其余需当前泡正文 >=12 字
    if _is_interj_soft_tail(cur_buf):
        return True
    return buf_len >= FALLBACK_TILDE_MIN_LEFT and rest_len >= 4


def _pack_line_items(
    items,
    *,
    target,
    max_len,
    sentence_flush,
    structured=False,
    soft_scores=None,
    jev_threshold=0.82,
    jev_veto=0.35,
):
    """同一行/unit 内的子句打包成 raw bubbles（保留原始标点，末尾统一清理）。

    V7 语义准入规则（普通聊天 ``structured=False``）：
    - 硬句末（`。！？!?`/句点）自然独立成条（换行与结构边界由上层处理）；
    - **所有软边界一律实行准入制**：
      - `soft_scores is not None`（Jev 模式）：只看 `_approved_soft_boundaries`（分数 >= jev_threshold）；
      - `soft_scores is None`（降级模式）：按当前气泡累计正文走 `_local_boundary_ok` 保守准入；
      - `target` / `max_len` 不再驱动普通聊天的软切触发（杜绝凑字数硬切与「Jev 不赞成也切」）。

    结构化单元（``structured=True``）：保持原有分点语义单元保护逻辑不变。
    """
    if not structured:
        approved = (
            _approved_soft_boundaries(items, scores=soft_scores, jev_threshold=jev_threshold)
            if soft_scores is not None
            else None
        )
        remaining_after = [0] * len(items)
        run_sum = 0
        for k in range(len(items) - 1, -1, -1):
            run_sum += _body_len(items[k][0])
            remaining_after[k] = run_sum

        bubbles, buf = [], ""
        for idx, (text, kind) in enumerate(items):
            if not buf:
                buf = text
            else:
                bidx = idx - 1
                prev_kind = items[bidx][1]
                if approved is not None:
                    can_cut = bidx in approved
                else:
                    rest_txt = "".join(t for t, _ in items[idx:])
                    can_cut = _local_boundary_ok(prev_kind, items[bidx][0], buf, rest_txt)
                if can_cut:
                    bubbles.append(buf)
                    buf = text
                else:
                    buf += text
            if kind == "hard" and buf:
                bubbles.append(buf)
                buf = ""
        if buf.strip():
            bubbles.append(buf)
        return bubbles

    # ---- 结构化单元路径（保持原有语义单元保护行为）----
    structured_flush = max(sentence_flush, int(round(target * 0.60)))
    bubbles, buf = [], ""
    prev_kind = ""
    for idx, (text, kind) in enumerate(items):
        if not buf:
            buf = text
        else:
            blen = len(buf.rstrip())
            clen = len(text)
            flush = blen >= target or blen + clen > max_len
            if flush:
                bubbles.append(buf)
                buf = text
            else:
                buf += text
        prev_kind = kind
        if kind in ("hard", "soft", "strong") and buf:
            tail = buf.rstrip()
            if len(tail) >= structured_flush:
                bubbles.append(buf)
                buf = ""
                prev_kind = ""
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
    soft_scores=None,
    soft_scores_by_line=None,
    jev_threshold=0.82,
    jev_veto=0.35,
):
    """把一段回复切成若干条消息。

    Args:
        text: 原始回复文本。
        ratio: 目标段长系数（目标 ≈ 总长 × ratio，限 target_min~target_max）。
        target_min: 目标段长下限（字）。
        target_max: 目标段长上限（字）。
        max_ratio: 单段硬上限系数（max_len = max(32, 目标 × max_ratio)）。
        sentence_ratio: 强语义点/软收尾成条阈值系数（限 5~24 字）。
        cap_min: 短回复保底段数上限（默认 3）。
        cap_max: 长回复/结构化回复最多段数（默认 16）。
        structured_enabled: 是否启用结构感知（列表/标题/表格/代码块边界）。
        soft_scores: 可选的 Jev 软边界打分字典（单行聊天按子句下标 ``{idx: prob}``）。
        jev_threshold: Jev 高置信直接成条阈值（0~1）。
        jev_veto: Jev 强关联禁止切断阈值（0~1）。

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
    if structured_enabled:
        masked = _normalize_inline_lists(masked, spans)
        structured = is_structured(restore(masked, spans))
    else:
        structured = False

    items = []  # (raw_bubble, group_id)

    if structured:
        for gi, unit_masked in enumerate(_structure_units(masked, spans)):
            clauses = _line_clauses(unit_masked, spans)
            if not clauses:
                continue
            for bubble in _pack_line_items(
                clauses,
                target=target,
                max_len=max_len,
                sentence_flush=sentence_flush,
                structured=True,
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
            if soft_scores_by_line is not None:
                # 多行逐行分数映射：某行值为 dict（含空 dict）表示 Jev 已评估该行；为 None 表示该行降级
                line_scores = soft_scores_by_line[gi] if gi < len(soft_scores_by_line) else {}
            else:
                line_scores = soft_scores if len(lines) == 1 else None
            for bubble in _pack_line_items(
                clauses,
                target=target,
                max_len=max_len,
                sentence_flush=sentence_flush,
                structured=False,
                soft_scores=line_scores,
                jev_threshold=jev_threshold,
                jev_veto=jev_veto,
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
    "is_structured_text",
    "protect",
    "restore",
    "segment",
    "target_for",
]
