"""宿主编辑命令层（ADR-0015）：EditCommand 动词 + EditBatch 事务 + 程序校验。

- 动词第一版：add / remove / set_pitch / set_velocity / set_time / transpose / quantize_time
  （track 级批量 + 单音符精确两种粒度；与 M4「标注精确、LLM 语义、程序校验」同构）
- UI 批A 增补（2026-09-17）：set_tempo（工程级 tempo/拍号） / set_track_mix（volume/pan/mute/solo/bus）
  / set_instrument（program） / add_effect / remove_effect——参数层 UI 与 agent 工具同出，走同一命令通道
- M-V8 E1 增补（2026-09-20）：add_bookmark / remove_bookmark / set_bookmark（书签三层：project/folder/track，
  索引寻址） / set_track_folder（组织层文件夹归属，单层）——段轨转正，UI 手势与外部 agent 同一动作路径
- M-V8 小修包增补（2026-09-21）：scale_time（全谱时间等比缩放＝变速重排，Q47；音符/书签/三层 automation）
  / set_tempo_remap（改 BPM + 按 旧/新 缩放，单命令原子＝「跟速重排」默认入口）
  / remove_track / rename_track——工具与 UI 同一动作路径（工具经 EditBatch）
- 批L L1-3 增补（2026-10-14）：set_instrument_param（VST3 参数 diff；预设之上叠加）
  / load_instrument_preset（VST3 预设引用 vstpreset/fxp/state）——仅 vst3: 音源轨，其余拒绝
- v0.2 P62b 增补（2026-10-14）：open_instrument_editor（打开 vst3: 音源轨的插件编辑器窗口——
  催捐/授权/界面唤醒类插件的「过桥」入口；worker 级单窗口；不写谱）
- M-V8 E2 增补（2026-09-21）：add_audio_track（追加音频轨；file=工程 audio/ 内相对路径）
  / set_audio_track（音频轨改 offset/file——只作用于 kind=="audio"）——音频轨一等公民第一刀
- M-V8 E5 增补（2026-09-23）：split_note（剪刀：at 处切分）/ merge_notes（胶水：与后邻同音高合并，gap≤max_gap）
  / shift_notes（微推：indices 选区或整轨批量时间平移，原子）/ quantize_time 扩展（value 升 {grid, swing?, indices?}，
  swing=后半格顺延比例；裸 grid 数向后兼容）——编辑工具集第一刀
- M-V8 E5 段2：set_track_mix 增 sends（{总线名: 量0~1}，post-fader 支路，整体替换）/ add_effect 与
  remove_effect 增 target（"track" 缺省 | "bus" | "master"，bus 经 ref 指定）——总线效果与 send 返回；
  set_automation（三层点集整体替换：target/ref/param/points；空数组=清除；t 严格递增校验）；
  附：add_bus / remove_bus（Send 前置——总线可建可删，仍被路由/Send 引用时拒删）——混音补齐
- M-V8 E3 段2 增补（2026-09-24）：snap_scale（调内吸附：调外且 |dev|≥阈值的音吸到最近调内音；
  key 可指定/缺省自动检测，threshold_cents 默认 42；indices 选区或整轨）——哼唱快车道 MIDI 处理步同源（core/snap.py）
- M-V8 E3 段2 补（2026-09-25）：add_track（新建空白 MIDI 轨：name 缺省「轨道 N」、重名自动加序号、
  folder 可选）——用户侧「新建轨道」入口与 agent 同一路径（#183② 闭环）
- M-V8 E3 段3 增补（2026-09-25）：add_track 扩展 at（插入位：0..len，缺省追加）/ unique
  （false=允许重名——「转谱进工程」原始轨「与源同名」场景）；set_notes（批量替换轨音符：
  链产物一次落轨；start<end / 音高界内校验、上限 2 万、按 start 排序）——「转谱进工程」
  与手绘/agent 同一动作路径
- M-V8 E4 段2 增补（2026-09-26）：set_effect_params（部分更新既有链中第 k 个效果的参数：
  index 定位 + params 合并 + validate_effect 全量复验）——调参建议「改既有效果」同径落地
- M-V8 E6 段1 增补（2026-09-27 音频编辑刀）：set_audio_clips（音频轨 clip 组整替——切片/修剪/
  移动/淡入淡出/伸缩统一原子落点；src_len=null 表示到文件尾；stretch∈[0.5,2]；fade_in/fade_out 秒）
  / split_audio_clip（时间线 at 秒切分指定 clip：左段保原 id、右段新 id、接缝零间隙）——与 UI 手势同径
  / add_audio_clip（S4.2：同一音频轨追加一条 clip——多音频片段导入/落位同一命令路径）
  / move_audio_clip_to_track（S3 残留：音频 clip 跨音频轨移动；target_track + 可选 start）
- v0.2 批C2 增补（2026-10-08 工作台 v2）：add_lane / remove_lane（Track.lanes 显式道实体：
  param∈注册表 automation 域、重复绑定拒绝；首次显式管理把 automation 现存键**全量物化**；
  移除即失活——曲线数据保留在 dict，非破坏）
- v0.2 批C 后段增补（2026-10-08 挂道族）：白名单扩至 perf 曲线（bend / cc1 / cc11 / cc64——
  数据走 automation 通用键，MIDI 导出转 pitch_bend / CC 事件；perf 仅支持轨道层；
  力度 = Note.velocity 派生 bars 视图，零新 op）
- v0.2 批C 后段增补（2026-10-08 轨管理）：move_track（轨重排——移除后插入；书签 ref=轨名不受影响）
  / move_folder（文件夹成员整块移动 = 成员连续化，显示序随块序；P4/P5）
- S3.2 增补（2026-10-18 Part）：add_part / move_part / copy_part / resize_part（stretch 等比拉伸 / loop 右拉延伸 / crop 裁剪 /
  start 左拉 trim）/ delete_part / move_part_to_track（MIDI→MIDI）；set_notes 支持 part 级 local notes。
  所有 op 仍走 EditBatch 事务 + 快照窗口；默认 Part 与旧平铺 notes 双读兼容。
- 事务协议：EditBatch.apply(score) 在深拷贝上逐条执行——非法命令被拒绝并记录 error，
  合法命令全部生效（部分应用 + 错误清单）；apply 前不脏原 Score。
- 该命令层 = M-V2 起 agent 工具与 Web UI 共用的编辑通道（docs/05 接口契约）。
"""

