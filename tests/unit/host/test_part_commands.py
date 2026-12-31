"""S3.2：Part 命令族（add/move/copy/resize/delete/cross-track）。"""

from __future__ import annotations

import uuid
from pathlib import Path

from tsov.core.notes import Note
from tsov.core.score import Instrument, Part, Score, Track
from tsov.host import EditBatch, Project

from unit._cleanup import rmtree_force


def _note(start, end, pitch=60):
    return Note(start=start, end=end, pitch_midi=pitch, pitch_hz=440.0)


def _track(parts=None, notes=None, name="melody"):
    return Track(name=name, instrument=Instrument(program="piano"),
                 notes=notes or [], parts=parts)


def _score(track=None):
    return Score(title="t", tempo=120.0, tracks=[track or _track(parts=[])])


def _batch(score, op, *, track=0, index=None, value):
    batch = EditBatch(label=op).add(op, track=track, index=index, value=value)
    return batch.apply(score)


def test_add_part_local_notes_and_flat_view():
    score = _score()
    new, res = _batch(score, "add_part", value={
        "part": {"id": "pA", "start": 2.0, "length": 1.0,
                 "notes": [{"start": 0.0, "end": 0.5, "pitch_midi": 60},
                           {"start": 0.5, "end": 1.0, "pitch_midi": 62}]},
    })
    assert res.ok, res.errors
    track = new.tracks[0]
    assert [p.id for p in track.parts] == ["pA"]
    assert [n.start for n in track.notes] == [2.0, 2.5]
    assert track.parts[0].notes[0].start == 0.0


def test_move_part_shifts_flat_notes():
    score = _score(_track(parts=[Part(id="pA", start=1.0, length=1.0,
                                     notes=[_note(0.0, 0.5)])]))
    new, res = _batch(score, "move_part", value={"part": "pA", "start": 3.0})
    assert res.ok, res.errors
    track = new.tracks[0]
    assert track.parts[0].start == 3.0
    assert track.notes[0].start == 3.0


def test_copy_part_creates_independent_notes():
    score = _score(_track(parts=[Part(id="pA", start=1.0, length=1.0,
                                     notes=[_note(0.0, 0.5)])]))
    new, res = _batch(score, "copy_part", value={"part": "pA", "start": 4.0})
    assert res.ok, res.errors
    track = new.tracks[0]
    assert len(track.parts) == 2
    assert {p.start for p in track.parts} == {1.0, 4.0}
    assert len(track.notes) == 2
    # 改副本不得影响源 Part
    track.parts[1].notes[0].pitch_midi = 72
    assert track.parts[0].notes[0].pitch_midi == 60


def test_resize_part_loop_extension_and_crop():
    score = _score(_track(parts=[Part(id="pA", start=0.0, length=1.0,
                                     notes=[_note(0.0, 0.5)])]))
    new, res = _batch(score, "resize_part", value={"part": "pA", "length": 2.5})
    assert res.ok, res.errors
    track = new.tracks[0]
    assert [(round(n.start, 3), round(n.end, 3)) for n in track.notes] == [
        (0.0, 0.5), (0.5, 1.0), (1.0, 1.5), (1.5, 2.0), (2.0, 2.5),
    ]
    assert track.parts[0].length == 2.5
    # 再裁剪回 0.3
    cropped, res2 = _batch(new, "resize_part", value={"part": "pA", "length": 0.3})
    assert res2.ok, res2.errors
    assert len(cropped.tracks[0].notes) == 1
    assert cropped.tracks[0].notes[0].end == 0.3


def test_resize_part_crop_extension_preserves_length():
    """关闭音符循环时右拉延伸：只加长 Part，不复制音符（回弹回归）。"""
    score = _score(_track(parts=[Part(id="pA", start=0.0, length=1.0,
                                     notes=[_note(0.0, 0.5)])]))
    new, res = _batch(score, "resize_part",
                      value={"part": "pA", "length": 3.0, "mode": "crop"})
    assert res.ok, res.errors
    track = new.tracks[0]
    assert track.parts[0].length == 3.0
    assert len(track.parts[0].notes) == 1
    assert [(round(n.start, 3), round(n.end, 3)) for n in track.notes] == [(0.0, 0.5)]


