# -*- coding: utf-8 -*-
"""V7 软边界准入制分段引擎回归测试（纯离线、0 外部网络/模型 API 调用）。

用法：
  python tests/test_boundary_gating.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import socket
import sys
import types
from pathlib import Path

# 硬护栏：拦截一切非回环 socket 连接，保证测试绝不发起任何外部 API 请求
_ORIG_CONNECT = socket.socket.connect


def _loopback_only(self, address):
    host = address[0] if isinstance(address, tuple) else address
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise RuntimeError(f"Network access forbidden in offline V7 test: {address!r}")
    return _ORIG_CONNECT(self, address)


socket.socket.connect = _loopback_only

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

import segmenter as S  # noqa: E402

# Load jev_break as package module so relative imports resolve cleanly
pkg_name = "astrbot_plugin_smart_segment"
if pkg_name not in sys.modules:
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(PLUGIN)]
    sys.modules[pkg_name] = pkg

spec_j = importlib.util.spec_from_file_location(f"{pkg_name}.jev_break", PLUGIN / "jev_break.py")
jev = importlib.util.module_from_spec(spec_j)
sys.modules[f"{pkg_name}.jev_break"] = jev
spec_j.loader.exec_module(jev)


SOFT_CHARS = set("，；：、,;: \t\n\r~")


def _plain(text: str) -> str:
    return "".join(c for c in text if c not in SOFT_CHARS)


def _coverage(text: str, out: list[str]) -> None:
    assert _plain(text) == _plain("".join(out)), f"Coverage mismatch: {text!r} -> {out!r}"


# ------------------------------------------------------------------
# Pure segmenter engine tests (deterministic, zero context needed)
# ------------------------------------------------------------------

CASE_1247 = "第二张那脸一出来，仙气当场碎成渣了，这声“用户你有什么需求吗”听得我一哆嗦"


def test_01_repro_12_47_jev_not_approving_keeps_whole_sentence():
    # 当天事故现场：Jev 给 ①=0.46、②=0.48，均未过 0.82 阈值，但旧规则在 18 字 >= target=15 处硬切
    out = S.segment(CASE_1247, soft_scores={0: 0.46, 1: 0.48}, jev_threshold=0.82)
    assert out == [CASE_1247], out
    _coverage(CASE_1247, out)


def test_02_jev_grey_zone_never_falls_back_to_target_length():
    # 0.35~0.82 灰区（以及低于 veto 区）在 Jev 模式下都代表「未过关」，绝不退回字数凑段长
    txt = "这件事说起来挺有来头的，中间弯弯绕绕不少，最后结果还算不错"
    out = S.segment(txt, soft_scores={0: 0.36, 1: 0.79}, jev_threshold=0.82)
    assert out == [txt], out
    out_low = S.segment(txt, soft_scores={0: 0.05, 1: 0.1}, jev_threshold=0.82)
    assert out_low == [txt], out_low


def test_03_unscored_boundaries_in_jev_mode_never_cut():
    # Jev 只给部分下标打分时，未给分的下标视为未过关，不能退回字数规则
    txt = "第一句铺垫有些长需要交代清楚，第二句跟进补充说明细节，第三句收个尾"
    out = S.segment(txt, soft_scores={0: 0.95}, jev_threshold=0.82)
    assert len(out) == 2 and out[0].startswith("第一句铺垫"), out
    # 确保第二处未评分的边界没有被切
    assert out[1] == "第二句跟进补充说明细节，第三句收个尾", out


def test_04_soft_cut_still_works_when_boundary_approved():
    # 软切本身绝不能删：Jev 判过关（>=0.82）时照常软切成自然气泡
    txt = "今天去超市买了好多东西，累死了，你呢"
    out = S.segment(txt, soft_scores={0: 0.90, 1: 0.20}, jev_threshold=0.82)
    assert out == ["今天去超市买了好多东西", "累死了，你呢"], out
    _coverage(txt, out)

    # 恰好等于阈值 0.82 也算过关（>= 比较）
    out_eq = S.segment(txt, soft_scores={0: 0.82, 1: 0.10}, jev_threshold=0.82)
    assert out_eq == ["今天去超市买了好多东西", "累死了，你呢"], out_eq

    # 自定义 jev_threshold（比如调低到 0.5）按配置阈值判定
    out_custom = S.segment(txt, soft_scores={0: 0.60, 1: 0.30}, jev_threshold=0.50)
    assert out_custom == ["今天去超市买了好多东西", "累死了，你呢"], out_custom


def test_05_strong_and_soft_boundaries_also_obey_jev_in_jev_mode():
    # 旧代码对 `；`/`：`（strong）与 `~`（soft）即使 Jev 给低分，只要长度够 sentence_flush 也会绕过分拆
    semi = "第一点内容是充足的理由说明；第二点是后续要补充的条件限制"
    m, sp = S.protect(semi)
    cl = S._line_clauses(m, sp)
    semi_idx = next(i for i, (t, k) in enumerate(cl[:-1]) if k == "strong")
    out = S.segment(semi, soft_scores={semi_idx: 0.30}, jev_threshold=0.82)
    assert out == [semi], out

    tilde = "今天在外面跑了一天路走得腿都快断了，回来只想躺下歇会儿~不想动弹了"
    m2, sp2 = S.protect(tilde)
    cl2 = S._line_clauses(m2, sp2)
    # 插入 ~ 后检查每个边界给低分都不切
    sc_low = {i: 0.40 for i in range(len(cl2) - 1)}
    out_t = S.segment(tilde, soft_scores=sc_low, jev_threshold=0.82)
    assert out_t == [tilde], out_t


def test_06_local_fallback_never_cuts_short_comma_or_explanatory_colon():
    # 无 Jev 分数时（降级）：普通短句的逗号、解释冒号绝不硬切
    for txt in (
        CASE_1247,
        "今天去超市买了好多东西，累死了，你呢",
        "原因很简单：就是太贵了，而且不稳定。",
        "原因在于：这件事本身的难度超出了预期，一时半会儿解决不了",
        "画好了。轮子转、腿踩踏板、背景后移，全都是纯 CSS 做的，没有用任何外部库。",
        "比例是3：1，时间是12：30，别搞错了。",
    ):
        out = S.segment(txt, soft_scores=None)
        assert _plain("".join(out)) == _plain(txt), (txt, out)
        # 除硬句末外不应在中间软标点断开
        for piece in out[:-1]:
            assert piece.endswith(("。", "！", "？", ".", "!", "?")), (txt, out)
        _coverage(txt, out)


def test_07_local_fallback_semi_tilde_and_long_comma_rules_dynamic():
    # 分号左侧正文 >=18 字且右侧完整 -> 本地准入切一刀，且不因为是行首后后续边界而全切
    t_semi = "第一部分我们把基础环境配置和依赖版本全部核对一遍确保没问题；第二部分再处理接口联调"
    out_s = S.segment(t_semi)
    assert len(out_s) == 2 and out_s[0].startswith("第一部分") and out_s[1].startswith("第二部分"), out_s

    # 短分号（左侧不足 18 字）本地不切
    t_semi_short = "第一点：便宜；第二点：好用；第三点：稳定。"
    assert S.segment(t_semi_short) == [t_semi_short]

    # 长流水逗号句：只在当前气泡累计 >=45 字后找逗号切，且不会把短尾巴「最后是风险」切出来
    long_t = (
        "先说结论，这个方案整体可行，但有几个点需要注意：第一是成本，按现在的用量算下来每月大概要多花两百块；"
        "第二是稳定性，过去一周里出现过两次超时，主要集中在晚高峰；第三是维护成本，配置项比较多，新人上手需要一两天；"
        "最后是风险，如果供应商调整政策，可能需要临时切换到备用方案。"
    )
    out_l = S.segment(long_t)
    _coverage(long_t, out_l)
    for piece in out_l[:-1]:
        assert piece.endswith(("；", "，")) is False  # 软标点已在末尾清理
        assert not piece.endswith("最后是风险") and not piece.endswith("第二是稳定性")


def test_08_hard_boundaries_and_protection_stay_intact():
    # 句末硬标点、换行、列表项照常自然分段
    assert S.segment("好。我们走吧。") == ["好。", "我们走吧。"]
    assert S.segment("被夹了吧\n我家那条也这德行") == ["被夹了吧", "我家那条也这德行"]
    assert S.segment("1.先做A\n2.再做B\n3.最后做C") == ["1.先做A", "2.再做B", "3.最后做C"]

    # Miss.桃 / F.Adestein / 时间冒号 / 数字区间保护不受准入改造影响
    nick = "Miss.桃点的水手服侧马尾蓝眼少女，正面提示词一长串那种，特别可爱"
    out_n = S.segment(nick)
    assert any("Miss.桃" in x for x in out_n) and all("Miss." != x.strip() for x in out_n), out_n
    _coverage(nick, out_n)

    url_t = "看这个 https://example.com/a,b?x=1 还有 12:30 的时间，别搞混了"
    out_u = S.segment(url_t)
    assert any("https://example.com/a,b?x=1" in x for x in out_u), out_u
    assert all("12:" != x for x in out_u), out_u


# ------------------------------------------------------------------
# Jev scorer coverage & single-request multi-line batch tests (mock context)
# ------------------------------------------------------------------

class _FakeDecision:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def ask(self, questions, state, *, provider_id=None):
        self.calls.append({"questions": dict(questions), "state": state, "provider_id": provider_id})
        return await self.handler(questions, state, provider_id)


class _FakeMgr:
    curr_decision_provider_inst = object()
    decision_provider_insts = [curr_decision_provider_inst]

    async def get_provider_by_id(self, pid):
        return object()


class _FakeCtx:
    def __init__(self, handler):
        self.decision = _FakeDecision(handler)
        self.provider_manager = _FakeMgr()


JEV_CFG = {
    "enable": True,
    "adaptive_target_ratio": 0.40,
    "target_min_len": 8,
    "target_max_len": 90,
    "max_len_ratio": 1.3,
    "sentence_flush_ratio": 0.5,
    "max_segments": 3,
    "max_segments_structured": 16,
    "structured_enabled": True,
    "jev_break_enabled": True,
    "decision_provider_id": "mock_dec",
    "jev_mode": "smart",
    "jev_break_threshold": 82,
    "jev_veto_threshold": 35,
    "jev_min_len": 20,
    "jev_piece_len": 36,
    "jev_break_timeout_ms": 1200,
}


def test_09_single_comma_long_sentence_now_gets_scored():
    # 旧代码 len(clauses)<3 / len(soft_indices)<2 直接返回 None，单逗号长句完全绕开 Jev 走硬切
    jev.clear_cache()
    handler_calls = []

    async def handler(q, state, pid):
        handler_calls.append(q)
        return {k: types.SimpleNamespace(probability=0.10) for k in q}  # 判这处不该拆

    ctx = _FakeCtx(handler)
    text = "这件事说起来确实挺复杂的，一时半会儿也解释不清楚"
    scores = asyncio.run(jev.score_soft_cuts_async(text, JEV_CFG, context=ctx))
    assert scores is not None and len(handler_calls) == 1, scores
    out = S.segment(text, soft_scores=scores, jev_threshold=0.82)
    assert out == [text], out


def test_10_multiline_scored_in_single_batch_request_and_per_line_gating():
    # 多行非结构化文本：合并成 1 次 decision.ask 打分，过关行切、不过关行不切
    jev.clear_cache()
    seen = []

    async def handler(q, state, pid):
        seen.append(q)
        # 根据 state 中第几行特征给不同分：第一行给 0.95 过关，第二行给 0.2 不过关
        ans = {}
        for idx, k in enumerate(sorted(q.keys(), key=lambda s: int(s[1:]))):
            # 前一半标号属于第一行，后一半属于第二行（按 state 顺序）
            ans[k] = types.SimpleNamespace(probability=0.95 if idx % 2 == 0 else 0.20)
        return ans

    ctx = _FakeCtx(handler)
    text = (
        "今天下班路过海边看到晚霞特别漂亮赶紧拍了下来，分享给你看看这颜色多好看\n"
        "另外明天要交的报告我还没写完有点头疼，你能不能帮我想想怎么收尾比较稳妥"
    )
    res = asyncio.run(jev.score_lines_soft_cuts_async(text, JEV_CFG, context=ctx))
    assert res is not None and len(res) == 2 and isinstance(res[0], dict) and isinstance(res[1], dict), res
    assert len(ctx.decision.calls) == 1, f"Multi-line scoring must batch into ONE decision.ask call, got {len(ctx.decision.calls)}"

    out = S.segment(text, soft_scores_by_line=res, jev_threshold=0.82)
    # 第一行给了 0.95 应切开；第二行两个候选分别是 0.2/0.95（取决于排序）——直接验证总段数和第二行完整性策略
    _coverage(text, out)
    # 更精确：为确定语义，用显式构造好的按行分数 dict 断言 segment 行为
    m1, sp1 = S.protect("今天下班路过海边看到晚霞特别漂亮赶紧拍了下来，分享给你看看这颜色多好看")
    cl1 = S._line_clauses(m1, sp1)
    m2, sp2 = S.protect("另外明天要交的报告我还没写完有点头疼，你能不能帮我想想怎么收尾比较稳妥")
    cl2 = S._line_clauses(m2, sp2)
    line_scores = [{0: 0.95} if len(cl1) == 2 else {}, {0: 0.25} if len(cl2) == 2 else {}]
    out2 = S.segment(text, soft_scores_by_line=line_scores, jev_threshold=0.82)
    assert out2 == [
        "今天下班路过海边看到晚霞特别漂亮赶紧拍了下来",
        "分享给你看看这颜色多好看",
        "另外明天要交的报告我还没写完有点头疼，你能不能帮我想想怎么收尾比较稳妥",
    ], out2
    _coverage(text, out2)


def test_11_end_to_end__segment_with_jev_repro_and_timeout_fallback():
    # 端到端走 main.py 的 _segment_with_jev（含 Jev 打分 -> segment -> 过长段补刀全链路），验证线上真实路径
    spec_m = importlib.util.spec_from_file_location(f"{pkg_name}.main", PLUGIN / "main.py")
    main_mod = importlib.util.module_from_spec(spec_m)
    sys.modules[f"{pkg_name}.main"] = main_mod
    spec_m.loader.exec_module(main_mod)

    # 1) 12:47 真实分数 0.46 / 0.48：端到端不切成 2 条短评，发完整一句
    async def low_score_handler(q, state, pid):
        keys = sorted(q.keys(), key=lambda s: int(s[1:]))
        vals = [0.46, 0.48]
        return {k: types.SimpleNamespace(probability=vals[i] if i < len(vals) else 0.5) for i, k in enumerate(keys)}

    ctx1 = _FakeCtx(low_score_handler)
    p1 = main_mod.SmartSegmentPlugin(ctx1, dict(JEV_CFG))
    pieces1, used1 = asyncio.run(p1._segment_with_jev(CASE_1247))
    assert pieces1 == [CASE_1247], pieces1
    assert used1 is True

    # 2) 对照：Jev 判第一处过关(0.91)、第二处不过(0.2) -> 恰好按第一处软切成 2 条自然气泡
    async def mid_score_handler(q, state, pid):
        keys = sorted(q.keys(), key=lambda s: int(s[1:]))
        vals = [0.91, 0.2]
        return {k: types.SimpleNamespace(probability=vals[i] if i < len(vals) else 0.5) for i, k in enumerate(keys)}

    ctx2 = _FakeCtx(mid_score_handler)
    jev.clear_cache()
    p2 = main_mod.SmartSegmentPlugin(ctx2, dict(JEV_CFG))
    pieces2, _ = asyncio.run(p2._segment_with_jev(CASE_1247))
    assert pieces2 == ["第二张那脸一出来", "仙气当场碎成渣了，这声“用户你有什么需求吗”听得我一哆嗦"], pieces2

    # 3) Jev 超时/异常：绝不退回到 15 字凑字数硬切，保持完整一句
    async def fail_handler(q, state, pid):
        raise TimeoutError("simulated Jev timeout")

    jev.clear_cache()
    ctx3 = _FakeCtx(fail_handler)
    p3 = main_mod.SmartSegmentPlugin(ctx3, dict(JEV_CFG))
    pieces3, _ = asyncio.run(p3._segment_with_jev(CASE_1247))
    assert pieces3 == [CASE_1247], pieces3

    # 4) Jev 未启用（配置关闭）时同样保守本地准入，不乱切 37 字句
    jev.clear_cache()
    cfg_off = dict(JEV_CFG, jev_break_enabled=False)
    p4 = main_mod.SmartSegmentPlugin(_FakeCtx(fail_handler), cfg_off)
    pieces4, used4 = asyncio.run(p4._segment_with_jev(CASE_1247))
    assert pieces4 == [CASE_1247] and used4 is False, pieces4

    # 5) 多行端到端：`_segment_with_jev` 对多行走合并打分且所有行用同一套准入规则
    jev.clear_cache()

    async def ml_handler(q, state, pid):
        # 所有 s* 给 0.2（不过关），确保任何行都不会因为字数规则被硬切
        return {k: types.SimpleNamespace(probability=0.2) for k in q}

    ctx5 = _FakeCtx(ml_handler)
    ml_text = "今天加班到很晚才回宿舍路上风特别大吹得我直哆嗦，明天一定要早点睡觉不能再熬了\n第二行也有一堆逗号，想着跟你说说话，结果还是算了"
    p5 = main_mod.SmartSegmentPlugin(ctx5, dict(JEV_CFG))
    pieces5, _ = asyncio.run(p5._segment_with_jev(ml_text))
    assert pieces5 == ml_text.split("\n"), pieces5
    # ml_handler 对应 2 行候选合并后的 1 次 ask（注意可能还有过长补刀 ask，但 s* 全 0.2 已保证主分段未切碎）
    assert "".join(pieces5) == ml_text.replace("\n", "") or all(p in ml_text for p in pieces5)


CASE_1500 = (
    "有，而且挺明显。通篇拿事故和伤亡编段子，福建“二杀三杀”那是拿地域挑对立，"
    "再配点阴阳怪气的标题勾人吵起来。而且图里自己都写了混着段子梗，当新闻看就上当了。"
)
CASE_1500_EXPECT = [
    "有，而且挺明显。",
    "通篇拿事故和伤亡编段子，福建“二杀三杀”那是拿地域挑对立，再配点阴阳怪气的标题勾人吵起来。",
    "而且图里自己都写了混着段子梗，当新闻看就上当了。",
]


def test_12_repro_15_00_exact_jev_scores_never_split_into_4_fragments():
    """15:00 真实日志回放：软边界 0.39/0.36/0.26/0.36、补刀曾给 0.83/0.82/0.82 -> 必须保持原 3 句，补刀 0 次调用。"""
    spec_m = importlib.util.spec_from_file_location(f"{pkg_name}.main_r1500", PLUGIN / "main.py")
    main_mod = importlib.util.module_from_spec(spec_m)
    sys.modules[f"{pkg_name}.main_r1500"] = main_mod
    spec_m.loader.exec_module(main_mod)

    c_calls = []

    async def handler(q, state, pid):
        # 按 questions 键前缀区分 s*（软边界）与 c*（过长补刀）
        if any(k.startswith("c") for k in q):
            c_calls.append(q)
            keys = sorted(q.keys(), key=lambda s: int(s[1:]))
            vals = [0.83, 0.82, 0.82, 0.85]
            return {k: types.SimpleNamespace(probability=vals[i]) for i, k in enumerate(keys)}
        keys = sorted(q.keys(), key=lambda s: int(s[1:]))
        vals = [0.39, 0.36, 0.26, 0.36]
        return {k: types.SimpleNamespace(probability=vals[i] if i < len(vals) else 0.4) for i, k in enumerate(keys)}

    jev.clear_cache()
    ctx = _FakeCtx(handler)
    cfg = dict(JEV_CFG, jev_piece_len=72, debug_log=False)
    plugin = main_mod.SmartSegmentPlugin(ctx, cfg)
    pieces, _used = asyncio.run(plugin._segment_with_jev(CASE_1500))
    assert pieces == CASE_1500_EXPECT, pieces
    assert c_calls == [], f"38-char natural sentence should NEVER enter overlong splitter, but c* asked {len(c_calls)} times"
    _coverage(CASE_1500, pieces)


def test_13_overlong_guards_hold_even_if_config_threshold_lowered():
    """压力测试：即便人为把 jev_piece_len 调到很低（36），补刀也绝不能推翻 Stage 1 否决或切出 <14 字碎片。"""
    spec_m = importlib.util.spec_from_file_location(f"{pkg_name}.main_stress", PLUGIN / "main.py")
    main_mod = importlib.util.module_from_spec(spec_m)
    sys.modules[f"{pkg_name}.main_stress"] = main_mod
    spec_m.loader.exec_module(main_mod)

    async def handler(q, state, pid):
        if any(k.startswith("c") for k in q):
            return {k: types.SimpleNamespace(probability=0.99) for k in q}  # 补刀全给满分诱惑
        keys = sorted(q.keys(), key=lambda s: int(s[1:]))
        vals = [0.39, 0.36, 0.26, 0.36]
        return {k: types.SimpleNamespace(probability=vals[i] if i < len(vals) else 0.4) for i, k in enumerate(keys)}

    jev.clear_cache()
    ctx = _FakeCtx(handler)
    cfg = dict(JEV_CFG, jev_piece_len=36, debug_log=False)
    plugin = main_mod.SmartSegmentPlugin(ctx, cfg)
    pieces, _ = asyncio.run(plugin._segment_with_jev(CASE_1500))
    # 38 字那句的 3 处逗号全被 Stage 1 否决 -> blocked_prefixes 拦截补刀，绝不切出 10 字碎句
    assert pieces == CASE_1500_EXPECT, pieces


def test_14_short_atomic_clauses_allowed_no_14char_ban():
    """依据真人语料（47% <=14字）：取消 14 字硬下限后，补刀切出 4~13 字的自然短原子句应当被允许。"""
    # 一段 >72 字的含多个短逗号句的文本，直接调用补刀且 blocked_prefixes=None（模拟主分段未覆盖的测试场景），
    # 验证 14 字下限已移除：5~12 字短气泡能正常保留，不被强行合并或拒绝。
    text = (
        "今天遇到的事真的太离谱了，听得我直摇头，你知道吗，那人居然在群里公然抬杠，"
        "而且一条接一条根本停不下来，把好几个围观的人都看懵了，我实在忍不住想吐槽两句。"
    )
    jev.clear_cache()
    m, spans, mpos = jev._candidates_masked(text)
    # 找能产生短气泡的高分位置
    async def short_cut_handler(q, state, pid):
        return {k: types.SimpleNamespace(probability=0.93) for k in q}

    out = asyncio.run(jev.split_overlong_pieces_async(
        [text], dict(JEV_CFG, jev_piece_len=72), context=_FakeCtx(short_cut_handler)
    ))
    assert len(out) >= 2, out
    # 至少存在一个 <14 字且意思完整的短原子句被成功切出（证明没有 14 字禁令）
    short_bubbles = [p for p in out if 3 <= S._body_len(p) < 14]
    assert short_bubbles, f"Expected short atomic clauses to be allowed (<14 chars), got {out}"
    # 所有气泡均无孤字/残词（正文 >=3），且原文覆盖完整
    for p in out:
        assert S._body_len(p) >= 3, out
    _coverage(text, out)


def test_14b_possessive_de_modifier_never_splits_before_noun():
    """定中偏正结构（如「阴阳怪气的标题」）绝不在定语助词「的」后切开。"""
    txt = "再配点阴阳怪气的标题勾人吵起来以及一堆莫名其妙的词汇"
    masked, spans, mpos = jev._candidates_masked(txt)
    for pos in mpos:
        left = S.restore(masked[:pos], spans).strip()
        right = S.restore(masked[pos:], spans).strip()
        assert not left.endswith("的"), (left, right)


def test_15_blocked_prefixes_still_allow_unblocked_overlong_cuts():
    """补刀不会被 blocked_prefixes 一刀砍废：未否决的位置只要分数过关且宽度达标，仍可正常精修。"""
    text = (
        "这件事的前因后果其实说起来挺复杂的不是一两句话就能讲得明白清楚的，中间还牵扯到好几个人的安排和时间冲突，"
        "再加上最近大家手头都各自有一堆事情要忙根本腾不出手来，所以我的想法是先别急着下结论，等我把具体数据整理出来再跟大家细说。"
    )
    jev.clear_cache()
    m, spans, mpos = jev._candidates_masked(text)
    # 只屏蔽中间某个位置对应的后缀前缀，其余不屏蔽
    blocked = [S.restore(m[mpos[0]:], spans)]
    right_after_second = S.restore(m[mpos[1]:], spans)
    blocked = [right_after_second[:10]]

    async def all_high(q, state, pid):
        return {k: types.SimpleNamespace(probability=0.92) for k in q}

    out = asyncio.run(jev.split_overlong_pieces_async(
        [text], dict(JEV_CFG, jev_piece_len=72), context=_FakeCtx(all_high), blocked_prefixes=blocked
    ))
    assert len(out) >= 2, out
    for p in out:
        assert S._body_len(p) >= 2
    # 确保没有任何一刀恰好切在被屏蔽位置之前（右半段不以被屏蔽前缀开头）
    banned_head = right_after_second.strip()[:6]
    for p in out[1:]:
        assert not p.lstrip().startswith(banned_head), (banned_head, out)


def main() -> None:
    tests = [
        test_01_repro_12_47_jev_not_approving_keeps_whole_sentence,
        test_02_jev_grey_zone_never_falls_back_to_target_length,
        test_03_unscored_boundaries_in_jev_mode_never_cut,
        test_04_soft_cut_still_works_when_boundary_approved,
        test_05_strong_and_soft_boundaries_also_obey_jev_in_jev_mode,
        test_06_local_fallback_never_cuts_short_comma_or_explanatory_colon,
        test_07_local_fallback_semi_tilde_and_long_comma_rules_dynamic,
        test_08_hard_boundaries_and_protection_stay_intact,
        test_09_single_comma_long_sentence_now_gets_scored,
        test_10_multiline_scored_in_single_batch_request_and_per_line_gating,
        test_11_end_to_end__segment_with_jev_repro_and_timeout_fallback,
        test_12_repro_15_00_exact_jev_scores_never_split_into_4_fragments,
        test_13_overlong_guards_hold_even_if_config_threshold_lowered,
        test_14_short_atomic_clauses_allowed_no_14char_ban,
        test_14b_possessive_de_modifier_never_splits_before_noun,
        test_15_blocked_prefixes_still_allow_unblocked_overlong_cuts,
    ]
    for t in tests:
        t()
        print("OK", t.__name__)
    print(f"ALL_OK ({len(tests)} V7 boundary gating tests)")


if __name__ == "__main__":
    main()
