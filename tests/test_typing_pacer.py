#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""拟人打字发送间隔（TypingPacer）单元与核心流水线集成测试。"""

from __future__ import annotations

import asyncio
import statistics
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
PLUGINS_DIR = ROOT.parent
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))

import importlib.util  # noqa: E402

from astrbot.core.message.components import At, Face, Image, Plain, Record  # noqa: E402
from astrbot.core.message.message_event_result import (  # noqa: E402
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.pipeline.respond.stage import RespondStage  # noqa: E402
from astrbot.core.star.plugin_service import PluginServiceRegistry  # noqa: E402
from astrbot.core.star.star import StarMetadata  # noqa: E402
from astrbot.core.utils.plugin_scope import plugin_scope  # noqa: E402


def _load_pkg_main():
    pkg_name = "astrbot_plugin_smart_segment"
    if pkg_name not in sys.modules or not hasattr(sys.modules[pkg_name], "__path__"):
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(ROOT)]
        sys.modules[pkg_name] = pkg
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT / "main.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


main_mod = _load_pkg_main()


class FakeTrace:
    def record(self, *args, **kwargs):
        pass


class FakeEvent:
    def __init__(
        self,
        chain: list,
        *,
        llm: bool = True,
        group: bool = True,
        extras: dict | None = None,
        private_after_send: bool = False,
    ):
        ctype = ResultContentType.LLM_RESULT if llm else ResultContentType.GENERAL_RESULT
        self._result = MessageEventResult(chain=chain, result_content_type=ctype)
        self._extras = dict(extras or {})
        self._group = group
        self.sent: list[list] = []
        self.sent_lengths: list[int] = []
        self._stopped = False
        self.plugins_name = None
        self.trace = FakeTrace()

    def get_result(self):
        return self._result

    def clear_result(self):
        self._result.chain = []

    def get_platform_name(self):
        return "aiocqhttp"

    def get_sender_name(self):
        return "tester"

    def get_sender_id(self):
        return "10001"

    def _outline_chain(self, chain):
        return " ".join(str(getattr(c, "text", "") or "") for c in chain)

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def is_stopped(self):
        return self._stopped

    def is_private_chat(self):
        return not self._group

    async def send(self, chain):
        comps = list(getattr(chain, "chain", []) or [])
        self.sent.append(comps)
        # 计算本条发送里的正文字数
        text_len = sum(len(getattr(c, "text", "") or "") for c in comps)
        self.sent_lengths.append(text_len)


def _make_stage() -> RespondStage:
    stage = RespondStage.__new__(RespondStage)
    stage.platform_settings = {
        "reply_with_mention": False,
        "reply_with_quote": False,
        "path_mapping": [],
        "segmented_reply": {
            "enable": True,
            "only_llm_result": True,
            "interval_method": "log",
            "interval": "3,5",
            "log_base": 2.8,
            "words_count_threshold": 150,
            "regex": "(?s).+",
            "split_words": [],
            "content_cleanup_rule": "",
        },
    }
    stage.reply_with_mention = False
    stage.reply_with_quote = False
    stage.enable_seg = True
    stage.only_llm_result = True
    stage.interval_method = "log"
    stage.log_base = 2.8
    stage.interval = [3.0, 5.0]
    return stage


class FakeCtx:
    def __init__(self, service=None):
        self.service = service

    def get_config(self, umo=None):
        return {"platform_settings": {"segmented_reply": {"enable": True, "regex": "(?s).+"}}}


class TypingPacerTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        # 确保任何测试结束后核心方法都被完整还原
        if hasattr(RespondStage, "_ss_pacer_orig_process"):
            RespondStage.process = RespondStage._ss_pacer_orig_process
            RespondStage._calc_comp_interval = RespondStage._ss_pacer_orig_calc_interval
            setattr(RespondStage, "_ss_pacer_wrapped", False)
        sys.modules["astrbot_plugin_smart_segment.typing_pacer"]._ACTIVE_PACER = None

    async def test_install_uninstall_restores_originals(self):
        orig_process = RespondStage.process
        orig_calc = RespondStage._calc_comp_interval

        p1 = main_mod.SmartSegmentPlugin(FakeCtx(), {"enable": True, "typing_interval_enabled": True})
        self.assertTrue(p1._pacer.install())
        self.assertIsNot(RespondStage.process, orig_process)

        # 模拟热重载未正确先卸载的旧实例残留：直接装 p2，也不得叠加包装
        p2 = main_mod.SmartSegmentPlugin(FakeCtx(), {"enable": True, "typing_interval_enabled": True})
        self.assertTrue(p2._pacer.install())
        p1._pacer.uninstall()  # 旧实例后卸载也不应破坏新实例挂载
        self.assertIsNot(RespondStage.process, orig_process)
        p2._pacer.uninstall()
        self.assertIs(RespondStage.process, orig_process)
        self.assertIs(RespondStage._calc_comp_interval, orig_calc)

        # 走完整 initialize()/terminate() 生命周期同样干净
        reg = PluginServiceRegistry()
        meta = StarMetadata(author="AcceleratorYue", name="astrbot_plugin_smart_segment", version=main_mod.VERSION)
        p3 = main_mod.SmartSegmentPlugin(FakeCtx(reg), {"enable": True, "typing_interval_enabled": True})
        with plugin_scope(meta.plugin_id), reg._lifecycle(meta):
            await p3.initialize()
        self.assertIsNot(RespondStage.process, orig_process)
        handle = await reg.require("acceleratoryue/astrbot_plugin_smart_segment", "smart-segment", timeout=0)
        self.assertIsInstance(await handle.segment_text("今天去超市买了好多东西，累死了，你呢"), list)
        await p3.terminate()
        self.assertIs(RespondStage.process, orig_process)
        self.assertIs(RespondStage._calc_comp_interval, orig_calc)

    async def _run_pipeline(self, event: FakeEvent, stage: RespondStage) -> list[float]:
        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def fake_sleep(seconds):
            sleeps.append(float(seconds))
            await real_sleep(0)  # 让出事件循环验证并发隔离，但零墙钟等待

        respond_mod = sys.modules[RespondStage.__module__]
        with (
            patch("asyncio.sleep", side_effect=fake_sleep),
            patch.object(respond_mod, "logger"),
            patch.object(respond_mod, "call_event_hook", new=AsyncMock(return_value=False)),
        ):
            await stage.process(event)
        return sleeps

    async def test_real_pipeline_relaxed_pacing_and_first_bubble(self):
        p = main_mod.SmartSegmentPlugin(FakeCtx(), {"enable": True, "typing_interval_enabled": True, "typing_speed_profile": "relaxed"})
        p._pacer.install()
        try:
            stage = _make_stage()
            for _ in range(30):
                ev = FakeEvent([Plain("第一句开场"), Plain("第二句稍微长一点点"), Plain("第三句")])
                sleeps = await self._run_pipeline(ev, stage)
                self.assertEqual(len(sleeps), 3)
                self.assertTrue(0.2 <= sleeps[0] <= 0.8, f"首条应微顿 0.2~0.8s，实测 {sleeps[0]}")
                self.assertTrue(all(2.2 <= s <= 22.0 for s in sleeps[1:]), sleeps)
            # 第 1 条之后的文本按字数递增（统计均值）
            d9 = []
            d25 = []
            for _ in range(500):
                ctx = {"seen": 1, "scale": 1.0}
                d9.append(p._pacer.compute_interval(Plain("字" * 9), ctx))
                ctx2 = {"seen": 1, "scale": 1.0}
                d25.append(p._pacer.compute_interval(Plain("字" * 25), ctx2))
            self.assertTrue(5.6 <= statistics.mean(d9) <= 7.4, f"9字均值异常: {statistics.mean(d9)}")
            self.assertTrue(10.0 <= statistics.mean(d25) <= 13.5, f"25字均值异常: {statistics.mean(d25)}")
        finally:
            p._pacer.uninstall()

    async def test_non_llm_result_falls_back_to_builtin(self):
        p = main_mod.SmartSegmentPlugin(FakeCtx(), {"enable": True, "typing_interval_enabled": True})
        p._pacer.install()
        try:
            stage = _make_stage()
            ev = FakeEvent([Plain("a"), Plain("b")], llm=False)  # only_llm_result=True -> 内置整链发出，不 sleep
            sleeps = await self._run_pipeline(ev, stage)
            self.assertEqual(sleeps, [])
            self.assertEqual(len(ev.sent), 1)

            # 内置 log 模式对照：仅当非 LLM 且 only_llm_result=False 时也走内置 log 间隔
            stage.only_llm_result = False
            ev2 = FakeEvent([Plain("一二三四五六"), Plain("七八九十")], llm=False)
            sleeps2 = await self._run_pipeline(ev2, stage)
            # 内置 log(7, 2.8) ≈ 1.89~2.39s，明显小于拟人打字间隔
            self.assertEqual(len(sleeps2), 2)
            self.assertTrue(sleeps2[0] < 3.0, sleeps2)
        finally:
            p._pacer.uninstall()

    async def test_non_text_component_ranges(self):
        p = main_mod.SmartSegmentPlugin(FakeCtx(), {"enable": True, "typing_interval_enabled": True})
        p._pacer.install()
        try:
            stage = _make_stage()
            img_comp = Image(file="test.png")
            face_comp = Face(id=1)
            voice_comp = Record(file="test.wav")
            ev = FakeEvent([Plain("来看这个"), img_comp, face_comp, voice_comp])
            sleeps = await self._run_pipeline(ev, stage)
            self.assertEqual(len(sleeps), 4)
            self.assertTrue(0.2 <= sleeps[0] <= 0.8, sleeps)
            self.assertTrue(2.5 <= sleeps[1] <= 4.8, f"图片间隔 {sleeps[1]}")
            self.assertTrue(0.8 <= sleeps[2] <= 1.6, f"小表情间隔 {sleeps[2]}")
            self.assertTrue(0.5 <= sleeps[3] <= 1.2, f"语音间隔 {sleeps[3]}")
        finally:
            p._pacer.uninstall()

    async def test_habitat_biorhythm_and_emergency_coupling(self):
        p = main_mod.SmartSegmentPlugin(FakeCtx(), {"enable": True, "typing_interval_enabled": True, "typing_speed_profile": "relaxed", "typing_habitat_sync": True})
        p._pacer.install()
        try:
            stage = _make_stage()

            async def avg_second_sleep(phase=None, urgent=False) -> float:
                extras = {}
                if phase:
                    extras["_habitat_biorhythm_phase"] = phase
                if urgent:
                    extras["_habitat_is_emergency_or_task"] = True
                vals = []
                for _ in range(400):
                    ev = FakeEvent([Plain("第一句"), Plain("十二个字左右的普通闲聊句子测试")], extras=extras)
                    sleeps = await self._run_pipeline(ev, stage)
                    vals.append(sleeps[1])
                return statistics.mean(vals)

            sleepy = await avg_second_sleep("deep_sleep")
            clear = await avg_second_sleep("morning_clear")
            urgent = await avg_second_sleep("deep_sleep", urgent=True)
            normal = await avg_second_sleep(None)

            self.assertGreater(sleepy, normal * 1.15, f"深睡应明显更慢: sleepy={sleepy:.2f}, normal={normal:.2f}")
            self.assertLess(clear, normal, f"晨间清醒应更快: clear={clear:.2f}, normal={normal:.2f}")
            self.assertLess(urgent, sleepy * 0.65, f"紧急任务应压过深睡困倦: urgent={urgent:.2f}, sleepy={sleepy:.2f}")
        finally:
            p._pacer.uninstall()

    async def test_concurrent_sessions_context_isolation(self):
        p = main_mod.SmartSegmentPlugin(FakeCtx(), {"enable": True, "typing_interval_enabled": True})
        p._pacer.install()
        respond_mod = sys.modules[RespondStage.__module__]
        real_sleep = asyncio.sleep
        sleeps_by_task: dict[int, list[float]] = {}

        async def fake_sleep(seconds):
            t = asyncio.current_task()
            if t is not None:
                sleeps_by_task.setdefault(id(t), []).append(float(seconds))
            await real_sleep(0)

        stage = _make_stage()
        events = [
            FakeEvent([Plain(f"会话{i}首句"), Plain(f"会话{i}第二句"), Plain(f"会话{i}第三句")])
            for i in range(20)
        ]
        try:
            with (
                patch("asyncio.sleep", side_effect=fake_sleep),
                patch.object(respond_mod, "logger"),
                patch.object(respond_mod, "call_event_hook", new=AsyncMock(return_value=False)),
            ):
                tasks = [asyncio.create_task(stage.process(ev)) for ev in events]
                await asyncio.gather(*tasks)
            sleep_lists = [sleeps_by_task[id(t)] for t in tasks]
            self.assertEqual(len(sleep_lists), 20)
            for sleeps in sleep_lists:
                self.assertEqual(len(sleeps), 3)
                self.assertTrue(0.2 <= sleeps[0] <= 0.8, f"并发串台: {sleeps}")
                self.assertTrue(all(2.2 <= s <= 22.0 for s in sleeps[1:]), sleeps)
        finally:
            p._pacer.uninstall()

    async def test_plugin_disable_pacing_keeps_builtin(self):
        p = main_mod.SmartSegmentPlugin(FakeCtx(), {"enable": True, "typing_interval_enabled": False})
        # typing_interval_enabled=False 时不安装（模拟 initialize 分支）
        self.assertFalse(p._bool("typing_interval_enabled", True))
        # 即便手动安装，should_pace 为 False 也走内置
        p._pacer.install()
        try:
            stage = _make_stage()
            ev = FakeEvent([Plain("六字的文本"), Plain("八字左右的文本")])
            sleeps = await self._run_pipeline(ev, stage)
            self.assertEqual(len(sleeps), 2)
            self.assertTrue(sleeps[0] < 2.5 and sleeps[1] < 2.5, sleeps)
        finally:
            p._pacer.uninstall()


async def _async_false():
    return False


if __name__ == "__main__":
    unittest.main()
