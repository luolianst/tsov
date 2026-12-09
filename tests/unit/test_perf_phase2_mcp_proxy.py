"""Phase 2C: MCP reuses the Web live sidecar and falls back safely."""

from __future__ import annotations

import asyncio
import json
import tempfile
import uuid
import wave
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
import pytest

from tsov.agent import tools_compose as tc
from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host import vst_worker
from tsov.host.live_editor import register_live_editor_provider
from tsov.host.project import Project
from tsov.mcp.sessions import McpError, ProjectStore

from unit._cleanup import rmtree_force


class _WorkspaceTempDirectory:
    def __init__(self, prefix: str = "", suffix: str = "", dir=None):
        base = Path(dir) if dir is not None else Path("work")
        base.mkdir(parents=True, exist_ok=True)
        self.path = base / f"{prefix}{uuid.uuid4().hex[:12]}{suffix}"
        self.path.mkdir(parents=True, exist_ok=False)

    def __enter__(self):
        return str(self.path)

    def __exit__(self, exc_type, exc, tb):
        rmtree_force(self.path)
        return False


@pytest.fixture(autouse=True)
def _workspace_tempdir(monkeypatch):
    monkeypatch.setattr(tempfile, "TemporaryDirectory", _WorkspaceTempDirectory)


def _workspace() -> Path:
    path = Path("output") / f"phase2c-mcp-proxy-{uuid.uuid4().hex[:10]}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _score(
    *,
    program: str = "piano",
    name: str = "lead",
    duration: float = 0.5,
) -> Score:
    return Score(
        title="phase2c",
        tempo=120.0,
        tracks=[
            Track(
                name=name,
                instrument=Instrument(program=program),
                notes=[
                    Note(
                        start=0.0,
                        end=duration,
                        pitch_midi=60,
                        pitch_hz=261.63,
                        velocity=0.8,
                    )
                ],
            )
        ],
    )


def _write_project(ws: Path, name: str, score: Score) -> Path:
    root = ws / "output" / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "score.json").write_text(
        json.dumps(score.to_dict(), ensure_ascii=False),
        encoding="utf-8",
    )
    return root


def _write_pcm16(path: Path, *, seconds: float = 0.5, amplitude: float = 0.25) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sample_rate = 44100
    frames = max(1, int(seconds * sample_rate))
    values = np.full(
        (frames, 2),
        int(round(amplitude * 32767.0)),
        dtype="<i2",
    )
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(values.tobytes())


@asynccontextmanager
async def _client(store: ProjectStore):
    from mcp import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    from tsov.mcp.server import build_server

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
            except BaseException:
                pass


def _run(coro):
    return asyncio.run(coro)


def _live_status(
    project: str,
    *,
    compatible: bool = True,
    sample_rate: int = 44100,
    reason: str | None = None,
) -> dict:
    return {
        "running": True,
        "project": project,
        "playing": False,
        "block_size": 256,
        "sample_rate": sample_rate,
        "render_load": 0.1,
        "peak_render_load": 0.2,
        "overloaded_tracks": [],
        "budget_us": 5800.0,
        "graph_compatible": compatible,
        "graph_incompatible_reason": reason,
    }


class _MockLiveHttp:
    def __init__(self, status: dict, *, bounce=None, open_editor=None):
        self.status = status
        self.bounce = bounce
        self.open_editor = open_editor
        self.calls: list[dict] = []

    def __call__(self, url, *, method="GET", payload=None, timeout=0.5):
        self.calls.append(
            {
                "url": str(url),
                "method": method,
                "payload": None if payload is None else dict(payload),
                "timeout": timeout,
            }
        )
        if "/api/live/status" in str(url):
            return dict(self.status)
        if str(url).endswith("/live/bounce"):
            if self.bounce is None:
                raise AssertionError("unexpected live bounce")
            return self.bounce(dict(payload or {}))
        if str(url).endswith("/live/open-editor"):
            if self.open_editor is None:
                raise AssertionError("unexpected live editor")
            return self.open_editor(dict(payload or {}))
        raise AssertionError(f"unexpected live URL: {url}")


