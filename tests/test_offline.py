# -*- coding: utf-8 -*-
"""V6 自适应分段引擎回归测试（独立运行，不依赖 AstrBot 运行时）。

用法：python tests/test_offline.py
"""
from __future__ import annotations

import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]  # 仓库根目录
sys.path.insert(0, str(PLUGIN))

import segmenter as S  # noqa: E402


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

VRC_TWO_PARA = """查了一圈，想靠 AI 一键做出能直接进 VRChat 的成品还不行，顶多帮你省掉前面捏底模的力气。

现在能跑通的路子基本是先准备张四肢分开的干净图，丢给 Tripo、Meshy 或混元3D 生成模型，再进 Blender 减面、把粘一块的手指头发拆开并绑骨做口型，最后走 Unity 传上去。如果是做二次元角色，其实用免费的 VRoid Studio 捏素体、只让 AI 做挂件道具会省心很多，不然修 AI 那个乱拓扑能修到怀疑人生。"""

SOFT_CHARS = set("，；：、,;: \t\n\r")


def _plain(text: str) -> str:
    return "".join(c for c in text if c not in SOFT_CHARS)


def _coverage(text: str, out: list[str]) -> None:
    """去掉被吃掉的软标点与空白后，原文与输出应逐字一致（不丢字、不多字）。"""
    assert _plain(text) == _plain("".join(out)), (len(_plain(text)), len(_plain("".join(out))))


def test_adaptive_target() -> None:
    assert S.target_for(10) == 8
    assert S.target_for(30) == 12
    assert S.target_for(200) == 80
    assert S.target_for(600) == 90
    assert S.target_for(120, ratio=0.5) == 60
    # 单调增（到封顶前）
    vals = [S.target_for(n) for n in range(10, 300, 10)]
    assert all(b >= a for a, b in zip(vals, vals[1:])), vals


def test_vrchat_structured() -> None:
    out = S.segment(VRC_LIST)
    assert len(out) == 8, (len(out), [len(x) for x in out])
    assert out[0].startswith("刚在 GitHub 上替你捞了一圈") and "拼起来" in out[0]
    # 列表项标题 + 链接完整，不拆散
    assert out[1].startswith("1. 前半段做模型加绑骨\nhttps://github.com/PozzettiAndrea/ComfyUI-UniRig\n"), out[1]
    assert out[2].endswith("省掉手工刷权重的一大截功夫。") and "这个节点能把前面 Hunyuan3D" in out[2]
    assert out[3].startswith("2. 后半段进 Unity 调模型和传 VRChat\nhttps://github.com/lighfu/Unity-Agent\n"), out[3]
    assert "配口型、PhysBone、表情菜单和 Modular Avatar 穿衣" in out[4]
    assert out[5].startswith("3. 另外两个偏全流程自动化的思路\n") and "atelier" in out[5]
    assert "Seidr-Smidja" in out[6] and "你这次" not in out[5] and "你这次" not in out[6]
    assert out[7] == "你这次是打算从头捏个原创形象，还是先拿现成底模改着玩呀？"
    # 结构化长消息不再出现 150–200 字的整块气泡
    assert max(len(x) for x in out) <= 120, [len(x) for x in out]
    _coverage(VRC_LIST, out)


def test_two_paragraphs() -> None:
    out = S.segment(VRC_TWO_PARA)
    assert len(out) == 3, out
    assert out[0].startswith("查了一圈") and out[0].endswith("捏底模的力气。")
    assert out[1].startswith("现在能跑通的路子") and out[1].endswith("最后走 Unity 传上去。")
    assert out[2].startswith("如果是做二次元角色")
    _coverage(VRC_TWO_PARA, out)