def test_resize_part_left_crop_shifts_notes():
    score = _score(_track(parts=[Part(id="pA", start=1.0, length=2.0,
                                     notes=[_note(0.0, 0.5), _note(1.0, 1.5)])]))
    new, res = _batch(score, "resize_part",
                      value={"part": "pA", "start": 1.4, "length": 1.6})
    assert res.ok, res.errors
    track = new.tracks[0]
    assert track.parts[0].start == 1.4
    assert [(round(n.start, 3), round(n.end, 3)) for n in track.notes] == [
        (1.4, 1.5),  # 原 1.0–1.5 被左边界裁到 1.4–1.5
        (2.0, 2.5),  # 原 2.0–2.5 保持
    ]


def test_delete_part_clears_flat_notes():
    score = _score(_track(parts=[Part(id="pA", start=0.0, length=1.0,
                                     notes=[_note(0.0, 0.5)])]))
    new, res = _batch(score, "delete_part", value={"part": "pA"})
    assert res.ok, res.errors
    assert new.tracks[0].parts == []
    assert new.tracks[0].notes == []


def test_set_notes_part_aware_is_local():
    score = _score(_track(parts=[Part(id="pA", start=2.0, length=1.0,
                                     notes=[_note(0.0, 0.5)])]))
    new, res = _batch(score, "set_notes", value={
        "part": "pA", "notes": [{"start": 0.0, "end": 0.25, "pitch_midi": 67}]})
    assert res.ok, res.errors
    track = new.tracks[0]
    assert track.parts[0].notes[0].start == 0.0
    assert track.notes[0].start == 2.0
    assert track.notes[0].pitch_midi == 67


def test_move_part_to_another_track():
    source = _track(parts=[Part(id="pA", start=1.0, length=1.0,
                                notes=[_note(0.0, 0.5)])], name="src")
    target = _track(parts=[], name="dst")
    score = Score(title="t", tracks=[source, target])
    new, res = _batch(score, "move_part_to_track", track=0,
                      value={"part": "pA", "target_track": 1, "start": 2.0})
    assert res.ok, res.errors
    assert new.tracks[0].parts == [] and new.tracks[0].notes == []
    assert len(new.tracks[1].parts) == 1
    assert new.tracks[1].parts[0].start == 2.0
    assert new.tracks[1].notes[0].start == 2.0


def test_copy_part_to_target_and_linked_note_edits_roundtrip():
    source = _track(parts=[Part(id="pA", start=1.0, length=1.0,
                                notes=[_note(0.1, 0.5, 60)])], name="src")
    target = _track(parts=[], name="dst")
    score = Score(title="t", tracks=[source, target])
    copied, result = _batch(score, "copy_part", value={
        "part": "pA", "target_track": 1, "start": 3.0, "linked": True,
    })
    assert result.ok, result.errors
    assert copied.tracks[0].parts[0].start == 1.0
    assert copied.tracks[1].parts[0].start == 3.0
    assert copied.meta["part_link_groups"]

    reopened = Score.from_dict(copied.to_dict())
    edited, edit_result = _batch(reopened, "set_pitch", track=0, value=72, index=0)
    assert edit_result.ok, edit_result.errors
    assert edited.tracks[0].parts[0].notes[0].pitch_midi == 72
    assert edited.tracks[1].parts[0].notes[0].pitch_midi == 72
    assert edited.tracks[1].notes[0].pitch_midi == 72


def test_linked_note_edit_rejects_frozen_or_missing_member_atomically():
    source = _track(parts=[Part(id="pA", start=1.0, length=1.0,
                                notes=[_note(0.1, 0.5, 60)])], name="src")
    target = _track(parts=[Part(id="pB", start=2.0, length=1.0,
                                notes=[_note(0.1, 0.5, 60)])], name="dst")
    target.freeze = {"asset_id": "frozen"}
    score = Score(title="t", tracks=[source, target], meta={
        "part_link_groups": {"g-test": [{"track": 0, "part_id": "pA"},
                                         {"track": 1, "part_id": "pB"}]},
    })
    rejected, result = _batch(score, "set_pitch", track=0, value=72, index=0)
    assert not result.ok and any("已冻结" in error for error in result.errors)
    assert rejected.tracks[0].parts[0].notes[0].pitch_midi == 60

    target.freeze = None
    broken = Score.from_dict(score.to_dict())
    broken.tracks[1].parts.clear()
    rejected2, result2 = _batch(broken, "set_pitch", track=0, value=72, index=0)
    assert not result2.ok and any("关联失效" in error for error in result2.errors)
    assert rejected2.tracks[0].parts[0].notes[0].pitch_midi == 60


