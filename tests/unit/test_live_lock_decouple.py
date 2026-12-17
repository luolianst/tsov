from __future__ import annotations

import copy
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host import Project
from tsov.host.command import EditBatch
from tsov.webapp.live_transport import LiveTransport
from tsov.webapp.models import BatchIn
from tsov.webapp.routes import projects as project_routes
from tsov.webapp.state import EventBus, WebState


class _Journal:
    def __init__(self) -> None:
        self.entries: list[dict] = []
        self.cursor = 0

    @property
    def can_undo(self) -> bool:
        return self.cursor > 0

    @property
    def can_redo(self) -> bool:
        return self.cursor < len(self.entries)

    def snapshot(self, data: dict) -> dict:
        return copy.deepcopy(data)

    def append(self, *, source, label, pre, post, summary) -> dict:
        del source, label, summary
        self.entries.append({"pre": copy.deepcopy(pre), "post": copy.deepcopy(post)})
        self.cursor = len(self.entries)
        return {"seq": self.cursor}

    def undo(self):
        if self.cursor <= 0:
            return None
        self.cursor -= 1
        return copy.deepcopy(self.entries[self.cursor]["pre"])

    def redo(self):
        if self.cursor >= len(self.entries):
            return None
        snap = copy.deepcopy(self.entries[self.cursor]["post"])
        self.cursor += 1
        return snap


