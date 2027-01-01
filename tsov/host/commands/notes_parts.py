"""音符编辑与 Part 乐段命令族。"""

from __future__ import annotations

import copy
import math
import uuid
from dataclasses import replace
from typing import Any

from ...core.notes import Note
from ...core.score import Score, Track, ensure_parts
from ...core.snap import snap_out_of_key
from ...core.units import midi_to_hz
from ._types import EditCommand


def _parse_note_indices(raw: Any, count: int) -> tuple[list[int] | None, str | None]:
    """indices 参数解析（E5 选区批量操作共用）：非空数组、整数、在界内、去重保序。"""
    if not isinstance(raw, (list, tuple)) or len(raw) == 0:
        return None, "indices 需为非空数组（省略=整轨）"
    out: list[int] = []
    for item in raw:
        try:
            j = int(item)
        except (TypeError, ValueError):
            return None, f"indices 含非法下标：{item!r}"
        if not (0 <= j < count):
            return None, f"indices 越界：{j}（共 {count} 音）"
        if j not in out:
            out.append(j)
    return out, None



def _pick_part_for_new_note(parts: list, start: float):
    """为绝对时间新音符选择归属 Part：优先包含起点的 Part，否则取最近 Part。"""
    containing = [
        p for p in parts
        if float(p.start) - 1e-9 <= start <= float(p.start) + float(p.length) + 1e-9
    ]
    if containing:
        return max(containing, key=lambda p: (float(p.start), p.id))
    return min(parts, key=lambda p: (
        0.0 if float(p.start) <= start <= float(p.start) + float(p.length)
        else min(abs(start - float(p.start)), abs(start - (float(p.start) + float(p.length)))),
        float(p.start),
        p.id,
    ))


def _sync_notes_into_part(part, abs_notes: list[Note]) -> None:
    """将绝对时间音符列表回写为指定 Part 的 local 音符，必要时向左/向右扩展边界。"""
    if not abs_notes:
        part.notes = []
        return
    min_start = min(float(n.start) for n in abs_notes)
    part_start = float(part.start)
    if min_start < part_start:
        shift = part_start - min_start
        part_start = round(min_start, 6)
        part.start = part_start
        part.length = round(float(part.length) + shift, 6)
    local_notes: list[Note] = []
    max_end = 0.0
    for n in abs_notes:
        ls = round(max(0.0, float(n.start) - part_start), 6)
        le = round(max(ls + 1e-6, float(n.end) - part_start), 6)
        max_end = max(max_end, le)
        local_notes.append(replace(n, start=ls, end=le))
    part.notes = local_notes
    if max_end > float(part.length):
        part.length = round(max_end, 6)


