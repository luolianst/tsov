"""ComposeSurface Slice 1：set_bus_mix + load_score/project_status 可观测性。"""

from __future__ import annotations

import copy
import threading
from pathlib import Path
from types import SimpleNamespace

from tsov.agent import tools as agent_tools
from tsov.core.notes import Note
from tsov.core.score import Bus, Effect, Part, Score, Track
from tsov.host import EditBatch, Project
from tsov.host.command import HANDLERS
from tsov.mcp.sessions import ProjectStore


def _note(start: float, pitch: int) -> Note:
    return Note(
        start=start,
        end=start + 0.5,
        pitch_midi=pitch,
        pitch_hz=440.0,
        velocity=0.8,
    )


def _mix_score() -> Score:
    return Score(
        title="slice1",
        tempo=120.0,
        tracks=[Track(name="melody", notes=[_note(0.0, 60)])],
        buses=[
            Bus(
                name="reverb",
                volume=0.5,
                pan=0.0,
                automation={"volume": [[0.0, 1.0]]},
                effects=[Effect(type="gain", params={"gain_db": -3.0})],
            )
        ],
        master=Bus(name="master"),
    )


def _rich_score() -> Score:
    parts = [
        Part(id="pA", start=0.0, length=1.0, notes=[_note(0.0, 60)]),
        Part(id="pB", start=2.0, length=1.0, notes=[_note(0.0, 64)]),
    ]
    return Score(
        title="rich",
        tempo=96.0,
        time_signature="6/8",
        tracks=[
            Track(
                name="lead",
                parts=parts,
                bus="reverb",
                sends={"delay": 0.35},
                folder="front",
                automation={"cc11": [[0.0, 0.8], [0.5, 0.4]], "volume": [[0.0, 1.0]]},
            ),
            Track(name="pad", notes=[_note(0.0, 67)]),
        ],
        buses=[
            Bus(
                name="reverb",
                volume=0.7,
                pan=-0.2,
                automation={"pan": [[0.0, -0.2], [1.0, 0.2]]},
                effects=[Effect(type="gain", params={"gain_db": -4.0})],
            )
        ],
        master=Bus(
            name="master",
            volume=0.85,
            pan=0.1,
            automation={"volume": [[0.0, 0.8], [1.0, 1.0]]},
            effects=[Effect(type="compressor", params={})],
        ),
    )


class _MemoryJournal:
    """Project undo/redo 所需的最小内存快照日志（不落目录）。"""

    def __init__(self) -> None:
        self.entries: list[dict] = []
        self.cursor = 0

    def snapshot(self, score: dict | None):
        return copy.deepcopy(score)

    def append(self, *, pre=None, post=None, **_kwargs):
        del self.entries[self.cursor :]
        self.entries.append({
            "seq": len(self.entries) + 1,
            "pre": copy.deepcopy(pre),
            "post": copy.deepcopy(post),
        })
        self.cursor = len(self.entries)
        return self.entries[-1]

    def load(self, snapshot):
        return copy.deepcopy(snapshot)

    def snapshot_at(self, cursor: int):
        if not self.entries:
            return None
        if cursor <= 0:
            return copy.deepcopy(self.entries[0]["pre"])
        if cursor >= len(self.entries):
            return copy.deepcopy(self.entries[-1]["post"])
        return copy.deepcopy(self.entries[cursor]["pre"])

    def undo(self):
        if self.cursor <= 0:
            return None
        self.cursor -= 1
        return self.snapshot_at(self.cursor)

    def redo(self):
        if self.cursor >= len(self.entries):
            return None
        self.cursor += 1
        return self.snapshot_at(self.cursor)


def _memory_project(score: Score) -> Project:
    project = Project.__new__(Project)
    project.score = score
    project.root = Path("in-memory")
    project.name = "mix"
    project._journal = _MemoryJournal()
    project._live_client = None
    project._live_bridge = None
    project._live_sync_callback = None
    project._lock = threading.RLock()
    project._disk_mtime = 0
    project._saved_text = None
    project.save = lambda: Path("in-memory/score.json")
    project._write_score_dict = lambda _data: Path("in-memory/score.json")
    return project


def test_set_bus_mix_updates_bus_and_master():
    assert "set_bus_mix" in HANDLERS
    out, result = (
        EditBatch()
        .add(
            "set_bus_mix",
            value={"bus": "reverb", "volume": 0.65, "pan": 0.3, "mute": True},
        )
        .add(
            "set_bus_mix",
            value={"name": "master", "volume": 0.9, "pan": -0.1, "mute": True},
        )
        .apply(_mix_score())
    )

    assert result.ok and result.applied == 2
    bus = out.buses[0]
    assert bus.volume == 0.65
    assert bus.pan == 0.3
    assert bus.mute is True
    assert out.master.volume == 0.9
    assert out.master.pan == -0.1
    assert out.master.mute is True


