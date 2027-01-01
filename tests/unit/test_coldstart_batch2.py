"""冷启动与切屏音频优化（批2：B1 渐进式后台热身 + B2 上次全曲预览快照）回归测试。"""

from __future__ import annotations

import json
import math
import shutil
import struct
import time
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tsov.core.notes import Note
from tsov.core.score import Effect, Instrument, Score, Track
from tsov.host.cache import StemStore
from tsov.host.command import EditBatch
from tsov.host.project import Project
from tsov.webapp import create_app
from tsov.webapp import live_transport as lt
from tsov.webapp.live_transport import LiveTransport
from tsov.webapp.state import EventBus

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_ROOT = _REPO_ROOT / "tsov" / "web" / "static"


def _note(pitch: int = 60) -> Note:
    return Note(start=0.0, end=0.5, pitch_midi=pitch, pitch_hz=261.63, velocity=0.8)


def _write_tone_wav(path: Path, *, sample_rate: int = 44100, duration: float = 0.25) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(sample_rate * duration)
    frames = bytearray()
    for i in range(n):
        v = int(0.35 * 32767 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
        frames.extend(struct.pack("<hh", v, v))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


class _Project:
    def __init__(self, score: Score, root: Path, name: str = "cs2", rev: int = 1) -> None:
        self.name = name
        self.root = root
        self.score = score
        self._rev = rev


# ---------------- B1：渐进式后台热身 + SSE/status 进度 ----------------


def test_b1_progressive_warmup_defers_tail_and_wakes_in_background(tmp_path, monkeypatch):
    plugin = tmp_path / "Heavy.vst3"
    plugin.mkdir()
    monkeypatch.setenv("TSOV_LIVE_LAZY_MUTED", "1")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE", "1")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_MIN_HEAVY", "4")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_INITIAL", "2")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_BATCH", "1")
    monkeypatch.setattr(lt, "_resolve_plugin", lambda prog: plugin if "Heavy" in prog else None)

    score = Score(
        title="prog-b1",
        tracks=[
            Track(name="base_sf2", instrument=Instrument(program="piano"), notes=[_note(60)]),
            Track(name="heavy_1", instrument=Instrument(program=f"vst3:{plugin}"), notes=[_note(62)]),
            Track(name="heavy_2", instrument=Instrument(program=f"vst3:{plugin}"), notes=[_note(64)]),
            Track(
                name="heavy_3",
                instrument=Instrument(
                    program=f"vst3:{plugin}",
                    effects=[Effect(type="reverb", params={"mix": 0.2})],
                ),
                notes=[_note(65)],
            ),
            Track(name="heavy_4", instrument=Instrument(program=f"vst3:{plugin}"), notes=[_note(67)]),
            Track(name="heavy_5", instrument=Instrument(program=f"vst3:{plugin}"), notes=[_note(69)]),
            Track(name="user_muted", instrument=Instrument(program=f"vst3:{plugin}"), notes=[_note(71)], mute=True),
        ],
    )
    proj = _Project(score, tmp_path)

    class _FakeLiveBridge:
        def __init__(self, client):
            self.client = client

        def seed_baseline(self, *args, **kwargs):
            pass

        def set_selected_tracks(self, *args, **kwargs):
            pass

        def sync(self, *args, **kwargs):
            pass

    class _FakeHostClient:
        def __init__(self, manifest_path, *, port, device, device_type, sample_rate, block_size):
            self.manifest = Path(manifest_path)
            self.device_type = device_type
            self.block_size = block_size
            self.sample_rate = sample_rate
            self.revision = 0
            self.graph_rev = 1
            self.info = {"sampleRate": 44100.0, "blockSize": block_size, "deviceName": "FakeOut"}
            self.initial_manifest = json.loads(self.manifest.read_text(encoding="utf-8"))
            self.patches: list[list[dict]] = []

        def start(self):
            return dict(self.info)

        def stop(self):
            pass

        def state(self):
            return {"playing": False, "playhead": 0, "sampleRate": 44100.0, "blockSize": self.block_size}

        def editor_status(self):
            return {"open": False, "windows": []}

        def load_graph(self, graph, revision=0):
            self.revision = revision

        def set_metronome(self, *args, **kwargs):
            pass

        def transport(self, action, **kwargs):
            return {"ok": True}

        def graph_patch(self, ops, **kwargs):
            self.patches.append(list(ops))
            self.graph_rev += 1
            return {"ok": True, "graph_rev": self.graph_rev}

    bus = EventBus()
    published_live_sync: list[dict] = []
    orig_publish = bus.publish

    def _capture_publish(project_name: str, event: str, data: dict) -> None:
        if project_name == proj.name and event == "live_sync":
            published_live_sync.append(dict(data))
        orig_publish(project_name, event, data)

    monkeypatch.setattr(bus, "publish", _capture_publish)

    monkeypatch.setattr(lt, "HostClient", _FakeHostClient)
    monkeypatch.setattr(lt, "score_to_graph", lambda s, sample_rate=44100.0: {"tracks": [{} for _ in s.tracks]})

    # 1) 验证冷启动 manifest 只先加载 sf2 + 前 2 轨重轨，第 3..5 未静音重轨与静音轨均先休眠
    probe_transport = LiveTransport(EventBus())
    cold_tracks, selected = probe_transport._manifest_for(proj)
    assert selected == [0, 1, 2, 3, 4, 5, 6]
    assert [t["type"] for t in cold_tracks] == [
        "sf2", "vst3", "vst3", "dormant", "dormant", "dormant", "dormant",
    ]
    assert probe_transport._progressive_pending_tracks == [3, 4, 5]
    assert probe_transport._warmup_snapshot() == {
        "active": True,
        "ready": 3,
        "total": 6,
        "current_track": "",
        "pending_tracks": [3, 4, 5],
    }

    # 2) 验证禁用 TSOV_LIVE_PROGRESSIVE=0 时全部未静音重轨同步加载，静音轨仍保持 dormant
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE", "0")
    no_prog_transport = LiveTransport(EventBus())
    full_tracks, _ = no_prog_transport._manifest_for(proj)
    assert [t["type"] for t in full_tracks] == [
        "sf2", "vst3", "vst3", "vst3", "vst3", "vst3", "dormant",
    ]
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE", "1")

    # 3) 真实触发 _ensure_client 启动后台热身队列并完成逐轨唤醒
    transport = LiveTransport(bus)
    client = transport._ensure_client(proj)
    proj._live_bridge = _FakeLiveBridge(client)

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        st = transport.status(proj)
        sync_st = transport.live_sync_status(proj.name)
        if not st["warmup_active"] and st["warmup_ready"] == 6 and sync_st.get("state") == "ready":
            break
        time.sleep(0.02)

    st_final = transport.status(proj)
    assert st_final["warmup_active"] is False
    assert st_final["warmup_ready"] == 6
    assert st_final["warmup_total"] == 6
    assert st_final["dormant_tracks"] == [6]  # 用户显式静音轨仍保持休眠，未误唤醒
    assert len(client.patches) >= 3
    all_ops = [op["op"] for batch in client.patches for op in batch]
    assert all_ops.count("replace_track_source") == 3
    assert "insert_effect" in all_ops

    assert any((p.get("warmup") or {}).get("active") is True for p in published_live_sync)
    assert published_live_sync[-1]["state"] == "ready"
    assert (published_live_sync[-1].get("warmup") or {}).get("ready") == 6

    transport._shutdown_client(send_stop=False)


