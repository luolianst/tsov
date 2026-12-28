"""M-V8 E2 段 3 录音端点单测：devices / start-status-stop / 409 / 入库 + 命令层入轨。

约定同 test_web：output/<uuid> 隔离 + rmtree_force；不依赖真实音频设备
（record_with_monitor 以假实现替换；devices 端点走真枚举）。
"""

from __future__ import annotations

import uuid
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

import tsov.host.record as record_mod
import tsov.web
from tsov.web import create_app

from unit._cleanup import rmtree_force


@pytest.fixture()
def env(monkeypatch):
    d = Path("output") / f"webrectest-{uuid.uuid4().hex[:10]}"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("tsov.webapp.config.AGENT_SESSION_DIR", str(d / "agent-sessions"))
    monkeypatch.setenv("TSOV_RECORD_SIDECAR", "0")  # 这些用例验证旧 _recorder 路径
    app = create_app(output_dir=d)
    client = TestClient(app)
    try:
        yield {"dir": d, "app": app, "client": client, "monkeypatch": monkeypatch}
    finally:
        # 防御：任何用例残留的录音线程先停掉再清目录
        with tsov.web._recorder.lock:
            if tsov.web._recorder.stop_event is not None:
                tsov.web._recorder.stop_event.set()
            th = tsov.web._recorder.thread
        if th is not None:
            th.join(timeout=5)
        with tsov.web._recorder.lock:
            tsov.web._recorder.thread = None
        rmtree_force(d)


def _score_payload(notes=None):
    return {
        "title": "t",
        "tempo": 120.0,
        "key_candidates": [{"key": "C major", "confidence": 0.7}],
        "tracks": [
            {
                "name": "melody",
                "instrument": {"backend": "fluidsynth", "program": "piano", "volume": 0.8, "effects": []},
                "notes": list(notes or []),
            }
        ],
        "meta": {},
    }


def _make_project(env, name="p1", notes=None, score=None):
    r = env["client"].post("/api/projects", json={"name": name, "score": score or _score_payload(notes)})
    assert r.status_code == 200 and r.json()["ok"] is True
    return name


def _fake_record(monkeypatch, frames=57600, sr=48000, seen=None):
    """record_with_monitor 假实现：立即写一段可听 wav；支持 stop_event 短等待。"""

    def fake(path, *, seconds=None, device=None, out_device=None, monitor=False,
             samplerate=sr, channels=1, stop_event=None, stream_factory=None,
             block_frames=1024, max_seconds=600.0):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        n = int(frames)
        t = np.arange(n) / samplerate
        sig = (0.2 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32) if n else np.zeros(1, dtype=np.float32)
        sf.write(str(path), sig, samplerate)
        if seen is not None:
            seen.update({"monitor": bool(monitor), "device": device, "out_device": out_device})
        if stop_event is not None:
            stop_event.wait(timeout=0.6)  # 模拟「录制中」，stop 被 set 即返回
        return {"path": str(path), "frames": n, "seconds": round(n / samplerate, 4),
                "samplerate": samplerate, "channels": channels, "device": device,
                "out_device": out_device, "monitor": bool(monitor), "overflowed": False}

    monkeypatch.setattr(record_mod, "record_with_monitor", fake)
    return fake


def test_record_devices_endpoint(env):
    r = env["client"].get("/api/record/devices")
    assert r.status_code == 200, r.text
    d = r.json()
    assert isinstance(d["inputs"], list) and d["inputs"]
    assert isinstance(d["outputs"], list) and d["outputs"]
    assert "index" in d["inputs"][0] and "name" in d["inputs"][0]


def test_record_start_status_stop_flow(env):
    """双通道链路：start（monitor 透传）→ status → stop → 入库 flac + 命令层入轨。"""
    name = _make_project(env)
    seen = {}
    _fake_record(env["monkeypatch"], seen=seen)

    r = env["client"].post(f"/api/projects/{name}/record/start",
                           json={"device": 1, "out_device": 2, "monitor": True})
    assert r.status_code == 200, r.text
    assert r.json()["recording"] is True and r.json()["monitor"] is True

    s = env["client"].get(f"/api/projects/{name}/record/status").json()
    assert s["recording"] is True and s["elapsed"] is not None and s["error"] is None

    r2 = env["client"].post(f"/api/projects/{name}/record/stop", json={"name": "录的一轨"})
    assert r2.status_code == 200, r2.text
    j = r2.json()
    assert j["seconds"] > 1.0 and j["added"] is True
    assert j["file"].startswith("audio/") and j["file"].endswith(".flac")
    assert (env["dir"] / name / j["file"]).is_file()
    assert seen == {"monitor": True, "device": 1, "out_device": 2}

    # 命令层结果：audio 轨在册（kind/audio + 自定义名）
    st = env["client"].get(f"/api/projects/{name}/state").json()
    tr = st["score"]["tracks"][-1]
    assert tr["kind"] == "audio" and tr["name"] == "录的一轨"
    assert tr["audio"]["file"] == j["file"]
    # 临时 wav 已清（入库转 flac 后不留）
    incoming = env["dir"] / name / "audio" / ".incoming"
    assert not incoming.exists() or not list(incoming.glob("rec-*.wav"))