def test_set_bus_mix_rejects_invalid_without_partial_write():
    original = _mix_score()
    cases = [
        ({"name": "reverb"}, "至少需要"),
        ({"name": "reverb", "volume": 2.1}, "越界"),
        ({"name": "reverb", "pan": -1.1}, "越界"),
        ({"name": "reverb", "mute": "true"}, "mute 非法"),
        ({"name": "missing", "volume": 0.5}, "未知总线"),
        ({"volume": 0.5}, "需要 name"),
    ]
    for value, message in cases:
        out, result = EditBatch().add("set_bus_mix", value=value).apply(original)
        assert not result.ok and result.applied == 0
        assert message in result.errors[0]

    out, result = (
        EditBatch()
        .add("set_bus_mix", value={"name": "reverb", "volume": 1.2, "pan": 2.0})
        .apply(original)
    )
    assert not result.ok and result.applied == 0
    assert out.buses[0].volume == 0.5
    assert out.buses[0].pan == 0.0


def test_set_bus_mix_project_undo_redo():
    project = _memory_project(_mix_score())

    result = project.apply_batch(
        EditBatch("set bus mix")
        .add("set_bus_mix", value={"ref": "reverb", "volume": 1.1, "pan": 0.4})
        .add("set_bus_mix", value={"name": "master", "volume": 0.7, "pan": -0.2})
    )
    assert result["ok"] and result["changed"]
    assert project.score.buses[0].volume == 1.1
    assert project.score.buses[0].pan == 0.4
    assert project.score.master.volume == 0.7
    assert project.score.master.pan == -0.2

    assert project.undo() is True
    assert project.score.buses[0].volume == 0.5
    assert project.score.buses[0].pan == 0.0
    assert project.score.master.volume == 1.0
    assert project.score.master.pan == 0.0

    assert project.redo() is True
    assert project.score.buses[0].volume == 1.1
    assert project.score.buses[0].pan == 0.4
    assert project.score.master.volume == 0.7
    assert project.score.master.pan == -0.2


def test_tool_load_score_preserves_old_lines_and_adds_mix_metadata(monkeypatch):
    score = _rich_score()
    monkeypatch.setattr(agent_tools.os.path, "isfile", lambda _path: True)
    monkeypatch.setattr(agent_tools, "_score_from_path", lambda _path: score)
    text = agent_tools.tool_load_score({"score_path": "in-memory/score.json"})

    assert "score: rich tempo=96.0 sig=6/8" in text
    assert "track[0] name='lead'" in text
    assert "notes=2" in text
    assert "  [0] C4(60)" in text
    assert "buses: reverb(" in text
    assert "master: volume=0.85" in text
    assert "  meta: bus='reverb'" in text
    assert "sends={\"delay\":0.35}" in text
    assert "folder='front'" in text
    assert "auto={\"cc11\":2,\"volume\":1}" in text
    assert 'parts=[{"id":"pA","start":0.0,"length":1.0,"notes":1}' in text


def test_project_status_preserves_existing_and_adds_mix_observability(monkeypatch):
    store = ProjectStore(Path("in-memory-repo"))
    project = SimpleNamespace(
        name="rich",
        root=Path("in-memory-repo/output/rich"),
        score=_rich_score(),
    )
    monkeypatch.setattr(store, "get_project", lambda _name: project)
    status = store.project_status("rich")

    assert {
        "name",
        "title",
        "tempo",
        "keys",
        "tracks",
        "notes_total",
        "folders",
        "root",
        "time_signature",
        "buses",
        "master",
    } <= status.keys()
    assert status["time_signature"] == "6/8"
    assert status["notes_total"] == 3

    lead = status["tracks"][0]
    assert lead["index"] == 0
    assert lead["name"] == "lead"
    assert lead["kind"] == "midi"
    assert lead["notes"] == 2
    assert lead["bus"] == "reverb"
    assert lead["sends"] == {"delay": 0.35}
    assert lead["folder"] == "front"
    assert lead["automation"] == {"cc11": 2, "volume": 1}
    assert lead["parts"] == [
        {"id": "pA", "start": 0.0, "length": 1.0, "notes": 1},
        {"id": "pB", "start": 2.0, "length": 1.0, "notes": 1},
    ]

    assert status["buses"][0]["name"] == "reverb"
    assert status["buses"][0]["volume"] == 0.7
    assert status["buses"][0]["pan"] == -0.2
    assert status["buses"][0]["mute"] is False
    assert status["buses"][0]["effects"][0]["type"] == "gain"
    assert status["buses"][0]["automation"] == {"pan": 2}
    assert status["master"]["volume"] == 0.85
    assert status["master"]["pan"] == 0.1
    assert status["master"]["effects"][0]["type"] == "compressor"
    assert status["master"]["automation"] == {"volume": 2}
