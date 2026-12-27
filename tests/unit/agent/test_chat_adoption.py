"""P144 · 一次真实 /api/chat 事务内逐工具回读，只有模型响应由脚本提供。"""
import copy
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from tsov.core.score import Score
from tsov.host.project import Project
from tsov.web import create_app
from tsov.webapp import agent_session, config


@pytest.mark.parametrize("case", ["append", "invalid", "conflict", "independent", "rounds"])
def test_chat_adoption(tmp_path, monkeypatch, case):
    monkeypatch.setattr(config, "AGENT_SESSION_DIR", tmp_path / "sessions")
    project = Project.create("p", Score.from_dict({
        "title": "test", "key_candidates": [], "meta": {}, "tempo": 120, "time_signature": "4/4",
        "tracks": [{"name": "Piano", "notes": [], "instrument": {
            "backend": "fluidsynth", "program": "piano", "volume": 0.8, "effects": []}}],
    }), parent=tmp_path)
    app = create_app(output_dir=tmp_path)
    state = app.state.tsov
    proj = state.get_project("p")
    journal = proj.journal
    events = []
    monkeypatch.setattr(state.bus, "publish", lambda _, kind, data: events.append((kind, data)))
    snapshots = []
    scratch = project.root / config.EDITED_SCORE_NAME

    def read_host():
        pitches = [n.pitch_midi for n in proj.score.tracks[0].notes]
        disk = Project.open(project.root).score
        assert disk.to_dict() == proj.score.to_dict()
        return getattr(proj, "_rev", 0), pitches

    def model(*_):
        if len(snapshots) < sum(k == "agent_tool" and d["tool"] == "write_notes" for k, d in events):
            snapshots.append(read_host())
            if len(snapshots) == 1 and case in ("conflict", "independent"):
                edited = copy.deepcopy(proj.score)
                if case == "conflict":
                    note = copy.deepcopy(edited.tracks[0].notes[-1])
                    note.pitch_midi = 88
                    note.start, note.end = 1.5, 1.75
                    edited.tracks[0].notes.append(note)
                else:
                    edited.title = "manual"
                assert proj.apply_score(edited, "手改")["ok"]
        bar = pending.pop(0)
        if not bar:
            return {"content": "结束", "tool_calls": []}
        notes = [{"bar": bar, "grid": 99 if bar == 99 else 1 + i * 4,
                  "pitch_midi": 60 + (bar - 1) * 4 + i, "len": 2}
                 for i in range(4 if bar == 1 else 3)]
        return {"content": "", "message": {}, "tool_calls": [{
            "name": "write_notes", "id": str(bar),
            "arguments": {"score_path": str(scratch), "track": 0, "notes": notes}}]}

    monkeypatch.setattr(agent_session, "_stream_chat", model)
    rounds = [[1], [2], [3]] if case == "rounds" else [[1, 99, 2] if case == "invalid" else [1, 2]]
    with TestClient(app) as client:
        for bars in rounds:
            pending = bars + [None]
            response = client.post("/api/chat", json={"project": "p", "message": "追加"})
            assert response.status_code == 200, response.text
            assert state.agent_lock.acquire(timeout=15)
            state.agent_lock.release()
            assert not [e for e in events if e[0] == "agent_error"], events
            assert not pending
            assert read_host() == snapshots[-1]

    observations = [d["observation"] for k, d in events if k == "agent_tool"]
    assert proj.journal is journal
    assert journal.entries == Project.open(project.root).journal.entries
    writes = [d for k, d in events if k == "agent_tool" and d["tool"] == "write_notes"]
    assert [w["seq"] for w in writes if w["undoable"]] == [
        e["seq"] for e in journal.entries if e.get("tool") == "write_notes"]
    print(case, snapshots, [o.split(" ｜")[0] for o in observations])
    assert snapshots[0] == (1, [60, 61, 62, 63])
    assert any("冲突" in o for o in observations) == (case == "conflict")
    if case == "invalid":
        assert "grid" in observations[1] and snapshots[1] == snapshots[0]
    if case == "conflict":
        assert "宿主未采用" in writes[-1]["observation"]
        assert not writes[-1]["undoable"] and writes[-1]["seq"] is None
        assert snapshots[-1] == (2, [60, 61, 62, 63, 88])
        assert proj.journal.entries[-1]["source"] == "user"
        assert proj.undo() and proj.redo()
        assert read_host()[1] == snapshots[-1][1]
    else:
        assert snapshots[-2 if case == "rounds" else -1] == (
            3 if case == "independent" else 2, list(range(60, 67)))
        if case == "independent":
            assert proj.score.title == "manual"
            assert proj.undo() and proj.score.title == "manual"
            assert read_host()[1] == [60, 61, 62, 63]
        if case == "rounds":
            assert snapshots[-1] == (3, [*range(60, 67), 68, 69, 70])
        else:
            assert [len(d["added"]) for k, d in events if k == "diff_applied"] == [4, 7]


def test_state_read_waits_for_adoption_journal(tmp_path, monkeypatch):
    """在已换谱、尚未记账的窗口请求状态，禁止暴露无法撤销的新谱。"""
    from tsov.webapp.helpers import project_state

    proj = Project.create("pending", Score(title="old"), parent=tmp_path)
    entered, release, reading = threading.Event(), threading.Event(), threading.Event()
    append = proj.journal.append

    def delayed(**kwargs):
        entered.set()
        assert release.wait(5)
        return append(**kwargs)

    def read():
        reading.set()
        return project_state(proj)

    monkeypatch.setattr(proj.journal, "append", delayed)
    monkeypatch.setattr(proj, "log", lambda n: [])
    with ThreadPoolExecutor(max_workers=2) as pool:
        write = pool.submit(proj.apply_score, Score(title="new"), source="agent", action={"tool": "edit_score"})
        try:
            assert entered.wait(3)
            snapshot = pool.submit(read)
            assert reading.wait(1)
            with pytest.raises(TimeoutError):
                snapshot.result(timeout=.15)
        finally:
            release.set()
        assert write.result()["ok"]
        state = snapshot.result()
        assert state["score"]["title"] == "new" and state["history"]["can_undo"]
