#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主动消息（Context.send_message / 定时任务 / 工具发送）分段与插话处理测试。"""

from __future__ import annotations

import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGINS_DIR = ROOT.parent
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))

import importlib.util  # noqa: E402

from astrbot.api.message_components import At, Image, Plain, Record  # noqa: E402
from astrbot.core.message.message_event_result import MessageChain  # noqa: E402
from astrbot.core.provider.entities import ProviderRequest  # noqa: E402
from astrbot.core.star.context import Context as CoreContext  # noqa: E402
_TRUE_CORE_ORIG_SEND = CoreContext.send_message

import astrbot_plugin_smart_segment.proactive_delivery as pd_mod  # noqa: E402  # type: ignore


def _load_main():
    pkg_name = "astrbot_plugin_smart_segment"
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


main_mod = _load_main()


class FakePlatformMeta:
    id = "napcat"
    name = "aiocqhttp"


class FakePlatform:
    def __init__(self):
        self.meta_obj = FakePlatformMeta()
        self.sent_chains: list[MessageChain] = []

    def meta(self):
        return self.meta_obj

    async def send_by_session(self, session, message_chain):
        self.sent_chains.append(message_chain)


class FakeHistoryMgr:
    async def insert_message_chain(self, *args, **kwargs):
        return None


def _make_core_context() -> tuple[CoreContext, FakePlatform]:
    plat = FakePlatform()
    ctx = CoreContext.__new__(CoreContext)
    ctx.platform_manager = types.SimpleNamespace(platform_insts=[plat])
    ctx.message_history_manager = FakeHistoryMgr()
    ctx.get_config = lambda umo=None: {"provider_ltm_settings": {"group_message_history_enable": False}}
    return ctx, plat


class FakeIncomingEvent:
    def __init__(self, umo: str, *, sender_id="2001", self_id="9999", at_bot=False, kind="message"):
        self.unified_msg_origin = umo
        self._sender = sender_id
        self._self = self_id
        self.is_at_or_wake_command = at_bot
        self.event_kind = kind
        if kind == "agent_wakeup":
            self.source = "cron"
        comps = [At(qq=self_id)] if at_bot else []
        comps.append(Plain("插话内容"))
        self.message_obj = types.SimpleNamespace(message=comps, message_id="in_1")

    def get_sender_id(self):
        return self._sender

    def get_self_id(self):
        return self._self

    def get_platform_name(self):
        return "aiocqhttp"


LONG_1 = "今天群里的好消息我先简单跟大家说一下早上八点钟开会的事情，大家记得提前十分钟到楼下集合不要迟到。"
LONG_2 = "另外这周末我们准备去海边露营，帐篷和烧烤架我来准备，你们只需要带上自己的洗漱用品和换洗衣服就行了。"
PIECES_4 = [
    "第一段：明天早上八点准时开会请提前十分钟到场",
    "第二段：这周末我们去海边露营帐篷由我来准备",
    "第三段：烧烤食材和炭火已经订好周六送到家里",
    "第四段：请大家记得带上身份证和洗漱用品还有换洗衣服",
]


def _stub_segments(plugin, pieces=PIECES_4):
    async def fake_seg(text):
        return list(pieces), False

    plugin._segment_with_jev = fake_seg  # type: ignore[method-assign]


class ProactiveDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        st = getattr(CoreContext, "_ss_proactive_state", None)
        if isinstance(st, dict) and st.get("active") is not None:
            try:
                st["active"].uninstall()
            except Exception:
                pass
        if hasattr(CoreContext, "_ss_proactive_state"):
            delattr(CoreContext, "_ss_proactive_state")
        CoreContext.send_message = _TRUE_CORE_ORIG_SEND

    async def test_install_uninstall_and_hot_reload(self):
        orig = CoreContext.send_message
        p1 = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {"enable": True})
        self.assertTrue(p1._proactive_ctrl.install())
        self.assertIsNot(CoreContext.send_message, orig)
        p2 = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {"enable": True})
        self.assertTrue(p2._proactive_ctrl.install())
        p1._proactive_ctrl.uninstall()  # 旧实例后卸不影响新实例
        self.assertIsNot(CoreContext.send_message, orig)
        p2._proactive_ctrl.uninstall()
        self.assertIs(CoreContext.send_message, orig)

    async def test_long_text_split_and_delays(self):
        plugin = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {"enable": True, "proactive_min_chars": 25})
        plugin._proactive_ctrl.install()
        ctx, plat = _make_core_context()
        delays: list[float] = []

        async def fake_sleep_wakeup(self, umo, delay, **kw):
            delays.append(float(delay))
            return False

        try:
            with patch.object(pd_mod.ProactiveDeliveryController, "_sleep_or_wakeup", fake_sleep_wakeup):
                ok = await ctx.send_message("napcat:GroupMessage:555", MessageChain([Plain(LONG_1 + LONG_2)]))
            self.assertTrue(ok)
            self.assertGreaterEqual(len(plat.sent_chains), 2)
            joined = "".join(c.get_plain_text() for c in plat.sent_chains)
            self.assertIn("早上八点钟", joined)
            self.assertIn("海边露营", joined)
            self.assertTrue(0.2 <= delays[0] <= 0.8, delays)
            self.assertTrue(all(d >= 2.2 for d in delays[1:]), delays)
            self.assertEqual(len(plat.sent_chains), len(delays))
        finally:
            plugin._proactive_ctrl.uninstall()

    async def test_short_text_image_and_voice_untouched(self):
        plugin = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {"enable": True, "proactive_min_chars": 25})
        plugin._proactive_ctrl.install()
        ctx, plat = _make_core_context()
        delays: list[float] = []

        async def fake_sleep_wakeup(self, umo, delay, **kw):
            delays.append(delay)
            return False

        try:
            with patch.object(pd_mod.ProactiveDeliveryController, "_sleep_or_wakeup", fake_sleep_wakeup):
                await ctx.send_message("napcat:GroupMessage:555", MessageChain([Plain("该喝水啦，休息一下眼睛。")]))
                await ctx.send_message("napcat:GroupMessage:555", MessageChain([Image(file="a.png")]))
                await ctx.send_message("napcat:FriendMessage:1001", MessageChain([Record(file="v.wav")]))
            self.assertEqual(len(plat.sent_chains), 3)
            self.assertEqual(delays, [])
        finally:
            plugin._proactive_ctrl.uninstall()

    async def test_image_option2_text_split_image_last_and_conservative_off(self):
        # 方案 ② 开启：文字逐段发，图片最后一条
        plugin = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {
            "enable": True, "proactive_min_chars": 25, "proactive_split_with_image": True
        })
        plugin._proactive_ctrl.install()
        _stub_segments(plugin)
        ctx, plat = _make_core_context()

        async def fake_sleep_wakeup(self, umo, delay, **kw):
            return False

        try:
            with patch.object(pd_mod.ProactiveDeliveryController, "_sleep_or_wakeup", fake_sleep_wakeup):
                await ctx.send_message("napcat:GroupMessage:555", MessageChain([Plain("图片说明".join(PIECES_4)), Image(file="photo.png")]))
            self.assertEqual(len(plat.sent_chains), 5)
            for c in plat.sent_chains[:-1]:
                self.assertFalse(any(isinstance(x, Image) for x in c.chain))
            self.assertTrue(any(isinstance(x, Image) for x in plat.sent_chains[-1].chain))
            self.assertEqual(plat.sent_chains[-1].get_plain_text(), "")

            # 方案 ① 关闭 proactive_split_with_image：整链原样一条发出（含图）
            plugin._proactive_ctrl._plugin._bool  # type: ignore
            cfg_off = {"enable": True, "proactive_min_chars": 25, "proactive_split_with_image": False}
            plugin2 = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), cfg_off)
            plugin2._proactive_ctrl.install()
            ctx2, plat2 = _make_core_context()
            with patch.object(pd_mod.ProactiveDeliveryController, "_sleep_or_wakeup", fake_sleep_wakeup):
                await ctx2.send_message("napcat:GroupMessage:555", MessageChain([Plain("图片说明".join(PIECES_4)), Image(file="photo.png")]))
            self.assertEqual(len(plat2.sent_chains), 1, "关闭带图拆分时应整链原样 1 条发出")
            plugin2._proactive_ctrl.uninstall()
        finally:
            plugin._proactive_ctrl.uninstall()

    async def test_private_interruption_stops_and_injects_temp_note_then_clears(self):
        plugin = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {
            "enable": True, "proactive_min_chars": 25, "proactive_interrupt_mode": "smart"
        })
        plugin._proactive_ctrl.install()
        ctrl = plugin._proactive_ctrl
        _stub_segments(plugin, PIECES_4)

        # 用固定较短的真实间隔走真实 Event 唤醒，测试中断实时性
        orig_calc = plugin._pacer.compute_interval
        def fixed_calc(comp, ctx):
            return 0.05 if ctx.get("seen", 0) == 0 else 0.25
        plugin._pacer.compute_interval = fixed_calc  # type: ignore[method-assign]

        ctx, plat = _make_core_context()
        umo = "napcat:FriendMessage:1001"
        try:
            task = asyncio.create_task(ctx.send_message(umo, MessageChain([Plain("这是一段用于测试主动消息分段与插话处理的占位长文本，字数已经超过三十个字。") ])))
            for _ in range(100):
                if len(plat.sent_chains) >= 1:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(plat.sent_chains), 1)

            # 私聊用户新消息通过全量过滤器进来（不唤醒 Bot）
            pd_mod.ProactiveActivityFilter(False).filter(FakeIncomingEvent(umo, sender_id="1001"), {})
            ok = await asyncio.wait_for(task, timeout=2.0)
            self.assertTrue(ok)
            self.assertEqual(len(plat.sent_chains), 1, f"私聊插话后剩余段仍在发: {len(plat.sent_chains)}")

            note = ctrl.build_unsent_context_note(umo)
            self.assertIsNotNone(note)
            self.assertIn("第二段", note)
            self.assertNotIn("第一段", note.split("【用户尚未看到的后续文字】")[1])

            req = ProviderRequest(prompt="用户的新问题")
            await plugin.inject_proactive_unsent_note(FakeIncomingEvent(umo, sender_id="1001"), req)
            self.assertEqual(len(req.extra_user_content_parts), 1)
            tp = req.extra_user_content_parts[-1]
            self.assertIn("<system_note>", tp.text)
            self.assertTrue(getattr(tp, "_no_save", False), f"应为 mark_as_temp（_no_save=True）片段: {tp!r}")

            # 模型产出回复后备注自动清除
            await plugin.clear_proactive_unsent_note(FakeIncomingEvent(umo, sender_id="1001"), object())
            self.assertIsNone(ctrl.build_unsent_context_note(umo))
        finally:
            plugin._proactive_ctrl.uninstall()

    async def test_group_chatter_no_interrupt_vs_atbot_merge(self):
        # 1) 普通群友闲聊（未 @Bot）不打断
        plugin = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {
            "enable": True, "proactive_min_chars": 25, "proactive_interrupt_mode": "smart"
        })
        plugin._proactive_ctrl.install()
        _stub_segments(plugin)
        plugin._pacer.compute_interval = lambda comp, ctx: 0.04 if ctx.get("seen", 0) == 0 else 0.12  # type: ignore[method-assign]
        ctx, plat = _make_core_context()
        umo = "napcat:GroupMessage:777"
        try:
            task = asyncio.create_task(ctx.send_message(umo, MessageChain([Plain("这是一段用于测试主动消息分段与插话处理的占位长文本，字数已经超过三十个字。")])))
            for _ in range(100):
                if len(plat.sent_chains) >= 1:
                    break
                await asyncio.sleep(0.005)
            pd_mod.ProactiveActivityFilter(False).filter(FakeIncomingEvent(umo, at_bot=False), {})
            ok = await asyncio.wait_for(task, timeout=3.0)
            self.assertTrue(ok)
            self.assertEqual(len(plat.sent_chains), 4, "群聊普通未@闲聊不应打断主动消息")
            self.assertIsNone(plugin._proactive_ctrl.build_unsent_context_note(umo))
        finally:
            plugin._proactive_ctrl.uninstall()

        # 2) 群里有人 @Bot：剩余段合并成 1 条立即收口，原文一字不丢
        plugin2 = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {
            "enable": True, "proactive_min_chars": 25, "proactive_interrupt_mode": "smart"
        })
        plugin2._proactive_ctrl.install()
        _stub_segments(plugin2)
        plugin2._pacer.compute_interval = lambda comp, ctx: 0.04 if ctx.get("seen", 0) == 0 else 0.25  # type: ignore[method-assign]
        ctx2, plat2 = _make_core_context()
        try:
            task = asyncio.create_task(ctx2.send_message(umo, MessageChain([Plain("这是一段用于测试主动消息分段与插话处理的占位长文本，字数已经超过三十个字。")])))
            for _ in range(100):
                if len(plat2.sent_chains) >= 1:
                    break
                await asyncio.sleep(0.005)
            pd_mod.ProactiveActivityFilter(False).filter(FakeIncomingEvent(umo, at_bot=True), {})
            ok = await asyncio.wait_for(task, timeout=3.0)
            self.assertTrue(ok)
            self.assertEqual(len(plat2.sent_chains), 2, f"@Bot 后应发 1 段已发 + 1 条合并剩余，实际 {len(plat2.sent_chains)}")
            self.assertIn("第二段", plat2.sent_chains[-1].get_plain_text())
            self.assertIn("第四段", plat2.sent_chains[-1].get_plain_text())
            self.assertIsNone(plugin2._proactive_ctrl.build_unsent_context_note(umo))
        finally:
            plugin2._proactive_ctrl.uninstall()

    async def test_wakeup_events_ignored_and_interrupt_off_mode(self):
        plugin = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {"enable": True, "proactive_interrupt_mode": "off"})
        plugin._proactive_ctrl.install()
        ctrl = plugin._proactive_ctrl
        ctrl.record_human_activity(FakeIncomingEvent("napcat:GroupMessage:777", kind="agent_wakeup"))
        self.assertEqual(ctrl._last_human_ts, {})

        # off 模式即使有人插话也不打断
        _stub_segments(plugin)
        plugin._pacer.compute_interval = lambda comp, ctx: 0.01  # type: ignore[method-assign]
        ctx, plat = _make_core_context()
        try:
            task = asyncio.create_task(ctx.send_message("napcat:FriendMessage:1001", MessageChain([Plain("这是一段用于测试主动消息分段与插话处理的占位长文本，字数已经超过三十个字。")])))
            pd_mod.ProactiveActivityFilter(False).filter(FakeIncomingEvent("napcat:FriendMessage:1001"), {})
            ok = await asyncio.wait_for(task, timeout=2.0)
            self.assertTrue(ok)
            self.assertEqual(len(plat.sent_chains), 4)
        finally:
            plugin._proactive_ctrl.uninstall()

    async def test_multi_tool_call_pacing(self):
        plugin = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {
            "enable": True, "proactive_min_chars": 25, "proactive_pace_tool_chain": True
        })
        plugin._proactive_ctrl.install()
        async def one_piece(text):
            return ["一整段不超过切分的说明文本内容，但仍超过了二十五字阈值"], False
        plugin._segment_with_jev = one_piece  # type: ignore[method-assign]

        delays: list[float] = []
        async def fake_sleep_wakeup(self, umo, delay, **kw):
            delays.append(float(delay))
            return False

        ctx, plat = _make_core_context()
        try:
            with patch.object(pd_mod.ProactiveDeliveryController, "_sleep_or_wakeup", fake_sleep_wakeup):
                t1 = "这是一段稍微长一点的提醒文字，用来测试连续两次工具调用之间的衔接打字间隔是否生效。"
                await ctx.send_message("napcat:FriendMessage:1001", MessageChain([Plain(t1)]))
                # 第一次只切 1 段：直接原样发，不 sleep
                self.assertEqual(len(plat.sent_chains), 1)
                self.assertEqual(delays, [])

                delays.clear()
                await ctx.send_message("napcat:FriendMessage:1001", MessageChain([Plain(t1)]))
                # 20s 内第二次调用：有衔接打字间隔 sleep
                self.assertEqual(len(plat.sent_chains), 2)
                self.assertTrue(len(delays) >= 1 and delays[0] > 2.0, delays)
        finally:
            plugin._proactive_ctrl.uninstall()