from __future__ import annotations

import copy
from typing import Any

from ..core.score import Score
from .commands import (
    BatchResult,
    EditCommand,
    _AUTOMATION_DOMAINS,
    _AUTOMATION_NAMES,
    _AUTOMATION_PARAMS,
    _BOOKMARK_KINDS,
    _FROZEN_ALLOWED_OPS,
    _PRESET_KINDS,
    _apply_add_audio_clip,
    _apply_add_audio_track,
    _apply_add_bookmark,
    _apply_add_bus,
    _apply_add_effect,
    _apply_add_lane,
    _apply_add_track,
    _apply_duplicate_track,
    _apply_freeze_track,
    _apply_load_instrument_preset,
    _apply_mount_source,
    _apply_move_audio_clip_to_track,
    _apply_move_folder,
    _apply_move_track,
    _apply_note_op,
    _apply_open_effect_editor,
    _apply_open_instrument_editor,
    _apply_part_op,
    _apply_remove_bookmark,
    _apply_remove_bus,
    _apply_remove_effect,
    _apply_remove_lane,
    _apply_remove_track,
    _apply_rename_track,
    _apply_scale_time,
    _apply_save_instrument_state,
    _apply_set_audio_clips,
    _apply_set_audio_track,
    _apply_set_automation,
    _apply_set_bookmark,
    _apply_set_bus_mix,
    _apply_set_effect_params,
    _apply_set_effect_state,
    _apply_set_folder_mix,
    _apply_set_instrument,
    _apply_set_instrument_param,
    _apply_set_notes,
    _apply_set_tempo,
    _apply_set_tempo_remap,
    _apply_set_track_folder,
    _apply_set_track_mix,
    _apply_split_audio_clip,
    _apply_merge_audio_clips,
    _apply_unfreeze_track,
    _audio_default_name,
    _audio_track_path_guard,
    _bookmark_scope_ok,
    _crop_notes,
    _dispatch_move,
    _effect_target_list,
    _frozen_track_guard,
    _frozen_track_names,
    _lane_next_id,
    _loop_notes,
    _materialize_lanes,
    _new_part_id,
    _parse_note_indices,
    _parse_notes,
    _part_ref,
    _scale_automation,
    _sync_parts,
    _validate_clip,
    _vst3_plugin_path,
    SIDE_EFFECT_OPS,
    scale_score_times,
)


class EditBatch:
    """一组编辑命令（一个事务 = 一轮 LLM 修改 = 一个 git commit）。"""

    def __init__(self, label: str = ""):
        self.label = label
        self.commands: list[EditCommand] = []

    def add(self, op: str, track: int = 0, index: int | None = None, value: Any = None) -> "EditBatch":
        self.commands.append(EditCommand(op=op, track=track, index=index, value=value))
        return self

    def __len__(self) -> int:
        return len(self.commands)

    def apply(self, score: Score) -> tuple[Score, BatchResult]:
        """在深拷贝上执行全部命令 → (新 Score, 结果)。原 Score 不被修改。"""
        out = copy.deepcopy(score)
        errors: list[str] = []
        applied = 0
        # A multi-part gesture is one musical edit. Do not strand half of a
        # selection when a later destination is frozen or outside the song.
        grouped_parts = len(self.commands) > 1 and all(c.op in _CLIP_OPS for c in self.commands)
        for c in self.commands:
            err = _apply_one(out, c)
            if err:
                errors.append(err)
                if grouped_parts:
                    return copy.deepcopy(score), BatchResult(ok=False, applied=0, errors=errors)
            else:
                applied += 1
        return out, BatchResult(ok=not errors, applied=applied, errors=errors)