def test_record_stop_without_start_409(env):
    name = _make_project(env)
    r = env["client"].post(f"/api/projects/{name}/record/stop", json={})
    assert r.status_code == 409


def test_record_double_start_409(env):
    name = _make_project(env)
    _fake_record(env["monkeypatch"])
    r1 = env["client"].post(f"/api/projects/{name}/record/start", json={})
    assert r1.status_code == 200
    r2 = env["client"].post(f"/api/projects/{name}/record/start", json={})
    assert r2.status_code == 409
    r3 = env["client"].post(f"/api/projects/{name}/record/stop", json={})
    assert r3.status_code == 200


def test_record_no_signal_400(env):
    name = _make_project(env)
    _fake_record(env["monkeypatch"], frames=0)
    env["client"].post(f"/api/projects/{name}/record/start", json={})
    r = env["client"].post(f"/api/projects/{name}/record/stop", json={})
    assert r.status_code == 400


def test_record_stop_add_track_false(env):
    """add_track=false：只入库不加轨（参考轨场景可自选）。"""
    name = _make_project(env)
    _fake_record(env["monkeypatch"])
    env["client"].post(f"/api/projects/{name}/record/start", json={})
    r = env["client"].post(f"/api/projects/{name}/record/stop",
                           json={"add_track": False, "name": "仅入库"})
    assert r.status_code == 200
    j = r.json()
    assert j["added"] is False and (env["dir"] / name / j["file"]).is_file()
    st = env["client"].get(f"/api/projects/{name}/state").json()
    kinds = [t.get("kind") for t in st["score"]["tracks"]]
    assert "audio" not in kinds  # 没加轨


def test_workbench_recording_and_selection(env):
    import os
    from tsov.agent.workbench import specs

    _fake_record(env["monkeypatch"])
    name = _make_project(env, notes=[
        {"start": 0.0, "end": 0.5, "pitch_midi": 60, "pitch_hz": 261.63},
        {"start": 0.5, "end": 1.0, "pitch_midi": 62, "pitch_hz": 293.66},
    ])
    state = env["app"].state.tsov
    url = f"/api/projects/{name}/workbench"
    client = env["client"]
    root = os.path.normcase(str((env["dir"] / name).resolve()))
    assert client.post(url, json={"root": "wrong", "action": "play"}).status_code == 409
    assert client.post(url, json={"root": root, "action": "play_range", "start": 3, "end": 1}).status_code == 400
    assert client.post(url, json={"root": root, "action": "start_recording", "confirmed": False}).status_code == 400
    assert client.post(url + "/selection", json={"track": 0, "indices": [1]}).status_code == 200
    status, control = specs(lambda _, args: state.workbench(name, args))
    with pytest.raises(ValueError):
        status.handler({"action": "play"})
    assert '"indices": [1]' in status.handler({})
    control.handler({"action": "start_recording", "confirmed": True})
    assert '"recording": true' in status.handler({})
    result = client.post(url, json={"root": root, "action": "stop_recording"})
    assert result.json()["added"]
    assert len(state.get_project(name).score.tracks) == 2
    assert '"recording": false' in status.handler({})


def test_workbench_status_snapshot_details_and_version_guard(env):
    from tsov.agent.workbench import specs

    note = {"start": 0.25, "end": 0.75, "pitch_midi": 64, "pitch_hz": 329.63, "velocity": 0.7}
    payload = _score_payload([note])
    payload["tracks"][0]["name"] = "lead"
    payload["tracks"][0]["parts"] = [{"id": "part-a", "start": 0.0, "length": 2.0, "notes": [note]}]
    name = _make_project(env, score=payload)
    state = env["app"].state.tsov
    project = state.get_project(name)
    version = f"{project._disk_mtime}:{project._rev}"
    report = {
        "client_id": "window-one", "project_revision": project._rev, "project_version": version,
        "selected_track": 0, "selected_tracks": [0], "selection": {"track": 0, "indices": [0]},
        "part_selection": {"project": name, "track": 0, "ids": ["part-a"], "primary_id": "part-a",
                            "content_version": "p1-test", "project_revision": project._rev,
                            "project_version": version},
        "playhead": 1.25, "playing": False, "loop": {"start": 0.0, "end": 4.0}, "loop_on": True,
        "visible_range": {"start": 0.0, "end": 8.0}, "view": {"pxPerSec": 90},
        "view_mode": "single", "single_track": 0, "tool": "smart",
    }
    assert env["client"].post(f"/api/projects/{name}/workbench/selection", json=report).status_code == 200
    status, _ = specs(lambda _, data: state.workbench(name, data))
    actual = __import__("json").loads(status.handler({"include": ["loop", "view", "edit_mode", "notes",
                                                                     "automation", "instrument"]}))
    assert actual["available"] and actual["project"] == name
    assert actual["selected_track"] == {"index": 0, "name": "lead"}
    assert actual["playhead"]["seconds"] == 1.25
    assert actual["selection"]["indices"] == [0]
    assert actual["selection"]["parts"]["ids"] == ["part-a"]
    assert actual["notes"][0]["pitch_midi"] == 64
    assert actual["selected_parts"][0]["id"] == "part-a"
    assert actual["loop"] == {"enabled": True, "range": {"start": 0.0, "end": 4.0}}
    assert actual["view"]["visible_range"] == {"start": 0.0, "end": 8.0}
    assert actual["edit_mode"]["view"] == "single"
    assert actual["instrument"]["program"] == "piano"

    from tsov.host.command import EditBatch
    project.apply_batch(EditBatch().add("set_tempo", value={"tempo": 130}))
    stale = __import__("json").loads(status.handler({}))
    assert stale["available"] is False and stale["reason"] == "stale_workbench_state"


