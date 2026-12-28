import json

from fastapi.testclient import TestClient
import pytest

from tsov.core.notes import Note
from tsov.core.score import Score, Track, Part
from tsov.host import Project
from tsov.web import create_app


@pytest.fixture
def song(tmp_path):
    Project.create("demo", Score(tempo=120, tracks=[
        Track(name=str(i), parts=[Part(id="opening", start=0, length=2, notes=[
            Note(.5, 1.5, 60, 261.63, velocity=.625, deviation_cents=2, is_ornament=True),
            Note(1.5, 2.2, 65, 349.228)]),
            Part(id="verse", start=4, length=3, notes=[Note(.75, 1.25, 72, 523.25)])])
        for i in range(2)]), parent=tmp_path)
    app = create_app(tmp_path)
    p = app.state.tsov.get_project("demo")
    with TestClient(app) as web:
        yield p, web, app.state.tsov


def test_multitrack_batch_stale_and_bounds(song):
    from tsov.agent.selection import selection_spec
    p, web, state = song
    tool = selection_spec(lambda _, args: state.workbench("demo", args))
    def run(op, **params):
        return json.loads(tool.handler(dict(operation=op, **params)))
    pre = p.score.to_dict()
    selection = run("select_notes", tracks=[0,1], bars=[1,1], pitch=[60,60])
    assert selection["count"] == 2
    h = selection["handle"]
    with pytest.raises(ValueError):
        run("edit_notes", handle=h, beats=-2, semitones=1)
    assert p.score.to_dict() == pre
    assert run("edit_notes", handle=h, beats=-.5, semitones=2, velocity=.4)["ok"]
    for track in p.score.tracks:
        n = track.notes[0]
        assert (n.start, n.end, n.pitch_midi, n.velocity)==(.25,1.25,62,.4)
        assert n.is_ornament and n.deviation_cents == 2 and track.notes[2].start == 4.75
    with pytest.raises(RuntimeError):
        run("cut_notes", handle=h)
    assert p.undo() and p.score.to_dict()==pre
    with pytest.raises(RuntimeError):
        run("cut_notes", handle=h)


def test_clipboard_and_parts(song):
    p, web, state = song
    def run(op, **kw):
        return state.workbench("demo",dict(action="note_selection", operation=op, **kw))
    h=run("select_notes",tracks=[1],part_ids=["verse"])["handle"]
    clip=run("cut_notes",handle=h)["clipboard"]
    assert len(p.score.tracks[1].notes)==2
    run("paste_notes",clipboard=clip,at=7,track=0)
    assert p.score.tracks[0].notes[-1].start==7
    with pytest.raises(ValueError):
        run("select_notes",tracks=[1],pitch=[1,2])
    h=run("select_notes",tracks=[0],indices=[0])["handle"]
    clip=run("copy_notes",handle=h)["clipboard"]
    run("paste_notes",clipboard=clip,at=8,track=1)
    assert p.score.tracks[1].notes[-1].is_ornament
    assert p.score.tracks[1].notes[-1].deviation_cents == 2


def test_using_current_selection_requires_fresh_context(song):
    p, web, state = song
    def run(op, **kw):
        return state.workbench("demo",dict(action="note_selection", operation=op, **kw))
    with pytest.raises(RuntimeError):
        run("select_notes")
    def select(i):
        data={"client_id":"one","project_version":f"{p._disk_mtime}:{p._rev}",
              "project_revision":p._rev,"selected_track":0,"selected_tracks":[0],
              "selection":{"track":0,"indices":[i]}}
        assert web.post("/api/projects/demo/workbench/selection",json=data).is_success
    select(0)
    h=run("select_notes")["handle"]
    select(1)
    with pytest.raises(RuntimeError):
        run("edit_notes",handle=h,semitones=1)
    h=run("select_notes")["handle"]
    assert run("highlight_notes",handle=h)["indices"]==[1]
    assert run("edit_notes",handle=h,semitones=1)["ok"]
    assert p.score.tracks[0].notes[1].pitch_midi==66


def test_edit_selected_parts_and_reopen(song):
    p, _, state = song
    def run(op, **kw):
        return state.workbench("demo", dict(action="note_selection", operation=op, **kw))
    h=run("select_notes", tracks=[0], part_ids=["verse"])["handle"]
    assert run("edit_parts", handle=h, part_action="copy", track=1, beats=2)["ok"]
    assert len(p.score.tracks[0].parts)==2
    assert Project.open(p.root).score.tracks[1].parts[-1].start==5
    assert p.undo() and len(p.score.tracks[1].parts)==2


def test_relative_edit_does_not_double_apply_to_linked_notes(song):
    p, _, state = song
    def run(op, **kw):
        return state.workbench("demo", dict(action="note_selection", operation=op, **kw))
    token = run("select_notes", tracks=[0], part_ids=["verse"])["handle"]
    run("edit_parts", handle=token, part_action="linked_copy", track=1, beats=4)
    token = run("select_notes", tracks=[0, 1], pitch=[72, 72])["handle"]
    run("transpose_notes", handle=token, semitones=1)
    assert [n.pitch_midi for t in p.score.tracks for n in t.notes if n.start >= 4] == [73,73,73]


def test_chat_selection_updates_scratch_and_one_undo(song, monkeypatch, tmp_path):
    from tsov.webapp import config, agent_session
    p, client, state = song
    monkeypatch.setattr(config, "AGENT_SESSION_DIR", tmp_path / "sessions")
    events = []
    monkeypatch.setattr(state.bus, "publish", lambda _, k, v: events.append((k, v)))
    def model(*_):
        calls = [v for k,v in events if k == "agent_tool"]
        if not calls:
            args = dict(operation="select_notes", tracks=[1], indices=[0])
        elif len(calls) == 1:
            args = dict(operation="edit_notes", handle=json.loads(calls[0]["observation"])["handle"],
                        beats=-.5, velocity=.4)
        else:
            return {"content":"done","tool_calls":[]}
        return {"content":"","message":{},"tool_calls":[
            {"name":"note_selection","id":str(len(calls)),"arguments":args}]}
    monkeypatch.setattr(agent_session,"_stream_chat",model)
    assert client.post("/api/chat",json={"project":"demo","message":"轻一点，提前半拍"}).is_success
    assert state.agent_lock.acquire(timeout=15)
    state.agent_lock.release()
    assert not [v for k,v in events if k=="agent_error"], events
    assert p.journal.cursor == 1 and p.score.tracks[1].notes[0].start==.25
    assert json.loads((p.root/config.EDITED_SCORE_NAME).read_text("utf-8"))==p.score.to_dict()
    assert p.undo() and p.score.tracks[1].notes[0].start==.5
