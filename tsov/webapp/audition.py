"""P132 · 从工程快照回听，正式导出、实时播放及工程混音状态均不变。"""
from __future__ import annotations

import copy
import json
import math
from collections import Counter
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from ..host.cache import StemStore
from ..host.device import write_wav
from .audition_history import (HISTORY_DIR, cleanup_temporary_auditions, register_audition,
                               register_temporary_audition)

CACHE = HISTORY_DIR / "tmp"


def _edits(before, after, selected):
    """按重数比较音符，避免删音、移位和重复音在配对时丢失。"""
    def notes(data):
        return Counter((i, n["start"], n["end"], json.dumps(n, sort_keys=True))
                       for i, track in enumerate(data.get("tracks", []))
                       if not selected or i in selected for n in track.get("notes", []))

    old, new = notes(before), notes(after)
    return [(s, e) for _, s, e, _ in (old - new) + (new - old)]


def _windows(ranges, duration, pad):
    windows = []
    for start, end in sorted(ranges):
        if start >= duration:
            raise ValueError("回听位置超出工程")
        left, right = max(0, start - pad), min(duration, end + pad)
        if windows and left <= windows[-1][1]:
            windows[-1][1] = max(windows[-1][1], right)
        else:
            windows.append([left, right])
    if len(windows) > 16 or sum(b - a for a, b in windows) > 90:
        raise ValueError("改动范围较长，请分段指定 ranges，明确需要全曲时用 full=true")
    return windows


def _clip_windows(data, score, ranges, auto, duration, sr):
    full = data.get("full", False)
    exact = data.get("_exact") is True
    if exact:
        raw_ranges = data.get("ranges")
        if not isinstance(raw_ranges, list) or not raw_ranges:
            raise ValueError("精确回听需要 ranges")
        windows = []
        for pair in raw_ranges:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError("每处精确回听需给出起止秒")
            start, end = float(pair[0]), float(pair[1])
            if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
                raise ValueError("精确回听范围非法")
            windows.append([start, end])
        if len(windows) > 16 or sum(end - start for start, end in windows) > 90:
            raise ValueError("精确回听范围较长，请拆分试听")
    elif auto and duration > 0:
        # 删除曲尾后，改动可能已经落在新版谱面以外，回听仍保留结尾衔接。
        ranges = [(min(start, duration - 1 / sr), end) for start, end in ranges]
    if not exact:
        windows = [[0, duration]] if full else _windows(ranges, duration, 120 / (score.tempo or 120))
    return windows


def audition(project, engine, data):
    directory = project.root / CACHE
    if directory.resolve() != project.root.resolve() / CACHE:
        raise ValueError("回听缓存不能指向其他目录")
    cleanup_temporary_auditions(project)
    tracks = sorted(set(data.get("tracks", [])))
    with project._lock:
        score = copy.deepcopy(project.score)
        revision = project._rev
        journal = project.journal
        before = journal.snapshot_at(journal.cursor - 1) if journal.can_undo() else None
        seq = journal.entries[journal.cursor - 1]["seq"] if journal.can_undo() else None
    if any(i >= len(score.tracks) for i in tracks):
        raise ValueError("独听轨号超出工程")
    full = data.get("full", False)
    ranges = data.get("ranges")
    auto = not ranges and not full
    if not full and not ranges:
        ranges = _edits(before, score.to_dict(), tracks) if before else []
        if not ranges:
            # 纯混音改动、初次打开或无历史时选有声处，不自动传回全曲。
            onset = min((n.start for i, t in enumerate(score.tracks) if not tracks or i in tracks
                         for n in t.notes), default=0)
            ranges = [(onset, onset + 4)]
    if tracks:
        for i, track in enumerate(score.tracks):
            track.mute = i not in tracks
            track.solo = i in tracks
        for folder in score.folders.values():
            if isinstance(folder, dict):
                folder.update(mute=False, solo=False)
    from ..host.engine import HostEngine
    from ..host.preview_mix import cached_windows, preview_frames

    session = engine.load(score, base_dir=project.root)
    sr = engine.samplerate
    exact = data.get("_exact") is True
    chunks = None
    try:
        cache = StemStore(project.root)
        if not full and not exact and isinstance(engine, HostEngine):
            frames = preview_frames(session)
            if frames is not None:
                windows = _clip_windows(data, score, ranges, auto, frames / sr, sr)
                chunks = cached_windows(session, cache, windows, render_missing=True)
        if chunks is None:
            audio = engine.render(session, stereo=True, cache=cache)
            windows = _clip_windows(data, score, ranges, auto, len(audio) / sr, sr)
            chunks = [audio[round(a * sr):round(b * sr)] for a, b in windows]
    finally:
        session.close()
    directory.mkdir(parents=True, exist_ok=True)
    pending = []
    try:
        for (start, end), chunk in zip(windows, chunks, strict=True):
            a = round(start * sr)
            b = round(end * sr)
            target_frames = b - a
            if target_frames <= 0:
                raise ValueError("回听区间为空")
            filename = uuid4().hex + ".wav"
            path = directory / filename
            if exact and len(chunk) < target_frames:
                import numpy as np

                padding = np.zeros((target_frames - len(chunk), audio.shape[1]), dtype=audio.dtype)
                chunk = np.concatenate((chunk, padding), axis=0)
            pending.append({"start": a / sr, "end": b / sr, "duration": target_frames / sr,
                            "path": str(path.resolve())})
            write_wav(chunk, path, samplerate=sr)
    except Exception:
        for item in pending:
            try:
                Path(item["path"]).unlink(missing_ok=True)
            except OSError:
                pass
        raise
    actual_tracks = tracks or list(range(len(score.tracks)))
    try:
        record = register_audition(
            project,
            source=data.get("_source", "agent"),
            rendered_score=score,
            tracks=actual_tracks,
            track_names=[score.tracks[i].name for i in actual_tracks if i < len(score.tracks)],
            ranges=[[c["start"], c["end"]] for c in pending],
            revision=revision,
            seq=seq,
            comparison=data.get("_comparison"),
            files=pending,
        )
    except Exception:
        for item in pending:
            try:
                Path(item["path"]).unlink(missing_ok=True)
            except OSError:
                pass
        raise
    for item in pending:
        try:
            register_temporary_audition(project, item["path"])
            item["temporary_registered"] = True
        except (OSError, RuntimeError, ValueError):
            # Keep the user-facing clip, but do not delete it later without a valid registry entry.
            item["temporary_registered"] = False
    clips = [{
        "start": item["start"],
        "end": item["end"],
        "duration": item["duration"],
        "file": item["path"],
        "url": f"/api/projects/{quote(project.name, safe='')}/workbench/audition/{Path(item['path']).name}",
        "media_type": "audio/wav",
        "temporary_registered": item["temporary_registered"],
    } for item in pending]
    return {"ok": True, "tracks": tracks or list(range(len(score.tracks))), "full": full,
            "project_rev": revision, "seq": seq, "history_id": record["id"], "history": record,
            "clips": clips, "duration": sum(c["duration"] for c in clips)}
