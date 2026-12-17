from __future__ import annotations

from types import SimpleNamespace

from tsov.core.notes import Note
from tsov.core.score import Bus, Instrument, Score, Track
from tsov.host.command import EditBatch
from tsov.host.live import LiveBridge, score_to_graph
from tsov.host.project import Project


class FakeLiveClient:
    info = {"sampleRate": 44100.0}
    revision = 0

    def __init__(self) -> None:
        self.calls = []

    def load_graph(self, graph, revision=None):
        self.calls.append({"graph": graph, "revision": revision})
        self.revision += 1
        return {"ok": True, "revision": self.revision, "tracks": len(graph["tracks"])}

    def patch(self, ops, revision=None):
        self.calls.append({"ops": ops, "revision": revision})
        self.revision += 1
        return {"ok": True, "revision": self.revision, "ops": len(ops)}


class IncrementalLiveClient:
    info = {"sampleRate": 44100.0}
    revision = 1

    def __init__(self) -> None:
        self.loads: list[dict] = []
        self.patches: list[list[dict]] = []

    def load_graph(self, graph, revision=None):
        self.loads.append(graph)
        self.revision += 1
        return {"ok": True, "revision": self.revision}

    def patch(self, ops, revision=None):
        self.patches.append(ops)
        self.revision += 1
        return {"ok": True, "revision": self.revision, "ops": len(ops)}


def _score() -> Score:
    return Score(
        tempo=120.0,
        time_signature="4/4",
        tracks=[
            Track(
                name="lead",
                instrument=Instrument(backend="vst3", program="vst3:x", volume=0.5),
                notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
                pan=-0.25,
                mute=True,
            )
        ],
    )


def test_score_to_graph_includes_notes_and_mix():
    graph = score_to_graph(_score(), sample_rate=44100.0)
    assert graph["sample_rate"] == 44100.0
    track = graph["tracks"][0]
    assert track["name"] == "lead"
    assert track["gain"] == 0.5
    assert track["pan"] == -0.25
    assert track["mute"] is True
    assert track["notes"][0]["pitch_midi"] == 60
    assert track["notes"][0]["end"] == 0.5


def test_project_apply_batch_pushes_live_graph(tmp_path):
    project = Project.create("live-test", _score(), parent=tmp_path)
    client = FakeLiveClient()
    project.attach_live(client)

    result = project.apply_batch(EditBatch("mix").add("set_track_mix", track=0, value={"volume": 0.75}))

    assert result["applied"] == 1
    assert result["live"]["ok"] is True
    assert client.revision == 1
    assert client.calls[0]["graph"]["tracks"][0]["gain"] == 0.75
    assert client.calls[0]["revision"] == 0


def test_project_apply_score_pushes_live_graph(tmp_path):
    project = Project.create("live-score-test", _score(), parent=tmp_path)
    client = FakeLiveClient()
    project.attach_live(client)

    new_score = _score()
    new_score.tracks[0].notes[0].pitch_midi = 64
    result = project.apply_score(new_score)

    assert result["ok"] is True
    assert result["live"]["revision"] == 1
    assert client.calls[0]["graph"]["tracks"][0]["notes"][0]["pitch_midi"] == 64


def test_project_second_edit_uses_incremental_patch(tmp_path):
    project = Project.create("live-patch-test", _score(), parent=tmp_path)
    client = FakeLiveClient()
    project.attach_live(client)

    first = project.apply_batch(EditBatch("mix").add("set_track_mix", track=0, value={"volume": 0.75}))
    second = project.apply_batch(EditBatch("mix").add("set_track_mix", track=0, value={"volume": 0.6}))

    assert first["live"]["ok"] is True
    assert second["live"]["ok"] is True
    assert "graph" in client.calls[0]
    assert client.calls[1]["ops"] == [
        {
            "op": "set_track_mix",
            "track": 0,
            "gain": 0.6,
            "pan": -0.25,
            "mute": True,
            "bus": "master",
            "sends": [],
            "automation": {},
            "folder_gain": 1.0,
            "folder_automation": [],
        }
    ]
    assert client.revision == 2


