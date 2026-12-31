"""音频轨与多 clip 音频片段编辑命令。"""

from __future__ import annotations

import re
import uuid
from pathlib import PurePosixPath

from ...core.score import Score, Track, ensure_parts
from ._types import EditCommand


def _audio_track_path_guard(rel: str) -> str | None:
    """音频相对路径护栏：非空 / 非绝对 / 无穿越 / 须在 audio/ 下。返回错误文本或 None。"""
    if not rel:
        return "音频路径为空"
    p = PurePosixPath(rel)
    if p.is_absolute() or ".." in p.parts or (p.parts and p.parts[0] != "audio"):
        return f"须为工程 audio/ 内相对路径：{rel!r}"
    return None


def _audio_default_name(rel: str) -> str:
    """从 file 生成缺省轨名：``audio/原曲-1a2b3c4d.flac`` → ``原曲``（去 8 位哈希后缀）。"""
    stem = PurePosixPath(rel).stem
    parts = stem.rsplit("-", 1)
    if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{8}", parts[1]):
        stem = parts[0]
    return (stem or "音频")[:64]



def _apply_add_audio_track(score: Score, c: EditCommand) -> str | None:
    """value = {file, offset?, name?}；追加一条音频轨（kind="audio"）。

    - file：工程内相对路径（须在 audio/ 下、不得穿越）——**文件存在性由宿主层运行时校验**
    - name 缺省 = file 去哈希后缀；与现有轨重名 → 自动加序号（2, 3, …）
    """
    v = c.value
    if not isinstance(v, dict):
        return "add_audio_track value 需 {file, offset?, name?}"
    rel = str(v.get("file") or "").strip().replace("\\", "/")
    err = _audio_track_path_guard(rel)
    if err:
        return f"add_audio_track {err}"
    try:
        offset = float(v.get("offset") or 0.0)
    except (TypeError, ValueError):
        return f"add_audio_track offset 非法：{v.get('offset')!r}"
    if offset < 0:
        return f"add_audio_track offset 不能为负：{offset}"
    name = str(v.get("name") or "").strip() or _audio_default_name(rel)
    if len(name) > 64:
        return "add_audio_track 名称过长（≤64 字符）"
    existing = {t.name for t in score.tracks}
    base, i = name, 2
    while name in existing:
        name = f"{base} {i}"
        i += 1
    score.tracks.append(Track(name=name, kind="audio", audio={"file": rel, "offset": round(offset, 6)}))
    ensure_parts(score)  # S3.1：新轨也带默认 Part（音频轨 parts 为空音符）
    return None


def _apply_set_audio_track(score: Score, track, c: EditCommand) -> str | None:
    """track = 索引；value = {offset?, file?}——只作用于音频轨（kind=="audio"）。

    E6：轨道已是 clip 形态时——offset/file 映射到唯一 clip（多 clip → 拒绝，请用 set_audio_clips）。
    """
    if str(getattr(track, "kind", "midi") or "midi") != "audio":
        return f"set_audio_track 只作用于音频轨（track {c.track} 是 MIDI 轨）"
    v = c.value
    if not isinstance(v, dict):
        return "set_audio_track value 需 {offset?, file?}"
    audio = dict(getattr(track, "audio", None) or {})
    if "clips" in audio:
        clips = track.audio_clips()
        if len(clips) != 1:
            return f"set_audio_track 该轨道为多 clip（{len(clips)} 条），请用 set_audio_clips"
        cl = dict(clips[0])
        changed = False
        if "offset" in v:
            try:
                off = float(v["offset"])
            except (TypeError, ValueError):
                return f"set_audio_track offset 非法：{v['offset']!r}"
            if off < 0:
                return f"set_audio_track offset 不能为负：{off}"
            cl["start"] = round(off, 6)
            changed = True
        if "file" in v:
            rel = str(v.get("file") or "").strip().replace("\\", "/")
            err = _audio_track_path_guard(rel)
            if err:
                return f"set_audio_track {err}"
            cl["file"] = rel
            changed = True
        if not changed:
            return "set_audio_track 无可改字段（offset / file）"
        track.audio = {"clips": [cl]}
        return None
    changed = False
    if "offset" in v:
        try:
            off = float(v["offset"])
        except (TypeError, ValueError):
            return f"set_audio_track offset 非法：{v['offset']!r}"
        if off < 0:
            return f"set_audio_track offset 不能为负：{off}"
        audio["offset"] = round(off, 6)
        changed = True
    if "file" in v:
        rel = str(v.get("file") or "").strip().replace("\\", "/")
        err = _audio_track_path_guard(rel)
        if err:
            return f"set_audio_track {err}"
        audio["file"] = rel
        changed = True
    if not changed:
        return "set_audio_track 无可改字段（offset / file）"
    track.audio = audio
    return None


