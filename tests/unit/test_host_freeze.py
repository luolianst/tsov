"""P83 显式 freeze：模型/命令/资产/stale/导出/live manifest 回归。"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pytest

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host.cache import StemStore
from tsov.host.command import EditBatch
from tsov.host.freeze import freeze_state, render_freeze_asset
from tsov.host.project import Project


def _project(tmp_path: Path) -> Project:
    score = Score(
        title="freeze test",
        tempo=120,
        tracks=[Track(
            name="piano",
            instrument=Instrument(program="piano"),
            notes=[Note(start=0.0, end=1.0, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
        )],
    )
    root = tmp_path / "freeze-test"
    if root.exists():
        shutil.rmtree(root)
    return Project.create("freeze-test", score, parent=tmp_path)


def _freeze(project: Project) -> dict:
    meta = render_freeze_asset(project, 0, samplerate=44100, store=StemStore(project.root))
    batch = EditBatch("freeze")
    batch.add("freeze_track", track=0, value={**meta, "force": True})
    result = project.apply_batch(batch, "freeze test")
    assert result["ok"], result
    return meta


def test_freeze_roundtrip_and_source_lock(tmp_path):
    project = _project(tmp_path)
    meta = _freeze(project)
    track = project.score.tracks[0]
    assert track.freeze["asset_id"] == meta["asset_id"]
    assert StemStore(project.root).has(meta["asset_id"])

    locked = EditBatch("locked").add("set_notes", track=0, value=[])
    result = locked.apply(project.score)[1]
    assert not result.ok
    assert "已冻结" in result.errors[0]

    allowed = EditBatch("mix").add("set_track_mix", track=0, value={"volume": 0.5})
    result = allowed.apply(project.score)[1]
    assert result.ok, result.errors

    # 持久化读回
    project.save()
    reopened = Project.open(project.root)
    assert reopened.score.tracks[0].freeze["content_hash"] == meta["content_hash"]


def test_freeze_stale_after_note_change(tmp_path):
    project = _project(tmp_path)
    _freeze(project)
    project.score.tracks[0].notes[0].end = 2.0
    status = freeze_state(project.score.tracks[0], project.score, StemStore(project.root), 44100)
    assert status["state"] == "stale"


def test_freeze_missing_asset(tmp_path):
    project = _project(tmp_path)
    meta = _freeze(project)
    StemStore(project.root).path_for(meta["asset_id"]).unlink()
    status = freeze_state(project.score.tracks[0], project.score, StemStore(project.root), 44100)
    assert status["state"] == "missing"


def test_frozen_export_skips_source(tmp_path, monkeypatch):
    project = _project(tmp_path)
    _freeze(project)
    from tsov.host import mix as mixmod
    from tsov.host.engine import HostEngine

    def _boom(*args, **kwargs):
        raise AssertionError("frozen track must not instantiate/render source")

    monkeypatch.setattr(mixmod, "render_track_source", _boom)
    engine = HostEngine()
    session = engine.load(project.score, base_dir=project.root)
    try:
        audio = mixmod.render_buses(session, 44100, cache=StemStore(project.root))
    finally:
        session.close()
    assert audio.shape[1] == 2
    assert np.max(np.abs(audio)) > 0.0


def test_unfreeze_clears_state(tmp_path):
    project = _project(tmp_path)
    _freeze(project)
    batch = EditBatch("unfreeze").add("unfreeze_track", track=0)
    result = project.apply_batch(batch, "unfreeze test")
    assert result["ok"], result
    assert project.score.tracks[0].freeze is None


def test_freeze_survives_code_fp_and_plugin_epoch_changes(tmp_path, monkeypatch):
    """ADR-0031：显式冻结不随 CODE_FP 或内存 plugin_epoch 变化而过期。"""
    from tsov.host import cache as cache_mod
    from tsov.host.cache import track_key

    project = _project(tmp_path)
    _freeze(project)
    implicit_before = track_key(project.score.tracks[0], 44100)

    monkeypatch.setattr(cache_mod, "CODE_FP", "deadbeef9999")
    monkeypatch.setattr(cache_mod, "_vst_plugin_epoch", lambda _p: 7)

    # 隐式缓存仍随 CODE_FP 失效，而显式冻结保持 frozen
    assert track_key(project.score.tracks[0], 44100) != implicit_before
    status = freeze_state(project.score.tracks[0], project.score, StemStore(project.root), 44100)
    assert status["state"] == "frozen"


def test_repair_stale_freezes_route_and_state_statuses(monkeypatch):
    """ADR-0031：state 暴露 freeze_statuses，repair-stale 经命令层重冻过期轨。"""
    import uuid
    from fastapi.testclient import TestClient
    from tsov.web import create_app
    from unit._cleanup import rmtree_force

    root = Path(__file__).resolve().parents[2]
    out_dir = root / "output" / f"freeze-repair-{uuid.uuid4().hex[:10]}"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("tsov.webapp.config.AGENT_SESSION_DIR", str(out_dir / "agent-sessions"))
    try:
        app = create_app(output_dir=out_dir)
        client = TestClient(app)
        score = Score(
            title="repair test",
            tempo=120,
            tracks=[
                Track(
                    name="frozen_piano",
                    instrument=Instrument(program="piano"),
                    notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
                ),
                Track(
                    name="live_chords",
                    instrument=Instrument(program="piano"),
                    notes=[Note(start=0.0, end=0.5, pitch_midi=64, pitch_hz=329.63, velocity=0.8)],
                ),
            ],
        )
        assert client.post("/api/projects", json={"name": "p1", "score": score.to_dict()}).status_code == 200
        res_freeze = client.post("/api/projects/p1/freeze", json={"track": 0, "force": False})
        assert res_freeze.status_code == 200, res_freeze.text

        # 模拟旧版/过期冻结指纹（如 FREEZE_VERSION 升级前留下的旧 hash）
        proj = app.state.tsov.get_project("p1")
        proj.score.tracks[0].freeze["content_hash"] = "00000000dead"
        proj.save()

        st_before = client.get("/api/projects/p1/state").json()
        assert st_before["freeze_statuses"] == {"0": "stale"}

        repaired = client.post("/api/projects/p1/freeze/repair-stale")
        assert repaired.status_code == 200, repaired.text
        body = repaired.json()
        assert body["ok"] is True
        assert [item["track"] for item in body["repaired"]] == [0]
        assert body["failed"] == []
        assert body["state"]["freeze_statuses"] == {"0": "frozen"}
    finally:
        rmtree_force(out_dir)


def test_render_freeze_asset_retries_silent_render_and_rejects_persistent_silence(tmp_path, monkeypatch):
    """冻结首遍吐静音时热实例重渲自愈；连续两遍静音则拒绝写入空 WAV。"""
    from tsov.host import freeze as freeze_mod
    from tsov.host.freeze import FreezeError

    project = _project(tmp_path)
    store = StemStore(project.root)

    # 1. 首遍全零，第二遍有声 → 自愈成功并保存非零 WAV
    calls = {"n": 0}

    def _heal_render(ht, samplerate, n_frames, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return np.zeros((n_frames, 2), dtype=np.float32)
        return np.full((n_frames, 2), 0.25, dtype=np.float32)

    monkeypatch.setattr(freeze_mod, "render_track_source", _heal_render)
    meta = render_freeze_asset(project, 0, samplerate=44100, store=store)
    assert calls["n"] == 2
    saved = store.load(meta["asset_id"])
    assert saved is not None and float(np.max(np.abs(saved))) > 0.2

    # 2. 两遍皆静音 → 抛 FreezeError 且不得写入 StemStore
    store.path_for(meta["asset_id"]).unlink()
    monkeypatch.setattr(
        freeze_mod,
        "render_track_source",
        lambda _ht, _sr, n_frames, **_kw: np.zeros((n_frames, 2), dtype=np.float32),
    )
    with pytest.raises(FreezeError, match="静音"):
        render_freeze_asset(project, 0, samplerate=44100, store=store)
    assert not store.has(meta["asset_id"])


def test_freeze_and_unfreeze_preserve_warm_sidecar_and_stop_only(tmp_path, monkeypatch):
    """冻结/解冻仅停播而不调用 invalidate，保住热态 sidecar 走 graph_patch 原地热替换。"""
    from fastapi.testclient import TestClient
    from tsov.web import create_app
    from tsov.webapp.routes import freeze as freeze_route

    monkeypatch.setattr("tsov.webapp.config.AGENT_SESSION_DIR", str(tmp_path / "agent-sessions"))
    app = create_app(output_dir=tmp_path)
    client = TestClient(app)

    score = Score(
        title="hotswap",
        tempo=120.0,
        tracks=[
            Track(
                name="piano",
                instrument=Instrument(program="piano"),
                notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
            )
        ],
    )
    assert client.post("/api/projects", json={"name": "hs", "score": score.to_dict()}).status_code == 200

    live = app.state.tsov.live
    calls: list[str] = []
    monkeypatch.setattr(live, "stop", lambda name="": calls.append(f"stop:{name}") or {"ok": True})
    monkeypatch.setattr(
        live,
        "invalidate",
        lambda name="", **_kw: (_ for _ in ()).throw(AssertionError(f"must not invalidate {name}")),
    )

    def _fake_render(proj, track_index, *, samplerate=44100, store=None):
        st = store or StemStore(proj.root)
        aid = "deadbeef1234567890abcdef"
        st.save(aid, np.full((samplerate // 2, 2), 0.25, dtype=np.float32), samplerate)
        return {
            "asset_id": aid,
            "content_hash": "0123456789abcdef01234567",
            "sample_rate": samplerate,
            "length": 0.5,
            "rendered_at": "2026-12-17T08:00:00+00:00",
            "track": track_index,
            "name": proj.score.tracks[track_index].name,
        }

    monkeypatch.setattr(freeze_route, "render_freeze_asset", _fake_render)

    r_f = client.post("/api/projects/hs/freeze", json={"track": 0, "force": False})
    assert r_f.status_code == 200, r_f.text
    r_u = client.post("/api/projects/hs/unfreeze", json={"track": 0})
    assert r_u.status_code == 200, r_u.text
    assert calls == ["stop:hs", "stop:hs"]
