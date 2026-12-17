"""P0 A5：MCP 写面（project 寻址 / rename_track / 外部改动重载 / ok=False → isError）。"""

from __future__ import annotations

import json
import time

from tsov.mcp.sessions import ProjectStore

from unit._cleanup import rmtree_force
from unit.mcp.test_mcp import _client, _mk_project, _run, _ws


def test_rename_track_uses_new_name():
    ws = _ws()
    try:
        _mk_project(ws, "demo-a", tracks=2)
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as s:
                r = await s.call_tool("rename_track", {"project": "demo-a", "track": 0, "new_name": "Lead"})
                assert r.is_error is False, r.content[0].text
                st = json.loads((await s.call_tool("project_status", {"project": "demo-a"})).content[0].text)
                assert st["tracks"][0]["name"] == "Lead"
                return True

        assert _run(case())
    finally:
        rmtree_force(ws)


def test_total_failure_returns_is_error():
    """无改动的写：apply_score ok=False/applied=0 → 工具回执 isError=True。"""
    ws = _ws()
    try:
        _mk_project(ws, "demo-a", tracks=1, tempo=123.0)
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as s:
                r = await s.call_tool("set_tempo", {"project": "demo-a", "tempo": 123.0})
                assert r.is_error is True
                assert "未写入" in r.content[0].text
                return True

        assert _run(case())
    finally:
        rmtree_force(ws)


def test_store_reloads_after_external_change():
    """MCP 缓存对象在 score.json 被外部改过后必须重载（防旧对象覆盖）。"""
    ws = _ws()
    try:
        root = _mk_project(ws, "demo-a", tracks=1, tempo=123.0)
        store = ProjectStore(ws, allow_write=True)
        p1 = store.get_project("demo-a")
        assert p1.score.title == "测试 demo-a"

        time.sleep(0.01)
        data = json.loads((root / "score.json").read_text(encoding="utf-8"))
        data["title"] = "外部改过的标题"
        (root / "score.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        p2 = store.get_project("demo-a")
        assert p2 is not p1
        assert p2.score.title == "外部改过的标题"

        async def case():
            async with _client(store) as s:
                r = await s.call_tool("set_tempo", {"project": "demo-a", "tempo": 140.0})
                assert r.is_error is False, r.content[0].text
                return True

        assert _run(case())
        after = json.loads((root / "score.json").read_text(encoding="utf-8"))
        assert after["title"] == "外部改过的标题"   # 写操作基于新内容，不覆盖标题
        assert after["tempo"] == 140.0
    finally:
        rmtree_force(ws)


def test_mcp_async_offload_and_same_project_write_serialization(monkeypatch):
    """MCP 调度放进线程池：慢工具不阻塞快查询；同进程多线程写同工程不会互删 .tsov-lock。"""
    import asyncio
    import threading
    from tsov.agent import tools_compose as tc

    ws = _ws()
    try:
        root = _mk_project(ws, "demo-a", tracks=2, tempo=120.0)
        store = ProjectStore(ws, allow_write=True)
        order: list[str] = []
        entered = asyncio.Event()
        release = threading.Event()
        loop = None

        def slow_analyze(args):  # noqa: ARG001
            order.append("slow_start")
            assert loop is not None
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=5.0), "快查询被事件循环阻塞导致超时"
            order.append("slow_end")
            return "slow-ok"

        monkeypatch.setattr(tc, "tool_analyze_levels", slow_analyze)

        async def case():
            nonlocal loop
            loop = asyncio.get_running_loop()
            async with _client(store) as s:
                t_slow = asyncio.create_task(
                    s.call_tool("analyze_levels", {"score_path": str(root / "score.json")})
                )
                await entered.wait()
                r_fast = await s.call_tool("project_status", {"project": "demo-a"})
                order.append("fast_done")
                release.set()
                r_slow = await t_slow
                assert r_fast.is_error is False
                assert r_slow.is_error is False and "slow-ok" in r_slow.content[0].text
                # 快查询必须在慢工具结束前返回（证明事件循环未被同步阻塞）
                assert order == ["slow_start", "fast_done", "slow_end"], order

                # 并发写同一工程两轨：锁串行化不报竞争错、两轨修改都落盘
                r1, r2 = await asyncio.gather(
                    s.call_tool("set_track_mix", {"project": "demo-a", "track": 0, "volume": 0.4}),
                    s.call_tool("set_track_mix", {"project": "demo-a", "track": 1, "volume": 0.6}),
                )
                assert r1.is_error is False and r2.is_error is False, (r1.content[0].text, r2.content[0].text)
                return True

        assert _run(case())
        saved = json.loads((root / "score.json").read_text(encoding="utf-8"))
        assert saved["tracks"][0]["instrument"]["volume"] == 0.4
        assert saved["tracks"][1]["instrument"]["volume"] == 0.6
    finally:
        rmtree_force(ws)


def test_session_tools_still_accept_legacy_name():
    """旧客户端传 name 仍可用（迁移期兼容）。"""
    ws = _ws()
    try:
        _mk_project(ws, "demo-a", tracks=1)
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as s:
                r = await s.call_tool("project_status", {"name": "demo-a"})
                assert r.is_error is False
                assert json.loads(r.content[0].text)["name"] == "demo-a"
                return True

        assert _run(case())
    finally:
        rmtree_force(ws)