# ---------------------------------------------------------------------------
# M-V8 E6 段1：音频编辑刀（clip 组整替 / 语义切分）
# ---------------------------------------------------------------------------


def _validate_clip(v: dict, idx: int) -> tuple[dict | None, str | None]:
    """单条 clip 字段校验 → (规范化 clip, 错误文本)。"""
    rel = str(v.get("file") or "").strip().replace("\\", "/")
    err = _audio_track_path_guard(rel)
    if err:
        return None, f"clips[{idx}] {err}"

    def _num(key: str, default: float, *, lo: float | None = None, hi: float | None = None) -> float:
        raw = v.get(key)
        if raw is None:
            val = default
        else:
            try:
                val = float(raw)
            except (TypeError, ValueError):
                raise ValueError(f"clips[{idx}] {key} 非法：{raw!r}") from None
        if lo is not None and val < lo:
            raise ValueError(f"clips[{idx}] {key} 越界（≥{lo}）：{val}")
        if hi is not None and val > hi:
            raise ValueError(f"clips[{idx}] {key} 越界（≤{hi}）：{val}")
        return val

    try:
        start = _num("start", 0.0, lo=0.0)
        src_offset = _num("src_offset", 0.0, lo=0.0)
        stretch = _num("stretch", 1.0, lo=0.5, hi=2.0)
        fade_in = _num("fade_in", 0.0, lo=0.0)
        fade_out = _num("fade_out", 0.0, lo=0.0)
        src_len = None
        if v.get("src_len") is not None:
            src_len = _num("src_len", 0.0, lo=1e-4)
    except ValueError as exc:
        return None, str(exc)
    clip_id = str(v.get("clip_id") or "").strip()
    if len(clip_id) > 64:
        return None, f"clips[{idx}] clip_id 过长（≤64 字符）"
    return (
        {
            "clip_id": clip_id,
            "file": rel,
            "start": round(start, 6),
            "src_offset": round(src_offset, 6),
            "src_len": None if src_len is None else round(src_len, 6),
            "stretch": round(stretch, 6),
            "fade_in": round(fade_in, 6),
            "fade_out": round(fade_out, 6),
        },
        None,
    )


def _apply_add_audio_clip(score: Score, track, c: EditCommand) -> str | None:
    """track=索引；value=单条 clip（字段同 set_audio_clips）——追加到该音频轨末尾（S4.2 多片段）。

    clip_id 缺省自动生成；不要求与已有 clip 时间不重叠（DAW 同轨叠放由渲染层决定优先级）。
    """
    if str(getattr(track, "kind", "midi") or "midi") != "audio":
        return f"add_audio_clip 只作用于音频轨（track {c.track} 是 MIDI 轨）"
    v = c.value
    if not isinstance(v, dict):
        return "add_audio_clip value 需 clip 对象"
    clip, err = _validate_clip(v, len(track.audio_clips()))
    if err:
        return f"add_audio_clip {err}"
    clips = track.audio_clips()
    if not clip["clip_id"]:
        clip["clip_id"] = uuid.uuid4().hex[:8]
    if any(x.get("clip_id") == clip["clip_id"] for x in clips):
        return f"add_audio_clip clip_id 重复：{clip['clip_id']!r}"
    clips.append(clip)
    track.audio = {"clips": clips}
    return None


