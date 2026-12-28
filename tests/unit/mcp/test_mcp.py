"""批F F1 单测：MCP 只读面（工具清单/调用/资源/护栏；内存传输）。

说明：本仓未装 pytest-asyncio —— async 用例统一 asyncio.run 直跑。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.mcp.server import build_server
from tsov.mcp.sessions import ProjectStore

from unit._cleanup import rmtree_force


def _ws() -> Path:
    d = Path("output") / f"mcptest-{uuid.uuid4().hex[:10]}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _mk_project(ws: Path, name: str, *, tracks: int = 2, tempo: float = 123.0) -> Path:
    """最小工程：<ws>/output/<name>/score.json。"""
    root = ws / "output" / name
    root.mkdir(parents=True, exist_ok=True)
    score = Score(
        title=f"测试 {name}",
        tempo=tempo,
        tracks=[
            Track(
                name=f"t{i}",
                instrument=Instrument(program="piano", volume=1.0, effects=[]),
                notes=[Note(start=0.0, end=0.5, pitch_midi=60 + i, pitch_hz=440.0, velocity=0.8)],
            )
            for i in range(tracks)
        ],
    )
    (root / "score.json").write_text(json.dumps(score.to_dict(), ensure_ascii=False), encoding="utf-8")
    return root


@asynccontextmanager
async def _client(store: ProjectStore):
    """内存传输起 server ↔ 已 initialize 的 ClientSession。"""
    from mcp import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    server = build_server(store)
    async with create_client_server_memory_streams() as (cstreams, sstreams):
        task = asyncio.create_task(
            server.run(sstreams[0], sstreams[1], server.create_initialization_options())
        )
        try:
            async with ClientSession(cstreams[0], cstreams[1]) as session:
                await session.initialize()
                yield session
        finally:
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001 收尾吞掉取消/退出噪声
                pass


def _run(coro):
    return asyncio.run(coro)


def test_mcp_tool_surface_readonly():
    """只读面：会话层 + 只读 4；写/重/play_score/use_skill 不注册。"""
    ws = _ws()
    try:
        store = ProjectStore(ws, allow_write=False)

        async def case():
            async with _client(store) as s:
                r = await s.list_tools()
                return {t.name for t in r.tools}

        names = _run(case())
        assert {"list_projects", "open_project", "project_status"} <= names
        assert {"load_score", "list_dir", "read_text", "detect_key"} <= names
        assert not ({"edit_score", "write_notes", "remove_track", "render_wav", "export_audio"}
                    & names)
        assert "play_score" not in names and "use_skill" not in names
    finally:
        rmtree_force(ws)


def test_mcp_tool_surface_allow_write():
    """--allow-write：写 10 + 重 7 补齐；play_score 仍不暴露。"""
    ws = _ws()
    try:
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as s:
                r = await s.list_tools()
                return {t.name for t in r.tools}

        names = _run(case())
        assert {"edit_score", "set_tempo", "create_track", "write_notes", "duplicate_bars",
                "set_track_mix", "apply_effect", "apply_pattern", "remove_track", "rename_track"} <= names
        assert {"render_wav", "export_audio", "export_midi", "analyze_levels",
                "voice_to_score", "transcribe", "understand"} <= names
        assert "play_score" not in names
    finally:
        rmtree_force(ws)


def test_mcp_session_tools_and_status():
    """会话层：list/open/status 走真实工程；护栏（越界/不存在）→ isError。"""
    ws = _ws()
    try:
        _mk_project(ws, "demo-a", tracks=2, tempo=123.0)
        _mk_project(ws, "demo-b", tracks=3, tempo=140.0)
        store = ProjectStore(ws)

        async def case():
            async with _client(store) as s:
                r1 = await s.call_tool("list_projects", {})
                lst = json.loads(r1.content[0].text)
                names = {x["name"] for x in lst}
                assert {"demo-a", "demo-b"} <= names
                a = next(x for x in lst if x["name"] == "demo-a")
                assert a["tracks"] == 2 and a["notes"] == 2

                r2 = await s.call_tool("project_status", {"name": "demo-a"})
                st = json.loads(r2.content[0].text)
                assert st["tempo"] == 123.0 and st["notes_total"] == 2 and len(st["tracks"]) == 2
                assert st["tracks"][0]["name"] == "t0"

                r3 = await s.call_tool("open_project", {"name": "demo-b"})
                assert not r3.is_error and json.loads(r3.content[0].text)["tempo"] == 140.0

                r4 = await s.call_tool("project_status", {"name": "../evil"})
                assert r4.is_error and ("非法" in r4.content[0].text or "越界" in r4.content[0].text)

                r5 = await s.call_tool("project_status", {"name": "not-exist"})
                assert r5.is_error and "不存在" in r5.content[0].text

                r6 = await s.call_tool("edit_score", {"score_path": "x"})
                assert r6.is_error and "不可用" in r6.content[0].text

                return True

        assert _run(case())
    finally:
        rmtree_force(ws)


def test_mcp_resources():
    """资源：projects（静态）+ summary/score（模板）；读回可解析；未知 URI 报错。"""
    ws = _ws()
    try:
        root = _mk_project(ws, "demo-a", tracks=2)
        store = ProjectStore(ws)

        async def case():
            async with _client(store) as s:
                rs = await s.list_resources()
                assert any(str(r.uri) == "tsov://projects" for r in rs.resources)

                rt = await s.list_resource_templates()
                tmpl = {t.uri_template for t in rt.resource_templates}
                assert "tsov://projects/{name}/summary" in tmpl
                assert "tsov://projects/{name}/score" in tmpl

                r1 = await s.read_resource("tsov://projects")
                lst = json.loads(r1.contents[0].text)
                assert any(x["name"] == "demo-a" for x in lst)

                r2 = await s.read_resource("tsov://projects/demo-a/summary")
                assert json.loads(r2.contents[0].text)["tempo"] == 123.0

                r3 = await s.read_resource("tsov://projects/demo-a/score")
                assert len(json.loads(r3.contents[0].text)["tracks"]) == 2

                err = None
                try:
                    await s.read_resource("tsov://nope")
                except Exception as e:  # noqa: BLE001 服务端错误 → 客户端异常
                    err = e
                assert err is not None and "未知资源" in str(err)

                return True

        assert _run(case())
    finally:
        rmtree_force(ws)


def test_mcp_registry_read_tool():
    """注册表只读工具：load_score 经 MCP 返回同源摘要文本。"""
    ws = _ws()
    try:
        root = _mk_project(ws, "demo-a", tracks=2)
        store = ProjectStore(ws)

        async def case():
            async with _client(store) as s:
                r = await s.call_tool("load_score", {"score_path": str(root / "score.json")})
                assert not r.is_error, r.content[0].text
                text = r.content[0].text
                assert "tracks=2" in text and "测试 demo-a" in text

                r2 = await s.call_tool("load_score", {"score_path": str(root / "nope.json")})
                assert r2.is_error and "FileNotFoundError" in r2.content[0].text

                return True

        assert _run(case())
    finally:
        rmtree_force(ws)
def test_mcp_surface_f2_session_tools():
    """F2：list_history 常开；create_project/undo/redo/rollback 随 --allow-write 出现。"""
    ws = _ws()
    try:
        async def names(allow):
            store = ProjectStore(ws, allow_write=allow)
            async with _client(store) as s:
                r = await s.list_tools()
                return {t.name for t in r.tools}

        ro = _run(names(False))
        assert "list_history" in ro
        assert not ({"create_project", "undo", "redo", "rollback"} & ro)
        rw = _run(names(True))
        assert {"create_project", "undo", "redo", "rollback", "list_history"} <= rw
    finally:
        rmtree_force(ws)


def test_mcp_write_flow_undo_redo(monkeypatch):
    """写面全链：write_notes（工程名语义）→ 落盘 → undo → redo（快照窗口）。"""
    from tsov.mcp import sessions as S

    monkeypatch.setattr(S, "_web_alive", lambda: False)   # 确定性：忽略本机 8790 状态
    ws = _ws()
    try:
        _mk_project(ws, "demo-a", tracks=2)   # 初始 2 音（每轨 1）
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as s:
                r = await s.call_tool(
                    "write_notes",
                    {
                        "name": "demo-a", "track": 0, "mode": "append",
                        "notes": [
                            {"bar": 1, "grid": 1, "len": 2, "pitch_midi": 64},
                            {"bar": 1, "grid": 3, "len": 2, "note": "E4"},
                        ],
                    },
                )
                assert not r.is_error, r.content[0].text
                payload = json.loads(r.content[0].text)
                assert payload["ok"] and payload["project"] == "demo-a"

                st = json.loads((await s.call_tool("project_status", {"name": "demo-a"})).content[0].text)
                assert st["notes_total"] == 4

                u = json.loads((await s.call_tool("undo", {"name": "demo-a"})).content[0].text)
                assert u["ok"]
                st2 = json.loads((await s.call_tool("project_status", {"name": "demo-a"})).content[0].text)
                assert st2["notes_total"] == 2

                rd = json.loads((await s.call_tool("redo", {"name": "demo-a"})).content[0].text)
                assert rd["ok"]
                st3 = json.loads((await s.call_tool("project_status", {"name": "demo-a"})).content[0].text)
                assert st3["notes_total"] == 4
                return True

        assert _run(case())
    finally:
        rmtree_force(ws)


def test_mcp_write_schema_name_addressing(monkeypatch):
    """写工具 schema：score_path/output 剥掉、project 必填；rename_track 新名用 new_name。"""
    ws = _ws()
    try:
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as s:
                r = await s.list_tools()
                by = {t.name: t for t in r.tools}
                w = by["write_notes"].input_schema
                assert "score_path" not in w["properties"] and "project" in w["properties"]
                assert "notes" in w["properties"] and "compact" in w["properties"]
                assert w["required"] == ["project"]
                rt = by["rename_track"].input_schema
                assert "new_name" in rt["properties"] and "name" not in rt["properties"]
                assert rt["required"] == ["project", "track", "new_name"]
                # 只读面原样（load_score 保持 score_path 必填）
                lw = by["load_score"].input_schema
                assert "score_path" in lw["properties"]
                return True

        assert _run(case())
    finally:
        rmtree_force(ws)


def test_mcp_write_lock_alive_and_stale(monkeypatch):
    """写锁：活锁拒绝（报 pid）；陈旧锁回收；写毕释放。"""
    from tsov.mcp import sessions as S

    monkeypatch.setattr(S, "_web_alive", lambda: False)
    import subprocess
    import sys

    ws = _ws()
    holder = None
    try:
        _mk_project(ws, "demo-a", tracks=1)
        store = ProjectStore(ws, allow_write=True)
        lockf = ws / "output" / "demo-a" / ".tsov-lock"
        args = {"name": "demo-a", "notes": [{"bar": 1, "grid": 1, "len": 1, "pitch_midi": 60}]}

        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        lockf.write_text(json.dumps({"pid": holder.pid, "ts": 0, "source": "test"}), encoding="utf-8")

        async def case_locked():
            async with _client(store) as s:
                return await s.call_tool("write_notes", args)

        r1 = _run(case_locked())
        assert r1.is_error and "被占用" in r1.content[0].text

        lockf.write_text(json.dumps({"pid": 999999, "ts": 0, "source": "ghost"}), encoding="utf-8")

        async def case_stale():
            async with _client(store) as s:
                return await s.call_tool("write_notes", args)

        r2 = _run(case_stale())
        assert not r2.is_error, r2.content[0].text
        assert not lockf.exists()   # 写毕释放
    finally:
        if holder:
            holder.terminate()
        rmtree_force(ws)


def test_mcp_web_guard(monkeypatch):
    """Web 共存守卫：warn 附提示不拒；strict 直接拒绝；off 关。"""
    from tsov.mcp import sessions as S

    monkeypatch.setattr(S, "_web_alive", lambda: True)
    ws = _ws()
    try:
        _mk_project(ws, "demo-a", tracks=1)
        args = {"name": "demo-a", "notes": [{"bar": 1, "grid": 1, "len": 1, "pitch_midi": 60}]}

        async def call(store):
            async with _client(store) as s:
                return await s.call_tool("write_notes", args)

        rw = _run(call(ProjectStore(ws, allow_write=True, web_guard="warn")))
        assert not rw.is_error and "⚠" in rw.content[0].text

        rs = _run(call(ProjectStore(ws, allow_write=True, web_guard="strict")))
        assert rs.is_error and "strict" in rs.content[0].text

        monkeypatch.setattr(S, "_web_alive", lambda: False)
        ro = _run(call(ProjectStore(ws, allow_write=True, web_guard="warn")))
        assert not ro.is_error and "⚠" not in ro.content[0].text
    finally:
        rmtree_force(ws)


def test_mcp_create_project_rollback_history(monkeypatch):
    """建工程（git 基线）→ 写一笔（未提交）→ rollback HEAD 丢弃 → 历史可读。"""
    from tsov.mcp import sessions as S

    monkeypatch.setattr(S, "_web_alive", lambda: False)
    ws = _ws()
    try:
        _mk_project(ws, "src-p", tracks=2)
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as s:
                r = await s.call_tool(
                    "create_project", {"name": "mcp-roll", "source": "output/src-p/score.json"}
                )
                assert not r.is_error, r.content[0].text
                assert json.loads(r.content[0].text)["ok"]

                h = json.loads((await s.call_tool("list_history", {"name": "mcp-roll"})).content[0].text)
                assert len(h["history"]) >= 1   # 基线 commit

                r2 = await s.call_tool(
                    "write_notes",
                    {"name": "mcp-roll", "track": 0, "mode": "append",
                     "notes": [{"bar": 1, "grid": 1, "len": 2, "pitch_midi": 67}]},
                )
                assert not r2.is_error, r2.content[0].text
                st = json.loads((await s.call_tool("project_status", {"name": "mcp-roll"})).content[0].text)
                assert st["notes_total"] == 3

                rb = json.loads((await s.call_tool("rollback", {"name": "mcp-roll", "rev": "HEAD"})).content[0].text)
                assert rb["ok"] is True
                st2 = json.loads((await s.call_tool("project_status", {"name": "mcp-roll"})).content[0].text)
                assert st2["notes_total"] == 2

                dbl = await s.call_tool("create_project", {"name": "mcp-roll", "source": "output/src-p/score.json"})
                assert dbl.is_error and "已存在" in dbl.content[0].text
                return True

        assert _run(case())
    finally:
        rmtree_force(ws)
def test_mcp_png_resource(monkeypatch):
    """卷帘 PNG resource：模板可见、读回为合法 PNG blob。"""
    import base64

    ws = _ws()
    try:
        _mk_project(ws, "demo-a", tracks=2)
        store = ProjectStore(ws)

        async def case():
            async with _client(store) as s:
                rt = await s.list_resource_templates()
                tmpl = {t.uri_template for t in rt.resource_templates}
                assert "tsov://projects/{name}/render.png" in tmpl

                rr = await s.read_resource("tsov://projects/demo-a/render.png")
                c = rr.contents[0]
                assert c.mime_type == "image/png"
                png = base64.b64decode(c.blob)
                assert png[:8] == b"\x89PNG\r\n\x1a\n" and len(png) > 1000
                return True

        assert _run(case())
    finally:
        rmtree_force(ws)


def test_mcp_prompts(monkeypatch):
    """prompts：内置技能目录可达；*-knowledge 折叠不铺开；knowledge-packs + tsov://knowledge/packs 可用；未知名报错。"""
    ws = _ws()
    try:
        store = ProjectStore(ws)

        async def case():
            async with _client(store) as s:
                lp = await s.list_prompts()
                names = {p.name for p in lp.prompts}
                assert {"melody-edit", "from-scratch-compose", "transcription-diagnosis"} <= names
                assert not any(n.endswith("-knowledge") for n in names)

                rs = await s.list_resources()
                assert any(str(r.uri) == "tsov://knowledge/packs" for r in rs.resources)
                rk = json.loads((await s.read_resource("tsov://knowledge/packs")).contents[0].text)
                assert isinstance(rk["packs"], list)
                if rk["packs"]:
                    assert "knowledge-packs" in names
                    gp = await s.get_prompt("knowledge-packs")
                    idx_text = gp.messages[0].content.text
                    first_cluster = rk["packs"][0]["cluster"]
                    assert first_cluster in idx_text and "400 KB" in idx_text
                    gp_one = await s.get_prompt("knowledge-packs", arguments={"cluster": first_cluster})
                    assert first_cluster in gp_one.messages[0].content.text

                g = await s.get_prompt("melody-edit")
                text = g.messages[0].content.text
                assert "改谱" in text and "多利亚" in text

                err = None
                try:
                    await s.get_prompt("no-such-prompt")
                except Exception as e:  # noqa: BLE001
                    err = e
                assert err is not None
                return True

        assert _run(case())
    finally:
        rmtree_force(ws)