def test_project_note_edit_uses_set_notes_patch(tmp_path):
    project = Project.create("live-notes-patch-test", _score(), parent=tmp_path)
    client = FakeLiveClient()
    project.attach_live(client)
    project.apply_batch(EditBatch("mix").add("set_track_mix", track=0, value={"volume": 0.75}))

    result = project.apply_score(_score_with_pitch(64))

    assert result["live"]["ok"] is True
    assert client.calls[1]["ops"][0]["op"] == "set_notes"
    assert client.calls[1]["ops"][0]["notes"][0]["pitch_midi"] == 64


def _score_with_pitch(pitch: int) -> Score:
    score = _score()
    score.tracks[0].notes[0].pitch_midi = pitch
    return score


def test_score_to_graph_honors_solo():
    score = Score(
        tempo=120.0,
        time_signature="4/4",
        tracks=[
            Track(
                name="guitar",
                instrument=Instrument(backend="vst3", program="vst3:x", volume=1.0),
                notes=[Note(start=0.0, end=0.5, pitch_midi=50, pitch_hz=146.83, velocity=0.8)],
                solo=True,
                mute=False,
            ),
            Track(
                name="drums",
                instrument=Instrument(backend="fluidsynth", program="drums", volume=1.0),
                notes=[Note(start=0.0, end=0.5, pitch_midi=36, pitch_hz=65.41, velocity=0.8)],
                solo=False,
                mute=False,
            ),
        ],
    )
    graph = score_to_graph(score, sample_rate=44100.0)
    assert graph["tracks"][0]["mute"] is False
    assert graph["tracks"][1]["mute"] is True

    score.tracks[0].mute = True
    graph_muted_solo = score_to_graph(score, sample_rate=44100.0)
    assert graph_muted_solo["tracks"][0]["mute"] is True
    assert graph_muted_solo["tracks"][1]["mute"] is True


def test_score_to_graph_projects_buses_sends_automation_folder_vca_and_perf_filter():
    score = Score(
        tempo=120.0,
        tracks=[
            Track(
                name="lead",
                instrument=Instrument(program="piano", volume=0.7),
                notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
                bus="drums",
                pan=0.25,
                sends={"reverb": 0.0, "drums": 0.4, "delay": 0.2},
                automation={
                    "volume": [[0.0, 0.8], [1.0, 1.2]],
                    "pan": [[0.0, -0.5]],
                    "cc1": [[0.0, 0.3]],
                    "cc11": [[0.0, 0.6], [0.01, 0.7]],
                    "cc64": [[0.0, 1.0]],
                    "bend": [[0.0, 0.0]],
                },
                lanes=[{"param": "volume"}, {"param": "pan"}, {"param": "cc11"}],
                folder="group",
            ),
            Track(
                name="pad",
                instrument=Instrument(program="piano"),
                notes=[Note(start=0.0, end=0.5, pitch_midi=64, pitch_hz=329.63, velocity=0.7)],
                folder="other",
            ),
        ],
        folders={
            "group": {
                "volume": 0.5,
                "mute": False,
                "solo": True,
                "automation": {"volume": [[0.0, 0.25], [0.5, 0.75]]},
            },
            "other": {"volume": 1.0, "mute": False, "solo": False},
        },
        buses=[
            SimpleNamespace(
                name="drums",
                volume=0.6,
                pan=0.2,
                mute=True,
                automation={"volume": [[0.0, 0.5]], "pan": [[0.0, -0.2]], "cc1": [[0.0, 0.1]]},
            )
        ],
        master=Bus(
            name="master",
            volume=0.9,
            pan=-0.1,
            automation={"volume": [[0.0, 1.0]], "pan": [[0.0, 0.1]]},
        ),
    )

    graph = score_to_graph(score)
    lead = graph["tracks"][0]
    assert lead["bus"] == "drums"
    assert lead["sends"] == [
        {"bus": "delay", "amount": 0.2},
        {"bus": "drums", "amount": 0.4},
    ]
    assert lead["automation"] == {
        "volume": [[0.0, 0.8], [1.0, 1.2]],
        "pan": [[0.0, -0.5]],
    }
    assert lead["folder_gain"] == 0.5
    assert lead["folder_automation"] == [[0.0, 0.25], [0.5, 0.75]]
    assert lead["mute"] is False
    assert graph["tracks"][1]["mute"] is True
    assert {event["kind"] for event in lead["perf_events"]} == {"cc11"}
    assert graph["buses"] == [
        {
            "name": "drums",
            "gain": 0.6,
            "pan": 0.2,
            "mute": True,
            "automation": {
                "volume": [[0.0, 0.5]],
                "pan": [[0.0, -0.2]],
            },
        }
    ]
    assert graph["master"] == {
        "gain": 0.9,
        "pan": -0.1,
        "automation": {
            "volume": [[0.0, 1.0]],
            "pan": [[0.0, 0.1]],
        },
    }

    score.folders["group"]["mute"] = True
    assert score_to_graph(score)["tracks"][0]["mute"] is True


