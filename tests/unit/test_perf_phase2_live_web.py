"""Phase 2 live-host/Web contracts with no audio device or real VST3 dependency."""

from __future__ import annotations

import io
import json
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tsov.core.notes import Note
from tsov.core.score import Effect, Instrument, Score, Track
from tsov.host.host_client import HostClient
from tsov.web import create_app
from tsov.webapp.models import LiveBounceIn, LiveOpenEditorIn
from tsov.webapp.routes.playback import _watch_editor_close, _window_matches
from tsov.webapp.live_transport import LiveTransport
from tsov.webapp.state import EventBus

from unit._cleanup import rmtree_force


ROOT = Path(__file__).resolve().parents[2]


class _FakeSocket:
    def __init__(self) -> None:
        self.timeouts: list[float] = []
        self.sent = bytearray()

    def settimeout(self, value: float) -> None:
        self.timeouts.append(float(value))

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


class _Project:
    def __init__(self, score: Score, root: Path, name: str = "p1") -> None:
        self.score = score
        self.root = root
        self.name = name
        self._rev = 0

    def attach_live(self, client: HostClient) -> None:
        self._live_client = client


def _score(*, program: str = "piano", effect_type: str | None = None) -> Score:
    effects = [Effect(type=effect_type, params={})] if effect_type else []
    return Score(
        title="contract",
        tracks=[
            Track(
                name="track",
                instrument=Instrument(program=program, effects=effects),
                notes=[
                    Note(
                        start=0.0,
                        end=0.5,
                        pitch_midi=60,
                        pitch_hz=261.63,
                        velocity=0.8,
                    )
                ],
            )
        ],
    )


def test_host_client_request_timeout_is_temporary_and_restored(monkeypatch):
    client = HostClient("manifest.json")
    sock = _FakeSocket()
    client.sock = sock
    client._reader = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}) + "\n"
    )

    assert client.request("hello", timeout=2.5) == {"ok": True}
    assert sock.timeouts == [2.5, 30.0]

    client._reader = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"ok": True}}) + "\n"
    )
    assert client.request("hello") == {"ok": True}
    assert sock.timeouts == [2.5, 30.0, 30.0, 30.0]

    class _FailingReader:
        def readline(self):
            raise TimeoutError("timed out")

    client._reader = _FailingReader()
    with pytest.raises(TimeoutError):
        client.request("state", timeout=1.25)
    assert sock.timeouts[-2:] == [1.25, 30.0]


def test_host_client_offline_bounce_rpc_contract(monkeypatch):
    client = HostClient("manifest.json")
    captured = {}

    def fake_request(method, params=None, *, timeout=None):
        captured.update({"method": method, "params": params, "timeout": timeout})
        return {"ok": True, "out_wav": params["out_wav"]}

    monkeypatch.setattr(client, "request", fake_request)
    result = client.offline_bounce(
        "out/mix.wav",
        stems_dir="out/stems",
        start=1.25,
        duration=4.5,
        bit_depth=24,
        tracks=[0, 2],
    )

    assert result["ok"] is True
    assert captured == {
        "method": "offline_bounce",
        "params": {
            "out_wav": "out/mix.wav",
            "stems_dir": "out/stems",
            "start": 1.25,
            "duration": 4.5,
            "bit_depth": 24,
            "tracks": [0, 2],
        },
        "timeout": 600.0,
    }


def test_live_request_models_keep_public_defaults():
    bounce = LiveBounceIn()
    assert bounce.out_wav == ""
    assert bounce.stems_dir is None
    assert bounce.start == 0.0
    assert bounce.duration is None
    assert bounce.bit_depth == 16
    assert bounce.tracks is None

    editor = LiveOpenEditorIn()
    assert editor.track == 0
    assert editor.fx is None
    assert editor.wait_close is True
    assert editor.timeout == 150.0