def _apply_move_audio_clip_to_track(score: Score, track, c: EditCommand) -> str | None:
    """track=源轨；value={clip_id, target_track, start?}——音频 clip 跨音频轨移动（S3 残留）。

    同轨/不存在/目标非音频轨均拒绝；clip 保留 id/修剪/淡化/伸缩，start 给了则改时间线位置。
    """
    if str(getattr(track, "kind", "midi") or "midi") != "audio":
        return f"move_audio_clip_to_track 只作用于音频轨（track {c.track} 是 MIDI 轨）"
    v = c.value if isinstance(c.value, dict) else {}
    try:
        target = int(v.get("target_track"))
    except (TypeError, ValueError):
        return "move_audio_clip_to_track value 需 {clip_id, target_track}"
    if not (0 <= target < len(score.tracks)):
        return f"move_audio_clip_to_track target_track 越界：{target}"
    if target == c.track:
        return "move_audio_clip_to_track 目标轨与源轨相同"
    dst = score.tracks[target]
    if str(getattr(dst, "kind", "midi") or "midi") != "audio":
        return f"move_audio_clip_to_track 目标轨不是音频轨：track {target}"
    clip_id = str(v.get("clip_id") or "").strip()
    src_clips = track.audio_clips()
    idx = next((i for i, x in enumerate(src_clips) if x.get("clip_id") == clip_id), None)
    if idx is None:
        return f"move_audio_clip_to_track 源轨找不到 clip：{clip_id!r}"
    clip = dict(src_clips[idx])
    if v.get("start") is not None:
        try:
            start = float(v["start"])
        except (TypeError, ValueError):
            return f"move_audio_clip_to_track start 非法：{v.get('start')!r}"
        if start < 0:
            return f"move_audio_clip_to_track start 越界（≥0）：{start}"
        clip["start"] = round(start, 6)
    dst_clips = dst.audio_clips()
    if any(x.get("clip_id") == clip["clip_id"] for x in dst_clips):
        return f"move_audio_clip_to_track 目标轨已有同 id clip：{clip['clip_id']!r}"
    src_clips.pop(idx)
    dst_clips.append(clip)
    track.audio = {"clips": src_clips}
    dst.audio = {"clips": dst_clips}
    return None


def _apply_set_audio_clips(score: Score, track, c: EditCommand) -> str | None:
    """track=索引；value={clips:[…]}——整组替换音频轨 clip 列表（E6：切片/修剪/移动/淡化/伸缩统一原子落点）。

    clip = {clip_id?, file, start≥0, src_offset≥0, src_len(null=到文件尾,>0),
    stretch∈[0.5,2], fade_in≥0, fade_out≥0}；空数组 = 清空（静音轨）。
    """
    if str(getattr(track, "kind", "midi") or "midi") != "audio":
        return f"set_audio_clips 只作用于音频轨（track {c.track} 是 MIDI 轨）"
    v = c.value
    if not isinstance(v, dict) or not isinstance(v.get("clips"), list):
        return "set_audio_clips value 需 {clips: [...]}"
    out: list[dict] = []
    seen: set[str] = set()
    for i, item in enumerate(v["clips"]):
        if not isinstance(item, dict):
            return f"set_audio_clips clips[{i}] 需为对象"
        clip, err = _validate_clip(item, i)
        if err:
            return f"set_audio_clips {err}"
        if not clip["clip_id"]:
            clip["clip_id"] = uuid.uuid4().hex[:8]
        if clip["clip_id"] in seen:
            return f"set_audio_clips clip_id 重复：{clip['clip_id']!r}"
        seen.add(clip["clip_id"])
        out.append(clip)
    track.audio = {"clips": out}
    return None


def _apply_split_audio_clip(score: Score, track, c: EditCommand) -> str | None:
    """track=索引；value={clip_id, at}——时间线 at 秒处切分 clip（E6；接缝零间隙）。

    左段保留原 clip_id 与 fade_in、源区间 [src_offset, +Δ/k]；右段新 id、继承 fade_out、
    源区间顺移（已知 src_len 时按剩余收缩；null 保持「到文件尾」）。at 须 ∈ (start+1ms, end−1ms)（src_len=null 时仅校验下界）。
    """
    if str(getattr(track, "kind", "midi") or "midi") != "audio":
        return f"split_audio_clip 只作用于音频轨（track {c.track} 是 MIDI 轨）"
    v = c.value
    if not isinstance(v, dict):
        return "split_audio_clip value 需 {clip_id, at}"
    clip_id = str(v.get("clip_id") or "").strip()
    try:
        at = float(v.get("at"))
    except (TypeError, ValueError):
        return f"split_audio_clip at 非法：{v.get('at')!r}"
    clips = track.audio_clips()
    if clip_id:
        idx = next((i for i, cl in enumerate(clips) if cl["clip_id"] == clip_id), None)
    elif len(clips) == 1:  # UI 便捷：空 id = 唯一 clip（旧形态未迁移/单片段轨道）
        idx = 0
    else:
        return "split_audio_clip 多 clip 轨道须指定 clip_id"
    if idx is None:
        return f"split_audio_clip 未找到 clip：{clip_id!r}"
    cl = clips[idx]
    k = float(cl["stretch"]) or 1.0
    start = float(cl["start"])
    if at <= start + 0.001:
        return f"split_audio_clip 切点须在 clip 起点之后：at={at} start={start}"
    if cl["src_len"] is not None:
        end = start + float(cl["src_len"]) * k
        if at >= end - 0.001:
            return f"split_audio_clip 切点须在 clip 终点之前：at={at} end={end}"
    left_src = (at - start) / k
    left = dict(cl)
    left["src_len"] = round(left_src, 6)
    left["fade_out"] = 0.0
    right = dict(cl)
    right["clip_id"] = uuid.uuid4().hex[:8]
    right["start"] = round(at, 6)
    right["src_offset"] = round(float(cl["src_offset"]) + left_src, 6)
    if cl["src_len"] is not None:  # 已知长度：右段按剩余源区间收缩（null = 到文件尾，保持）
        right["src_len"] = round(float(cl["src_len"]) - left_src, 6)
    right["fade_in"] = 0.0
    clips[idx : idx + 1] = [left, right]
    track.audio = {"clips": clips}
    return None