def _apply_note_op(score: Score, track: Track, c: EditCommand) -> str | None:
    """单音符与轨级批量音符编辑命令（add/remove/set_*/split/merge/transpose/quantize/snap/shift）。"""
    if c.op == "add" and isinstance(c.value, dict) and c.value.get("part") is not None:
        ensure_parts(score)
        part, _, part_err = _part_ref(track, c.value.get("part"))
        if part_err:
            return part_err
        _, linked_error = _linked_part_targets(score, c.track, part)
        if linked_error:
            return linked_error
        try:
            absolute_start = float(c.value.get("start", 0.0))
            absolute_end = float(c.value.get("end", absolute_start + 0.3))
        except (TypeError, ValueError):
            return "add start/end 非法"
        if absolute_start < float(part.start) - 1e-9:
            return f"add 指定 Part 起点之前：{absolute_start} < {part.start}"
        local_value = dict(c.value)
        local_value.pop("part", None)
        local_value["start"] = round(max(0.0, absolute_start - float(part.start)), 6)
        local_value["end"] = round(absolute_end - float(part.start), 6)
        local_track = copy.copy(track)
        local_track.parts = None
        local_track.notes = part.notes
        local_command = copy.copy(c)
        local_command.value = local_value
        err = _apply_note_op_impl(score, local_track, local_command)
        if err:
            return err
        part.notes = local_track.notes
        part.length = max(float(part.length), max((float(n.end) for n in part.notes), default=0.0))
        _sync_parts(track)
        return _sync_linked_part_notes(score, c.track, part)

    if track.parts is None:
        return _apply_note_op_impl(score, track, c)

    candidates: list[Any] = []
    if len(track.parts) == 1:
        candidates = [track.parts[0]]
    elif track.parts:
        offsets: list[Any] = []
        for part in track.parts:
            offsets.extend([part] * len(part.notes))
        if c.op in ("transpose", "quantize_time", "snap_scale", "shift_notes"):
            raw = c.value.get("indices") if isinstance(c.value, dict) else None
            if raw is None:
                candidates = list(track.parts)
            elif isinstance(raw, (list, tuple)):
                candidates = [offsets[i] for i in raw
                              if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(offsets)]
        elif c.op == "add":
            try:
                start = float((c.value or {}).get("start", 0.0)) if isinstance(c.value, dict) else 0.0
                candidates = [_pick_part_for_new_note(track.parts, start)]
            except (TypeError, ValueError):
                candidates = []
        elif c.index is not None and isinstance(c.index, int) and not isinstance(c.index, bool) \
                and 0 <= c.index < len(offsets):
            candidates = [offsets[c.index]]
    for owner in candidates:
        _, linked_error = _linked_part_targets(score, c.track, owner)
        if linked_error:
            return linked_error

    if len(track.parts) == 1 and float(track.parts[0].start) == 0.0:
        err = _apply_note_op_impl(score, track, c)
        if err is None:
            track.sync_default_part_length()
            return _sync_linked_part_notes(score, c.track, track.parts[0])
        return err

    if len(track.parts) == 0:
        err = _apply_note_op_impl(score, track, c)
        if err is None and track.notes:
            from ...core.score import Part

            part = Part(
                id=_new_part_id(track),
                start=0.0,
                length=round(max(float(n.end) for n in track.notes), 6),
                notes=track.notes,
            )
            track.parts = [part]
            return _sync_linked_part_notes(score, c.track, part)
        return err

    # 非零起点单 Part 或多 Part：维护每个展开音符的归属 Part，并在命令后回写 local 音符
    flat_notes: list[Note] = []
    note_owners: dict[int, Any] = {}
    pre_owner_list: list[Any] = []
    for part in track.parts:
        p_start = float(part.start)
        for ln in part.notes:
            fn = ln if p_start == 0.0 else replace(
                ln,
                start=round(float(ln.start) + p_start, 6),
                end=round(float(ln.end) + p_start, 6),
            )
            flat_notes.append(fn)
            note_owners[id(fn)] = part
            pre_owner_list.append(part)

    track.notes = flat_notes
    pre_note_ids = {id(n) for n in flat_notes}
    split_owner = (
        pre_owner_list[c.index]
        if c.op == "split_note" and c.index is not None and 0 <= c.index < len(pre_owner_list)
        else None
    )

    err = _apply_note_op_impl(score, track, c)
    if err is not None:
        track.notes = track.flat_notes()
        return err

    if c.op == "snap_scale":
        for j, n in enumerate(track.notes):
            if j < len(pre_owner_list):
                note_owners[id(n)] = pre_owner_list[j]
    elif c.op == "split_note" and split_owner is not None:
        for n in track.notes:
            if id(n) not in note_owners:
                note_owners[id(n)] = split_owner
    elif c.op == "add":
        for n in track.notes:
            if id(n) not in note_owners:
                if c.index is not None and 0 <= c.index < len(pre_owner_list):
                    note_owners[id(n)] = pre_owner_list[c.index]
                else:
                    note_owners[id(n)] = _pick_part_for_new_note(track.parts, float(n.start))

    changed_owners: list[Any] = []
    if c.op == "add":
        # 新音符由命令分配给所属 Part；在 track.notes 被重新展开前保存该 owner。
        added_ids = {id(n) for n in track.notes if id(n) not in pre_note_ids}
        changed_owners = [note_owners[nid] for nid in added_ids if nid in note_owners]
    elif c.op in ("transpose", "quantize_time", "snap_scale", "shift_notes"):
        raw = c.value.get("indices") if isinstance(c.value, dict) else None
        if raw is None:
            changed_owners = list(track.parts)
        else:
            for raw_i in raw if isinstance(raw, (list, tuple)) else []:
                try:
                    idx = int(raw_i)
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(pre_owner_list):
                    changed_owners.append(pre_owner_list[idx])
    elif c.index is not None and 0 <= c.index < len(pre_owner_list):
        changed_owners = [pre_owner_list[c.index]]

    grouped: dict[int, list[Note]] = {id(p): [] for p in track.parts}
    for n in track.notes:
        owner = note_owners.get(id(n))
        if owner is None:
            owner = _pick_part_for_new_note(track.parts, float(n.start))
        grouped[id(owner)].append(n)

    for part in track.parts:
        _sync_notes_into_part(part, grouped[id(part)])
    _sync_parts(track)
    seen: set[int] = set()
    for owner in changed_owners:
        if id(owner) not in seen:
            seen.add(id(owner))
            linked_error = _sync_linked_part_notes(score, c.track, owner)
            if linked_error:
                return linked_error
    return None


