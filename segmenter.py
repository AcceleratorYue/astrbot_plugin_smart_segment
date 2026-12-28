# -*- coding: utf-8 -*-
"""拟人分段引擎 V8：硬边界骨架主权 + 方案选择题贝叶斯边际软切。

核心原则（V8 重构，2026-12-28）：
1. **硬边界决定骨架，永不合并**：
   - 换行、结构化单元（列表项/标题/表格行/代码块）、句末 `。！？!?` 与英文句点、
     省略号（`…` / `……` / 连续多个 `…` 整体 / `...`）、波浪号（`~` / `～`）均为硬边界。
   - 任何两个硬边界切出的完整单元绝不会被合并进同一个气泡（废除 V6 `_cap_merge` 配额合并）。
   - 省略号用贪婪整体匹配，绝不从 `……` 中间截断；且省略号带停顿含义，**永不合并**
     （`呃……让我想想` → `呃……` / `让我想想`）。
   - `~` 短前缀宽容：若 `~` 前正文不足 `tilde_merge_min_chars`（默认 5 字）且同行后面还有内容，
     允许与下文连在同一气泡（`好耶~我们出发吧`）；否则在 `~` 后硬断。
2. **保护规则原样保留**：`protect()` 遮蔽 URL/代码/引号/括号/英文缩写/列表编号/数字区间/时间比例/`&&…&&`。
3. **软切只做「硬单元内部」的语义精修**：
   - 软候选只取 `，` 与 `；`（顿号 `、` 与冒号 `：` 永不作为软切点）；
   - 由 Jev 方案选择题（`choice`）给出候选切法方案概率分布，汇总成各切点的**贝叶斯边际支持率 `mA`**
     （包含该切点的所有方案概率之和），`mA >= soft_threshold`（默认 0.50）才切；
   - 单个硬单元内最多选 `max_cuts_per_unit` 个得分最高的软切点（默认 2 刀）；
   - **无 Jev 分数（`soft_scores=None`）一律不做本地字数软切**，只按硬边界输出。
4. **出站标点**：软切处吃掉切点软标点；硬句末标点原样保留，由 AstrBot 内置
   `content_cleanup_rule` 在出站时统一清理末尾的 `。`（本引擎不删句末标点，也不改 `~`/`…`）。
"""

from __future__ import annotations

import re

_PH = "\u0000"
_PH_RE = re.compile(r"\u0000(\d+)\u0000")
TRAIL_SOFT_STRIP = "，；：、,;: 　"
_TRAIL_STRIP_CHARS = "，；：、,;: 　。！？~～…—.!?\t\n\r"
_STRUCT_LIST_LINE_RE = re.compile(
    r"^[ \t]*(?:\d{1,2}[.、)）](?!\d)[ \t]*|[（(]\d{1,2}[)）][ \t]*|[-*•](?:[ \t]+|(?=[^\d\s])))"
)
_SPACE_LIST_LINE_RE = re.compile(r"^[ \t]*(\d{1,2})[ \t]+[^\d\s]")
_CN_LIST_LINE_RE = re.compile(
    r"^[ \t]*(?:([一二三四五六七八九十]{1,2})[、.．)）]|[（(]([一二三四五六七八九十]{1,2})[)）])[ \t]*"
)
_INLINE_DOT_SEQ_RE = re.compile(
    r"([：:。！？；;][ \t]*)(?<!\d)([1-9]\d?)(?=[.、)）](?!\d)[ \t]*[^\s\d。！？；;])"
)
_INLINE_SP_SEQ_RE = re.compile(
    r"([：:。！？；;][ \t]*)(?<!\d)([1-9]\d?)(?=[ \t]+[^\d\s\u0000，。！？；;：:]{1,12}[：:])"
)
_HEADING_RE = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]+\S")
_TABLE_RE = re.compile(r"(?m)^[ \t]*\|.*\|[ \t]*$")
_BLANK_RE = re.compile(r"\n[ \t]*\n+")

_CLOSER_CHARS = "”’」』）)】》〕］｝\"]}"
TAIL_CHARS = "”’」』）)】》〕］｝\"]}"


import math
import re

ENGINE_VERSION = "v7.2-no-min-char-ban-20261228"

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

def _body_len(text: str) -> int:
    """正文有效字数（去掉首尾软/硬标点与空白后）。"""
    return len(str(text or "").strip().strip(_TRAIL_STRIP_CHARS).strip())




ENGINE_VERSION = "v8.0-bma-plans-20261228"

# ---------------------------------------------------------------- V8 硬边界扫描