def test_export_wakeup_stops_if_project_changes_between_batches(tmp_path, monkeypatch):
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_BATCH", "1")
    transport = LiveTransport(EventBus())
    project = _Project(Score(tracks=[Track(name="a"), Track(name="b")]), tmp_path)
    transport._client = object()
    transport._project_name = project.name
    transport._progressive_pending_tracks = [0, 1]
    calls = []

    def sync(current, rev):
        calls.append(rev)
        current._rev += 1

    monkeypatch.setattr(transport, "_sync_project_now", sync)
    with pytest.raises(lt.LiveSyncError, match="工程已变化"):
        transport._wake_all_progressive_tracks(project)
    assert calls == [1]
    assert transport._progressive_pending_tracks == [1]


def test_b1_bounce_offline_wakes_all_pending_progressive_tracks(tmp_path, monkeypatch):
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_BATCH", "2")
    plugin = tmp_path / "Heavy.vst3"
    plugin.mkdir()
    monkeypatch.setenv("TSOV_LIVE_LAZY_MUTED", "1")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE", "1")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_MIN_HEAVY", "4")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_INITIAL", "1")
    monkeypatch.setattr(lt, "_resolve_plugin", lambda prog: plugin if "Heavy" in prog else None)

    score = Score(
        title="bounce-wake",
        tracks=[
            Track(name=f"v{i}", instrument=Instrument(program=f"vst3:{plugin}"), notes=[_note(60 + i)])
            for i in range(4)
        ],
    )
    proj = _Project(score, tmp_path)
    transport = LiveTransport(EventBus())

    class _BounceClient:
        def __init__(self):
            self.info = {"sampleRate": 44100.0, "blockSize": 256}
            self.patches = []
            self.bounced = False

        def state(self):
            return {"playing": False, "playhead": 0, "sampleRate": 44100.0}

        def editor_status(self):
            return {"open": False, "windows": []}

        def transport(self, action, **kwargs):
            return {"ok": True}

        def set_metronome(self, *args, **kwargs):
            pass

        def graph_patch(self, ops, **kwargs):
            self.patches.append(list(ops))
            return {"ok": True, "graph_rev": 2}

        def offline_bounce(self, out_wav, **kwargs):
            assert transport._progressive_pending_tracks == []
            assert all(t["type"] == "vst3" for t in transport._manifest_tracks)
            self.bounced = True
            _write_tone_wav(Path(out_wav))
            return {"ok": True}

    client = _BounceClient()
    tracks, selected = transport._manifest_for(proj)
    assert [t["type"] for t in tracks] == ["vst3", "dormant", "dormant", "dormant"]
    transport._client = client
    transport._project = proj
    transport._project_name = proj.name
    transport._selected = selected
    transport._manifest_tracks = tracks

    out_wav = tmp_path / "out.wav"
    res = transport.bounce_offline(proj, out_wav=str(out_wav), duration=0.2)
    assert res["ok"] is True
    assert client.bounced is True
    assert [len(patch) for patch in client.patches] == [2, 1]
    assert [op["op"] for patch in client.patches for op in patch] == [
        "replace_track_source",
        "replace_track_source",
        "replace_track_source",
    ]