def _apply_note_op_impl(score: Score, track: Track, c: EditCommand) -> str | None:
    notes = track.notes
    if c.op == "add":
        v = c.value
        if not isinstance(v, dict) or "pitch_midi" not in v:
            return "add 缺 pitch_midi"
        pm = int(v["pitch_midi"])
        start = float(v.get("start", 0.0))
        end = float(v.get("end", start + 0.3))
        if not (0 <= pm <= 127):
            return f"add pitch_midi 非法：{pm}"
        if start >= end:
            return f"add start>=end：{start}/{end}"
        idx = c.index if c.index is not None else len(notes)
        if not (0 <= idx <= len(notes)):
            return f"add 越界：index {idx}（允许 0..{len(notes)}）"
        notes.insert(
            idx,
            Note(
                start=round(start, 6),
                end=round(end, 6),
                pitch_midi=pm,
                pitch_hz=midi_to_hz(pm),
                velocity=round(float(v.get("velocity", 0.8)), 3),
                confidence=round(float(v.get("confidence", 0.8)), 3),
            ),
        )
        return None

    # 单音符命令需要 index；transpose / quantize_time 是轨级批量，不需要
    if c.op in ("remove", "set_pitch", "set_velocity", "set_time", "split_note", "merge_notes"):
        if c.index is None or not (0 <= c.index < len(notes)):
            return f"{c.op} 越界：index {c.index}（共 {len(notes)} 音）"
    i = c.index

    if c.op == "remove":
        notes.pop(i)
        return None
    if c.op == "set_pitch":
        try:
            pm = int(c.value)
        except (TypeError, ValueError):
            return f"set_pitch 非法：{c.value!r}"
        if not (0 <= pm <= 127):
            return f"set_pitch 越界：{pm}"
        n = notes[i]
        n.pitch_midi = pm
        n.pitch_hz = midi_to_hz(pm)
        n.deviation_cents = 0.0
        return None
    if c.op == "set_velocity":
        try:
            v = float(c.value)
        except (TypeError, ValueError):
            return f"set_velocity 非法：{c.value!r}"
        if not (0.0 <= v <= 1.0):
            return f"set_velocity 越界：{v}"
        notes[i].velocity = round(v, 3)
        return None
    if c.op == "set_time":
        v = c.value
        if not isinstance(v, dict):
            return "set_time value 需 {start?, end?}"
        n = notes[i]
        start = float(v.get("start", n.start))
        end = float(v.get("end", n.end))
        if start >= end:
            return f"set_time start>=end：{start}/{end}"
        n.start = round(start, 6)
        n.end = round(end, 6)
        return None
    # M-V8 E5：剪刀——在 at 处切分（切点两侧各留 ≥1ms；尾段继承全部属性）
    if c.op == "split_note":
        raw = c.value.get("at") if isinstance(c.value, dict) else c.value
        try:
            at = float(raw)
        except (TypeError, ValueError):
            return f"split_note 需要 at（秒）：{raw!r}"
        n = notes[i]
        if not (n.start + 1e-3 <= at <= n.end - 1e-3):
            return f"split_note 切点越界：{at}（音符 {n.start}~{n.end}，须留 ≥1ms）"
        tail = Note(
            start=round(at, 6),
            end=n.end,
            pitch_midi=n.pitch_midi,
            pitch_hz=n.pitch_hz,
            velocity=n.velocity,
            confidence=n.confidence,
            deviation_cents=n.deviation_cents,
            is_ornament=n.is_ornament,
        )
        n.end = round(at, 6)
        notes.insert(i + 1, tail)
        return None
    # M-V8 E5：胶水——与后邻同音高音符合并（gap ≤ max_gap，默认 0.5s；重叠按并集）
    if c.op == "merge_notes":
        max_gap = 0.5
        if isinstance(c.value, dict) and c.value.get("max_gap") is not None:
            try:
                max_gap = float(c.value["max_gap"])
            except (TypeError, ValueError):
                return f"merge_notes max_gap 非法：{c.value['max_gap']!r}"
            if max_gap < 0:
                return f"merge_notes max_gap 越界：{max_gap}"
        n = notes[i]
        best = None
        for j, m in enumerate(notes):
            if j == i or m.pitch_midi != n.pitch_midi:
                continue
            if n.start <= m.start <= n.end + max_gap + 1e-9 and (best is None or m.start < best[1]):
                best = (j, m.start)
        if best is None:
            return f"merge_notes 无相邻同音高音符（gap ≤ {max_gap}s）"
        m = notes[best[0]]
        n.end = round(max(n.end, m.end), 6)
        notes.pop(best[0])
        return None
    if c.op == "transpose":
        targets = notes
        amount = c.value
        if isinstance(c.value, dict):
            indices, err = _parse_note_indices(c.value.get("indices"), len(notes))
            if err or not indices:
                return err or "transpose 选区为空"
            targets = [notes[j] for j in indices]
            amount = c.value.get("semitones")
            if type(amount) is not int:
                return "transpose 选区移调需要整数半音"
        try:
            st = int(amount)
        except (TypeError, ValueError):
            return f"transpose 非法：{c.value!r}"
        for n in targets:
            if not (0 <= n.pitch_midi + st <= 127):
                return f"transpose 越界：{n.pitch_midi}+{st}"
        for n in targets:
            n.pitch_midi += st
            n.pitch_hz = midi_to_hz(n.pitch_midi)
        return None
    if c.op == "quantize_time":
        # M-V8 E5 扩展：value 可为 {grid, swing?, indices?}；裸 grid 数=旧行为（向后兼容）
        v = c.value
        swing = 0.0
        indices = None
        if isinstance(v, dict):
            try:
                grid = int(v.get("grid", 16))
            except (TypeError, ValueError):
                return f"quantize_time 非法 grid：{v.get('grid')!r}"
            if v.get("swing") is not None:
                try:
                    swing = float(v["swing"])
                except (TypeError, ValueError):
                    return f"quantize_time swing 非法：{v['swing']!r}"
                if not (0.0 <= swing <= 1.0):
                    return f"quantize_time swing 越界：{swing}（0~1）"
            if v.get("indices") is not None:
                indices, err = _parse_note_indices(v["indices"], len(notes))
                if err:
                    return err
        else:
            try:
                grid = int(v or 16)
            except (TypeError, ValueError):
                return f"quantize_time 非法：{c.value!r}"
        if grid <= 0:
            return f"quantize_time 非法 grid：{grid}"
        beat_s = 60.0 / (score.tempo or 120.0)
        cell_s = beat_s / grid
        targets = notes if indices is None else [notes[j] for j in indices]
        for n in targets:
            k = round(n.start / cell_s)
            new_start = k * cell_s
            if swing > 0 and k % 2 == 1:  # 奇格位（后半格）→ 顺延 swing×半格
                new_start += swing * (cell_s / 2.0)
            n.start = round(new_start, 6)
            n.end = round(round(n.end / cell_s) * cell_s, 6)
            if n.end <= n.start:
                n.end = round(n.start + cell_s, 6)
        return None
    # M-V8 E3 段2：调内吸附——调外音吸到最近调内音（key 缺省自动检测；indices 选区或整轨）
    if c.op == "snap_scale":
        v = c.value if c.value is not None else {}
        if not isinstance(v, dict):
            return f"snap_scale value 需 {{key?, threshold_cents?, indices?}}：{v!r}"
        raw_key = v.get("key")
        key = str(raw_key) if raw_key not in (None, "", "auto") else None
        try:
            threshold = float(v.get("threshold_cents", 42.0))
        except (TypeError, ValueError):
            return f"snap_scale threshold_cents 非法：{v.get('threshold_cents')!r}"
        if not (0.0 <= threshold <= 100.0):
            return f"snap_scale threshold_cents 越界：{threshold}（0~100）"
        indices = None
        if v.get("indices") is not None:
            indices, err = _parse_note_indices(v["indices"], len(notes))
            if err:
                return err
        targets = notes if indices is None else [notes[j] for j in indices]
        try:
            new_notes, _stats = snap_out_of_key(targets, key=key, threshold_cents=threshold)
        except ValueError as e:
            return f"snap_scale {e}"
        if indices is None:
            notes[:] = new_notes
        else:
            for j, nn in zip(indices, new_notes):
                notes[j] = nn
        return None
    # M-V8 E5：微推——批量时间平移（原子：任一出界整批拒绝；indices 缺省=整轨）
    if c.op == "shift_notes":
        v = c.value
        if not isinstance(v, dict) or v.get("dtime") is None:
            return "shift_notes value 需 {dtime, indices?}"
        try:
            dtime = float(v["dtime"])
        except (TypeError, ValueError):
            return f"shift_notes dtime 非法：{v['dtime']!r}"
        if dtime != dtime or dtime in (float("inf"), float("-inf")):
            return f"shift_notes dtime 非法：{v['dtime']!r}"
        indices = None
        if v.get("indices") is not None:
            indices, err = _parse_note_indices(v["indices"], len(notes))
            if err:
                return err
        targets = notes if indices is None else [notes[j] for j in indices]
        for n in targets:
            if n.start + dtime < -1e-9:
                return f"shift_notes 越界：{n.start} + {dtime} < 0"
        if abs(dtime) < 1e-9:
            return None
        for n in targets:
            n.start = round(n.start + dtime, 6)
            n.end = round(n.end + dtime, 6)
        return None
    return f"未知 op：{c.op}"


