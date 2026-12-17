from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import numpy as np
import pytest
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession

from tsov.core.notes import Note
from tsov.core.score import Effect, Instrument, Score, Track
from tsov.host.effect import EffectChain, capture_vst3_effect_state
from tsov.mcp.server import build_server
from tsov.mcp.sessions import ProjectStore
from tsov.preset_cards import PresetCard, PresetCardError, PresetCardLibrary
from tsov.sources import SourceLibrary
from tsov.webapp.app import create_app


@asynccontextmanager
async def _mcp_client(store: ProjectStore):
    c2s_w, c2s_r = anyio.create_memory_object_stream(64)
    s2c_w, s2c_r = anyio.create_memory_object_stream(64)
    server = build_server(store)
    init_opts = server.create_initialization_options()

    async def _srv():
        await server.run(c2s_r, s2c_w, init_opts)

    async with anyio.create_task_group() as tg:
        tg.start_soon(_srv)
        try:
            async with ClientSession(s2c_r, c2s_w) as session:
                await session.initialize()
                yield session
        finally:
            tg.cancel_scope.cancel()


def _run(coro):
    return asyncio.run(coro)


def _find_tal_chorus_source_id() -> str:
    slib = SourceLibrary()
    for s in slib.sources.values():
        if s.kind == "vst3" and not s.missing and "tal-chorus" in s.name.lower():
            return s.id
    pytest.skip("sources.json 未就位 TAL-Chorus-LX")


def _find_dexed_source_id() -> str:
    slib = SourceLibrary()
    for s in slib.sources.values():
        if s.kind == "vst3" and not s.missing and "dexed" in s.name.lower():
            return s.id
    pytest.skip("sources.json 未就位 Dexed")


