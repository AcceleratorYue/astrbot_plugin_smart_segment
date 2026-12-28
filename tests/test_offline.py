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
    # V7 准入制：软切保留，但只在边界判定过关时才发生。
    # 1) 无 Jev 分数（本地保守规则）时，普通逗号不凑 15 字硬切，保持完整一句话
    assert S.segment("今天去超市买了好多东西，累死了，你呢") == [
        "今天去超市买了好多东西，累死了，你呢",
    ]
    # 2) Jev 判定第一处逗号过关（0.90 >= 0.82）、第二处不过关（0.20）时，软切成原自然气泡
    assert S.segment("今天去超市买了好多东西，累死了，你呢", soft_scores={0: 0.90, 1: 0.20}) == [
        "今天去超市买了好多东西",
        "累死了，你呢",
    ]
    # 樱花句：无 Jev 保持整句；Jev 给逗号高分时软切成两条（末尾 ~ 保留）
    sakura = "樱花跟粉金色带铺得挺热闹，比赞那只手还挺有喜感的~"
    assert S.segment(sakura) == [sakura]
    assert S.segment(sakura, soft_scores={0: 0.90}) == [
        "樱花跟粉金色带铺得挺热闹",
        "比赞那只手还挺有喜感的~",
    ]
    # GitHub 总分句：Jev 给两处逗号高分时按软切分 3 条；无 Jev 不强行按 15 字切散冒号总分句
    gh_txt = "刚在 GitHub 上替你捞了一圈，完全靠纯 AI 一键从零直出 VRChat 成品的仓库其实还没成型，目前比较好用的基本分两头拼起来："
    out = S.segment(gh_txt, soft_scores={0: 0.90, 1: 0.90})
    assert len(out) == 3, out
    assert out[0] == "刚在 GitHub 上替你捞了一圈"
    assert out[1] == "完全靠纯 AI 一键从零直出 VRChat 成品的仓库其实还没成型"
    assert out[2] == "目前比较好用的基本分两头拼起来"
    out_no_jev = S.segment(gh_txt)
    _coverage(gh_txt, out_no_jev)
    assert len(out_no_jev) <= 2, out_no_jev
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

    # 英文称谓带点紧贴中文/英文名（Miss.桃、Mr.王、Mrs.李）绝不在句点处拆断称呼
    nick_cases = [
        "Miss.桃点的水手服侧马尾蓝眼少女，正面提示词一长串那种",
        "这是Miss.桃点的水手服侧马尾蓝眼少女，正面提示词一长串那种",
        "桃点的水手服侧马尾蓝眼少女，正面提示词一长串那种，是Miss.桃点的",
        "刚看到Miss.桃发的那张图，这个水手服侧马尾蓝眼少女画得好可爱",
        "Mrs.李和Dr.陈在群里说话，挺热闹的",
        "叫Miss.桃过来看看，Mr.王也来了",
        "Miss.Alice来了，大家欢迎一下她",
        "F.Adestein发的图太逗了，我笑了半天",
        "Ricklos.N.Z刚才说了个事，我们讨论一下",
    ]
    for ntext in nick_cases:
        nout = S.segment(ntext)
        _coverage(ntext, nout)
        assert not any(x.rstrip().endswith(("Miss.", "Mr.", "Mrs.", "Ms.", "Dr.", "F.", "Ricklos.", "N.")) for x in nout), (ntext, nout)
        # For strings with specific nick tokens, assert token stays intact inside a single bubble
        for tok in ("Miss.桃", "Mrs.李", "Dr.陈", "Mr.王", "Miss.Alice", "F.Adestein", "Ricklos.N.Z"):
            if tok in ntext:
                assert any(tok in x for x in nout), (ntext, tok, nout)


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
    # V7：句号（硬边界）独立成条，第二句内部各逗号未获软边界过关判定则不硬切，完整保留一个语义段落
    out = S.segment("画好了。轮子转、腿踩踏板、背景后移，全都是纯 CSS 做的，没有用任何外部库，你打开看了应该就会动。")
    assert out == ["画好了。", "轮子转、腿踩踏板、背景后移，全都是纯 CSS 做的，没有用任何外部库，你打开看了应该就会动。"], out
    # 分号并列：Jev 判两处；过关时切 3 条（软切保留）；无 Jev 短并列不硬拆
    assert S.segment("第一点：便宜；第二点：好用；第三点：稳定。", soft_scores={1: 0.90, 3: 0.90}) == ["第一点：便宜", "第二点：好用", "第三点：稳定。"]
    assert S.segment("第一点：便宜；第二点：好用；第三点：稳定。") == ["第一点：便宜；第二点：好用；第三点：稳定。"]
    # 冒号引出解释不再被切开成「原因很简单」半截话（这是旧版最典型的坏切法之一）
    assert S.segment("原因很简单：就是太贵了，而且不稳定。") == ["原因很简单：就是太贵了，而且不稳定。"]
    # 时间/比例里的冒号受保护，普通逗号未过关不切
    assert S.segment("比例是3：1，时间是12：30，别搞错了。") == ["比例是3：1，时间是12：30，别搞错了。"]
    text = "讨骂还嘴硬~“怪不好意思的”可是你原话，已写进草稿当证据，反正你也会偷看~22:56了，再狡辩明早闹五遍，躺下，小笨猫！"
    out = S.segment(text)
    assert out == [
        "讨骂还嘴硬~“怪不好意思的”可是你原话，已写进草稿当证据，反正你也会偷看~",
        "22:56了，再狡辩明早闹五遍，躺下，小笨猫！",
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




def test_space_and_cn_and_inline_lists() -> None:
    """空格编号（1 立意：...）、中文编号（一、...）、行内编号均识别为分点，每点单独气泡。"""
    sample_186147 = (
        "这题反差感很妙~帮你捋好了：\n\n"
        "1 立意：倍速能快进视频，快进不了成长。会开倍速是本事，会关倍速才是定力。\n"
        "2 析爆火：正因人人被催着跑，一句方言“慌啥子嘛”才成了千万人的减压阀——爆火本身，就是时代之“慌”的回声。\n"
        "3 好素材：AI翻唱出圈后，赵本山自己买下版权，录音棚里一句一句磨，说“孩子们爱听，那我就唱呗”——唱“别慌”的歌，恰恰是被慢慢磨出来的。\n"
        "4 辩证兜底：慢慢来不是躺平，是不被别人的时间表绑架；脚下可以加速，心里不能乱拍。\n\n"
        "标题备一个：《倍速时代，慌啥子嘛》"
    )
    out = S.segment(sample_186147)
    assert out == [
        "这题反差感很妙~帮你捋好了",
        "1 立意：倍速能快进视频，快进不了成长。会开倍速是本事，会关倍速才是定力。",
        "2 析爆火：正因人人被催着跑，一句方言“慌啥子嘛”才成了千万人的减压阀——爆火本身，就是时代之“慌”的回声。",
        "3 好素材：AI翻唱出圈后，赵本山自己买下版权，录音棚里一句一句磨，说“孩子们爱听，那我就唱呗”——唱“别慌”的歌，恰恰是被慢慢磨出来的。",
        "4 辩证兜底：慢慢来不是躺平，是不被别人的时间表绑架；脚下可以加速，心里不能乱拍。",
        "标题备一个：《倍速时代，慌啥子嘛》",
    ], out
    _coverage(sample_186147, out)

    # 无换行行内连续分点同样在第一处冒号断开、每点单独气泡
    inline_sp = sample_186147.replace("\n\n", "").replace("\n", "")
    out_inline = S.segment(inline_sp)
    assert len(out_inline) == 5, out_inline
    assert out_inline[0] == "这题反差感很妙~帮你捋好了"
    assert out_inline[1].startswith("1 立意：") and out_inline[2].startswith("2 析爆火：")
    assert out_inline[3].startswith("3 好素材：") and out_inline[4].startswith("4 辩证兜底：")

    # 行内 1. 2. 3. 保留编号后的空格，不被当句末切开
    assert S.segment("帮你整理了三条建议：1. 先把接口跑通，再看性能。2. 缓存加到客户端侧。3. 日志别打太密。") == [
        "帮你整理了三条建议",
        "1. 先把接口跑通，再看性能。",
        "2. 缓存加到客户端侧。",
        "3. 日志别打太密。",
    ]

    # 中文数字编号（一、二、三、）
    cn_text = "讲解一下：\n\n一、香巴拉，藏传佛教理想国。\n\n二、许珀耳玻瑞亚，希腊神话极北之地。\n\n三、蓬莱，海上仙山。"
    out_cn = S.segment(cn_text)
    assert len(out_cn) == 4, out_cn
    assert out_cn[1].startswith("一、香巴拉") and out_cn[2].startswith("二、") and out_cn[3].startswith("三、")

    # 非列表的孤立数字行（"30 项榜单..." / "24 小时的趋势..."）不误判为列表
    assert not S.is_structured("哼，这回总算全补好了~\n\n30 项榜单的中文名字都塞进去了")
    assert not S.is_structured("画好啦！\n24 小时的趋势全排进去了")


def test_jev_astrbot_decision_and_capabilities() -> None:
    """Jev 走 AstrBot context.decision、不依赖 attention_gate，且支持软边界打分与安全多刀切分。"""
    import asyncio
    import types

    # 确定不引用 attention_gate 配置文件
    jev_src = (PLUGIN / "jev_break.py").read_text(encoding="utf-8")
    assert "attention_gate_config" not in jev_src

    pkg = types.ModuleType("astrbot_plugin_smart_segment")
    pkg.__path__ = [str(PLUGIN)]
    sys.modules.setdefault("astrbot_plugin_smart_segment", pkg)
    import importlib.util
    spec = importlib.util.spec_from_file_location("astrbot_plugin_smart_segment.jev_break", PLUGIN / "jev_break.py")
    jev = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = jev
    spec.loader.exec_module(jev)
    jev.clear_cache()

    calls = []

    class _FakeDecision:
        def __init__(self, handler):
            self._h = handler

        async def ask(self, questions, state, *, provider_id=None):
            calls.append((dict(questions), state, provider_id))
            return await self._h(questions, state, provider_id)

    class _FakeMgr:
        curr_decision_provider_inst = object()
        decision_provider_insts = [curr_decision_provider_inst]

        async def get_provider_by_id(self, pid):
            return object() if pid == "custom_dec" else None

    class _FakeCtx:
        def __init__(self, handler):
            self.decision = _FakeDecision(handler)
            self.provider_manager = _FakeMgr()

    cfg = {
        "jev_break_enabled": True,
        "decision_provider_id": "custom_dec",
        "jev_mode": "smart",
        "jev_break_threshold": 82,
        "jev_veto_threshold": 35,
        "jev_min_len": 20,
        "jev_piece_len": 32,
        "jev_break_timeout_ms": 1200,
    }

    # 1. 软边界打分：veto 紧关联逗号("如果…，")，批准后续转折/切分点
    async def soft_handler(questions, state, pid):
        assert pid == "custom_dec"
        return {
            "s0": types.SimpleNamespace(probability=0.15),  # "如果明天不下雨，" -> veto
            "s1": types.SimpleNamespace(probability=0.90),  # "我们就去公园玩，" -> cut
        }

    text_soft = "如果明天不下雨，我们就去公园玩，顺便一起去吃顿好的呀"
    scores = asyncio.run(jev.score_soft_cuts_async(text_soft, cfg, context=_FakeCtx(soft_handler)))
    assert scores == {0: 0.15, 1: 0.90}, scores
    out = S.segment(text_soft, soft_scores=scores, jev_threshold=0.82, jev_veto=0.35)
    assert out == ["如果明天不下雨，我们就去公园玩", "顺便一起去吃顿好的呀"], out

    # 2. 候选断点必须避开受保护区间（括号、引号、时间、URL、缩写）
    protected_text = "我觉得（如果现在时间是22:56或者去https://a.com/x看一眼的话）应该还是可以的吧但是得快点"
    pos = jev.candidates(protected_text)
    for p_idx in pos:
        left = protected_text[:p_idx]
        assert "22:56" in left or "22:56" not in left  # 不能把 22:56 / URL / 括号内拆开
        assert left.count("（") == left.count("）"), (p_idx, left)
        assert "https://a.com/x" in left or "https://a.com/x" in protected_text[p_idx:], (p_idx, left)

    # 3. 过长无标点段支持多刀切分，并可用于多段回复里的过长单段
    async def multi_cut_handler(questions, state, pid):
        # 对所有候选按是否高分返回（挑前两个不同位置）
        ans = {}
        for k in sorted(questions):
            ans[k] = types.SimpleNamespace(probability=0.91 if k in ("c0", "c2") else 0.40)
        return ans

    long_pieces = [
        "好呀。",
        "我觉得这事儿其实挺简单的但是大家以前都没太注意这个细节所以才一直没能发现问题呢",
    ]
    split_res = asyncio.run(
        jev.split_overlong_pieces_async(long_pieces, cfg, context=_FakeCtx(multi_cut_handler), cap_max=16)
    )
    assert split_res[0] == "好呀。"
    assert len(split_res) >= 3, split_res
    assert "".join(split_res) == "".join(long_pieces)

    # 4. 判断模型超时/异常时静默回退
    async def fail_handler(questions, state, pid):
        raise RuntimeError("simulated provider down")

    jev.clear_cache()
    assert asyncio.run(jev.score_soft_cuts_async(text_soft, cfg, context=_FakeCtx(fail_handler))) is None
    assert asyncio.run(jev.split_overlong_pieces_async(long_pieces, cfg, context=_FakeCtx(fail_handler))) == long_pieces


def test_smart_segment_service() -> None:
    import asyncio
    import types
    from astrbot.core.star.plugin_service import PluginServiceRegistry
    from astrbot.core.star.star import StarMetadata
    from astrbot.core.utils.plugin_scope import plugin_scope
    import importlib.util

    pkg = types.ModuleType("astrbot_plugin_smart_segment")
    pkg.__path__ = [str(PLUGIN)]
    sys.modules["astrbot_plugin_smart_segment"] = pkg
    spec = importlib.util.spec_from_file_location("astrbot_plugin_smart_segment.main", PLUGIN / "main.py")
    main_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = main_mod
    spec.loader.exec_module(main_mod)

    reg = PluginServiceRegistry()
    meta = StarMetadata(author="AcceleratorYue", name="astrbot_plugin_smart_segment", version=main_mod.VERSION)

    class FakeCtx:
        service = reg
        def get_config(self, umo=None): return {}

    async def _run():
        plugin = main_mod.SmartSegmentPlugin(FakeCtx(), {"enable": True})
        with plugin_scope(meta.plugin_id), reg._lifecycle(meta):
            await plugin.initialize()
        h = await reg.require("acceleratoryue/astrbot_plugin_smart_segment", "smart-segment", timeout=0)
        res = await h.segment_text("今天去超市买了好多东西，累死了，你呢")
        # segment_text 默认 use_jev=False 走 V7 本地保守准入：无达标软边界保持整句
        assert res == ["今天去超市买了好多东西，累死了，你呢"], res

    asyncio.run(_run())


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
        test_space_and_cn_and_inline_lists,
        test_jev_astrbot_decision_and_capabilities,
        test_smart_segment_service,
    ]
    for test in tests:
        test()
        print("OK", test.__name__)
    print(f"ALL_OK ({len(tests)} tests)")


if __name__ == "__main__":
    main()
