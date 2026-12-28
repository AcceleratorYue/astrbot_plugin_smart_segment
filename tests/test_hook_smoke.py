# -*- coding: utf-8 -*-
"""钩子冒烟测试：用桩模块加载真实 main.py，走一遍 on_decorating_result 全链路。

不需要安装 AstrBot：在 sys.modules 中注入最小 astrbot 桩模块，再按包形式导入
插件 main.py；配置使用与 _conf_schema.json 默认值一致的字典（不依赖运行目录）。

用法：python tests/test_hook_smoke.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

_logs: list[str] = []


class _Logger:
    def info(self, *a, **k):
        _logs.append(" ".join(str(x) for x in a))

    def warning(self, *a, **k):
        _logs.append("WARN " + " ".join(str(x) for x in a))

    def error(self, *a, **k):
        _logs.append("ERROR " + " ".join(str(x) for x in a))

    def exception(self, *a, **k):
        _logs.append("EXC " + " ".join(str(x) for x in a))

    def debug(self, *a, **k):
        pass


# ---- 桩 astrbot 模块 ----
astrbot = types.ModuleType("astrbot")
api = types.ModuleType("astrbot.api")
api.logger = _Logger()
event_mod = types.ModuleType("astrbot.api.event")


class _AstrMessageEvent:
    pass


event_mod.AstrMessageEvent = _AstrMessageEvent


class _Filter:
    @staticmethod
    def on_decorating_result(priority=0):
        def deco(fn):
            return fn

        return deco

    @staticmethod
    def command(*a, **k):
        def deco(fn):
            return fn

        return deco

    @staticmethod
    def custom_filter(*a, **k):
        def deco(fn):
            return fn

        return deco

    @staticmethod
    def on_llm_request(priority=0):
        def deco(fn):
            return fn

        return deco

    @staticmethod
    def on_llm_response(priority=0):
        def deco(fn):
            return fn

        return deco


event_mod.filter = _Filter()
mc = types.ModuleType("astrbot.api.message_components")


class Plain:
    def __init__(self, text=""):
        self.text = text


mc.Plain = Plain
star = types.ModuleType("astrbot.api.star")


class Context:
    pass


class Star:
    def __init__(self, context=None):
        self.context = context


star.Context = Context
star.Star = Star
core = types.ModuleType("astrbot.core")
core_star = types.ModuleType("astrbot.core.star")
filter_pkg = types.ModuleType("astrbot.core.star.filter")
cmd_mod = types.ModuleType("astrbot.core.star.filter.command")


class GreedyStr:
    pass


cmd_mod.GreedyStr = GreedyStr
for name, mod in [
    ("astrbot", astrbot),
    ("astrbot.api", api),
    ("astrbot.api.event", event_mod),
    ("astrbot.api.message_components", mc),
    ("astrbot.api.star", star),
    ("astrbot.core", core),
    ("astrbot.core.star", core_star),
    ("astrbot.core.star.filter", filter_pkg),
    ("astrbot.core.star.filter.command", cmd_mod),
]:
    sys.modules[name] = mod

# ---- 以包形式加载插件 ----
pkg = types.ModuleType("astrbot_plugin_smart_segment")
pkg.__path__ = [str(PLUGIN)]
sys.modules["astrbot_plugin_smart_segment"] = pkg
spec = importlib.util.spec_from_file_location("astrbot_plugin_smart_segment.main", PLUGIN / "main.py")
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


JEV_SCRIPT: list[dict[str, float]] = []


class _FakeDecision:
    async def ask(self, questions, state, *, provider_id=None):
        import types
        # V7：由每个用例显式声明 Jev 本次打分结果（JEV_SCRIPT 队列逐次弹出），
        # 不再用写死 s0=0.15 / s1=0.90 的位置桩（那种桩不看标号指向哪句话，换题号映射就会把切点带歪）。
        spec_map = JEV_SCRIPT.pop(0) if JEV_SCRIPT else {}
        out = {}
        for k in questions:
            out[k] = types.SimpleNamespace(probability=float(spec_map.get(k, 0.5)))
        return out


class _FakeMgr:
    curr_decision_provider_inst = object()
    decision_provider_insts = [curr_decision_provider_inst]


class _FakeCtx:
    decision = _FakeDecision()
    provider_manager = _FakeMgr()

    def get_config(self, umo=None):
        return {
            "platform_settings": {
                "segmented_reply": {
                    "enable": True,
                    "regex": "(?s).+",
                    "content_cleanup_rule": "。\\s*$",
                }
            }
        }


class _FakeResult:
    result_content_type = None

    def __init__(self, texts):
        self.chain = [Plain(t) for t in texts]

    def is_llm_result(self):
        return True


class _FakeEvent:
    unified_msg_origin = "group:0"

    def __init__(self, texts):
        self._r = _FakeResult(texts)

    def get_result(self):
        return self._r

    def is_private_chat(self):
        return False


# 与 _conf_schema.json 默认值一致（debug_log 打开以便观察日志）
CONFIG = {
    "enable": True,
    "adaptive_target_ratio": 0.40,
    "target_min_len": 8,
    "target_max_len": 90,
    "max_len_ratio": 1.3,
    "sentence_flush_ratio": 0.5,
    "max_segments": 3,
    "max_segments_structured": 16,
    "structured_enabled": True,
    "enable_in_groups": True,
    "enable_in_private": True,
    "skip_if_over_chars": 0,
    "warn_on_builtin_regex": True,
    "debug_log": True,
    "jev_break_enabled": True,
    "decision_provider_id": "",
    "jev_mode": "smart",
}

plugin = main.SmartSegmentPlugin(_FakeCtx(), CONFIG)


async def _run(texts: list[str]) -> list[str]:
    main.jev_break.clear_cache()
    ev = _FakeEvent(texts)
    await plugin._split_reply(ev)
    return [c.text for c in ev.get_result().chain if isinstance(c, Plain)]


VRC_LIST = (
    "刚在 GitHub 上替你捞了一圈，完全靠纯 AI 一键从零直出 VRChat 成品的仓库其实还没成型，目前比较好用的基本分两头拼起来：\n\n"
    "1. 前半段做模型加绑骨\nhttps://github.com/PozzettiAndrea/ComfyUI-UniRig\n"
    "如果你习惯用 ComfyUI，这个节点能把前面 Hunyuan3D 或 TRELLIS 出来的白模直接在本地自动绑好带蒙皮的骨骼（导出 Mixamo 格式 FBX），省掉手工刷权重的一大截功夫。\n\n"
    "2. 后半段进 Unity 调模型和传 VRChat\nhttps://github.com/lighfu/Unity-Agent\n"
    "这个专门对口 VRChat 的 Unity 插件，装好后可以直接靠对话让 AI 帮你配口型、PhysBone、表情菜单和 Modular Avatar 穿衣这些琐碎活。\n\n"
    "3. 另外两个偏全流程自动化的思路\n如果想让 AI 代理同时连着 Blender 和 Unity 帮你改模修穿模，可以看看 https://github.com/Ryan6-VRC/atelier ；"
    "要是偏向直接改二次元风且想少踩拓扑坑，还有个基于 VRoid 底模自动导出并检查 VRChat 面数合规的 https://github.com/hrabanazviking/Seidr-Smidja 。\n\n"
    "你这次是打算从头捏个原创形象，还是先拿现成底模改着玩呀？"
)


def main_test() -> None:
    repro_1247 = "第二张那脸一出来，仙气当场碎成渣了，这声“用户你有什么需求吗”听得我一哆嗦"
    # (文本, 期望段数, 本轮 Jev ask 打分脚本队列)
    cases = [
        # 全长仅 18 字 < jev_min_len(20)，短句不送审也不拆碎 -> 1 条整句
        ("今天去超市买了好多东西，累死了，你呢", 1, [{"s0": 0.90, "s1": 0.15}]),
        ("樱花跟粉金色带铺得挺热闹，比赞那只手还挺有喜感的~", 2, [{"s0": 0.90}]),
        ("被夹了吧\n我家那条也这德行", 2, [{}]),
        ("如果明天不下雨，我们就去公园玩，顺便一起去吃顿好的呀", 2, [{"s0": 0.15, "s1": 0.90}]),
        (
            "这件事说起来确实挺让人意外的一开始大家都没把它当回事儿觉得不过是普通的小事直到后来越来越多的人发现不对劲才意识到问题原来一直都在那里藏着没人认真去看过",
            2,
            [{"c0": 0.90}],
        ),
        ("这题反差感很妙~帮你捋好了：\n\n1 立意：倍速能快进视频，快进不了成长。会开倍速是本事，会关倍速才是定力。\n2 析爆火：正因人人被催着跑，一句方言“慌啥子嘛”才成了千万人的减压阀——爆火本身，就是时代之“慌”的回声。\n3 好素材：AI翻唱出圈后，赵本山自己买下版权，录音棚里一句一句磨，说“孩子们爱听，那我就唱呗”——唱“别慌”的歌，恰恰是被慢慢磨出来的。\n4 辩证兜底：慢慢来不是躺平，是不被别人的时间表绑架；脚下可以加速，心里不能乱拍。\n\n标题备一个：《倍速时代，慌啥子嘛》", 6, [{}]),
        # Jev 全给低分：句末硬标点成条，分号未过关不硬切 -> 2 条完整话
        ("搭着用最顺手呀。grep 认死字面，查准符号和报错又快又稳，只是换个说法就瞎；向量能按意思先摸到大概位置，可代码一改索引容易旧，抠精确名字也不如它靠谱。", 2, [{"s0": 0.2, "s1": 0.2, "s2": 0.2}]),
        (VRC_LIST, 8, [{}]),
        # 12:47 真实回归：Jev 判 0.46/0.48 不过关 -> 只发 1 条完整话，不拆成对仗短评
        (repro_1247, 1, [{"s0": 0.46, "s1": 0.48}]),
        # 12:47 对照：Jev 判第一处过关 -> 软切正常工作 -> 2 条
        (repro_1247, 2, [{"s0": 0.91, "s1": 0.20}]),
    ]
    for text, expected, jev_steps in cases:
        JEV_SCRIPT.clear()
        JEV_SCRIPT.extend(dict(d) for d in jev_steps)
        out = asyncio.run(_run([text]))
        assert len(out) == expected, (text[:30], len(out), out)
        print(f"OK hooks: {len(out)} 条 <- {text[:36]!r}")
    # debug_log 生效、链路日志可见
    assert any("分段 2 条" in x for x in _logs) or any("分段" in x for x in _logs), _logs[-5:]
    assert any("内置分段正则已是直通式" in x for x in _logs), _logs[-5:]

    print("ALL_OK (hook smoke)")


if __name__ == "__main__":
    main_test()