def _seed_workspace(ws: Path, name: str, score: Score) -> Path:
    proj_dir = ws / "output" / name
    proj_dir.mkdir(parents=True, exist_ok=True)
    sp = proj_dir / "score.json"
    sp.write_text(json.dumps(score.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return sp


def test_preset_card_library_crud_blob_and_safety(tmp_path, monkeypatch):
    monkeypatch.setenv("TSOV_PRESETS_DIR", str(tmp_path / "presets"))
    lib = PresetCardLibrary()

    card = PresetCard(
        card_id="tal-warm-01",
        name="TAL 温暖合唱",
        role="effect",
        plugin_cid="vst3:path-2a5cb92e9ceb5fb3",
        plugin_name="TAL-Chorus-LX",
        effect_type="vst3",
        param_diff={"chorus_1": True, "dry_wet": 0.45},
        tags=["chorus", "warm"],
        notes="test note",
    )
    saved = lib.save_card(card, blob_bytes=b"FAKE_STATE_BYTES", blob_ext=".rawstate")
    assert saved.base_preset is not None
    blob_p = lib.resolve_blob_path(saved)
    assert blob_p is not None and blob_p.read_bytes() == b"FAKE_STATE_BYTES"

    got = lib.get("tal-warm-01")
    assert got.param_diff["dry_wet"] == 0.45
    assert len(lib.list_cards(query="温暖")) == 1
    assert len(lib.list_cards(tag="warm")) == 1

    # 跨插件 CID 失配报错
    with pytest.raises(PresetCardError, match="不匹配"):
        lib.check_compatibility(got, role="effect", effect_type="vst3", plugin_cid="vst3:other")

    # 非法 card_id 越界防护
    with pytest.raises(PresetCardError, match="非法"):
        lib.get("../evil")

    assert lib.delete_card("tal-warm-01") is True
    with pytest.raises(PresetCardError, match="不存在"):
        lib.get("tal-warm-01")


def test_effect_chain_loads_vst3_raw_state_and_param_diff(tmp_path):
    tal = Path("D:/My Project/the shape of voice/vendor/vst3/TAL-Chorus-LX.vst3")
    if not tal.exists():
        pytest.skip("vendor/vst3/TAL-Chorus-LX.vst3 不存在")

    base_eff = Effect(type="vst3", params={"path": str(tal), "chorus_1": True, "dry_wet": 0.65})
    raw_bytes, snap = capture_vst3_effect_state(base_eff)
    assert len(raw_bytes) > 100
    assert bool(snap.get("chorus_1")) is True
    assert snap.get("dry_wet") == pytest.approx(0.65, abs=0.01)

    state_file = tmp_path / "tal.rawstate"
    state_file.write_bytes(raw_bytes)

    eff = Effect(type="vst3", params={"path": str(tal), "state_path": str(state_file), "dry_wet": 0.35})
    chain = EffectChain([eff], strict=True)
    x = 0.25 * np.sin(2.0 * np.pi * 440.0 * np.arange(4410, dtype=np.float32) / 44100.0)
    stereo = np.stack([x, x], axis=1)
    y = chain.process(stereo, 44100)
    assert y.shape == stereo.shape
    assert float(np.max(np.abs(y))) > 0.05


def test_p100_dual_channel_effect_card_mcp_and_rest(monkeypatch):
    import uuid
    from unit._cleanup import rmtree_force

    ws = Path("output") / f"p100-dual-{uuid.uuid4().hex[:8]}"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TSOV_PRESETS_DIR", str((ws / "presets").resolve()))
    tal_sid = _find_tal_chorus_source_id()
    try:
        score = Score(
            title="P100 Dual",
            tempo=120.0,
            tracks=[
                Track(
                    name="lead",
                    instrument=Instrument(program="piano"),
                    notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
                )
            ],
        )
        sp_mcp = _seed_workspace(ws, "demo-mcp", score)
        _seed_workspace(ws, "demo-web", Score.from_dict(score.to_dict()))

        # 通道 1：MCP Server (add -> set_params -> save_card -> Resource -> inspect_fx -> remove -> apply_card -> render_wav -> undo)
        store = ProjectStore(ws, allow_write=True)

        async def mcp_flow():
            async with _mcp_client(store) as s:
                r_add = await s.call_tool("fx", {
                    "project": "demo-mcp",
                    "action": "add",
                    "target": "track",
                    "track": 0,
                    "source_id": tal_sid,
                })
                assert not r_add.is_error, r_add.content[0].text

                r_set = await s.call_tool("fx", {
                    "project": "demo-mcp",
                    "action": "set_params",
                    "target": "track",
                    "track": 0,
                    "index": 0,
                    "params": {"chorus_1": True, "dry_wet": 0.42},
                })
                assert not r_set.is_error, r_set.content[0].text

                r_save = await s.call_tool("fx", {
                    "project": "demo-mcp",
                    "action": "save_card",
                    "target": "track",
                    "track": 0,
                    "index": 0,
                    "card_id": "tal-mcp-card",
                    "name": "TAL MCP Card",
                    "tags": ["chorus"],
                })
                assert not r_save.is_error and "tal-mcp-card" in r_save.content[0].text

                res_idx = await s.read_resource("tsov://presets/cards")
                idx_obj = json.loads(res_idx.contents[0].text)
                assert idx_obj["count"] == 1 and idx_obj["cards"][0]["card_id"] == "tal-mcp-card"

                res_card = await s.read_resource("tsov://presets/cards/tal-mcp-card")
                card_obj = json.loads(res_card.contents[0].text)
                assert card_obj["param_diff"]["dry_wet"] == pytest.approx(0.42)
                assert card_obj["base_preset"]["kind"] == "raw_state"

                r_insp = await s.call_tool("inspect_fx", {"cards": True, "query": "TAL"})
                assert not r_insp.is_error and "tal-mcp-card" in r_insp.content[0].text

                r_rm = await s.call_tool("fx", {
                    "project": "demo-mcp",
                    "action": "remove",
                    "target": "track",
                    "track": 0,
                    "index": 0,
                })
                assert not r_rm.is_error

                r_apply = await s.call_tool("fx", {
                    "project": "demo-mcp",
                    "action": "apply_card",
                    "target": "track",
                    "track": 0,
                    "card_id": "tal-mcp-card",
                })
                assert not r_apply.is_error and "tal-mcp-card" in r_apply.content[0].text

                r_wav = await s.call_tool("render_wav", {
                    "score_path": str(sp_mcp.resolve()),
                    "out_wav": str((ws / "output" / "demo-mcp" / "render.wav").resolve()),
                })
                assert not r_wav.is_error, r_wav.content[0].text
                assert "峰值=" in r_wav.content[0].text

                mcp_applied_score = json.loads(sp_mcp.read_text(encoding="utf-8"))

                r_undo = await s.call_tool("undo", {"project": "demo-mcp"})
                assert not r_undo.is_error
                mcp_undone_score = json.loads(sp_mcp.read_text(encoding="utf-8"))
                assert mcp_undone_score["tracks"][0]["instrument"]["effects"] == []
                return mcp_applied_score

        mcp_score = _run(mcp_flow())

        # 通道 2：Web REST 对同构工程通过命令行同径 apply_card 校验结构与参数一致
        app = create_app(ws / "output")
        client = TestClient(app)
        r_list = client.get("/api/preset-cards")
        assert r_list.status_code == 200 and r_list.json()["count"] == 1

        r_web_apply = client.post("/api/projects/demo-web/preset-cards/apply", json={
            "card_id": "tal-mcp-card",
            "target": "track",
            "track": 0,
        })
        assert r_web_apply.status_code == 200, r_web_apply.text
        web_score = json.loads((ws / "output" / "demo-web" / "score.json").read_text(encoding="utf-8"))
        assert web_score["tracks"][0]["instrument"]["effects"] == mcp_score["tracks"][0]["instrument"]["effects"]
    finally:
        rmtree_force(ws)


def test_p100_instrument_card_save_apply_and_undo(tmp_path, monkeypatch):
    monkeypatch.setenv("TSOV_PRESETS_DIR", str(tmp_path / "presets"))
    dexed_sid = _find_dexed_source_id()
    slib = SourceLibrary()
    dexed_src = slib.get(dexed_sid)

    ws = tmp_path / "ws"
    state_file = ws / "output" / "inst-proj" / "dexed_base.state"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_bytes(b"VC2!MOCK_DEXED_STATE")

    score = Score(
        title="Inst Card",
        tempo=120.0,
        tracks=[
            Track(
                name="ep",
                instrument=Instrument(
                    backend="vst3",
                    program=f"vst3:{dexed_src.path}",
                    source_id=dexed_sid,
                    preset={"kind": "state", "path": str(state_file)},
                    params={"Cutoff": 0.62, "Resonance": 0.25},
                ),
                notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
            ),
            Track(name="target_ep", instrument=Instrument(program="piano"), notes=[]),
        ],
    )
    _seed_workspace(ws, "inst-proj", score)

    store = ProjectStore(ws, allow_write=True)

    async def flow():
        async with _mcp_client(store) as s:
            r_save = await s.call_tool("fx", {
                "project": "inst-proj",
                "action": "save_card",
                "role": "instrument",
                "track": 0,
                "card_id": "dexed-ep-01",
                "name": "Dexed EP",
                "tags": ["ep", "fm"],
            })
            assert not r_save.is_error, r_save.content[0].text

            r_apply = await s.call_tool("fx", {
                "project": "inst-proj",
                "action": "apply_card",
                "track": 1,
                "card_id": "dexed-ep-01",
            })
            assert not r_apply.is_error, r_apply.content[0].text

            sc_after = json.loads((ws / "output" / "inst-proj" / "score.json").read_text(encoding="utf-8"))
            inst1 = sc_after["tracks"][1]["instrument"]
            assert inst1["source_id"] == dexed_sid
            assert inst1["preset"]["kind"] == "state"
            assert inst1["params"]["Cutoff"] == pytest.approx(0.62)

            r_undo = await s.call_tool("undo", {"project": "inst-proj"})
            assert not r_undo.is_error
            sc_undone = json.loads((ws / "output" / "inst-proj" / "score.json").read_text(encoding="utf-8"))
            assert sc_undone["tracks"][1]["instrument"]["program"] == "piano"
            assert sc_undone["tracks"][1]["instrument"]["params"] == {}

    _run(flow())