def _install_offline_engine(monkeypatch, score: Score) -> list[str]:
    seen: list[str] = []

    class _Session:
        samplerate = 44100

        def __init__(self):
            self.score = score

        def close(self):
            seen.append("closed")

    class _Engine:
        samplerate = 44100

        def __init__(self):
            seen.append("engine")

        def load_score(self, path):
            seen.append(f"load:{Path(path).name}")
            return _Session()

        def render(self, session, **kwargs):
            seen.append("render")
            out_wav = kwargs.get("out_wav")
            if out_wav:
                _write_pcm16(Path(out_wav), seconds=0.25)
            return np.full((16, 2), 0.25, dtype=np.float32)

    monkeypatch.setattr("tsov.host.HostEngine", _Engine)
    return seen


def test_probe_live_sidecar_disable_and_status_validation(monkeypatch):
    monkeypatch.setenv("TSOV_MCP_DISABLE_LIVE_PROXY", "1")
    assert tc._probe_live_sidecar("p1") == (None, None)

    monkeypatch.delenv("TSOV_MCP_DISABLE_LIVE_PROXY")
    http = _MockLiveHttp(_live_status("other"))
    monkeypatch.setattr(tc, "_live_json_request", http)
    assert tc._probe_live_sidecar("p1") == (None, None)

    http.status = _live_status(
        "p1",
        compatible=False,
        reason="contains vst2 plugin",
    )
    assert tc._probe_live_sidecar("p1") == (None, "contains vst2 plugin")

    http.status = _live_status("p1")
    status, reason = tc._probe_live_sidecar("p1")
    assert status is not None and status["running"] is True
    assert reason is None


def test_heavy_mcp_injects_live_project_for_current_workspace(monkeypatch):
    ws = _workspace()
    try:
        root = _write_project(ws, "heavy-live", _score())
        seen = {}

        def fake_export(args):
            seen.update(args)
            return "injected"

        monkeypatch.setattr(tc, "tool_export_audio", fake_export)
        store = ProjectStore(ws, allow_write=True, web_guard="off")

        async def case():
            async with _client(store) as session:
                response = await session.call_tool(
                    "export_audio",
                    {
                        "score_path": str(root / "score.json"),
                        "out": str(root / "mix.wav"),
                    },
                )
                assert response.is_error is False, response.content[0].text
                return response.content[0].text

        assert _run(case()) == "injected"
        assert seen["_live_project"] == "heavy-live"
        assert seen["_repo_root"] == str(ws.resolve())
        assert seen["_output_root"] == str((ws / "output").resolve())
    finally:
        rmtree_force(ws)


