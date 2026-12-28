# -*- coding: utf-8 -*-
"""钩子冒烟测试（V8）：用桩模块加载真实 main.py，走 on_decorating_result → _split_reply 全链路。

验证：
1. 普通回复经 _split_reply 后写入 _smart_segment_done_texts 标记；
2. 若同一批 Plain 后续进入 proactive_delivery.handle_send，守卫命中 → 原样放行、绝不二次分段/重调 Jev；
3. Jev 返回 None / 异常 / 关闭 时只输出硬边界；
4. 外网连接全禁（即使插件误开真实 HTTP 客户端也不会发出网络包）。

用法：python tests/test_hook_smoke.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import socket
import sys
import types
from pathlib import Path

_ORIG_CONNECT = socket.socket.connect


def _loopback_only(self, address):
    host = address[0] if isinstance(address, tuple) else address
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise RuntimeError(f"Network access forbidden in hook smoke test: {address!r}")
    return _ORIG_CONNECT(self, address)


socket.socket.connect = _loopback_only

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


# ---- 桩 astrbot 模块（只在未安装真实 astrbot 时注入）----
try:
    import astrbot.api  # noqa: F401
except Exception:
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
            return lambda fn: fn

        @staticmethod
        def command(*a, **k):
            return lambda fn: fn

        @staticmethod
        def custom_filter(*a, **k):
            return lambda fn: fn

        @staticmethod
        def on_llm_request(priority=0):
            return lambda fn: fn

        @staticmethod
        def on_llm_response(priority=0):
            return lambda fn: fn

    event_mod.filter = _Filter()
    mc = types.ModuleType("astrbot.api.message_components")

    class Plain:
        type = "plain"

        def __init__(self, text="", **_):
            self.text = text

    mc.Plain = Plain
    star = types.ModuleType("astrbot.api.star")

    class Context:
        pass

    class Star:
        def __init__(self, context=None, config=None):
            self.context = context
            self.config = config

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

# 以独立包名加载，避免污染真实 AstrBot 已加载的插件包名
pkg_name = "smart_segment_smoke_pkg"
pkg = types.ModuleType(pkg_name)
pkg.__path__ = [str(PLUGIN)]
sys.modules[pkg_name] = pkg

spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", PLUGIN / "main.py")
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)

Plain = main.Plain


class _FakeEvent:
    def __init__(self, text: str, private: bool = False):
        self.chain = [Plain(text)]
        self._result = types.SimpleNamespace(
            chain=self.chain,
            result_content_type=None,
            is_llm_result=lambda: True,
        )
        self.unified_msg_origin = "test:GroupMessage:123" if not private else "test:FriendMessage:123"
        self.plugins_name = None
        self._stopped = False
        self._extras: dict = {}

    def get_result(self):
        return self._result

    def is_private_chat(self):
        return False

    def is_stopped(self):
        return False

    def set_extra(self, k, v):
        self._extras[k] = v

    def get_extra(self, k, default=None):
        return self._extras.get(k, default)


BASE_CFG = {
    "enable": True,
    "enable_in_groups": True,
    "enable_in_private": True,
    "typing_interval_enabled": False,
    "proactive_segment_enabled": False,
    "structured_enabled": True,
    "tilde_merge_min_chars": 5,
    "max_cuts_per_unit": 2,
    "soft_cut_marginal_threshold": 0.50,
    "max_plan_candidates_total": 48,
    "jev_min_len": 6,
    "jev_break_timeout_ms": 1000,
    "debug_log": False,
}


def _build_plugin(cfg_override: dict, jev_scores):
    cfg = dict(BASE_CFG, **cfg_override)

    async def fake_score(text, config, *, context=None):
        if isinstance(jev_scores, Exception):
            raise jev_scores
        return jev_scores

    orig_score = main.jev_break.score_soft_cuts_async
    main.jev_break.score_soft_cuts_async = fake_score
    ctx = types.SimpleNamespace(get_config=lambda umo=None: {"platform_settings": {"segmented_reply": {"enable": True, "regex": "(?s).+"}}})
    plugin = main.SmartSegmentPlugin(ctx, cfg)
    plugin._orig_score = orig_score  # type: ignore[attr-defined]
    return plugin


def _restore(plugin):
    main.jev_break.score_soft_cuts_async = plugin._orig_score  # type: ignore[attr-defined]


def test_hook_01_hard_only_when_jev_none():
    umber = (
        "查到了，事有原型但被转发夸大串台了：加密模块 Umber Finch 在 Claude Desktop 桌面版里。"
        "不在 Claude Code 命令行里。官方工程师 Addy Osmani 在 X 上承认是部分账号的反养号、反倒卖测试，已经关掉；"
        "逆向和安装包核对也确认新版删掉了。键鼠只统计 5 秒动作次数，不记按了什么，也没查到读聊天证据。"
        "网传的 153 次查询、136 字段是离线测试的能力上限，不是每次真传这么多，真实抓包只点名了 26 项；“申专利”那段是串了别的旧闻。"
        "原始证据在 GitHub 的 LiteLoaderCC/claude-risk-control-report 仓库里。"
    )
    plugin = _build_plugin({"jev_break_enabled": True}, jev_scores=None)
    try:
        ev = _FakeEvent(umber)
        asyncio.run(plugin.split_reply(ev))
        texts = [c.text for c in ev.get_result().chain]
        assert len(texts) == 6, texts
        assert texts[1] == "不在 Claude Code 命令行里。", texts
        assert ev.get_extra("_smart_segment_done_texts") == [t.strip() for t in texts]
    finally:
        _restore(plugin)


def test_hook_02_soft_cut_with_marginal_scores_and_proactive_guard():
    txt = "今天去超市买了好多东西，累死了，你呢。明天还要早起赶车，得早点睡"
    plugin = _build_plugin({"jev_break_enabled": True}, jev_scores={0: 0.85})
    try:
        ev = _FakeEvent(txt)
        asyncio.run(plugin.split_reply(ev))
        texts = [c.text for c in ev.get_result().chain]
        # 0 号软候选「今天去超市买了好多东西，」处切开；句号硬边界另起一泡
        assert len(texts) == 3, texts
        assert texts[0] == "今天去超市买了好多东西", texts
        assert texts[1] == "累死了，你呢。", texts
        assert texts[2].startswith("明天还要早起赶车"), texts

        # 验证 proactive_delivery.handle_send 守卫：把切好的 3 个 Plain 重新装进一个 MessageChain 调 handle_send，
        # 检查它直接 _pass_through、不调用 _segment_with_jev！
        from smart_segment_smoke_pkg import proactive_delivery as pd

        ctrl = pd.ProactiveDeliveryController(plugin)
        ctrl._installed = True
        pass_calls = []

        async def fake_pass_through(orig_send, core_context, session, message_chain):
            pass_calls.append("pass")
            return True

        called_seg = []

        async def spy_segment(text):
            called_seg.append(text)
            return [text], False

        orig_handle = ctrl._pass_through
        ctrl._pass_through = fake_pass_through  # type: ignore[method-assign]
        orig_seg_method = plugin._segment_with_jev
        plugin._segment_with_jev = spy_segment  # type: ignore[method-assign]
        try:
            # 注入当前事件上下文
            import contextvars
            from astrbot.core.platform.astr_message_event import current_message_event  # type: ignore

            token = current_message_event.set(ev)
            try:
                chain_obj = types.SimpleNamespace(chain=[Plain(t) for t in texts])
                ok = asyncio.run(ctrl.handle_send(None, None, ev.unified_msg_origin, chain_obj))
                assert ok is True and pass_calls == ["pass"] and called_seg == [], (
                    f"防二次分段守卫未生效: pass={pass_calls}, seg_called={called_seg}"
                )
            finally:
                current_message_event.reset(token)
        finally:
            ctrl._pass_through = orig_handle  # type: ignore[method-assign]
            plugin._segment_with_jev = orig_seg_method  # type: ignore[method-assign]
    finally:
        _restore(plugin)


def test_hook_03_jev_exception_never_breaks_and_only_hard_cuts():
    plugin = _build_plugin({"jev_break_enabled": True}, jev_scores=RuntimeError("boom"))
    try:
        t = "今天去超市买了好多东西，累死了，你呢。明天再聊。"
        ev = _FakeEvent(t)
        asyncio.run(plugin.split_reply(ev))
        texts = [c.text for c in ev.get_result().chain]
        # 异常回退纯硬边界 → 2 条（句号处切）
        assert texts == ["今天去超市买了好多东西，累死了，你呢。", "明天再聊。"], texts
    finally:
        _restore(plugin)


def _run_tests():
    test_hook_01_hard_only_when_jev_none()
    print("OK hooks: hard_only_when_jev_none")
    test_hook_02_soft_cut_with_marginal_scores_and_proactive_guard()
    print("OK hooks: soft_cut_and_proactive_anti_double_guard")
    test_hook_03_jev_exception_never_breaks_and_only_hard_cuts()
    print("OK hooks: jev_exception_fallback_hard_only")
    print("ALL_OK (hook smoke)")


if __name__ == "__main__":
    _run_tests()