# 省略号：连续任意个全角 … 整体吞并，或连续 >=3 个半角点整体吞并（绝不从 …… 中间劈开）
_ELLIPSIS_RE = re.compile(r"…+|\.{3,}")
# 句末硬标点：。！？（连续） / 英文 !?（后接空白/行尾/中文） / 英文句点 .（后接空白/行尾/大写或中文）
_HARD_PUNCT_RE = re.compile(
    r"[。！？]+"
    r"|[!?]+(?=\s|$|[\u4e00-\u9fff])"
    r"|\.(?=\s|$)|\.(?=[A-Z\u4e00-\u9fff])"
)
# 波浪号：前后都不是数字/字母（避免 1~3、abc~def）；占位符区域在扫描时已替换为等长 'Z'
_TILDE_RE = re.compile(r"(?<![0-9A-Za-z~～])[~～]+(?![0-9A-Za-z])")

# 软切点仅限逗号与分号：顿号（枚举内部）与冒号（总分/解释引导）永不作为软切点
SOFT_PUNCT_RE = re.compile(r"[，；]")
SOFT_END = SOFT_PUNCT_RE
SOFT_STRIP = TRAIL_SOFT_STRIP
SENT_TAIL = "。！？~～…"

# 从属连词开头的分句：主句承接前不得在该逗号处软切（语言学结构护栏，非字数规则）
CLAUSE_STARTERS = (
    "如果", "只要", "只有", "因为", "由于", "虽然",
    "即使", "即便", "尽管", "一旦", "要是", "倘若", "假使",
)
_SENT_SPLIT_RE = re.compile(r"[。！？!?]")


def _is_subordinate_clause(left_prefix: str) -> bool:
    """判断「当前句开头到该切点前」的分句是否由从属连词起头。"""
    tail = _SENT_SPLIT_RE.split(str(left_prefix or ""))[-1].strip()
    return tail.startswith(CLAUSE_STARTERS)


def _placeholder_spans(masked: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in re.finditer(r"\u0000\d+\u0000", masked)]


def _in_spans(pos: int, spans_pos: list[tuple[int, int]]) -> bool:
    return any(a <= pos < b for a, b in spans_pos)


def _scan_hard_ends_masked(masked: str, spans: list[str]) -> list[tuple[int, str]]:
    """在遮蔽文本上找硬句末切点，返回排序去重后的 [(end_pos, kind)]，kind 为 'hard' 或 'tilde'。"""
    # 把 \x00N\x00 占位符替换为等长 'Z'，避免 `~` 后紧跟 URL/时间/数字占位符时正则误判前后非数字
    safe_mask = re.sub(r"\u0000\d+\u0000", lambda m: "Z" * len(m.group(0)), masked)
    events: list[tuple[int, int, str]] = []  # (start, end, kind)

    ell_spans: list[tuple[int, int]] = []
    for m in _ELLIPSIS_RE.finditer(safe_mask):
        events.append((m.start(), m.end(), "hard"))
        ell_spans.append((m.start(), m.end()))
    for m in _HARD_PUNCT_RE.finditer(safe_mask):
        if any(s <= m.start() < e for s, e in ell_spans):
            continue
        events.append((m.start(), m.end(), "hard"))
    for m in _TILDE_RE.finditer(safe_mask):
        events.append((m.start(), m.end(), "tilde"))

    events.sort(key=lambda x: (x[0], x[1]))
    # 紧邻或重叠的句末串（如 ！？、。……、~…）合并为一个切点，省略号/句点优先于波浪号
    merged: list[tuple[int, int, str]] = []
    for s, e, k in events:
        if merged and s <= merged[-1][1]:
            ps, pe, pk = merged[-1]
            merged[-1] = (ps, max(pe, e), "hard" if ("hard" in (pk, k)) else "tilde")
        else:
            merged.append((s, e, k))

    out: list[tuple[int, str]] = []
    ph_spans = _placeholder_spans(masked)
    for s, e, k in merged:
        end = e
        while end < len(masked) and masked[end] in TAIL_CHARS:
            end += 1
        # 句末后紧跟括号注/颜文字/meme 标记（如「好。（笑）」「好。&&meme:…&&」）并入本句，不拆到下一泡
        while end < len(masked) and masked[end] == _PH:
            nxt = masked.find(_PH, end + 1)
            if nxt == -1:
                break
            idx_str = masked[end + 1 : nxt]
            if not idx_str.isdigit():
                break
            orig = spans[int(idx_str)] if int(idx_str) < len(spans) else ""
            if orig.startswith(("（", "(", "&&")):
                end = nxt + 1
            else:
                break
        out.append((end, k))
    # 去重（不同正则可能在同一 end 收敛）
    dedup: dict[int, str] = {}
    for end, k in out:
        if end in dedup and dedup[end] == "hard":
            continue
        dedup[end] = k
    return sorted(dedup.items())


