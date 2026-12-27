"""P132 · 从工程快照回听，正式导出、实时播放及工程混音状态均不变。"""
from __future__ import annotations

import copy
import json
import re
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from ..host.cache import StemStore
from ..host.device import write_wav

CACHE = Path(".preview-cache") / "auditions"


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


def audition(project, engine, data):
    directory = project.root / CACHE
    if directory.resolve() != project.root.resolve() / CACHE:
        raise ValueError("回听缓存不能指向其他目录")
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
    session = engine.load(score, base_dir=project.root)
    try:
        audio = engine.render(session, stereo=True, cache=StemStore(project.root))
    finally:
        session.close()
    sr = engine.samplerate
    duration = len(audio) / sr
    if auto and duration > 0:
        # 删除曲尾后，改动可能已经落在新版谱面以外，回听仍保留结尾衔接。
        ranges = [(min(start, duration - 1 / sr), end) for start, end in ranges]
    windows = [[0, duration]] if full else _windows(ranges, duration, 120 / (score.tempo or 120))
    # 仅回收本服务创建的旧片段，不清空工程目录或正在使用的文件。
    cutoff = time.time() - 24 * 3600
    for cached in directory.glob("*.wav"):
        try:
            if (re.fullmatch(r"[0-9a-f]{32}\.wav", cached.name) and not cached.is_symlink()
                    and cached.stat().st_mtime < cutoff):
                cached.unlink()
        except OSError:
            pass
    clips = []
    for start, end in windows:
        a, b = round(start * sr), round(end * sr)
        if a >= b:
            raise ValueError("回听区间为空")
        filename = uuid4().hex + ".wav"
        path = project.root / CACHE / filename
        write_wav(audio[a:b], path, samplerate=sr)
        clips.append({"start": a / sr, "end": b / sr, "duration": (b - a) / sr,
                      "file": str(path.resolve()),
                      "url": f"/api/projects/{quote(project.name, safe='')}/workbench/audition/{filename}"})
    return {"ok": True, "tracks": tracks or list(range(len(score.tracks))), "full": full,
            "project_rev": revision, "seq": seq, "clips": clips,
            "duration": sum(c["duration"] for c in clips)}