def test_score_to_graph_projects_all_perf_event_kinds():
    score = _score()
    track = score.tracks[0]
    track.lanes = None
    track.automation = {
        "bend": [[0.0, -0.5]],
        "cc1": [[0.01, 0.25]],
        "cc11": [[0.02, 0.75]],
        "cc64": [[0.03, 1.0]],
    }

    events = score_to_graph(score)["tracks"][0]["perf_events"]

    assert events == [
        {"time": 0.0, "kind": "bend", "value": -0.5},
        {"time": 0.01, "kind": "cc1", "value": 0.25},
        {"time": 0.02, "kind": "cc11", "value": 0.75},
        {"time": 0.03, "kind": "cc64", "value": 1.0},
    ]


def test_live_bridge_sync_patches_notes_with_perf_events():
    score = _score()
    score.tracks[0].lanes = None
    score.tracks[0].automation = {"cc1": [[0.0, 0.25]]}
    client = IncrementalLiveClient()
    bridge = LiveBridge(client, score)

    score.tracks[0].notes[0].pitch_midi = 67
    score.tracks[0].automation["cc1"] = [[0.0, 0.8]]
    bridge.sync(score)

    assert client.patches == [[
        {
            "op": "set_notes",
            "track": 0,
            "notes": [{
                "start": 0.0,
                "end": 0.5,
                "pitch_midi": 67,
                "velocity": 0.8,
            }],
            "perf_events": [{"time": 0.0, "kind": "cc1", "value": 0.8}],
        }
    ]]


def test_live_bridge_sync_patches_perf_only_changes_as_set_notes():
    score = _score()
    score.tracks[0].lanes = None
    score.tracks[0].automation = {"cc64": [[0.0, 0.0]]}
    client = IncrementalLiveClient()
    bridge = LiveBridge(client, score)

    score.tracks[0].automation["cc64"] = [[0.0, 1.0]]
    bridge.sync(score)

    assert client.patches[0][0]["op"] == "set_notes"
    assert client.patches[0][0]["notes"] == score_to_graph(score)["tracks"][0]["notes"]
    assert client.patches[0][0]["perf_events"] == [
        {"time": 0.0, "kind": "cc64", "value": 1.0}
    ]


