"""P149 多轨冻结：EditBatch 撤销、跳过/失败反馈与渲染期间手改保护。"""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host.cache import StemStore
from tsov.host.command import EditBatch
from tsov.host.freeze import freeze_fingerprint
from tsov.web import create_app
from tsov.webapp.routes import freeze as freeze_route


def _score(*, with_empty: bool = True) -> Score:
    tracks = [
        Track(
            name="lead",
            instrument=Instrument(program="piano"),
            notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
        ),
    ]
    if with_empty:
        tracks.append(Track(name="empty", instrument=Instrument(program="piano"), notes=[]))
    tracks.append(
        Track(
            name="bass",
            instrument=Instrument(program="piano"),
            notes=[Note(start=0.0, end=0.5, pitch_midi=40, pitch_hz=82.41, velocity=0.7)],
        )
    )
    return Score(title="freeze batch", tempo=120, tracks=tracks)


def _fake_render(project, track_index, *, samplerate=44100, store=None):
    track = project.score.tracks[track_index]
    target_store = store or StemStore(project.root)
    asset_id = f"{track_index + 1:024x}"
    target_store.save(asset_id, np.full((samplerate // 2, 2), 0.1, dtype=np.float32), samplerate)
    return {
        "asset_id": asset_id,
        "content_hash": freeze_fingerprint(track, project.score, samplerate),
        "sample_rate": samplerate,
        "length": 0.5,
        "rendered_at": "2026-12-26T00:00:00+00:00",
        "track": track_index,
        "name": track.name,
    }


def _app_and_client(tmp_path, monkeypatch, name="batch"):
    monkeypatch.setattr("tsov.webapp.config.AGENT_SESSION_DIR", str(tmp_path / "agent-sessions"))
    app = create_app(output_dir=tmp_path / "output")
    client = TestClient(app)
    created = client.post(f"/api/projects", json={"name": name, "score": _score().to_dict()})
    assert created.status_code == 200, created.text
    monkeypatch.setattr(app.state.tsov.live, "stop", lambda _name="": {"ok": True})
    return app, client


def test_freeze_batch_partial_results_and_one_step_undo(tmp_path, monkeypatch):
    """有效轨一起提交；空轨失败明示；一次 undo 同时恢复两个成功轨。"""
    app, client = _app_and_client(tmp_path, monkeypatch)
    monkeypatch.setattr(freeze_route, "render_freeze_asset", _fake_render)

    response = client.post(
        "/api/projects/batch/freeze/batch",
        json={"action": "freeze", "tracks": [0, 1, 2]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False
    assert [row["track"] for row in body["completed"]] == [0, 2]
    assert [row["track"] for row in body["failed"]] == [1]
    assert "空轨" in body["failed"][0]["error"]

    project = app.state.tsov.get_project("batch")
    assert project.score.tracks[0].freeze is not None
    assert project.score.tracks[1].freeze is None
    assert project.score.tracks[2].freeze is not None

    undone = client.post("/api/projects/batch/undo")
    assert undone.status_code == 200, undone.text
    assert project.score.tracks[0].freeze is None
    assert project.score.tracks[2].freeze is None


def test_unfreeze_batch_skips_live_tracks_and_undo_restores_frozen_tracks(tmp_path, monkeypatch):
    """解冻只清目标冻结状态；未冻结轨返回 skipped；一次 undo 恢复全部目标。"""
    app, client = _app_and_client(tmp_path, monkeypatch, name="unfreeze-batch")
    monkeypatch.setattr(freeze_route, "render_freeze_asset", _fake_render)
    frozen = client.post(
        "/api/projects/unfreeze-batch/freeze/batch",
        json={"action": "freeze", "tracks": [0, 2]},
    )
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["ok"] is True

    response = client.post(
        "/api/projects/unfreeze-batch/freeze/batch",
        json={"action": "unfreeze", "tracks": [0, 1, 2]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert [row["track"] for row in body["completed"]] == [0, 2]
    assert [row["track"] for row in body["skipped"]] == [1]

    project = app.state.tsov.get_project("unfreeze-batch")
    assert all(project.score.tracks[i].freeze is None for i in (0, 2))
    undone = client.post("/api/projects/unfreeze-batch/undo")
    assert undone.status_code == 200, undone.text
    assert all(project.score.tracks[i].freeze is not None for i in (0, 2))


@pytest.mark.parametrize("action", ["freeze", "single-freeze"])
def test_freeze_render_conflict_preserves_manual_edit(tmp_path, monkeypatch, action):
    """渲染用隔离快照；渲染期间的命令层改动保留，不附加旧音频冻结标记。"""
    app, client = _app_and_client(tmp_path, monkeypatch, name=f"conflict-{action}")
    project = app.state.tsov.get_project(f"conflict-{action}")

    def render_and_edit(render_project, track_index, *, samplerate=44100, store=None):
        # 人工操作经共享 EditBatch 路径改推子，模拟离线渲染期间用户继续工作。
        result = project.apply_batch(
            EditBatch("手改音量").add("set_track_mix", track=track_index, value={"volume": 0.37}),
            "渲染期间手改",
        )
        assert result["ok"], result
        return _fake_render(render_project, track_index, samplerate=samplerate, store=store)

    monkeypatch.setattr(freeze_route, "render_freeze_asset", render_and_edit)
    if action == "freeze":
        response = client.post(
            f"/api/projects/conflict-{action}/freeze/batch",
            json={"action": "freeze", "tracks": [0]},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is False
        assert "已保留手改" in body["failed"][0]["error"]
    else:
        response = client.post(f"/api/projects/conflict-{action}/freeze", json={"track": 0})
        assert response.status_code == 409, response.text
        assert "已保留手改" in response.json()["error"]

    assert project.score.tracks[0].instrument.volume == pytest.approx(0.37)
    assert project.score.tracks[0].freeze is None
