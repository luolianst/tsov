"""list_sources 双通道单测：agent 工具直调 + MCP 服务端检索→mount_source 串联闭环。"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from tsov.agent.tools_compose import tool_list_sources
from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.mcp.server import build_server
from tsov.mcp.sessions import ProjectStore
from tsov.sources import Source, SourceLibrary
from tsov.web import create_app

from unit._cleanup import rmtree_force


def _ws() -> Path:
    d = Path("output") / f"mcpsrc-{uuid.uuid4().hex[:10]}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _seed_library(ws: Path) -> tuple[Path, Path]:
    sfz_file = ws / "vpo" / "cello-sustain.sfz"
    sfz_file.parent.mkdir(parents=True, exist_ok=True)
    sfz_file.write_text("<region> sample=a.wav key=60\n", encoding="utf-8")

    vst_file = ws / "plugins" / "Vital.vst3"
    vst_file.parent.mkdir(parents=True, exist_ok=True)
    vst_file.write_bytes(b"fake-vst3")

    src_path = ws / "sources.json"
    lib = SourceLibrary(path=src_path, roots=[])
    lib.sources = {
        "sfz:1111222233334444": Source(
            id="sfz:1111222233334444",
            kind="sfz",
            name="cello-sustain",
            path=str(sfz_file),
            tags=["strings", "vpo"],
            favorite=True,
        ),
        "vst3:file-aaaabbbbccccdddd": Source(
            id="vst3:file-aaaabbbbccccdddd",
            kind="vst3",
            name="Vital",
            path=str(vst_file),
            tags=["synth"],
        ),
        "vst3:missing-deadbeef": Source(
            id="vst3:missing-deadbeef",
            kind="vst3",
            name="MissingSynth",
            path=str(ws / "plugins" / "Missing.vst3"),
            missing=True,
        ),
    }
    lib.save()
    return src_path, sfz_file


def _mk_project(ws: Path, name: str) -> Path:
    root = ws / "output" / name
    root.mkdir(parents=True, exist_ok=True)
    score = Score(
        title="src-test",
        tempo=120.0,
        tracks=[
            Track(
                name="melody",
                instrument=Instrument(program="piano", volume=0.9, effects=[]),
                notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
            )
        ],
    )
    (root / "score.json").write_text(
        json.dumps(score.to_dict(), ensure_ascii=False), encoding="utf-8"
    )
    return root


@asynccontextmanager
async def _client(store: ProjectStore):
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
            except BaseException:  # noqa: BLE001
                pass


def test_tool_list_sources_filters_and_guards(monkeypatch):
    ws = _ws()
    try:
        src_path, _ = _seed_library(ws)
        monkeypatch.setenv("TSOV_SOURCES_PATH", str(src_path))

        # 默认跳过 missing，返回汇总与有效条目
        data = json.loads(tool_list_sources({}))
        assert data["summary"]["total"] == 3
        assert data["summary"]["missing"] == 1
        assert data["matched"] == 2
        assert {it["id"] for it in data["items"]} == {
            "sfz:1111222233334444",
            "vst3:file-aaaabbbbccccdddd",
        }

        # include_missing=True 可显式查看缺失项
        all_data = json.loads(tool_list_sources({"include_missing": True}))
        assert all_data["matched"] == 3

        # kind + query 过滤
        sfz_data = json.loads(tool_list_sources({"kind": "sfz", "query": "cello"}))
        assert sfz_data["matched"] == 1
        assert sfz_data["items"][0]["id"] == "sfz:1111222233334444"

        # favorites_only + limit
        fav_data = json.loads(tool_list_sources({"favorites_only": True, "limit": 1}))
        assert fav_data["returned"] == 1
        assert fav_data["items"][0]["favorite"] is True

        # 非法 kind / limit 明确报错
        with pytest.raises(ValueError, match="kind 非法"):
            tool_list_sources({"kind": "au"})
        with pytest.raises(ValueError, match="limit 非法"):
            tool_list_sources({"limit": "oops"})
    finally:
        rmtree_force(ws)


def test_mcp_list_sources_readonly_and_mount_chain(monkeypatch):
    """MCP 双通道：只读模式可见 list_sources；写模式串联 list_sources → mount_source 落谱。"""
    ws = _ws()
    try:
        src_path, sfz_file = _seed_library(ws)
        proj_root = _mk_project(ws, "demo")
        monkeypatch.setenv("TSOV_SOURCES_PATH", str(src_path))

        # 1. 只读面包含 list_sources 且可调用
        ro_store = ProjectStore(ws, allow_write=False)

        async def case_ro():
            async with _client(ro_store) as s:
                tools = {t.name for t in (await s.list_tools()).tools}
                assert "list_sources" in tools
                res = await s.call_tool("list_sources", {"query": "Vital", "kind": "vst3"})
                assert not res.is_error
                return json.loads(res.content[0].text)

        ro_out = asyncio.run(case_ro())
        assert ro_out["matched"] == 1
        assert ro_out["items"][0]["name"] == "Vital"

        # 2. 写模式串联 list_sources → mount_source（命令层闭环）
        rw_store = ProjectStore(ws, allow_write=True)

        async def case_rw():
            async with _client(rw_store) as s:
                res = await s.call_tool("list_sources", {"query": "cello", "kind": "sfz"})
                assert not res.is_error
                sid = json.loads(res.content[0].text)["items"][0]["id"]
                mres = await s.call_tool(
                    "mount_source",
                    {"project": "demo", "track": "melody", "source_id": sid},
                )
                assert not mres.is_error
                return sid

        mounted_id = asyncio.run(case_rw())
        saved = json.loads((proj_root / "score.json").read_text(encoding="utf-8"))
        inst = saved["tracks"][0]["instrument"]
        assert inst["source_id"] == mounted_id
        assert inst["program"] == f"sfz:{sfz_file}"
    finally:
        rmtree_force(ws)


def test_sources_contract_web_agent_and_host_share_ids_paths_roots_and_missing(monkeypatch, tmp_path):
    """P76：同一 sources.json 在宿主、Web 与 MCP 读回相同音源身份和目录元数据。"""
    from fastapi.testclient import TestClient
    from tsov.host.project import Project

    ws = tmp_path / "contract"
    try:
        src_path, _ = _seed_library(ws)
        roots = [str(ws / "vpo"), str(ws / "plugins")]
        host_library = SourceLibrary(src_path)
        host_library.roots = roots
        missing_id = "vst3:missing-deadbeef"
        host_library.get(missing_id).favorite = True
        project = Project.create("demo", Score(tracks=[
            Track(name="lead", instrument=Instrument(program="piano", source_id=missing_id))
        ]), parent=ws / "output")
        before = (project.root / "score.json").read_bytes()
        for source in host_library.sources.values():
            source.root = roots[0] if str(source.path).startswith(roots[0]) else roots[1]
        host_library.save()
        monkeypatch.setenv("TSOV_SOURCES_PATH", str(src_path))

        async def read_mcp():
            async with _client(ProjectStore(ws)) as client:
                result = await client.call_tool("list_sources", {"include_missing": True})
                assert not result.is_error, result.content
                return json.loads(result.content[0].text)

        with TestClient(create_app(ws / "output")) as web:
            web_data = web.get("/api/sources").json()
            agent_data = asyncio.run(read_mcp())
            assert agent_data["summary"]["roots"] == web_data["summary"]["roots"] == host_library.roots
            host_rows = {source.id: source.to_dict() for source in host_library.sources.values()}
            web_rows = {source["id"]: source for source in web_data["sources"]}
            agent_rows = {source["id"]: source for source in agent_data["items"]}
            assert agent_rows.keys() == web_rows.keys() == host_rows.keys()
            for source_id, host_source in host_rows.items():
                web_source = web_rows[source_id]
                agent_source = agent_rows[source_id]
                assert {key: web_source[key] for key in ("path", "root", "missing")} == {
                    key: host_source[key] for key in ("path", "root", "missing")}
                assert {key: agent_source[key] for key in ("path", "root", "missing")} == {
                    key: host_source[key] for key in ("path", "root", "missing")}

            assert host_rows[missing_id]["missing"] is True
            relink_path = ws / "plugins" / "Relinked.vst3"
            relink_path.write_bytes(b"fake-relinked-vst3")
            relink = web.post("/api/sources/relink", json={"source_id": missing_id, "path": str(relink_path)})
            assert relink.status_code == 200, relink.text
            assert relink.json()["source"]["id"] == missing_id
            assert relink.json()["source"]["missing"] is False

            host_after = SourceLibrary(src_path).get(missing_id).to_dict()
            web_after = {row["id"]: row for row in web.get("/api/sources").json()["sources"]}[missing_id]
            agent_after = {row["id"]: row for row in asyncio.run(read_mcp())["items"]}[missing_id]
            for row in (host_after, web_after, agent_after):
                assert row["id"] == missing_id and row["root"] == roots[1]
                assert row["path"] == str(relink_path.resolve())
                assert row["missing"] is False
                assert row["favorite"] is True
            assert (project.root / "score.json").read_bytes() == before
            assert Project.open(project.root).score.tracks[0].instrument.source_id == missing_id
    finally:
        rmtree_force(ws)
