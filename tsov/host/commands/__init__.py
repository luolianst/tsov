"""宿主命令层按域拆分实现包（对外统一经 tsov.host.command 暴露）。"""

from ._types import (
    BatchResult,
    EditCommand,
    _FROZEN_ALLOWED_OPS,
    _frozen_track_guard,
    _frozen_track_names,
)
from .audio_clips import (
    _apply_add_audio_clip,
    _apply_add_audio_track,
    _apply_move_audio_clip_to_track,
    _apply_set_audio_clips,
    _apply_set_audio_track,
    _apply_split_audio_clip,
    _apply_merge_audio_clips,
    _audio_default_name,
    _audio_track_path_guard,
    _validate_clip,
)
from .mix_fx import (
    _AUTOMATION_DOMAINS,
    _AUTOMATION_NAMES,
    _AUTOMATION_PARAMS,
    _apply_add_effect,
    _apply_remove_effect,
    _apply_scale_time,
    _apply_set_automation,
    _apply_set_effect_params,
    _apply_set_tempo,
    _apply_set_tempo_remap,
    _apply_set_track_mix,
    _effect_target_list,
    _scale_automation,
    scale_score_times,
)
from .notes_parts import (
    _apply_note_op,
    _apply_part_op,
    _apply_set_notes,
    _crop_notes,
    _loop_notes,
    _new_part_id,
    _parse_note_indices,
    _parse_notes,
    _part_ref,
    _sync_parts,
)
from .plugins import (
    _PRESET_KINDS,
    _apply_freeze_track,
    _apply_load_instrument_preset,
    _apply_mount_source,
    _apply_open_effect_editor,
    _apply_open_instrument_editor,
    _apply_save_instrument_state,
    _apply_set_effect_state,
    _apply_set_instrument,
    _apply_set_instrument_param,
    _apply_unfreeze_track,
    _vst3_plugin_path,
)
from .tracks import (
    _BOOKMARK_KINDS,
    _apply_add_bookmark,
    _apply_add_bus,
    _apply_add_lane,
    _apply_add_track,
    _apply_duplicate_track,
    _apply_move_folder,
    _apply_move_track,
    _apply_remove_bookmark,
    _apply_remove_bus,
    _apply_remove_lane,
    _apply_remove_track,
    _apply_rename_track,
    _apply_set_bookmark,
    _apply_set_bus_mix,
    _apply_set_folder_mix,
    _apply_set_track_folder,
    _bookmark_scope_ok,
    _dispatch_move,
    _lane_next_id,
    _materialize_lanes,
)


# ADR-0017: these ops execute through EditBatch but intentionally leave the
# score dict unchanged.  Project.apply_batch still returns applied>0 and
# changed=false, preserving undo/redo semantics and avoiding empty snapshots.
SIDE_EFFECT_OPS = frozenset({
    "open_instrument_editor",
    "open_effect_editor",
})