_SCORE_OPS = {
    "set_tempo": _apply_set_tempo,
    "scale_time": _apply_scale_time,
    "set_tempo_remap": _apply_set_tempo_remap,
    "set_folder_mix": _apply_set_folder_mix,
    "set_bus_mix": _apply_set_bus_mix,
    "add_bookmark": _apply_add_bookmark,
    "remove_bookmark": _apply_remove_bookmark,
    "set_bookmark": _apply_set_bookmark,
    "add_audio_track": _apply_add_audio_track,
    "add_track": _apply_add_track,
    "set_automation": _apply_set_automation,
    "add_bus": _apply_add_bus,
    "remove_bus": _apply_remove_bus,
    "open_effect_editor": _apply_open_effect_editor,
    "set_effect_state": _apply_set_effect_state,
    "save_effect_state": _apply_set_effect_state,
}

_TRACK_SCORE_OPS = {
    "rename_track": _apply_rename_track,
    "set_audio_track": _apply_set_audio_track,
    "set_audio_clips": _apply_set_audio_clips,
    "add_audio_clip": _apply_add_audio_clip,
    "move_audio_clip_to_track": _apply_move_audio_clip_to_track,
    "split_audio_clip": _apply_split_audio_clip,
    "merge_audio_clips": _apply_merge_audio_clips,
    "set_track_mix": _apply_set_track_mix,
    "set_notes": _apply_set_notes,
    "set_track_folder": _apply_set_track_folder,
    "add_lane": _apply_add_lane,
    "remove_lane": _apply_remove_lane,
    "add_effect": _apply_add_effect,
    "remove_effect": _apply_remove_effect,
    "set_effect_params": _apply_set_effect_params,
}

_TRACK_ONLY_OPS = {
    "freeze_track": _apply_freeze_track,
    "unfreeze_track": _apply_unfreeze_track,
    "set_instrument": _apply_set_instrument,
    "mount_source": _apply_mount_source,
    "set_instrument_param": _apply_set_instrument_param,
    "load_instrument_preset": _apply_load_instrument_preset,
    "save_instrument_state": _apply_save_instrument_state,
    "set_instrument_state": _apply_save_instrument_state,
}

_SCORE_AFTER_GUARD_OPS = {
    "remove_track": _apply_remove_track,
    "duplicate_track": _apply_duplicate_track,
    "move_track": _apply_move_track,
    "move_folder": _apply_move_folder,
    "open_instrument_editor": _apply_open_instrument_editor,
}

_PART_OPS = {
    "add_part", "move_part", "copy_part", "resize_part",
    "delete_part", "move_part_to_track", "split_part", "merge_parts",
}


_CLIP_OPS = _PART_OPS | {
    "add_audio_clip", "set_audio_clips", "move_audio_clip_to_track",
    "split_audio_clip", "merge_audio_clips",
}

_BUS_MASTER_FX_OPS = {"add_effect", "remove_effect", "set_effect_params"}


# Public dispatch table for diagnostics/tests and future command tooling.
# ``_apply_one`` keeps the target-aware routing below, but every supported op
# must be present here so command discovery cannot silently drift.
HANDLERS = {
    **_SCORE_OPS,
    **_TRACK_SCORE_OPS,
    **_TRACK_ONLY_OPS,
    **_SCORE_AFTER_GUARD_OPS,
}


def _apply_one(score: Score, c: EditCommand) -> str | None:
    """执行单命令 → 错误文本（None=成功）。"""
    score_handler = _SCORE_OPS.get(c.op)
    if score_handler is not None:
        return score_handler(score, c)

    if c.op in _BUS_MASTER_FX_OPS and isinstance(c.value, dict):
        fx_target = str(c.value.get("target") or "track").strip()
        if fx_target != "track":
            return _TRACK_SCORE_OPS[c.op](score, None, c)

    if c.track is None or isinstance(c.track, bool) or not isinstance(c.track, int) or not (0 <= c.track < len(score.tracks)):
        return f"{c.op} 越界：track {c.track}（共 {len(score.tracks)} 轨）"
    track = score.tracks[c.track]

    # P83：冻结轨的源侧锁定（LK1）；混音/组织/轨管理仍允许。
    frozen_error = _frozen_track_guard(track, c)
    if frozen_error:
        return frozen_error

    if c.op in _TRACK_ONLY_OPS:
        return _TRACK_ONLY_OPS[c.op](track, c)
    if c.op in _SCORE_AFTER_GUARD_OPS:
        return _SCORE_AFTER_GUARD_OPS[c.op](score, c)
    if c.op in _TRACK_SCORE_OPS:
        return _TRACK_SCORE_OPS[c.op](score, track, c)
    if c.op in _PART_OPS:
        return _apply_part_op(score, track, c)
    return _apply_note_op(score, track, c)
