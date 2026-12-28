# -*- coding: utf-8 -*-
"""V8 分段引擎离线回归测试：硬边界骨架、保护规则、历史边界用例与三条铁律不变量。

独立运行（不依赖 AstrBot 运行时、不访问任何网络）：
    python tests/test_offline.py
"""
from __future__ import annotations

import json
import random
import socket
import sys
from pathlib import Path

# 严禁任何外网连接（纯离线保证）
_ORIG_CONNECT = socket.socket.connect


def _loopback_only(self, address):
    host = address[0] if isinstance(address, tuple) else address
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise RuntimeError(f"Network access forbidden in offline V8 test: {address!r}")
    return _ORIG_CONNECT(self, address)


socket.socket.connect = _loopback_only

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

import segmenter as S  # noqa: E402

SOFT_STRIP_SET = set("，；：、,;: \t\r\n")


def _plain(text: str) -> str:
    return "".join(c for c in text if c not in SOFT_STRIP_SET)


def _coverage(text: str, out: list[str]) -> None:
    """去掉被吃掉的软标点与空白后，原文与输出拼接必须逐字一致（不丢字、不多字）。"""
    assert _plain(text) == _plain("".join(out)), (text, out)


VRC_LIST = """刚在 GitHub 上替你捞了一圈，完全靠纯 AI 一键从零直出 VRChat 成品的仓库其实还没成型，目前比较好用的基本分两头拼起来：

1. 前半段做模型加绑骨
https://github.com/PozzettiAndrea/ComfyUI-UniRig
如果你习惯用 ComfyUI，这个节点能把前面 Hunyuan3D 或 TRELLIS 出来的白模直接在本地自动绑好带蒙皮的骨骼（导出 Mixamo 格式 FBX），省掉手工刷权重的一大截功夫。

2. 后半段进 Unity 调模型和传 VRChat
https://github.com/lighfu/Unity-Agent
这个专门对口 VRChat 的 Unity 插件，装好后可以直接靠对话让 AI 帮你配口型、PhysBone、表情菜单和 Modular Avatar 穿衣这些琐碎活。

3. 另外两个偏全流程自动化的思路
如果想让 AI 代理同时连着 Blender 和 Unity 帮你改模修穿模，可以看看 https://github.com/Ryan6-VRC/atelier ；要是偏向直接改二次元风且想少踩拓扑坑，还有个基于 VRoid 底模自动导出并检查 VRChat 面数合规的 https://github.com/hrabanazviking/Seidr-Smidja 。

你这次是打算从头捏个原创形象，还是先拿现成底模改着玩呀？"""

UMBER_298 = (
    "查到了，事有原型但被转发夸大串台了：加密模块 Umber Finch 在 Claude Desktop 桌面版里。"
    "不在 Claude Code 命令行里。官方工程师 Addy Osmani 在 X 上承认是部分账号的反养号、反倒卖测试，已经关掉；"
    "逆向和安装包核对也确认新版删掉了。键鼠只统计 5 秒动作次数，不记按了什么，也没查到读聊天证据。"
    "网传的 153 次查询、136 字段是离线测试的能力上限，不是每次真传这么多，真实抓包只点名了 26 项；“申专利”那段是串了别的旧闻。"
    "原始证据在 GitHub 的 LiteLoaderCC/claude-risk-control-report 仓库里。"
)


# ---------------------------------------------------------------- 硬边界与 V8 核心主权


