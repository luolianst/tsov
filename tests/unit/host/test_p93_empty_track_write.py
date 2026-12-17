"""P93 判别性回归：空轨写音符断链、默认 Part 长度同步、整数音高兼容与空白 create_project。"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from tsov.core.score import Instrument, Part, Score, Track, ensure_parts
from tsov.host.command import EditBatch
from tsov.mcp.server import build_server
from tsov.mcp.sessions import ProjectStore

from unit._cleanup import rmtree_force


def _ws() -> Path:
    d = Path("output") / f"p93-{uuid.uuid4().hex[:10]}"
    d.mkdir(parents=True, exist_ok=True)
    return d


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


def test_empty_track_default_part_keeps_notes_alias_on_roundtrip():
    """修复前：空轨 from_dict 后 __post_init__ 另造新列表，track.notes is not parts[0].notes。"""
    score = Score(
        title="empty",
        tempo=132.0,
        time_signature="6/8",
        tracks=[Track(name="piano", instrument=Instrument(program="piano"), notes=[])],
    )
    ensure_parts(score)
    reloaded = Score.from_dict(score.to_dict())
    tr = reloaded.tracks[0]
    assert tr.parts is not None and len(tr.parts) == 1
    assert tr.notes is tr.parts[0].notes


def test_edit_batch_add_on_empty_track_updates_part_and_preserves_extended_length():
    """空轨 EditBatch.add 落进 Part 且撑大 length；显式加长过的 Part 不被缩回。"""
    score = Score(
        title="empty",
        tempo=120.0,
        tracks=[Track(name="melody", instrument=Instrument(program="piano"), notes=[])],
    )
    ensure_parts(score)
    reloaded = Score.from_dict(score.to_dict())

    out, res = EditBatch("add-empty").add(
        "add", track=0, value={"pitch_midi": 60, "start": 0.0, "end": 1.25, "velocity": 0.8}
    ).apply(reloaded)
    assert res.ok and res.applied == 1
    persisted = Score.from_dict(out.to_dict())
    assert len(persisted.tracks[0].notes) == 1
    assert len(persisted.tracks[0].parts[0].notes) == 1
    assert persisted.tracks[0].parts[0].length == pytest.approx(1.25)

    # 显式加长到 10.0s 后再加短音符，不应把 length 缩回 1.25
    ext = Score(
        title="ext",
        tempo=120.0,
        tracks=[
            Track(
                name="melody",
                instrument=Instrument(program="piano"),
                parts=[Part(id="p1", start=0.0, length=10.0, notes=[])],
            )
        ],
    )
    out2, res2 = EditBatch("add-keep-len").add(
        "add", track=0, value={"pitch_midi": 64, "start": 0.0, "end": 0.5}
    ).apply(ext)
    assert res2.ok
    assert out2.tracks[0].parts[0].length == pytest.approx(10.0)


def test_mcp_blank_project_write_notes_duplicate_and_pattern(monkeypatch):
    """复现 Suno MCP 完整链路：空白 create_project → 建空轨 → 写音符(含整数 note/pitch) → 复制小节 → 鼓型。"""
    from tsov.mcp import sessions as S

    monkeypatch.setattr(S, "_web_alive", lambda: False)
    ws = _ws()
    try:
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as s:
                # 1. 省略 source 新建空白工程
                r_create = await s.call_tool(
                    "create_project",
                    {"project": "suno-repro", "title": "Repro", "tempo": 132, "time_signature": "6/8"},
                )
                assert not r_create.is_error, r_create.content[0].text
                created = json.loads(r_create.content[0].text)
                assert created["ok"] is True and created["source"] is None and created["tracks"] == 1

                # 2. 新建两条空轨（piano / drums）
                r_t1 = await s.call_tool(
                    "create_track", {"project": "suno-repro", "name": "piano", "instrument": "piano"}
                )
                assert not r_t1.is_error, r_t1.content[0].text
                r_t2 = await s.call_tool(
                    "create_track", {"project": "suno-repro", "name": "drums", "instrument": "drums"}
                )
                assert not r_t2.is_error, r_t2.content[0].text

                # 3. 往空轨写音符：覆盖 note=整数 / pitch=整数 / note=音名 三种写法
                r_w = await s.call_tool(
                    "write_notes",
                    {
                        "project": "suno-repro",
                        "track": "piano",
                        "notes": [
                            {"bar": 1, "grid": 1, "len": 2, "note": 50, "velocity": 0.75},
                            {"bar": 1, "grid": 3, "len": 2, "pitch": 62, "velocity": 0.8},
                            {"bar": 1, "grid": 5, "len": 2, "note": "F4", "velocity": 0.85},
                        ],
                    },
                )
                assert not r_w.is_error, r_w.content[0].text

                # 4. 复制小节 1 → 小节 2
                r_dup = await s.call_tool(
                    "duplicate_bars",
                    {
                        "project": "suno-repro",
                        "track": "piano",
                        "src_start_bar": 1,
                        "src_end_bar": 1,
                        "dest_start_bar": 2,
                    },
                )
                assert not r_dup.is_error, r_dup.content[0].text

                # 5. 往空鼓轨铺鼓型
                r_pat = await s.call_tool(
                    "apply_pattern",
                    {
                        "project": "suno-repro",
                        "track": "drums",
                        "pattern": "wotaiko_drums_base",
                        "start_bar": 1,
                        "bars": 2,
                    },
                )
                assert not r_pat.is_error, r_pat.content[0].text

        asyncio.run(case())

        saved = json.loads((ws / "output" / "suno-repro" / "score.json").read_text(encoding="utf-8"))
        piano = next(t for t in saved["tracks"] if t["name"] == "piano")
        drums = next(t for t in saved["tracks"] if t["name"] == "drums")
        assert len(piano["notes"]) == 6
        assert len(piano["parts"][0]["notes"]) == 6
        assert piano["parts"][0]["length"] > 2.0
        assert len(drums["notes"]) == 22
        assert len(drums["parts"][0]["notes"]) == 22
        assert drums["parts"][0]["length"] > 2.0
    finally:
        rmtree_force(ws)