def test_part_link_indices_follow_track_insert_move_and_remove():
    source = _track(parts=[Part(id="pA", start=0.0, length=1.0,
                                notes=[_note(0.1, 0.5, 60)])], name="src")
    middle = _track(parts=[], name="middle")
    target = _track(parts=[Part(id="pB", start=2.0, length=1.0,
                                notes=[_note(0.1, 0.5, 60)])], name="dst")
    score = Score(title="t", tracks=[source, middle, target], meta={
        "part_link_groups": {"g-test": [{"track": 0, "part_id": "pA"},
                                         {"track": 2, "part_id": "pB"}]},
    })
    inserted, add_result = _batch(score, "add_track", value={"name": "new", "at": 0})
    assert add_result.ok, add_result.errors
    assert inserted.meta["part_link_groups"]["g-test"] == [
        {"track": 1, "part_id": "pA"}, {"track": 3, "part_id": "pB"}]
    moved, move_result = _batch(inserted, "move_track", track=3, value={"to": 0})
    assert move_result.ok, move_result.errors
    assert moved.meta["part_link_groups"]["g-test"] == [
        {"track": 2, "part_id": "pA"}, {"track": 0, "part_id": "pB"}]
    removed, remove_result = _batch(moved, "remove_track", track=0, value={})
    assert remove_result.ok, remove_result.errors
    assert "part_link_groups" not in removed.meta


def test_duplicate_track_keeps_existing_link_group_on_original_parts_only():
    source = _track(parts=[Part(id="pA", start=0.0, length=1.0,
                                notes=[_note(0.1, 0.5, 60)])], name="src")
    target = _track(parts=[Part(id="pB", start=2.0, length=1.0,
                                notes=[_note(0.1, 0.5, 60)])], name="dst")
    score = Score(title="t", tracks=[source, target], meta={
        "part_link_groups": {"g-test": [{"track": 0, "part_id": "pA"},
                                         {"track": 1, "part_id": "pB"}]},
    })
    copied, copy_result = _batch(score, "duplicate_track", track=0, value={})
    assert copy_result.ok, copy_result.errors
    group = copied.meta["part_link_groups"]["g-test"]
    assert group == [{"track": 0, "part_id": "pA"}, {"track": 2, "part_id": "pB"}]
    clone_id = copied.tracks[1].parts[0].id
    assert clone_id not in {member["part_id"] for member in group}

    changed_clone, edit_result = _batch(copied, "set_pitch", track=1, index=0, value=72)
    assert edit_result.ok, edit_result.errors
    assert changed_clone.tracks[0].parts[0].notes[0].pitch_midi == 60
    assert changed_clone.tracks[1].parts[0].notes[0].pitch_midi == 72
    assert changed_clone.tracks[2].parts[0].notes[0].pitch_midi == 60


def test_part_scoped_add_note_uses_selected_overlapping_empty_part():
    score = _score(_track(parts=[
        Part(id="pA", start=0.0, length=3.0, notes=[]),
        Part(id="pB", start=1.0, length=2.0, notes=[]),
    ]))
    new, result = _batch(score, "add", value={
        "part": "pA", "pitch_midi": 64, "start": 1.25, "end": 1.5,
    })
    assert result.ok, result.errors
    assert [(n.start, n.end, n.pitch_midi) for n in new.tracks[0].parts[0].notes] == [(1.25, 1.5, 64)]
    assert new.tracks[0].parts[1].notes == []
    assert len(new.tracks[0].notes) == 1