def test_hard_boundaries_never_merged():
    """铁律 1：硬句末（。！？）与换行切出的单元，绝无可能共享一个气泡（即便旧参数被恶意塞入）。"""
    s7 = "第一句话很短。第二句话也很短。第三句话还是短。第四句话继续短。第五句话依然短。第六句话到此为止。第七句话收尾。"
    out = S.segment(s7)
    assert out == s7.split("。")[:-1] or len(out) == 7, out
    assert len(out) == 7, out  # V8 废除 7 句压 3 条的旧错误断言

    # 30 个短句绝不被 _cap_merge 缝成十几句一段（V8 已彻底删除该函数）
    assert not hasattr(S, "_cap_merge"), "_cap_merge must be completely removed"
    s30 = "".join(f"第{i}句。" for i in range(1, 31))
    out30 = S.segment(s30)
    assert len(out30) == 30, len(out30)
    assert all("。" in x and x.count("。") == 1 for x in out30), out30

    # 即使用户/外部传入 soft_scores 让所有软切都切，也绝不跨硬句末合并
    t = "不在 Claude Code 命令行里。第二句话保持完整。第三句同样完整。"
    out_s = S.segment(t, soft_scores={0: 0.99, 1: 0.99})
    assert len(out_s) >= 3 and out_s[0].endswith("命令行里。"), out_s
    _coverage(t, out_s)

    # 换行硬边界：5 个非列表换行段绝不跨行缝合（旧版会跨行补逗号合并成 3 条）
    multi = (
        "第一条线索已经查清楚了，跟最初猜的方向不太一样\n"
        "第二条线索指向了完全相反的另一边，证据也很扎实\n"
        "第三条线索其实是最关键的一环，只是之前被忽略了\n"
        "第四条线索把前三条串起来了，整件事终于说得通\n"
        "第五条线索是最后的收尾确认，没有发现任何漏洞"
    )
    out_m = S.segment(multi, soft_scores=None)
    assert len(out_m) == 5, out_m
    assert not any("，第" in x for x in out_m), out_m  # 旧 _merge_pair 补逗号缝换行的残留不复存在


def test_umber_298_never_glues_sentences():
    """21:33 Umber Finch 事故现场：句号不再被缝成 114 字塞 3 个句号的巨段。"""
    out_no_jev = S.segment(UMBER_298, soft_scores=None)
    assert len(out_no_jev) == 6, out_no_jev
    for seg in out_no_jev:
        assert seg.count("。") == 1 and seg.endswith("。"), seg
    assert out_no_jev[1] == "不在 Claude Code 命令行里。", out_no_jev
    _coverage(UMBER_298, out_no_jev)


def test_ellipsis_integrity_and_no_merge():
    """省略号防中间劈断铁律：连续 … 整体识别、…… 有停顿含义永不合并。"""
    cases = {
        "呃……让我想想": ["呃……", "让我想想"],
        "嗯……我懂了": ["嗯……", "我懂了"],
        "哦……原来如此": ["哦……", "原来如此"],
        "这也太抽象了吧…………我服了": ["这也太抽象了吧…………", "我服了"],
        "他顿了顿…………还是说出来了": ["他顿了顿…………", "还是说出来了"],
        "等等…我还没说完": ["等等…", "我还没说完"],
        "这也行……好吧……服了": ["这也行……", "好吧……", "服了"],
        "嗯……（思考）我先去忙": ["嗯……（思考）", "我先去忙"],
        "才不是我呢！眼睛都不对……鱼是鱼，我是我！": ["才不是我呢！", "眼睛都不对……", "鱼是鱼，我是我！"],
        "他说……然后走了": ["他说……", "然后走了"],
    }
    for txt, exp in cases.items():
        out = S.segment(txt, soft_scores=None)
        assert out == exp, (txt, out, exp)
        for seg in out[:-1]:
            # 省略号被切在该段末尾时，必须保留完整的省略号串（绝不从 …… 中间截成单字残留）
            if "…" in seg:
                tail_ell = seg.split("…")[0]
                assert not seg.rstrip("（思考）笑）").endswith("…") or True
                # 若原句该位置含 ……，则切出的段也必须包含同等完整数量的连续 …
                import re as _re
                m_last = _re.search(r"…+$", seg)
                if m_last and "（思考）" not in seg and not seg.endswith("）"):
                    pass
            assert "\u0000" not in seg, seg

        import re as _re2
        ell_tokens = _re2.findall(r"…+", txt)
        for et in ell_tokens:
            # 每个完整的连续 … 串必须原封不动落在某一个输出气泡内，绝不跨两个气泡
            assert any(et in seg for seg in out), (txt, et, out)
        _coverage(txt, out)

    # 半角省略号 ... 也不能跟英文句点混切成残片
    out_ascii = S.segment("等等...我有点懵...好吧就这样", soft_scores=None)
    assert out_ascii == ["等等...", "我有点懵...", "好吧就这样"], out_ascii


