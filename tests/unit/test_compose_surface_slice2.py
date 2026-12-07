"""Slice 2：创作工具核心面（自动化 / 路由 / Part-safe 写谱）回归。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tsov.agent import tools_compose as tc
from tsov.agent.tools import build_default_registry
from tsov.core.notes import Note
from tsov.core.score import Bus, Instrument, Part, Score, Track
from tsov.host.mix import active_automation


def _score(*tracks: Track, **kwargs) -> Score:
    return Score(
        title="slice2",
        tempo=kwargs.pop("tempo", 120.0),
        time_signature=kwargs.pop("time_signature", "4/4"),
        tracks=list(tracks),
        **kwargs,
    )


def _track(name: str = "lead", notes: list[Note] | None = None, **kwargs) -> Track:
    return Track(
        name=name,
        instrument=Instrument(backend="fluidsynth", program="piano", volume=0.8),
        notes=list(notes or []),
        **kwargs,
    )


def _save(path: Path, score: Score) -> Path:
    path.write_text(json.dumps(score.to_dict(), ensure_ascii=False), encoding="utf-8")
    return path


def _load(path: Path) -> Score:
    return Score.from_dict(json.loads(path.read_text(encoding="utf-8")))


def test_set_automation_coordinates_upsert_replace_delete_clear(tmp_path):
    sp = _save(tmp_path / "score.json", _score(_track()))
    tc.tool_set_automation({
        "score_path": str(sp),
        "output": str(sp),
        "param": "volume",
        "mode": "replace",
        "points": [[0.0, 0.4], [1.0, 0.8]],
    })
    tc.tool_set_automation({
        "score_path": str(sp),
        "output": str(sp),
        "param": "volume",
        "bar_points": [
            {"bar": 2, "grid": 5, "value": 1.2},
            {"bar": 3, "beat": 2, "value": 0.6},
        ],
    })
    assert _load(sp).tracks[0].automation["volume"] == [
        [0.0, 0.4],
        [1.0, 0.8],
        [2.5, 1.2],
        [4.5, 0.6],
    ]

    tc.tool_set_automation({
        "score_path": str(sp),
        "output": str(sp),
        "param": "volume",
        "mode": "delete_range",
        "bar_range": [2, 2],
    })
    assert _load(sp).tracks[0].automation["volume"] == [[0.0, 0.4], [1.0, 0.8], [4.5, 0.6]]

    tc.tool_set_automation({
        "score_path": str(sp),
        "output": str(sp),
        "param": "volume",
        "mode": "replace",
        "points": [[0.25, 1.0]],
    })
    assert _load(sp).tracks[0].automation["volume"] == [[0.25, 1.0]]

    tc.tool_set_automation({
        "score_path": str(sp),
        "output": str(sp),
        "param": "volume",
        "mode": "clear",
        "points": [],
    })
    assert "volume" not in _load(sp).tracks[0].automation


def test_set_automation_materialized_lanes_keeps_cc11_active(tmp_path):
    tr = _track(lanes=[])
    sp = _save(tmp_path / "score.json", _score(tr))
    tc.tool_set_automation({
        "score_path": str(sp),
        "output": str(sp),
        "track": 0,
        "param": "cc11",
        "bar_points": [{"bar": 1, "value": 0.5}, {"bar": 2, "grid": 9, "value": 1.0}],
    })
    loaded = _load(sp).tracks[0]
    assert loaded.lanes is not None
    assert "cc11" in {item["param"] for item in loaded.lanes}
    assert active_automation(loaded)["cc11"] == [[0.0, 0.5], [3.0, 1.0]]


def test_set_automation_frozen_track_rejects_cc1(tmp_path):
    tr = _track(freeze={"asset_id": "a" * 8, "content_hash": "b" * 8, "sample_rate": 44100,
                        "length": 1.0, "rendered_at": "2026-12-03"})
    sp = _save(tmp_path / "score.json", _score(tr))
    with pytest.raises(ValueError, match="冻结"):
        tc.tool_set_automation({
            "score_path": str(sp),
            "output": str(sp),
            "param": "cc1",
            "mode": "replace",
            "points": [[0.0, 0.5]],
        })
    assert "cc1" not in _load(sp).tracks[0].automation


def test_manage_routing_and_set_track_mix_bus_sends(tmp_path):
    score = _score(_track(), buses=[Bus(name="verb")])
    sp = _save(tmp_path / "score.json", score)

    tc.tool_manage_routing({
        "score_path": str(sp), "output": str(sp), "action": "add_bus",
        "name": "drum", "volume": 0.75, "pan": 0.2,
    })
    tc.tool_manage_routing({
        "score_path": str(sp), "output": str(sp), "action": "set_bus_mix",
        "name": "drum", "volume": 0.6, "pan": -0.4, "mute": True,
    })
    tc.tool_manage_routing({
        "score_path": str(sp), "output": str(sp), "action": "set_folder_mix",
        "folder": "rhythm", "volume": 0.65, "mute": False, "solo": True,
    })
    tc.tool_manage_routing({
        "score_path": str(sp), "output": str(sp), "action": "set_track_folder",
        "track": 0, "folder": "rhythm",
    })
    tc.tool_set_track_mix({
        "score_path": str(sp), "output": str(sp), "track": 0,
        "bus": "drum", "sends": {"verb": 0.35},
    })

    loaded = _load(sp)
    drum_bus = next(bus for bus in loaded.buses if bus.name == "drum")
    assert drum_bus.volume == pytest.approx(0.6)
    assert drum_bus.pan == pytest.approx(-0.4)
    assert loaded.folders["rhythm"]["volume"] == pytest.approx(0.65)
    assert loaded.folders["rhythm"]["solo"] is True
    assert loaded.tracks[0].folder == "rhythm"
    assert loaded.tracks[0].bus == "drum"
    assert loaded.tracks[0].sends == {"verb": 0.35}

    with pytest.raises(ValueError, match="轨道路由引用"):
        tc.tool_manage_routing({
            "score_path": str(sp), "output": str(sp), "action": "remove_bus", "name": "drum",
        })
    tc.tool_set_track_mix({
        "score_path": str(sp), "output": str(sp), "track": 0, "bus": "master", "sends": {},
    })
    tc.tool_manage_routing({
        "score_path": str(sp), "output": str(sp), "action": "remove_bus", "name": "drum",
    })
    assert "drum" not in {bus.name for bus in _load(sp).buses}


def test_write_notes_cross_bar_replace_and_triplets(tmp_path):
    score = _score(_track(notes=[
        Note(start=0.0, end=0.125, pitch_midi=60, pitch_hz=261.63, velocity=0.8),
        Note(start=2.0, end=2.125, pitch_midi=61, pitch_hz=277.18, velocity=0.8),
        Note(start=4.0, end=4.125, pitch_midi=62, pitch_hz=293.66, velocity=0.8),
    ]))
    sp = _save(tmp_path / "score.json", score)
    tc.tool_write_notes({
        "score_path": str(sp), "output": str(sp), "mode": "replace",
        "notes": [{"bar": 1, "grid": 5, "len": 20, "pitch_midi": 72}],
    })
    notes = _load(sp).tracks[0].notes
    assert [note.pitch_midi for note in notes] == [72, 62]
    assert notes[0].start == pytest.approx(0.5)
    assert notes[0].end == pytest.approx(3.0)

    tc.tool_write_notes({
        "score_path": str(sp), "output": str(sp), "subdiv": "8T",
        "notes": [{"bar": 1, "grid": 2, "len": 3, "pitch_midi": 64}],
    })
    tc.tool_write_notes({
        "score_path": str(sp), "output": str(sp), "subdiv": "16T",
        "notes": [{"bar": 1, "grid": 2, "len": 3, "pitch_midi": 65}],
    })
    notes = _load(sp).tracks[0].notes
    eight_t = next(note for note in notes if note.pitch_midi == 64)
    sixteen_t = next(note for note in notes if note.pitch_midi == 65)
    assert eight_t.start == pytest.approx(2.0 / 12.0, abs=1e-6)
    assert eight_t.end == pytest.approx(2.0 / 12.0 + 0.5, abs=1e-6)
    assert sixteen_t.start == pytest.approx(2.0 / 24.0, abs=1e-6)
    assert sixteen_t.end == pytest.approx(2.0 / 24.0 + 0.25, abs=1e-6)


def test_write_notes_multi_part_gate_and_part_roundtrip(tmp_path):
    p1 = Part(
        id="p1", start=0.0, length=2.0,
        notes=[Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8)],
    )
    p2 = Part(
        id="p2", start=4.0, length=2.0,
        notes=[Note(start=0.0, end=0.5, pitch_midi=67, pitch_hz=392.0, velocity=0.8)],
    )
    score = _score(_track(parts=[p1, p2]))
    sp = _save(tmp_path / "score.json", score)

    with pytest.raises(ValueError, match="多 Part|偏移 Part"):
        tc.tool_write_notes({
            "score_path": str(sp), "output": str(sp),
            "notes": [{"bar": 1, "grid": 1, "len": 2, "pitch_midi": 72}],
        })
    tc.tool_write_notes({
        "score_path": str(sp), "output": str(sp), "part": "p1",
        "notes": [{"bar": 1, "grid": 9, "len": 2, "pitch_midi": 72}],
    })

    loaded = _load(sp)
    assert [note.pitch_midi for note in loaded.tracks[0].parts[0].notes] == [60, 72]
    assert [note.pitch_midi for note in loaded.tracks[0].parts[1].notes] == [67]
    assert [note.pitch_midi for note in loaded.tracks[0].notes] == [60, 72, 67]


def test_pattern_duplicate_and_create_track_routing(tmp_path):
    drums = _track("drums")
    drums.instrument.program = "drums"
    score = _score(drums)
    sp = _save(tmp_path / "score.json", score)
    tc.tool_apply_pattern({
        "score_path": str(sp), "output": str(sp), "pattern": "pop_4_4_base",
        "start_bar": 1, "bars": 1,
    })
    notes = _load(sp).tracks[0].notes
    assert len(notes) == len(tc._DRUM_PATTERNS["pop_4_4_base"])
    assert {36, 38, 42} <= {note.pitch_midi for note in notes}

    tc.tool_duplicate_bars({
        "score_path": str(sp), "output": str(sp), "track": 0,
        "src_start_bar": 1, "src_end_bar": 1, "dest_start_bar": 2,
    })
    assert len(_load(sp).tracks[0].notes) == len(notes) * 2

    tc.tool_manage_routing({
        "score_path": str(sp), "output": str(sp), "action": "add_bus", "name": "synth",
    })
    tc.tool_create_track({
        "score_path": str(sp), "output": str(sp), "program": "synth_lead",
        "name": "lead", "volume": 0.7, "bus": "synth", "folder": "leads",
    })
    created = _load(sp).tracks[-1]
    assert created.instrument.program == "synth_lead"
    assert created.instrument.volume == pytest.approx(0.7)
    assert created.bus == "synth"
    assert created.folder == "leads"


def test_slice2_schema_registration():
    registry = build_default_registry()
    names = {spec.name for spec in registry.specs()}
    assert {"set_automation", "manage_routing"} <= names
    assert "part" in registry.get("write_notes").parameters["properties"]
    assert registry.get("write_notes").parameters["properties"]["subdiv"]["enum"] == ["16", "8T", "16T"]
    assert {"bus", "sends"} <= set(registry.get("set_track_mix").parameters["properties"])
    assert {"bus", "folder"} <= set(registry.get("create_track").parameters["properties"])