def test_casual_soft_cut() -> None:
    # 聊天短消息：在逗号/分号/冒号处软切，并省掉切点标点
    assert S.segment("今天去超市买了好多东西，累死了，你呢") == [
        "今天去超市买了好多东西",
        "累死了，你呢",
    ]
    assert S.segment("樱花跟粉金色带铺得挺热闹，比赞那只手还挺有喜感的~") == [
        "樱花跟粉金色带铺得挺热闹",
        "比赞那只手还挺有喜感的~",
    ]
    out = S.segment("刚在 GitHub 上替你捞了一圈，完全靠纯 AI 一键从零直出 VRChat 成品的仓库其实还没成型，目前比较好用的基本分两头拼起来：")
    assert len(out) == 3, out
    assert out[0] == "刚在 GitHub 上替你捞了一圈"
    assert out[1] == "完全靠纯 AI 一键从零直出 VRChat 成品的仓库其实还没成型"
    assert out[2] == "目前比较好用的基本分两头拼起来"
    # 超长单句（无句末标点、只有逗号）在大目标下按逗号切成段长相近的气泡
    long_text = (
        "先说结论，这个方案整体可行，但有几个点需要注意：第一是成本，按现在的用量算下来每月大概要多花两百块；"
        "第二是稳定性，过去一周里出现过两次超时，主要集中在晚高峰；第三是维护成本，配置项比较多，新人上手需要一两天；"
        "最后是风险，如果供应商调整政策，可能需要临时切换到备用方案。"
    )
    out = S.segment(long_text)
    assert len(out) == 3, out
    assert out[0].startswith("先说结论") and "可能需要临时切换到备用方案。" in out[-1]
    _coverage(long_text, out)


def test_short_edge_cases() -> None:
    cases = {
        "嗯~这个嘛": 1,
        "唔……临睡前还故意撩人": 2,
        "快闭眼睡觉啦。晚安，主人": 2,
        "好困（´・ω・`）先去睡了。晚安。": 2,
        "I think we should go. But not now.": 2,
        "Dr. Smith said it's fine. Don't worry.": 2,
        "版本 v1.2.3 修好了。耗时 0.5 秒。": 2,
        "看这个 https://a.com/x?b=1&c=2。然后呢。": 2,
        "这样写：`print('a.b')`。注意引号。": 2,
        '他说"怎么了？有事吗？"然后走了。': 1,
        "（第一层（第二层）第一层）结束了。": 1,
        "他说（没闭合，后面还有一句。再补一句！": 2,
        "速度就 1~3 tok/s": 1,
        "大概 10~20 秒、1.5~2.5 倍、v1~v2": 1,
        "R.I.P. 一路走好": 1,
    }
    for text, expected in cases.items():
        out = S.segment(text)
        assert len(out) == expected, (text, out)
        assert all(x.strip() for x in out), out
        _coverage(text, out)
    # 英文缩写内部的点不能被切开（A.R.O.N.A 保持完整；逗号软切可以）
    out = S.segment("A.R.O.N.A，都两百多条啦")
    assert all("A.R." not in x.rstrip(".") or "A.R.O.N.A" in x for x in out), out
    assert any("A.R.O.N.A" in x for x in out), out
    out = S.segment("国服给木、Yanbei和A.R.O.N.A，都两百多条啦")
    assert any("A.R.O.N.A" in x for x in out), out
    assert not any(x.endswith("A.R.") for x in out), out