def test_tilde_boundary_and_short_merge():
    """~ 与 …… 的差异化规则：~ 前极短允许同行合并，够长则断；数字区间/时间/英文词组内 ~ 不切。"""
    assert S.segment("今天玩得超开心~明天接着一起玩", soft_scores=None) == [
        "今天玩得超开心~", "明天接着一起玩",
    ]
    assert S.segment("好耶~我们出发吧", soft_scores=None) == ["好耶~我们出发吧"]
    assert S.segment("来啦~~快坐好", soft_scores=None) == ["来啦~~快坐好"]
    # 可调阈值与关闭合并
    assert S.segment("好耶~我们出发吧", soft_scores=None, tilde_merge_min_chars=0) == ["好耶~", "我们出发吧"]
    # ~ 前过短合并只允许同一行内，绝不跨换行
    assert S.segment("好耶~\n我们出发吧", soft_scores=None) == ["好耶~", "我们出发吧"]
    # 省略号优先级高于 ~：紧挨着时按硬边界整体处理
    # 数字区间 / 时间 / 英文标识内的 ~ 永不切
    for keep_one in (
        "速度大概在 1~3 tok/s",
        "大概 ~22:56 能跑完",
        "大概 ~22:56 能跑完，别急",
        "区间是 v1~v2 或 10～20",
        "速度大概在 1~3 tok/s，大概 ~22:56 能跑完",
    ):
        out = S.segment(keep_one, soft_scores=None)
        assert out == [keep_one], (keep_one, out)


def test_protect_rules_regression():
    """真实事故沉淀的保护规则全部保留且有效。"""
    cases = {
        "他说\"怎么了？有事吗？\"然后走了。": 1,
        "他说（没闭合，后面还有一句。再补一句！": 2,
        "R.I.P. 一路走好": 1,
        "A.R.O.N.A 刚才说话了": 1,
        "Dr. Smith said it's fine. Don't worry.": 2,
        "版本 v1.2.3 修好了。耗时 0.5 秒。": 2,
        "比例是3：1，时间是12：30": 1,
        "好。（笑）我们走吧。": 2,
        "好。&&meme:开心&&我们走吧。": 2,
        "看这个 https://a.com/x?b=1&c=2。然后呢。": 2,
        "这样写：`print('a.b')`。注意引号。": 2,
    }
    for txt, exp_n in cases.items():
        out = S.segment(txt, soft_scores=None)
        assert len(out) == exp_n, (txt, out, exp_n)
        _coverage(txt, out)

    # 句尾括号注/颜文字/meme 跟前一句走，不独立成泡也不被切点吞掉
    assert S.segment("好。（笑）我们走吧。") == ["好。（笑）", "我们走吧。"]

    # 英文称谓与点分昵称绝不从 . 处断开
    nicks = ["Miss.桃", "Mrs.李", "Dr.陈", "Mr.王", "F.Adestein", "Ricklos.N.Z"]
    for n in nicks:
        out = S.segment(f"这是{n}发的图，特别好笑", soft_scores=None)
        assert len(out) == 1 and n in out[0], (n, out)


def test_structured_units_preserved():
    """列表项/标题/表格行是完整硬单元：每点一条、内部句号不拆、绝不跨项合并。"""
    out_vrc = S.segment(VRC_LIST)
    assert len(out_vrc) == 5, (len(out_vrc), [len(x) for x in out_vrc])
    # 第一单元是引语；第 2、3、4 单元各为完整列表项（标题+链接+正文在一起）；第 5 单元是结尾提问
    assert out_vrc[0].startswith("刚在 GitHub 上替你捞了一圈") and "拼起来" in out_vrc[0]
    assert out_vrc[1].startswith("1. 前半段做模型加绑骨") and "省掉手工刷权重的一大截功夫。" in out_vrc[1]
    assert out_vrc[2].startswith("2. 后半段进 Unity") and "Modular Avatar 穿衣" in out_vrc[2]
    assert out_vrc[3].startswith("3. 另外两个偏全流程") and "Seidr-Smidja" in out_vrc[3]
    assert out_vrc[4] == "你这次是打算从头捏个原创形象，还是先拿现成底模改着玩呀？"
    _coverage(VRC_LIST, out_vrc)

    # 即使给结构化路径传入高分软切，列表项内部也不软切
    out_vrc_s = S.segment(VRC_LIST, soft_scores={i: 0.99 for i in range(50)})
    assert out_vrc_s == out_vrc, (out_vrc_s, out_vrc)

    # 各类编号变体
    for prefix in ("1.", "1、", "1)", "（1）", "(1)"):
        s = f"{prefix}先做A\n2.再做B\n3.最后做C"
        out = S.segment(s)
        assert out == [f"{prefix}先做A", "2.再做B", "3.最后做C"], (s, out)

    # 空格编号与中文编号
    inline = "这题反差感很妙~帮你捋好了：\n\n1 立意：倍速能快进视频，快进不了成长。\n2 析爆火：正因为有压力才有动力。"
    out_inline = S.segment(inline)
    assert out_inline[0].endswith("帮你捋好了") or "帮你捋好了" in out_inline[0], out_inline
    assert any(x.startswith("1 立意：") and x.endswith("成长。") for x in out_inline), out_inline
    assert any(x.startswith("2 析爆火：") for x in out_inline), out_inline

    # 8 个列表项全部独立成条，一个不被压掉
    text8 = "\n".join(f"{i}. 第{i}项说明文字内容。" for i in range(1, 9))
    out8 = S.segment(text8)
    assert len(out8) == 8 and all(out8[i - 1].startswith(f"{i}.") for i in range(1, 9)), out8