def test_live_bridge_sync_patches_track_mix_routing_automation_and_folder():
    score = _score()
    score.folders = {"group": {"volume": 0.8, "automation": {"volume": [[0.0, 0.5]]}}}
    score.tracks[0].folder = "group"
    score.tracks[0].mute = False
    client = IncrementalLiveClient()
    bridge = LiveBridge(client, score)

    track = score.tracks[0]
    track.instrument.volume = 0.65
    track.pan = 0.4
    track.mute = True
    track.bus = "drums"
    track.sends = {"drums": 0.3}
    track.automation = {"volume": [[0.0, 0.7]], "pan": [[0.0, 0.2]]}
    score.folders["group"] = {
        "volume": 0.4,
        "automation": {"volume": [[0.0, 0.25]]},
    }
    bridge.sync(score)

    assert client.patches == [[
        {
            "op": "set_track_mix",
            "track": 0,
            "gain": 0.65,
            "pan": 0.4,
            "mute": True,
            "bus": "drums",
            "sends": [{"bus": "drums", "amount": 0.3}],
            "automation": {
                "volume": [[0.0, 0.7]],
                "pan": [[0.0, 0.2]],
            },
            "folder_gain": 0.4,
            "folder_automation": [[0.0, 0.25]],
        }
    ]]


def test_live_bridge_sync_patches_bus_and_master_mix():
    score = _score()
    score.buses = [
        Bus(
            name="drums",
            volume=0.8,
            pan=-0.1,
            automation={"volume": [[0.0, 0.7]]},
        )
    ]
    client = IncrementalLiveClient()
    bridge = LiveBridge(client, score)

    score.buses[0].volume = 0.55
    score.buses[0].pan = 0.3
    score.buses[0].automation = {"volume": [[0.0, 0.4]], "pan": [[0.0, 0.2]]}
    score.master.volume = 0.75
    score.master.automation = {"volume": [[0.0, 0.9]]}
    bridge.sync(score)

    assert client.patches == [[
        {
            "op": "set_bus_mix",
            "bus": "drums",
            "gain": 0.55,
            "pan": 0.3,
            "mute": False,
            "automation": {
                "volume": [[0.0, 0.4]],
                "pan": [[0.0, 0.2]],
            },
        },
        {
            "op": "set_master_mix",
            "gain": 0.75,
            "pan": 0.0,
            "automation": {"volume": [[0.0, 0.9]]},
        },
    ]]


def test_live_bridge_reloads_graph_when_bus_names_change():
    score = _score()
    score.buses = [Bus(name="drums")]
    client = IncrementalLiveClient()
    bridge = LiveBridge(client, score)

    score.buses.append(Bus(name="reverb"))
    bridge.sync(score)

    assert client.patches == []
    assert len(client.loads) == 1
    assert [bus["name"] for bus in client.loads[0]["buses"]] == ["drums", "reverb"]


def test_live_bridge_filters_selected_tracks_and_remaps_mute_index():
    score = Score(
        title="filtered",
        tempo=120.0,
        tracks=[
            Track(name="empty", instrument=Instrument(program="piano"), notes=[]),
            Track(
                name="melody",
                instrument=Instrument(program="piano"),
                notes=[Note(start=0.0, end=0.5, pitch_midi=64, pitch_hz=329.63, velocity=0.8)],
            ),
        ],
    )
    client = IncrementalLiveClient()
    bridge = LiveBridge(client, score, selected_tracks=[1])

    score.tracks[1].mute = True
    bridge.sync(score)

    assert client.loads == []
    assert len(client.patches) == 1
    assert client.patches[0] == [
        {
            "op": "set_track_mix",
            "track": 0,
            "gain": 1.0,
            "pan": 0.0,
            "mute": True,
            "bus": "master",
            "sends": [],
            "automation": {},
            "folder_gain": 1.0,
            "folder_automation": [],
        }
    ]

    score.tracks[0].notes.append(
        Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)
    )
    bridge.sync(score, selected_tracks=[0, 1], force_full=True)

    assert len(client.loads) == 1
    assert [t["name"] for t in client.loads[0]["tracks"]] == ["empty", "melody"]
    assert [t["mute"] for t in client.loads[0]["tracks"]] == [False, True]