def test_split_and_merge_parts_preserve_crossing_notes():
    score = _score(_track(parts=[Part(id="pA", start=1.0, length=2.0, notes=[
        _note(0.2, 0.8, 60), _note(0.8, 1.5, 62), _note(1.4, 1.8, 64),
    ])]))
    split, split_result = _batch(score, "split_part", value={"part": "pA", "at": 2.0})
    assert split_result.ok, split_result.errors
    assert len(split.tracks[0].parts) == 2
    left, right = split.tracks[0].parts
    assert (left.start, left.length) == (1.0, 1.0)
    assert (right.start, right.length) == (2.0, 1.0)
    assert [(n.start, n.end, n.pitch_midi) for n in left.notes] == [
        (0.2, 0.8, 60), (0.8, 1.5, 62)]
    assert [(n.start, n.end, n.pitch_midi) for n in right.notes] == [
        (0.4, 0.8, 64)]

    merged, merge_result = _batch(split, "merge_parts", value={
        "parts": [left.id, right.id], "keep_part": left.id,
    })
    assert merge_result.ok, merge_result.errors
    assert len(merged.tracks[0].parts) == 1
    part = merged.tracks[0].parts[0]
    assert (part.start, part.length) == (1.0, 2.0)
    assert [(n.start, n.end, n.pitch_midi) for n in part.notes] == [
        (0.2, 0.8, 60), (0.8, 1.5, 62), (1.4, 1.8, 64)]


def test_merge_parts_keeps_independent_adjacent_same_pitch_notes():
    score = _score(_track(parts=[
        Part(id="pA", start=0.0, length=1.0, notes=[_note(0.0, 0.5, 60)]),
        Part(id="pB", start=1.0, length=1.0, notes=[_note(0.0, 0.5, 60)]),
    ]))
    merged, result = _batch(score, "merge_parts", value={"parts": ["pA", "pB"]})
    assert result.ok, result.errors
    notes = merged.tracks[0].parts[0].notes
    assert [(n.start, n.end, n.pitch_midi) for n in notes] == [
        (0.0, 0.5, 60), (1.0, 1.5, 60)]


def test_duplicate_track_clones_parts_and_instrument_without_shared_mutation():
    source = _track(parts=[Part(id="pA", start=1.0, length=1.0,
                                notes=[_note(0.1, 0.5, 60)])], name="src")
    source.instrument.program = "vst3:plugin"
    source.instrument.preset = {"kind": "state", "path": "state/source.state"}
    source.instrument.params = {"cutoff": 0.4}
    score = Score(title="t", tracks=[source])
    cloned, result = _batch(score, "duplicate_track", value={})
    assert result.ok, result.errors
    assert len(cloned.tracks) == 2
    duplicate = cloned.tracks[1]
    assert duplicate.parts[0].id != source.parts[0].id
    assert duplicate.parts[0].start == source.parts[0].start
    assert duplicate.instrument.program == source.instrument.program
    assert duplicate.instrument.preset == source.instrument.preset
    assert duplicate.instrument.params == source.instrument.params
    duplicate.instrument.params["cutoff"] = 0.9
    duplicate.parts[0].notes[0].pitch_midi = 70
    assert cloned.tracks[0].instrument.params["cutoff"] == 0.4
    assert cloned.tracks[0].parts[0].notes[0].pitch_midi == 60


def test_grouped_part_move_rejects_all_on_invalid_destination():
    score = _score(_track(parts=[Part(id="a", start=1, length=1, notes=[]),
                                 Part(id="b", start=3, length=1, notes=[])]))
    original = score.to_dict()
    result, receipt = (EditBatch("move group")
                       .add("move_part", track=0, value={"part": "a", "start": 2})
                       .add("move_part", track=0, value={"part": "b", "start": -1})
                       .apply(score))
    assert not receipt.ok and receipt.applied == 0
    assert result.to_dict() == score.to_dict() == original


def test_part_ops_undo_redo_roundtrip(tmp_path):
    root = Path(tmp_path) / f"partcmd-{uuid.uuid4().hex[:8]}"
    try:
        p = Project.create("p", _score(_track(parts=[Part(id="pA", start=0.0, length=1.0,
                                                         notes=[_note(0.0, 0.5)])])), parent=root)
        out = p.apply_batch(EditBatch(label="add").add(
            "add_part", value={"part": {"id": "pB", "start": 2.0, "length": 1.0,
                                        "notes": [{"start": 0.0, "end": 0.5, "pitch_midi": 64}]}}))
        assert out["ok"] and len(p.score.tracks[0].parts) == 2
        assert p.undo()
        assert [part.id for part in p.score.tracks[0].parts] == ["pA"]
        assert p.redo()
        assert [part.id for part in p.score.tracks[0].parts] == ["pA", "pB"]
    finally:
        rmtree_force(root)