def _parse_notes(raw, label: str = "set_notes") -> tuple[list[Note] | None, str | None]:
    """解析命令层音符数组（绝对/part-local 由调用方决定）。"""
    if not isinstance(raw, list):
        return None, f"{label} value 需 {{notes: [...]}} 或音符数组"
    if len(raw) > 20000:
        return None, f"{label} 数量超限：{len(raw)}（≤20000）"
    out: list[Note] = []
    for k, item in enumerate(raw):
        if not isinstance(item, dict) or "pitch_midi" not in item:
            return None, f"{label} 第 {k} 条缺 pitch_midi"
        try:
            pm = int(item["pitch_midi"])
            start = float(item.get("start", 0.0))
            end = float(item.get("end", start + 0.3))
            vel = round(float(item.get("velocity", 0.8)), 3)
            conf = round(float(item.get("confidence", 0.8)), 3)
        except (TypeError, ValueError):
            return None, f"{label} 第 {k} 条字段非法：{item!r}"
        if not (0 <= pm <= 127):
            return None, f"{label} 第 {k} 条 pitch_midi 非法：{pm}"
        if start < 0:
            return None, f"{label} 第 {k} 条 start 不能为负：{start}"
        if start >= end:
            return None, f"{label} 第 {k} 条 start>=end：{start}/{end}"
        try:
            hz = float(item.get("pitch_hz") or 0.0) or midi_to_hz(pm)
        except (TypeError, ValueError):
            hz = midi_to_hz(pm)
        note = Note(start=round(start, 6), end=round(end, 6), pitch_midi=pm,
                    pitch_hz=round(hz, 6), velocity=vel, confidence=conf)
        dev = item.get("deviation_cents")
        if dev is not None:
            try:
                note.deviation_cents = round(float(dev), 3)
            except (TypeError, ValueError):
                pass
        if bool(item.get("is_ornament", False)):
            note.is_ornament = True
        out.append(note)
    out.sort(key=lambda n: n.start)
    return out, None


