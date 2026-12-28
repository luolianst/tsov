import copy

import pytest
from fastapi.testclient import TestClient

from tsov.core.notes import Note
from tsov.core.score import Score, Track
from tsov.host.project import Project
from tsov.web import create_app


def setup_edit(tmp_path):
    score = Score(tempo=120, tracks=[
        Track(name=name, notes=[Note(t, t+.5, 60, 261.63) for t in (0, 6)])
        for name in ("lead", "bass", "drums")])
    Project.create("demo", score, parent=tmp_path)
    app = create_app(tmp_path)
    p = app.state.tsov.get_project("demo")
    after = copy.deepcopy(p.score)
    for i in (1, 2):
        for n in after.tracks[i].notes:
            n.velocity = .31
    result = p.apply_score(after, source="agent")
    return app, p, result["seq"]


def test_multitrack_restore_and_undo(tmp_path):
    app, p, seq = setup_edit(tmp_path)
    run = app.state.tsov.workbench
    summary = run("demo", {"action":"compare", "seq":seq})
    assert [t["track"] for t in summary["tracks"]] == [1, 2]
    assert summary["tracks"][1]["bars"] == [[1, 1], [4, 4]]
    later = copy.deepcopy(p.score)
    later.tracks[0].pan = .5
    later.tracks[2].pan = -.25
    assert p.apply_score(later)["ok"]
    command = dict(action="restore_track", seq=seq, token=summary["token"], track=2)
    with TestClient(app) as client:
        url = "/api/projects/demo/compare"
        assert client.post(url, json={**command, "token":"stale"}).status_code == 409
        assert client.post(url, json=command).is_success
        assert p.score.tracks[2].notes[0].velocity != .31
        assert p.score.tracks[1].notes[0].velocity == .31
        assert p.score.tracks[0].pan == .5
        assert p.score.tracks[2].pan == -.25
        assert p.undo()
        assert p.score.tracks[2].notes[0].velocity == .31
    current = copy.deepcopy(p.score)
    current.tracks[2].notes[0].velocity = .55
    assert p.apply_score(current)["ok"]
    with pytest.raises(RuntimeError):
        run("demo", command)
    assert p.score.tracks[2].notes[0].velocity == .55


def test_compare_audio_matches_and_keeps_live_score(tmp_path):
    from tsov.render.fluidsynth_backend import default_soundfont
    from tsov.agent.workbench import comparison_spec
    import json
    if not default_soundfont():
        pytest.skip("local soundfont unavailable")
    app, p, seq = setup_edit(tmp_path)
    before = p.score.to_dict()
    call = comparison_spec(lambda _, args: app.state.tsov.workbench("demo", args)).handler
    info = json.loads(call({"action": "compare"}))
    args = dict(action="compare_audio", track=2, seq=seq, token=info["token"], range_index=1)
    with TestClient(app) as client:
        a = client.post("/api/projects/demo/compare", json={**args, "side":"A"}).json()
        b = json.loads(call({**args, "side":"B"}))
        assert a["history"]["source"] == "user" and b["history"]["source"] == "agent"
        assert a["history_id"] != b["history_id"]
        for r in (a, b):
            clip = r["clips"][0]
            assert (clip["start"], clip["end"]) == (6, 8)
            assert clip["file"] and clip["url"]
        assert p.score.to_dict() == before and p.journal.cursor == 1


def test_undo_after_branch_never_selects_abandoned_diff(tmp_path):
    app, p, seq = setup_edit(tmp_path)
    for pan in (.5, -.5):
        alt = copy.deepcopy(p.score)
        alt.tracks[0].pan = pan
        assert p.apply_score(alt)["ok"]
        assert p.undo()
    with TestClient(app) as web:
        current = web.get("/api/projects/demo/state").json()
        assert current["comparison_seq"] == seq
        assert app.state.tsov.workbench("demo", {"action":"compare"})["seq"] == seq