def test_export_and_analyze_use_live_bounce_without_offline_engine(monkeypatch):
    ws = _workspace()
    try:
        root = _write_project(ws, "proxy-ok", _score())

        def bounce(payload):
            out_wav = str(payload.get("out_wav") or "")
            if out_wav:
                _write_pcm16(Path(out_wav), seconds=0.5)
            stems_dir = str(payload.get("stems_dir") or "")
            stem_wav = Path(stems_dir) / "track_0.wav" if stems_dir else Path()
            if stems_dir:
                _write_pcm16(stem_wav, seconds=0.5)
            stems = [
                {
                    "track": 0,
                    "name": "lead",
                    "wav": str(stem_wav) if stems_dir else "",
                    "peak_dbfs": -12.04,
                    "rms_dbfs": -12.04,
                }
            ]
            return {
                "ok": True,
                "out_wav": out_wav,
                "stems_dir": stems_dir or None,
                "stems": stems,
                "duration": 0.5,
                "sample_rate": 44100,
                "elapsed_ms": 12.0,
                "master_peak_dbfs": -12.04,
                "master_rms_dbfs": -12.04,
            }

        http = _MockLiveHttp(_live_status("proxy-ok"), bounce=bounce)
        monkeypatch.setattr(tc, "_live_json_request", http)

        class _ExplodingEngine:
            def __init__(self):
                raise AssertionError("live success must not construct HostEngine")

        monkeypatch.setattr("tsov.host.HostEngine", _ExplodingEngine)

        export_text = tc.tool_export_audio(
            {
                "score_path": str(root / "score.json"),
                "out": str(root / "mix.wav"),
                "format": "wav",
                "_live_project": "proxy-ok",
                "_project_root": str(root),
                "_repo_root": str(ws),
                "_output_root": str(ws / "output"),
            }
        )
        analyze_text = tc.tool_analyze_levels(
            {
                "score_path": str(root / "score.json"),
                "_live_project": "proxy-ok",
                "_project_root": str(root),
            }
        )

        assert export_text.startswith("[live-proxy] 已导出 WAV")
        assert analyze_text.startswith("[live-proxy] 电平报告")
        assert "track[0] lead" in analyze_text
        assert "offline fallback" not in export_text + analyze_text
        assert [call["method"] for call in http.calls] == ["GET", "POST", "GET", "POST"]
        assert http.calls[1]["payload"]["out_wav"].endswith("mix.wav")
        assert http.calls[3]["payload"]["out_wav"] == ""
        assert http.calls[3]["payload"]["stems_dir"]
    finally:
        rmtree_force(ws)


@pytest.mark.parametrize(
    ("status_update", "extra_args", "bounce_error", "expected"),
    [
        (
            {"compatible": False, "reason": "contains vst2 plugin"},
            {},
            None,
            "contains vst2 plugin",
        ),
        (
            {"sample_rate": 48000},
            {"sample_rate": 44100},
            None,
            "sample rate 44100 != live 48000",
        ),
        (
            {},
            {},
            RuntimeError("HTTP 502: live host died"),
            "HTTP 502",
        ),
    ],
)
def test_export_audio_visible_offline_fallback(
    monkeypatch,
    status_update,
    extra_args,
    bounce_error,
    expected,
):
    ws = _workspace()
    try:
        score = _score()
        root = _write_project(ws, "proxy-fallback", score)
        seen = _install_offline_engine(monkeypatch, score)
        status = _live_status(
            "proxy-fallback",
            compatible=status_update.get("compatible", True),
            sample_rate=status_update.get("sample_rate", 44100),
            reason=status_update.get("reason"),
        )

        def bounce(payload):
            if bounce_error is not None:
                raise bounce_error
            _write_pcm16(Path(payload["out_wav"]))
            return {
                "ok": True,
                "out_wav": payload["out_wav"],
                "stems_dir": None,
                "stems": [],
                "duration": 0.5,
                "sample_rate": 44100,
                "elapsed_ms": 1.0,
                "master_peak_dbfs": -12.0,
                "master_rms_dbfs": -12.0,
            }

        http = _MockLiveHttp(status, bounce=bounce)
        monkeypatch.setattr(tc, "_live_json_request", http)
        text = tc.tool_export_audio(
            {
                "score_path": str(root / "score.json"),
                "out": str(root / "fallback.wav"),
                "format": "wav",
                "_live_project": "proxy-fallback",
                "_project_root": str(root),
                "_repo_root": str(ws),
                "_output_root": str(ws / "output"),
                **extra_args,
            }
        )

        assert text.startswith("已导出 WAV")
        assert "[offline fallback:" in text
        assert "未复用实时宿主" in text
        assert expected in text
        assert "render" in seen
        bounce_calls = [
            call for call in http.calls if call["url"].endswith("/live/bounce")
        ]
        if status_update.get("compatible") is False or extra_args:
            assert bounce_calls == []
        else:
            assert len(bounce_calls) == 1
    finally:
        rmtree_force(ws)