def test_mcp_knowledge_packs_folding():
    """合成技能库：0 卡包不暴露 knowledge-packs；多卡包折叠为单入口 + cluster 参数 + >400KB 提示 + 旧名兼容。"""
    from tsov.agent.skills import SkillLibrary
    from tsov.mcp.prompts import get_prompt, list_prompts

    ws = _ws()
    try:
        sdir = ws / "skills"
        kdir = ws / "knowledge" / "geyun"
        (kdir / "电子簇").mkdir(parents=True, exist_ok=True)
        (kdir / "爵士簇").mkdir(parents=True, exist_ok=True)
        sdir.mkdir(parents=True, exist_ok=True)

        (sdir / "op-skill.md").write_text("---\nname: op-skill\ndescription: 操作技能\n---\n步骤一\n", encoding="utf-8")

        # 0 个 *-knowledge：不出现 knowledge-packs
        lib_empty = SkillLibrary(dirs=[sdir])
        assert [p.name for p in list_prompts(lib=lib_empty)] == ["op-skill"]
        try:
            get_prompt("knowledge-packs", lib=lib_empty)
            raise AssertionError("0 卡包时不应暴露 knowledge-packs")
        except ValueError as exc:
            assert "未知提示词" in str(exc)

        # 2 个 *-knowledge + 其中一个 >400KB
        (kdir / "电子簇" / "电子簇-知识卡包.md").write_text("x" * 420_000, encoding="utf-8")
        (kdir / "爵士簇" / "爵士簇-知识卡包.md").write_text("small", encoding="utf-8")
        (sdir / "电子簇-knowledge.md").write_text(
            "---\nname: 电子簇-knowledge\ndescription: 电子簇 705 卡\n---\n\n"
            "- `knowledge/geyun/电子簇/电子簇-知识卡包.md`\n",
            encoding="utf-8",
        )
        (sdir / "爵士簇-knowledge.md").write_text(
            "---\nname: 爵士簇-knowledge\ndescription: 爵士簇 1599 卡\n---\n\n"
            "- `knowledge/geyun/爵士簇/爵士簇-知识卡包.md`\n"
            "- 来源：Mark Levine《The Jazz Theory Book》\n",
            encoding="utf-8",
        )

        lib = SkillLibrary(dirs=[sdir])
        prompts = list_prompts(lib=lib)
        assert [p.name for p in prompts] == ["op-skill", "knowledge-packs"]
        kp_prompt = prompts[1]
        assert kp_prompt.arguments and kp_prompt.arguments[0].name == "cluster"

        # 缺省取全簇总索引
        idx = get_prompt("knowledge-packs", lib=lib, repo_root=ws).messages[0].content.text
        assert "电子簇" in idx and "爵士簇" in idx and "Mark Levine" in idx
        assert "knowledge/geyun/电子簇/电子簇-知识卡包.md" in idx

        # 指定 cluster（含去“簇”缩写）+ >400KB 分段读警告
        one = get_prompt("knowledge-packs", {"cluster": "电子"}, lib=lib, repo_root=ws).messages[0].content.text
        assert "电子簇" in one and "400 KB" in one and "offset=1, limit=200" in one

        # 旧名直接读取向后兼容
        legacy = get_prompt("爵士簇-knowledge", lib=lib, repo_root=ws).messages[0].content.text
        assert "Mark Levine" in legacy

        # 未知簇名报错
        try:
            get_prompt("knowledge-packs", {"cluster": "金属簇"}, lib=lib, repo_root=ws)
            raise AssertionError("未知簇应报错")
        except ValueError as exc:
            assert "未知知识簇" in str(exc)
    finally:
        rmtree_force(ws)


