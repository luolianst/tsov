"""Phase 1 Slice 1B：MCP 冻结落盘、编辑器 state 写回与渲染预算/取消。"""

from __future__ import annotations

import json
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest

from tsov.agent import tools_compose as tc
from tsov.agent.tools import build_default_registry
from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host import vst_worker
from tsov.host.live_editor import register_live_editor_provider
from tsov.mcp.sessions import ProjectStore

from unit.test_mcp import _client, _mk_project, _run, _ws


class _WorkspaceTempDirectory:
    """测试沙箱的 tmp_path/mkdtemp ACL 不可写；MCP 临时谱改放仓库 work/。"""

    def __init__(self, prefix: str = "", suffix: str = "", dir=None):  # noqa: ARG002
        self.prefix = prefix

    def __enter__(self):
        path = Path("work") / f"{self.prefix}{uuid.uuid4().hex[:12]}"
        path.mkdir(parents=True, exist_ok=False)
        self.path = path
        return str(path)

    def __exit__(self, exc_type, exc, tb):
        from unit._cleanup import rmtree_force

        rmtree_force(self.path)
        return False


@pytest.fixture(autouse=True)
def _workspace_tempdir(monkeypatch):
    monkeypatch.setattr("tsov.mcp.server.tempfile.TemporaryDirectory", _WorkspaceTempDirectory)


@contextmanager
def _scratch():
    path = Path("work") / f"slice1b-{uuid.uuid4().hex[:12]}"
    path.mkdir(parents=True, exist_ok=False)
    try:
        yield path
    finally:
        from unit._cleanup import rmtree_force

        rmtree_force(path)


def _write_score(path: Path, score: Score) -> Path:
    path.write_text(json.dumps(score.to_dict(), ensure_ascii=False), encoding="utf-8")
    return path


def _vst_score(plugin_path: Path) -> Score:
    return Score(
        title="editor",
        tempo=120.0,
        tracks=[
            Track(
                name="lead",
                instrument=Instrument(program=f"vst3:{plugin_path}"),
                notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
            )
        ],
    )


class _FakeWorker:
    def __init__(self, plugin_path: Path, state_path: Path, *, close: bool):
        self._plugin_path = str(plugin_path.resolve())
        self._state_path = str(state_path.resolve())
        self._editor_open = self._plugin_path
        self._editor_state_paths = {self._plugin_path: self._state_path}
        self.close_result = close
        self.wait_timeout = None
        self.cleared: list[str] = []

    @property
    def editor_open_path(self):
        return self._editor_open

    def wait_editor_closed(self, timeout: float = 600.0, poll: float = 0.25) -> bool:
        self.wait_timeout = timeout
        if self.close_result:
            self._editor_open = None
        return self.close_result

    def saved_editor_state(self, plugin_path: str):
        if self._editor_open is not None:
            return None
        return self._editor_state_paths.get(str(Path(plugin_path).resolve()))

    def clear_saved_editor_state(self, plugin_path: str) -> None:
        key = str(Path(plugin_path).resolve())
        self.cleared.append(key)
        self._editor_state_paths.pop(key, None)


def _install_fake_worker(monkeypatch, worker: _FakeWorker) -> None:
    register_live_editor_provider(None)
    monkeypatch.delenv("TSOV_VST_INPROC", raising=False)
    monkeypatch.setattr(vst_worker, "_GLOBAL", worker)
    monkeypatch.setattr(
        vst_worker,
        "open_editor",
        lambda path, sr=44100, state_path=None: {
            "opened": True,
            "path": str(Path(path).resolve()),
            "state_path": state_path,
        },
    )


