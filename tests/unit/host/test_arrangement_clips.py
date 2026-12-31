"""Mixed arrangement actions use the same EditBatch for the browser and agent."""
import numpy as np
import soundfile as sf

from tsov.core.notes import Note
from tsov.core.score import Part, Score, Track
from tsov.host.command import EditBatch
from tsov.host.project import Project


def fixture_score():
    return Score(tracks=[
        Track(name="Keys", parts=[Part("p", 1, 2, [Note(0, 1.75, 60, 261.63)])]),
        Track(name="Audio", kind="audio", audio={"clips": [
            dict(clip_id="a", file="audio/a.wav", start=1, src_len=1, fade_in=.1),
            dict(clip_id="b", file="audio/b.wav", start=2.5, src_len=1, fade_out=.1),
        ]}),
    ])


def test_mixed_rejection_rolls_back_both_orders():
    score = fixture_score()
    for commands in [
        [("delete_part", 0, {"part": "p"}), ("split_audio_clip", 1, {"clip_id": "bad", "at": 1.5})],
        [("set_audio_clips", 1, {"clips": []}), ("delete_part", 0, {"part": "bad"})],
    ]:
        batch = EditBatch()
        for op, track, value in commands:
            batch.add(op, track, value=value)
        new, result = batch.apply(score)
        assert result.applied == 0 and result.errors
        assert new.to_dict() == score.to_dict()


def test_mixed_cut_and_paste_single_history_step(tmp_path):
    project = Project.create("mix", fixture_score(), parent=tmp_path)
    start = project.score.to_dict()
    version = f"{project._disk_mtime}:{project._rev}"
    cut = EditBatch("cut").add("delete_part", 0, value={"part": "p"}).add(
        "set_audio_clips", 1, value={"clips": []})
    assert project.apply_batch(cut, expected_version=version)["applied"] == 2
    assert not project.score.tracks[1].audio_clips()
    assert project.apply_batch(cut, expected_version=version)["applied"] == 0
    assert project.undo()
    assert project.score.to_dict() == start
    assert project.redo()
    assert not project.score.tracks[0].parts
    paste = EditBatch("paste").add("add_part", 0, value={"part": {
        **start["tracks"][0]["parts"][0], "start": 3, "length": 1, "preserve_length": True}})
    for item in start["tracks"][1]["audio"]["clips"]:
        paste.add("add_audio_clip", 1, value={**item, "start": item["start"] + 2})
    assert project.apply_batch(paste, source="agent")["applied"] == 3
    p = project.score.tracks[0].parts[0]
    assert p.length == 1 and p.notes[0].end == 1.75
    assert [c["start"] for c in project.score.tracks[1].audio_clips()] == [3, 4.5]


def test_split_glue_source_roundtrip():
    score = fixture_score()
    track = score.tracks[1]
    track.audio = {"clips": [dict(clip_id="a", file="audio/a.wav", start=1, src_offset=.5,
                                    src_len=2, stretch=1.5, fade_in=.1, fade_out=.25)]}
    split, result = EditBatch().add("split_audio_clip", 1, value={"clip_id":"a", "at":2.5}).apply(score)
    assert result.ok
    ids = [c["clip_id"] for c in split.tracks[1].audio_clips()]
    glued, result = EditBatch().add("merge_audio_clips", 1, value={"clip_ids":ids[::-1]}).apply(split)
    assert result.ok and glued.tracks[1].audio_clips() == track.audio_clips()


def test_audio_glue_preserves_originals_gap_fades_and_rolls_back(tmp_path):
    project = Project.create("glue", fixture_score(), parent=tmp_path)
    audio = project.root / "audio"
    audio.mkdir(exist_ok=True)
    for name, amplitude in [("a", .25), ("b", -.5)]:
        sf.write(audio / f"{name}.wav", np.full((8000, 2), amplitude), 8000)
    files = {p: p.read_bytes() for p in audio.glob("*.wav")}
    def glue():
        return EditBatch("glue").add("merge_audio_clips", 1, value={"clip_ids":["a", "b"]})
    failed = glue().add("delete_part", 0, value={"part":"missing"})
    assert project.apply_batch(failed)["applied"] == 0
    assert set(audio.glob("*.wav")) == set(files)
    assert project.apply_batch(glue(), source="agent")["ok"]
    merged, = project.score.tracks[1].audio_clips()
    assert merged["start"] == 1 and merged["src_offset"] == merged["fade_in"] == 0
    x, sr = sf.read(project.root / merged["file"])
    assert sr == 8000 and x.shape == (20000, 2)
    assert x[0, 0] == x[-1, 0] == 0
    assert x[4000, 0] == .25 and x[16000, 0] == -.5 and not x[8000:12000].any()
    assert all(path.read_bytes() == data for path, data in files.items())
    assert project.undo() and len(project.score.tracks[1].audio_clips()) == 2
    assert project.redo() and (project.root / merged["file"]).exists()