def test_mcp_heavy_path_guard(monkeypatch):
    """重操作路径护栏：仓库外路径拒；仓库内路径过护栏（死在工具层而非护栏层）。"""
    from tsov.mcp import sessions as S

    monkeypatch.setattr(S, "_web_alive", lambda: False)
    ws = _ws()
    try:
        _mk_project(ws, "demo-a", tracks=1)
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as s:
                r = await s.call_tool(
                    "render_wav",
                    {"score_path": "output/demo-a/score.json", "out_wav": "C:/Windows/Temp/evil.wav"},
                )
                assert r.is_error and "越出仓库" in r.content[0].text

                r2 = await s.call_tool("render_wav", {"score_path": "output/demo-a/nope.json"})
                assert r2.is_error and "越出" not in r2.content[0].text
                return True

        assert _run(case())
    finally:
        rmtree_force(ws)


def test_workbench_readonly_and_control(tmp_path, monkeypatch):
    from tsov.agent import tools_compose

    calls = []
    def fake(url, **kw):
        calls.append(kw["payload"])
        return {"ok": True}

    monkeypatch.setattr(tools_compose, "_live_json_request", fake)
    monkeypatch.setenv("TSOV_WEB_URL", "http://127.0.0.1:8790")
    monkeypatch.delenv("TSOV_MCP_DISABLE_LIVE_PROXY", raising=False)
    store = ProjectStore(tmp_path, allow_write=True, web_guard="off")
    store.create_project("demo")

    async def case(write):
        async with _client(ProjectStore(tmp_path, allow_write=write)) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert ("workbench_control" in names) == write
            assert ("note_selection" in names) == write
            assert ("compare_tracks" in names) == write
            assert "workbench_status" in names
            assert "workbench_history" in names
            status = await c.call_tool("workbench_status", {"project": "demo"})
            assert not status.is_error
            history = await c.call_tool("workbench_history", {"project": "demo", "source": "agent"})
            assert not history.is_error
            spoof = await c.call_tool("workbench_status", {"project": "demo", "action": "play"})
            assert spoof.is_error
            result = await c.call_tool("workbench_control", {"project": "demo", "action": "play_range",
                                                             "start": 0, "end": 1})
            assert bool(result.is_error) != write

    asyncio.run(case(False))
    asyncio.run(case(True))
    assert [c["action"] for c in calls] == ["status", "audition_history", "status", "audition_history", "play_range"]