def _line_hard_units(masked_line: str, spans: list[str], tilde_merge_min_chars: int) -> list[str]:
    """一行普通文本 → 硬边界单元列表（含 ~ 短前缀同行合并，绝不跨行合并）。"""
    cuts = _scan_hard_ends_masked(masked_line, spans)
    prev = 0
    pieces: list[str] = []
    for end, _kind in cuts:
        seg = masked_line[prev:end]
        prev = end
        if seg.strip():
            pieces.append(seg)
    if masked_line[prev:].strip():
        pieces.append(masked_line[prev:])
    if not pieces:
        return []

    merged: list[str] = []
    i = 0
    while i < len(pieces):
        cur = pieces[i]
        while i + 1 < len(pieces):
            rest_cur = restore(cur, spans).strip()
            # 当前片段以 ~ 或 ～ 结尾且前面正文 < 阈值 → 允许与同行下一段连发（保留中间的 ~ 原字符）
            if not rest_cur.endswith(("~", "～")) or _body_len(rest_cur) >= tilde_merge_min_chars:
                break
            i += 1
            cur = cur + pieces[i]
        merged.append(restore(cur, spans).strip())
        i += 1
    return [m for m in merged if m]


def split_hard_units(
    text: str,
    *,
    tilde_merge_min_chars: int = 5,
    structured_enabled: bool = True,
) -> list[dict]:
    """把原始回复拆成带类型标签的硬单元列表。

    返回每项 ``{"text": str, "line": int, "group": str}``：
    - 普通文本 ``group == "chat"``：按换行与硬句末切分，单元之间永不合并；
    - 结构化单元 ``group == "struct"``：列表项/标题/表格行/代码块各自为完整语义单元，单元内句号不拆散。
    """
    stripped = str(text or "").strip().replace("\r\n", "\n").replace("\r", "\n")
    if not stripped:
        return []

    masked_all, spans = protect(stripped)
    masked_all = _normalize_inline_lists(masked_all, spans)
    restored_all = restore(masked_all, spans)
    structured = bool(structured_enabled and is_structured(restored_all))

    out: list[dict] = []
    if structured:
        units_m = _structure_units(masked_all, spans)
        for ui, um in enumerate(units_m):
            # 结构单元内部按换行拆非列表连续行？不：列表项内「标题+链接+正文」需要保留为一个 unit，
            # 与既有行为一致，整块作为一个结构化硬单元，绝不与其他单元合并。
            u_text = restore(um, spans).strip()
            if u_text:
                out.append({"text": u_text, "line": ui, "group": "struct"})
        return out

    lines = [ln for ln in masked_all.split("\n") if ln.strip()]
    for li, ln in enumerate(lines):
        for piece in _line_hard_units(ln, spans, tilde_merge_min_chars):
            out.append({"text": piece, "line": li, "group": "chat"})
    return out


# ---------------------------------------------------------------- 软候选与软切应用

MIN_CLAUSE_BODY_CHARS = 2


def extract_soft_candidates(
    text: str,
    *,
    tilde_merge_min_chars: int = 5,
    structured_enabled: bool = True,
) -> tuple[list[dict], list[dict]]:
    """提取硬单元列表与单元内软候选列表（供 Jev 方案题构造与规则重放共用）。

    软候选仅含 `，` 和 `；`，跳过受保护占位符内部，过滤左右 <2 字正文残渣与从属连词未闭合分句。
    每个候选项字段：
      ``idx``（全局序号）、``unit_idx``、``clause_end``（在该硬单元所有软标点切缝中的序号 0..m-1）、
      ``punct``、``left_clause``、``right_clause``、``full_left``、``full_right``、``unit_text``。
    """
    hunits = split_hard_units(
        text,
        tilde_merge_min_chars=tilde_merge_min_chars,
        structured_enabled=structured_enabled,
    )
    cands: list[dict] = []
    for ui, u in enumerate(hunits):
        if u.get("group") == "struct":
            continue
        utext = u["text"]
        masked, spans = protect(utext)
        ph_spans = _placeholder_spans(masked)
        ms = [
            m for m in SOFT_PUNCT_RE.finditer(masked)
            if not _in_spans(m.start(), ph_spans)
        ]
        if not ms:
            continue
        bounds = [0] + [m.end() for m in ms] + [len(masked)]
        clauses = [
            restore(masked[bounds[k]:bounds[k + 1]], spans).strip()
            for k in range(len(bounds) - 1)
        ]
        for ci, m in enumerate(ms):
            left_clause = clauses[ci]
            right_clause = clauses[ci + 1] if ci + 1 < len(clauses) else ""
            full_left = restore(masked[: m.end()], spans).strip()
            full_right = restore(masked[m.end():], spans).strip()
            # 长度安全护栏：切点左侧与紧邻右侧子句正文均 >=2 字，绝不切出单字残渣
            if _body_len(full_left) < MIN_CLAUSE_BODY_CHARS or _body_len(right_clause) < MIN_CLAUSE_BODY_CHARS:
                continue
            # 从属连词护栏：「如果…」「因为…」「只要…」等从句在句内未被主句收束前不硬拆
            if _is_subordinate_clause(full_left):
                continue
            cands.append(dict(
                idx=len(cands),
                unit_idx=ui,
                clause_end=ci,  # 在第 ci 个子句（0-based）后断
                punct=m.group(0),
                left_clause=left_clause,
                right_clause=right_clause,
                full_left=full_left,
                full_right=full_right,
                unit_text=utext,
            ))
    return hunits, cands


