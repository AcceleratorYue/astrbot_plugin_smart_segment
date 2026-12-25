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
        if hasattr(CoreContext, "_ss_proactive_orig_send_message"):
            CoreContext.send_message = CoreContext._ss_proactive_orig_send_message
            setattr(CoreContext, "_ss_proactive_wrapped", False)
        pd_mod._ACTIVE_CONTROLLER = None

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


if __name__ == "__main__":
    unittest.main()