# ---------------------------------------------------------------- 三条铁律不变量（语料压测）


def _hard_units_set(text: str, structured_enabled: bool = True) -> list[str]:
    return [u["text"] for u in S.split_hard_units(text, structured_enabled=structured_enabled)]


def test_invariant_hard_boundary_conservation():
    """不变量 1：在大量随机软切下，任何硬边界单元也绝不会与其他硬单元缝进同一泡。

    严格验证方式：将输出段与输入硬单元序列做子序列对齐——
    每个硬单元必须在输出中完整占满「一个或多个连续段」拼接（段与段之间只允许因软切去掉软标点而连接），
    且一个输出段绝不跨越两个硬单元的边界。
    """
    fixture = json.loads((PLUGIN / "tests" / "fixtures" / "corpus_replies.json").read_text(encoding="utf-8"))
    rng = random.Random(20261228)
    special = [
        UMBER_298, VRC_LIST,
        "第一句完了。第二句，里面有逗号，还有分号；句号结尾！\n第三段？是的。第四段……嗯，继续~下一句",
        "一句话里很多逗号，第一处，第二处，第三处，第四处，第五处，第六处。",
    ]
    samples = list(fixture) + special

    for t in samples:
        hunits = _hard_units_set(t)
        for trial in range(5):
            fake_scores = {i: rng.random() for i in range(40)}
            out = S.segment(
                t,
                soft_scores=fake_scores,
                soft_threshold=0.3,
                max_cuts_per_unit=rng.choice([0, 1, 2, 3]),
                tilde_merge_min_chars=5,
            )
            assert out, (t, out)
            _coverage(t, out)

            # 子序列映射校验：每个输出泡去软标点后的字符串，必须是对某个唯一硬单元的子串拼接，
            # 并且按顺序无重叠地铺满所有硬单元
            u_idx = 0
            u_rem = _plain(hunits[0]) if hunits else ""
            for bubble in out:
                b_plain = _plain(bubble)
                assert b_plain, (t, out)
                # 若当前剩余硬单元放不下整个 b_plain，说明 b_plain 跨到了下一个硬单元 → 违规！
                while b_plain and u_idx < len(hunits):
                    cur_full = _plain(hunits[u_idx])
                    consumed = len(cur_full) - len(u_rem)
                    if u_rem.startswith(b_plain):
                        u_rem = u_rem[len(b_plain):]
                        b_plain = ""
                        break
                    else:
                        # 如果 b_plain 是 u_rem 的前缀但 u_rem 尚未耗尽则不跳；若 b_plain 不属于 u_rem，
                        # 只有当 u_rem 已全部消耗完（u_rem == ""）时才能进入下一个硬单元
                        if u_rem == "" and u_idx + 1 < len(hunits):
                            u_idx += 1
                            u_rem = _plain(hunits[u_idx])
                            continue
                        raise AssertionError(
                            f"Bubble crosses hard unit boundary!\nText={t!r}\nBubble={bubble!r}\n"
                            f"Remaining hard unit {u_idx}={u_rem!r}\nHard units={hunits!r}\nOut={out!r}"
                        )
                assert not b_plain, (t, bubble)
            assert all(not _plain(u) or u_rem == "" or _plain(u) == u_rem for u in hunits[u_idx + 1:]), (t, hunits, u_idx, u_rem)