def test_web_unreachable_falls_back_silently(monkeypatch):
    ws = _workspace()
    try:
        score = _score()
        root = _write_project(ws, "proxy-offline", score)
        _install_offline_engine(monkeypatch, score)

        def unavailable(*args, **kwargs):
            raise RuntimeError("web live unavailable: connection refused")

        monkeypatch.setattr(tc, "_live_json_request", unavailable)
        text = tc.tool_export_audio(
            {
                "score_path": str(root / "score.json"),
                "out": str(root / "offline.wav"),
                "format": "wav",
                "_live_project": "proxy-offline",
                "_project_root": str(root),
            }
        )

        assert text.startswith("已导出 WAV")
        assert "offline fallback" not in text
        assert "未复用实时宿主" not in text
    finally:
        rmtree_force(ws)


def test_analyze_levels_falls_back_with_visible_graph_reason(monkeypatch):
    ws = _workspace()
    try:
        score = _score()
        root = _write_project(ws, "levels-fallback", score)
        _install_offline_engine(monkeypatch, score)

        def render_stub(session, **kwargs):
            return np.full(4410, 0.25, dtype=np.float32)

        monkeypatch.setattr("tsov.host.cache.project_stem_store", lambda path: None)
        monkeypatch.setattr("tsov.host.mix.render_buses", render_stub)
        http = _MockLiveHttp(
            _live_status(
                "levels-fallback",
                compatible=False,
                reason="contains vst2 plugin",
            ),
            bounce=lambda payload: (_ for _ in ()).throw(
                AssertionError("incompatible graph must not bounce")
            ),
        )
        monkeypatch.setattr(tc, "_live_json_request", http)

        text = tc.tool_analyze_levels(
            {
                "score_path": str(root / "score.json"),
                "_live_project": "levels-fallback",
                "_project_root": str(root),
            }
        )

        assert "电平报告" in text
        assert "track[0] lead" in text
        assert "contains vst2 plugin" in text
        assert "未复用实时宿主" in text
        assert [call["method"] for call in http.calls] == ["GET"]
    finally:
        rmtree_force(ws)


def test_open_editor_live_proxy_avoids_snapshot_and_worker(monkeypatch):
    ws = _workspace()
    try:
        plugin = ws / "Fake.vst3"
        root = _write_project(ws, "editor-live", _score(program=f"vst3:{plugin}"))
        state_path = root / "editor.state"
        state_path.write_text("state", encoding="utf-8")
        apply_calls: list[str] = []
        original_apply_score = Project.apply_score

        def counted_apply_score(self, *args, **kwargs):
            apply_calls.append(self.name)
            return original_apply_score(self, *args, **kwargs)

        monkeypatch.setattr(Project, "apply_score", counted_apply_score)

        def open_editor(payload):
            assert payload["track"] == 0
            assert payload["fx"] is None
            assert payload["wait_close"] is True
            assert payload["sync_wait"] is True
            data = json.loads((root / "score.json").read_text(encoding="utf-8"))
            data["tracks"][0]["instrument"]["preset"] = {
                "kind": "state",
                "path": str(state_path.resolve()),
            }
            (root / "score.json").write_text(
                json.dumps(data, ensure_ascii=False),
                encoding="utf-8",
            )
            return {
                "closed": True,
                "persisted": True,
                "state_path": str(state_path.resolve()),
            }

        http = _MockLiveHttp(
            _live_status("editor-live"),
            open_editor=open_editor,
        )
        monkeypatch.setattr(tc, "_live_json_request", http)
        monkeypatch.setattr(
            tc,
            "tool_open_instrument_editor",
            lambda args: (_ for _ in ()).throw(
                AssertionError("live editor path must bypass the worker handler")
            ),
        )
        monkeypatch.setattr(vst_worker, "_GLOBAL", None)
        monkeypatch.setattr(
            vst_worker,
            "open_editor",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("live editor path started vst_worker")
            ),
        )
        register_live_editor_provider(None)
        store = ProjectStore(ws, allow_write=True, web_guard="off")

        async def case():
            async with _client(store) as session:
                response = await session.call_tool(
                    "open_instrument_editor",
                    {"project": "editor-live", "track": 0},
                )
                assert response.is_error is False, response.content[0].text
                return json.loads(response.content[0].text)

        payload = _run(case())
        persisted = json.loads((root / "score.json").read_text(encoding="utf-8"))

        assert payload["ok"] is True
        assert payload["applied"] == 1
        assert payload["live_proxy"] is True
        assert payload["live_proxy_persisted"] is True
        assert payload["commit"] is None
        assert payload["preset"] == {
            "kind": "state",
            "path": str(state_path.resolve()),
        }
        assert persisted["tracks"][0]["instrument"]["preset"] == payload["preset"]
        assert apply_calls == []
        assert [call["method"] for call in http.calls] == ["GET", "POST"]
    finally:
        rmtree_force(ws)