def _part_ref(track, value) -> tuple[object | None, int | None, str | None]:
    """解析 part 引用：id 字符串或轨道内索引。"""
    parts = getattr(track, "parts", None) or []
    if isinstance(value, bool) or value is None:
        return None, None, "缺 part（需 id 或索引）"
    if isinstance(value, int) or (isinstance(value, str) and value.lstrip("-").isdigit()):
        idx = int(value)
        if not (0 <= idx < len(parts)):
            return None, None, f"part 索引越界：{idx}（共 {len(parts)} 个）"
        return parts[idx], idx, None
    pid = str(value)
    for idx, part in enumerate(parts):
        if part.id == pid:
            return part, idx, None
    return None, None, f"part 不存在：{pid!r}"


def _new_part_id(track) -> str:
    used = {p.id for p in (getattr(track, "parts", None) or [])}
    while True:
        pid = "p" + uuid.uuid4().hex[:8]
        if pid not in used:
            return pid


_PART_LINK_META_KEY = "part_link_groups"


def _part_link_groups(score: Score) -> dict[str, list[dict[str, Any]]]:
    """读取 Score.meta 中的 Part 关联组；未知/旧值一律按空映射处理。"""
    raw = (getattr(score, "meta", None) or {}).get(_PART_LINK_META_KEY)
    if not isinstance(raw, dict):
        return {}
    groups: dict[str, list[dict[str, Any]]] = {}
    for group_id, members in raw.items():
        if not isinstance(members, list):
            continue
        clean: list[dict[str, Any]] = []
        for member in members:
            if not isinstance(member, dict):
                continue
            track_i, part_id = member.get("track"), member.get("part_id")
            if isinstance(track_i, bool) or not isinstance(track_i, int) or track_i < 0 or not part_id:
                continue
            ref = {"track": track_i, "part_id": str(part_id)}
            if ref not in clean:
                clean.append(ref)
        if len(clean) >= 2:
            groups[str(group_id)] = clean
    return groups


def _save_part_link_groups(score: Score, groups: dict[str, list[dict[str, Any]]]) -> None:
    meta = dict(getattr(score, "meta", None) or {})
    clean = {gid: members for gid, members in groups.items() if len(members) >= 2}
    if clean:
        meta[_PART_LINK_META_KEY] = clean
    else:
        meta.pop(_PART_LINK_META_KEY, None)
    score.meta = meta


def _add_part_link_pair(score: Score, left: tuple[int, str], right: tuple[int, str]) -> None:
    groups = _part_link_groups(score)
    left_ref = {"track": int(left[0]), "part_id": str(left[1])}
    right_ref = {"track": int(right[0]), "part_id": str(right[1])}
    group = next((members for members in groups.values() if left_ref in members), None)
    if group is not None:
        if right_ref not in group:
            group.append(right_ref)
    else:
        gid = "g" + uuid.uuid4().hex[:12]
        while gid in groups:
            gid = "g" + uuid.uuid4().hex[:12]
        groups[gid] = [left_ref, right_ref]
    _save_part_link_groups(score, groups)


def _remove_part_link_member(score: Score, track_i: int, part_id: str) -> None:
    groups = _part_link_groups(score)
    needle = {"track": int(track_i), "part_id": str(part_id)}
    for gid in list(groups):
        members = [m for m in groups[gid] if m != needle]
        if len(members) < 2:
            groups.pop(gid, None)
        else:
            groups[gid] = members
    _save_part_link_groups(score, groups)


def _move_part_link_member(score: Score, old: tuple[int, str], new: tuple[int, str]) -> None:
    groups = _part_link_groups(score)
    old_ref = {"track": int(old[0]), "part_id": str(old[1])}
    new_ref = {"track": int(new[0]), "part_id": str(new[1])}
    for members in groups.values():
        for i, member in enumerate(members):
            if member == old_ref:
                members[i] = dict(new_ref)
    _save_part_link_groups(score, groups)


def _remap_part_link_tracks(score: Score, mapper) -> None:
    """对轨道数组变更同步改写 track index；mapper 返回新索引或 None（该轨已删）。"""
    groups = _part_link_groups(score)
    for gid in list(groups):
        remapped: list[dict[str, Any]] = []
        for member in groups[gid]:
            new_i = mapper(int(member["track"]))
            if new_i is None:
                continue
            ref = {"track": int(new_i), "part_id": member["part_id"]}
            if ref not in remapped:
                remapped.append(ref)
        if len(remapped) < 2:
            groups.pop(gid, None)
        else:
            groups[gid] = remapped
    _save_part_link_groups(score, groups)