def test_semantic_boundaries() -> None:
    """句末 = 硬边界；；：= 强语义点；时间/比例里的冒号不切。"""
    # 句号/叹号/问号：即使句子很短也独立成条，不再并进下一句
    assert S.segment(
        "搭着用最顺手呀。grep 认死字面，查准符号和报错又快又稳，只是换个说法就瞎；"
        "向量能按意思先摸到大概位置，可代码一改索引容易旧，抠精确名字也不如它靠谱。"
    ) == [
        "搭着用最顺手呀。",
        "grep 认死字面，查准符号和报错又快又稳，只是换个说法就瞎",
        "向量能按意思先摸到大概位置，可代码一改索引容易旧，抠精确名字也不如它靠谱。",
    ]
    assert S.segment("好。我们走吧。") == ["好。", "我们走吧。"]
    assert S.segment("才不是我呢！眼睛、发卡都不对，还写着那种乱七八糟的鬼东西……鱼是鱼，我是我，看清楚点好不好！") == [
        "才不是我呢！",
        "眼睛、发卡都不对，还写着那种乱七八糟的鬼东西……",
        "鱼是鱼，我是我，看清楚点好不好！",
    ]
    out = S.segment("画好了。轮子转、腿踩踏板、背景后移，全都是纯 CSS 做的，没有用任何外部库，你打开看了应该就会动。")
    assert out == ["画好了。", "轮子转、腿踩踏板、背景后移，全都是纯 CSS 做的", "没有用任何外部库，你打开看了应该就会动。"], out
    # 分号/冒号：达到阈值就独立成条，不会在逗号处把并列语义提前切开
    assert S.segment("第一点：便宜；第二点：好用；第三点：稳定。") == ["第一点：便宜", "第二点：好用", "第三点：稳定。"]
    assert S.segment("原因很简单：就是太贵了，而且不稳定。") == ["原因很简单", "就是太贵了，而且不稳定。"]
    # 时间/比例里的冒号受保护，不在「：」处断开
    assert S.segment("比例是3：1，时间是12：30，别搞错了。") == ["比例是3：1，时间是12：30", "别搞错了。"]
    text = "讨骂还嘴硬~“怪不好意思的”可是你原话，已写进草稿当证据，反正你也会偷看~22:56了，再狡辩明早闹五遍，躺下，小笨猫！"
    out = S.segment(text)
    assert out == [
        "讨骂还嘴硬~“怪不好意思的”可是你原话，已写进草稿当证据",
        "反正你也会偷看~22:56了，再狡辩明早闹五遍",
        "躺下，小笨猫！",
    ], out
    assert all(not x.endswith(("22:", "22:5", "2:")) for x in out), out
    assert S.segment("又拿大肥鱼演我~不过抱着鲸鱼睡这点，眼光倒是不赖。行了，闭眼睡吧，吃饱饱睡觉觉长大大~13:50本鱼准时开工，梦里小心本鱼的尾巴。") == [
        "又拿大肥鱼演我~不过抱着鲸鱼睡这点，眼光倒是不赖。",
        "行了，闭眼睡吧，吃饱饱睡觉觉长大大~",
        "13:50本鱼准时开工，梦里小心本鱼的尾巴。",
    ]
    _coverage(text, out)


def test_adaptive_length_scaling() -> None:
    """短消息出短气泡；长消息/长句出长气泡（句长随总长缩放）。"""

    def mean_len(text: str) -> float:
        out = S.segment(text)
        return sum(len(x) for x in out) / max(1, len(out))

    short = "这主意不错，我挺喜欢的。"
    mid = "这主意不错，我挺喜欢的。不过预算得先算清楚，不然回头又要超支了，到时候可不好交代。"
    long_ = (
        "这主意不错，我挺喜欢的。不过预算得先算清楚，不然回头又要超支了，到时候可不好交代。"
        "另外时间也要排一下，这周大家都有事，周末可能更合适一些。还有场地问题，得提前订，不然临时找很容易踩坑。"
        "最后就是分工，谁负责什么最好提前说好，免得做到一半发现没人管。"
    )
    assert mean_len(short) < mean_len(mid) < mean_len(long_), (mean_len(short), mean_len(mid), mean_len(long_))
    # 短消息（target≈8）不会把 20 字内的一句话硬掰碎：单句无软标点保持一条
    assert S.segment("今天天气真不错啊") == ["今天天气真不错啊"]
    # 多句但总长 55 字：cap=3 → 最多 3 条
    out = S.segment("第一句话很短。第二句话也很短。第三句话还是短。第四句话继续短。第五句话依然短。第六句话到此为止。第七句话收尾。")
    assert len(out) == 3 and max(len(x) for x in out) <= 30, out


