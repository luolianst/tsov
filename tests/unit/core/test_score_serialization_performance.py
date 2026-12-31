"""ADR-0005 serialization fidelity and large-score conversion regression tests."""

from __future__ import annotations

import json
from dataclasses import asdict

from tsov.core.notes import Note, Segment, Voice
from tsov.core.score import Bookmark, Bus, Effect, Instrument, KeyCandidate, Part, Score, Track
from tsov.host.command import EditBatch
from tsov.host.project import Project


def _legacy_track(track: Track) -> dict:
    """Reference shape emitted by the former asdict-based implementation."""
    data = asdict(track)
    if track.parts is not None:
        data["parts"] = [part.to_dict() for part in track.parts]
        data["notes"] = [note.to_dict() for note in track.flat_notes()]
    return data


def _score() -> Score:
    shared_note = Note(0.0, 0.25, 60, 261.63, velocity=0.42)
    return Score(
        title="serialization regression",
        tempo=97.5,
        time_signature="6/8",
        key_candidates=[KeyCandidate("C major", 0.73)],
        tracks=[
            Track(
                name="shared part",
                instrument=Instrument(
                    backend="fluidsynth", program="piano", volume=0.7,
                    effects=[Effect("reverb", {"room": 0.4, "nested": [1, 2]})],
                    params={"mod": {"amount": 0.3}},
                    preset={"kind": "state", "path": "preset.state"},
                ),
                notes=[shared_note],
                automation={"volume": [[0.0, 0.7]]},
                parts=[Part("p0", 0.0, 0.5, [shared_note])],
                lanes=[{"id": "v1", "points": [[0.0, 0.7]]}],
            ),
            Track(
                name="offset parts",
                notes=[Note(2.0, 2.25, 64, 329.63)],
                parts=[
                    Part("p1", 1.5, 0.5, [Note(0.5, 0.75, 64, 329.63)]),
                    Part("p2", 4.0, 0.5, [Note(0.0, 0.25, 67, 392.0)]),
                ],
                sends={"verb": 0.25},
                freeze={"asset_id": "abc", "extra": [1]},
            ),
        ],
        meta={"nested": {"runs": ["one", "two"]}},
        buses=[Bus("verb", 0.8, automation={"volume": [[0.0, 0.8]]},
                   effects=[Effect("delay", {"ms": 120.0})])],
        master=Bus("master", automation={"pan": [[0.0, 0.1]]}),
        bookmarks=[Bookmark("project", "", "section", 1.0, 3.0, "A", "blue")],
        folders={"strings": {"volume": 0.8, "automation": [[0.0, 1.0]]}},
    )


def test_manual_score_serialization_matches_legacy_shape_and_json_bytes():
    score = _score()
    expected = asdict(score)
    expected["tracks"] = [_legacy_track(track) for track in score.tracks]

    actual = score.to_dict()
    assert actual == expected
    assert list(actual) == list(expected)
    assert json.dumps(actual, ensure_ascii=False, indent=2).encode() == json.dumps(
        expected, ensure_ascii=False, indent=2
    ).encode()
    assert Track.from_dict(actual["tracks"][1]).to_dict() == actual["tracks"][1]
    assert Voice([Note(0, 0.25, 60, 261.63)], segments=[Segment(0, 1, "phrase")]).to_dict() == {
        "notes": [Note(0, 0.25, 60, 261.63).to_dict()],
        "bpm": 120.0,
        "bpm_confidence": 0.0,
        "segments": [{"start": 0, "end": 1, "type": "phrase"}],
        "source_audio": "",
        "backend": "",
    }


def test_dict_shaped_effectors_and_other_nested_dataclasses_remain_compatible():
    score = _score()
    score.tracks[0].instrument.effects = [{"type": "legacy", "params": {"nested": [1]}}]
    score.buses[0].effects = [{"type": "legacy bus", "params": {"enabled": True}}]
    score.buses = [score.buses[0], {"name": "legacy bus", "volume": 0.6}]
    score.bookmarks.append({"scope": "project", "kind": "mark", "start": 5.0})
    score.key_candidates.append({"key": "legacy", "confidence": 0.2})
    score.meta["legacy"] = Segment(1.0, 2.0, "phrase")

    expected = asdict(score)
    expected["tracks"] = [_legacy_track(track) for track in score.tracks]
    assert score.to_dict() == expected
    assert json.dumps(score.to_dict(), ensure_ascii=False, indent=2) == json.dumps(
        expected, ensure_ascii=False, indent=2
    )


def test_serialized_nested_mutables_do_not_alias_live_score():
    score = _score()
    data = score.to_dict()
    data["meta"]["nested"]["runs"].append("copy")
    data["tracks"][0]["instrument"]["params"]["mod"]["amount"] = 1.0
    data["tracks"][0]["instrument"]["effects"][0]["params"]["nested"].append(3)
    data["tracks"][0]["automation"]["volume"][0][1] = 1.0
    data["tracks"][0]["parts"][0]["notes"][0]["velocity"] = 1.0
    data["tracks"][1]["freeze"]["extra"].append(2)
    data["buses"][0]["automation"]["volume"][0][1] = 0.0
    data["folders"]["strings"]["automation"][0][1] = 0.0

    assert score.meta["nested"]["runs"] == ["one", "two"]
    assert score.tracks[0].instrument.params["mod"]["amount"] == 0.3
    assert score.tracks[0].instrument.effects[0].params["nested"] == [1, 2]
    assert score.tracks[0].automation["volume"] == [[0.0, 0.7]]
    assert score.tracks[0].parts[0].notes[0].velocity == 0.42
    assert score.tracks[1].freeze["extra"] == [1]
    assert score.buses[0].automation["volume"] == [[0.0, 0.8]]
    assert score.folders["strings"]["automation"] == [[0.0, 1.0]]


def test_project_batch_uses_serialized_gate_and_two_conversions_for_edits(tmp_path, monkeypatch):
    project = Project.create(
        "serialization-regression",
        Score(tracks=[Track(name="lead", notes=[Note(0.0, 0.3, 60, 261.63)])]),
        parent=tmp_path / "output",
    )
    original = Score.to_dict
    calls = []

    def counted(score):
        calls.append(score)
        return original(score)

    monkeypatch.setattr(Score, "to_dict", counted)
    unchanged = project.apply_batch(
        EditBatch().add("set_velocity", track=0, index=0, value=0.8)
    )
    assert unchanged["ok"] is True and unchanged["changed"] is False
    assert len(calls) == 2  # preserves legacy serialized equality for no-op detection

    calls.clear()
    changed = project.apply_batch(
        EditBatch().add("set_velocity", track=0, index=0, value=0.6)
    )
    assert changed["ok"] is True and changed["changed"] is True
    assert len(calls) == 2  # journal pre-state and one persisted post-state

    after_edit = (project.root / "score.json").read_bytes()
    assert project.undo()
    before_edit = (project.root / "score.json").read_bytes()
    assert project.redo()
    assert (project.root / "score.json").read_bytes() == after_edit
    assert before_edit != after_edit