def _linked_part_targets(score: Score, track_i: int, part) -> tuple[list[tuple[Any, Any]], str | None]:
    """将一次音符编辑传播到同组成员；Part 位置和容器长度仍可独立调整。"""
    groups = _part_link_groups(score)
    source = {"track": int(track_i), "part_id": str(part.id)}
    targets: list[dict[str, Any]] = []
    for members in groups.values():
        if source in members:
            targets = [m for m in members if m != source]
            break
    resolved: list[tuple[Any, Any]] = []
    for ref in targets:
        if not (0 <= ref["track"] < len(score.tracks)):
            return [], f"Part 关联失效：轨道索引 {ref['track']} 不存在"
        target_track = score.tracks[ref["track"]]
        target_part, _, err = _part_ref(target_track, ref["part_id"])
        if err:
            return [], f"Part 关联失效：track[{ref['track']}] {err}"
        if getattr(target_track, "freeze", None):
            return [], f"Part 关联目标轨「{target_track.name}」已冻结，先解冻后再编辑关联片段"
        resolved.append((target_track, target_part))
    return resolved, None


def _sync_linked_part_notes(score: Score, track_i: int, part) -> str | None:
    resolved, err = _linked_part_targets(score, track_i, part)
    if err:
        return err
    for target_track, target_part in resolved:
        target_part.notes = copy.deepcopy(part.notes)
        target_part.length = max(float(target_part.length), max((float(n.end) for n in target_part.notes), default=0.0))
        _sync_parts(target_track)
    return None


def _sync_parts(track) -> None:
    """Part 变更后维护顺序 + 旧读侧绝对 notes。

    注意：这里**不能**走 `assign_notes()`——它会按 notes 最大 end 重算单默认
    Part 的 length，导致「crop 模式延长 Part（不带音符）」在落盘时回弹。
    Part 的 length 是显式编辑量，只有 resize 自己可以改。
    """
    if getattr(track, "parts", None) is not None:
        track.parts.sort(key=lambda p: (float(p.start), p.id))
        track.notes = track.flat_notes()


def _crop_notes(notes: list[Note], length: float) -> list[Note]:
    out: list[Note] = []
    for note in notes:
        if note.start >= length:
            continue
        if note.end > length:
            out.append(replace(note, end=length))
        else:
            out.append(note)
    return out


def _loop_notes(notes: list[Note], length: float) -> tuple[list[Note] | None, str | None]:
    """右拉循环延伸：按原内容长度重复音符，裁到 length。"""
    content = max((float(n.end) for n in notes), default=0.0)
    if content <= 0:
        return [], None
    out: list[Note] = []
    k = 0
    while k * content < length - 1e-9:
        for note in notes:
            start = note.start + k * content
            if start >= length:
                continue
            out.append(replace(note, start=start, end=min(note.end + k * content, length)))
            if len(out) > 20000:
                return None, "resize_part 循环后音符超限（≤20000）"
        k += 1
    out.sort(key=lambda n: n.start)
    return out, None


