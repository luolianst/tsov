"""P17. Resolve explicit note ranges, then prepare one atomic command batch."""
from __future__ import annotations

import math

from ..core.score import parse_time_signature
from .command import EditBatch


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("请输入有限数值")
    return value


def _index(value, size):
    if type(value) is not int or not 0 <= value < size:
        raise ValueError("索引越界")
    return value


def _interval(value, *, integer=False, minimum=0, maximum=86400):
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("范围需要两个端点")
    a, b = map(_number, value)
    if (integer and any(type(v) is not int for v in value)) or not minimum <= a <= b <= maximum:
        raise ValueError("范围非法")
    return a, b


def _list(value):
    if not isinstance(value, list) or not value:
        raise ValueError("选择不能为空")
    return value


def select(score, filters):
    tracks = list(dict.fromkeys(_index(i, len(score.tracks)) for i in _list(filters.get("tracks"))))
    if ("indices" in filters or "part_ids" in filters) and len(tracks) != 1:
        raise ValueError("按音符索引或片段 ID 选择时请指定一轨")
    if "seconds" in filters and "bars" in filters:
        raise ValueError("秒和小节范围只能选一种")
    start, end = 0, math.inf
    if "seconds" in filters:
        start, end = _interval(filters["seconds"])
    if "bars" in filters:
        a, b = _interval(filters["bars"], integer=True, minimum=1)
        num, den = parse_time_signature(score.time_signature)
        length = 240 * num / den / (score.tempo or 120)
        start, end = (a - 1) * length, b * length
    low, high = _interval(filters.get("pitch", [0, 127]), integer=True, maximum=127)
    result = {}
    for i in tracks:
        track = score.tracks[i]
        if track.kind != "midi":
            raise ValueError("只能选择 MIDI 轨")
        indices = None
        if "indices" in filters:
            indices = {_index(j, len(track.notes)) for j in _list(filters["indices"])}
        if "part_ids" in filters:
            ids = _list(filters["part_ids"])
            if any(not isinstance(k, str) for k in ids) or not set(ids) <= {p.id for p in track.parts or []}:
                raise ValueError("片段不存在")
            owners = [p.id for p in track.parts for _ in p.notes]
            owned = {j for j, pid in enumerate(owners) if pid in ids}
            indices = owned if indices is None else indices & owned
        chosen = [j for j,n in enumerate(track.notes) if (indices is None or j in indices)
                  and start <= n.start < end and low <= n.pitch_midi <= high]
        if chosen:
            result[i] = chosen
    parts = filters.get("part_ids", []) if set(filters) <= {"tracks", "part_ids"} else []
    if not result and not parts:
        raise ValueError("没有符合条件的音符")
    return result, [(tracks[0], pid) for pid in dict.fromkeys(parts)]


def _delta(score, args):
    if "beats" in args and "delta_seconds" in args:
        raise ValueError("请仅提供一种位移单位")
    if "beats" in args:
        return _number(args["beats"]) * 60 / (score.tempo or 120)
    return _number(args.get("delta_seconds", 0))


def part_batch(score, members, args):
    if not members:
        raise ValueError("请明确选择整段")
    op = args.get("part_action")
    batch = EditBatch("编辑音符段")
    delta = _delta(score, args)
    for i, pid in members:
        p = next(p for p in score.tracks[i].parts if p.id == pid)
        dest = _index(args.get("track", i), len(score.tracks))
        value = {"part": pid, "start": p.start + delta}
        if op == "delete":
            batch.add("delete_part", i, value={"part":pid})
        elif op == "move":
            if dest != i:
                value["target_track"] = dest
            batch.add("move_part" if dest == i else "move_part_to_track", i, value=value)
        elif op in ("copy", "linked_copy"):
            batch.add("copy_part", i, value=dict(value, target_track=dest, linked=op=="linked_copy"))
        else:
            raise ValueError("未知片段操作")
    return batch


def paste_batch(score, notes, args):
    at = _number(args.get("at"))
    if not 0 <= at <= 86400:
        raise ValueError("粘贴位置越界")
    first = min(notes)
    target = _index(args.get("track",first), len(score.tracks))
    origin = min(n["start"] for rows in notes.values() for n in rows)
    batch = EditBatch("粘贴音符")
    for i, rows in notes.items():
        ti = _index(target + i - first, len(score.tracks))
        local = [dict(n, start=n["start"]-origin, end=n["end"]-origin) for n in rows]
        batch.add("add_part", ti, value={"start":at, "notes":local})
    return batch


def _linked_targets(score, selected):
    """Apply a relative edit only once when both ends of a link are selected."""
    groups = score.meta.get("part_link_groups") or {}
    if not groups:
        return selected
    membership = {(m["track"], m["part_id"]): gid
                  for gid, members in groups.items() for m in members}
    owners = {}
    result = {}
    for i, indices in selected.items():
        offset = 0
        wanted = set(indices)
        for part in score.tracks[i].parts or []:
            local = {n for n in range(len(part.notes)) if offset + n in wanted}
            group = membership.get((i, part.id))
            if local and group is not None:
                if group in owners:
                    previous = owners[group]
                    if local != previous:
                        raise ValueError("同组关联片段选择不一致，请只编辑一个副本")
                    local = set()
                else:
                    owners[group] = local
            if local:
                result.setdefault(i, []).extend(offset + n for n in sorted(local))
            offset += len(part.notes)
    return result


def note_batch(score, selected, op, args):
    if not selected:
        raise ValueError("空片段请使用 edit_parts")
    batch = EditBatch("剪切音符" if op=="cut_notes" else "编辑选中音符")
    delta = _delta(score, args)
    shift = args.get("semitones", 0)
    if type(shift) is not int or not -127 <= shift <= 127:
        raise ValueError("移调需要整数半音")
    if "velocity" in args and not 0 <= _number(args["velocity"]) <= 1:
        raise ValueError("力度超出范围")
    for i, indices in _linked_targets(score, selected).items():
        if shift:
            batch.add("transpose", i, value={"indices": indices, "semitones": shift})
        for j in reversed(indices):
            if op == "cut_notes":
                batch.add("remove", i, j)
            else:
                if "velocity" in args:
                    batch.add("set_velocity", i, j, args["velocity"])
        if delta:
            batch.add("shift_notes", i, value={"indices":indices, "dtime":delta})
    if not len(batch):
        raise ValueError("缺少修改参数")
    return batch