class _FakeWorker:
    def __init__(self, plugin: Path, state: Path):
        self.plugin = str(plugin.resolve())
        self.state = str(state.resolve())
        self._editor_open = self.plugin
        self._editor_state_paths = {self.plugin: self.state}
        self.open_count = 0

    @property
    def editor_open_path(self):
        return self._editor_open

    def wait_editor_closed(self, timeout: float = 600.0, poll: float = 0.25) -> bool:
        self._editor_open = None
        return True

    def saved_editor_state(self, plugin_path: str):
        if self._editor_open is not None:
            return None
        return self._editor_state_paths.get(str(Path(plugin_path).resolve()))

    def clear_saved_editor_state(self, plugin_path: str) -> None:
        self._editor_state_paths.pop(str(Path(plugin_path).resolve()), None)


def test_open_editor_without_live_keeps_phase1_worker_path(monkeypatch):
    ws = _workspace()
    try:
        plugin = ws / "Fake.vst3"
        root = _write_project(ws, "editor-worker", _score(program=f"vst3:{plugin}"))
        state = root / "worker.state"
        state.write_text("worker-state", encoding="utf-8")
        worker = _FakeWorker(plugin, state)

        def open_editor(path, sr=44100, state_path=None):
            worker.open_count += 1
            return {"opened": True, "path": worker.plugin, "state_path": state_path}

        monkeypatch.setattr(vst_worker, "_GLOBAL", worker)
        monkeypatch.setattr(vst_worker, "open_editor", open_editor)
        monkeypatch.setattr(
            tc,
            "_live_json_request",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("web live unavailable: connection refused")
            ),
        )
        register_live_editor_provider(None)
        store = ProjectStore(ws, allow_write=True, web_guard="off")

        async def case():
            async with _client(store) as session:
                response = await session.call_tool(
                    "open_instrument_editor",
                    {"project": "editor-worker", "track": 0},
                )
                assert response.is_error is False, response.content[0].text
                return json.loads(response.content[0].text)

        payload = _run(case())
        persisted = json.loads((root / "score.json").read_text(encoding="utf-8"))

        assert worker.open_count == 1
        assert payload["applied"] == 1
        assert not payload.get("pending")
        assert payload["preset"]["kind"] == "state"
        assert persisted["tracks"][0]["instrument"]["preset"] == payload["preset"]
    finally:
        rmtree_force(ws)


def test_web_guard_wording_mentions_live_reuse(monkeypatch):
    from tsov.mcp import sessions as mcp_sessions

    monkeypatch.setattr(mcp_sessions, "_web_alive", lambda: True)
    store = ProjectStore(Path("output"), web_guard="warn")
    note = store.web_guard_note()

    assert note and "live sidecar" in note
    strict = ProjectStore(Path("output"), web_guard="strict")
    with pytest.raises(McpError, match="strict"):
        strict.web_guard_note()