class VoiceReplyInterleaveStressTests(unittest.IsolatedAsyncioTestCase):
    """与真实 voice_reply Context.send_message 包装逻辑交错热重载的压力测试。"""

    def tearDown(self):
        from astrbot.core.star.context import Context as C
        st = getattr(C, "_ss_proactive_state", None)
        if isinstance(st, dict):
            for key in ("active", "base"):
                st[key] = st.get("direct_send") if key == "base" else None
            st["downstream"] = st.get("direct_send")
            C.send_message = st["direct_send"] if st.get("wrapper") is C.send_message else C.send_message
            setattr(C, "_ss_proactive_state", None)
        for k in ("_voice_reply_original_send", "_voice_reply_owner"):
            if hasattr(C, k):
                delattr(C, k)

    async def test_50_interleaved_reloads_never_recurse_with_real_voice_hook(self):
        import random
        import astrbot_plugin_voice_reply.main as vr_mod  # type: ignore

        C = CoreContext

        # 保存类原始的纯原生方法作为测试起点
        base_send = C.send_message
        C.send_message = base_send
        for k in ("_voice_reply_original_send", "_voice_reply_owner"):
            if hasattr(C, k):
                delattr(C, k)

        def make_fake_vr():
            vr = types.SimpleNamespace()
            vr._cfg = lambda k, d=None: False  # 不触发语音转换，纯透传管道测试
            async def _mvp(session, chain):
                return chain
            vr._maybe_voice_proactive = _mvp
            vr._install_send_hook = lambda: vr_mod.VoiceReply._install_send_hook(vr)
            vr._remove_send_hook = lambda: vr_mod.VoiceReply._remove_send_hook(vr)
            return vr

        fake_vr = make_fake_vr()
        active_plugin = None

        def do_smart_reload():
            nonlocal active_plugin
            if active_plugin is not None:
                active_plugin._proactive_ctrl.uninstall()
            p = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {
                "enable": True, "proactive_min_chars": 25, "typing_speed_profile": "relaxed"
            })
            p._pacer.preset = lambda: {  # type: ignore[method-assign]
                "cpm": 9000, "think_tri": (0.01, 0.02, 0.01), "tail_prob": 0.0,
                "tail_range": (0.01, 0.02), "long_discount": 1.0, "min_interval": 0.01, "max_interval": 0.02,
            }
            p._proactive_ctrl.install()
            active_plugin = p

        def do_voice_reload():
            fake_vr._remove_send_hook()
            fake_vr._install_send_hook()

        def do_voice_install():
            fake_vr._install_send_hook()

        def do_voice_remove():
            fake_vr._remove_send_hook()

        actions = [do_smart_reload, do_voice_reload, do_voice_install, do_voice_remove]
        warnings_captured: list[str] = []
        orig_warn = tpd_logger_warn = None

        import astrbot_plugin_smart_segment.proactive_delivery as real_pd
        orig_logger_warn = real_pd.logger.warning
        real_pd.logger.warning = lambda msg, *a, **k: warnings_captured.append(str(msg))

        try:
            random.seed(42)
            # 包含必现坏序：先 smart 再 voice，然后 smart reload、voice reload、smart reload...
            do_smart_reload()
            do_voice_install()
            do_smart_reload()
            do_voice_reload()

            for step in range(50):
                random.choice(actions)()
                ctx, plat = _make_core_context()
                short_ok = await asyncio.wait_for(
                    C.send_message(ctx, "napcat:GroupMessage:888", MessageChain([Plain("短提醒直接发")])), timeout=2.0
                )
                self.assertTrue(short_ok)

                long_text = "这是一条用来验证交错热重载不会递归的测试长文本，包含足够多的汉字确保触发分段与发送逻辑，保证消息能够完整送达。"
                long_ok = await asyncio.wait_for(
                    C.send_message(ctx, "napcat:GroupMessage:888", MessageChain([Plain(long_text)])), timeout=2.0
                )
                self.assertTrue(long_ok)
                # 内容完整送达（分段拼接或合并去空白后包含全部核心字符）
                total_text = "".join(c.get_plain_text() for c in plat.sent_chains)
                self.assertIn("测试长文本", total_text)
                self.assertIn("完整送达", total_text)

            self.assertEqual(
                [w for w in warnings_captured if "主动消息分段异常" in w],
                [],
                f"出现分段异常回退警告: {warnings_captured[:5]}",
            )
        finally:
            if active_plugin is not None:
                active_plugin._proactive_ctrl.uninstall()
            fake_vr._remove_send_hook()
            real_pd.logger.warning = orig_logger_warn
            C.send_message = base_send


class VoiceConversionOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_voice_reply_converts_full_proactive_text_once_without_splitting(self):
        import astrbot_plugin_voice_reply.main as vr_mod  # type: ignore
        C = CoreContext
        base_send = C.send_message
        C.send_message = base_send
        for k in ("_voice_reply_original_send", "_voice_reply_owner"):
            if hasattr(C, k):
                delattr(C, k)
        st0 = getattr(C, "_ss_proactive_state", None)
        if st0 is not None:
            setattr(C, "_ss_proactive_state", None)

        calls = []

        async def mvp(session, chain):
            calls.append(len(chain.chain))
            return MessageChain([Record(file="proactive_voice.wav")])

        fake_vr = types.SimpleNamespace(_cfg=lambda k, d=None: True, _maybe_voice_proactive=mvp)
        fake_vr._install_send_hook = lambda: vr_mod.VoiceReply._install_send_hook(fake_vr)
        fake_vr._remove_send_hook = lambda: vr_mod.VoiceReply._remove_send_hook(fake_vr)

        p = main_mod.SmartSegmentPlugin(types.SimpleNamespace(), {"enable": True, "proactive_min_chars": 25})
        p._proactive_ctrl.install()
        fake_vr._install_send_hook()  # voice 后装，外层为 voice_reply

        ctx, plat = _make_core_context()
        try:
            txt = "这是一段超过二十五字的语音提醒测试文字" * 4
            ok = await C.send_message(ctx, "napcat:FriendMessage:1001", MessageChain([Plain(txt)]))
            self.assertTrue(ok)
            self.assertEqual(len(calls), 1, "语音接管应只针对整段完整文本触发一次")
            self.assertEqual(len(plat.sent_chains), 1, "转换出的语音 Record 不应被拆成多段")
            self.assertIsInstance(plat.sent_chains[0].chain[0], Record)
        finally:
            fake_vr._remove_send_hook()
            p._proactive_ctrl.uninstall()
            st = getattr(C, "_ss_proactive_state", None)
            if isinstance(st, dict):
                delattr(C, "_ss_proactive_state")
            C.send_message = base_send


if __name__ == "__main__":
    unittest.main()
