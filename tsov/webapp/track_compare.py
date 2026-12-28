"""P76-C5 · Compare a journal edit (or one contiguous agent round)."""
from __future__ import annotations

import copy
import math

from ..core.merge import three_way_merge
from ..core.score import Score, Track, parse_time_signature
from ..host.diff import diff_notes
from .audition import audition
from .helpers import project_state

ACTIONS = ("compare", "restore_track", "compare_audio")


def _pair(project, seq):
    j = project.journal
    active = j.entries[:j.cursor]
    if seq is not None and (type(seq) is not int or seq < 1):
        raise ValueError("无效历史编号")
    index = next((i for i in range(len(active)-1, -1, -1)
                  if (not active[i].get("stale") if seq is None else active[i]["seq"] == seq)), None)
    if index is None:
        raise RuntimeError("对比版本已离开撤销窗口")
    last = first = active[index]
    if last.get("stale"):
        raise RuntimeError("所选编辑已撤回")
    while index and first.get("round"):
        prev = active[index - 1]
        if (prev.get("round") != last["round"] or prev.get("stale")
                or prev["post"] != first["pre"]):
            break
        first = prev
        index -= 1
    a, b = j.load(first["pre"]), j.load(last["post"])
    if not a or not b:
        raise RuntimeError("缺少对比快照")
    return (Score.from_dict(a), Score.from_dict(b), last["seq"],
            f"{first['pre']}-{last['post']}")


def _bar_length(score):
    n, d = parse_time_signature(score.time_signature)
    return 240 * n / (score.tempo or 120) / d


def _summary(before, after):
    rows = []
    for i in range(max(len(before.tracks), len(after.tracks))):
        a = before.tracks[i] if i < len(before.tracks) else None
        b = after.tracks[i] if i < len(after.tracks) else None
        old, new = a.notes if a else [], b.notes if b else []
        if old == new:
            continue
        delta = diff_notes(old, new)
        if not delta.total:
            continue
        spans = []
        for score, notes in ((before, delta.removed + [o for o, _ in delta.changed]),
                             (after, delta.added + [n for _, n in delta.changed])):
            size = _bar_length(score)
            for note in notes:
                start = math.floor(note.start / size) + 1
                spans.append((start, max(start, math.ceil(note.end / size))))
        bars = []
        for start, end in sorted(spans):
            if bars and start <= bars[-1][1] + 1:
                bars[-1][1] = max(end, bars[-1][1])
            else:
                bars.append([start, end])
        rows.append({"track": i, "name": (b or a).name, "bars": bars,
                     "diff": delta.to_dict(), "exists": b is not None})
    return rows


def _restore(project, before, after, index):
    current = project.score
    for score in (before, after, current):
        if (len(score.tracks) != len(after.tracks) or index >= len(score.tracks)
                or score.tracks[index].name != after.tracks[index].name):
            raise RuntimeError("轨道结构已改变，请重新对比")
        groups = score.meta.get("part_link_groups") or {}
        if any(m["track"] == index for members in groups.values() for m in members):
            raise RuntimeError("该轨含关联片段，无法单独恢复")
    track = current.tracks[index]
    baseline = after.tracks[index]
    original = before.tracks[index]
    if (track.freeze or original.freeze or baseline.freeze
            or [p.id for p in track.parts or []] != [p.id for p in baseline.parts or []]):
        raise RuntimeError("该轨已冻结或存在后续修改，已保留当前内容")
    # Invert the selected track delta, retaining later independent fields such as pan.
    merged, conflicts = three_way_merge(baseline.to_dict(), track.to_dict(), original.to_dict())
    if conflicts:
        raise RuntimeError("该轨存在冲突的后续修改，已保留当前内容")
    target = copy.deepcopy(current)
    target.tracks[index] = Track.from_dict(merged)
    return project.apply_score(target, f"恢复轨道 {track.name}", expected_score=current.to_dict())


def compare(state, name, data, *, source="agent"):
    action = data.get("action")
    keys = {"action", "seq"}
    if action in ("restore_track", "compare_audio"):
        keys.update(("track", "token"))
        if action == "compare_audio":
            keys.update(("side", "range_index"))
    if action not in ACTIONS or set(data) - keys:
        raise ValueError("无效对比参数")
    project = state.get_project(name, activate=False)
    with project._lock:
        before, after, seq, token = _pair(project, data.get("seq"))
        rows = _summary(before, after)
        size = _bar_length(after)
        if action == "compare":
            return {"seq": seq, "token": token, "tracks": rows, "bar_seconds": size}
        if data.get("token") != token or data.get("seq") != seq:
            raise RuntimeError("对比版本已改变，请重新读取")
        idx = data.get("track")
        row = next((r for r in rows if r["track"] == idx), None)
        if type(idx) is not int or not row:
            raise ValueError("轨道未发生音符变化")
        if action == "restore_track":
            result = _restore(project, before, after, idx)
        else:
            which = data.get("range_index", 0)
            if type(which) is not int or not 0 <= which < len(row["bars"]) or data.get("side") not in ("A", "B"):
                raise ValueError("无效的试听范围或版本")
            lo, hi = row["bars"][which]
            start, end = (lo-1)*size, hi*size
            if end - start > 600:
                raise ValueError("对比区间超过十分钟")
            preview = copy.copy(project)
            preview.score = before if data["side"] == "A" else after
    if action == "restore_track":
        if not result.get("ok"):
            raise RuntimeError("、".join(result["errors"]))
        state.bus.publish(name, "state_updated", project_state(project))
        return result
    return audition(preview, state.engine(), {"ranges": [[start, end]], "_exact": True,
                                             "_source": source, "_comparison": f"{seq}-{data['side']}"})