def test_b1_bounce_offline_cold_start_wakes_all_progressive_tracks(tmp_path, monkeypatch):
    """P134: 冷启动 _client 为空时 bounce_offline 须先启动 sidecar 再同步唤醒全部 progressive 轨。"""
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_BATCH", "1")
    plugin = tmp_path / "Heavy.vst3"
    plugin.mkdir()
    monkeypatch.setenv("TSOV_LIVE_LAZY_MUTED", "1")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE", "1")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_MIN_HEAVY", "4")
    monkeypatch.setenv("TSOV_LIVE_PROGRESSIVE_INITIAL", "1")
    monkeypatch.setattr(lt, "_resolve_plugin", lambda prog: plugin if "Heavy" in prog else None)

    score = Score(
        title="cold-bounce-wake",
        tracks=[
            Track(name=f"v{i}", instrument=Instrument(program=f"vst3:{plugin}"), notes=[_note(60 + i)])
            for i in range(4)
        ],
    )
    proj = _Project(score, tmp_path)
    transport = LiveTransport(EventBus())
    events: list[str] = []

    class _ColdBounceClient:
        def __init__(self):
            self.info = {"sampleRate": 44100.0, "blockSize": 256}
            self.patches = []
            self.bounced = False

        def state(self):
            return {"playing": False, "playhead": 0, "sampleRate": 44100.0}

        def editor_status(self):
            return {"open": False, "windows": []}

        def transport(self, action, **kwargs):
            return {"ok": True}

        def set_metronome(self, *args, **kwargs):
            pass

        def graph_patch(self, ops, **kwargs):
            events.append(f"patch:{len(ops)}")
            self.patches.append(list(ops))
            return {"ok": True, "graph_rev": 2}

        def offline_bounce(self, out_wav, **kwargs):
            events.append("bounce")
            assert transport._progressive_pending_tracks == []
            assert all(t["type"] == "vst3" for t in transport._manifest_tracks)
            self.bounced = True
            _write_tone_wav(Path(out_wav))
            return {"ok": True}

    created: list[_ColdBounceClient] = []

    def _fake_start_sidecar(project, *, tracks, buses, master_effects, selected):
        events.append("start_sidecar")
        assert [t["type"] for t in tracks] == ["vst3", "dormant", "dormant", "dormant"]
        client = _ColdBounceClient()
        created.append(client)
        manifest = tmp_path / "manifest.json"
        manifest.write_text("[]", encoding="utf-8")
        return client, manifest, "WASAPI"

    monkeypatch.setattr(transport, "_start_sidecar", _fake_start_sidecar)
    out_wav = tmp_path / "cold-out.wav"
    res = transport.bounce_offline(proj, out_wav=str(out_wav), duration=0.2)
    assert res["ok"] is True
    assert len(created) == 1
    assert created[0].bounced is True
    assert events[0] == "start_sidecar"
    assert events[-1] == "bounce"
    assert [len(patch) for patch in created[0].patches] == [1, 1, 1]
    all_ops = [op["op"] for patch in created[0].patches for op in patch]
    assert all_ops == [
        "replace_track_source",
        "replace_track_source",
        "replace_track_source",
    ]