def test_live_transport_default_and_global_block_size(monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_BLOCK_SIZE", raising=False)
    monkeypatch.setattr(
        "tsov.webapp.live_transport.get_global_settings",
        lambda: {},
    )
    assert LiveTransport(EventBus())._block_size == 256

    monkeypatch.setattr(
        "tsov.webapp.live_transport.get_global_settings",
        lambda: {"live_block_size": 512},
    )
    assert LiveTransport(EventBus())._block_size == 512

    monkeypatch.setenv("TSOV_LIVE_BLOCK_SIZE", "132")
    assert LiveTransport(EventBus())._block_size == 132


def test_live_transport_set_block_size_persists_validates_and_marks_pending(monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_BLOCK_SIZE", raising=False)
    monkeypatch.setattr(
        "tsov.webapp.live_transport.get_global_settings",
        lambda: {},
    )
    persisted = []
    monkeypatch.setattr(
        "tsov.webapp.live_transport.set_global_settings",
        lambda patch: persisted.append(dict(patch)) or dict(patch),
    )
    transport = LiveTransport(EventBus())

    assert transport.set_block_size(512) == {
        "ok": True,
        "block_size": 512,
        "restarted": False,
    }
    assert transport._block_size == 512
    assert persisted == [{"live_block_size": 512}]

    for invalid in (0, 128, 256.5, True):
        with pytest.raises(ValueError):
            transport.set_block_size(invalid)  # type: ignore[arg-type]

    transport._client = object()  # type: ignore[assignment]
    transport._project = object()
    transport._stop.clear()
    assert transport.set_block_size(256) == {
        "ok": True,
        "block_size": 256,
        "restarted": False,
        "pending_restart": True,
    }


def test_live_transport_set_block_size_restarts_idle_sidecar(monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_BLOCK_SIZE", raising=False)
    monkeypatch.setattr(
        "tsov.webapp.live_transport.get_global_settings",
        lambda: {},
    )
    monkeypatch.setattr(
        "tsov.webapp.live_transport.set_global_settings",
        lambda patch: dict(patch),
    )

    class _RestartClient:
        def __init__(self):
            self.block_size = 132
            self.info = {"sampleRate": 44100.0}
            self.restarted = 0
            self.loaded = []
            self.transport_calls = []

        def state(self):
            return {"playing": False, "playhead": 882}

        def editor_status(self):
            return {"open": False, "windows": []}

        def close_editor(self, **params):
            return {"ok": True, **params}

        def restart(self):
            self.restarted += 1
            return self.info

        def load_graph(self, graph, revision=0):
            self.loaded.append((graph, revision))
            return {"ok": True}

        def transport(self, action, **params):
            self.transport_calls.append((action, params))
            return {"ok": True}

        def set_metronome(self, enabled, **params):
            self.transport_calls.append(("metronome", {"enabled": enabled, **params}))
            return {"ok": True}

    project = _Project(_score(), ROOT)
    client = _RestartClient()
    transport = LiveTransport(EventBus())
    transport._client = client
    transport._project = project
    transport._project_name = project.name
    transport._selected = [0]
    transport._stop.set()
    monkeypatch.setattr(transport, "_ensure_latest_live_sync", lambda project: None)

    assert transport.set_block_size(512) == {
        "ok": True,
        "block_size": 512,
        "restarted": True,
    }
    assert client.block_size == 512
    assert client.restarted == 1
    assert client.loaded and client.loaded[0][1] == 0
    assert ("seek", {"position": 882}) in client.transport_calls


def test_live_transport_pending_block_size_applies_after_playback(monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_BLOCK_SIZE", raising=False)
    monkeypatch.setattr(
        "tsov.webapp.live_transport.get_global_settings",
        lambda: {},
    )
    monkeypatch.setattr(
        "tsov.webapp.live_transport.set_global_settings",
        lambda patch: dict(patch),
    )

    class _PlayingClient:
        def __init__(self):
            self.block_size = 132
            self.info = {"sampleRate": 44100.0}
            self.restarted = 0

        def state(self):
            return {"playing": False, "playhead": 0}

        def editor_status(self):
            return {"open": False, "windows": []}

        def restart(self):
            self.restarted += 1

        def load_graph(self, graph, revision=0):
            return {"ok": True}

        def transport(self, action, **params):
            return {"ok": True}

        def set_metronome(self, enabled, **params):
            return {"ok": True}

    project = _Project(_score(), ROOT)
    client = _PlayingClient()
    transport = LiveTransport(EventBus())
    transport._client = client
    transport._project = project
    transport._project_name = project.name
    transport._selected = [0]
    transport._stop.clear()
    monkeypatch.setattr(transport, "_ensure_latest_live_sync", lambda project: None)
    monkeypatch.setattr(transport, "_schedule_release", lambda: None)

    pending = transport.set_block_size(512)
    assert pending["pending_restart"] is True
    assert transport._pending_block_size == 512
    assert client.restarted == 0

    transport._stop.set()
    transport._apply_pending_block_size_now()

    assert transport._pending_block_size is None
    assert client.block_size == 512
    assert client.restarted == 1


class _StateClient:
    def __init__(self, state: dict, *, sample_rate: float = 44100.0) -> None:
        self._state = state
        self.info = {"sampleRate": sample_rate}

    def state(self) -> dict:
        return dict(self._state)


@pytest.mark.parametrize(
    ("program", "effect_type"),
    [
        ("vst2:LegacySynth", None),
        ("piano", "vst2:LegacyFx"),
    ],
)
def test_live_transport_status_detects_vst2(
    monkeypatch,
    program,
    effect_type,
):
    monkeypatch.delenv("TSOV_LIVE_BLOCK_SIZE", raising=False)
    monkeypatch.setattr(
        "tsov.webapp.live_transport.get_global_settings",
        lambda: {},
    )
    project = _Project(_score(program=program, effect_type=effect_type), ROOT)
    transport = LiveTransport(EventBus())
    transport._client = _StateClient(
        {
            "playing": True,
            "sampleRate": 48000,
            "blockSize": 256,
            "renderLoad": 0.93,
            "peakRenderLoad": 0.97,
            "budgetUs": 5800.0,
            "overloadedTracks": [0, "1", 0],
        }
    )
    transport._project = project
    transport._project_name = project.name
    transport._stop.clear()

    status = transport.status(project)

    assert status["running"] is True
    assert status["project"] == "p1"
    assert status["playing"] is True
    assert status["block_size"] == 256
    assert status["sample_rate"] == 48000
    assert status["render_load"] == 0.93
    assert status["peak_render_load"] == 0.97
    assert status["overloaded_tracks"] == [0, 1]
    assert status["budget_us"] == 5800.0
    assert status["graph_compatible"] is False
    assert status["graph_incompatible_reason"] == "contains vst2 plugin"


def test_live_transport_status_old_sidecar_defaults_are_safe(monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_BLOCK_SIZE", raising=False)
    monkeypatch.setattr(
        "tsov.webapp.live_transport.get_global_settings",
        lambda: {},
    )
    project = _Project(_score(), ROOT)
    transport = LiveTransport(EventBus())
    transport._client = _StateClient({"playing": False, "sampleRate": 44100})
    transport._project = project
    transport._project_name = project.name

    status = transport.status(project)

    assert status["render_load"] == 0.0
    assert status["peak_render_load"] == 0.0
    assert status["overloaded_tracks"] == []
    assert status["budget_us"] == 0.0
    assert status["block_size"] == 256
    assert status["graph_compatible"] is True
    assert status["graph_incompatible_reason"] is None


def test_live_transport_playhead_event_carries_render_metrics(monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_BLOCK_SIZE", raising=False)
    monkeypatch.setattr(
        "tsov.webapp.live_transport.get_global_settings",
        lambda: {},
    )

    class _StreamClient:
        def state(self):
            return {
                "playing": True,
                "playhead": 22050,
                "outputLatencySamples": 0,
                "masterPeak": 0.8,
                "masterPeakL": 0.25,
                "masterPeakR": 0.5,
                "blockSize": 512,
                "renderLoad": 0.93,
                "peakRenderLoad": 0.98,
                "budgetUs": 11600.0,
                "overloadedTracks": [0],
            }

    bus = EventBus()
    events = []
    monkeypatch.setattr(bus, "publish", lambda project, event, data: events.append((event, data)))
    transport = LiveTransport(bus)
    transport._stop.clear()
    monkeypatch.setattr(
        "tsov.webapp.live_transport.time.sleep",
        lambda _delay: transport._stop.set(),
    )

    transport._stream_playhead(_StreamClient(), "p1", 44100.0)

    assert events == [
        (
            "playhead",
            {
                "playhead": 0.5,
                "playing": True,
                "xruns": 0,
                "masterPeak": 0.8,
                "masterPeakL": 0.25,
                "masterPeakR": 0.5,
                "outputLatencySamples": 0,
                "render_load": 0.93,
                "peak_render_load": 0.98,
                "overloaded_tracks": [0],
                "budget_us": 11600.0,
                "block_size": 512,
            },
        )
    ]


def test_live_transport_bounce_uses_score_duration_and_live_client(monkeypatch):
    project = _Project(_score(), ROOT)
    transport = LiveTransport(EventBus())
    captured = {}

    class _BounceClient:
        def offline_bounce(self, out_wav, **params):
            captured.update({"out_wav": out_wav, **params})
            return {"ok": True}

    monkeypatch.setattr(transport, "_ensure_latest_live_sync", lambda project: None)
    monkeypatch.setattr(transport, "_ensure_client", lambda project: _BounceClient())

    assert transport.bounce_offline(project, out_wav=str(ROOT / "mix.wav")) == {"ok": True}
    assert captured["duration"] == pytest.approx(1.5)
    assert captured["start"] == 0.0
    assert captured["bit_depth"] == 16
    assert captured["tracks"] is None


def _web_score() -> dict:
    return {
        "title": "web-live",
        "tempo": 120.0,
        "key_candidates": [{"key": "C major", "confidence": 0.8}],
        "tracks": [
            {
                "name": "piano",
                "instrument": {
                    "backend": "fluidsynth",
                    "program": "piano",
                    "volume": 0.8,
                    "effects": [],
                },
                "notes": [],
            }
        ],
        "meta": {},
    }


@pytest.fixture()
def web_env(monkeypatch):
    out_dir = ROOT / "output" / f"phase2-live-web-{uuid.uuid4().hex[:10]}"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "tsov.webapp.config.AGENT_SESSION_DIR",
        str(out_dir / "agent-sessions"),
    )
    app = create_app(output_dir=out_dir)
    client = TestClient(app)
    response = client.post(
        "/api/projects",
        json={"name": "p1", "score": _web_score()},
    )
    assert response.status_code == 200
    try:
        yield {"app": app, "client": client, "out_dir": out_dir}
    finally:
        rmtree_force(out_dir)


def test_live_status_and_block_size_routes(web_env, monkeypatch):
    live = web_env["app"].state.tsov.live
    seen = {}

    def fake_status(project=None):
        seen["project"] = project.name if project is not None else None
        return {"running": True, "project": "p1", "block_size": 256}

    monkeypatch.setattr(live, "status", fake_status)
    response = web_env["client"].get("/api/live/status", params={"project": "p1"})
    assert response.status_code == 200
    assert response.json()["block_size"] == 256
    assert seen["project"] == "p1"

    called = []
    monkeypatch.setattr(
        live,
        "set_block_size",
        lambda size: called.append(size) or {
            "ok": True,
            "block_size": size,
            "restarted": False,
        },
    )
    response = web_env["client"].post("/api/live/block-size", json={"block_size": 512})
    assert response.status_code == 200
    assert response.json()["block_size"] == 512
    assert called == [512]
    assert web_env["client"].post(
        "/api/live/block-size",
        json={"block_size": 128},
    ).status_code == 400


def test_live_bounce_route_defaults_path_and_rejects_escape(web_env, monkeypatch):
    live = web_env["app"].state.tsov.live
    captured = {}

    def fake_bounce(project, **kwargs):
        captured.update(kwargs)
        return {"ok": True, "out_wav": kwargs["out_wav"]}

    monkeypatch.setattr(live, "bounce_offline", fake_bounce)
    response = web_env["client"].post(
        "/api/projects/p1/live/bounce",
        json={"start": 0.5, "tracks": [0]},
    )
    assert response.status_code == 200
    expected = (web_env["out_dir"] / "p1" / ".render-cache" / "live_bounce.wav").resolve()
    assert Path(captured["out_wav"]) == expected
    assert captured["start"] == 0.5
    assert captured["tracks"] == [0]

    allowed = (web_env["out_dir"] / "shared-bounce.wav").resolve()
    allowed_stems = (web_env["out_dir"] / "shared-stems").resolve()
    response = web_env["client"].post(
        "/api/projects/p1/live/bounce",
        json={"out_wav": str(allowed), "stems_dir": str(allowed_stems)},
    )
    assert response.status_code == 200
    assert Path(captured["out_wav"]) == allowed
    assert Path(captured["stems_dir"]) == allowed_stems

    outside = (ROOT / f"outside-{uuid.uuid4().hex}.wav").resolve()
    response = web_env["client"].post(
        "/api/projects/p1/live/bounce",
        json={"out_wav": str(outside)},
    )
    assert response.status_code == 400


def test_live_open_editor_route_uses_instrument_and_effect_paths(web_env, monkeypatch):
    live = web_env["app"].state.tsov.live
    calls = []

    monkeypatch.setattr(
        live,
        "open_instrument_editor",
        lambda score, track, *, project: calls.append(("instrument", track)) or {
            "ok": True,
            "state_path": "editor.state",
        },
    )
    monkeypatch.setattr(
        live,
        "open_effect_editor",
        lambda score, target, track, fx, *, project: calls.append(("effect", target, track, fx)) or {
            "ok": True,
            "state_path": "effect.state",
        },
    )

    response = web_env["client"].post(
        "/api/projects/p1/live/open-editor",
        json={"track": 0, "wait_close": False},
    )
    assert response.status_code == 200
    assert response.json()["watch_started"] is False

    response = web_env["client"].post(
        "/api/projects/p1/live/open-editor",
        json={"track": 0, "fx": 1, "wait_close": False},
    )
    assert response.status_code == 200
    assert calls == [
        ("instrument", 0),
        ("effect", "track", 0, 1),
    ]


def test_live_open_editor_route_passes_the_named_project(web_env, monkeypatch):
    response = web_env["client"].post(
        "/api/projects",
        json={"name": "p2", "score": _web_score()},
    )
    assert response.status_code == 200

    live = web_env["app"].state.tsov.live
    calls = []
    monkeypatch.setattr(
        live,
        "open_instrument_editor",
        lambda score, track, *, project: calls.append(
            ("instrument", project.name, score, track)
        ) or {"ok": True, "state_path": "instrument.state"},
    )
    monkeypatch.setattr(
        live,
        "open_effect_editor",
        lambda score, target, track, fx, *, project: calls.append(
            ("effect", project.name, score, target, track, fx)
        ) or {"ok": True, "state_path": "effect.state"},
    )

    instrument = web_env["client"].post(
        "/api/projects/p2/live/open-editor",
        json={"track": 0, "wait_close": False},
    )
    effect = web_env["client"].post(
        "/api/projects/p2/live/open-editor",
        json={"track": 0, "fx": 0, "wait_close": False},
    )

    assert instrument.status_code == 200
    assert effect.status_code == 200
    assert [call[:2] for call in calls] == [
        ("instrument", "p2"),
        ("effect", "p2"),
    ]


def test_live_editor_window_match_keeps_zero_indices():
    opened = {
        "target": "effect",
        "track": 0,
        "fx_index": 0,
        "window_uid": "window-0",
    }
    window = {
        "target": "effect",
        "score_track": 0,
        "track": 0,
        "fx_index": 0,
        "window_uid": "window-0",
    }
    assert _window_matches(window, opened, track=0, fx=0) is True


def test_live_editor_watch_persists_once_after_close(web_env, monkeypatch):
    live = web_env["app"].state.tsov.live
    responses = [
        {
            "open": True,
            "windows": [
                {
                    "target": "effect",
                    "score_track": 0,
                    "fx_index": 0,
                    "window_uid": "window-0",
                }
            ],
        },
        {"open": False, "windows": []},
    ]
    persisted = []
    monkeypatch.setattr(live, "editor_status", lambda name: responses.pop(0))
    monkeypatch.setattr(
        "tsov.webapp.routes.playback._persist_editor_state",
        lambda state, project, **params: persisted.append(params) or {"ok": True},
    )
    monkeypatch.setattr(
        "tsov.webapp.routes.playback.time.sleep",
        lambda seconds: None,
    )
    project = web_env["app"].state.tsov.get_project("p1")
    opened = {
        "target": "effect",
        "score_track": 0,
        "fx_index": 0,
        "state_path": str(web_env["out_dir"] / "editor.state"),
        "window_uid": "window-0",
    }

    _watch_editor_close(
        web_env["app"].state.tsov,
        project,
        opened,
        LiveOpenEditorIn(track=0, fx=0, wait_close=True, timeout=0.05),
    )

    assert persisted == [
        {
            "target": "effect",
            "track": 0,
            "fx_index": 0,
            "state_path": str(web_env["out_dir"] / "editor.state"),
            "saved_in_process": False,
        }
    ]


def test_open_instrument_editor_skips_prewarm_when_other_track_stale(web_env, monkeypatch):
    """ADR-0031：他轨冻结过期时，live manifest 校验在参数预热前快速失败并让开窗落回 vst_worker。"""
    from tsov.host import vst_worker as vw

    app = web_env["app"]
    proj = app.state.tsov.get_project("p1")
    fake_plugin = web_env["out_dir"] / "FakePlugin.vst3"
    fake_plugin.write_bytes(b"vst3-placeholder")
    proj.score.tracks = [
        Track(
            name="frozen_old",
            instrument=Instrument(program="piano"),
            notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
            freeze={
                "asset_id": "abcd1234",
                "content_hash": "deadbeef1234",
                "sample_rate": 44100,
                "length": 1.5,
            },
        ),
        Track(
            name="unfrozen_vst",
            instrument=Instrument(program=f"vst3:{fake_plugin}", params={"Attack": 0.3}),
            notes=[Note(start=0.0, end=0.5, pitch_midi=64, pitch_hz=329.63, velocity=0.8)],
        ),
    ]
    proj.save()

    prewarm_calls = []
    monkeypatch.setattr(
        app.state.tsov.live,
        "_prewarm_vst3_param_cache",
        lambda project: prewarm_calls.append(project.name),
    )
    opened = []
    monkeypatch.setattr(
        vw,
        "open_editor",
        lambda path, **kwargs: opened.append(path) or {"opened": True, "path": path},
    )

    resp = web_env["client"].post(
        "/api/projects/p1/batch",
        json={"label": "打开插件界面", "commands": [{"op": "open_instrument_editor", "track": 1}]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["applied"] == 1
    assert prewarm_calls == []
    assert opened == [str(fake_plugin)]


def test_live_web_static_contracts():
    static = ROOT / "tsov" / "web" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    api_js = (static / "js" / "api.js").read_text(encoding="utf-8")
    state_js = (static / "js" / "state.js").read_text(encoding="utf-8")
    playback_js = (static / "js" / "playback.js").read_text(encoding="utf-8")
    warnings_js = (static / "js" / "warnings.js").read_text(encoding="utf-8")
    main_js = (static / "js" / "main.js").read_text(encoding="utf-8")
    dock_js = (static / "js" / "dock.js").read_text(encoding="utf-8")
    timeline_js = (static / "js" / "timeline.js").read_text(encoding="utf-8")

    assert 'id="set-live-block-size"' in html
    assert 'value="132"' in html and 'value="256"' in html and 'value="512"' in html
    assert "132 样本 (3.0 ms · 极限低延迟)" in html
    assert "256 样本 (5.8 ms · 推荐默认)" in html
    assert "512 样本 (11.6 ms · 高抗抖动)" in html
    assert "liveStatus: (project)" in api_js
    assert "setLiveBlockSize: (blockSize)" in api_js
    assert "blockSize: store.liveBlockSize || 256" in state_js
    assert "overloadedTracks: (store.overloadedTracks || []).slice()" in state_js
    assert "running: !!store.liveRunning" in state_js
    assert "export function setLiveMetrics" in state_js
    assert "api.liveStatus(store.project)" in main_js
    assert "api.setLiveBlockSize(val)" in main_js
    assert "store.liveBlockSize = applied" in main_js
    assert "setLiveMetrics({" in playback_js
    assert "noteLiveLoad({" in playback_js
    assert "export function noteLiveLoad" in warnings_js
    assert "api.freeze(store.project, trackIdx, false)" in warnings_js
    assert "api.setLiveBlockSize(512)" in warnings_js
    assert "repairStaleFreeze" in api_js
    assert "freezeStatuses:" in state_js
    assert "btn-src-open-plugin" in dock_js
    assert "is-stale" in timeline_js
    assert "warn-repair-stale" in warnings_js
