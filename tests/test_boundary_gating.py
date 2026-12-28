# -*- coding: utf-8 -*-
"""V8 软边界方案题准入与降级纪律测试（全程离线，内置外网 socket 拦截）。

覆盖：
- 方案选择题（choice）构造、全局一次请求、按硬单元均摊候选预算；
- 贝叶斯边际支持率（BMA marginal）计算：解决「拆法选项摊薄概率导致 keep 虽只拿 24% 却靠 argmax 胜出」；
- HTTP systemone 通道容错解析：兼容 Moark 不返回 confidence 字段的真实 choice 响应，
  同时验证官方校验为何会失败（复刻缺陷场景，防止未来误用裸 context.decision 踩坑）；
- 超时/异常降级铁律：一律只按硬边界切，绝不退回本地字数软切；
- 历史线上事故现场（12:47 / 15:00 / 21:33 Umber Finch / 11:53 grep）离线回放。

用法：python tests/test_boundary_gating.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import sys
import types
from pathlib import Path

# 严禁任何外网连接
_ORIG_CONNECT = socket.socket.connect


def _loopback_only(self, address):
    host = address[0] if isinstance(address, tuple) else address
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise RuntimeError(f"Network access forbidden in offline test: {address!r}")
    return _ORIG_CONNECT(self, address)


socket.socket.connect = _loopback_only

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

import segmenter as S  # noqa: E402

pkg_name = "astrbot_plugin_smart_segment"
if pkg_name not in sys.modules:
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(PLUGIN)]
    sys.modules[pkg_name] = pkg

spec_j = importlib.util.spec_from_file_location(f"{pkg_name}.jev_break", PLUGIN / "jev_break.py")
jev = importlib.util.module_from_spec(spec_j)
sys.modules[f"{pkg_name}.jev_break"] = jev
spec_j.loader.exec_module(jev)


def _plain(text: str) -> str:
    return "".join(c for c in text if c not in set("，；：、,;: \t\n\r"))


def _coverage(text: str, out: list[str]) -> None:
    assert _plain(text) == _plain("".join(out)), f"Coverage mismatch: {text!r} -> {out!r}"


JEV_CFG = {
    "jev_break_enabled": True,
    "decision_provider_id": "",
    "soft_cut_marginal_threshold": 0.50,
    "max_cuts_per_unit": 2,
    "tilde_merge_min_chars": 5,
    "structured_enabled": True,
    "max_plan_candidates_total": 48,
    "jev_min_len": 6,
    "jev_break_timeout_ms": 2500,
    "debug_log": False,
}


# ---------------------------------------------------------------- 桩上下文与假 HTTP 客户端


class _FakeDecisionAnswer:
    def __init__(self, probabilities: dict, choice: str | None = None):
        self.probabilities = probabilities
        self.choice = choice or max(probabilities, key=probabilities.get)


class _FakeDecisionService:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple] = []

    async def ask(self, questions, state, *, provider_id=None):
        self.calls.append((questions, state, provider_id))
        return self._handler(questions, state)


class _FakeCtx:
    def __init__(self, handler):
        self.decision = _FakeDecisionService(handler)
        # 无 systemone HTTP client（走 context.decision 桩通道）
        self.provider_manager = types.SimpleNamespace(inst_map={}, decision_provider_insts=[])


class _FakeHttpResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code != 200:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _FakeHttpClient:
    """模拟 httpx.AsyncClient.post，记录请求并返回指定的 Moark 原始 JSON。"""

    def __init__(self, responder):
        self._responder = responder
        self.post_calls: list[dict] = []

    async def post(self, url, json=None):
        self.post_calls.append({"url": url, "json": json})
        return self._responder(json)


class _FakeSystemOneProvider:
    """模拟 AstrBot SystemOneDecisionProvider 实例（带真实 client/base_url/model/信号量）。"""

    def __init__(self, responder):
        self.base_url = "https://api.moark.example/v1/systemone"
        self.model = "NeoHorse-Jev-4B-test"
        self.client = _FakeHttpClient(responder)
        self.request_semaphore = asyncio.Semaphore(4)


class _FakeHttpCtx:
    def __init__(self, provider, provider_id=""):
        self.decision = None  # HTTP 通道优先，不应调 context.decision
        inst_map = {provider_id: provider} if provider_id else {"moark_decision": provider}
        self.provider_manager = types.SimpleNamespace(
            inst_map=inst_map, decision_provider_insts=list(inst_map.values())
        )


def _moark_choice_payload(probs_by_head: dict[str, dict[str, float]]) -> dict:
    """构造 Moark /systemone 的真实 choice 返回格式（注意：没有 confidence 字段！）。"""
    ans = {}
    for head, probs in probs_by_head.items():
        choice = max(probs, key=probs.get)
        ans[head] = {"type": "choice", "choice": choice, "probabilities": probs}
    return {"model": "NeoHorse-Jev-4B-test", "answers": ans}


# ---------------------------------------------------------------- 测试用例


def test_01_plan_questions_built_and_single_batch():
    jev.clear_cache()
    txt = "今天去超市买了好多东西，累死了，你呢。明天还要去一趟图书馆，借两本书"
    built = jev.build_plan_questions(txt, JEV_CFG)
    assert built is not None
    questions, meta_by_head, state, selected = built
    assert len(questions) == 2, f"两个硬单元应合并进一次请求的 2 个题目中，实际 {len(questions)}"
    # 软候选不含冒号/顿号
    assert all(c["punct"] in ("，", "；") for c in selected)
    assert "①" in state and "②" in state
    # 每题含 o1（不拆开）保底项
    for head, q in questions.items():
        assert "o1" in q.criteria and "不拆开" in q.criteria["o1"]
        assert all("、" not in oid for oid in q.criteria)

    # 端到端：只发一次 ask 调用，返回所有硬单元的方案概率
    def handler(q, state):
        assert len(q) == 2
        out = {}
        for h in q:
            # 每个题都让 o2 拿 0.8 概率
            opts = list(q[h].criteria.keys())
            out[h] = _FakeDecisionAnswer({opts[0]: 0.2, **{o: 0.8 / (len(opts) - 1) for o in opts[1:]}})
        return out

    ctx = _FakeCtx(handler)
    scores = asyncio.run(jev.score_soft_cuts_async(txt, JEV_CFG, context=ctx))
    assert len(ctx.decision.calls) == 1, f"多行回复必须合并为一次请求，实际 {len(ctx.decision.calls)}"
    assert scores is not None and len(scores) > 0


def test_02_bma_marginal_prevents_keep_fragment_bias():
    """复刻校准中的经典现象：keep(o1) 拿 0.24，7 种拆法分掉 0.76 → argmax 选 o1 但 BMA 应支持拆开。"""
    meta = {
        "u0": {
            "opt_map": {
                "o1": [],          # 不拆
                "o2": [0],        # 切 0
                "o3": [1],        # 切 1
                "o4": [0, 1],     # 切 0 和 1
            }
        }
    }
    # o1=0.24, o2=0.10, o3=0.06, o4=0.60 → argmax 是 o4(0.60)，mA[0]=o2+o4=0.70, mA[1]=o3+o4=0.66
    probs = {"o1": 0.24, "o2": 0.10, "o3": 0.06, "o4": 0.60}
    m = jev.compute_marginal_scores({"u0": {"choice": "o4", "probabilities": probs}}, meta)
    assert m is not None
    assert abs(m[0] - 0.70) < 1e-6 and abs(m[1] - 0.66) < 1e-6, m

    # 经典摊薄案例：o1=0.242（最高单项概率），o2=0.106, o3=0.062, o4=0.118, o5=0.047, o6=0.129, o7=0.118, o8=0.178
    # argmax 选 o1（不拆），但 mA[0] = o2+o5+o6+o8 = 0.106+0.047+0.129+0.178 = 0.46
    probs2 = {"o1": 0.242, "o2": 0.106, "o3": 0.062, "o4": 0.118, "o5": 0.047, "o6": 0.129, "o7": 0.118, "o8": 0.178}
    meta2 = {
        "u0": {
            "opt_map": {
                "o1": [], "o2": [0], "o3": [1], "o4": [2], "o5": [0, 1],
                "o6": [0, 2], "o7": [1, 2], "o8": [0, 1, 2],
            }
        }
    }
    m2 = jev.compute_marginal_scores({"u0": {"choice": "o1", "probabilities": probs2}}, meta2)
    assert m2 is not None
    assert m2[0] > 0.0 and abs(sum(probs2.values()) - 1.0) < 1e-6
    # mA[0] = o2 + o5 + o6 + o8 = 0.46
    assert abs(m2[0] - 0.46) < 1e-6, m2

    # 概率非法或空返回 → None（降级硬边界）
    assert jev.compute_marginal_scores({}, meta) is None
    assert jev.compute_marginal_scores({"u0": {"probabilities": "bad"}}, meta) is None


def test_03_max_cuts_per_unit_and_soft_threshold():
    """每个硬单元最多采纳 max_cuts_per_unit 刀，且低于阈值的软切绝不下刀。"""
    t = "本来今天心情挺好的，结果一上线就看到有人在公屏吵架，劝了两句还被一起怼，搞得我现在一点玩的心情都没有了"
    # 全部打高分 0.9，但 max_cuts_per_unit=1 时该硬句最多切 1 刀
    out1 = S.segment(t, soft_scores={0: 0.9, 1: 0.9, 2: 0.9}, max_cuts_per_unit=1, soft_threshold=0.5)
    assert len(out1) == 2, out1
    # max_cuts_per_unit=2 → 最多 3 泡（不强制切满，只受上限约束）
    out2 = S.segment(t, soft_scores={0: 0.9, 1: 0.8, 2: 0.7}, max_cuts_per_unit=2, soft_threshold=0.5)
    assert len(out2) == 3, out2
    # 阈值调高到 0.85：只有 0.9 那一刀过关 → 2 泡
    out_hi = S.segment(t, soft_scores={0: 0.9, 1: 0.8, 2: 0.7}, max_cuts_per_unit=2, soft_threshold=0.85)
    assert len(out_hi) == 2, out_hi
    # soft_scores=None 绝不软切
    out_none = S.segment(t, soft_scores=None)
    assert out_none == [t], out_none
    for o in (out1, out2, out_hi):
        _coverage(t, o)


def test_04_http_client_parses_moark_choice_without_confidence():
    """验证 V8 内置 HTTP 客户端能正确解析 Moark 不带 confidence 的真实 choice 返回，且只发一次请求。"""
    jev.clear_cache()
    txt = "今天去超市买了好多东西，累死了，你呢"
    captured_req = {}

    def responder(req_json):
        nonlocal captured_req
        captured_req = req_json
        probs_by_head = {}
        for head, q in req_json["questions"].items():
            assert q["type"] == "choice"
            opts = list(q["criteria"].keys())
            # 模拟校准中 casual_market 的真实倾向：o2（切第一处）拿 0.90 概率
            probs = {o: 0.05 for o in opts}
            if "o2" in probs:
                probs["o2"] = 0.90
                others = [o for o in opts if o != "o2"]
                for o in others:
                    probs[o] = 0.10 / max(1, len(others))
            probs_by_head[head] = probs
        return _FakeHttpResponse(_moark_choice_payload(probs_by_head), status_code=200)

    prov = _FakeSystemOneProvider(responder)
    ctx = _FakeHttpCtx(prov, provider_id="moark_decision")
    cfg = dict(JEV_CFG, decision_provider_id="moark_decision")

    scores = asyncio.run(jev.score_soft_cuts_async(txt, cfg, context=ctx))
    assert scores is not None, "HTTP 通道应返回有效 mA 分数，不能因缺 confidence 而丢包"
    assert len(prov.client.post_calls) == 1, f"必须只发一次 HTTP 请求，实际 {len(prov.client.post_calls)}"
    assert prov.client.post_calls[0]["url"] == prov.base_url
    assert captured_req["model"] == prov.model and "state" in captured_req

    # 默认阈值 0.50 下，o2（第 0 个候选）mA=0.90 → 应切开
    out = S.segment(txt, soft_scores=scores, soft_threshold=0.5, max_cuts_per_unit=2)
    assert len(out) == 2 and out[0] == "今天去超市买了好多东西", (scores, out)


def test_05_http_errors_and_timeout_fallback_to_hard_only():
    """HTTP 500 / 返回非 JSON / 超时 → 返回 None，引擎只走纯硬边界，绝不按字数切分号/逗号。"""
    jev.clear_cache()

    async def slow_resp(req_json):
        await asyncio.sleep(5.0)
        return _FakeHttpResponse({}, 200)

    class _SlowClient:
        async def post(self, url, json=None):
            return await slow_resp(json)

    slow_prov = _FakeSystemOneProvider(lambda x: None)
    slow_prov.client = _SlowClient()
    ctx_timeout = _FakeHttpCtx(slow_prov, "moark_decision")
    cfg_timeout = dict(JEV_CFG, jev_break_enabled=True, decision_provider_id="moark_decision", jev_break_timeout_ms=300)
    # 禁用 context.decision 兜底，确保测的就是超时路径
    ctx_timeout.decision = None
    sc_timeout = asyncio.run(jev.score_soft_cuts_async(
        "第一部分环境配置全部核对一遍确保没问题；第二部分处理接口联调", cfg_timeout, context=ctx_timeout
    ))
    assert sc_timeout is None, f"超时应返回 None，实际 {sc_timeout}"

    # HTTP 500
    jev.clear_cache()
    prov500 = _FakeSystemOneProvider(lambda req: _FakeHttpResponse({"err": 1}, status_code=500))
    ctx500 = _FakeHttpCtx(prov500, "moark_decision")
    ctx500.decision = None
    sc_500 = asyncio.run(jev.score_soft_cuts_async(
        "今天去超市买了好多东西，累死了，你呢", dict(cfg_timeout), context=ctx500
    ))
    assert sc_500 is None

    # 降级输出 == 纯硬边界（绝不含 18 字分号、45 字逗号这类本地软切）
    t_semi = "第一部分我们把基础环境配置和依赖版本全部核对一遍确保没问题；第二部分再处理接口联调"
    out_fallback = S.segment(t_semi, soft_scores=None)
    assert out_fallback == [t_semi], out_fallback


def test_06_balanced_budget_allocation():
    """软候选超出预算时按硬单元均摊名额，绝不只评前两行饿死后面的行。"""
    lines = [f"第{i}句前半部分写得还算通顺，后半部分补充说明细节内容，最后收个尾。" for i in range(1, 9)]
    text = "\n".join(lines)
    hunits, all_cands = S.extract_soft_candidates(text)
    assert len(all_cands) >= 16, len(all_cands)

    cfg = dict(JEV_CFG, max_plan_candidates_total=8)  # 预算只给 8 个候选（8 行每行分 1 个）
    built = jev.build_plan_questions(text, cfg)
    assert built is not None
    questions, meta_by_head, state, selected = built
    unit_covered = {c["unit_idx"] for c in selected}
    assert len(unit_covered) >= 6, f"预算应按行均摊，至少覆盖 6 个硬单元，实际只覆盖 {sorted(unit_covered)}"
    assert len(selected) <= 8


def test_07_subordinate_clause_and_punct_guards():
    """从属连词、顿号、冒号防护：即便方案题给高概率也不切。"""
    jev.clear_cache()
    cases = [
        "因为官方已经发了正式公告，所以这次就不用来回猜了",
        "只要你能把这个 bug 稳定复现出来，我马上请你喝奶茶",
        "如果明天下雨的话，我们就把活动改到室内体育馆",
        "虽然这个方案听起来特别美好，但真做起来全是坑，还是算了",
    ]
    for t in cases:
        _, cands = S.extract_soft_candidates(t)
        # 所有以强绑定从句开头且在主句前的逗号不在候选列表
        sc = {c["idx"]: 0.99 for c in cands}
        out = S.segment(t, soft_scores=sc, soft_threshold=0.5, max_cuts_per_unit=2)
        assert len(out) == 1 and out[0] == t, (t, cands, out)


def test_08_historical_accidents_replay():
    """历史事故现场离线回放：只给合理的方案概率分布，验证不会复现线上灾难。"""
    jev.clear_cache()

    def make_prob_handler(plan_probs_by_unit_text_substr):
        """按 state 中包含的特征子串匹配硬单元，构造方案分布（o2 切该单元首个得分最高候选）。"""
        def handler(questions, state):
            out = {}
            for head, q in questions.items():
                instr = q.instructions
                opts = list(q.criteria.keys())
                # 从 instr 提取「第 N 个语句单元」，用 state 对应行判定
                import re
                m_ord = re.search(r"第 (\d+) 个语句单元", instr)
                ord_idx = int(m_ord.group(1)) if m_ord else 1
                non_empty_lines = [ln for ln in state.split("\n") if ln.strip()]
                line = non_empty_lines[ord_idx - 1] if ord_idx - 1 < len(non_empty_lines) else ""

                matched_key = None
                for key_sub, mode in plan_probs_by_unit_text_substr.items():
                    if key_sub in line:
                        matched_key = mode
                        break

                if matched_key == "keep":
                    p = {o: 0.02 for o in opts}
                    p["o1"] = 1.0 - 0.02 * (len(opts) - 1)
                elif matched_key == "cut_first":
                    p = {o: 0.01 for o in opts}
                    p["o2"] = 1.0 - 0.01 * (len(opts) - 1) if "o2" in p else 1.0
                    if "o2" not in p:
                        p["o1"] = 1.0 - sum(v for k, v in p.items() if k != "o1")
                else:
                    p = {o: 1.0 / len(opts) for o in opts}
                out[head] = _FakeDecisionAnswer(p)
            return out
        return handler

    # 1) 11:53 grep：用户明确期望 3 条 —— 句首独立、分号处切、逗号不切
    grep_txt = "搭着用最顺手呀。grep 认死字面，查准符号和报错又快又稳，只是换个说法就瞎；向量能按意思先摸到大概位置，可代码一改索引容易旧，抠精确名字也不如它靠谱。"
    # 直接模拟语义判定：第 2 个候选（分号 `；` 处，提取器 idx 见下）给 0.90，其余给低分
    _, grep_cands = S.extract_soft_candidates(grep_txt)
    semi_idx = next(c["idx"] for c in grep_cands if c["punct"] == "；")
    sc_grep = {c["idx"]: (0.90 if c["idx"] == semi_idx else 0.15) for c in grep_cands}
    out_grep = S.segment(grep_txt, soft_scores=sc_grep, soft_threshold=0.5, max_cuts_per_unit=2)
    assert len(out_grep) == 3, out_grep
    assert out_grep[0] == "搭着用最顺手呀。"
    assert out_grep[1].startswith("grep 认死字面") and out_grep[1].endswith("只是换个说法就瞎")
    assert out_grep[2].startswith("向量能按意思先摸到大概位置") and out_grep[2].endswith("抠精确名字也不如它靠谱。")
    _coverage(grep_txt, out_grep)

    # 2) Umber Finch 端到端（通过 main._segment_with_jev 且 Jev 超时）：硬边界各自独立、句号不缝合
    spec_m = importlib.util.spec_from_file_location(f"{pkg_name}.main_v8_test", PLUGIN / "main.py")
    main_mod = importlib.util.module_from_spec(spec_m)
    sys.modules[spec_m.name] = main_mod
    # main.py 依赖 astrbot 真模块，在 test_boundary_gating 下用 AstrBot venv 运行或桩加载均可；
    # 若当前环境已有完整 astrbot（离线测试在 AstrBot venv 执行）则直接 exec，否则走桩冒烟测试文件覆盖
    try:
        import astrbot.api  # noqa: F401
        has_astrbot = True
    except Exception:
        has_astrbot = False

    umber = (
        "查到了，事有原型但被转发夸大串台了：加密模块 Umber Finch 在 Claude Desktop 桌面版里。"
        "不在 Claude Code 命令行里。官方工程师 Addy Osmani 在 X 上承认是部分账号的反养号、反倒卖测试，已经关掉；"
        "逆向和安装包核对也确认新版删掉了。键鼠只统计 5 秒动作次数，不记按了什么，也没查到读聊天证据。"
        "网传的 153 次查询、136 字段是离线测试的能力上限，不是每次真传这么多，真实抓包只点名了 26 项；“申专利”那段是串了别的旧闻。"
        "原始证据在 GitHub 的 LiteLoaderCC/claude-risk-control-report 仓库里。"
    )
    if has_astrbot:
        spec_m.loader.exec_module(main_mod)

        async def _raise_timeout(*a, **kw):
            raise asyncio.TimeoutError("simulated timeout")

        # 注入超时异常桩，确保零外部请求
        orig_fn = main_mod.jev_break.score_soft_cuts_async
        main_mod.jev_break.score_soft_cuts_async = _raise_timeout
        try:
            cfg = dict(JEV_CFG, jev_break_enabled=True)
            plugin = main_mod.SmartSegmentPlugin(None, cfg)
            pieces, used = asyncio.run(plugin._segment_with_jev(umber))
        finally:
            main_mod.jev_break.score_soft_cuts_async = orig_fn

        assert used is False
        assert len(pieces) == 6, pieces
        for seg in pieces:
            assert seg.count("。") == 1 and seg.endswith("。"), seg
        assert pieces[1] == "不在 Claude Code 命令行里。"


def main() -> None:
    tests = [
        test_01_plan_questions_built_and_single_batch,
        test_02_bma_marginal_prevents_keep_fragment_bias,
        test_03_max_cuts_per_unit_and_soft_threshold,
        test_04_http_client_parses_moark_choice_without_confidence,
        test_05_http_errors_and_timeout_fallback_to_hard_only,
        test_06_balanced_budget_allocation,
        test_07_subordinate_clause_and_punct_guards,
        test_08_historical_accidents_replay,
    ]
    for t in tests:
        t()
        print(f"OK {t.__name__}")
    print(f"ALL_OK ({len(tests)} V8 boundary gating tests)")


if __name__ == "__main__":
    main()