def _apply_part_op(score: Score, track, c: EditCommand) -> str | None:
    """S3.2 Part 命令族：add/move/copy/resize/delete/cross-track。"""
    if str(getattr(track, "kind", "midi") or "midi") != "midi":
        return f"{c.op} 只能作用于 MIDI 轨（track {c.track} kind={getattr(track, 'kind', 'midi')!r}）"
    ensure_parts(score)
    if not isinstance(c.value, dict):
        return f"{c.op} value 需对象"
    v = c.value
    op = c.op

    if op == "add_part":
        spec = v.get("part") if isinstance(v.get("part"), dict) else v
        try:
            start = float(spec.get("start") or 0.0)
            length_raw = spec.get("length")
            length = float(length_raw) if length_raw is not None else None
        except (TypeError, ValueError):
            return f"add_part start/length 非法：{spec.get('start')!r}/{spec.get('length')!r}"
        if start < 0 or (length is not None and length < 0):
            return "add_part start/length 不能为负"
        notes, err = _parse_notes(spec.get("notes") or [], "add_part")
        if err:
            return err
        content = max((float(n.end) for n in notes), default=0.0)
        # A copied split part may own a note sustaining past its right edge.
        if length is None or spec.get("preserve_length") is not True:
            length = content if length is None else max(length, content)
        pid = str(spec.get("id") or _new_part_id(track))
        if any(p.id == pid for p in track.parts):
            return f"add_part id 重复：{pid!r}"
        from ...core.score import Part
        track.parts.append(Part(id=pid, start=round(start, 6), length=round(length, 6), notes=notes))
        _sync_parts(track)
        return None

    if op == "move_part_to_track":
        part, _, err = _part_ref(track, v.get("part", v.get("part_id")))
        if err:
            return err
        try:
            target_i = int(v.get("target_track"))
        except (TypeError, ValueError):
            return f"move_part_to_track target_track 非法：{v.get('target_track')!r}"
        if not (0 <= target_i < len(score.tracks)):
            return f"move_part_to_track target_track 越界：{target_i}"
        target = score.tracks[target_i]
        if target is track:
            return "move_part_to_track 目标轨相同；同轨移动请用 move_part"
        if str(getattr(target, "kind", "midi") or "midi") != "midi":
            return "move_part_to_track 目标必须是 MIDI 轨（audio→audio 不适用 Part）"
        if getattr(target, "freeze", None):
            return f"move_part_to_track 目标轨「{target.name}」已冻结，需先解冻"
        ensure_parts(score)
        try:
            start = float(v.get("start", part.start))
        except (TypeError, ValueError):
            return f"move_part_to_track start 非法：{v.get('start')!r}"
        if start < 0:
            return "move_part_to_track start 不能为负"
        old_id = str(part.id)
        track.parts.remove(part)
        if any(p.id == part.id for p in target.parts):
            part.id = _new_part_id(target)
        part.start = round(start, 6)
        target.parts.append(part)
        _sync_parts(track)
        _sync_parts(target)
        _move_part_link_member(score, (c.track, old_id), (target_i, part.id))
        return None

    part = None
    if op != "merge_parts":
        part, _, err = _part_ref(track, v.get("part", v.get("part_id")))
        if err:
            return err

    if op == "move_part":
        try:
            start = float(v.get("start"))
        except (TypeError, ValueError):
            return f"move_part start 非法：{v.get('start')!r}"
        if start < 0:
            return "move_part start 不能为负"
        part.start = round(start, 6)
        _sync_parts(track)
        return None

    if op == "copy_part":
        try:
            start = float(v.get("start", part.start + part.length))
            length = float(v.get("length", part.length))
        except (TypeError, ValueError):
            return f"copy_part start/length 非法：{v.get('start')!r}/{v.get('length')!r}"
        if start < 0 or length < 0:
            return "copy_part start/length 不能为负"
        target_i = c.track
        if v.get("target_track") is not None:
            try:
                target_i = int(v["target_track"])
            except (TypeError, ValueError):
                return f"copy_part target_track 非法：{v.get('target_track')!r}"
        if not (0 <= target_i < len(score.tracks)):
            return f"copy_part target_track 越界：{target_i}"
        target = score.tracks[target_i]
        if str(getattr(target, "kind", "midi") or "midi") != "midi":
            return "copy_part 目标必须是 MIDI 轨"
        if getattr(target, "freeze", None):
            return f"copy_part 目标轨「{target.name}」已冻结，需先解冻"
        requested_id = str(v.get("id") or "")
        if requested_id and any(p.id == requested_id for p in target.parts):
            return f"copy_part id 重复：{requested_id!r}"
        linked = v.get("linked", False)
        if not isinstance(linked, bool):
            return f"copy_part linked 必须为布尔值：{linked!r}"
        if linked:
            _, link_err = _linked_part_targets(score, c.track, part)
            if link_err:
                return link_err
        from ...core.score import Part
        copied = Part(id=requested_id or _new_part_id(target), start=round(start, 6), length=round(length, 6),
                      notes=copy.deepcopy(part.notes))
        target.parts.append(copied)
        _sync_parts(target)
        if linked:
            _add_part_link_pair(score, (c.track, part.id), (target_i, copied.id))
        return None

    if op == "split_part":
        try:
            at = float(v.get("at"))
        except (TypeError, ValueError):
            return f"split_part at 非法：{v.get('at')!r}"
        if not math.isfinite(at):
            return f"split_part at 非法：{at!r}"
        cut = at - float(part.start)
        if cut < 0.001 or cut > float(part.length) - 0.001:
            return f"split_part 切点越界：{at}（Part {part.start}~{part.start + part.length}，须两侧各留 ≥1ms）"
        from ...core.score import Part
        left_notes: list[Note] = []
        right_notes: list[Note] = []
        for note in part.notes:
            if float(note.end) <= cut + 1e-9:
                left_notes.append(copy.deepcopy(note))
            elif float(note.start) >= cut - 1e-9:
                right_notes.append(replace(copy.deepcopy(note),
                                           start=round(float(note.start) - cut, 6),
                                           end=round(float(note.end) - cut, 6)))
            else:
                # 保留一条跨界长音；拆成边界前后两条会在右侧重新触发 note-on。
                left_notes.append(copy.deepcopy(note))
        old_end = float(part.start) + float(part.length)
        right = Part(id=_new_part_id(track), start=round(at, 6),
                     length=round(old_end - at, 6), notes=right_notes)
        part.notes = left_notes
        part.length = round(cut, 6)
        _remove_part_link_member(score, c.track, part.id)
        track.parts.append(right)
        _sync_parts(track)
        return None

    if op == "merge_parts":
        raw_parts = v.get("parts", v.get("part_ids"))
        if not isinstance(raw_parts, (list, tuple)) or len(raw_parts) < 2:
            return "merge_parts 需要至少两个 part id"
        refs: list[Any] = []
        for raw in raw_parts:
            item, _, ref_err = _part_ref(track, raw)
            if ref_err:
                return ref_err
            if item not in refs:
                refs.append(item)
        if len(refs) < 2:
            return "merge_parts 需要至少两个不同 Part"
        keep = next((p for p in refs if str(p.id) == str(v.get("keep_part"))), refs[0])
        start = min(float(p.start) for p in refs)
        end = max(float(p.start) + float(p.length) for p in refs)
        merged_notes: list[Note] = []
        for item in refs:
            shift = float(item.start) - start
            merged_notes.extend(replace(copy.deepcopy(n),
                                        start=round(float(n.start) + shift, 6),
                                        end=round(float(n.end) + shift, 6))
                                for n in item.notes)
        merged_notes.sort(key=lambda n: (float(n.start), float(n.end), int(n.pitch_midi)))
        for item in refs:
            _remove_part_link_member(score, c.track, item.id)
        keep.start = round(start, 6)
        keep.length = round(end - start, 6)
        keep.notes = merged_notes
        for item in refs:
            if item is not keep:
                track.parts.remove(item)
        _sync_parts(track)
        return None

    if op == "delete_part":
        _remove_part_link_member(score, c.track, part.id)
        track.parts.remove(part)
        _sync_parts(track)
        return None

    if op == "resize_part":
        try:
            new_length = float(v.get("length", part.length))
            new_start = v.get("start")
            new_start = float(new_start) if new_start is not None else None
        except (TypeError, ValueError):
            return f"resize_part length/start 非法：{v.get('length')!r}/{v.get('start')!r}"
        if not math.isfinite(new_length) or (new_start is not None and not math.isfinite(new_start)):
            return "resize_part length/start 必须有限"
        if new_length < 0 or (new_start is not None and new_start < 0):
            return "resize_part length/start 不能为负"
        mode = str(v.get("mode") or ("loop" if new_length > part.length else "crop"))
        if mode == "stretch":
            _, err = _linked_part_targets(score, c.track, part)
            if err:
                return err
            length = round(new_length, 6)
            start = part.start if new_start is None else round(new_start, 6)
            if (not math.isfinite(part.length) or part.length <= 0 or length <= 0
                    or not math.isfinite(start + length) or start + length <= start):
                return "resize_part stretch 需要有效的起点和正时长"
            # 段内坐标始终以新左缘为原点，左拉时不再额外平移音符。
            scaled = []
            for note in part.notes:
                left = round(note.start / part.length * length, 6)
                right = round(note.end / part.length * length, 6)
                if not (0 <= left < right <= length and start + left < start + right):
                    return "resize_part stretch 音符越界或时长过短"
                scaled.append(replace(note, start=left, end=right))
            part.start, part.length, part.notes = start, length, scaled
            _sync_parts(track)
            return _sync_linked_part_notes(score, c.track, part)
        if mode not in ("loop", "crop"):
            return f"resize_part mode 非法：{mode!r}（loop/crop/stretch）"
        notes = list(part.notes)
        # P86i：**先平移、后按长度裁**。以前先 `_crop_notes(new_length)` 再平移——
        # 左缘往右拖（trim-in）时 new_length 比旧长度短了 delta，右端 delta 内的音符
        # 会被「裁到新长度」这一步误删（画面：最右侧音符整片消失）。
        if new_start is not None and new_start != part.start:
            delta = new_start - part.start
            shifted: list[Note] = []
            for note in notes:
                ns, ne = note.start - delta, note.end - delta
                if ne <= 0:
                    continue
                shifted.append(replace(note, start=max(0.0, ns), end=ne))
            notes = shifted
            part.start = round(new_start, 6)
        if new_length > part.length and mode == "loop":
            notes, err = _loop_notes(notes, new_length)
            if err:
                return err
        else:
            notes = _crop_notes(notes, new_length)
        part.notes = notes
        part.length = round(new_length, 6)
        _sync_parts(track)
        return None

    return f"未知 Part op：{op!r}"