def test_selection_and_track_compare_via_workbench(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from tsov.agent import tools_compose
    from tsov.host import Project
    from tsov.web import create_app

    output = tmp_path / "output"
    Project.create("demo", Score(tempo=120, tracks=[
        Track(name="piano", notes=[Note(.5, 1, 60, 261.63)]),
        Track(name="strings", notes=[Note(.5, 1, 64, 329.63)])]), parent=output)
    app = create_app(output)
    monkeypatch.setenv("TSOV_WEB_URL", "http://127.0.0.1:8790")
    monkeypatch.delenv("TSOV_MCP_DISABLE_LIVE_PROXY", raising=False)
    with TestClient(app) as web:
        def local(url, **kw):
            assert url.endswith("/api/projects/demo/workbench")
            r = web.post("/api/projects/demo/workbench", json=kw["payload"])
            if not r.is_success:
                raise ValueError(r.text)
            return r.json()
        monkeypatch.setattr(tools_compose, "_live_json_request", local)
        async def case():
            async with _client(ProjectStore(tmp_path, allow_write=True, web_guard="off")) as client:
                async def invoke(tool, **kw):
                    r = await client.call_tool(tool, {"project":"demo", **kw})
                    assert not r.is_error, r.content
                    return json.loads(r.content[0].text)
                sel = await invoke("note_selection", operation="select_notes", tracks=[0,1], bars=[1,1])
                edit = await invoke("note_selection", operation="edit_notes", handle=sel["handle"],
                                    beats=-.5, velocity=.3)
                diff = await invoke("compare_tracks", action="compare", seq=edit["seq"])
                assert [r["track"] for r in diff["tracks"]] == [0,1]
                await invoke("compare_tracks", action="restore_track", track=1,
                             seq=diff["seq"], token=diff["token"])
                p = app.state.tsov.get_project("demo")
                assert [t.notes[0].start for t in p.score.tracks] == [.25,.5]
        asyncio.run(case())


def test_context_handoff_and_explicit_closeout(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from tsov import agents
    from tsov.host.project import Project
    from tsov.web import create_app

    out = tmp_path / "output"
    a = Project.create("a", Score(tracks=[Track(name="piano")]), parent=out)
    b = Project.create("b", Score(tracks=[Track(name="piano")]), parent=out)
    global_md = tmp_path / "agents-user.md"
    monkeypatch.setattr(agents, "user_agents_path", lambda: global_md)
    (a.root / "agents.md").write_text("# 本曲\n手写区保留\n", encoding="utf8")
    route = "/api/projects/a/agents"
    with TestClient(create_app(out)) as web:
        assert web.post(route + "/sync").is_success
        first = web.get(route).json()
        assert not global_md.exists()
        assert web.post(route + "/context", json={
            "action": "append", "version": first["version"], "kind": "intent",
            "text": "保护旋律", "source": "Web"}).is_success

        async def run():
            async def read(client):
                response = await client.call_tool("project_context", {"project": "a"})
                assert not response.is_error
                return json.loads(response.content[0].text)

            async def change(client, data, *, fail=False):
                response = await client.call_tool("update_project_context", data)
                assert bool(response.is_error) == fail, response.content
                if not fail:
                    return json.loads(response.content[0].text)

            async with _client(ProjectStore(tmp_path, allow_write=True, web_guard="off")) as one:
                base = await read(one)
                request = {"action": "append", "project": "a", "version": base["version"],
                           "kind": "proposal", "source": "甲", "text": "减一轨"}
                assert (await change(one, request))["appended"]
                assert not (await change(one, request))["appended"]
                await change(one, {**request, "text": "旧版本"}, fail=True)
                await change(one, {**request, "project": "b"}, fail=True)
            async with _client(ProjectStore(tmp_path, web_guard="off")) as ro:
                assert "减一轨" in (await read(ro))["project_md"]
                await change(ro, request, fail=True)
            async with _client(ProjectStore(tmp_path, allow_write=True, web_guard="off")) as two:
                current = await read(two)
                for kind, text in [("decision", "保留原轨，理由是保留衔接"), ("preference", "导出前核对峰值")]:
                    current = await change(two, {**request, "kind": kind, "text": text,
                                                 "source": "乙", "version": current["version"]})
                assert web.post(route + "/sync").is_success
                current = await read(two)
                doc = current["project_md"]
                assert doc.count("减一轨") == doc.count(agents.STATE_BEGIN) == 1
                assert all(k in doc for k in ("手写区保留", "保护旋律", "甲", "乙", "保留原轨"))
                base = {"project": "a", "version": current["version"]}
                options = await change(two, {**base, "action": "closeout"})
                assert list(options["candidates"].values()) == ["导出前核对峰值"]
                confirm = {**base, "action": "confirm", "candidate": next(iter(options["candidates"]))}
                await change(two, {**confirm, "confirmed": False}, fail=True)
                assert not global_md.exists()
                assert (await change(two, {**confirm, "confirmed": True}))["saved"]
                other = await two.call_tool("project_context", {"project": "b", "include_preferences": True})
                shared = json.loads(other.content[0].text)
                assert shared["host_preferences"] == ["导出前核对峰值"]
                assert not shared["project_md"]
                old = global_md.read_bytes()
                await change(two, {**confirm, "confirmed": True}, fail=True)
                assert not (await change(two, {**base, "action": "closeout"}))["candidates"]
                assert global_md.read_bytes() == old and "减一轨" not in old.decode()
                assert not (b.root / "agents.md").exists()
        _run(run())
