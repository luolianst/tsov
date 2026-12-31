"""P80 Part 手势必须落到共享命令层，并暴露可复核选区。"""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
JS = ROOT / "tsov" / "web" / "static" / "js"


def test_part_gestures_submit_create_split_merge_copy_and_move_commands():
    source = (JS / "editor" / "parts_edit.js").read_text(encoding="utf-8")
    assert "op: 'add_part'" in source
    assert "op: 'split_part'" in source
    assert "op: 'merge_parts'" in source
    assert "op: 'copy_part'" in source
    assert "op: 'move_part_to_track'" in source
    assert "op: 'resize_part'" in source
    assert "api.postBatch" in source


def test_part_selection_has_stable_ids_and_project_version_for_agent_reads():
    source = (JS / "editor" / "parts_edit.js").read_text(encoding="utf-8")
    state = (JS / "state.js").read_text(encoding="utf-8")
    assert "content_version: partHash" in source
    assert "project_revision:" in source
    assert "project_version:" in source
    assert "part_selection:" in state
    assert "partSelection:" in state


def test_full_score_double_click_draws_parts_and_opens_existing_part():
    lanes = (JS / "editor" / "lanes.js").read_text(encoding="utf-8")
    main = (JS / "main.js").read_text(encoding="utf-8")
    assert "beginPartCreate(ti, e, draw" in lanes
    assert "onEnter(ti, hit.part.id)" in lanes
    assert "selectPart(ti, partId)" in main
    assert "wasPartCreateGesture(ti, e)" in lanes


def test_part_and_track_shortcuts_use_command_layer():
    main = (JS / "main.js").read_text(encoding="utf-8")
    timeline = (JS / "timeline.js").read_text(encoding="utf-8")
    assert "duplicateSelectedParts(false)" in main
    assert "op: 'duplicate_track'" in timeline
    lanes = (JS / "editor" / "lanes.js").read_text(encoding="utf-8")
    clips = (JS / "editor" / "clip_tools.js").read_text(encoding="utf-8")
    assert "clips.context(e, ti, hit)" in lanes
    assert "duplicateSelectedParts(true)" in clips
    assert "clipTools.register(reg)" in main
    assert "api.postBatch(name, t(label), commands, null, store.projectVersion)" in clips
    for op in ("split_part", "split_audio_clip", "merge_parts", "merge_audio_clips",
               "add_part", "add_audio_clip", "delete_part", "set_audio_clips"):
        assert f"op: '{op}'" in clips
    assert "openPartMenu(" in (JS / "editor" / "roll.js").read_text(encoding="utf-8")