def _score() -> Score:
    return Score(
        title="lock-test",
        tracks=[
            Track(
                name="lead",
                instrument=Instrument(program="piano"),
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


def _memory_project() -> Project:
    project = Project.__new__(Project)
    project.score = _score()
    project.root = Path(".")
    project.name = "p"
    project._lock = threading.RLock()
    project._rev = 0
    project._live_client = object()
    project._live_bridge = None
    project._journal = _Journal()
    project._write_score_dict = lambda _data: project.root / "score.json"
    project.save = lambda: project.root / "score.json"
    return project


def test_project_lock_is_released_before_live_sync_and_rev_advances():
    project = _memory_project()
    lock_states: list[bool] = []

    def _sync(_project):
        acquired = project._lock.acquire(blocking=False)
        if acquired:
            project._lock.release()
        lock_states.append(acquired)
        return {
            "ok": True,
            "queued": True,
            "state": "syncing",
            "project_rev": project._rev,
        }

    project._live_sync_callback = _sync
    result = project.apply_batch(
        EditBatch().add("rename_track", track=0, value="Lead Renamed")
    )
    assert result["changed"] is True
    assert result["project_rev"] == 1
    assert result["live"]["queued"] is True

    assert project.undo() is True
    assert project.redo() is True
    changed = copy.deepcopy(project.score)
    changed.title = "lock-test-changed"
    assert project.apply_score(changed, "rename score")["project_rev"] == 4
    unchanged = copy.deepcopy(project.score)
    assert project.apply_score(unchanged, "same score")["applied"] == 0
    assert project._rev == 4
    assert lock_states == [True, True, True, True]


class _RevisionProject:
    def __init__(self, name: str, rev: int) -> None:
        self.name = name
        self._rev = rev


def test_live_worker_coalesces_to_latest_project_revision(monkeypatch):
    bus = EventBus()
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        bus,
        "publish",
        lambda project, event, data: events.append((project, event, dict(data))),
    )
    transport = LiveTransport(bus)
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def _slow_sync(_project, rev):
        calls.append(int(rev))
        started.set()
        assert release.wait(timeout=2.0)

    transport._sync_project_now = _slow_sync
    project = _RevisionProject("p", 1)
    try:
        queued = transport.sync_live_state(project)
        assert queued == {
            "ok": True,
            "queued": True,
            "state": "syncing",
            "project_rev": 1,
        }
        assert started.wait(timeout=2.0)

        project._rev = 2
        transport.sync_live_state(project)
        project._rev = 3
        transport.sync_live_state(project)
        release.set()

        worker = transport._worker_for("p", create=False)
        assert worker is not None
        worker.wait_for(3, timeout=2.0)

        assert calls == [1, 3], "obsolete queued rev=2 must be collapsed"
        status = transport.live_sync_status("p")
        assert status["state"] == "ready"
        assert status["pending_rev"] == 0
        assert status["synced_rev"] == 3
        live_sync_events = [data for _, event, data in events if event == "live_sync"]
        assert {event["state"] for event in live_sync_events} >= {"syncing", "ready"}
    finally:
        release.set()
        transport.close()


def test_batch_returns_immediately_while_live_sync_is_blocked():
    transport = LiveTransport(EventBus())
    project = _memory_project()
    release = threading.Event()
    started = threading.Event()

    def _blocked_sync(_project, _rev):
        started.set()
        assert release.wait(timeout=2.0)

    transport._sync_project_now = _blocked_sync
    project._live_sync_callback = transport.sync_live_state
    try:
        t0 = time.perf_counter()
        result = project.apply_batch(
            EditBatch().add("rename_track", track=0, value="Fast Return")
        )
        elapsed = time.perf_counter() - t0

        assert elapsed < 0.2
        assert result["live"]["queued"] is True
        assert result["live"]["project_rev"] == 1
        assert started.wait(timeout=2.0)
        status = transport.live_sync_status("p")
        assert status["state"] == "syncing"
        assert status["pending_rev"] == 1
    finally:
        release.set()
        transport.close()


def test_long_lifecycle_does_not_block_state_reads_or_activation():
    transport = LiveTransport(EventBus())

    class _BlockingClient:
        def editor_status(self):
            raise AssertionError("editor_status RPC must not run during rebuild")

    transport._client = _BlockingClient()
    transport._project_name = "p"
    held = threading.Event()
    release = threading.Event()

    def _hold_lifecycle():
        with transport._lifecycle_lock:
            held.set()
            release.wait(timeout=2.0)

    holder = threading.Thread(target=_hold_lifecycle, daemon=True)
    holder.start()
    assert held.wait(timeout=2.0)
    try:
        t0 = time.perf_counter()
        transport.activate_project(object())
        status = transport.editor_status("p")
        sync = transport.live_sync_status("p")
        elapsed = time.perf_counter() - t0
    finally:
        release.set()
        holder.join(timeout=2.0)

    assert elapsed < 0.2
    assert status["mode"] == "live"
    assert status["syncing"] is True
    assert status["windows"] == []
    assert sync["state"] == "idle"


def test_invalidate_returns_before_background_shutdown_finishes():
    class _Client:
        def __init__(self) -> None:
            self.stopped = threading.Event()

        def transport(self, _action, **_kwargs):
            return {"ok": True}

        def stop(self):
            self.stopped.set()

    transport = LiveTransport(EventBus())
    client = _Client()
    transport._client = client
    transport._project_name = "p"
    transport._lifecycle_lock.acquire()
    try:
        t0 = time.perf_counter()
        result = transport.invalidate("p")
        elapsed = time.perf_counter() - t0
    finally:
        transport._lifecycle_lock.release()

    assert result == {"ok": True}
    assert elapsed < 0.2
    assert client.stopped.wait(timeout=2.0)


def test_get_project_reload_does_not_wait_for_sidecar_shutdown(monkeypatch):
    transport = LiveTransport(EventBus())
    activated = []

    class _FakeProject:
        def __init__(self, mtime: int) -> None:
            self.name = "p"
            self.root = Path("fake-p")
            self._disk_mtime = mtime

    state = WebState.__new__(WebState)
    state.output_dir = Path("output")
    state.projects = {}
    state.projects_lock = threading.Lock()
    state.live = transport
    clock = {"mtime": 1}
    opened = []
    mapping_lock_seen = []

    monkeypatch.setattr(state, "project_root", lambda _name: Path("fake-p"))
    monkeypatch.setattr(Path, "is_file", lambda _self: True)
    monkeypatch.setattr(
        Path,
        "stat",
        lambda _self: SimpleNamespace(st_mtime_ns=clock["mtime"]),
    )

    def _open(_cls, _root):
        mapping_lock_seen.append(state.projects_lock.locked())
        project = _FakeProject(clock["mtime"])
        opened.append(project)
        return project

    monkeypatch.setattr(Project, "open", classmethod(_open))
    original_activate = transport.activate_project

    def _activate(project):
        mapping_lock_seen.append(state.projects_lock.locked())
        activated.append(project)
        original_activate(project)

    monkeypatch.setattr(transport, "activate_project", _activate)
    first = state.get_project("p")
    clock["mtime"] = 2
    transport._lifecycle_lock.acquire()
    try:
        t0 = time.perf_counter()
        second = state.get_project("p")
        elapsed = time.perf_counter() - t0
    finally:
        transport._lifecycle_lock.release()

    assert first is opened[0]
    assert second is opened[1]
    assert second._disk_mtime == 2
    assert elapsed < 0.2
    assert len(activated) == 2
    assert mapping_lock_seen == [False, False, False, False]


def test_state_and_batch_routes_pass_live_sync_through(monkeypatch):
    app = FastAPI()
    project_routes.register(app)
    sync = {
        "state": "syncing",
        "pending_rev": 4,
        "synced_rev": 3,
        "error": None,
    }

    class _Live:
        def live_sync_status(self, _name):
            return dict(sync)

    class _Project:
        def apply_batch(self, *_args, **_kwargs):
            return {
                "ok": True,
                "applied": 1,
                "changed": False,
                "errors": [],
                "live": {
                    "ok": True,
                    "queued": True,
                    "state": "syncing",
                    "project_rev": 4,
                },
            }

    class _State:
        live = _Live()

        def get_project(self, _name):
            return _Project()

    app.state.tsov = _State()
    monkeypatch.setattr(
        project_routes,
        "project_state",
        lambda _project: {"project": "p", "score": {}},
    )

    get_state = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/api/projects/{name}/state"
    )
    apply_batch = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/api/projects/{name}/batch"
    )

    assert get_state("p")["live_sync"] == sync
    body = apply_batch(
        "p",
        BatchIn(commands=[{"op": "set_tempo", "value": 132}]),
    )
    assert body["live"] == {
        "ok": True,
        "queued": True,
        "state": "syncing",
        "project_rev": 4,
    }