def _cut_unit_at_clauses(unit_text: str, clause_ends: list[int]) -> list[str]:
    """把硬单元内部按给定的软标点切缝下标切开（软切点吃掉软标点，句末原标点保留）。"""
    masked, spans = protect(unit_text)
    ph_spans = _placeholder_spans(masked)
    ms = [
        m for m in SOFT_PUNCT_RE.finditer(masked)
        if not _in_spans(m.start(), ph_spans)
    ]
    bounds = [0] + [m.end() for m in ms] + [len(masked)]
    out: list[str] = []
    prev = 0
    for ce in sorted(set(int(x) for x in clause_ends)):
        if ce < prev:
            continue
        seg = restore(masked[bounds[prev]:bounds[ce + 1]], spans).strip()
        clean_seg = seg.rstrip(SOFT_STRIP).strip()
        if clean_seg:
            out.append(clean_seg)
        prev = ce + 1
    tail = restore(masked[bounds[prev]:], spans).strip()
    if tail:
        out.append(tail)
    return out


def segment(
    text: str,
    *,
    soft_scores: dict[int, float] | None = None,
    soft_threshold: float = 0.50,
    max_cuts_per_unit: int = 2,
    tilde_merge_min_chars: int = 5,
    structured_enabled: bool = True,
    **_legacy_kwargs,
) -> list[str]:
    """V8 分段主入口（纯函数，不做任何网络调用）。

    Args:
        text: 原始回复文本。
        soft_scores: 候选软切点的贝叶斯边际支持率映射 ``{candidate_idx: mA}``（来自 Jev 方案题）。
            若为 ``None``（Jev 未开启/超时/异常/未返回），**只做硬边界切分，绝不做本地软切**。
        soft_threshold: 软切边际支持率门槛（默认 0.50，即过半方案赞成在此下刀）。
        max_cuts_per_unit: 单个硬单元内允许采纳的最大软切刀数（默认 2），防止长句内被切得过碎。
            结构化单元（列表项/标题/表格行）内部一律不做软切，保持每点一个完整气泡。
        tilde_merge_min_chars: `~` 前正文不足该字数时允许与同行下文合并（默认 5，0 表示关闭合并）。
        structured_enabled: 是否启用列表/标题/表格/代码块结构单元识别。

    Returns:
        切好的气泡文本列表（软切处不带逗号分号；句末 `。` 等保留给出站清理规则处理）。
    """
    hunits = split_hard_units(
        text,
        tilde_merge_min_chars=tilde_merge_min_chars,
        structured_enabled=structured_enabled,
    )
    if not hunits:
        return []

    scores = dict(soft_scores) if isinstance(soft_scores, dict) else None
    _, cands = extract_soft_candidates(
        text,
        tilde_merge_min_chars=tilde_merge_min_chars,
        structured_enabled=structured_enabled,
    )
    cands_by_unit: dict[int, list[dict]] = {}
    if scores is not None:
        for c in cands:
            sc = scores.get(c["idx"])
            if sc is not None and float(sc) >= soft_threshold:
                cands_by_unit.setdefault(c["unit_idx"], []).append((float(sc), c))

    max_k = max(0, int(max_cuts_per_unit))
    out: list[str] = []
    for ui, u in enumerate(hunits):
        utext = u["text"]
        picked = cands_by_unit.get(ui, [])
        if not picked or max_k <= 0 or u["group"] == "struct":
            out.append(utext)
            continue
        # 按支持率从高到低选最多 max_k 刀（同分按从前到后顺序稳定）
        picked.sort(key=lambda item: (-item[0], item[1]["clause_end"]))
        chosen_ends = sorted({c["clause_end"] for _sc, c in picked[:max_k]})
        bubbles = _cut_unit_at_clauses(utext, chosen_ends)
        out.extend(bubbles if bubbles else [utext])
    return out


__all__ = [
    "CLAUSE_STARTERS",
    "ENGINE_VERSION",
    "PROTECT_PATTERNS",
    "SOFT_END",
    "SOFT_PUNCT_RE",
    "SOFT_STRIP",
    "SENT_TAIL",
    "extract_soft_candidates",
    "is_structured",
    "is_structured_text",
    "protect",
    "restore",
    "segment",
    "split_hard_units",
]