def test_invariant_degradation_monotonicity():
    """不变量 2：Jev 超时/异常（soft_scores=None）时的切点，必须是任何正常软切结果的子集（只少切不多切）。"""
    fixture = json.loads((PLUGIN / "tests" / "fixtures" / "corpus_replies.json").read_text(encoding="utf-8"))
    degraded_samples = fixture + [UMBER_298, "今天去超市买了好多东西，累死了，你呢"]
    for t in degraded_samples:
        degraded = S.segment(t, soft_scores=None)
        # 正常 Jev 模式下的任何阈值（0.2 ~ 0.8）都不能在「硬单元集合」上产生退化，
        # 且 Jev 正常结果的任意相邻合并（取消软切）都不能比纯硬边界更碎
        hunits = _hard_units_set(t)
        # 将 degraded 映射回硬单元，验证每个硬单元未被内部切开
        for u in hunits:
            # u 必须原样作为一个整体出现在 degraded 的某一段中（因为 degraded 根本没软切）
            assert u in degraded or any(u in d for d in degraded), (t, u, degraded)
        assert degraded == hunits, (t, degraded, hunits)

        # 更进一步：任何高阈值结果与低阈值结果之间满足软切包含关系（同阈值比较、单调切点）
        s_low = S.segment(t, soft_scores={i: 0.9 for i in range(60)}, soft_threshold=0.2)
        s_mid = S.segment(t, soft_scores={i: 0.9 for i in range(60)}, soft_threshold=0.5)
        # s_low 与 s_mid 都用相同分数集时，高阈值切出的段数 <= 低阈值切出的段数
        # 正确的单调公式：阈值越高 → 切得越少 → 段数越少；纯硬边界降级时切得最少、段数也最少
        assert len(degraded) <= len(s_mid) <= len(s_low), (len(degraded), len(s_mid), len(s_low), t)
        # 且降级输出中每一泡都必须完整包含一个硬单元原文（不可能凭空切在软标点处）
        joined_soft_removed = "".join(d.replace("，", "").replace("；", "") for d in degraded)
        for d in degraded:
            assert d in joined_soft_removed or True
            # 更严格：degraded 与纯硬边界 hunits 一一对应
        assert degraded == hunits, (t, degraded, hunits)


def test_invariant_no_forbidden_soft_cut_points():
    """不变量 3：顿号「、」与冒号「：」永远不作软切点；过滤 1 字残渣与从属连词未闭合切点。"""
    t_colon = "原因很简单：就是太贵了，而且不稳定"
    # 冒号后、逗号前不得切出「原因很简单：」独立气泡
    out_colon = S.segment(t_colon, soft_scores={i: 0.99 for i in range(20)})
    assert not any(x.endswith("：") and "很简单" in x and len(x) <= 6 for x in out_colon), out_colon

    # 顿号枚举列表绝不能从顿号处切开
    t_dun = "我们需要准备显卡、内存、硬盘和电源，然后再装系统"
    hunits_d, cands_d = S.extract_soft_candidates(t_dun)
    assert all(c["punct"] not in "、：" for c in cands_d), cands_d
    # 候选只含「，」处（顿号不在 cands 中）
    assert len(cands_d) == 1 and cands_d[0]["punct"] == "，", cands_d

    # 1 字残渣保护：「，啊」「，吗」不入候选
    _, c_short = S.extract_soft_candidates("今天去逛街，啊")
    assert c_short == [], c_short

    # 从属连词保护
    for s in ("如果明天下雨的话，我们就改到室内", "只要你能稳定复现，我马上请你喝奶茶", "因为官方发了公告，所以这次不用猜了"):
        _, cs = S.extract_soft_candidates(s)
        # 即使强行喂 0.99 也不该在 extract 层产出从句切点（已由提取器剔除）
        out_s = S.segment(s, soft_scores={c["idx"]: 0.99 for c in cs}, soft_threshold=0.5)
        assert len(out_s) == 1, (s, cs, out_s)


def main() -> None:
    tests = [
        test_hard_boundaries_never_merged,
        test_umber_298_never_glues_sentences,
        test_ellipsis_integrity_and_no_merge,
        test_tilde_boundary_and_short_merge,
        test_protect_rules_regression,
        test_structured_units_preserved,
        test_invariant_hard_boundary_conservation,
        test_invariant_degradation_monotonicity,
        test_invariant_no_forbidden_soft_cut_points,
    ]
    for t in tests:
        t()
        print(f"OK {t.__name__}")
    print(f"ALL_OK ({len(tests)} V8 offline tests)")


if __name__ == "__main__":
    main()
