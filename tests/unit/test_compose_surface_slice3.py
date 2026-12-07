"""ComposeSurface Slice 3：Bus.mute 持久化 / 离线静音 / MIDI 导入 / 入口同步。"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from tsov.agent import tools_compose as tc
from tsov.agent.tools import build_default_registry
from tsov.core.notes import Note
from tsov.core.score import Bus, Instrument, Part, Score, Track
from tsov.host import HostSession, HostTrack, render_buses
from tsov.host.command import EditBatch
from tsov.host.instrument import SoundSource
from tsov.mcp.server import WRITE_REGISTRY_TOOLS, _write_schema
from tsov.web_actions import SCORE_WRITING_TOOLS, TOOL_LABELS, summarize_args

SR = 8000


class _ConstSource(SoundSource):
    def __init__(self, value: float) -> None:
        self.value = float(value)

    def render(self, notes, samplerate, n_frames):
        del notes, samplerate
        return np.full((n_frames,), self.value, dtype=np.float32)


def _note(start: float, end: float, pitch: int = 60) -> Note:
    return Note(
        start=start,
        end=end,
        pitch_midi=pitch,
        pitch_hz=261.63,
        velocity=0.8,
    )


def _render_const(score: Score, value: float = 0.4) -> np.ndarray:
    host_tracks = [HostTrack(track=track, source=_ConstSource(value)) for track in score.tracks]
    session = HostSession(score, host_tracks, samplerate=SR)
    return render_buses(session, stereo=False, auto_scale=False)


def _write_midi(
    path: Path,
    *,
    tempo: float = 90.0,
    time_signature: tuple[int, int] = (3, 4),
    name: str = "motif",
    notes: list[tuple[float, float, int, int]] | None = None,
) -> Path:
    import pretty_midi

    path.parent.mkdir(parents=True, exist_ok=True)
    midi = pretty_midi.PrettyMIDI(initial_tempo=tempo, resolution=480)
    midi.time_signature_changes.append(
        pretty_midi.TimeSignature(time_signature[0], time_signature[1], 0.0)
    )
    inst = pretty_midi.Instrument(program=0, name=name)
    for start, end, pitch, velocity in notes or [(0.5, 1.5, 64, 100)]:
        inst.notes.append(pretty_midi.Note(velocity=velocity, pitch=pitch, start=start, end=end))
    midi.instruments.append(inst)
    midi.write(str(path))
    return path


def _project_score(
    path: Path,
    score: Score,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(score.to_dict(), ensure_ascii=False), encoding="utf-8")
    return path


def _load(path: Path) -> Score:
    return Score.from_dict(json.loads(path.read_text(encoding="utf-8")))


def test_bus_mute_roundtrip_and_offline_render_silence():
    score = Score(
        title="mute",
        tempo=120.0,
        tracks=[
            Track(
                name="lead",
                instrument=Instrument(program="piano"),
                notes=[_note(0.0, 0.5)],
                bus="verb",
            )
        ],
        buses=[Bus(name="verb", mute=True)],
        master=Bus(name="master"),
    )
    restored = Score.from_dict(score.to_dict())
    assert restored.buses[0].mute is True
    assert abs(float(_render_const(restored)[SR // 2])) < 1e-9

    commanded, result = (
        EditBatch()
        .add("set_bus_mix", value={"name": "verb", "mute": False})
        .apply(restored)
    )
    assert result.ok and Score.from_dict(commanded.to_dict()).buses[0].mute is False

    restored.buses[0].mute = False
    assert abs(float(_render_const(restored)[SR // 2]) - 0.4) < 1e-6

    restored.master.mute = True
    assert abs(float(_render_const(restored)[SR // 2])) < 1e-9

    old = score.to_dict()
    old["buses"][0].pop("mute")
    old["master"].pop("mute", None)
    assert Score.from_dict(old).buses[0].mute is False
    assert Score.from_dict(old).master.mute is False


def test_import_midi_new_tracks_start_bar_and_adopt_if_empty(tmp_path):
    repo = tmp_path / "repo"
    midi = _write_midi(repo / "motifs" / "hook.mid")
    score_path = _project_score(
        repo / "output" / "demo" / "score.json",
        Score(
            title="demo",
            tempo=120.0,
            time_signature="4/4",
            tracks=[Track(name="melody", instrument=Instrument(program="piano"))],
        ),
    )

    message = tc.tool_import_midi({
        "score_path": str(score_path),
        "output": str(score_path),
        "_repo_root": str(repo),
        "midi_path": "motifs/hook.mid",
        "start_bar": 3,
    })
    loaded = _load(score_path)
    assert "新增轨" in message and "导入 1 音" in message
    assert loaded.tempo == pytest.approx(90.0)
    assert loaded.time_signature == "3/4"
    imported = loaded.tracks[-1]
    assert imported.name == "motif"
    assert imported.notes[0].pitch_midi == 64
    assert imported.notes[0].start == pytest.approx(4.5)
    assert imported.notes[0].end == pytest.approx(5.5)


def test_import_midi_merge_into_and_tempo_policies(tmp_path):
    repo = tmp_path / "repo"
    midi = _write_midi(repo / "motifs" / "hook.mid")
    score_path = _project_score(
        repo / "output" / "merge" / "score.json",
        Score(
            title="merge",
            tempo=100.0,
            tracks=[
                Track(
                    name="lead",
                    instrument=Instrument(program="piano"),
                    notes=[_note(0.0, 0.25, 60)],
                )
            ],
        ),
    )

    tc.tool_import_midi({
        "score_path": str(score_path),
        "output": str(score_path),
        "_repo_root": str(repo),
        "midi_path": "motifs/hook.mid",
        "mode": "merge_into",
        "target_track": 0,
        "tempo_policy": "keep_project",
    })
    loaded = _load(score_path)
    assert len(loaded.tracks) == 1
    assert [note.pitch_midi for note in loaded.tracks[0].notes] == [60, 64]
    assert loaded.tempo == pytest.approx(100.0)
    assert loaded.time_signature == "4/4"

    tc.tool_import_midi({
        "score_path": str(score_path),
        "output": str(score_path),
        "_repo_root": str(repo),
        "midi_path": "motifs/hook.mid",
        "mode": "merge_into",
        "target_track": 0,
        "tempo_policy": "adopt_midi",
    })
    loaded = _load(score_path)
    assert loaded.tempo == pytest.approx(90.0)
    assert loaded.time_signature == "3/4"


def test_import_midi_multi_part_gate_and_part_target(tmp_path):
    repo = tmp_path / "repo"
    midi = _write_midi(repo / "motifs" / "hook.mid")
    parts = [
        Part(id="p1", start=0.0, length=2.0, notes=[_note(0.0, 0.25, 60)]),
        Part(id="p2", start=4.0, length=2.0, notes=[_note(0.0, 0.25, 67)]),
    ]
    score_path = _project_score(
        repo / "output" / "parts" / "score.json",
        Score(
            title="parts",
            tempo=120.0,
            tracks=[Track(name="lead", instrument=Instrument(program="piano"), parts=parts)],
        ),
    )

    with pytest.raises(ValueError, match="多 Part|偏移 Part"):
        tc.tool_import_midi({
            "score_path": str(score_path),
            "output": str(score_path),
            "_repo_root": str(repo),
            "midi_path": "motifs/hook.mid",
            "mode": "merge_into",
            "target_track": 0,
        })

    tc.tool_import_midi({
        "score_path": str(score_path),
        "output": str(score_path),
        "_repo_root": str(repo),
        "midi_path": "motifs/hook.mid",
        "mode": "merge_into",
        "target_track": 0,
        "part": "p1",
    })
    loaded = _load(score_path)
    assert [note.pitch_midi for note in loaded.tracks[0].parts[0].notes] == [60, 64]
    assert [note.pitch_midi for note in loaded.tracks[0].parts[1].notes] == [67]


def test_import_midi_path_extension_and_size_guards(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    score_path = _project_score(
        repo / "output" / "guard" / "score.json",
        Score(title="guard", tracks=[Track(name="melody")]),
    )
    outside = _write_midi(tmp_path / "outside.mid")
    with pytest.raises(ValueError, match="越出仓库"):
        tc.tool_import_midi({
            "score_path": str(score_path),
            "output": str(score_path),
            "_repo_root": str(repo),
            "midi_path": str(outside),
        })

    not_midi = repo / "motifs" / "hook.txt"
    not_midi.parent.mkdir(parents=True)
    not_midi.write_text("not midi", encoding="utf-8")
    with pytest.raises(ValueError, match="扩展名"):
        tc.tool_import_midi({
            "score_path": str(score_path),
            "output": str(score_path),
            "_repo_root": str(repo),
            "midi_path": "motifs/hook.txt",
        })

    midi = _write_midi(repo / "motifs" / "hook.mid")
    from tsov.host import project as project_mod

    monkeypatch.setattr(project_mod, "MIDI_MAX_BYTES", 8)
    assert midi.stat().st_size > 8
    with pytest.raises(ValueError, match="过大"):
        tc.tool_import_midi({
            "score_path": str(score_path),
            "output": str(score_path),
            "_repo_root": str(repo),
            "midi_path": "motifs/hook.mid",
        })


def test_slice3_surface_registration_and_summaries():
    registry = build_default_registry()
    names = {spec.name for spec in registry.specs()}
    assert {"set_automation", "manage_routing", "import_midi"} <= names
    assert {"set_automation", "manage_routing", "import_midi"} <= set(TOOL_LABELS)
    assert {"set_automation", "manage_routing", "import_midi"} <= SCORE_WRITING_TOOLS
    assert {"set_automation", "manage_routing", "import_midi"} <= set(WRITE_REGISTRY_TOOLS)

    schema = _write_schema(registry.get("import_midi"))
    props = schema["properties"]
    assert "score_path" not in props and "output" not in props
    assert "midi_path" in props and props["midi_path"]["type"] == "string"
    assert schema["required"] == ["project", "midi_path"]

    assert "cc11" in summarize_args(
        "set_automation",
        {"track": 1, "param": "cc11", "bar_points": [{"bar": 1, "value": 0.5}]},
    )
    assert "add_bus" in summarize_args("manage_routing", {"action": "add_bus", "name": "verb"})
    summary = summarize_args(
        "import_midi",
        {"midi_path": "motifs/hook.mid", "mode": "merge_into", "target_track": 2, "start_bar": 3},
    )
    assert "hook.mid" in summary and "轨 2" in summary and "自 3 小节" in summary


def test_import_midi_multitrack_new_tracks_keeps_distinct_tracks(tmp_path):
    import pretty_midi

    repo = tmp_path / "repo"
    midi_path = repo / "motifs" / "duo.mid"
    midi_path.parent.mkdir(parents=True, exist_ok=True)
    pm = pretty_midi.PrettyMIDI(initial_tempo=120.0)
    inst1 = pretty_midi.Instrument(program=0, name="lead")
    inst1.notes.append(pretty_midi.Note(velocity=100, pitch=64, start=0.0, end=0.5))
    inst2 = pretty_midi.Instrument(program=33, name="bass")
    inst2.notes.append(pretty_midi.Note(velocity=90, pitch=40, start=0.0, end=1.0))
    pm.instruments.extend([inst1, inst2])
    pm.write(str(midi_path))

    score_path = _project_score(
        repo / "output" / "duo" / "score.json",
        Score(
            title="duo",
            tempo=120.0,
            time_signature="4/4",
            tracks=[Track(name="init", instrument=Instrument(program="piano"))],
        ),
    )
    tc.tool_import_midi({
        "score_path": str(score_path),
        "output": str(score_path),
        "_repo_root": str(repo),
        "midi_path": "motifs/duo.mid",
        "mode": "new_tracks",
    })
    loaded = _load(score_path)
    assert [t.name for t in loaded.tracks] == ["init", "lead", "bass"]
    assert [n.pitch_midi for n in loaded.tracks[1].notes] == [64]
    assert [n.pitch_midi for n in loaded.tracks[2].notes] == [40]
    assert loaded.tracks[2].instrument.program == "bass"