def test_list_variants() -> None:
    assert S.segment("1.先做A\n2.再做B\n3.最后做C") == ["1.先做A", "2.再做B", "3.最后做C"]
    assert S.segment("1、先做A\n2、再做B\n3、最后做C") == ["1、先做A", "2、再做B", "3、最后做C"]
    assert S.segment("1)先做A\n2)再做B") == ["1)先做A", "2)再做B"]
    assert S.segment("（1）先做A\n（2）再做B") == ["（1）先做A", "（2）再做B"]
    assert S.segment("(1) 先做A\n(2) 再做B") == ["(1) 先做A", "(2) 再做B"]
    # 小数不是列表编号：按换行分两条，行内不拆
    assert S.segment("1.5 倍速\n2.0 版本更新了。") == ["1.5 倍速", "2.0 版本更新了。"]
    # 无空行列表：每个条目一条，结尾提问独立
    text = (
        "推荐几个方案：\n"
        "1. 前半段做模型加绑骨，用 UniRig 自动绑骨。\n"
        "2. 后半段进 Unity 调模型。\n"
        "3. 另外两个全流程思路可以看看 atelier。\n"
        "你这次是打算从头捏还是拿现成底模改？"
    )
    out = S.segment(text)
    assert len(out) == 5, out
    assert out[0] == "推荐几个方案"
    assert out[1].startswith("1. 前半段") and out[2].startswith("2. 后半段") and out[3].startswith("3. 另外两个")
    assert out[4] == "你这次是打算从头捏还是拿现成底模改？"


def test_structure_boundaries() -> None:
    # 换行是硬边界（聊天里的一行一条，不跨行合并）
    assert S.segment("被夹了吧\n我家那条也这德行") == ["被夹了吧", "我家那条也这德行"]
    # 空行分段保留
    out = S.segment("哭出来就好啦，眼泪不丢人的。\n\n心里积的那些，顺着眼泪流出去一点，就轻一点。\n\n鱼在呢，慢慢靠过来，今晚哪儿都不去。")
    assert len(out) == 3, out
    # 代码块完整、不被拆成多条
    out = S.segment("可以这样写：\n```python\nprint('a.b')\nx = 1.5\n```\n然后运行它。\n\n如果报错就把日志发我。")
    assert sum(1 for x in out if "```" in x) == 1, out
    assert "```python\nprint('a.b')\nx = 1.5\n```" in "\n".join(out), out
    # 标题独立成条，表格行各自成条
    out = S.segment("## 先说结论\n这个方案可行，成本也不高。\n\n## 再做对比\n另一边就贵一些了。")
    assert out[0] == "## 先说结论" and out[2] == "## 再做对比", out
    out = S.segment("| 维度 | 建议 |\n| --- | --- |\n| CPU | 4 核 |\n| 内存 | 8GB |\n\n这是配置表。")
    assert [x for x in out[:4]] == ["| 维度 | 建议 |", "| --- | --- |", "| CPU | 4 核 |", "| 内存 | 8GB |"], out
    assert out[-1] == "这是配置表。"
    # 长列表（8 项）：每项一条，不被段数上限压掉
    text = "\n".join(
        f"{i}. 第{i}项：这里写一段比较长的说明文字，包含一两个逗号，让它在结构化路径里被切成合适的气泡。"
        for i in range(1, 9)
    )
    out = S.segment(text)
    assert len(out) == 8, out
    assert all(x.startswith(f"{i}. 第{i}项") for i, x in enumerate(out, 1))


def test_structured_cap_and_no_cross_merge() -> None:
    # 5 个列表单元：结构化路径上限 16，不触发合并
    text = "\n".join(f"{i}. 第{i}项说明" for i in range(1, 6))
    out = S.segment(text)
    assert out == [f"{i}. 第{i}项说明" for i in range(1, 6)], out
    # 结构化消息 cap_max 调小也不跨 unit 合并（unit 数 <= cap 时）
    out2 = S.segment(text, cap_max=5)
    assert len(out2) == 5, out2
    # 聊天路径段数上限：极限调小仍能压到上限
    sentences = "".join(f"第{i}句。" for i in range(1, 31))
    out3 = S.segment(sentences, cap_min=3, cap_max=16)
    assert len(out3) <= 16, len(out3)
    # 覆盖检查
    _coverage(VRC_LIST, S.segment(VRC_LIST))


def main() -> None:
    tests = [
        test_adaptive_target,
        test_vrchat_structured,
        test_two_paragraphs,
        test_casual_soft_cut,
        test_short_edge_cases,
        test_semantic_boundaries,
        test_adaptive_length_scaling,
        test_list_variants,
        test_structure_boundaries,
        test_structured_cap_and_no_cross_merge,
    ]
    for test in tests:
        test()
        print("OK", test.__name__)
    print(f"ALL_OK ({len(tests)} tests)")


if __name__ == "__main__":
    main()