def test_part_flat_notes_drive_midi_export(tmp_path):
    import pretty_midi
    from tsov.midi.export import score_to_midi

    score = _score(_track(parts=[Part(id="pA", start=2.0, length=1.0,
                                     notes=[_note(0.0, 0.5, 67)])]))
    out = tmp_path / "part.mid"
    score_to_midi(score, str(out))
    midi = pretty_midi.PrettyMIDI(str(out))
    notes = [n for inst in midi.instruments for n in inst.notes]
    assert len(notes) == 1
    assert notes[0].pitch == 67
    assert abs(notes[0].start - 2.0) < 1e-6
    assert abs(notes[0].end - 2.5) < 1e-6


def test_resize_part_trim_in_keeps_notes_near_right_edge():
    """P86i：左缘右拖（trim-in）不能吃掉右端音符。

    旧实现先按 new_length 裁、再按 delta 平移：左缘右移 delta 时 new_length 短了 delta，
    右端 delta 内的音符先被裁掉，随后才平移 → 画面上「最右侧音符整片消失」。
    """
    score = _score(_track(parts=[], notes=[]))
    new, res = _batch(score, "add_part", value={
        "part": {"id": "pA", "start": 0.0, "length": 10.0,
                 "notes": [{"start": 0.0, "end": 0.5, "pitch_midi": 60},
                           {"start": 9.4, "end": 9.9, "pitch_midi": 62},
                           {"start": 9.6, "end": 10.0, "pitch_midi": 64}]},
    })
    assert res.ok, res.errors

    trimmed, res2 = _batch(new, "resize_part", value={
        "part": "pA", "start": 2.0, "length": 8.0, "mode": "crop"})
    assert res2.ok, res2.errors
    part = trimmed.tracks[0].parts[0]
    assert part.start == 2.0 and part.length == 8.0
    got = [(round(n.start, 3), round(n.end, 3), n.pitch_midi) for n in part.notes]
    assert (7.4, 7.9, 62) in got, f"右端音符被误删：{got}"
    assert (7.6, 8.0, 64) in got, f"末尾贴边音符被误删：{got}"
    assert all(p != 60 for _, _, p in got), f"落在新起点之前的音符应被裁掉：{got}"
    # 展开视图（绝对时间）跟着走
    flat = [(round(n.start, 3), n.pitch_midi) for n in trimmed.tracks[0].notes]
    assert (9.4, 62) in flat and (9.6, 64) in flat


def test_note_ops_on_nonzero_start_part_persist_roundtrip():
    """左缘裁剪使 part.start != 0 后，手绘 add/set_time/set_pitch/split/remove 必须回写 Part。"""
    score = _score(_track(parts=[Part(
        id="pA",
        start=0.714286,
        length=4.0,
        notes=[_note(0.2, 0.5, 64), _note(1.0, 1.4, 67)],
    )]))
    loaded = Score.from_dict(score.to_dict())

    # 1. 在 Part 区间内手绘添加新音符（绝对时间 1.25..1.429）
    s1, r1 = EditBatch(label="add").add(
        "add", track=0, value={"pitch_midi": 64, "start": 1.25, "end": 1.429}
    ).apply(loaded)
    assert r1.ok, r1.errors
    reloaded = Score.from_dict(s1.to_dict())
    tr = reloaded.tracks[0]
    assert len(tr.notes) == 3
    assert len(tr.parts[0].notes) == 3
    assert any(
        abs(n.start - 1.25) < 1e-5 and abs(n.end - 1.429) < 1e-5 and n.pitch_midi == 64
        for n in tr.notes
    )

    # 2. 移动/改音高（index=2）与切分（index=0）并再次重载
    s2, r2 = (
        EditBatch(label="edit")
        .add("set_time", track=0, index=2, value={"start": 1.5, "end": 1.75})
        .add("set_pitch", track=0, index=2, value=69)
        .add("split_note", track=0, index=0, value={"at": 1.05})
        .apply(reloaded)
    )
    assert r2.ok, r2.errors
    reloaded2 = Score.from_dict(s2.to_dict())
    tr2 = reloaded2.tracks[0]
    assert len(tr2.notes) == 4
    assert len(tr2.parts[0].notes) == 4
    assert any(abs(n.start - 1.5) < 1e-5 and n.pitch_midi == 69 for n in tr2.notes)

    # 3. 若在 part.start 之前手绘音符，Part 左缘自动扩展且既有音符绝对时间不变
    s3, r3 = EditBatch(label="add-before").add(
        "add", track=0, value={"pitch_midi": 60, "start": 0.25, "end": 0.5}
    ).apply(reloaded2)
    assert r3.ok, r3.errors
    reloaded3 = Score.from_dict(s3.to_dict())
    tr3 = reloaded3.tracks[0]
    assert abs(tr3.parts[0].start - 0.25) < 1e-5
    assert len(tr3.notes) == 5
    assert any(abs(n.start - 1.5) < 1e-5 and n.pitch_midi == 69 for n in tr3.notes)