# ---------------- B2：预览快照（生成 / 指纹过期 / GC 隔离 / 导出联动 / 音频流） ----------------


def test_b2_preview_snapshot_lifecycle_gc_and_export_hook(tmp_path, monkeypatch):
    score = Score(
        title="snap-demo",
        tracks=[Track(name="piano", instrument=Instrument(program="piano"), notes=[_note(60)])],
    )
    proj = Project.create("snap-demo", score, parent=tmp_path)

    # .gitignore 必须包含 .preview-cache/
    gitignore = (proj.root / ".gitignore").read_text(encoding="utf-8")
    assert ".preview-cache/" in gitignore

    def _fake_bounce(project, *, out_wav, **kwargs):
        _write_tone_wav(Path(out_wav), duration=0.5)
        return {"ok": True, "out_wav": str(out_wav)}

    app = create_app(output_dir=tmp_path)
    monkeypatch.setattr(app.state.tsov.live, "bounce_offline", _fake_bounce)

    with TestClient(app) as client:
        # 1) 初始 missing
        st0 = client.get(f"/api/projects/{proj.name}/preview-snapshot/status")
        assert st0.status_code == 200
        d0 = st0.json()
        assert d0["state"] == "missing"
        assert d0["exists"] is False
        assert client.get(f"/api/projects/{proj.name}/preview-snapshot/audio").status_code == 404

        # 2) 重建快照 → fresh + 可读取 WAV 音频
        rb = client.post(f"/api/projects/{proj.name}/preview-snapshot/rebuild")
        assert rb.status_code == 200
        d1 = rb.json()
        assert d1["state"] == "fresh"
        assert d1["exists"] is True
        assert d1["duration"] > 0.4
        snap_wav = proj.root / ".preview-cache" / "last-preview.wav"
        assert snap_wav.is_file()
        history = client.get(f"/api/projects/{proj.name}/audition-history").json()
        assert history["total"] == 1
        user_preview = history["records"][0]
        assert user_preview["source"] == "user" and user_preview["available"] is True
        history_audio = client.get(user_preview["files"][0]["url"])
        assert history_audio.status_code == 200
        if shutil.which("ffmpeg"):
            assert history_audio.headers["content-type"].startswith("audio/mp4")
            assert user_preview["files"][0]["file"].endswith(".m4a")
        else:
            assert history_audio.headers["content-type"].startswith("audio/wav")

        audio_resp = client.get(f"/api/projects/{proj.name}/preview-snapshot/audio")
        assert audio_resp.status_code == 200
        assert audio_resp.headers["content-type"].startswith("audio/wav")
        assert len(audio_resp.content) > 1000

        # 3) StemStore.gc 清理 .render-cache，但绝不能误删 .preview-cache/last-preview.wav
        gc_rep = StemStore(proj.root).gc(set())
        assert "legacy_removed" in gc_rep
        assert snap_wav.is_file()

        # 4) 经命令层 EditBatch 改谱后，快照状态立刻变为 stale
        live_proj = app.state.tsov.get_project(proj.name)
        batch_res = live_proj.apply_batch(
            EditBatch(label="加一个音").add("set_notes", track=0, value=[_note(60).to_dict(), _note(64).to_dict()])
        )
        assert batch_res["ok"] is True and batch_res["changed"] is True
        st_stale = client.get(f"/api/projects/{proj.name}/preview-snapshot/status").json()
        assert st_stale["state"] == "stale"
        assert st_stale["exists"] is True

        # 5) 导出全曲 mix.wav 后，自动刷新快照回到 fresh
        monkeypatch.setattr(
            "tsov.webapp.routes.render._export_via_live",
            lambda state, p, out_dir, body: _fake_bounce(p, out_wav=out_dir / "mix.wav")
            and {"ok": True, "dir": str(out_dir), "engine": "live"},
        )
        exp = client.post(
            f"/api/projects/{proj.name}/export",
            json={"mix": True, "buses": False, "stems": False, "midi": False, "midi_stems": False, "allow_silent": True},
        )
        assert exp.status_code == 200
        st_fresh_again = client.get(f"/api/projects/{proj.name}/preview-snapshot/status").json()
        assert st_fresh_again["state"] == "fresh"
        # Formal high-precision export may refresh the replaceable snapshot, but does not enter audition history.
        assert client.get(f"/api/projects/{proj.name}/audition-history").json()["total"] == 1


