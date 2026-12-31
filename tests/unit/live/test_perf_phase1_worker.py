"""Phase 1 Slice 1A：worker 引擎隔离、取消/期限与冷轨并行（纯 mock）。"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import numpy as np
import pytest

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host import vst_worker
from tsov.host.engine import HostEngine
from tsov.host.instrument import SoundSource, VST3Source
from tsov.host.mix import render_buses, render_track_source
from tsov.host.session import HostSession, HostTrack


class _FakeProc:
    def __init__(self, name: str, path: str) -> None:
        self.name = name
        self.path = path
        self.saved_to: str | None = None
        self.loaded_state: str | None = None
        self.params: dict[int, float] = {}
        self._desc = [
            {"name": "Gain", "index": 0, "defaultValue": 0.0},
            {"name": "Mix", "index": 1, "defaultValue": 0.0},
        ]

    def get_latency_samples(self) -> int:
        return 0

    def get_num_input_channels(self) -> int:
        return 0

    def get_num_output_channels(self) -> int:
        return 2

    def get_parameters_description(self):
        return self._desc

    def set_parameter(self, index: int, value: float) -> None:
        self.params[int(index)] = float(value)

    def clear_midi(self) -> None:
        pass

    def add_midi_note(self, *_args) -> None:
        pass

    def open_editor(self) -> None:
        pass

    def save_state(self, path: str) -> None:
        self.saved_to = path

    def load_state(self, path: str) -> None:
        self.loaded_state = path

    def load_vst3_preset(self, path: str) -> None:
        self.loaded_state = path

    def load_preset(self, path: str) -> None:
        self.loaded_state = path


class _FakeEngine:
    def __init__(self, sr: int, block: int) -> None:
        self.sr = int(sr)
        self.block = int(block)
        self.removed: list[str] = []
        self.processors: dict[str, _FakeProc] = {}
        self.graph: list = []
        self.last_frames = 0

    def make_plugin_processor(self, name: str, path: str) -> _FakeProc:
        proc = _FakeProc(name, path)
        self.processors[name] = proc
        return proc

    def remove_processor(self, name: str) -> None:
        self.removed.append(name)
        self.processors.pop(name, None)

    def load_graph(self, graph) -> None:
        self.graph = list(graph)

    def render(self, duration: float) -> None:
        self.last_frames = int(round(float(duration) * self.sr))

    def get_audio(self) -> np.ndarray:
        return np.zeros((2, self.last_frames), dtype=np.float32)


class _FakeDaw:
    def __init__(self) -> None:
        self.engines: list[_FakeEngine] = []

    def RenderEngine(self, sr: int, block: int) -> _FakeEngine:
        engine = _FakeEngine(sr, block)
        self.engines.append(engine)
        return engine


def _note(start: float = 0.0, end: float = 0.2) -> Note:
    return Note(start=start, end=end, pitch_midi=60, pitch_hz=261.63, velocity=0.8)


def _render_msg(path: str, out: Path, *, preset=None, params=None) -> dict:
    return {
        "path": path,
        "sr": 48000,
        "n": 32,
        "preset": preset,
        "params": params or {},
        "events": [],
        "out": str(out),
    }


def test_child_state_isolates_engines_and_removes_replaced_processors(monkeypatch):
    st = vst_worker._ChildState(_FakeDaw())
    st._ensure_engine(48000)
    a = st._plugin("a.vst3")
    b = st._plugin("b.vst3")

    assert a["engine"] is not b["engine"]
    assert a["engine"].sr == b["engine"].sr == 48000
    assert st.handle("status", {})["engine_sr"] == 48000

    old_a = a["proc_name"]
    a["applied_key"] = "stale"
    monkeypatch.setattr(vst_worker.np, "save", lambda *_args, **_kwargs: None)
    st._render(_render_msg("a.vst3", Path("output") / "a.npy"))
    assert old_a in a["engine"].removed
    assert a["proc_name"] != old_a
    assert b["proc_name"] not in b["engine"].removed


def test_p114_saved_state_reuses_live_instance_and_records_params(monkeypatch):
    st = vst_worker._ChildState(_FakeDaw())
    st._ensure_engine(48000)
    path = "mt.vst3"
    ent = st._plugin(path)
    state = Path("output") / "mt.state"
    ent["editor_saved_state"] = str(state.resolve())
    ent["editor_saved_params"] = {"Gain": 0.25}
    ent["last_params"] = {"Gain": 0.25}
    ent["applied_key"] = "before-save"
    live_proc = ent["proc"]
    monkeypatch.setattr(vst_worker.np, "save", lambda *_args, **_kwargs: None)

    st._render(_render_msg(
        path, Path("output") / "reuse.npy",
        preset={"kind": "state", "path": str(state)},
        params={"Gain": 0.25},
    ))
    assert ent["proc"] is live_proc
    assert ent["proc_name"] not in ent["engine"].removed

    changed_proc = ent["proc"]
    old_name = ent["proc_name"]
    st._render(_render_msg(
        path, Path("output") / "rebuild.npy",
        preset={"kind": "state", "path": str(state)},
        params={"Gain": 0.5},
    ))
    assert ent["proc"] is not changed_proc
    assert old_name in ent["engine"].removed


def test_editor_pump_records_saved_state_and_last_params(monkeypatch):
    st = vst_worker._ChildState(_FakeDaw())
    st._ensure_engine(44100)
    path = "drums.vst3"
    ent = st._plugin(path)
    target = Path("output") / "saved.state"
    ent["last_params"] = {"Gain": 0.75}
    st._editor_path = path
    st._editor_state_path = str(target)
    monkeypatch.setattr(vst_worker, "_emit", lambda _msg: None)
    monkeypatch.setattr(Path, "mkdir", lambda *_args, **_kwargs: None)

    st._editor_pump(path)

    assert ent["editor_saved_state"] == str(target.resolve())
    assert ent["editor_saved_params"] == {"Gain": 0.75}


def test_parent_tracks_saved_editor_state_without_starting_worker(monkeypatch):
    plugin = str((Path("output") / "plugin.vst3").resolve())
    state = str((Path("output") / "plugin.state").resolve())
    worker = vst_worker.VstWorker()
    closed = []
    monkeypatch.setattr(vst_worker, "_EDITOR_CLOSED_CALLBACKS", [])
    vst_worker.add_editor_closed_callback(lambda p, s: closed.append((p, s)))
    worker._on_editor_closed(plugin, state)

    assert closed == [(plugin, state)]
    assert worker.saved_editor_state(plugin) == state
    monkeypatch.setattr(vst_worker, "_GLOBAL", worker)
    assert vst_worker.saved_editor_state(plugin) == state
    worker.clear_saved_editor_state(plugin)
    assert worker.saved_editor_state(plugin) is None
    assert vst_worker.saved_editor_state(plugin) is None


def test_request_checks_cancel_and_deadline_before_lock():
    worker = vst_worker.VstWorker()
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(vst_worker.VstWorkerCancelled):
        worker._request("status", cancel_event=cancelled)
    with pytest.raises(vst_worker.VstWorkerTimeout):
        worker._request("status", deadline=time.monotonic() - 1.0)


def test_request_lock_wait_is_cancellable_in_short_slices():
    worker = vst_worker.VstWorker()
    entered = threading.Event()
    release = threading.Event()
    cancelled = threading.Event()

    def _hold_lock():
        with worker._lock:
            entered.set()
            release.wait(timeout=2.0)

    holder = threading.Thread(target=_hold_lock, daemon=True)
    holder.start()
    assert entered.wait(timeout=1.0)
    timer = threading.Timer(0.05, cancelled.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(vst_worker.VstWorkerCancelled):
            worker._request("status", timeout=5.0, cancel_event=cancelled)
        assert time.monotonic() - started < 1.0
    finally:
        release.set()
        holder.join(timeout=1.0)
        timer.cancel()


def test_request_locked_cancel_pops_pending_and_kills(monkeypatch):
    class _Pipe:
        closed = False

        @staticmethod
        def write(_text):
            pass

        @staticmethod
        def flush():
            pass

    class _Proc:
        stdin = _Pipe()

    worker = vst_worker.VstWorker(request_timeout=10.0)
    worker._proc = _Proc()
    monkeypatch.setattr(worker, "_alive", lambda: True)
    kills: list[bool] = []
    monkeypatch.setattr(worker, "_kill", lambda: kills.append(True))
    cancelled = threading.Event()
    timer = threading.Timer(0.05, cancelled.set)
    timer.start()
    try:
        with pytest.raises(vst_worker.VstWorkerCancelled):
            worker._request_locked(
                "render", 10.0, {}, cancel_event=cancelled,
                deadline=time.monotonic() + 5.0,
            )
    finally:
        timer.cancel()
    assert kills == [True]
    assert worker._pending == {}


def test_render_always_removes_temp_npy_on_failure(monkeypatch):
    scratch = Path("output") / "scratch-mock"
    monkeypatch.setattr(vst_worker, "_SCRATCH", scratch)
    plugin = str((Path("output") / "fake.vst3").resolve())
    worker = vst_worker.VstWorker()
    worker._loaded[plugin] = {}
    monkeypatch.setattr(
        worker, "_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(vst_worker.VstWorkerCancelled("stop")),
    )
    unlinked: list[str] = []
    monkeypatch.setattr(Path, "unlink", lambda self, **_kwargs: unlinked.append(str(self)))

    with pytest.raises(vst_worker.VstWorkerCancelled):
        worker.render(plugin, [], 44100, 16)
    assert len(unlinked) == 1 and unlinked[0].endswith(".npy")


class _PoolWorker:
    created: list["_PoolWorker"] = []

    def __init__(self, request_timeout: float = 0.0) -> None:
        self.request_timeout = request_timeout
        self.shutdowns = 0
        self.kills = 0
        self._editor_open = None
        self._editor_epochs: dict[str, int] = {}
        self.created.append(self)

    def shutdown(self) -> None:
        self.shutdowns += 1

    def kill(self) -> None:
        self.kills += 1


def test_worker_pool_bounds_workers_context_routes_and_shuts_down(monkeypatch):
    _PoolWorker.created.clear()
    monkeypatch.delenv("TSOV_VST_WORKERS", raising=False)
    monkeypatch.setattr(vst_worker, "VstWorker", _PoolWorker)
    seen = []
    with vst_worker.VstWorkerPool(9) as pool:
        assert pool.max_workers == 4
        result = pool.run(
            "C:/plugins/Plain.vst3",
            lambda: seen.append(vst_worker.current_vst_worker()) or 17,
        )
        assert result == 17
    assert len(_PoolWorker.created) == 4
    assert seen and seen[0] in _PoolWorker.created
    assert all(worker.shutdowns == 1 for worker in _PoolWorker.created)

    _PoolWorker.created.clear()
    monkeypatch.setenv("TSOV_VST_WORKERS", "2")
    with vst_worker.VstWorkerPool(9) as pool:
        assert pool.max_workers == 2
    assert len(_PoolWorker.created) == 2
    assert all(worker.shutdowns == 1 for worker in _PoolWorker.created)


def test_worker_pool_routes_editor_epoch_to_global_and_kills_on_cancel(monkeypatch):
    plugin = str((Path("output") / "Edited.vst3").resolve())
    global_worker = _PoolWorker()
    global_worker._editor_open = plugin
    monkeypatch.setattr(vst_worker, "_GLOBAL", global_worker)
    monkeypatch.setattr(vst_worker, "VstWorker", _PoolWorker)
    with vst_worker.VstWorkerPool(2) as pool:
        assert pool.run(plugin, vst_worker.current_vst_worker) is global_worker
        with pytest.raises(vst_worker.VstWorkerCancelled):
            pool.run(
                plugin,
                lambda: (_ for _ in ()).throw(vst_worker.VstWorkerCancelled("stop")),
            )
    assert global_worker.kills >= 1


class _ConstantSource(SoundSource):
    name = "constant"

    def __init__(self, value: float = 0.01, on_render=None) -> None:
        self.value = float(value)
        self.on_render = on_render
        self.calls = 0

    def render(self, notes, samplerate: int, n_frames: int) -> np.ndarray:
        self.calls += 1
        if self.on_render is not None:
            self.on_render()
        return np.full((n_frames, 2), self.value, dtype=np.float32)


def _host_session(programs: list[str], sources=None) -> HostSession:
    tracks = []
    score_tracks = []
    for idx, program in enumerate(programs):
        tr = Track(
            name=f"t{idx}",
            instrument=Instrument(program=program),
            notes=[_note()],
        )
        score_tracks.append(tr)
        source = sources[idx] if sources is not None else _ConstantSource(0.01 * (idx + 1))
        tracks.append(HostTrack(track=tr, source=source))
    score = Score(title="perf", tempo=120.0, tracks=score_tracks)
    return HostSession(score, tracks, samplerate=44100)


class _MemoryCache:
    def __init__(self) -> None:
        self.data: dict[str, np.ndarray] = {}
        self.has_calls: list[str] = []
        self.load_calls: list[str] = []

    @staticmethod
    def key_for(track, samplerate: int) -> str:
        return f"{samplerate}:{track.name}:{track.instrument.program}"

    def load(self, key: str):
        self.load_calls.append(key)
        return self.data.get(key)

    def has(self, key: str) -> bool:
        self.has_calls.append(key)
        return key in self.data

    def save(self, key: str, audio: np.ndarray, _samplerate: int) -> None:
        self.data[key] = np.asarray(audio, dtype=np.float32)


def test_render_buses_parallelizes_cold_vst_tracks_through_patchable_entry(monkeypatch):
    import tsov.host.mix as mix_mod

    barrier = threading.Barrier(2)
    thread_ids: set[int] = set()

    def _fake_render(_ht, _samplerate, n_frames):
        thread_ids.add(threading.get_ident())
        barrier.wait(timeout=3.0)
        return np.full((n_frames, 2), 0.02, dtype=np.float32)

    monkeypatch.setattr(mix_mod, "render_track_source", _fake_render)
    session = _host_session(["vst3:one.vst3", "vst3:two.vst3"])
    stats: dict = {}
    cache = _MemoryCache()
    render_buses(
        session, samplerate=44100, cache=cache,
        stats=stats, auto_scale=False,
    )

    assert len(thread_ids) == 2
    assert set(stats.get("rendered", [])) == {"t0", "t1"}
    assert not stats.get("cached")
    assert len(cache.has_calls) == 2 and cache.load_calls == []


def test_render_buses_cache_probe_does_not_decode_hits_twice(monkeypatch):
    import tsov.host.mix as mix_mod

    session = _host_session(["vst3:one.vst3", "vst3:two.vst3"])
    cache = _MemoryCache()
    expected = np.zeros((int(round((session.duration + 1.0) * 44100)), 2), dtype=np.float32)
    for idx, host_track in enumerate(session.tracks):
        audio = np.full_like(expected, 0.01 * (idx + 1))
        key = cache.key_for(host_track.track, 44100)
        cache.data[key] = audio
        expected += audio

    def fail_render(*_args, **_kwargs):
        raise AssertionError("缓存命中不应渲染音源")

    monkeypatch.setattr(mix_mod, "render_track_source", fail_render)
    stats: dict = {}
    actual = render_buses(session, samplerate=44100, cache=cache, stats=stats, auto_scale=False)

    assert np.array_equal(actual, expected)
    assert len(cache.has_calls) == 2
    assert cache.load_calls == cache.has_calls
    assert stats.get("cached") == ["t0", "t1"] and not stats.get("rendered")


def test_render_buses_single_cold_vst_track_reads_cached_peer_once(monkeypatch):
    import tsov.host.mix as mix_mod

    session = _host_session(["vst3:one.vst3", "vst3:two.vst3"])
    cache = _MemoryCache()
    frames = int(round((session.duration + 1.0) * 44100))
    cached = np.full((frames, 2), 0.015, dtype=np.float32)
    cache.data[cache.key_for(session.tracks[0].track, 44100)] = cached
    rendered: list[str] = []

    def render(host_track, _samplerate, n_frames):
        rendered.append(host_track.track.name)
        return np.full((n_frames, 2), 0.025, dtype=np.float32)

    monkeypatch.setattr(mix_mod, "render_track_source", render)
    stats: dict = {}
    actual = render_buses(session, samplerate=44100, cache=cache, stats=stats, auto_scale=False)

    assert len(cache.has_calls) == 2
    assert cache.load_calls == cache.has_calls
    assert rendered == ["t1"]
    assert stats.get("cached") == ["t0"] and stats.get("rendered") == ["t1"]
    assert np.array_equal(actual, cached + np.full_like(cached, 0.025))


def test_render_buses_releases_consumed_parallel_stems(monkeypatch):
    import gc
    import weakref
    import tsov.host.mix as mix_mod

    class DiskLikeCache:
        def __init__(self):
            self.keys = set()

        def key_for(self, track, samplerate):
            return _MemoryCache.key_for(track, samplerate)

        def has(self, key):
            return key in self.keys

        def load(self, _key):
            return None

        def save(self, key, _audio, _samplerate):
            self.keys.add(key)

    class InlinePool:
        max_workers = 2

        def __init__(self, _workers):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def run(self, _plugin, fn, **_kwargs):
            return fn()

    session = _host_session(["vst3:one.vst3", "vst3:two.vst3"])
    cache = DiskLikeCache()
    refs = []
    original_mix = mix_mod.apply_track_mix

    def observe(stereo, track, times):
        if track.name == "t0":
            refs.append(weakref.ref(stereo))
        else:
            gc.collect()
            assert refs and refs[0]() is None
        return original_mix(stereo, track, times)

    monkeypatch.setattr(mix_mod, "VstWorkerPool", InlinePool)
    monkeypatch.setattr(mix_mod, "apply_track_mix", observe)
    monkeypatch.setattr(
        mix_mod,
        "render_track_source",
        lambda _ht, _sr, n: np.full((n, 2), 0.01, dtype=np.float32),
    )
    result = render_buses(session, samplerate=44100, cache=cache, auto_scale=False)
    assert np.max(result) == pytest.approx(0.02)


def test_render_buses_checks_cancel_between_tracks(monkeypatch):
    cancelled = threading.Event()
    first = _ConstantSource(0.01, on_render=cancelled.set)
    second = _ConstantSource(0.01)
    session = _host_session(["piano", "drums"], [first, second])

    with pytest.raises(vst_worker.VstWorkerCancelled):
        render_buses(session, samplerate=44100, cancel_event=cancelled)
    assert first.calls == 1
    assert second.calls == 0


class _AbortAwareSource(SoundSource):
    name = "abort-aware"

    def __init__(self) -> None:
        self.seen = None

    def render(self, notes, samplerate: int, n_frames: int, *,
               cancel_event=None, deadline=None):
        self.seen = (cancel_event, deadline)
        return np.zeros((n_frames,), dtype=np.float32)


def test_render_track_source_forwards_abort_to_aware_subclass_only():
    aware = _AbortAwareSource()
    tr = Track(name="aware", instrument=Instrument(program="piano"), notes=[_note()])
    ht = HostTrack(track=tr, source=aware)
    event = threading.Event()
    deadline = time.monotonic() + 10.0
    render_track_source(ht, 44100, 8, cancel_event=event, deadline=deadline)
    assert aware.seen == (event, deadline)

    plain = _ConstantSource()
    ht2 = HostTrack(track=tr, source=plain)
    render_track_source(ht2, 44100, 8, cancel_event=event, deadline=deadline)
    assert plain.calls == 1


def test_host_engine_forwards_cancel_and_deadline(monkeypatch):
    import tsov.host.mix as mix_mod

    captured = {}

    def _fake_render_buses(_session, **kwargs):
        captured.update(kwargs)
        return np.zeros((4, 2), dtype=np.float32)

    monkeypatch.setattr(mix_mod, "render_buses", _fake_render_buses)
    engine = object.__new__(HostEngine)
    engine.samplerate = 44100
    event = threading.Event()
    deadline = time.monotonic() + 20.0
    engine.render(object(), cancel_event=event, deadline=deadline)
    assert captured["cancel_event"] is event
    assert captured["deadline"] == deadline


def test_vst3_source_forwards_abort_and_prefers_active_pool_worker(monkeypatch):
    class _Worker:
        def __init__(self) -> None:
            self.loads = []
            self.renders = []

        def load(self, path, sr=44100):
            self.loads.append((path, sr))
            return {}

        def render(self, path, events, sr, n_frames, **kwargs):
            self.renders.append((path, events, sr, n_frames, kwargs))
            return np.zeros((n_frames,), dtype=np.float32)

    worker = _Worker()
    monkeypatch.setattr("tsov.host.instrument.current_vst_worker", lambda: worker)
    monkeypatch.setattr(
        "tsov.host.instrument.get_worker",
        lambda: (_ for _ in ()).throw(AssertionError("must not touch _GLOBAL")),
    )
    src = VST3Source("C:/fake.vst3")
    assert src._worker is worker
    assert worker.loads

    event = threading.Event()
    deadline = time.monotonic() + 10.0
    out = src.render([_note()], 48000, 16, cancel_event=event, deadline=deadline)
    assert out.shape == (16,)
    _, _, sr, n_frames, kwargs = worker.renders[-1]
    assert (sr, n_frames) == (48000, 16)
    assert kwargs["cancel_event"] is event
    assert kwargs["deadline"] == deadline


def test_vst3_lazy_init_loads_on_pool_worker_with_abort(monkeypatch):
    class _Worker:
        def __init__(self) -> None:
            self.load_kwargs = None

        def load(self, path, sr=44100, *, cancel_event=None, deadline=None):
            self.load_kwargs = (path, sr, cancel_event, deadline)
            return {}

    worker = _Worker()
    event = threading.Event()
    deadline = time.monotonic() + 10.0
    monkeypatch.setattr("tsov.host.instrument.current_vst_worker", lambda: worker)
    monkeypatch.setattr(
        "tsov.host.instrument.current_vst_request_abort",
        lambda: (event, deadline),
    )
    monkeypatch.setattr(
        "tsov.host.instrument.get_worker",
        lambda: (_ for _ in ()).throw(AssertionError("must stay on pool worker")),
    )

    src = VST3Source("C:/fake.vst3")
    assert src._worker is worker
    assert worker.load_kwargs == ("C:/fake.vst3", 44100, event, deadline)


def test_worker_editor_failure_after_ack_is_readable_and_retry_clears(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace
    from tsov.host.live_editor import resolve_live_or_worker_editor_status

    worker = vst_worker.VstWorker()
    monkeypatch.setattr(vst_worker, "_GLOBAL", worker)
    monkeypatch.setattr(vst_worker, "_EDITOR_CLOSED_CALLBACKS", [])
    plugin = str(tmp_path / "p.vst3")
    worker._loaded[plugin] = {}
    monkeypatch.setattr(worker, "_request", lambda *a, **kw: {})
    worker.open_editor(plugin, state_path=str(tmp_path / "bad.state"))
    messages = [dict(event="editor_error", plugin=plugin, error="window failed"),
                dict(event="editor_closed", plugin=plugin)]
    proc = SimpleNamespace(stdout=list(map(json.dumps, messages)), poll=lambda: 0)
    worker._proc = proc
    worker._reader_loop(proc)
    status = resolve_live_or_worker_editor_status("test")
    assert not status["open"] and status["editor_error"] == "window failed"
    assert not status.get("state_path")
    worker.open_editor(plugin, state_path=str(tmp_path / "retry.state"))
    assert "editor_error" not in vst_worker.editor_status()
    worker._on_editor_closed(plugin, str(tmp_path / "retry.state"))
    assert vst_worker.editor_status()["state_path"].endswith("retry.state")
    worker._reset_editor_session()
    assert worker._editor_epochs[plugin] == 2
    assert not worker.saved_editor_state(plugin)
    assert not vst_worker.editor_status().get("plugin")