def test_freeze_track_uses_injected_project_root(monkeypatch):
    ws = _ws()
    try:
        root = _mk_project(ws, "freeze-root", tracks=1)
        seen: dict = {}

        def fake_freeze(project, track_index, samplerate=44100):
            seen.update(root=project.root, track=track_index, samplerate=samplerate)
            cache = project.root / ".stem-cache"
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "abcdef12.wav").write_bytes(b"wave")
            return {
                "asset_id": "abcdef12",
                "content_hash": "12345678",
                "sample_rate": 44100,
                "length": 0.5,
            }

        monkeypatch.setattr("tsov.host.freeze.render_freeze_asset", fake_freeze)
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as session:
                response = await session.call_tool(
                    "freeze_track",
                    {"project": "freeze-root", "track": 0, "force": True},
                )
                assert response.is_error is False, response.content[0].text
                return json.loads(response.content[0].text)

        payload = _run(case())
        assert seen == {"root": root.resolve(), "track": 0, "samplerate": 44100}
        assert (root / ".stem-cache" / "abcdef12.wav").is_file()
        assert payload["applied"] == 1
        assert "abcdef12" in payload["message"] and ".stem-cache" in payload["message"]
    finally:
        from unit._cleanup import rmtree_force

        rmtree_force(ws)


def test_open_editor_waits_and_writes_relative_state(monkeypatch):
    with _scratch() as tmp:
        plugin = tmp / "Fake.vst3"
        project = tmp / "project"
        project.mkdir()
        score_path = _write_score(project / "score.json", _vst_score(plugin))
        out = project / "edited.json"
        state = project / "editor.state"
        state.write_text("saved-state", encoding="utf-8")
        worker = _FakeWorker(plugin, state, close=True)
        _install_fake_worker(monkeypatch, worker)
        monkeypatch.setenv("TSOV_MCP_EDITOR_WAIT", "12.5")

        message = tc.tool_open_instrument_editor(
            {
                "score_path": str(score_path),
                "output": str(out),
                "_project_root": str(project),
                "track": 0,
            }
        )

        saved = json.loads(out.read_text(encoding="utf-8"))
        assert saved["tracks"][0]["instrument"]["preset"] == {
            "kind": "state",
            "path": "editor.state",
        }
        assert worker.wait_timeout == 12.5
        assert worker.cleared == [worker._plugin_path]
        assert "窗口已关闭" in message and "instrument.preset" in message


def test_mcp_open_editor_applies_completed_state_instead_of_early_return(monkeypatch):
    ws = _ws()
    try:
        root = ws / "output" / "editor-sync"
        root.mkdir(parents=True)
        plugin = ws / "Fake.vst3"
        state = root / "editor.state"
        state.write_text("saved-state", encoding="utf-8")
        _write_score(root / "score.json", _vst_score(plugin))
        worker = _FakeWorker(plugin, state, close=True)
        _install_fake_worker(monkeypatch, worker)
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as session:
                response = await session.call_tool(
                    "open_instrument_editor",
                    {"project": "editor-sync", "track": 0},
                )
                assert response.is_error is False, response.content[0].text
                return json.loads(response.content[0].text)

        payload = _run(case())
        persisted = json.loads((root / "score.json").read_text(encoding="utf-8"))
        assert payload["ok"] is True and payload["applied"] == 1
        assert payload["preset"] == {"kind": "state", "path": "editor.state"}
        assert persisted["tracks"][0]["instrument"]["preset"] == {
            "kind": "state",
            "path": "editor.state",
        }
        assert "instrument.preset" in payload["message"]
    finally:
        from unit._cleanup import rmtree_force

        rmtree_force(ws)


def test_pending_editor_flushes_before_next_project_read(monkeypatch):
    ws = _ws()
    try:
        root = ws / "output" / "editor-pending"
        root.mkdir(parents=True)
        plugin = ws / "Fake.vst3"
        state = root / "pending.state"
        state.write_text("saved-later", encoding="utf-8")
        _write_score(root / "score.json", _vst_score(plugin))
        worker = _FakeWorker(plugin, state, close=False)
        _install_fake_worker(monkeypatch, worker)
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as session:
                response = await session.call_tool(
                    "open_instrument_editor",
                    {"project": "editor-pending", "track": 0, "wait_close": False},
                )
                first = json.loads(response.content[0].text)
                assert first["action"] == "editor" and first["pending"] is True
                assert store._pending_editors["editor-pending"][0]["track"] == 0

                worker._editor_open = None
                status = await session.call_tool("project_status", {"project": "editor-pending"})
                assert status.is_error is False, status.content[0].text
                assert "editor-pending" not in store._pending_editors
                return json.loads(status.content[0].text)

        _run(case())
        persisted = json.loads((root / "score.json").read_text(encoding="utf-8"))
        assert persisted["tracks"][0]["instrument"]["preset"] == {
            "kind": "state",
            "path": "pending.state",
        }
    finally:
        from unit._cleanup import rmtree_force

        rmtree_force(ws)