# ---------------- 前端契约检验 ----------------


def test_frontend_b1_warmup_and_b2_preview_snapshot_contract():
    html = (_WEB_ROOT / "index.html").read_text(encoding="utf-8")
    css = (_WEB_ROOT / "css" / "app.css").read_text(encoding="utf-8")
    events_js = (_WEB_ROOT / "js" / "events.js").read_text(encoding="utf-8")
    api_js = (_WEB_ROOT / "js" / "api.js").read_text(encoding="utf-8")
    state_js = (_WEB_ROOT / "js" / "state.js").read_text(encoding="utf-8")
    snap_js = (_WEB_ROOT / "js" / "preview-snapshot.js").read_text(encoding="utf-8")
    main_js = (_WEB_ROOT / "js" / "main.js").read_text(encoding="utf-8")
    history_js = (_WEB_ROOT / "js" / "audition-history.js").read_text(encoding="utf-8")

    for dom_id in (
        'id="live-warmup-pill"',
        'id="btn-preview-snapshot"',
        'id="btn-switch-live"',
        'id="mi-rebuild-snapshot"',
        'id="mi-audition-history"',
        'id="dlg-audition-history"',
    ):
        assert dom_id in html

    assert ".live-warmup-pill" in css
    assert ".snapshot-btn.playing" in css
    assert "'preview_snapshot'" in events_js
    assert "previewSnapshotStatus" in api_js
    assert "rebuildPreviewSnapshot" in api_js
    assert "previewSnapshotAudioUrl" in api_js
    assert "auditionHistory" in api_js and "audition-history" in history_js
    assert "auditionHistory.init(" in main_js

    for key in ("liveWarmup", "setLiveWarmup", "previewSnapshot", "setPreviewSnapshot", "playingSnapshot"):
        assert key in state_js

    assert "document.createElement('audio')" in snap_js
    assert "switchToLiveFromSnapshot" in snap_js
    assert "previewSnapshot.init(" in main_js
    assert "previewSnapshot.refreshSnapshotStatus(" in main_js


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("fail", [False, True])
def test_p150_last_batch_ready_only_after_ack(tmp_path, monkeypatch, background, fail):
    from threading import Event

    transport = LiveTransport(EventBus())
    project = _Project(Score(tracks=[Track(name="last")]), tmp_path)
    queried = []

    class Client:
        def state(self):
            queried.append(True)
            return {}

    client = Client()
    transport._client = client
    transport._project_name = project.name
    transport._project = project
    transport._progressive_pending_tracks = [0]
    transport._progressive_total_active = 1
    transport._dormant_score_tracks = {0}
    observed = []
    completed = Event()
    publish = transport._publish_live_sync

    def capture(name, payload):
        publish(name, payload)
        if payload["state"] in ("ready", "degraded"):
            completed.set()

    def sync(current, rev):
        observed.append(transport.status(project))
        if fail:
            raise lt.LiveSyncError("injected")

    monkeypatch.setattr(transport, "_publish_live_sync", capture)
    monkeypatch.setattr(transport, "_sync_project_now", sync)
    if background:
        transport._start_progressive_warmup(project, client)
        assert completed.wait(3)
    elif fail:
        with pytest.raises(lt.LiveSyncError, match="injected"):
            transport._wake_all_progressive_tracks(project)
    else:
        transport._wake_all_progressive_tracks(project)
    assert observed[0]["warmup_active"]
    assert observed[0]["warmup_ready"] == 0
    assert observed[0]["warmup"]["pending_tracks"] == [0]
    assert not queried
    if fail:
        assert transport._warmup_snapshot()["pending_tracks"] == [0]
        assert 0 in transport._dormant_score_tracks
        monkeypatch.setattr(transport, "_sync_project_now", lambda *args: None)
        assert transport._wake_all_progressive_tracks(project) is client
    assert transport._warmup_snapshot()["ready"] == 1
    assert not transport._warmup_snapshot()["active"]


