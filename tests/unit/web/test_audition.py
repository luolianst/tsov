"""P132 · Web、内置 Agent 与工作台共用分段回听。"""
import copy
import json
import os

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from tsov.agent.workbench import specs, validate
from tsov.core.notes import Note
from tsov.core.score import Score, Track
from tsov.host.project import Project
from tsov.render.fluidsynth_backend import default_soundfont
from tsov.web import create_app


@pytest.mark.parametrize("args", [{"tracks": [True]}, {"tracks": []}, {"full": 1},
                                  {"full": True, "ranges": [[1, 2]]}, {"ranges": [[4, 1]]},
                                  {"ranges": [[0, float("nan")]]}, {"file": "x"}])
def test_audition_rejects_invalid(args):
    with pytest.raises(ValueError):
        validate({"action": "audition", **args})


@pytest.mark.skipif(not default_soundfont(), reason="需要本地 FluidSynth 音源")
def test_audition_end_to_end(tmp_path):
    score = Score(tracks=[Track(name="left", pan=-1, notes=[Note(s, s + .5, 60, 261.63)
                                                             for s in (2, 12, 15)]),
                          Track(name="right", pan=1, notes=[Note(2, 2.5, 72, 523.25)])])
    Project.create("demo", score, parent=tmp_path)
    app = create_app(tmp_path)
    state = app.state.tsov
    project = state.get_project("demo")
    edit = copy.deepcopy(project.score)
    for n in edit.tracks[0].notes[:2]:
        n.velocity = .4
    assert project.apply_score(edit)["ok"]
    before = project.score.to_dict()
    root = os.path.normcase(str(project.root.resolve()))
    url = "/api/projects/demo/workbench"
    with TestClient(app) as client:
        result = client.post(url + "/audition", json={}).json()
        print("auto", result)
        assert result["history"]["source"] == "user"
        assert [(c["start"], c["end"]) for c in result["clips"]] == [(1, 3.5), (11, 13.5)]
        assert result["duration"] == 5
        for clip in result["clips"]:
            assert client.get(clip["url"]).content[:4] == b"RIFF"
        _, control = specs(lambda _, data: state.workbench("demo", data))
        solo = json.loads(control.handler({"action": "audition", "tracks": [0], "ranges": [[2, 2.5]]}))
        assert solo["history"]["source"] == "agent"
        audio, sr = sf.read(solo["clips"][0]["file"])
        print("solo", solo, np.max(abs(audio), axis=0))
        assert len(audio) == 2.5 * sr and np.max(abs(audio[:, 0])) > .001
        assert np.max(abs(audio[:, 1])) < .0001
        assert client.post(url, json={"root": "wrong", "action": "audition"}).status_code == 409
        full = client.post(url, json={"root": root, "action": "audition", "full": True}).json()
        print("full", full)
        assert full["duration"] == 16.5
        assert client.post(url + "/audition", json={"tracks": [2]}).status_code == 400
        assert client.post(url + "/audition", json={"_source": "agent"}).status_code == 400
        assert client.post(url + "/audition", json={"_exact": True, "ranges": [[1, 2]]}).status_code == 400
        assert client.get(url + "/audition/score.json").status_code == 404
        assert project.score.to_dict() == before and project.journal.cursor == 1
        assert not (project.root / "exports").exists()

    # Reopen the service on the same project root: both sources remain searchable.
    with TestClient(create_app(tmp_path)) as reopened:
        history = reopened.get("/api/projects/demo/audition-history").json()
        assert history["total"] == 3
        assert {row["source"] for row in history["records"]} == {"user", "agent"}