def test_note_ops_on_multi_part_track_update_owning_parts():
    """多 Part 轨道上单音符编辑与手绘 add 应落入对应归属 Part，不串改其它 Part。"""
    score = _score(_track(parts=[
        Part(id="pA", start=0.0, length=2.0, notes=[_note(0.2, 0.6, 60)]),
        Part(id="pB", start=4.0, length=2.0, notes=[_note(0.5, 1.0, 67)]),
    ]))
    loaded = Score.from_dict(score.to_dict())

    # 改 pB 内音符（flat index=1）+ 在 pB 区间内手绘音符（4.2..4.4）+ 在 pA 内手绘（1.0..1.2）
    out, res = (
        EditBatch(label="multi")
        .add("set_pitch", track=0, index=1, value=72)
        .add("add", track=0, value={"pitch_midi": 69, "start": 4.2, "end": 4.4})
        .add("add", track=0, value={"pitch_midi": 62, "start": 1.0, "end": 1.2})
        .apply(loaded)
    )
    assert res.ok, res.errors
    reloaded = Score.from_dict(out.to_dict())
    p_a, p_b = reloaded.tracks[0].parts
    assert [(round(n.start, 3), n.pitch_midi) for n in p_a.notes] == [(0.2, 60), (1.0, 62)]
    assert [(round(n.start, 3), n.pitch_midi) for n in p_b.notes] == [(0.5, 72), (0.2, 69)]

def test_stretch_edges_roundtrip(tmp_path):
    part = Part(id="p", start=8, length=4, notes=[_note(.5, 1.75), _note(1.9, 3)])
    project = Project.create("stretch", _score(_track([part])), parent=tmp_path)
    import pretty_midi
    from tsov.midi.export import score_to_midi

    for start, length, bounds in [(8, 6, (.75, 2.625)), (10, 2, (.25, .875))]:
        batch = EditBatch("stretch").add("resize_part", 0, value=dict(
            part="p", mode="stretch", start=start, length=length))
        result = project.apply_batch(batch, source="agent")
        assert result["applied"] == 1, result
        saved = Project.open(project.root).score.tracks[0]
        n = saved.parts[0].notes[0]
        assert (n.start, n.end) == bounds and n.pitch_midi == 60
        assert saved.notes[0].start == start + bounds[0]
        assert saved.notes[1].end == start + 3 * length / 4
        midi = tmp_path / "stretch.mid"
        score_to_midi(project.score, str(midi))
        note = pretty_midi.PrettyMIDI(str(midi)).instruments[0].notes[0]
        assert abs(note.start - start - bounds[0]) < .003
        assert abs(note.end - start - bounds[1]) < .003
        assert project.undo() and project.score.tracks[0].parts[0].length == 4
        assert project.redo() and project.score.tracks[0].parts[0].length == length
        assert project.undo()


def test_stretch_linked_frozen_and_invalid():
    a = Part(id="a", start=8, length=4, notes=[_note(.5, 1.75)])
    b = Part(id="b", start=12, length=4, notes=[_note(.5, 1.75)])
    score = _score(_track([a]))
    score.tracks.append(_track([b]))
    score.meta["part_link_groups"] = {"group": [{"track": 0, "part_id": "a"}, {"track": 1, "part_id": "b"}]}
    def stretch(length):
        return _batch(score, "resize_part", value=dict(part="a", mode="stretch", length=length))
    new, result = stretch(6)
    assert result.ok, result.errors
    assert new.tracks[1].notes[0].start == 12.75
    assert new.tracks[1].parts[0].length == 4
    for length in (0, -1, float("inf"), float("nan"), 1e-10):
        assert not stretch(length)[1].ok
    score.tracks[1].freeze = {"asset": "test"}
    rejected, result = stretch(6)
    assert not result.ok and rejected.tracks[0].parts[0].length == 4
