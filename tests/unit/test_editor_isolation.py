"""P155: real project, command, IPC boundary and close handling, stub GUI only."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host import vst_worker as vw
from tsov.host.command import EditBatch
from tsov.host.live_editor import get_live_editor_provider, register_live_editor_provider
from tsov.host.project import Project
from tsov.mcp.sessions import ProjectStore, McpError
from tsov.webapp.live_transport import LiveTransport
from tsov.webapp.routes.playback import _persist_editor_state
from tsov.webapp.state import EventBus
from unit.test_live_effects_and_editor import _FakeClient, _bind_transport
from unit.live.test_perf_phase1_worker import _FakeDaw, _FakeProc


@pytest.fixture
def pair(tmp_path, monkeypatch):
    previous = get_live_editor_provider()
    register_live_editor_provider(None)
    monkeypatch.delenv("TSOV_VST_INPROC", raising=False)
    monkeypatch.setattr(vw, "_EDITOR_STATE_DIR", tmp_path / "output" / ".tsov-editor")
    plugin = tmp_path / "Sampler.vst3"
    plugin.touch()
    original = vw.editor_state_path(str(plugin))
    original.parent.mkdir(parents=True)
    original.write_bytes(b"original")
    def project(name):
        tracks = [Track(name=n, notes=[Note(0, .25, 60, 261.63)], instrument=Instrument(
            program=f"vst3:{plugin}", preset={"kind":"state","path":str(original)}
        )) for n in ("lead", "copy")]
        return Project.create(name, Score(tracks=tracks), parent=tmp_path/"output")
    try:
        yield project("A"), project("B"), str(plugin), original
    finally:
        register_live_editor_provider(previous)


def preset(proj, i=0):
    return (proj.root / proj.score.tracks[i].instrument.preset["path"]).resolve()


def worker_stub(monkeypatch, plugin):
    w = vw.VstWorker()
    w._loaded[plugin] = {}
    monkeypatch.setattr(vw, "_GLOBAL", w)
    requests = []
    def send(cmd, **request):
        assert cmd == "open_editor"
        requests.append(request)
        return {"opened": True, "state_path": request["state_path"]}
    monkeypatch.setattr(w, "_request", send)
    return w, requests


def test_worker_never_saves_over_old_reference(pair, monkeypatch):
    a, b, plugin, original = pair
    w, calls = worker_stub(monkeypatch, plugin)
    for proj in (a, b):
        result = proj.apply_batch(EditBatch().add("open_instrument_editor", track=0))
        assert result["applied"], result
        output = Path(calls[-1]["state_path"])
        assert output != original
        assert calls[-1]["preset"]["path"] == str(original)
        w._on_editor_closed(plugin, str(output))
    assert calls[0]["state_path"] != calls[1]["state_path"]


def test_pending_bound_at_open_not_last_plugin_save(pair, monkeypatch, tmp_path):
    a, b, plugin, original = pair
    store = ProjectStore(tmp_path, allow_write=True, web_guard="off")
    w, calls = worker_stub(monkeypatch, plugin)
    for proj in (a,b):
        assert proj.apply_batch(EditBatch().add("open_instrument_editor", track=0))["applied"]
        store.register_pending_editor(proj.name, 0, plugin)
        path = Path(calls[-1]["state_path"])
        path.write_bytes(proj.name.encode())
        w._on_editor_closed(plugin, str(path))
    for proj in (a,b):
        assert store.flush_pending_editors(proj.name)
        reopened = Project.open(proj.root)
        assert preset(reopened).read_bytes() == proj.name.encode()
        assert preset(reopened, 1).read_bytes() == b"original"
    assert original.read_bytes() == b"original"


def test_pending_refuses_newer_preset(pair, monkeypatch, tmp_path):
    a, _, plugin, original = pair
    store = ProjectStore(tmp_path, allow_write=True, web_guard="off")
    w, calls = worker_stub(monkeypatch, plugin)
    assert a.apply_batch(EditBatch().add("open_instrument_editor", track=0))["applied"]
    store.register_pending_editor("A", 0, plugin)
    new = tmp_path / "manual.state"
    new.write_bytes(b"manual")
    assert a.apply_batch(EditBatch().add("load_instrument_preset", track=0,
                         value={"kind":"state","path":str(new)}))["applied"]
    path = Path(calls[0]["state_path"])
    path.write_bytes(b"late")
    w._on_editor_closed(plugin, str(path))
    with pytest.raises(McpError, match="冲突"):
        store.flush_pending_editors("A")
    assert not store.flush_pending_editors("A")
    assert preset(Project.open(a.root)) == new


def test_live_copy_on_write_reopen_undo_and_late_close(pair, tmp_path):
    a,b,_,original = pair
    live = LiveTransport(EventBus())
    client = _FakeClient()
    _bind_transport(live, a, client, tmp_path / "manifest.json")
    state = SimpleNamespace(live=live, bus=EventBus())
    def save(proj, path):
        return _persist_editor_state(state, proj, target="instrument", track=0,
                                     fx_index=0, state_path=str(path), saved_in_process=True)
    try:
        path = Path(live.open_instrument_editor(a.score, 0)["state_path"])
        assert original.read_bytes() == b"original"
        assert path != original
        with pytest.raises(HTTPException) as err:
            save(b, path)
        assert err.value.status_code == 409
        assert preset(Project.open(b.root)) == original
        save(a, path)
        assert preset(Project.open(a.root)).read_bytes() == b"LIVE"
        assert preset(a, 1) == original
        assert a.undo() and preset(a) == original
        late = Path(live.open_instrument_editor(a.score, 0)["state_path"])
        assert late != path
        a.apply_batch(EditBatch().add("load_instrument_preset", track=0,
                      value={"kind":"state", "path":str(path)}))
        with pytest.raises(HTTPException) as err:
            save(a, late)
        assert err.value.status_code == 409
        assert preset(a) == path
    finally:
        live._cancel_idle_shutdown()


def test_interrupted_worker_save_is_not_adopted(pair, monkeypatch, tmp_path):
    a, _, plugin, original = pair
    store = ProjectStore(tmp_path, allow_write=True, web_guard="off")
    w, calls = worker_stub(monkeypatch, plugin)
    assert a.apply_batch(EditBatch().add("open_instrument_editor", track=0))["applied"]
    store.register_pending_editor("A", 0, plugin)
    events = []
    monkeypatch.setattr(vw, "_emit", events.append)
    def interrupted(proc, path):
        Path(path).write_bytes(b"incomplete")
        raise OSError("disk full")
    monkeypatch.setattr(_FakeProc, "save_state", interrupted)
    child = vw._ChildState(_FakeDaw())
    child.handle("open_editor", calls[0])
    assert child._plugins[plugin]["proc"].loaded_state == str(original)
    child._editor_pump(plugin)
    assert events[-1]["event"] == "editor_closed" and events[-1]["state_path"] is None
    w._on_editor_closed(plugin, None)
    with pytest.raises(McpError, match="未保存"):
        store.flush_pending_editors("A")
    assert not Path(calls[0]["state_path"]).exists()
    assert preset(Project.open(a.root)) == original
    assert original.read_bytes() == b"original"


def test_two_live_slots_close_in_reverse_order(pair, tmp_path):
    a, b, _, original = pair
    live = LiveTransport(EventBus())
    client = _FakeClient()
    _bind_transport(live, a, client, tmp_path / "manifest.json")
    state = SimpleNamespace(live=live, bus=EventBus())
    try:
        outputs = [Path(live.open_instrument_editor(a.score, i)["state_path"]) for i in (0,1)]
        assert len(set(outputs)) == 2
        for i in (1,0):
            outputs[i].write_bytes(f"track {i}".encode())
            _persist_editor_state(state, a, target="instrument", track=i, fx_index=0,
                                  state_path=str(outputs[i]), saved_in_process=True)
        assert [preset(Project.open(a.root), i) for i in (0,1)] == outputs
        assert a.undo() and preset(a, 0) == original and preset(a, 1) == outputs[1]
        assert a.undo() and preset(a, 1) == original
        assert preset(Project.open(b.root)) == original
        assert original.read_bytes() == b"original"
    finally:
        live._cancel_idle_shutdown()


def test_readonly_cannot_queue_state(pair, tmp_path):
    a, _, plugin, original = pair
    store = ProjectStore(tmp_path, allow_write=False)
    with pytest.raises(McpError, match="只读"):
        store.register_pending_editor("A", 0, plugin, str(original))
    assert not store.flush_pending_editors("A")
    assert preset(a) == original


@pytest.mark.parametrize("change_preset", [False, True])
def test_mcp_waiting_editor_preserves_concurrent_edits(pair, monkeypatch, tmp_path, change_preset):
    from unit.mcp.test_mcp import _client, _run
    from tsov.agent import tools_compose
    a, _, plugin, original = pair
    store = ProjectStore(tmp_path, allow_write=True, web_guard="off")
    worker, calls = worker_stub(monkeypatch, plugin)
    monkeypatch.setattr(tools_compose, "_proxy_live_open_editor", lambda *a, **kw: (None, "offline"))
    manual = tmp_path / "manual.state"
    manual.write_bytes(b"manual")

    def wait(timeout):
        edit = EditBatch().add("rename_track", track=1, value="unrelated")
        if change_preset:
            edit.add("load_instrument_preset", track=0, value={"kind":"state", "path":str(manual)})
        assert a.apply_batch(edit)["ok"]
        saved = Path(calls[0]["state_path"])
        saved.write_bytes(b"editor")
        worker._on_editor_closed(plugin, str(saved))
        return True

    monkeypatch.setattr(worker, "wait_editor_closed", wait)

    async def run():
        async with _client(store) as client:
            return await client.call_tool("open_instrument_editor", {"project":"A","track":0})

    response = _run(run())
    assert response.is_error == change_preset, response.content
    if change_preset:
        assert "冲突" in response.content[0].text
    reopened = Project.open(a.root)
    assert reopened.score.tracks[1].name == "unrelated"
    assert preset(reopened).read_bytes() == (b"manual" if change_preset else b"editor")
    assert original.read_bytes() == b"original"


def test_edited_processor_no_longer_matches_the_input_state(pair, monkeypatch):
    a, _, plugin, original = pair
    worker, calls = worker_stub(monkeypatch, plugin)
    assert a.apply_batch(EditBatch().add("open_instrument_editor", track=0))["applied"]
    monkeypatch.setattr(vw, "_emit", lambda msg: None)
    monkeypatch.setattr(_FakeProc, "save_state", lambda self, path: Path(path).write_bytes(b"new"))
    child = vw._ChildState(_FakeDaw())
    child.handle("open_editor", calls[0])
    child._editor_pump(plugin)
    entry = child._plugins[plugin]
    assert entry["applied_key"] is None
    assert not child._can_reuse_editor_saved_state(entry, {"kind":"state","path":str(original)}, {})
    assert child._can_reuse_editor_saved_state(entry, {"kind":"state","path":calls[0]["state_path"]}, {})