def _apply_set_notes(score: Score, track, c: EditCommand) -> str | None:
    """value = {notes: [...]}（或裸数组）；批量替换音符。

    - v.part（id/索引）存在：只替换该 Part；输入音符为 **part-local** 时间
    - 缺省：旧行为替换整轨绝对 notes（要求单默认 Part 或尚未迁移）
    """
    if str(getattr(track, "kind", "midi") or "midi") != "midi":
        return f"set_notes 只能写 MIDI 轨（track {c.track} kind={getattr(track, 'kind', 'midi')!r}）"
    v = c.value
    notes_raw = v.get("notes") if isinstance(v, dict) else v
    if isinstance(v, dict) and v.get("part", v.get("part_id")) is not None:
        ensure_parts(score)
        part, _, err = _part_ref(track, v.get("part", v.get("part_id")))
        if err:
            return err
        _, linked_error = _linked_part_targets(score, c.track, part)
        if linked_error:
            return linked_error
        notes, err = _parse_notes(notes_raw, "set_notes")
        if err:
            return err
        part.notes = notes
        part.length = max(float(part.length), max((float(n.end) for n in notes), default=0.0))
        _sync_parts(track)
        return _sync_linked_part_notes(score, c.track, part)
    if track.parts is not None and (len(track.parts) > 1 or
                                    (track.parts and float(track.parts[0].start) != 0.0)):
        return "set_notes 多 Part/偏移 Part 必须显式指定 part（id 或索引）"
    notes, err = _parse_notes(notes_raw, "set_notes")
    if err:
        return err
    if track.parts:
        _, linked_error = _linked_part_targets(score, c.track, track.parts[0])
        if linked_error:
            return linked_error
    track.assign_notes(notes)
    if track.parts:
        return _sync_linked_part_notes(score, c.track, track.parts[0])
    return None