def test_p150_device_counter_requires_current_device():
    transport = LiveTransport(EventBus())

    class Client:
        info = {"deviceName": "old device"}
        state_data = {}

        def state(self):
            return self.state_data

    client = Client()
    transport._client = client
    for sample, opened, expected in [
        ({}, None, None),
        ({"deviceName": "", "xruns": 100}, False, None),
        ({"deviceName": "GP-50", "xruns": -1}, True, None),
        ({"deviceName": "GP-50", "xruns": 0}, True, 0),
        ({"deviceName": "GP-50", "xruns": 33}, True, 33),
    ]:
        client.state_data = sample
        status = transport.status()
        assert status["device_open"] is opened
        assert status["xruns"] == expected
        if opened is False:
            assert not status["device_name"]


def test_p150_overload_targets_score_track_after_omitted_audio():
    transport = LiveTransport(EventBus())
    # Empty audio track at score index zero has no engine slot.
    transport._selected = [1, 2]

    class Client:
        def state(self):
            return {"overloadedTracks": [0, 1, 1, -1, 2],
                    "tracks": [{"lastRenderUs": 3300}, {"lastRenderUs": 9700}]}

    transport._client = Client()
    assert transport.status()["overloaded_tracks"] == [2, 1]


def test_p150_failed_old_promotion_does_not_requeue_into_new_host(tmp_path, monkeypatch):
    transport = LiveTransport(EventBus())
    project = _Project(Score(tracks=[Track(name="old")]), tmp_path)
    transport._progressive_pending_tracks = [0]
    transport._dormant_score_tracks = {0}

    def replace_host(current, rev):
        assert transport._warmup_inflight == (0,)
        transport._shutdown_client(send_stop=False)
        transport._progressive_pending_tracks = [2]
        transport._dormant_score_tracks = {2}
        transport._woken_track_uids = {"new"}
        raise lt.LiveSyncError("late failure")

    monkeypatch.setattr(transport, "_sync_project_now", replace_host)
    with transport._lifecycle_lock, pytest.raises(lt.LiveSyncError, match="late failure"):
        transport._sync_progressive_batch(project, [0], 1)
    assert transport._warmup_snapshot()["pending_tracks"] == [2]
    assert transport._dormant_score_tracks == {2}
    assert transport._woken_track_uids == {"new"}
    assert not transport._warmup_retry