def test_export_audio_passes_controls_only_to_compatible_render(monkeypatch):
    with _scratch() as tmp:
        score_path = _write_score(
            tmp / "score.json",
            Score(
                tempo=120.0,
                tracks=[
                    Track(
                        name="piano",
                        instrument=Instrument(program="piano"),
                        notes=[Note(start=0.0, end=0.2, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
                    )
                ],
            ),
        )
        cancel_event = threading.Event()
        deadline = time.monotonic() + 20.0
        seen: dict = {}

        class FakeSession:
            samplerate = 44100
            score = Score()

            def close(self):
                seen["closed"] = True

        class FakeEngine:
            samplerate = 44100

            def load_score(self, path):
                seen["score_path"] = path
                return FakeSession()

            def render(self, session, **kwargs):
                seen.update(kwargs)
                return np.zeros((16, 2), dtype=np.float32)

        monkeypatch.setattr("tsov.host.HostEngine", FakeEngine)
        message = tc.tool_export_audio(
            {
                "score_path": str(score_path),
                "out": str(tmp / "mix.wav"),
                "format": "wav",
                "_cancel_event": cancel_event,
                "_deadline": deadline,
            }
        )
        assert "已导出 WAV" in message
        assert seen["cancel_event"] is cancel_event
        assert seen["deadline"] == deadline
        assert seen["closed"] is True

        def legacy_render(session, **kwargs):  # no control kwargs
            return np.zeros((4, 2), dtype=np.float32)

        assert tc._render_with_controls(
            legacy_render,
            {"_cancel_event": cancel_event, "_deadline": deadline},
            FakeSession(),
        ).shape == (4, 2)


def test_export_audio_rejects_pre_cancelled_before_host_init(monkeypatch):
    with _scratch() as tmp:
        score_path = tmp / "score.json"
        score_path.write_text("{}", encoding="utf-8")
        cancel_event = threading.Event()
        cancel_event.set()

        class ExplodingEngine:
            def __init__(self):
                raise AssertionError("取消后不应初始化 HostEngine")

        monkeypatch.setattr("tsov.host.HostEngine", ExplodingEngine)
        with pytest.raises(RuntimeError, match="已取消"):
            tc.tool_export_audio(
                {
                    "score_path": str(score_path),
                    "out": str(tmp / "mix.wav"),
                    "format": "wav",
                    "_cancel_event": cancel_event,
                }
            )


def test_heavy_mcp_injects_budget_controls_and_editor_schema(monkeypatch):
    ws = _ws()
    try:
        root = _mk_project(ws, "heavy-budget", tracks=1)
        seen: dict = {}

        def fake_analyze(args):
            seen.update(args)
            return "budget-ok"

        monkeypatch.setattr(tc, "tool_analyze_levels", fake_analyze)
        monkeypatch.setenv("TSOV_MCP_RENDER_BUDGET", "7")
        before = time.monotonic()
        store = ProjectStore(ws, allow_write=True)

        async def case():
            async with _client(store) as session:
                response = await session.call_tool(
                    "analyze_levels",
                    {"score_path": str(root / "score.json")},
                )
                assert response.is_error is False, response.content[0].text
                return response.content[0].text

        assert _run(case()) == "budget-ok"
        assert isinstance(seen["_cancel_event"], threading.Event)
        assert before + 7.0 <= seen["_deadline"] <= time.monotonic() + 7.0

        spec = build_default_registry().get("open_instrument_editor")
        wait_close = spec.parameters["properties"]["wait_close"]
        assert wait_close["type"] == "boolean" and wait_close["default"] is True
    finally:
        from unit._cleanup import rmtree_force

        rmtree_force(ws)