def _apply_merge_audio_clips(score: Score, track: Track, c: EditCommand) -> str | None:
    """Glue consecutive clips. Keep contiguous source spans editable, otherwise print dry audio."""
    if track.kind != "audio":
        return "merge_audio_clips 只作用于音频轨"
    ids = c.value.get("clip_ids") if isinstance(c.value, dict) else None
    if (not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids)
            or len(set(ids)) != len(ids) or len(ids) < 2):
        return "请选择至少两个不同的音频片段"
    clips = sorted(track.audio_clips(), key=lambda item: item["start"])
    wanted = set(ids)
    positions = [i for i, item in enumerate(clips) if item["clip_id"] in wanted]
    if len(positions) != len(ids) or positions[-1] - positions[0] + 1 != len(ids):
        return "请选择同一轨上连续的音频片段"
    items = clips[positions[0]:positions[-1]+1]
    first, last = items[0], items[-1]

    def contiguous(a, b):
        length = a["src_len"]
        return (length is not None and a["file"] == b["file"] and a["stretch"] == b["stretch"]
                and not a["fade_out"] and not b["fade_in"]
                and abs(a["src_offset"] + length - b["src_offset"]) < 2e-6
                and abs(a["start"] + length * a["stretch"] - b["start"]) < 2e-6)

    if all(contiguous(a, b) for a, b in zip(items, items[1:])):
        length = None if last["src_len"] is None else round(
            last["src_offset"] + last["src_len"] - first["src_offset"], 6)
        merged = dict(first, src_len=length, fade_out=last["fade_out"])
    else:
        try:
            merged = _print_audio_clips(items)
        except (ValueError, OSError, RuntimeError, OverflowError, MemoryError) as exc:
            return f"合并音频失败：{exc}"
    clips[positions[0]:positions[-1]+1] = [merged]
    track.audio = {"clips": clips}
    return None


def _print_audio_clips(items: list[dict]) -> dict:
    from ..audio_source import AudioClipSource
    from ..editor_state import current_session
    import math
    import soundfile as sf

    session = current_session()
    if session is None:
        raise ValueError("跨素材合并需要工程上下文")
    folder = session.root / "audio"
    if folder.resolve() != folder:
        raise ValueError("音频目录须位于工程内")
    first = items[0]
    resolved = []
    for item in items:
        path = (session.root / item["file"]).resolve()
        if _audio_track_path_guard(item["file"]) or not path.is_relative_to(folder):
            raise ValueError("素材须位于工程 audio 目录内")
        resolved.append(dict(item, path=path, start=item["start"] - first["start"]))
    source = AudioClipSource(clips=resolved)
    rate = max(item["fsr"] for item in source.clips)
    frames = math.ceil(source.clip_end * rate)
    if not 0 < frames <= 64_000_000:
        raise ValueError("音频为空或跨度过大，请分段合并")
    data = source.render([], rate, frames)
    path = folder / f"glue-{uuid.uuid4().hex}.wav"
    with path.open("xb") as stream:
        session.created_audio.append(path)
        sf.write(stream, data, rate, format="WAV", subtype="FLOAT")
    return dict(first, file=f"audio/{path.name}", src_offset=0.0, src_len=None,
                stretch=1.0, fade_in=0.0, fade_out=0.0)