def test_workbench_status_rejects_ambiguous_windows(env):
    from tsov.agent.workbench import specs

    name = _make_project(env)
    state = env["app"].state.tsov
    project = state.get_project(name)
    version = f"{project._disk_mtime}:{project._rev}"
    base = {"project_revision": project._rev, "project_version": version,
            "selected_track": 0, "selected_tracks": [0], "selection": {"track": 0, "indices": []}}
    for client_id in ("window-one", "window-two"):
        assert env["client"].post(f"/api/projects/{name}/workbench/selection",
                                  json={"client_id": client_id, **base}).status_code == 200
    status, _ = specs(lambda _, data: state.workbench(name, data))
    actual = __import__("json").loads(status.handler({}))
    assert actual["available"] is False and actual["reason"] == "multiple_workbenches"


def test_workbench_status_unavailable_without_active_window(env):
    from tsov.agent.workbench import specs

    name = _make_project(env)
    state = env["app"].state.tsov
    status, _ = specs(lambda _, data: state.workbench(name, data))
    actual = __import__("json").loads(status.handler({}))
    assert actual["available"] is False and actual["reason"] == "no_active_workbench"


def test_workbench_highlight_notes_requires_current_version_and_only_publishes_ui_event(env):
    import copy
    import pytest
    from fastapi import HTTPException

    name = _make_project(env, notes=[{"start": 0.0, "end": 0.5, "pitch_midi": 60, "pitch_hz": 261.63}])
    state = env["app"].state.tsov
    project = state.get_project(name)
    version = f"{project._disk_mtime}:{project._rev}"
    before = copy.deepcopy(project.score.to_dict())
    events = []
    env["monkeypatch"].setattr(state.bus, "publish", lambda *args: events.append(args))

    result = state.workbench(name, {"action": "highlight_notes", "track": 0, "indices": [0],
                                    "project_version": version})
    assert result["ok"] and result["indices"] == [0]
    assert events == [(name, "highlight_notes", {"project": name, "project_version": version,
                                                  "track": 0, "indices": [0]})]
    assert project.score.to_dict() == before
    with pytest.raises(HTTPException) as error:
        state.workbench(name, {"action": "highlight_notes", "track": 0, "indices": [0],
                               "project_version": "stale"})
    assert error.value.status_code == 409


@pytest.mark.parametrize("failure", [PermissionError("denied"), OSError("disconnected")])
def test_record_failure_stops_indicator_and_allows_retry(env, failure):
    name = _make_project(env)
    url = f"/api/projects/{name}/record/"
    client = env["client"]

    def fail(*args, **kwargs):
        raise failure

    env["monkeypatch"].setattr(record_mod, "record_with_monitor", fail)
    assert client.post(url + "start", json={}).status_code == 200
    tsov.web._recorder.thread.join(timeout=2)
    status = client.get(url + "status").json()
    assert not status["recording"] and str(failure) in status["error"]
    assert client.post(url + "stop", json={}).status_code == 500
    _fake_record(env["monkeypatch"])
    assert client.post(url + "start", json={}).status_code == 200
    assert client.post(url + "stop", json={}).json()["added"]


def test_no_inputs_and_failed_import_keeps_original(env):
    name = _make_project(env)
    other = _make_project(env, "other")
    client = env["client"]
    env["monkeypatch"].setattr(record_mod, "list_input_devices", lambda: [])
    assert client.get("/api/record/devices").json()["inputs"] == []
    _fake_record(env["monkeypatch"])
    url = f"/api/projects/{name}/record/"
    assert client.post(url + "start", json={}).status_code == 200
    assert not client.get(f"/api/projects/{other}/record/status").json()["recording"]
    assert client.post(f"/api/projects/{other}/record/stop", json={}).status_code == 409

    def fail(*args, **kwargs):
        raise ValueError("cannot import")

    project = env["app"].state.tsov.get_project(name)
    env["monkeypatch"].setattr(project, "import_audio", fail)
    assert client.post(url + "stop", json={}).status_code == 400
    original, = (project.root / "audio" / ".incoming").glob("*.wav")
    assert sf.info(str(original)).frames == 57600
    assert len(project.score.tracks) == 1
