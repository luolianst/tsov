"""快赢批 1 回归测试（P121–P124 前端交互 + P126 驱动释放 + P127 Kontakt 换源 + P128 同步自愈）。"""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host.command import EditBatch
from tsov.webapp import live_transport as lt
from tsov.webapp.live_transport import LiveSyncError, LiveTransport
from tsov.webapp.state import EventBus

_JS_ROOT = Path(__file__).resolve().parents[2] / "tsov" / "web" / "static" / "js"


class _Project:
    def __init__(self, score: Score, root: Path, name: str = "qw1", rev: int = 1) -> None:
        self.name = name
        self.root = root
        self.score = score
        self._rev = rev


def _note(pitch: int = 60) -> Note:
    return Note(start=0.0, end=0.5, pitch_midi=pitch, pitch_hz=261.63, velocity=0.8)


# ---------------- P126：停播/暂停默认延迟保活与显式释驱 ----------------


def test_p126_default_release_delay_keeps_warm_and_zero_releases_immediately(monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_RELEASE_DELAY", raising=False)

    class _Client:
        info = {"sampleRate": 48000.0}

        def __init__(self):
            self.actions: list[str] = []

        def transport(self, action, **kwargs):
            self.actions.append(action)
            return {"ok": True, "playhead": 0}

        def editor_status(self):
            return {"open": False, "count": 0}

        def stop(self):
            pass

    transport = LiveTransport(EventBus())
    client = _Client()
    transport._client = client
    transport._project_name = "p"
    assert transport._release_delay() == 10.0

    # 默认延迟 10s：stop 只下发 stop 并调度延迟释驱，保活热驱动（避免下次点播 ~700ms 延迟）
    transport.stop("p")
    assert client.actions == ["stop"]
    assert transport._release_timer is not None
    transport._release_timer.cancel()
    transport._release_timer = None
    transport._cancel_idle_shutdown()

    # 显式设 TSOV_LIVE_RELEASE_DELAY=0 时仍同步释放设备
    monkeypatch.setenv("TSOV_LIVE_RELEASE_DELAY", "0")
    c_zero = _Client()
    t_zero = LiveTransport(EventBus())
    t_zero._client = c_zero
    t_zero._project_name = "p"
    assert t_zero._release_delay() == 0.0
    t_zero.stop("p")
    assert c_zero.actions == ["stop", "release_device"]
    assert t_zero._release_timer is None
    t_zero._cancel_idle_shutdown()


def test_p126_pause_keeps_device_when_editor_open_and_releases_when_closed(monkeypatch):
    class _Client:
        info = {"sampleRate": 48000.0}

        def __init__(self, editor_open: bool):
            self.actions: list[str] = []
            self._editor_open = editor_open

        def transport(self, action, **kwargs):
            self.actions.append(action)
            return {"ok": True, "playhead": 0}

        def editor_status(self):
            return {"open": self._editor_open, "count": 1 if self._editor_open else 0}

        def stop(self):
            pass

    # 默认延迟保活：pause 仅调度计时器，不立刻 release_device
    monkeypatch.delenv("TSOV_LIVE_RELEASE_DELAY", raising=False)
    t_warm = LiveTransport(EventBus())
    c_warm = _Client(editor_open=False)
    t_warm._client = c_warm
    t_warm._project_name = "p"
    t_warm.pause("p")
    assert c_warm.actions == ["pause"]
    assert t_warm._release_timer is not None
    t_warm._release_timer.cancel()
    t_warm._release_timer = None
    t_warm._cancel_idle_shutdown()

    # TSOV_LIVE_RELEASE_DELAY=0：开窗保持驱动，关窗立刻 release_device
    monkeypatch.setenv("TSOV_LIVE_RELEASE_DELAY", "0")
    t1 = LiveTransport(EventBus())
    c1 = _Client(editor_open=True)
    t1._client = c1
    t1._project_name = "p"
    t1.pause("p")
    assert c1.actions == ["pause"]
    t1._cancel_idle_shutdown()

    t2 = LiveTransport(EventBus())
    c2 = _Client(editor_open=False)
    t2._client = c2
    t2._project_name = "p"
    t2.pause("p")
    assert c2.actions == ["pause", "release_device"]
    t2._cancel_idle_shutdown()


def test_p126_release_timeout_forces_sidecar_shutdown(monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_RELEASE_DELAY", raising=False)

    class _HangRelease:
        info = {"sampleRate": 48000.0}

        def __init__(self):
            self.shutdown_called = False

        def transport(self, action, **kwargs):
            if action == "release_device":
                time.sleep(0.5)
            return {"ok": True}

        def stop(self):
            self.shutdown_called = True

    transport = LiveTransport(EventBus())
    assert transport._release_timeout == 2.0
    transport._release_timeout = 0.15
    client = _HangRelease()
    transport._client = client
    transport._project_name = "p"
    transport._release_device()
    assert transport._client is None
    assert client.shutdown_called is True


def test_p126_release_device_endpoint_and_ui_button(tmp_path):
    from fastapi.testclient import TestClient
    from tsov.webapp import create_app

    app = create_app(output_dir=tmp_path)
    client = TestClient(app)

    # 无活跃宿主时幂等返回 released=False
    r0 = client.post("/api/live/release-device")
    assert r0.status_code == 200
    assert r0.json() == {"ok": True, "released": False, "had_client": False}

    # 有活跃宿主（即便插件窗打开）时显式点击立即释放驱动
    class _FakeClient:
        info = {"sampleRate": 48000.0}

        def __init__(self):
            self.actions: list[str] = []

        def transport(self, action, **kwargs):
            self.actions.append(action)
            return {"ok": True}

        def editor_status(self):
            return {"open": True, "count": 1}

        def stop(self):
            pass

    fake = _FakeClient()
    app.state.tsov.live._client = fake
    app.state.tsov.live._project_name = "demo"
    r1 = client.post("/api/live/release-device")
    assert r1.status_code == 200
    assert r1.json() == {"ok": True, "released": True, "had_client": True}
    assert "release_device" in fake.actions
    app.state.tsov.live._cancel_idle_shutdown()

    # 前端按钮 DOM 存在性检查
    html = (_JS_ROOT.parent / "index.html").read_text(encoding="utf-8")
    assert 'id="btn-release-audio"' in html


# ---------------- P127：Kontakt 换音源不再残留旧 .state / 跨轨串味 ----------------


def test_p127_set_instrument_clears_stale_preset_and_params():
    score = Score(
        title="p",
        tracks=[
            Track(
                name="guitar",
                instrument=Instrument(
                    program=r"vst3:C:\Program Files\Common Files\VST3\Kontakt 8.vst3",
                    preset={"kind": "state", "path": r"output\.tsov-editor\kontakt.state"},
                    params={"Gain": 0.6},
                    source_id="vst3:kontakt",
                ),
                notes=[_note()],
            )
        ],
    )
    out, res = EditBatch("换音源").add(
        "set_instrument", track=0, value={"program": "piano"}
    ).apply(score)
    assert res.ok is True
    inst = out.tracks[0].instrument
    assert inst.program == "piano"
    assert inst.preset is None
    assert inst.params == {}
    assert inst.source_id == ""


def test_p127_manifest_sfz_ignores_stale_preset_and_kontakt_skips_global_state(tmp_path, monkeypatch):
    fake_sfizz = tmp_path / "sfizz.vst3"
    fake_sfizz.write_bytes(b"sfizz")
    fake_kontakt = tmp_path / "Kontakt 8.vst3"
    fake_kontakt.write_bytes(b"kontakt")
    stale_kontakt_state = tmp_path / "stale-kontakt.state"
    stale_kontakt_state.write_bytes(b"KONTAKT-OLD")
    global_kontakt_state = tmp_path / "global-kontakt.state"
    global_kontakt_state.write_bytes(b"KONTAKT-GLOBAL")

    sfz = tmp_path / "violin.sfz"
    sfz.write_text("<region> sample=a.wav key=60\n", encoding="utf-8")

    state_dir = tmp_path / ".tsov-editor"
    monkeypatch.setattr("tsov.host.sfizz_state._DEFAULT_STATE_DIR", state_dir)
    monkeypatch.setattr(
        lt,
        "_resolve_plugin",
        lambda prog: fake_sfizz if "sfizz" in prog.lower() else fake_kontakt,
    )
    monkeypatch.setattr(lt, "editor_state_path", lambda _p: global_kontakt_state)

    score = Score(
        title="p",
        tracks=[
            Track(
                name="violin",
                instrument=Instrument(
                    program=f"sfz:{sfz}",
                    preset={"kind": "state", "path": str(stale_kontakt_state)},
                ),
                notes=[_note(69)],
            ),
            Track(
                name="kontakt-fresh",
                instrument=Instrument(program=f"vst3:{fake_kontakt}", preset=None),
                notes=[_note(60)],
            ),
        ],
    )
    tracks, selected = LiveTransport(EventBus())._manifest_for(_Project(score, tmp_path))
    assert selected == [0, 1]
    assert Path(tracks[0]["state"]).parent == state_dir.resolve()
    assert Path(tracks[0]["state"]) != stale_kontakt_state.resolve()
    assert "state" not in tracks[1]


def test_p127_graph_patch_replaces_track_when_state_cleared():
    transport = LiveTransport(EventBus())
    prev = [{"uid": "trk-0", "type": "vst3", "plugin": "Kontakt 8.vst3", "state": "a.state", "effects": []}]
    curr = [{"uid": "trk-0", "type": "vst3", "plugin": "Kontakt 8.vst3", "effects": []}]
    ops = transport._compile_graph_patch(previous_tracks=prev, current_tracks=curr)
    assert any(op["op"] == "replace_track_source" and op["track_uid"] == "trk-0" for op in ops)


# ---------------- P128：degraded 态点播自愈，不再永久锁死 503 ----------------


def test_p128_ensure_latest_live_sync_recovers_from_degraded_worker(tmp_path, monkeypatch):
    score = Score(
        title="p",
        tracks=[Track(name="piano", instrument=Instrument(program="piano"), notes=[_note()])],
    )
    project = _Project(score, tmp_path, name="p", rev=3)
    transport = LiveTransport(EventBus())
    worker = transport._worker_for("p", create=True)
    worker.mark_degraded(3, "transient patch failure")

    sync_calls: list[int] = []

    def _fake_sync(proj, rev):
        sync_calls.append(rev)
        transport._synced_rev = rev
        worker.mark_synced(rev)

    monkeypatch.setattr(transport, "_sync_project_now", _fake_sync)
    transport._ensure_latest_live_sync(project)
    assert sync_calls == [3]
    assert transport.live_sync_status("p")["state"] == "ready"
    worker.cancel()


def test_p128_ensure_latest_live_sync_rebuilds_broken_sidecar_once(tmp_path, monkeypatch):
    score = Score(
        title="p",
        tracks=[Track(name="piano", instrument=Instrument(program="piano"), notes=[_note()])],
    )
    project = _Project(score, tmp_path, name="p", rev=4)
    transport = LiveTransport(EventBus())
    worker = transport._worker_for("p", create=True)
    worker.mark_degraded(4, "old sidecar wedged")

    class _OldClient:
        def editor_status(self):
            return {"open": False, "count": 0}

        def stop(self):
            pass

    transport._client = _OldClient()
    transport._project_name = "p"

    attempts = {"n": 0}
    shutdowns = {"n": 0}

    def _fake_shutdown(*, send_stop=True):
        shutdowns["n"] += 1
        transport._client = None

    def _fake_sync(proj, rev):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise LiveSyncError("graph_patch failed on wedged sidecar")
        transport._synced_rev = rev
        worker.mark_synced(rev)

    monkeypatch.setattr(transport, "_shutdown_client", _fake_shutdown)
    monkeypatch.setattr(transport, "_sync_project_now", _fake_sync)

    transport._ensure_latest_live_sync(project)
    assert attempts["n"] == 2
    assert shutdowns["n"] == 1
    assert transport.live_sync_status("p")["state"] == "ready"
    worker.cancel()


# ---------------- P121–P124：前端模块逻辑与 ESM 语法契约 ----------------


def test_p121_to_p124_frontend_contracts_and_esm_syntax():
    main_js = (_JS_ROOT / "main.js").read_text(encoding="utf-8")
    state_js = (_JS_ROOT / "state.js").read_text(encoding="utf-8")
    tools_js = (_JS_ROOT / "editor" / "tools.js").read_text(encoding="utf-8")
    timeline_js = (_JS_ROOT / "timeline.js").read_text(encoding="utf-8")
    roll_js = (_JS_ROOT / "editor" / "roll.js").read_text(encoding="utf-8")

    # P121: backToLanes preserves scrollSec instead of calling fitView
    back_fn = main_js.split("function backToLanes()", 1)[1].split("}", 1)[0]
    assert "fitView(" not in back_fn
    assert "scrollSec" in back_fn

    # 标尺左键吸附跟随工具栏吸附开关/网格（store.snapFrac）
    assert "function snapRulerT(" in timeline_js
    assert "store.snapFrac" in timeline_js
    assert "seekTo(snapRulerT(" in timeline_js

    # P123: snapFrac & snapGrid persisted in localStorage
    assert "localStorage.setItem('tsov.snapFrac'" in state_js
    assert "localStorage.setItem('tsov.snapGrid'" in state_js
    assert "_savedStr('tsov.snapFrac'" in state_js
    assert "store.snapGrid" in tools_js

    # P124: Escape clears selection before backToLanes, Ctrl+Shift+A registered, blank click clears selection
    assert "id: 'deselect_notes'" in main_js
    assert "Ctrl+Shift+A" in main_js
    assert "store.selection.indices.length" in main_js
    assert "store.selection.indices.length > 0" in roll_js

    # ESM syntax check + snapRulerT behavior check via node (if node available)
    node = shutil.which("node")
    if node:
        for rel in (
            "main.js",
            "state.js",
            "timeline.js",
            "i18n-en.js",
            "editor/tools.js",
            "editor/roll.js",
        ):
            proc = subprocess.run(
                [node, "--check", str(_JS_ROOT / rel)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, f"ESM syntax error in {rel}: {proc.stderr}"

        snap_fn_src = timeline_js.split("function snapRulerT(t, e) {", 1)[1].split("\n}", 1)[0]
        probe_js = (
            "const store = { snapFrac: 0 };\n"
            "const tempo = () => 120;\n"
            "function snapRulerT(t, e) {" + snap_fn_src + "\n}\n"
            "const assert = require('assert');\n"
            "assert(Math.abs(snapRulerT(0.23, {}) - 0.23) < 1e-9);\n"
            "store.snapFrac = 1 / 3;\n"
            "assert(Math.abs(snapRulerT(0.20, {}) - (1 / 6)) < 1e-9);\n"
            "assert(Math.abs(snapRulerT(0.20, { altKey: true }) - 0.20) < 1e-9);\n"
        )
        proc = subprocess.run([node, "-e", probe_js], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"snapRulerT check failed: {proc.stderr}"


def test_cold_start_concurrent_unmute_not_swallowed_by_seed_baseline(tmp_path, monkeypatch):
    """冷启 load_graph 期间发生的取消静音，不得被 seed_baseline 用最新 Score 吞掉。"""
    from tsov.host.project import Project

    score = Score(
        title="race",
        tempo=120.0,
        tracks=[
            Track(
                name="frozen_t0",
                instrument=Instrument(program="piano"),
                mute=True,
                notes=[_note(60)],
            )
        ],
    )
    project = Project.create("race", score, parent=tmp_path)
    transport = LiveTransport(EventBus())

    class _FakeClient:
        def __init__(self):
            self.info = {"sampleRate": 44100.0}
            self.revision = 0
            self.graph_rev = 1
            self.patches: list[list[dict]] = []
            self.loaded_graphs: list[dict] = []

        def load_graph(self, graph, revision=None):
            self.loaded_graphs.append(graph)
            self.revision = 1
            # 模拟冷启 load_graph 期间并发来了取消静音编辑
            project.score.tracks[0].mute = False
            project._rev = 1
            return {"ok": True, "revision": 1, "graph_rev": 2}

        def patch(self, ops, revision=None):
            self.patches.append(list(ops))
            self.revision = int(self.revision) + 1
            return {"ok": True, "revision": self.revision}

        def set_metronome(self, *args, **kwargs):
            return {"ok": True}

        def editor_status(self):
            return {"open": False, "count": 0}

        def stop(self):
            pass

    fake = _FakeClient()

    def _fake_start_sidecar(proj, *, tracks, buses, master_effects, selected):
        from tsov.host.live import score_to_graph

        g = score_to_graph(proj.score, sample_rate=44100.0)
        g["tracks"] = [g["tracks"][i] for i in selected]
        fake.load_graph(g, revision=0)
        transport._last_loaded_graph = g
        mf = tmp_path / "m.json"
        mf.write_text("[]", encoding="utf-8")
        return fake, mf, "Exclusive"

    monkeypatch.setattr(transport, "_start_sidecar", _fake_start_sidecar)
    transport._sync_project_now(project, 0)

    assert len(fake.loaded_graphs) == 1
    assert fake.loaded_graphs[0]["tracks"][0]["mute"] is True
    assert any(
        op.get("op") == "set_track_mix" and op.get("track") == 0 and op.get("mute") is False
        for ops in fake.patches
        for op in ops
    )
    transport._cancel_idle_shutdown()


def test_invalidate_wait_synchronously_detaches_and_shuts_down(tmp_path):
    """invalidate(wait=True) 必须立即解绑工程回调并同步关闭 sidecar。"""
    from tsov.host.project import Project

    score = Score(
        title="inv",
        tempo=120.0,
        tracks=[Track(name="p", instrument=Instrument(program="piano"), notes=[_note()])],
    )
    project = Project.create("inv", score, parent=tmp_path)
    transport = LiveTransport(EventBus())

    class _FakeClient:
        info = {"sampleRate": 44100.0}
        revision = 1

        def __init__(self):
            self.stopped = False

        def transport(self, action, **kwargs):
            return {"ok": True}

        def stop(self):
            self.stopped = True

    fake = _FakeClient()
    project._live_client = fake
    project._live_sync_callback = transport.sync_live_state
    transport._client = fake
    transport._project = project
    transport._project_name = "inv"

    res = transport.invalidate("inv", wait=True)
    assert res["ok"] is True
    assert project._live_client is None
    assert project._live_sync_callback is None
    assert transport._client is None
    assert fake.stopped is True


def test_compile_graph_patch_emits_replace_track_source_on_audio_generation_bump():
    """force=True 同 asset_id 重冻导致 generation +1 时，必须产出 replace_track_source。"""
    transport = LiveTransport(EventBus())
    prev = [
        {
            "uid": "trk-0",
            "type": "audio",
            "path": r"D:\proj\.stem-cache\ab\abcdef.wav",
            "name": "t0",
            "generation": 1,
            "effects": [],
        }
    ]
    curr = [
        {
            "uid": "trk-0",
            "type": "audio",
            "path": r"D:\proj\.stem-cache\ab\abcdef.wav",
            "name": "t0",
            "generation": 2,
            "effects": [],
        }
    ]
    ops = transport._compile_graph_patch(previous_tracks=prev, current_tracks=curr)
    assert any(
        op.get("op") == "replace_track_source"
        and op.get("track_uid") == "trk-0"
        and op.get("instance_generation") == 2
        for op in ops
    )