def test_inline_sync_after_worker_updates_worker_and_does_not_timeout(monkeypatch):
    """Regression: inline sync_live_state after a prior worker job must not leave
    worker._synced_rev stale and cause _ensure_latest_live_sync to time out.
    """
    monkeypatch.setenv("TSOV_LIVE_SYNC_TIMEOUT", "0.3")
    transport = LiveTransport(EventBus())
    project = _memory_project()

    class _Client:
        info = {"sampleRate": 44100.0}
        revision = 1

        def set_metronome(self, *_args, **_kwargs):
            return {"ok": True}

    client = _Client()
    synced_revs: list[int] = []

    def _sync_now(proj, rev):
        synced_revs.append(int(rev))
        with transport._session_lock:
            transport._client = client
            transport._project_name = proj.name
            transport._project_structure_signature = transport._score_structure_signature(proj)
            transport._synced_rev = max(transport._synced_rev, int(rev))
            transport._pending_rev = 0

    transport._sync_project_now = _sync_now
    try:
        # 1. Cold sync creates and runs LiveControlWorker up to rev=1
        project._rev = 1
        queued = transport.sync_live_state(project)
        assert queued["queued"] is True
        worker = transport._worker_for("p", create=False)
        assert worker is not None
        worker.wait_for(1, timeout=2.0)

        # 2. Subsequent edit runs inline (client is attached, worker is idle)
        project._rev = 2
        inline = transport.sync_live_state(project)
        assert inline == {"ok": True, "mode": "live"}

        # 3. Play/prewarm readiness check must succeed immediately without timeout
        t0 = time.perf_counter()
        transport._ensure_latest_live_sync(project)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.15
        assert synced_revs == [1, 2]
    finally:
        transport.close()


def test_ensure_latest_live_sync_does_not_hang_on_idle_stale_worker(monkeypatch):
    """Regression: if an idle worker lags behind project._rev (e.g. after client
    reset/switch), _ensure_latest_live_sync must sync directly instead of waiting
    for TSOV_LIVE_SYNC_TIMEOUT.
    """
    monkeypatch.setenv("TSOV_LIVE_SYNC_TIMEOUT", "0.5")
    transport = LiveTransport(EventBus())
    project = _memory_project()

    class _Client:
        info = {"sampleRate": 44100.0}
        revision = 1

    client = _Client()
    synced_revs: list[int] = []

    def _fake_ensure(proj):
        with transport._session_lock:
            transport._client = client
            transport._project_name = proj.name
        return client

    def _sync_now(proj, rev):
        synced_revs.append(int(rev))
        _fake_ensure(proj)
        with transport._session_lock:
            transport._synced_rev = max(transport._synced_rev, int(rev))
            transport._pending_rev = 0

    transport._sync_project_now = _sync_now
    try:
        project._rev = 1
        transport.sync_live_state(project)
        worker = transport._worker_for("p", create=False)
        assert worker is not None
        worker.wait_for(1, timeout=2.0)

        # Simulate sidecar cleared while project._rev advances elsewhere
        with transport._session_lock:
            transport._client = None
            transport._project_name = ""
            transport._synced_rev = 0
        project._rev = 5

        t0 = time.perf_counter()
        transport._ensure_latest_live_sync(project)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.2
        assert synced_revs[-1] == 5
    finally:
        transport.close()


def test_invalidate_does_not_kill_sidecar_started_after_invalidate():
    """Delayed tsov-live-invalidate must not kill a sidecar built after invalidate()."""

    class _Client:
        info = {"sampleRate": 44100.0}
        revision = 1

        def __init__(self) -> None:
            self.stopped = threading.Event()

        def transport(self, _action, **_kwargs):
            return {"ok": True}

        def stop(self):
            self.stopped.set()

    transport = LiveTransport(EventBus())
    project = _memory_project()
    new_client = _Client()
    gate = threading.Event()

    def _holder():
        with transport._lifecycle_lock:
            gate.wait(timeout=2.0)

    holder_thread = threading.Thread(target=_holder, daemon=True)
    holder_thread.start()
    time.sleep(0.05)

    try:
        # Call invalidate() while _lifecycle_lock is busy, before new_client commits.
        result = transport.invalidate("p")
        assert result == {"ok": True}
        with transport._session_lock:
            seq_after_invalidate = transport._invalidate_seq

        gate.set()
        holder_thread.join(timeout=2.0)

        # Simulate a new sidecar committed using a manifest built after invalidate().
        with transport._lifecycle_lock:
            transport._commit_client(
                project,
                new_client,
                Path("tmp/fake-manifest.json"),
                "Exclusive",
                [],
                [],
                [],
                [],
                invalidate_seq=seq_after_invalidate,
            )

        time.sleep(0.1)
        assert transport._client is new_client
        assert not new_client.stopped.is_set()
    finally:
        gate.set()
        transport.close()
