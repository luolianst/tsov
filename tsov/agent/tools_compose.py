"""tsov 作曲/工程工具集（M-V6：双任务工具链）——

voice_to_score / detect_key / create_track / write_notes / duplicate_bars /
set_track_mix / apply_effect / apply_pattern / analyze_levels / export_audio /
list_instrument_params / set_instrument_param / load_instrument_preset（批L VST3 参数/预设）

约定：
- 全部沿用 edit_score 的落盘约定：默认写 `<score 同目录>/agent-edited-score.json`
  （Web 端会话结束采纳 = 一个 commit；CLI 场景自行接续）
- 写谱坐标：bar（1 起）+ grid（16 分格序号，1 起；6/8 每小节 12 格）+ len（16 分格数）
  ——按 tempo/拍号换算秒，避免 LLM 手算秒数
- 音高可用 MIDI 号（pitch_midi）或音名（note: "E4"/"f#3"/"Bb2"，C4=60）
- 错误直接抛（ValueError/RuntimeError），由 agent 循环捕获成观测回喂
"""

from __future__ import annotations

import copy
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from ..core.notes import Note, Voice
from ..core.score import Instrument, Score, Track, parse_time_signature
from ..core.units import midi_to_hz
from ..host.command import EditBatch
from ..host.params import curve_specs
from .registry import ToolRegistry, ToolSpec

_NOTE_BASE = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _load(score_path: str) -> Score:
    with open(score_path, encoding="utf-8") as f:
        return Score.from_dict(json.load(f))


def _save(score: Score, out_path: str) -> str:
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(score.to_dict(), f, ensure_ascii=False, indent=2)
    return out_path


def _out_path(args: dict, score_path: str) -> str:
    return args.get("output") or str(Path(score_path).parent / "agent-edited-score.json")


def _check_render_control(args: dict, stage: str) -> None:
    """尊重 MCP 的取消位与总预算（worker 线程可在工具边界尽快退出）。"""
    cancel_event = args.get("_cancel_event")
    is_set = getattr(cancel_event, "is_set", None)
    if callable(is_set) and is_set():
        raise RuntimeError(f"MCP 渲染已取消（{stage}）")
    deadline = args.get("_deadline")
    if deadline is not None:
        try:
            expired = time.monotonic() >= float(deadline)
        except (TypeError, ValueError):
            expired = False
        if expired:
            if callable(is_set):
                cancel_event.set()
            raise TimeoutError(f"MCP 渲染预算耗尽（{stage}）")


def _render_control_kwargs(fn, args: dict) -> dict:
    """只向真正声明了 cancel_event/deadline 的渲染函数传控制参数。"""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    out = {}
    for keyword, arg_key in (("cancel_event", "_cancel_event"), ("deadline", "_deadline")):
        if (keyword in params or accepts_kwargs) and args.get(arg_key) is not None:
            out[keyword] = args[arg_key]
    return out


def _render_with_controls(fn, args: dict, *fn_args, **kwargs):
    """调用渲染函数，并兼容尚未支持取消参数的单测/旧实现。"""
    kwargs.update(_render_control_kwargs(fn, args))
    return fn(*fn_args, **kwargs)


def _started_vst_worker():
    """取已存在的全局 worker；真实 get_worker 不会因查询状态而被意外拉起。"""
    from ..host import vst_worker

    getter = getattr(vst_worker, "get_worker", None)
    current = getattr(vst_worker, "_GLOBAL", None)
    if not callable(getter):
        return current
    if current is None and getattr(getter, "__module__", "") == vst_worker.__name__:
        return None
    try:
        return getter()
    except Exception:  # noqa: BLE001 - 诊断/等待路径不得吞掉已完成的打开动作
        return current


def _same_path(left, right) -> bool:
    if left is None or right is None:
        return False
    try:
        return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(Path(right).resolve()))
    except (OSError, ValueError):
        return str(left) == str(right)


_LIVE_WEB_URL_DEFAULT = "http://127.0.0.1:8790"


def _live_proxy_enabled() -> bool:
    raw = str(os.environ.get("TSOV_MCP_DISABLE_LIVE_PROXY", "") or "").strip().lower()
    return raw in ("", "0", "false", "no", "off")


def _live_web_url(web_url: str | None = None) -> str:
    return str(
        web_url
        or os.environ.get("TSOV_WEB_URL")
        or _LIVE_WEB_URL_DEFAULT
    ).strip().rstrip("/")


def _live_http_detail(body: str) -> str:
    text = str(body or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return text[:300]
    if isinstance(parsed, dict):
        detail = parsed.get("detail") or parsed.get("error") or parsed.get("message")
        if detail:
            return str(detail)[:300]
    return text[:300]


def _live_json_request(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    timeout: float = 0.5,
) -> dict:
    """Call the local Web live API without importing Webapp into the agent layer."""

    body = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(str(url), data=body, headers=headers, method=str(method).upper())
    host = (urllib.parse.urlsplit(str(url)).hostname or "").lower()
    handlers = []
    if host in ("127.0.0.1", "localhost", "::1"):
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=max(0.05, float(timeout))) as resp:
            status = int(getattr(resp, "status", 0) or 0)
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            raw_error = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - error body is best effort
            raw_error = ""
        detail = _live_http_detail(raw_error)
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(f"HTTP {int(exc.code)}{suffix}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"web live unavailable: {exc.reason}") from exc
    except (OSError, TimeoutError, ValueError) as exc:
        raise RuntimeError(f"web live unavailable: {type(exc).__name__}: {exc}") from exc

    if status != 200:
        raise RuntimeError(f"HTTP {status}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("web live returned non-JSON response") from exc
    if not isinstance(data, dict):
        raise RuntimeError("web live returned non-object JSON")
    return data


def _probe_live_sidecar(
    project_name: str,
    *,
    web_url: str | None = None,
) -> tuple[dict | None, str | None]:
    """Probe the matching Web live sidecar; unavailable/other project stays silent."""

    project = str(project_name or "").strip()
    if not project or not _live_proxy_enabled():
        return None, None
    query = urllib.parse.urlencode({"project": project})
    url = f"{_live_web_url(web_url)}/api/live/status?{query}"
    try:
        status = _live_json_request(url, timeout=0.5)
    except Exception:  # noqa: BLE001 - normal MCP-only mode has no Web server
        return None, "web live unavailable"
    if status.get("running") is not True or str(status.get("project") or "") != project:
        return None, None
    if status.get("graph_compatible") is True:
        return status, None
    reason = str(status.get("graph_incompatible_reason") or "graph incompatible").strip()
    return None, reason or "graph incompatible"


def _live_fallback_note(reason: str) -> str:
    text = " ".join(str(reason or "live proxy unavailable").split())
    return (
        f"\n\n[offline fallback: {text}]"
        f"（未复用实时宿主：{text}，已自动回退离线渲染）"
    )


def _live_request_timeout(args: dict, default: float = 180.0) -> float:
    timeout = max(0.05, float(default))
    deadline = args.get("_deadline")
    if deadline is not None:
        try:
            timeout = min(timeout, max(0.05, float(deadline) - time.monotonic()))
        except (TypeError, ValueError):
            pass
    return timeout


def _live_bounce(
    project_name: str,
    *,
    out_wav: str,
    stems_dir: str | None = None,
    start: float = 0.0,
    duration: float | None = None,
    bit_depth: int = 16,
    tracks: list[int] | None = None,
    timeout: float = 180.0,
    web_url: str | None = None,
) -> dict:
    project = urllib.parse.quote(str(project_name), safe="")
    url = f"{_live_web_url(web_url)}/api/projects/{project}/live/bounce"
    result = _live_json_request(
        url,
        method="POST",
        payload={
            "out_wav": str(out_wav),
            "stems_dir": None if stems_dir is None else str(stems_dir),
            "start": float(start),
            "duration": None if duration is None else float(duration),
            "bit_depth": int(bit_depth),
            "tracks": None if tracks is None else [int(track) for track in tracks],
        },
        timeout=timeout,
    )
    if result.get("ok") is not True:
        raise RuntimeError(str(result.get("error") or result.get("reason") or "live bounce failed"))
    return result


def _proxy_live_open_editor(
    project_name: str,
    track: int,
    *,
    wait_close: bool,
    timeout: float,
    web_url: str | None = None,
) -> tuple[dict | None, str | None]:
    """Open through the Web-owned sidecar. ``None`` means no matching live host."""

    status, reason = _probe_live_sidecar(project_name, web_url=web_url)
    if status is None:
        return None, reason
    project = urllib.parse.quote(str(project_name), safe="")
    url = f"{_live_web_url(web_url)}/api/projects/{project}/live/open-editor"
    result = _live_json_request(
        url,
        method="POST",
        payload={
            "track": int(track),
            "fx": None,
            "wait_close": bool(wait_close),
            "sync_wait": bool(wait_close),
            "timeout": max(0.0, float(timeout)),
        },
        timeout=max(5.0, float(timeout) + 5.0),
    )
    if result.get("ok") is False:
        raise RuntimeError(str(result.get("error") or result.get("reason") or "live editor failed"))
    return result, None


def _live_bounce_parameter_reason(args: dict, status: dict, score: Score) -> str | None:
    try:
        bit_depth = int(args.get("bit_depth", 16))
    except (TypeError, ValueError):
        return f"unsupported bit depth: {args.get('bit_depth')!r}"
    if bit_depth not in (16, 24, 32):
        return f"unsupported bit depth: {bit_depth}"

    requested_sr = args.get("sample_rate")
    if requested_sr is not None:
        try:
            sr = int(requested_sr)
            live_sr = int(round(float(status.get("sample_rate"))))
        except (TypeError, ValueError):
            return f"invalid sample rate: {requested_sr!r}"
        if sr != live_sr:
            return f"sample rate {sr} != live {live_sr}"

    channels = args.get("channels")
    if channels is not None:
        try:
            channel_count = int(channels)
        except (TypeError, ValueError):
            return f"invalid channel count: {channels!r}"
        if channel_count != 2:
            return f"channel count {channel_count} != live stereo"

    raw_tracks = args.get("tracks")
    if raw_tracks is not None:
        try:
            track_filter = [int(track) for track in raw_tracks]
        except (TypeError, ValueError):
            return "invalid live track filter"
        expected = list(range(len(score.tracks)))
        if track_filter != expected:
            return "track filter is not the full live graph"
    return None


def _live_output_allowed(path: Path, score_path: str, args: dict) -> bool:
    try:
        target = path.resolve()
        project_root = (
            Path(str(args["_project_root"]))
            if args.get("_project_root")
            else Path(str(score_path)).resolve().parent
        ).resolve()
        if target == project_root or project_root in target.parents:
            return True
        repo_root = Path(str(args["_repo_root"])).resolve() if args.get("_repo_root") else None
        output_root = (
            Path(str(args["_output_root"])).resolve()
            if args.get("_output_root")
            else (repo_root / "output" if repo_root is not None else None)
        )
        return bool(
            output_root is not None
            and (target == output_root or output_root in target.parents)
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _dbfs_to_linear(value) -> float:
    try:
        db = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(db) or db <= -144.0:
        return 0.0
    return float(10.0 ** (db / 20.0))


def _live_warning_stem_peaks(score: Score, result: dict) -> dict[int, float]:
    any_solo = any(bool(getattr(track, "solo", False)) for track in score.tracks)
    out: dict[int, float] = {}
    for item in result.get("stems") or []:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("track"))
        except (TypeError, ValueError):
            continue
        if not (0 <= index < len(score.tracks)):
            continue
        track = score.tracks[index]
        if bool(getattr(track, "mute", False)):
            continue
        if any_solo and not bool(getattr(track, "solo", False)):
            continue
        out[index] = _dbfs_to_linear(item.get("peak_dbfs"))
    return out


def _wav_window_rms_dbfs(path: Path, sample_rate: int, window_sec: float) -> float:
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as handle:
        channels = int(handle.getnchannels())
        width = int(handle.getsampwidth())
        frame_rate = int(handle.getframerate())
        frames = int(handle.getnframes())
        raw = handle.readframes(frames)
    if channels <= 0 or frames <= 0:
        raise ValueError(f"live stem has no audio: {path}")
    if width == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 3:
        packed = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        values = (
            packed[:, 0].astype(np.int32)
            | (packed[:, 1].astype(np.int32) << 8)
            | (packed[:, 2].astype(np.int32) << 16)
        )
        values = np.where(values & 0x800000, values - 0x1000000, values)
        samples = values.astype(np.float32) / 8388608.0
    elif width == 4:
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float64) / 2147483648.0
    else:
        raise ValueError(f"unsupported live stem bit depth: {width * 8}")
    audio = samples.reshape(-1, channels).mean(axis=1)
    rate = frame_rate or int(sample_rate)
    size = max(1, int(float(window_sec) * rate))
    count = max(1, len(audio) // size)
    rms = max(
        float(np.sqrt(np.mean(audio[index * size:(index + 1) * size] ** 2)))
        for index in range(count)
    )
    return 20.0 * math.log10(max(rms, 1e-12))


def _bar_grid_sec(score: Score) -> tuple[float, int, float]:
    """(每小节秒数, 每小节16分格数, 每格秒数)——按 tempo/拍号。"""
    num, den = parse_time_signature(score.time_signature)
    bar_sec = (60.0 / float(score.tempo or 120.0)) * (4.0 * num / den)
    gpb = max(1, int(round(num * 16 / den)))
    return bar_sec, gpb, bar_sec / gpb


def _resolve_track(score: Score, track) -> int:
    if track is None:
        return 0
    s = str(track).strip()
    if isinstance(track, int) or s.lstrip("+-").isdigit():
        idx = int(s)
        if 0 <= idx < len(score.tracks):
            return idx
        raise ValueError(f"track 越界：{track!r}（共 {len(score.tracks)} 条）")
    for i, tr in enumerate(score.tracks):
        if tr.name == s:
            return i
    raise ValueError(f"找不到轨道：{track!r}（现有：{[t.name for t in score.tracks]}）")


def note_name_to_midi(name: str) -> int | None:
    """'E4' / 'f#3' / 'Bb2' → MIDI 号（C4=60）；解析失败 None。"""
    s = str(name).strip().lower().replace("♯", "#").replace("♭", "b")
    m = re.fullmatch(r"([a-g])([#b]?)(-?\d+)", s)
    if not m:
        return None
    semi = _NOTE_BASE[m.group(1)] + (1 if m.group(2) == "#" else -1 if m.group(2) == "b" else 0)
    return (int(m.group(3)) + 1) * 12 + semi


def _pitch_of(spec: dict) -> int:
    if "pitch_midi" in spec:
        pm = int(spec["pitch_midi"])
    elif "note" in spec or "pitch" in spec:
        raw = spec["note"] if "note" in spec else spec["pitch"]
        if isinstance(raw, int) and not isinstance(raw, bool):
            pm = raw
        elif isinstance(raw, str) and raw.strip().lstrip("+-").isdigit():
            pm = int(raw.strip())
        else:
            pm = note_name_to_midi(raw)
            if pm is None:
                raise ValueError(f"无法解析音名：{raw!r}（形如 E4 / f#3 / Bb2）")
    else:
        raise ValueError("音符需要 pitch_midi 或 note 之一")
    if not (0 <= pm <= 127):
        raise ValueError(f"pitch 越界：{pm}")
    return pm


def _make_note(pm: int, start: float, end: float, vel: float) -> Note:
    return Note(start=round(start, 6), end=round(end, 6), pitch_midi=pm, pitch_hz=midi_to_hz(pm),
                velocity=round(max(0.0, min(1.0, float(vel))), 3), confidence=0.9)


def _track_line(score: Score) -> str:
    return "；".join(f"[{i}]{t.name}({t.instrument.program or 'piano'},{len(t.notes)}音)" for i, t in enumerate(score.tracks))


def _commit_batch(args: dict, score: Score, batch: EditBatch) -> tuple[Score, str]:
    """执行命令批次；任一命令失败则整批不落盘，避免工具层半改状态。"""
    new_score, result = batch.apply(score)
    if not result.ok:
        details = "；".join(result.errors) or "未知命令层错误"
        raise ValueError(f"命令层拒绝：{details}")
    return new_score, _save(new_score, _out_path(args, args["score_path"]))


def _part_gate(track: Track, requested, action: str) -> None:
    """与 set_notes 对齐：多 Part / 偏移 Part 未显式指定目标时拒绝写入。"""
    if requested is None and track.parts is not None and (
        len(track.parts) > 1
        or (len(track.parts) == 1 and float(track.parts[0].start) != 0.0)
    ):
        raise ValueError(
            f"{action}：该轨是多 Part 或偏移 Part，必须显式指定 part（id 或索引）或先合并 Part"
        )


def _resolve_part(track: Track, value):
    parts = track.parts or []
    if isinstance(value, bool) or value is None:
        raise ValueError("part 需为 Part id 或轨道内索引")
    if isinstance(value, int) or (isinstance(value, str) and value.lstrip("-").isdigit()):
        idx = int(value)
        if not (0 <= idx < len(parts)):
            raise ValueError(f"part 索引越界：{idx}（共 {len(parts)} 个）")
        return parts[idx]
    pid = str(value)
    for part in parts:
        if part.id == pid:
            return part
    raise ValueError(f"part 不存在：{pid!r}")


def _set_notes_command(batch: EditBatch, track: int, notes: list[Note], part=None) -> None:
    value: dict = {"notes": [note.to_dict() for note in notes]}
    if part is not None:
        value["part"] = part
    batch.add("set_notes", track=track, value=value)


def _bar_to_sec(score: Score, bar: int, *, grid=None, beat=None) -> float:
    """音乐坐标 → 秒；bar/beat/grid 均从 1 起，grid 为 16 分格且允许小数。"""
    try:
        bar_int = int(bar)
        valid_bar = not isinstance(bar, bool) and float(bar) == bar_int
    except (TypeError, ValueError):
        valid_bar = False
    if not valid_bar or bar_int < 1:
        raise ValueError(f"bar 需为 ≥1 的整数：{bar!r}")
    bar = bar_int
    if grid is not None and beat is not None:
        raise ValueError("grid 与 beat 互斥，只能指定一个")
    num, den = parse_time_signature(score.time_signature)
    beat_count = 4.0 * num / den
    bar_sec = (60.0 / float(score.tempo or 120.0)) * beat_count
    if grid is not None:
        try:
            g = float(grid)
        except (TypeError, ValueError):
            raise ValueError(f"grid 非法：{grid!r}") from None
        gpb = 4.0 * beat_count
        if not math.isfinite(g) or not (1.0 <= g <= gpb + 1e-9):
            raise ValueError(f"grid 需在 1..{gpb:g}（16 分格，支持小数）：{grid!r}")
        offset = (g - 1.0) * (bar_sec / gpb)
    elif beat is not None:
        try:
            b = float(beat)
        except (TypeError, ValueError):
            raise ValueError(f"beat 非法：{beat!r}") from None
        if not math.isfinite(b) or not (1.0 <= b <= beat_count + 1e-9):
            raise ValueError(f"beat 需在 1..{beat_count:g}：{beat!r}")
        offset = (b - 1.0) * (60.0 / float(score.tempo or 120.0))
    else:
        offset = 0.0
    return (bar - 1) * bar_sec + offset


def _range_bars_to_sec(score: Score, bar_range) -> tuple[float, float]:
    if not isinstance(bar_range, (list, tuple)) or len(bar_range) != 2:
        raise ValueError("bar_range 需为 [start_bar, end_bar]")
    start, end = bar_range
    try:
        start_int, end_int = int(start), int(end)
        valid = (
            not any(isinstance(v, bool) for v in (start, end))
            and float(start) == start_int
            and float(end) == end_int
        )
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("bar_range 的小节号需为整数")
    start, end = start_int, end_int
    if start < 1 or end < start:
        raise ValueError(f"bar_range 非法：{bar_range!r}")
    num, den = parse_time_signature(score.time_signature)
    bar_sec = (60.0 / float(score.tempo or 120.0)) * (4.0 * num / den)
    return (start - 1) * bar_sec, end * bar_sec


def _midi_repo_root(args: dict) -> Path:
    """MIDI 导入路径护栏的仓库根；MCP 传真实 store 根，CLI 用本仓根。"""
    raw = args.get("_repo_root")
    return Path(raw).resolve() if raw else Path(__file__).resolve().parents[2]


def _resolve_midi_source(args: dict) -> Path:
    """解析并校验仓库内 MIDI 文件（扩展名、大小、存在性、路径穿越）。"""
    from ..host.project import MIDI_EXTS, MIDI_MAX_BYTES

    raw = str(args.get("midi_path") or "").strip()
    if not raw:
        raise ValueError("midi_path 必填")
    root = _midi_repo_root(args)
    candidate = Path(raw)
    path = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"midi_path 越出仓库范围：{raw!r}（仓库根 {root}）")
    if not path.is_file():
        raise FileNotFoundError(f"MIDI 源文件不存在：{path}")
    ext = path.suffix.lower()
    if ext not in MIDI_EXTS:
        raise ValueError(
            f"不支持的 MIDI 扩展名：{ext!r}（支持 {', '.join(sorted(MIDI_EXTS))}）"
        )
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f"MIDI 文件为空：{path}")
    if size > MIDI_MAX_BYTES:
        raise ValueError(
            f"MIDI 文件过大：{size / 1e6:.1f}MB（上限 {MIDI_MAX_BYTES / 1e6:.0f}MB）"
        )
    return path


def _shift_import_notes(notes: list[Note], offset: float, part_start: float = 0.0) -> list[Note]:
    """按工程小节偏移并转为目标落点坐标；Part 目标进一步转 part-local。"""
    out: list[Note] = []
    for note in notes:
        shifted = copy.deepcopy(note)
        start = float(note.start) + offset - part_start
        end = float(note.end) + offset - part_start
        if start < -1e-9 or end <= 0:
            raise ValueError(
                f"导入音符位于 Part 起点之前（Part start={part_start:.6f}s，"
                f"音符 {float(note.start) + offset:.6f}s）"
            )
        shifted.start = round(max(0.0, start), 6)
        shifted.end = round(end, 6)
        out.append(shifted)
    return out


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------


def tool_voice_to_score(args: dict) -> str:
    """Voice JSON（transcribe 产物）→ Score JSON（单轨 piano，tempo 取 Voice.bpm）。"""
    vp = Path(args["voice_path"])
    if not vp.is_file():
        raise FileNotFoundError(str(vp))
    voice = Voice.from_dict(json.loads(vp.read_text(encoding="utf-8")))
    if not voice.notes:
        raise ValueError(f"Voice 里没有音符：{vp}")
    track = Track(name="melody", instrument=Instrument(backend="fluidsynth", program="piano", volume=0.8),
                  notes=voice.notes)
    score = Score(title=str(args.get("title") or vp.stem), tempo=float(voice.bpm or 120.0),
                  key_candidates=[], tracks=[track], meta={"source": "voice_to_score", "voice": str(vp)})
    out = _save(score, _out_path(args, str(vp)))
    t_end = max(n.end for n in voice.notes)
    return (f"已写回：{out}（单轨 piano；tempo={score.tempo:.1f} notes={len(voice.notes)} 时长 {t_end:.2f}s；"
            f"后续以本文件继续编辑，会话结束 Web 端会采纳）")


def tool_detect_key(args: dict) -> str:
    """重算调性候选（scale-fit；基于音高分布 + 主音权重）。"""
    from ..core.key import detect_key

    score = _load(args["score_path"])
    ti = _resolve_track(score, args.get("track"))
    notes = score.tracks[ti].notes
    cands = detect_key(notes)
    if not cands:
        return f"track[{ti}] {score.tracks[ti].name}：音符不足（{len(notes)} 音），无法判定调性"
    return f"track[{ti}] {score.tracks[ti].name}（{len(notes)} 音）调性候选：" + \
        "、".join(f"{c.key}({c.confidence:.2f})" for c in cands)


def tool_create_track(args: dict) -> str:
    """新增音轨（GM 音色名限定，未知名直接报错——防静默回落钢琴）。"""
    from ..midi.export import GM_PROGRAMS

    score = _load(args["score_path"])
    program = str(args.get("program") or "piano").strip().lower()
    if program not in GM_PROGRAMS:
        raise ValueError(f"未知音色名 {program!r}；可用：{sorted(GM_PROGRAMS)}")
    name = str(args.get("name") or program)
    volume = float(args.get("volume", 0.8))
    new_index = len(score.tracks)
    batch = EditBatch(label="create_track").add(
        "add_track", value={"name": name, "unique": True}
    ).add(
        "set_instrument", track=new_index, value={"program": program}
    ).add(
        "set_track_mix", track=new_index, value={"volume": volume}
    )
    if args.get("bus") is not None:
        batch.add("set_track_mix", track=new_index, value={"bus": str(args["bus"])})
    if args.get("folder") is not None:
        batch.add("set_track_folder", track=new_index, value={"folder": str(args["folder"])})
    score, out = _commit_batch(args, score, batch)
    actual = score.tracks[new_index]
    route = f" bus={actual.bus}" if actual.bus != "master" else ""
    folder = f" folder={actual.folder!r}" if actual.folder else ""
    return (
        f"已新增 track[{new_index}] name={actual.name!r} program={program}{route}{folder}；"
        f"现有：{_track_line(score)} ｜ 写回：{out}"
    )


def _resolve_velocity_scale(parsed: list[tuple[int, float, float, dict]]) -> float:
    """判定整批音符力度刻度：任一显式值 > 1.0 → 按 MIDI 0..127 归一化（/127.0）；否则维持 0..1。"""
    explicit: list[float] = []
    for idx, (_bar, _grid, _ln, spec) in enumerate(parsed):
        raw = spec.get("velocity")
        if raw is None:
            continue
        try:
            v = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"第 {idx} 音 velocity 非法：{raw!r}") from exc
        if not math.isfinite(v) or v < 0.0 or v > 127.0:
            raise ValueError(f"第 {idx} 音 velocity 越界：{raw!r}（支持 0.0–1.0 或 MIDI 0–127）")
        explicit.append(v)
    return 127.0 if any(v > 1.0 for v in explicit) else 1.0


def _parse_notes_input(args: dict) -> list[dict]:
    """解析 write_notes 输入：兼容 notes（对象/紧凑列表）与 compact 文本（bar,grid,len,pitch[,vel];…）。"""
    out: list[dict] = []
    notes_in = args.get("notes")
    if notes_in is not None:
        if not isinstance(notes_in, list):
            raise ValueError("notes 需为数组")
        for i, item in enumerate(notes_in):
            if isinstance(item, dict):
                out.append(item)
            elif isinstance(item, (list, tuple)) and 4 <= len(item) <= 5:
                spec: dict = {"bar": item[0], "grid": item[1], "len": item[2], "note": item[3]}
                if len(item) == 5 and item[4] not in (None, ""):
                    spec["velocity"] = item[4]
                out.append(spec)
            else:
                raise ValueError(f"第 {i} 个音符格式错（需对象或 4–5 元组）：{item!r}")

    compact = args.get("compact")
    if compact is not None and str(compact).strip():
        raw_text = str(compact).replace("\r\n", "\n").replace("\r", "\n")
        tokens = [seg.strip() for chunk in raw_text.split("\n") for seg in chunk.split(";") if seg.strip()]
        for j, seg in enumerate(tokens):
            parts = [p.strip() for p in seg.split(",")]
            if len(parts) not in (4, 5):
                raise ValueError(
                    f"compact 第 {j} 条格式错（需 bar,grid,len,pitch[,velocity]）：{seg!r}"
                )
            spec = {"bar": parts[0], "grid": parts[1], "len": parts[2], "note": parts[3]}
            if len(parts) == 5 and parts[4] != "":
                spec["velocity"] = parts[4]
            out.append(spec)

    if not out:
        raise ValueError("notes / compact 不能为空（至少提供 notes 数组或 compact 音符串）")
    return out


def tool_write_notes(args: dict) -> str:
    """按小节网格写音符；支持跨小节长音、8T/16T 与 Part-local 写入。"""
    score = _load(args["score_path"])
    ti = _resolve_track(score, args.get("track", 0))
    notes_in = _parse_notes_input(args)
    mode = str(args.get("mode", "append")).lower()
    if mode not in ("append", "replace"):
        raise ValueError(f"mode 只支持 append/replace：{mode!r}")
    subdiv = str(args.get("subdiv", "16")).upper()
    if subdiv not in ("16", "8T", "16T"):
        raise ValueError(f"subdiv 只支持 16 / 8T / 16T：{subdiv!r}")
    tr = score.tracks[ti]
    part_ref = args.get("part")
    _part_gate(tr, part_ref, "write_notes")
    part = _resolve_part(tr, part_ref) if part_ref is not None else None
    part_start = float(part.start) if part is not None else 0.0
    num, den = parse_time_signature(score.time_signature)
    beat_count = 4.0 * num / den
    bar_sec = (60.0 / float(score.tempo or 120.0)) * beat_count
    multiplier = {"16": 4.0, "8T": 3.0, "16T": 6.0}[subdiv]
    subdiv_count = beat_count * multiplier
    grid_sec = bar_sec / subdiv_count
    parsed: list[tuple[int, float, float, dict]] = []
    for i, spec in enumerate(notes_in):
        try:
            bar_raw = spec["bar"]
            if isinstance(bar_raw, bool) or int(bar_raw) != float(bar_raw):
                raise ValueError
            bar = int(bar_raw)
            grid = float(spec["grid"])
            ln = float(spec.get("len", 2))
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"第 {i} 个音符缺 bar/grid（或格式错）：{spec!r}") from None
        if bar < 1:
            raise ValueError(f"第 {i} 音 bar 需 ≥1：{bar}")
        if not math.isfinite(grid) or not (1 <= grid <= subdiv_count + 1e-9):
            raise ValueError(
                f"第 {i} 音 grid 需在 1..{subdiv_count:g}"
                f"（本工程 {subdiv} 网格）：{grid}"
            )
        if not math.isfinite(ln) or ln <= 0:
            raise ValueError(f"第 {i} 音 len 需 >0（可跨小节）：{ln}")
        parsed.append((bar, grid, ln, spec))
    vel_div = _resolve_velocity_scale(parsed)

    new_notes: list[Note] = []
    abs_starts: list[float] = []
    abs_ends: list[float] = []
    for bar, grid, ln, spec in parsed:
        pm = _pitch_of(spec)
        abs_start = (bar - 1) * bar_sec + (grid - 1.0) * grid_sec
        abs_end = abs_start + ln * grid_sec
        raw_vel = spec.get("velocity")
        vel = 0.8 if raw_vel is None else float(raw_vel) / vel_div
        local_start = abs_start - part_start
        local_end = abs_end - part_start
        if local_start < -1e-9 or local_end <= 0:
            raise ValueError(
                f"第 {len(new_notes)} 音位于 Part 起点之前"
                f"（Part start={part_start:.6f}s，音符 {abs_start:.6f}s）"
            )
        new_notes.append(_make_note(pm, max(0.0, local_start), local_end, vel))
        abs_starts.append(abs_start)
        abs_ends.append(abs_end)

    bar_lo = int(math.floor(min(abs_starts) / bar_sec + 1e-9)) + 1
    bar_hi = int(math.floor(max(end - 1e-6 for end in abs_ends) / bar_sec + 1e-9)) + 1
    existing = list(part.notes) if part is not None else list(tr.notes)
    removed = 0
    if mode == "replace":
        lo_abs = (bar_lo - 1) * bar_sec
        hi_abs = bar_hi * bar_sec
        lo = lo_abs - part_start
        hi = hi_abs - part_start
        kept = [n for n in existing if not (lo - 1e-6 <= n.start < hi - 1e-6)]
        removed = len(existing) - len(kept)
        existing = kept
    existing.extend(new_notes)
    existing.sort(key=lambda n: (n.start, n.pitch_midi))
    batch = EditBatch(label="write_notes")
    _set_notes_command(batch, ti, existing, part_ref)
    score, out = _commit_batch(args, score, batch)
    total = (
        len(_resolve_part(score.tracks[ti], part_ref).notes)
        if part_ref is not None
        else len(score.tracks[ti].notes)
    )
    vel_note = "（velocity 已按 MIDI 0-127 自动归一化）" if vel_div > 1.0 else ""
    part_note = f"，Part {part_ref!r}" if part_ref is not None else ""
    if mode == "replace":
        return (
            f"已重写 {len(new_notes)} 音 → track[{ti}] {tr.name}{part_note}"
            f"（覆盖小节 {bar_lo}-{bar_hi}，替换原 {removed} 音；范围外保留{vel_note}）；"
            f"该轨共 {total} 音 ｜ 写回：{out}"
        )
    return (
        f"已追加 {len(new_notes)} 音 → track[{ti}] {tr.name}{part_note}；"
        f"覆盖小节 {bar_lo}-{bar_hi}（{subdiv}，{subdiv_count:g} 格/小节{vel_note}）；"
        f"该轨共 {total} 音 ｜ 写回：{out}"
    )


def tool_duplicate_bars(args: dict) -> str:
    """整小节复制（段落复制填充·追加式：目标区原有音符保留，不覆盖不清除）；track 省略 = 全轨复制（复刻段落）。"""
    score = _load(args["score_path"])
    src0 = int(args["src_start_bar"]); src1 = int(args["src_end_bar"]); dest = int(args["dest_start_bar"])
    if not (1 <= src0 <= src1) or dest < 1:
        raise ValueError("小节范围非法（需 1 ≤ src_start ≤ src_end，dest ≥ 1）")
    bar_sec, _, _ = _bar_grid_sec(score)
    s0, s1 = (src0 - 1) * bar_sec, src1 * bar_sec          # [s0, s1) = 源小节区间
    shift = (dest - 1) * bar_sec - s0
    targets = [_resolve_track(score, args["track"])] if args.get("track") is not None else range(len(score.tracks))
    part_ref = args.get("part")
    if part_ref is not None and args.get("track") is None:
        raise ValueError("指定 part 时必须同时指定 track")
    for ti in targets:
        _part_gate(score.tracks[ti], part_ref, "duplicate_bars")

    batch = EditBatch(label="duplicate_bars")
    copied = 0
    for ti in targets:
        tr = score.tracks[ti]
        part = _resolve_part(tr, part_ref) if part_ref is not None else None
        part_start = float(part.start) if part is not None else 0.0
        source_notes = list(part.notes) if part is not None else list(tr.notes)
        picked = [
            n for n in source_notes
            if s0 - 1e-6 <= n.start + part_start < s1 - 1e-6
        ]
        updated = list(source_notes)
        for n in picked:
            copied_note = copy.deepcopy(n)
            copied_note.start = round(n.start + shift, 6)
            copied_note.end = round(n.end + shift, 6)
            if copied_note.start < -1e-9:
                raise ValueError("复制结果位于 Part 起点之前")
            updated.append(copied_note)
            copied += 1
        updated.sort(key=lambda n: (n.start, n.pitch_midi))
        _set_notes_command(batch, ti, updated, part_ref)
    score, out = _commit_batch(args, score, batch)
    if args.get("track") is None:
        return (f"已全轨复制 小节 {src0}-{src1} → {dest}（追加 {copied} 音；目标区原有音符保留）"
                f"｜ 写回：{out}")
    return (f"已复制 track[{targets[0]}] {score.tracks[targets[0]].name} 小节 {src0}-{src1} → {dest}"
            f"（追加 {copied} 音；目标区原有音符保留）｜ 写回：{out}")


def tool_set_track_mix(args: dict) -> str:
    """调轨音量、声像、静音、独奏、总线路由与 Send（全部经 EditBatch）。"""
    score = _load(args["score_path"])
    ti = _resolve_track(score, args.get("track", 0))
    tr = score.tracks[ti]
    payload: dict = {}
    if args.get("volume") is not None:
        payload["volume"] = args["volume"]
    if args.get("pan") is not None:
        payload["pan"] = args["pan"]
    if args.get("mute") is not None:
        payload["mute"] = args["mute"]
    if args.get("solo") is not None:
        payload["solo"] = args["solo"]
    if args.get("bus") is not None:
        payload["bus"] = str(args["bus"]).strip() or "master"
    if args.get("sends") is not None:
        payload["sends"] = args["sends"]
    if not payload:
        raise ValueError("至少给 volume / pan / mute / solo / bus / sends 之一")

    changes = []
    if "volume" in payload:
        changes.append(f"volume {tr.instrument.volume}→{payload['volume']}")
    if "pan" in payload:
        changes.append(f"pan {tr.pan}→{payload['pan']}")
    if "mute" in payload:
        changes.append(f"mute {tr.mute}→{bool(payload['mute'])}")
    if "solo" in payload:
        changes.append(f"solo {tr.solo}→{bool(payload['solo'])}")
    if "bus" in payload:
        changes.append(f"bus {tr.bus}→{payload['bus']}")
    if "sends" in payload:
        changes.append(f"sends→{payload['sends']}")

    batch = EditBatch(label="set_track_mix").add("set_track_mix", track=ti, value=payload)
    score, out = _commit_batch(args, score, batch)
    return f"track[{ti}] {score.tracks[ti].name}：{'、'.join(changes)} ｜ 写回：{out}"


def tool_manage_routing(args: dict) -> str:
    """管理总线、文件夹混音与轨道文件夹归属（动作统一经 EditBatch）。"""
    score = _load(args["score_path"])
    action = str(args.get("action") or "").strip()
    allowed = ("add_bus", "remove_bus", "set_bus_mix", "set_folder_mix", "set_track_folder")
    if action not in allowed:
        raise ValueError(f"action 需为 {', '.join(allowed)}：{action!r}")

    batch = EditBatch(label=f"manage_routing:{action}")
    summary = ""
    if action == "add_bus":
        value: dict = {}
        if args.get("name") is not None:
            value["name"] = str(args["name"])
        for key in ("volume", "pan", "mute"):
            if args.get(key) is not None:
                value[key] = args[key]
        batch.add("add_bus", value=value)
    elif action == "remove_bus":
        name = str(args.get("name") or "").strip()
        if not name:
            raise ValueError("remove_bus 需要 name")
        batch.add("remove_bus", value={"name": name})
        summary = f"已删除总线 {name!r}"
    elif action == "set_bus_mix":
        name = str(args.get("name") or "").strip()
        if not name:
            raise ValueError("set_bus_mix 需要 name")
        value = {"name": name}
        for key in ("volume", "pan", "mute"):
            if args.get(key) is not None:
                value[key] = args[key]
        if len(value) == 1:
            raise ValueError("set_bus_mix 至少给 volume / pan / mute 之一")
        batch.add("set_bus_mix", value=value)
        summary = f"已设置总线 {name!r} 的混音参数"
    elif action == "set_folder_mix":
        folder = str(args.get("folder") or "").strip()
        if not folder:
            raise ValueError("set_folder_mix 需要 folder")
        value = {"folder": folder}
        for key in ("volume", "mute", "solo"):
            if args.get(key) is not None:
                value[key] = args[key]
        if len(value) == 1:
            raise ValueError("set_folder_mix 至少给 volume / mute / solo 之一")
        batch.add("set_folder_mix", value=value)
        summary = f"已设置文件夹 {folder!r} 的混音参数"
    else:
        ti = _resolve_track(score, args.get("track", 0))
        if args.get("folder") is None:
            raise ValueError("set_track_folder 需要 folder（空串表示移出文件夹）")
        folder = str(args["folder"]).strip()
        batch.add("set_track_folder", track=ti, value={"folder": folder})
        summary = f"track[{ti}] {score.tracks[ti].name} → folder={folder!r}"

    score, out = _commit_batch(args, score, batch)
    if action == "add_bus":
        bus = score.buses[-1]
        summary = f"已新增总线 {bus.name!r}（volume={bus.volume}，pan={bus.pan}）"
    return f"{summary} ｜ 写回：{out}"


def tool_set_automation(args: dict) -> str:
    """非破坏写入 track/bus/master 自动化曲线；音乐坐标自动换算秒。"""
    score = _load(args["score_path"])
    target = str(args.get("target") or "track").strip()
    if target not in ("track", "bus", "master"):
        raise ValueError(f"target 需为 track / bus / master：{target!r}")
    param = str(args.get("param") or "").strip()
    specs = curve_specs()
    if param not in specs:
        raise ValueError(f"param 需为 {', '.join(specs)}：{param!r}")
    mode = str(args.get("mode") or "upsert").strip()
    if mode not in ("upsert", "replace", "delete_range", "clear"):
        raise ValueError(f"mode 需为 upsert / replace / delete_range / clear：{mode!r}")

    ti = 0
    if target == "track":
        ti = _resolve_track(score, args.get("track", 0))
        host = score.tracks[ti]
    elif target == "bus":
        name = str(args.get("ref") or "").strip()
        host = next((b for b in score.buses if b.name == name), None)
        if host is None:
            known = [b.name for b in score.buses]
            raise ValueError(f"总线不存在：{name!r}（可用：{known}）")
    else:
        host = score.master

    if "points" in args and args.get("points") is not None and args.get("bar_points") is not None:
        raise ValueError("points 与 bar_points 二选一")
    incoming: list[list[float]] = []
    if args.get("bar_points") is not None:
        raw_bar_points = args["bar_points"]
        if not isinstance(raw_bar_points, list):
            raise ValueError("bar_points 需为数组")
        for i, point in enumerate(raw_bar_points):
            if not isinstance(point, dict) or "value" not in point or "bar" not in point:
                raise ValueError(f"bar_points 第 {i} 项需含 bar/value：{point!r}")
            t = _bar_to_sec(score, point["bar"], grid=point.get("grid"), beat=point.get("beat"))
            incoming.append([t, point["value"]])
    elif args.get("points") is not None:
        raw_points = args["points"]
        if not isinstance(raw_points, list):
            raise ValueError("points 需为数组 [[t_sec, value], ...]")
        for i, point in enumerate(raw_points):
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                raise ValueError(f"points 第 {i} 项需为 [t_sec, value]：{point!r}")
            incoming.append([point[0], point[1]])

    normalized: list[list[float]] = []
    for i, point in enumerate(incoming):
        try:
            t, value = float(point[0]), float(point[1])
        except (TypeError, ValueError):
            raise ValueError(f"自动化第 {i} 点非法：{point!r}") from None
        if not math.isfinite(t) or t < 0:
            raise ValueError(f"自动化第 {i} 点时间越界：{t}")
        normalized.append([round(t, 6), round(value, 4)])

    current = [list(p) for p in ((getattr(host, "automation", None) or {}).get(param) or [])]
    if mode in ("upsert", "replace") and not normalized:
        raise ValueError(f"{mode} 模式需要 points 或 bar_points")
    if mode == "upsert":
        final = [list(point) for point in current]
        for point in normalized:
            same = [i for i, old in enumerate(final) if abs(float(old[0]) - point[0]) < 1e-4]
            if same:
                first = same[0]
                final[first] = point
                for i in reversed(same[1:]):
                    final.pop(i)
            else:
                final.append(point)
        final.sort(key=lambda p: float(p[0]))
        deduped: list[list[float]] = []
        for point in final:
            if deduped and abs(float(deduped[-1][0]) - float(point[0])) < 1e-4:
                deduped[-1] = point
            else:
                deduped.append(point)
        final = deduped
    elif mode == "replace":
        final = normalized
        final.sort(key=lambda p: p[0])
    elif mode == "delete_range":
        lo = args.get("range_start")
        hi = args.get("range_end")
        if args.get("bar_range") is not None:
            if lo is not None or hi is not None:
                raise ValueError("bar_range 与 range_start/range_end 二选一")
            lo, hi = _range_bars_to_sec(score, args["bar_range"])
        try:
            lo_f, hi_f = float(lo), float(hi)
        except (TypeError, ValueError):
            raise ValueError("delete_range 需要 range_start/range_end 或 bar_range") from None
        if not math.isfinite(lo_f) or not math.isfinite(hi_f) or lo_f < 0 or hi_f <= lo_f:
            raise ValueError(f"删除区间非法：[{lo_f}, {hi_f})")
        final = [
            point for point in current
            if not (lo_f - 1e-6 <= float(point[0]) <= hi_f + 1e-6)
        ]
    else:
        final = []

    if current == final:
        return f"set_automation {target}/{param}：曲线未变化，无写入"

    batch = EditBatch(label="set_automation")
    lanes = getattr(host, "lanes", None)
    if (
        target == "track"
        and lanes is not None
        and final
        and param not in {str(item.get("param")) for item in lanes if isinstance(item, dict)}
    ):
        batch.add("add_lane", track=ti, value={"param": param})
    value = {"target": target, "param": param, "points": final}
    if target == "bus":
        value["ref"] = host.name
    batch.add("set_automation", track=ti, value=value)
    score, out = _commit_batch(args, score, batch)
    return (
        f"已写 {target}/{param} 自动化：{len(current)} → {len(final)} 点"
        f"（mode={mode}）｜ 写回：{out}"
    )


def tool_import_midi(args: dict) -> str:
    """把仓库内 MIDI 导入为新区块轨，或合并进目标轨/Part；经 EditBatch 落定。"""
    from importlib import import_module

    from ..core.score import ensure_parts

    mode = str(args.get("mode") or "new_tracks").strip()
    if mode not in ("new_tracks", "merge_into"):
        raise ValueError(f"mode 需为 new_tracks / merge_into：{mode!r}")
    tempo_policy = str(args.get("tempo_policy") or "adopt_if_empty").strip()
    if tempo_policy not in ("adopt_if_empty", "keep_project", "adopt_midi"):
        raise ValueError(
            "tempo_policy 需为 adopt_if_empty / keep_project / adopt_midi："
            f"{tempo_policy!r}"
        )
    try:
        start_bar = int(args.get("start_bar", 1))
        valid_start_bar = (
            not isinstance(args.get("start_bar", 1), bool)
            and float(args.get("start_bar", 1)) == start_bar
        )
    except (TypeError, ValueError):
        valid_start_bar = False
    if not valid_start_bar or start_bar < 1:
        raise ValueError(f"start_bar 需为 ≥1 的整数：{args.get('start_bar')!r}")

    score = _load(args["score_path"])
    ensure_parts(score)
    was_empty = not any(track.notes for track in score.tracks)
    before_tempo = float(score.tempo)
    before_signature = str(score.time_signature)
    bar_sec, _, _ = _bar_grid_sec(score)
    offset = float(start_bar - 1) * bar_sec

    midi_path = _resolve_midi_source(args)
    midi_to_score = import_module("tsov.midi.import").midi_to_score
    parsed = midi_to_score(midi_path, title=midi_path.stem)
    ensure_parts(parsed)
    kept = [track for track in parsed.tracks if track.notes]
    if not kept:
        raise ValueError("MIDI 不含任何音符（全部轨为空）")

    adopted = tempo_policy == "adopt_midi" or (
        tempo_policy == "adopt_if_empty" and was_empty
    )
    batch = EditBatch(label="import_midi")
    source_tracks = [track.name for track in kept]
    imported_notes = sum(len(track.notes) for track in kept)
    first_new = len(score.tracks)

    if mode == "new_tracks":
        for idx_offset, track in enumerate(kept):
            track_index = first_new + idx_offset
            batch.add(
                "add_track",
                value={"name": track.name or f"track {track_index + 1}", "unique": True},
            )
            batch.add(
                "set_instrument",
                track=track_index,
                value={"program": track.instrument.program},
            )
            if abs(float(track.instrument.volume) - 1.0) > 1e-9:
                batch.add(
                    "set_track_mix",
                    track=track_index,
                    value={"volume": float(track.instrument.volume)},
                )
            shifted = _shift_import_notes(track.notes, offset)
            _set_notes_command(batch, track_index, shifted)
    else:
        if args.get("target_track") is None:
            raise ValueError("mode=merge_into 时 target_track 必填")
        target_index = _resolve_track(score, args["target_track"])
        target = score.tracks[target_index]
        part_ref = args.get("part")
        _part_gate(target, part_ref, "import_midi")
        part = _resolve_part(target, part_ref) if part_ref is not None else None
        part_start = float(part.start) if part is not None else 0.0
        existing = list(part.notes) if part is not None else list(target.notes)
        merged_notes = [
            note
            for track in kept
            for note in _shift_import_notes(track.notes, offset, part_start)
        ]
        merged_notes = [*existing, *merged_notes]
        merged_notes.sort(key=lambda note: (note.start, note.pitch_midi))
        _set_notes_command(batch, target_index, merged_notes, part_ref)

    if adopted:
        batch.add(
            "set_tempo",
            value={
                "tempo": float(parsed.tempo),
                "time_signature": str(parsed.time_signature),
            },
        )

    score, out = _commit_batch(args, score, batch)
    after_tempo = float(score.tempo)
    after_signature = str(score.time_signature)
    tempo_changed = (
        abs(before_tempo - after_tempo) > 1e-9 or before_signature != after_signature
    )
    tempo_text = (
        f"速度/拍号 {before_tempo:g} {before_signature} → "
        f"{after_tempo:g} {after_signature}"
        if tempo_changed
        else f"速度/拍号保持 {after_tempo:g} {after_signature}"
    )
    adopted_text = "已采纳 MIDI 元数据" if adopted else "保留工程速度/拍号"
    if mode == "new_tracks":
        names = [score.tracks[index].name for index in range(first_new, len(score.tracks))]
        route_text = f"新增轨 {names}"
    else:
        target = score.tracks[target_index]
        part_text = f"，Part {args.get('part')!r}" if args.get("part") is not None else ""
        route_text = f"合并到 track[{target_index}] {target.name}{part_text}"
    return (
        f"已导入 MIDI {midi_path}：{route_text}；来源轨 {source_tracks}；"
        f"导入 {imported_notes} 音；自第 {start_bar} 小节起（+{offset:.3f}s）；"
        f"{tempo_text}（{adopted_text}）｜ 写回：{out}"
    )


def tool_list_sources(args: dict) -> str:
    """检索本机全局音源库（VST3 / SFZ / SF2），支持 role 划分、陷阱过滤与声部提示（P97/P103）。"""
    from ..host import plugin_maps
    from ..sources import (
        infer_query_gap_hint,
        infer_source_advisory,
        infer_source_role,
        infer_source_trap,
        load_library,
    )

    query = str(args.get("query") or "").strip()
    kind = str(args.get("kind") or "").strip().lower()
    if kind and kind not in ("vst3", "sfz", "sf2"):
        raise ValueError(f"kind 非法：{kind!r}（仅支持 vst3 / sfz / sf2）")
    role = str(args.get("role") or "all").strip().lower()
    if role not in ("all", "instrument", "effect"):
        raise ValueError(f"role 非法：{role!r}（仅支持 all / instrument / effect）")
    favorites_only = bool(args.get("favorites_only", False))
    include_missing = bool(args.get("include_missing", False))
    include_traps = bool(args.get("include_traps", False))
    try:
        limit = int(args.get("limit", 50))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limit 非法：{args.get('limit')!r}") from exc
    limit = max(1, min(limit, 200))

    lib = load_library()
    all_hits = lib.search(
        query=query,
        kind=kind or None,
        favorites_only=favorites_only,
        limit=max(len(lib.sources), 1),
        role=role,
        include_traps=True,
    )
    if not include_missing:
        all_hits = [s for s in all_hits if not s.missing]
    filtered_traps = 0
    if not include_traps:
        kept = []
        for s in all_hits:
            if infer_source_trap(s) is not None:
                filtered_traps += 1
            else:
                kept.append(s)
        all_hits = kept
    shown = all_hits[:limit]
    summary = lib.summary()
    items = []
    has_map_synth = False
    for s in shown:
        s_role = infer_source_role(s)
        row: dict = {
            "id": s.id,
            "name": s.name,
            "kind": s.kind,
            "root": s.root,
            "role": s_role,
            "favorite": s.favorite,
            "missing": s.missing,
            "tags": list(s.tags),
            "path": s.path,
        }
        trap = infer_source_trap(s)
        if trap is not None:
            row["trap"] = trap[0]
            row["hint"] = trap[1]
        advisory = infer_source_advisory(s)
        if advisory is not None:
            row["advisory"] = advisory
        if s.kind == "vst3" and s_role == "instrument" and plugin_maps.load_map(s.path) is not None:
            row["has_param_map"] = True
            has_map_synth = True
        items.append(row)

    payload: dict = {
        "summary": {
            "total": summary["total"],
            "counts": summary["counts"],
            "missing": summary["missing"],
            "roots": summary["roots"],
        },
        "query": query,
        "kind": kind or None,
        "role": role,
        "matched": len(all_hits),
        "returned": len(shown),
        "filtered_traps": filtered_traps,
        "items": items,
    }
    gap_hint = infer_query_gap_hint(query, role, all_hits)
    if gap_hint:
        payload["gap_hint"] = gap_hint
    tips: list[str] = []
    if filtered_traps:
        tips.append(f"已自动过滤 {filtered_traps} 条 KS/ModWheel/冷挂静音陷阱（传 include_traps=true 可查看）")
    if has_map_synth:
        tips.append("has_param_map=true 的 VST3 乐器可用 list_instrument_params 查看策展音色参数与音域提示")
    if gap_hint:
        tips.append(gap_hint)
    if tips:
        payload["tip"] = "；".join(tips)
    return json.dumps(payload, ensure_ascii=False)


def tool_mount_source(args: dict) -> str:
    """把全局音源库条目挂到指定轨（S4.2；命令层 mount_source）。

    VST3/SFZ → program + source_id；SF2 → 轨级 soundfont。轨选择同 set_track_mix。
    """
    from ..host.command import EditBatch

    score = _load(args["score_path"])
    ti = _resolve_track(score, args.get("track", 0))
    sid = str(args.get("source_id") or "").strip()
    if not sid:
        raise ValueError("source_id 必填（音源库稳定 id，如 vst3:… / sfz:… / sf2:…）")
    batch = EditBatch(label="mount_source")
    batch.add("mount_source", track=ti, value={"source_id": sid})
    new_score, result = batch.apply(score)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    out = _save(new_score, _out_path(args, args["score_path"]))
    tr = new_score.tracks[ti]
    sfx = f"，soundfont={tr.instrument.soundfont!r}" if tr.instrument.soundfont else ""
    return (f"track[{ti}] {tr.name}：已挂载 {sid}（program={tr.instrument.program!r}{sfx}）"
            f" ｜ 写回：{out}")


def tool_freeze_track(args: dict) -> str:
    """显式冻结一条 MIDI/插件轨（P83：BK1 资产 + 命令层状态）。"""
    from types import SimpleNamespace

    from ..host.command import EditBatch
    from ..host.freeze import render_freeze_asset

    score = _load(args["score_path"])
    ti = _resolve_track(score, args.get("track", 0))
    root = Path(str(args["_project_root"])) if args.get("_project_root") else Path(args["score_path"]).parent
    fake_project = SimpleNamespace(score=score, root=root)
    meta = render_freeze_asset(fake_project, ti, samplerate=44100)
    batch = EditBatch(label="freeze_track")
    batch.add("freeze_track", track=ti, value={**meta, "force": bool(args.get("force", True))})
    new_score, result = batch.apply(score)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    out = _save(new_score, _out_path(args, args["score_path"]))
    return (f"track[{ti}] {new_score.tracks[ti].name}：已冻结（asset_id={meta['asset_id']}，"
            f"{meta['length']:.2f}s）｜ 冻结 WAV 已持久化到工程 .stem-cache ｜ 写回：{out}")


def tool_unfreeze_track(args: dict) -> str:
    """解除显式冻结（P83；资产只解 pin，物理删除交 cache/gc）。"""
    from ..host.command import EditBatch

    score = _load(args["score_path"])
    ti = _resolve_track(score, args.get("track", 0))
    batch = EditBatch(label="unfreeze_track")
    batch.add("unfreeze_track", track=ti)
    new_score, result = batch.apply(score)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    out = _save(new_score, _out_path(args, args["score_path"]))
    return f"track[{ti}] {new_score.tracks[ti].name}：已解冻 ｜ 写回：{out}"


def tool_remove_track(args: dict) -> str:
    """删除轨道（track = 轨索引或轨名，必填）；该轨书签引用同步清理（经命令层 remove_track）。"""
    from ..host.command import EditBatch

    score = _load(args["score_path"])
    if args.get("track") is None:
        raise ValueError("track 必填（轨索引或轨名）——删哪条轨必须明确")
    ti = _resolve_track(score, args.get("track"))
    name = score.tracks[ti].name
    n_before = len(score.tracks)
    batch = EditBatch(label="remove_track")
    batch.add("remove_track", track=ti)
    new_score, result = batch.apply(score)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    out = _save(new_score, _out_path(args, args["score_path"]))
    return (f"已删除 track[{ti}] {name!r}（{n_before} 轨 → {len(new_score.tracks)} 轨；书签引用已同步清理）"
            f" ｜ 写回：{out} ｜ 现有：{_track_line(new_score)}")


def tool_rename_track(args: dict) -> str:
    """重命名轨道（track = 轨索引或轨名；name = 新名）；重名拒绝，该轨书签引用同步更新（经命令层 rename_track）。"""
    from ..host.command import EditBatch

    score = _load(args["score_path"])
    if args.get("track") is None:
        raise ValueError("track 必填（轨索引或轨名）")
    new_name = str(args.get("new_name") or args.get("name") or "").strip()
    if not new_name:
        raise ValueError("需要 new_name（新轨道名）")
    ti = _resolve_track(score, args.get("track"))
    old_name = score.tracks[ti].name
    batch = EditBatch(label="rename_track")
    batch.add("rename_track", track=ti, value={"name": new_name})
    new_score, result = batch.apply(score)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    out = _save(new_score, _out_path(args, args["score_path"]))
    return f"轨道已改名：{old_name!r} → {new_name!r}（书签引用已同步）｜ 写回：{out}"


def _resolve_fx_target(score: Score, args: dict):
    """解析效果操作目标（track/bus/master）：返回 (target, ti, ref, effects_list, target_label)。"""
    target = str(args.get("target") or "track").strip() or "track"
    ref = args.get("ref")
    ti = None
    if target == "track":
        if args.get("track") is None:
            raise ValueError("track 必填（轨索引或轨名）——效果钉在哪条轨上必须明确；"
                             "挂 master/总线请给 target=master / target=bus + ref")
        ti = _resolve_track(score, args.get("track"))
        tr = score.tracks[ti]
        return target, ti, None, tr.instrument.effects, f"track[{ti}] {tr.name}"
    if target == "bus":
        name = str(ref or "").strip()
        for b in getattr(score, "buses", []) or []:
            if b.name == name:
                return target, None, name, b.effects, f"总线 {name}"
        known = sorted({b.name for b in getattr(score, "buses", []) or []} | {"master"})
        raise ValueError(f"找不到总线 {name!r}（可用：{', '.join(known)}；master 请用 target=\"master\"）")
    if target == "master":
        return target, None, None, score.master.effects, "master"
    raise ValueError(f"未知 target：{target!r}（仅支持 track / bus / master）")


def _format_fx_params_text(info: dict) -> str:
    """将 inspect_effect_params 结构格式化为精简按需上下文文本。"""
    total = int(info.get("total") or 0)
    params = list(info.get("params") or [])
    header = f"可调参数（{info.get('plugin_name') or info.get('kind')}，共 {total} 项，展示 {len(params)} 项）："
    if not params:
        return header + "\n  （无公开可调参数）"
    lines = [header]
    for p in params:
        bits = [f"{p['name']}"]
        lbl = str(p.get("label") or "").strip()
        if lbl and lbl.lower() != str(p["name"]).lower():
            bits[0] += f"（{lbl}）"
        val = p.get("value")
        units = str(p.get("units") or "").strip()
        u_sfx = f" {units}" if units else ""
        bits.append(f"当前={val}{u_sfx}")
        if p.get("range"):
            lo, hi = p["range"][:2]
            bits.append(f"范围=[{lo}, {hi}]{u_sfx}")
        elif p.get("valid_values"):
            vals = ", ".join(map(str, p["valid_values"][:8]))
            more_v = "…" if len(p["valid_values"]) > 8 else ""
            bits.append(f"可选=[{vals}{more_v}]")
        if p.get("default") is not None:
            bits.append(f"默认={p['default']}")
        lines.append("  · " + " ｜ ".join(bits))
    if total > len(params):
        lines.append(f"  …… 还有 {total - len(params)} 项，可用 inspect_fx(query=...) 按需检索")
    return "\n".join(lines)


def tool_apply_effect(args: dict) -> str:
    """给轨/总线/master 应用效果预设（混响、限幅等；目标效果链整体替换为该预设链）。

    - target 缺省 track：track 必填（防误落到 track[0]）；
    - target=bus：ref=总线名；target=master：作用于 master（v0.2 批C 后段 P27）。
    """
    from ..presets import apply_effect_preset, load_library

    score = _load(args["score_path"])
    target = str(args.get("target") or "track").strip() or "track"
    ref = args.get("ref")
    ti = None
    if target == "track":
        if args.get("track") is None:
            raise ValueError("track 必填（轨索引或轨名）——效果钉在哪条轨上必须明确；"
                             "挂 master/总线请给 target=master / target=bus + ref")
        ti = _resolve_track(score, args.get("track"))
    preset = str(args["preset"])
    lib = load_library()
    try:
        new_score = apply_effect_preset(score, ti, preset, library=lib, target=target, ref=ref)
    except KeyError as e:
        msg = str(e.args[0] if e.args else e)
        if "找不到" in msg:
            raise ValueError(msg) from None
        raise ValueError(f"未知效果预设 {preset!r}；可用：{lib.list_names('effects')}") from None
    out = _save(new_score, _out_path(args, args["score_path"]))
    if target == "bus":
        bus = next(b for b in new_score.buses if b.name == str(ref))
        chain = " → ".join(e.type for e in bus.effects) or "（空）"
        return f"总线 {ref} 已应用效果链：{chain} ｜ 写回：{out}"
    if target == "master":
        chain = " → ".join(e.type for e in new_score.master.effects) or "（空）"
        return f"master 已应用效果链：{chain} ｜ 写回：{out}"
    chain = " → ".join(e.type for e in new_score.tracks[ti].instrument.effects) or "（空）"
    return f"track[{ti}] {new_score.tracks[ti].name} 已应用效果链：{chain} ｜ 写回：{out}"


def tool_fx(args: dict) -> str:
    """聚合效果链管理入口（add / set_params / remove / preset / apply_card / save_card / open_editor）。"""
    from ..host.command import EditBatch
    from ..host.effect import inspect_effect_params
    from ..host.preset_apply import build_apply_card_batch, save_card_from_score

    action = str(args.get("action") or "").strip().lower()
    if action not in (
        "add", "set_params", "remove", "preset", "apply_card", "save_card", "open_editor",
    ):
        raise ValueError(
            f"fx action 非法：{action!r}"
            "（支持 add / set_params / remove / preset / apply_card / save_card / open_editor）"
        )
    if action == "preset":
        if not args.get("preset"):
            raise ValueError("fx action='preset' 需要 preset（效果预设名）")
        return tool_apply_effect(args)

    score = _load(args["score_path"])
    if action == "open_editor":
        target, ti, ref, effects, label = _resolve_fx_target(score, args)
        if target == "bus":
            raise ValueError("总线效果器暂不支持实时编辑器（仅支持轨道/Master VST3）")
        if args.get("index") is None:
            raise ValueError("fx action='open_editor' 需要 index（效果槽下标）")
        try:
            idx = int(args["index"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"index 非法：{args.get('index')!r}") from exc
        if not (0 <= idx < len(effects)):
            raise ValueError(f"效果槽越界：index {idx}（{label} 共 {len(effects)} 个）")
        batch = EditBatch(label="fx_open_editor")
        val = {"target": target, "index": idx}
        if ref is not None:
            val["ref"] = ref
        batch.add(
            "open_effect_editor",
            track=ti if target == "track" else 0,
            index=idx,
            value=val,
        )
        from ..host.editor_state import editor_session
        with editor_session(args.get("_project_root") or Path(args["score_path"]).parent):
            _new_score, result = batch.apply(score)
        if not result.ok:
            raise ValueError("；".join(result.errors))
        eff = effects[idx]
        plugin = str((getattr(eff, "params", None) or {}).get("path") or eff.type)
        return f"{label} 已打开效果编辑器：槽 [{idx}] {Path(plugin).stem}（实时优先，worker 兜底）"

    if action == "apply_card":
        card_id = str(args.get("card_id") or "").strip()
        if not card_id:
            raise ValueError("fx action='apply_card' 需要 card_id（可用 inspect_fx(cards=True) 查看）")
        target = str(args.get("target") or "track").strip() or "track"
        ti = None
        if target == "track" or args.get("track") is not None:
            if args.get("track") is None:
                raise ValueError("track 必填（轨索引或轨名）；挂 master/总线请给 target=master / target=bus + ref")
            ti = _resolve_track(score, args.get("track"))
        idx_arg = int(args["index"]) if args.get("index") is not None else None
        batch, card, is_append = build_apply_card_batch(
            score,
            card_id,
            target=target,
            track=ti,
            ref=args.get("ref"),
            index=idx_arg,
            source_id=(str(args["source_id"]).strip() if args.get("source_id") else None),
            replace=bool(args.get("replace", False)),
        )
        new_score, result = batch.apply(score)
        if not result.ok:
            raise ValueError("；".join(result.errors))
        out = _save(new_score, _out_path(args, args["score_path"]))
        if card.role == "instrument":
            tr = new_score.tracks[ti]
            return (
                f"track[{ti}] {tr.name} 已应用乐器预设卡 [{card.card_id}] {card.name}"
                f"（program={tr.instrument.program}，参数={len(tr.instrument.params or {})}）｜ 写回：{out}"
            )
        _, _, _, effects_after, label = _resolve_fx_target(new_score, {**args, "target": target})
        slot = (len(effects_after) - 1) if is_append else int(idx_arg)
        eff = effects_after[slot]
        info_txt = _format_fx_params_text(inspect_effect_params(eff, limit=25))
        return (
            f"{label} 效果槽 [{slot}] 已应用预设卡 [{card.card_id}] {card.name}（{eff.type}）｜ 写回：{out}\n"
            + info_txt
        )

    if action == "save_card":
        role = str(args.get("role") or "effect").strip().lower()
        target = str(args.get("target") or "track").strip() or "track"
        ti = None
        if role == "instrument" or target == "track":
            if args.get("track") is None:
                raise ValueError("save_card 需要 track（目标轨索引或轨名）")
            ti = _resolve_track(score, args.get("track"))
        idx_arg = int(args["index"]) if args.get("index") is not None else None
        raw_tags = args.get("tags")
        tags = [str(x).strip() for x in raw_tags] if isinstance(raw_tags, list) else None
        project_name = str(
            args.get("_live_project")
            or (Path(args["score_path"]).parent.name if Path(args["score_path"]).name == "score.json" else "")
        ).strip()
        if not project_name:
            candidate_root = Path(args["score_path"]).parent
            if any((candidate_root / marker).is_dir() for marker in (".git", ".agent-actions", ".stem-cache")):
                project_name = candidate_root.name
        state_override = None
        live_error = ""
        live_expected = False
        snapshot_path: Path | None = None
        try:
            try:
                from ..host.live_editor import get_live_editor_provider

                provider = get_live_editor_provider()
                status = provider.editor_status(project_name) if provider is not None else {}
                if (
                    provider is not None
                    and str(status.get("mode") or "") == "live"
                    and bool(status.get("active", True))
                    and bool(args.get("capture_state", True))
                ):
                    live_expected = True
                    snapshot_path = (
                        Path(args["score_path"]).parent
                        / ".tsov-editor"
                        / f"card-{uuid.uuid4().hex[:10]}.state"
                    ).resolve()
                    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
                    state_override = snapshot_path
                    if role == "instrument":
                        provider.save_live_state("instrument", int(ti), 0, str(state_override))
                    elif target == "master":
                        provider.save_live_state("master", 0, int(idx_arg), str(state_override))
                    else:
                        provider.save_live_state("track", int(ti), int(idx_arg), str(state_override))
                    if not state_override.is_file() or state_override.stat().st_size <= 0:
                        raise ValueError("provider 未写出有效 state")
            except Exception as exc:  # noqa: BLE001 - explicit stale-state warning below
                if live_expected:
                    raise ValueError(f"实时编辑器 state 抓取失败：{type(exc).__name__}: {exc}") from exc
                live_error = f"{type(exc).__name__}: {exc}"
                state_override = None

            card = save_card_from_score(
                score,
                role=role,
                target=target,
                track=ti,
                ref=args.get("ref"),
                index=idx_arg,
                name=str(args.get("name") or ""),
                card_id=str(args.get("card_id") or ""),
                tags=tags,
                notes=str(args.get("notes") or ""),
                capture_state=bool(args.get("capture_state", True)),
                state_override=state_override,
            )
        finally:
            if snapshot_path is not None:
                try:
                    snapshot_path.unlink(missing_ok=True)
                except OSError:
                    pass
        bp = card.base_preset or {}
        carrier = f"{bp.get('kind', 'none')}+{len(card.param_diff)}参" if bp else f"{len(card.param_diff)}参"
        live_note = (
            " ｜ 已抓取实时 state"
            if state_override is not None
            else (f" ｜ 实时 state 抓取失败：{live_error}" if live_error else "")
        )
        return (
            f"已保存预设卡 [{card.card_id}] {card.name}（role={card.role}，"
            f"plugin={card.plugin_name or card.effect_type}，载体={carrier}）{live_note}"
        )

    target, ti, ref, effects_before, label = _resolve_fx_target(score, args)
    batch = EditBatch(label=f"fx_{action}")

    if action == "add":
        val: dict = {"target": target}
        if ref is not None:
            val["ref"] = ref
        if args.get("type"):
            val["type"] = str(args["type"]).strip()
        if args.get("source_id"):
            val["source_id"] = str(args["source_id"]).strip()
        if args.get("params") is not None:
            val["params"] = args["params"]
        if not val.get("type") and not val.get("source_id"):
            raise ValueError("fx action='add' 需要 type（内置效果名或 'vst3'）或 source_id")
        batch.add("add_effect", track=ti if target == "track" else None, value=val)
        new_score, result = batch.apply(score)
        if not result.ok:
            raise ValueError("；".join(result.errors))
        out = _save(new_score, _out_path(args, args["score_path"]))
        _, _, _, effects_after, _ = _resolve_fx_target(new_score, args)
        slot = len(effects_after) - 1
        new_eff = effects_after[slot]
        info_txt = _format_fx_params_text(inspect_effect_params(new_eff, limit=30))
        return (
            f"{label} 已追加效果 [{slot}] {new_eff.type}（链长 {len(effects_after)}）｜ 写回：{out}\n"
            + info_txt
        )

    if args.get("index") is None:
        raise ValueError(f"fx action={action!r} 需要 index（效果槽下标，可用 inspect_fx 查看）")
    try:
        idx = int(args["index"])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"index 非法：{args.get('index')!r}") from exc

    if action == "set_params":
        params = args.get("params")
        if not isinstance(params, dict) or not params:
            raise ValueError("fx action='set_params' 需要非空 params 对象")
        val = {"index": idx, "params": params, "target": target}
        if ref is not None:
            val["ref"] = ref
        batch.add("set_effect_params", track=ti if target == "track" else None, value=val)
        new_score, result = batch.apply(score)
        if not result.ok:
            err_msg = "；".join(result.errors)
            if 0 <= idx < len(effects_before):
                try:
                    info = inspect_effect_params(effects_before[idx], limit=15)
                    err_msg += "\n" + _format_fx_params_text(info)
                except Exception:  # noqa: BLE001
                    pass
            raise ValueError(err_msg)
        out = _save(new_score, _out_path(args, args["score_path"]))
        _, _, _, effects_after, _ = _resolve_fx_target(new_score, args)
        eff = effects_after[idx]
        shown_params = {k: v for k, v in (eff.params or {}).items() if k != "path"}
        return f"{label} 效果槽 [{idx}] {eff.type} 已更新参数：{shown_params} ｜ 写回：{out}"

    # remove
    val = {"index": idx, "target": target}
    if ref is not None:
        val["ref"] = ref
    batch.add("remove_effect", track=ti if target == "track" else None, value=val)
    new_score, result = batch.apply(score)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    out = _save(new_score, _out_path(args, args["score_path"]))
    _, _, _, effects_after, _ = _resolve_fx_target(new_score, args)
    chain = " → ".join(f"[{i}]{e.type}" for i, e in enumerate(effects_after)) or "（空）"
    return f"{label} 已移除效果槽 [{idx}] ｜ 现链：{chain} ｜ 写回：{out}"


def tool_inspect_fx(args: dict) -> str:
    """只读按需查效果器与预设卡：工程效果链、指定槽位参数、内置效果范围、VST3 source_id 参数或用户预设卡库。"""
    from ..core.score import Effect
    from ..host.effect import effect_kinds, inspect_effect_params, resolve_vst3_binary
    from ..preset_cards import PresetCardLibrary
    from ..presets import load_library
    from ..sources import load_library as load_source_library

    query = str(args.get("query") or "").strip()
    try:
        limit = max(1, min(int(args.get("limit") or 30), 100))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limit 非法：{args.get('limit')!r}") from exc

    if args.get("card_id"):
        card = PresetCardLibrary().get(str(args["card_id"]).strip())
        return json.dumps(card.to_dict(), ensure_ascii=False, indent=2)

    if args.get("cards"):
        plib = PresetCardLibrary()
        role_filter = str(args.get("role") or "").strip() or None
        pcid = str(args.get("source_id") or "").strip() or None
        cards = plib.list_cards(query=query, role=role_filter, plugin_cid=pcid, limit=limit)
        if not cards:
            return f"用户预设卡库（{plib.root}）暂无匹配卡片（query={query!r} role={role_filter!r}）。"
        rows = [f"用户预设卡库（{plib.root}，匹配 {len(cards)} 张）："]
        for c in cards:
            bp = c.base_preset or {}
            carrier = f"blob:{bp.get('kind')}" if bp else f"{len(c.param_diff)}参"
            rows.append(
                f"  · [{c.card_id}] {c.name} ｜ role={c.role} ｜ {c.plugin_name or c.effect_type} ｜ {carrier}"
                + (f" ｜ tags={','.join(c.tags)}" if c.tags else "")
            )
        return "\n".join(rows)

    if args.get("source_id"):
        sid = str(args["source_id"]).strip()
        src = load_source_library().get(sid)
        if src.kind != "vst3":
            raise ValueError(f"source_id 须为 vst3 效果插件，收到 {src.kind}")
        eff = Effect(type="vst3", params={"path": resolve_vst3_binary(src.path)})
        info = inspect_effect_params(eff, query=query, limit=limit)
        return _format_fx_params_text(info)

    if args.get("kind"):
        kind = str(args["kind"]).strip()
        if kind == "vst3":
            return "vst3 需传 source_id 或指定已挂载工程的 target+index 查看对应插件参数"
        info = inspect_effect_params(Effect(type=kind, params={}), query=query, limit=limit)
        return _format_fx_params_text(info)

    if args.get("score_path"):
        score = _load(args["score_path"])
        if args.get("target") or args.get("track") is not None or args.get("ref") is not None or args.get("index") is not None:
            _, _, _, effects, label = _resolve_fx_target(score, args)
            if args.get("index") is not None:
                idx = int(args["index"])
                if not (0 <= idx < len(effects)):
                    raise ValueError(f"{label} 效果槽越界：index {idx}（共 {len(effects)} 个效果）")
                info = inspect_effect_params(effects[idx], query=query, limit=limit)
                return f"{label} 效果槽 [{idx}]：\n" + _format_fx_params_text(info)
            if not effects:
                return f"{label} 当前效果链为空。"
            rows = [f"{label} 效果链（共 {len(effects)} 个）："]
            for i, e in enumerate(effects):
                shown = {k: v for k, v in (e.params or {}).items() if k != "path"}
                name = Path(str((e.params or {}).get("path") or "")).stem if e.type == "vst3" else e.type
                rows.append(f"  [{i}] {e.type}（{name}）params={shown or '{}'}")
            return "\n".join(rows)

        # 未指定 target/track 时，汇总全工程效果链概览
        lines: list[str] = ["工程效果链概览："]
        for i, tr in enumerate(score.tracks):
            if tr.instrument.effects:
                ch = " → ".join(f"[{j}]{e.type}" for j, e in enumerate(tr.instrument.effects))
                lines.append(f"  track[{i}] {tr.name}: {ch}")
        for b in getattr(score, "buses", []) or []:
            if b.effects:
                ch = " → ".join(f"[{j}]{e.type}" for j, e in enumerate(b.effects))
                lines.append(f"  bus[{b.name}]: {ch}")
        if score.master.effects:
            ch = " → ".join(f"[{j}]{e.type}" for j, e in enumerate(score.master.effects))
            lines.append(f"  master: {ch}")
        if len(lines) == 1:
            lines.append("  （当前所有轨 / 总线 / master 均无效果）")
        return "\n".join(lines)

    kinds = [k for k in effect_kinds() if k != "vst3"]
    presets = load_library().list_names("effects")
    return (
        f"内置效果类型（{len(kinds)} 种）：{', '.join(kinds)}（及第三方 vst3，用 list_sources(role=\"effect\") 查找）\n"
        f"内置效果预设（{len(presets)} 个）：{', '.join(presets)}\n"
        "提示：传 kind=<内置名>、source_id=<vst3:...> 或 project/score_path 查看具体参数与当前槽位。"
    )


# 6/8 高速术力口鼓型模板（源自 presets/arrangements/wotaiko-fast-6-8.json 的经验格位；
# 16 分格制 1..12：八分格 n = 16分格 2n-1 / 2n）
_DRUM_PATTERNS: dict[str, list[tuple[int, int, int, float]]] = {
    # (grid, len, pitch, velocity)  pitch: 36 kick / 38 snare / 39 clap / 42 closed hat / 46 open hat / 51 ride / 53 bell / 49 crash
    "wotaiko_drums_base": [
        (1, 2, 36, 0.95), (5, 2, 36, 0.90), (7, 2, 36, 0.95), (11, 2, 36, 0.90),
        (7, 2, 38, 0.90),
        (1, 2, 42, 0.70), (3, 2, 42, 0.62), (7, 2, 42, 0.70), (9, 2, 42, 0.62),
        (5, 2, 46, 0.75), (11, 2, 46, 0.75),
    ],
    "wotaiko_drums_energy": [
        (1, 2, 36, 0.98), (5, 2, 36, 0.92), (7, 2, 36, 0.98), (11, 2, 36, 0.92), (12, 1, 36, 0.85),
        (7, 2, 38, 0.95), (7, 2, 39, 0.78),
        (1, 2, 51, 0.74), (3, 2, 51, 0.66), (5, 2, 51, 0.70), (7, 2, 51, 0.74), (9, 2, 51, 0.66), (11, 2, 51, 0.70),
        (7, 1, 53, 0.80),
    ],
    # 4/4 常用鼓型（16 分格 1..16）
    "pop_4_4_base": [
        (1, 2, 36, 0.95), (9, 2, 36, 0.90),
        (5, 2, 38, 0.88), (13, 2, 38, 0.88),
        (1, 1, 42, 0.62), (3, 1, 42, 0.55), (5, 1, 42, 0.62), (7, 1, 42, 0.55),
        (9, 1, 42, 0.62), (11, 1, 42, 0.55), (13, 1, 42, 0.62), (15, 1, 42, 0.55),
    ],
    "pop_4_4_energy": [
        (1, 3, 36, 0.98), (7, 2, 36, 0.90), (9, 3, 36, 0.98), (15, 1, 36, 0.86),
        (5, 2, 38, 0.95), (13, 2, 38, 0.95), (5, 2, 39, 0.72), (13, 2, 39, 0.72),
        (1, 1, 42, 0.78), (3, 1, 42, 0.62), (5, 1, 42, 0.72), (7, 1, 42, 0.62),
        (9, 1, 42, 0.78), (11, 1, 42, 0.62), (13, 1, 42, 0.72), (15, 1, 46, 0.72),
    ],
    "rock_4_4_drive": [
        (1, 2, 36, 0.98), (7, 2, 36, 0.92), (9, 2, 36, 0.95), (15, 1, 36, 0.88),
        (5, 2, 38, 0.95), (13, 2, 38, 0.95),
        (1, 1, 42, 0.76), (3, 1, 42, 0.64), (5, 1, 42, 0.74), (7, 1, 42, 0.64),
        (9, 1, 42, 0.76), (11, 1, 42, 0.64), (13, 1, 42, 0.74), (15, 1, 42, 0.64),
        (1, 1, 49, 0.72),
    ],
    "edm_4_4_four_on_floor": [
        (1, 1, 36, 0.98), (5, 1, 36, 0.96), (9, 1, 36, 0.98), (13, 1, 36, 0.96),
        (5, 1, 39, 0.82), (13, 1, 39, 0.82),
        (3, 1, 42, 0.62), (7, 1, 42, 0.62), (11, 1, 42, 0.62), (15, 1, 42, 0.62),
    ],
}

_DRUM_PATTERN_METERS = {
    "wotaiko_drums_base": "6/8",
    "wotaiko_drums_energy": "6/8",
    "pop_4_4_base": "4/4",
    "pop_4_4_energy": "4/4",
    "rock_4_4_drive": "4/4",
    "edm_4_4_four_on_floor": "4/4",
}


def tool_apply_pattern(args: dict) -> str:
    """往鼓轨按内置 6/8 或 4/4 鼓型模板落 N 小节。"""
    score = _load(args["score_path"])
    ti = _resolve_track(score, args.get("track", 0))
    pattern = str(args.get("pattern", "wotaiko_drums_base"))
    if pattern not in _DRUM_PATTERNS:
        raise ValueError(f"未知 pattern {pattern!r}；可用：{sorted(_DRUM_PATTERNS)}")
    start_bar = int(args.get("start_bar", 1)); bars = int(args.get("bars", 1))
    if start_bar < 1 or bars < 1:
        raise ValueError("start_bar / bars 需 ≥1")
    crash = bool(args.get("crash", False))
    bar_sec, gpb, grid_sec = _bar_grid_sec(score)
    expected_meter = _DRUM_PATTERN_METERS[pattern]
    if score.time_signature != expected_meter:
        raise ValueError(
            f"pattern {pattern!r} 面向 {expected_meter}；当前工程为 {score.time_signature!r}"
        )
    tr = score.tracks[ti]
    part_ref = args.get("part")
    _part_gate(tr, part_ref, "apply_pattern")
    part = _resolve_part(tr, part_ref) if part_ref is not None else None
    part_start = float(part.start) if part is not None else 0.0
    tpl = list(_DRUM_PATTERNS[pattern])
    if crash:
        tpl.append((1, 4 if expected_meter == "4/4" else 2, 49, 0.9))
    source_notes = list(part.notes) if part is not None else list(tr.notes)
    updated = list(source_notes)
    n = 0
    for b in range(start_bar, start_bar + bars):
        for grid, ln, pitch, vel in tpl:
            abs_start = (b - 1) * bar_sec + (grid - 1) * grid_sec
            local_start = abs_start - part_start
            if local_start < -1e-9:
                raise ValueError("鼓型落点位于 Part 起点之前")
            updated.append(_make_note(pitch, local_start, local_start + ln * grid_sec, vel))
            n += 1
    updated.sort(key=lambda x: (x.start, x.pitch_midi))
    batch = EditBatch(label="apply_pattern")
    _set_notes_command(batch, ti, updated, part_ref)
    score, out = _commit_batch(args, score, batch)
    part_note = f"，Part {part_ref!r}" if part_ref is not None else ""
    return (
        f"已按 {pattern} 落 小节 {start_bar}-{start_bar + bars - 1}"
        f"（{n} 击）→ track[{ti}] {score.tracks[ti].name}{part_note} ｜ 写回：{out}"
    )


def _format_level_report(
    score: Score,
    *,
    window_sec: float,
    mix_peak: float,
    rows: list[tuple],
    live_proxy: bool = False,
) -> str:
    any_solo = any(bool(getattr(track, "solo", False)) for track in score.tracks)
    solo_names = [
        f"track[{index}] {track.name}"
        for index, track in enumerate(score.tracks)
        if bool(getattr(track, "solo", False))
    ]
    loud = [row for row in rows if row[2] is not None]
    ref = max((float(row[2]) for row in loud), default=0.0)
    prefix = "[live-proxy] " if live_proxy else ""
    lines = [
        f"{prefix}电平报告（{len(score.tracks)} 轨；以最响轨为相对 0 dB；窗口 {window_sec:.1f}s）",
        (
            f"混音峰值（未缩放，满刻度 1.0）：{mix_peak:.3f}"
            + ("  ⚠ 超过 1.0（会削波/被整体缩放）" if mix_peak > 1.0 else "  ✓")
        ),
    ]
    if any_solo:
        lines.append(f"⚠ solo 门控生效中（仅 solo 轨可闻）：{'、'.join(solo_names)}")
    for index, name, rms_all, rms_win, note_count, reason in rows:
        if rms_all is not None:
            relative = float(rms_all) - ref
            lines.append(
                f"track[{index}] {name}: 整段 {float(rms_all):.1f} dB / "
                f"最响窗口 {float(rms_win):.1f} dB "
                f"（相对主轨 {relative:+.1f} dB；{note_count} 音）"
            )
        elif reason == "empty":
            lines.append(f"track[{index}] {name}: （无音符）")
        elif reason == "mute":
            lines.append(
                f"track[{index}] {name}: （mute 静音——混音中不发声；{note_count} 音）"
            )
        elif reason == "solo":
            lines.append(
                f"track[{index}] {name}: "
                f"（被 solo 门控排除——当前仅 solo 轨可闻；{note_count} 音）"
            )
        else:
            lines.append(f"track[{index}] {name}: （静音/无输出；{note_count} 音）")
    lines.append(
        "提示：调整音量用 set_track_mix（volume），目标=各轨在「同时发声窗口」"
        "相对电平接近 0 dB（见配器预设 level_hint）"
    )
    return "\n".join(lines)


def tool_analyze_levels(args: dict) -> str:
    """渲染各轨 stem 测 RMS（整段 + 最响窗口）+ 混音峰值——多轨音量平衡的判断依据。"""
    import tempfile

    _check_render_control(args, "analyze_levels：启动")
    score_path = args["score_path"]
    win = float(args.get("window_sec", 4.0))
    fallback_reason = None
    live_project = str(args.get("_live_project") or "").strip()
    if live_project:
        web_url = _live_web_url()
        status, reason = _probe_live_sidecar(live_project, web_url=web_url)
        if status is not None:
            try:
                score = _load(score_path)
                project_root = (
                    Path(str(args["_project_root"]))
                    if args.get("_project_root")
                    else Path(str(score_path)).resolve().parent
                ).resolve()
                cache_root = project_root / ".render-cache"
                cache_root.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(
                    prefix="tsov-live-levels-",
                    dir=cache_root,
                ) as stems_dir:
                    result = _live_bounce(
                        live_project,
                        out_wav="",
                        stems_dir=stems_dir,
                        bit_depth=16,
                        timeout=_live_request_timeout(args),
                        web_url=web_url,
                    )
                    stem_items = [
                        item for item in (result.get("stems") or [])
                        if isinstance(item, dict)
                    ]
                    stem_by_track = {}
                    for item in stem_items:
                        try:
                            index = int(item.get("track"))
                        except (TypeError, ValueError):
                            continue
                        stem_by_track[index] = item
                    missing = [
                        index for index in range(len(score.tracks))
                        if index not in stem_by_track
                    ]
                    if missing:
                        raise ValueError(
                            "live graph missing tracks: "
                            + ", ".join(str(index) for index in missing)
                        )
                    rows = []
                    for index, track in enumerate(score.tracks):
                        item = stem_by_track[index]
                        note_count = len(track.notes)
                        if note_count == 0:
                            rows.append((index, track.name, None, None, 0, "empty"))
                            continue
                        peak_db = float(item.get("peak_dbfs", -144.0))
                        if peak_db <= -120.0:
                            if bool(getattr(track, "mute", False)):
                                reason = "mute"
                            elif any(
                                bool(getattr(other, "solo", False))
                                for other in score.tracks
                            ) and not bool(getattr(track, "solo", False)):
                                reason = "solo"
                            else:
                                reason = "silent"
                            rows.append(
                                (index, track.name, None, None, note_count, reason)
                            )
                            continue
                        wav_text = str(item.get("wav") or "").strip()
                        if not wav_text:
                            raise ValueError(f"live stem missing WAV: track[{index}]")
                        stem_path = Path(wav_text).resolve()
                        try:
                            stem_path.relative_to(Path(stems_dir).resolve())
                        except ValueError as exc:
                            raise ValueError(
                                f"live stem escaped temp dir: track[{index}]"
                            ) from exc
                        rms_all = float(item.get("rms_dbfs", -144.0))
                        rms_win = _wav_window_rms_dbfs(
                            stem_path,
                            int(round(float(status.get("sample_rate") or 44100))),
                            win,
                        )
                        rows.append(
                            (
                                index,
                                track.name,
                                rms_all,
                                rms_win,
                                note_count,
                                None,
                            )
                        )
                    return _format_level_report(
                        score,
                        window_sec=win,
                        mix_peak=_dbfs_to_linear(result.get("master_peak_dbfs")),
                        rows=rows,
                        live_proxy=True,
                    )
            except Exception as exc:  # noqa: BLE001 - live failures fall back offline
                _check_render_control(args, "analyze_levels：live 回退")
                fallback_reason = f"{type(exc).__name__}: {exc}"
        elif reason and reason != "web live unavailable":
            fallback_reason = reason

    import numpy as np

    from ..host import HostEngine
    from ..host.cache import StemStore, project_stem_store
    from ..host.mix import render_buses

    engine = HostEngine()
    session = engine.load_score(score_path)  # base_dir=score 所在目录（工程根）——
    # 工程内相对路径（音频轨文件 / VST3 preset）须按工程根解析；裸 load(score) 会落到 CWD（假 File-not-found）
    score = session.score
    any_solo = any(bool(getattr(t, "solo", False)) for t in score.tracks)
    try:
        sr = session.samplerate
        proj_cache = project_stem_store(score_path)
        with tempfile.TemporaryDirectory(prefix="tsov-levels-") as tmp_dir:
            cache = proj_cache if proj_cache is not None else StemStore(tmp_dir)
            _check_render_control(args, "analyze_levels：混音")
            mix = _render_with_controls(
                render_buses, args, session, stereo=False, auto_scale=False, cache=cache
            )
            mix_peak = float(np.max(np.abs(mix))) if mix.size else 0.0
            rows = []
            for i, tr in enumerate(score.tracks):
                if not tr.notes:
                    rows.append((i, tr.name, None, None, 0, "empty"))
                    continue
                _check_render_control(args, f"analyze_levels：track[{i}]")
                buf = _render_with_controls(
                    render_buses,
                    args,
                    session,
                    stereo=False,
                    only_track=i,
                    auto_scale=False,
                    cache=cache,
                )
                if buf.size == 0 or float(np.max(np.abs(buf))) <= 1e-12:
                    if bool(getattr(tr, "mute", False)):
                        reason = "mute"
                    elif any_solo and not bool(getattr(tr, "solo", False)):
                        reason = "solo"
                    else:
                        reason = "silent"
                    rows.append((i, tr.name, None, None, len(tr.notes), reason))
                    continue
                rms_all = float(np.sqrt(np.mean(buf ** 2)))
                w = max(1, int(win * sr))
                n_win = max(1, len(buf) // w)
                rms_win = max(
                    float(np.sqrt(np.mean(buf[k * w:(k + 1) * w] ** 2)))
                    for k in range(n_win)
                )
                rows.append(
                    (
                        i,
                        tr.name,
                        20.0 * np.log10(max(rms_all, 1e-9)),
                        20.0 * np.log10(max(rms_win, 1e-9)),
                        len(tr.notes),
                        None,
                    )
                )
    finally:
        session.close()

    text = _format_level_report(
        score,
        window_sec=win,
        mix_peak=mix_peak,
        rows=rows,
    )
    if fallback_reason:
        text += _live_fallback_note(fallback_reason)
    return text


def tool_export_audio(args: dict) -> str:
    """渲染（含效果链，立体声）→ 导出 mp3（ffmpeg 320k，ffmpeg 必需）或 wav。

    P62a（10-14）：渲染后静音体检——「有音符但无输出」的 VST3 轨以警告附在返回值里。
    """
    _check_render_control(args, "export_audio：启动")
    score_path = args["score_path"]
    out = Path(args["out"])
    fmt = str(args.get("format", "mp3")).lower()
    if fmt not in ("mp3", "wav"):
        raise ValueError(f"format 只支持 mp3/wav：{fmt!r}")

    fallback_reason = None
    live_project = str(args.get("_live_project") or "").strip()
    if live_project:
        web_url = _live_web_url()
        status, reason = _probe_live_sidecar(live_project, web_url=web_url)
        if status is not None:
            try:
                score = _load(score_path)
                reason = _live_bounce_parameter_reason(args, status, score)
                if reason:
                    fallback_reason = reason
                else:
                    bit_depth = int(args.get("bit_depth", 16))
                    if fmt == "wav":
                        wav_path = (
                            out if out.suffix.lower() == ".wav"
                            else out.with_suffix(".wav")
                        )
                        if not _live_output_allowed(wav_path, score_path, args):
                            raise ValueError(
                                "output path is outside the Web live writable roots"
                            )
                        wav_path.parent.mkdir(parents=True, exist_ok=True)
                        result = _live_bounce(
                            live_project,
                            out_wav=str(wav_path.resolve()),
                            bit_depth=bit_depth,
                            timeout=_live_request_timeout(args),
                            web_url=web_url,
                        )
                        if not wav_path.is_file():
                            raise RuntimeError("live bounce did not create the WAV")
                        duration = float(result["duration"])
                        peak = _dbfs_to_linear(result.get("master_peak_dbfs"))
                        text = (
                            f"[live-proxy] 已导出 WAV：{wav_path}"
                            f"（{duration:.2f}s，峰值 {peak:.3f}）"
                        )
                    else:
                        ffmpeg = shutil.which("ffmpeg")
                        if not ffmpeg:
                            raise RuntimeError("找不到 ffmpeg（导出 mp3 需要）")
                        if not _live_output_allowed(out, score_path, args):
                            raise ValueError(
                                "output path is outside the Web live writable roots"
                            )
                        out.parent.mkdir(parents=True, exist_ok=True)
                        live_wav = out.with_name(f"{out.stem}_live.wav")
                        if live_wav.exists():
                            live_wav = out.with_name(
                                f"{out.stem}_live_{uuid.uuid4().hex[:8]}.wav"
                            )
                        try:
                            result = _live_bounce(
                                live_project,
                                out_wav=str(live_wav.resolve()),
                                bit_depth=bit_depth,
                                timeout=_live_request_timeout(args),
                                web_url=web_url,
                            )
                            if not live_wav.is_file():
                                raise RuntimeError("live bounce did not create the WAV")
                            _check_render_control(args, "export_audio：ffmpeg")
                            proc = subprocess.run(
                                [
                                    ffmpeg,
                                    "-y",
                                    "-i",
                                    str(live_wav),
                                    "-codec:a",
                                    "libmp3lame",
                                    "-b:a",
                                    "320k",
                                    str(out),
                                ],
                                capture_output=True,
                                text=True,
                                encoding="utf-8",
                                errors="replace",
                            )
                            if proc.returncode != 0:
                                raise RuntimeError(
                                    f"ffmpeg 失败：{proc.stderr[-300:]}"
                                )
                        finally:
                            live_wav.unlink(missing_ok=True)
                        duration = float(result["duration"])
                        peak = _dbfs_to_linear(result.get("master_peak_dbfs"))
                        size = out.stat().st_size
                        text = (
                            f"[live-proxy] 已导出 MP3：{out}"
                            f"（{duration:.2f}s，峰值 {peak:.3f}，"
                            f"{size / 1024:.0f} KB；live 临时 WAV 已清理）"
                        )
                    from ..host.diagnostics import (
                        format_warnings_text,
                        scan_silent_instruments,
                    )

                    warns = scan_silent_instruments(
                        score,
                        _live_warning_stem_peaks(score, result),
                    )
                    if warns:
                        text += "\n" + format_warnings_text(warns)
                    return text
            except Exception as exc:  # noqa: BLE001 - live errors fall back offline
                _check_render_control(args, "export_audio：live 回退")
                fallback_reason = f"{type(exc).__name__}: {exc}"
        elif reason and reason != "web live unavailable":
            fallback_reason = reason

    from ..host import HostEngine
    from ..host.cache import project_stem_store
    from ..host.diagnostics import format_warnings_text, scan_silent_instruments

    engine = HostEngine()
    session = engine.load_score(score_path)
    cache = project_stem_store(score_path)
    stats: dict = {}
    try:
        if fmt == "wav":
            wav_path = out if out.suffix.lower() == ".wav" else out.with_suffix(".wav")
            _check_render_control(args, "export_audio：WAV")
            audio = _render_with_controls(
                engine.render,
                args,
                session,
                out_wav=wav_path,
                stereo=True,
                cache=cache,
                stats=stats,
            )
            peak = (
                float(max(abs(float(audio.min())), abs(float(audio.max()))))
                if audio.size else 0.0
            )
            text = (
                f"已导出 WAV：{wav_path}"
                f"（{len(audio) / engine.samplerate:.2f}s，峰值 {peak:.3f}）"
            )
        else:
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                raise RuntimeError("找不到 ffmpeg（导出 mp3 需要）")
            wav_path = out.with_suffix(".wav")
            _check_render_control(args, "export_audio：MP3 前置 WAV")
            audio = _render_with_controls(
                engine.render,
                args,
                session,
                out_wav=wav_path,
                stereo=True,
                cache=cache,
                stats=stats,
            )
            peak = (
                float(max(abs(float(audio.min())), abs(float(audio.max()))))
                if audio.size else 0.0
            )
            out.parent.mkdir(parents=True, exist_ok=True)
            _check_render_control(args, "export_audio：ffmpeg")
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-i",
                    str(wav_path),
                    "-codec:a",
                    "libmp3lame",
                    "-b:a",
                    "320k",
                    str(out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0:
                raise RuntimeError(f"ffmpeg 失败：{proc.stderr[-300:]}")
            size = out.stat().st_size
            text = (
                f"已导出 MP3：{out}（{len(audio) / engine.samplerate:.2f}s，"
                f"峰值 {peak:.3f}，{size / 1024:.0f} KB；"
                f"同目录保留 {wav_path.name}）"
            )
        warns = scan_silent_instruments(session.score, stats.get("stem_peaks") or {})
        if warns:
            text += "\n" + format_warnings_text(warns)
        if fallback_reason:
            text += _live_fallback_note(fallback_reason)
        return text
    finally:
        session.close()


def tool_export_midi(args: dict) -> str:
    """Score → MIDI 文件（含 tempo/拍号/音色；鼓轨走 MIDI ch10）。"""
    from ..midi.export import score_to_midi

    score_path = args["score_path"]
    out = args.get("out") or str(Path(score_path).with_suffix(".mid"))
    score = _load(score_path)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    score_to_midi(score, out)
    n = sum(len(t.notes) for t in score.tracks)
    return (f"已导出 MIDI：{out}（{len(score.tracks)} 轨 / {n} 音；tempo={score.tempo:.1f} "
            f"sig={score.time_signature}）")


def tool_read_text(args: dict) -> str:
    """读取仓库内文本文件（预设/技能/文档/配置；限仓库内、≤400KB）。

    三种读法：默认整读（60K 字符截断）；`match` 子串筛选（返回带行号的命中行，最多 50 条）；
    `offset`/`limit` 按行读段（1-based，limit 默认 200）。大文件：先 match 定位行号，再按段读原文。
    """
    root = Path(__file__).resolve().parents[2]  # 仓库根
    p = Path(str(args["path"]))
    if not p.is_absolute():
        p = root / p
    try:
        p = p.resolve()
        rel = p.relative_to(root)
    except ValueError:
        raise ValueError(f"只允许读仓库内文件（{root}）；路径越界：{args['path']!r}") from None
    if not p.is_file():
        raise FileNotFoundError(str(p))
    size = p.stat().st_size
    _seg = bool(args.get("match")) or args.get("offset") is not None or args.get("limit") is not None
    if size > 400_000:
        if not _seg:
            raise ValueError(f"文件过大（{size} bytes > 400KB）：{rel}（整读上限；请用 match=… 或 offset/limit 分段读取）")
        if size > 25_000_000:
            raise ValueError(f"文件过大（{size} bytes > 25MB）：{rel}（超出分段读取上限）")
    text = p.read_text(encoding="utf-8", errors="replace")

    match = args.get("match")
    if match:
        needle = str(match).lower()
        lines = text.splitlines()
        hits = [i + 1 for i, ln in enumerate(lines) if needle in ln.lower()]
        if not hits:
            return f"文件 {rel}（共 {len(lines)} 行）：未找到包含 {str(match)!r} 的行。"
        shown = hits[:50]
        body = "\n".join(f"L{n}: {lines[n - 1][:300]}" for n in shown)
        extra = f"、仅列前 50" if len(hits) > 50 else ""
        return (f"文件 {rel}（共 {len(lines)} 行，命中 {len(hits)} 行{extra}）：\n{body}"
                f"\n（用 offset/limit 读取对应行段原文）")

    offset = args.get("offset")
    limit = args.get("limit")
    if offset is not None or limit is not None:
        lines = text.splitlines()
        total = len(lines)
        start = max(1, int(offset)) if offset is not None else 1
        if start > total:
            return f"文件 {rel}（共 {total} 行）：offset {start} 超出文件行数。"
        count = max(1, int(limit)) if limit is not None else 200
        budget, used, out, end = 30_000, 0, [], start - 1
        for i in range(start, min(start + count - 1, total) + 1):
            piece = f"L{i}: {lines[i - 1][:500]}"
            if used + len(piece) + 1 > budget:
                break
            out.append(piece)
            used += len(piece) + 1
            end = i
        more = "" if end >= total else f"；还有 {total - end} 行，可续读 offset={end + 1}"
        return f"文件 {rel}（共 {total} 行，显示 L{start}-L{end}{more}）：\n" + "\n".join(out)

    cap = 60_000
    cut = f"\n…（截断：全文 {size} bytes，此处显示前 {cap} 字符）" if len(text) > cap else ""
    return f"文件 {rel}（{size} bytes）：\n{text[:cap]}{cut}"


# ---------------------------------------------------------------------------
# 批L L1-3：VST3 参数 / 预设（plugin_maps + 命令层）
# ---------------------------------------------------------------------------


def _lookup_vst3_source_path(sid: str) -> str:
    from ..sources import SourceLibrary

    src = SourceLibrary().get(sid)
    if src.kind != "vst3":
        raise ValueError(f"source_id 须为 vst3 插件，收到 {src.kind}（{src.name}）")
    return src.path


def _resolve_vst3_plugin(args: dict, score: Score | None = None) -> str:
    """解析 VST3 插件路径：source_id / plugin（路径或 source_id）/ score_path|name + track。"""
    sid = str(args.get("source_id") or "").strip()
    if sid:
        return _lookup_vst3_source_path(sid)
    direct = args.get("plugin")
    if direct:
        raw = str(direct).strip()
        stripped = raw[len("vst3:"):] if raw.startswith("vst3:") else raw
        if Path(stripped).exists():
            return stripped
        # 兼容模型把 list_sources 返回的 source_id（vst3:file-... 或裸 id）直接传入 plugin
        from ..sources import SourceError

        for cand in (raw, f"vst3:{stripped}"):
            try:
                return _lookup_vst3_source_path(cand)
            except SourceError:
                continue
        return stripped
    if score is None:
        if args.get("score_path"):
            score = _load(args["score_path"])
        elif args.get("name"):
            root = Path(__file__).resolve().parents[2]
            sj = root / "output" / str(args["name"]) / "score.json"
            if not sj.is_file():
                raise FileNotFoundError(f"工程不存在：{args['name']!r}（{sj}）")
            score = _load(str(sj))
        else:
            raise ValueError("需要 source_id / plugin（VST3 路径）或 score_path/name + track")
    ti = _resolve_track(score, args.get("track"))
    prog = str(score.tracks[ti].instrument.program or "")
    if not prog.startswith("vst3:"):
        raise ValueError(f"该轨不是 vst3: 音源（track[{ti}] {score.tracks[ti].name!r} program={prog!r}）")
    return prog[len("vst3:"):]


def tool_list_instrument_params(args: dict) -> str:
    """列 VST3 插件参数：策展层（中文别名/建议值）优先；query 检索全量机器表；有工程上下文时附当前 diff。"""
    from ..host import plugin_maps, vst_worker

    score = None
    if args.get("score_path"):
        score = _load(args["score_path"])
    elif args.get("name") and not args.get("plugin"):
        root = Path(__file__).resolve().parents[2]
        sj = root / "output" / str(args["name"]) / "score.json"
        if not sj.is_file():
            raise FileNotFoundError(f"工程不存在：{args['name']!r}")
        score = _load(str(sj))
    plugin = _resolve_vst3_plugin(args, score=score)

    query = str(args.get("query") or "").strip()
    curated_only = bool(args.get("curated_only"))
    limit = max(1, int(args.get("limit") or 40))

    m = plugin_maps.load_map(plugin)
    if m is None:
        w = vst_worker.get_worker()
        if w is None:
            raise RuntimeError("未生成参数表且 worker 不可用（TSOV_VST_INPROC=1）"
                               "——先跑 `tsov vst3-map <插件路径>` 固化参数表")
        entries = w.list_params(plugin).get("params") or []
        source = "现查（未固化——建议 `tsov vst3-map` 生成参数表）"
    else:
        entries = m.get("params") or []
        source = f"presets/v3-maps/{plugin_maps.slug_of(plugin)}.json"

    curated = [e for e in entries if plugin_maps.is_curated(e)]
    if query:
        q = query.lower()
        sel = [e for e in entries
               if q in str(e.get("name", "")).lower() or q in str(e.get("alias_zh") or "").lower()]
        scope = f"检索 {query!r}"
    elif curated_only or curated:
        sel = curated
        scope = "策展层"
    else:
        sel = entries[:limit]
        scope = "机器层前段"

    diff: dict = {}
    if score is not None:
        ti = _resolve_track(score, args.get("track"))
        diff = dict(score.tracks[ti].instrument.params or {})

    lines = [f"插件 {Path(plugin).name or plugin}：共 {len(entries)} 参数（策展 {len(curated)}）"
             f"｜范围：{scope}｜表源：{source}"]
    if isinstance(m, dict):
        meta = m.get("meta")
        if isinstance(meta, dict):
            lo, hi = meta.get("playable_midi_min"), meta.get("playable_midi_max")
            rng_txt = f"可发声 MIDI [{lo if lo is not None else 0}..{hi if hi is not None else 127}]" if (lo is not None or hi is not None) else ""
            note_txt = str(meta.get("notes") or "").strip()
            if rng_txt or note_txt:
                lines.append(f"  [插件提示] {'；'.join(x for x in (rng_txt, note_txt) if x)}")
    for e in sel[:limit]:
        bits = [f"[{e.get('index')}] {e.get('name')}"]
        if e.get("alias_zh"):
            bits.append(f"（{e['alias_zh']}）")
        if e.get("default_text"):
            bits.append(f"默认 {e['default_text']}")
        if e.get("suggested") is not None:
            bits.append(f"建议 {e['suggested']}")
        if e.get("notes"):
            bits.append(f"注：{e['notes']}")
        cur = diff.get(str(e.get("name")))
        if cur is not None:
            bits.append(f"当前 {cur}")
        lines.append("  " + " ｜ ".join(bits))
    if len(sel) > limit:
        lines.append(f"  …… 共 {len(sel)} 条命中，显示前 {limit}（用 limit/query 收窄）")
    if not query and curated:
        lines.append("提示：全量检索用 query=…（子串匹配参数名/中文别名）；只看策展用 curated_only=true")
    return "\n".join(lines)


def tool_set_instrument_param(args: dict) -> str:
    """设/清 VST3 参数 diff（归一 0..1；不给 value=清除该参数回默认）——经命令层落定。"""
    from ..host.command import EditBatch

    score = _load(args["score_path"])
    param = args.get("param")
    if param in (None, ""):
        raise ValueError("需要 param（参数名 / 中文别名 / 下标——可先 list_instrument_params 核对）")
    ti = _resolve_track(score, args.get("track", 0))
    value: dict = {"name": param}
    if args.get("value") is not None:
        value["value"] = args["value"]
    batch = EditBatch(label="set_instrument_param")
    batch.add("set_instrument_param", track=ti, value=value)
    new_score, result = batch.apply(score)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    out = _save(new_score, _out_path(args, args["score_path"]))
    tr = new_score.tracks[ti]
    action = f"→ {value['value']}" if "value" in value else "已清除（回默认）"
    return (f"track[{ti}] {tr.name}：参数 {param} {action} ｜ 当前 diff："
            f"{tr.instrument.params or '（空）'} ｜ 写回：{out}")


def tool_load_instrument_preset(args: dict) -> str:
    """挂/清 VST3 预设引用（kind=vstpreset/fxp/state；相对路径=工程内，绝对=只读引用）。"""
    from ..host.command import EditBatch

    score = _load(args["score_path"])
    ti = _resolve_track(score, args.get("track", 0))
    path = args.get("path") or args.get("preset_path")
    value = None
    if path:
        value = {"kind": str(args.get("kind") or "state"), "path": str(path)}
    batch = EditBatch(label="load_instrument_preset")
    batch.add("load_instrument_preset", track=ti, value=value)
    new_score, result = batch.apply(score)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    out = _save(new_score, _out_path(args, args["score_path"]))
    tr = new_score.tracks[ti]
    if value is None:
        return f"track[{ti}] {tr.name}：预设引用已清除 ｜ 写回：{out}"
    return (f"track[{ti}] {tr.name}：预设 {value['kind']} ← {value['path']}"
            f"（相对路径=工程内；渲染时加载失败会报错）｜ 写回：{out}")


def tool_open_instrument_editor(args: dict) -> str:
    """打开 VST3 音源编辑器；worker 模式关窗后自动把 `.state` 写回 preset。"""
    from ..host.command import EditBatch
    from ..host.live_editor import get_live_editor_provider

    score = _load(args["score_path"])
    ti = _resolve_track(score, args.get("track", 0))
    tr = score.tracks[ti]
    plugin = str(tr.instrument.program)
    raw_plugin_path = plugin[len("vst3:"):] if plugin.startswith("vst3:") else plugin
    apath = str(Path(raw_plugin_path).resolve())
    live_provider = get_live_editor_provider()
    batch = EditBatch(label="open_instrument_editor")
    batch.add("open_instrument_editor", track=ti)
    from ..host.editor_state import editor_session
    with editor_session(args.get("_project_root") or Path(args["score_path"]).parent) as session:
        new_score, result = batch.apply(score)
    if session.output:
        args["_editor_output"] = str(session.output)
    if not result.ok:
        raise ValueError("；".join(result.errors))
    pname = Path(plugin[len("vst3:"):]).stem if plugin.startswith("vst3:") else plugin
    opened_msg = (
        f"已打开插件界面：track[{ti}] {tr.name}（{pname}）——实时宿主可用时可直接边播边调；"
        f"关闭窗口后 state 会回写工程并失效旧缓存。"
    )

    worker = _started_vst_worker()
    worker_editor = getattr(worker, "editor_open_path", None)
    worker_handled = worker is not None and _same_path(worker_editor, apath)
    if live_provider is not None and not worker_handled:
        return opened_msg
    if worker is None:
        return opened_msg

    wait_close = bool(args.get("wait_close", True))
    closed = bool(wait_close and worker_editor is None)
    if wait_close and worker_editor is not None:
        wait_timeout = float(args.get("wait_timeout") or os.environ.get("TSOV_MCP_EDITOR_WAIT", "150") or 150)
        wait_fn = getattr(worker, "wait_editor_closed", None)
        if callable(wait_fn):
            try:
                closed = bool(wait_fn(timeout=wait_timeout))
            except Exception:  # noqa: BLE001 - worker 取消/崩溃转 pending 路径
                closed = False

    state_path = None
    if closed:
        saved_fn = getattr(worker, "saved_editor_state", None)
        if callable(saved_fn):
            try:
                state_path = saved_fn(apath)
            except Exception:  # noqa: BLE001 - 旧 worker/测试桩可退回映射表
                state_path = None
        if session.output:
            state_path = str(session.output)
        elif not state_path:
            state_path = (getattr(worker, "_editor_state_paths", {}) or {}).get(apath)
        state_file = Path(str(state_path)).resolve() if state_path else None
        if state_file is not None and state_file.is_file() and state_file.stat().st_size > 0:
            proj_root = (
                Path(str(args["_project_root"]))
                if args.get("_project_root")
                else Path(args["score_path"]).parent
            ).resolve()
            try:
                stored_path = state_file.relative_to(proj_root).as_posix()
            except ValueError:
                stored_path = str(state_file)
            save_batch = EditBatch(label="save_instrument_state")
            save_batch.add(
                "save_instrument_state",
                track=ti,
                value={"kind": "state", "state_path": stored_path},
            )
            saved_score, saved_result = save_batch.apply(new_score)
            if not saved_result.ok:
                raise ValueError("；".join(saved_result.errors))
            out = _save(saved_score, _out_path(args, args["score_path"]))
            clear_fn = getattr(worker, "clear_saved_editor_state", None)
            if callable(clear_fn):
                try:
                    clear_fn(apath)
                except Exception:  # noqa: BLE001
                    pass
            return (
                f"track[{ti}] {tr.name}：插件窗口已关闭，`instrument.preset` 已持久化为 "
                f"state ← {stored_path} ｜ 写回：{out}"
            )

    pending_cb = args.get("_pending_editor_cb")
    if callable(pending_cb):
        try:
            pending_cb(ti, apath)
        except Exception:  # noqa: BLE001 - 挂起队列失败不掩盖编辑器已打开
            pass
    if not wait_close:
        reason = "已按 wait_close=false 异步打开"
    elif worker_editor is None:
        reason = "窗口已关闭，但未发现有效 .state 文件"
    else:
        reason = "等待窗口关闭超时"
    return (
        f"已打开插件界面：track[{ti}] {tr.name}（{pname}）——{reason}；"
        f"本次未写入 work_out，关闭窗口后下次访问工程会自动同步 preset。"
    )


# ---------------------------------------------------------------------------
# 注册
# ---------------------------------------------------------------------------


def register_compose_tools(registry: ToolRegistry) -> None:
    """把作曲/工程工具注册进 agent 工具表（M-V6 双任务工具链）。"""
    registry.register(ToolSpec(
        name="voice_to_score",
        description="Voice JSON（transcribe 产物）→ Score JSON（单轨 piano，tempo 取 Voice.bpm）；默认写 agent-edited-score.json",
        parameters={"type": "object", "properties": {
            "voice_path": {"type": "string"},
            "output": {"type": "string", "description": "输出路径（缺省 <voice 目录>/agent-edited-score.json）"},
            "title": {"type": "string"},
        }, "required": ["voice_path"]},
        handler=tool_voice_to_score))

    registry.register(ToolSpec(
        name="detect_key",
        description="重算调性候选（基于音高分布；用于判断调外音/修复方向）",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（缺省 0）"},
        }, "required": ["score_path"]},
        handler=tool_detect_key))

    registry.register(ToolSpec(
        name="create_track",
        description="新增音轨（音色名限 GM 表：piano/e_piano/guitar*/bass/synth_bass/synth_lead*/pad*/strings/organ/brass/drums）",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "name": {"type": "string"},
            "program": {"type": "string"},
            "volume": {"type": "number"},
            "bus": {"type": "string", "description": "目标总线名（缺省 master）"},
            "folder": {"type": "string", "description": "文件夹归属（可选）"},
        }, "required": ["score_path", "program"]},
        handler=tool_create_track))

    registry.register(ToolSpec(
        name="write_notes",
        description=("按「小节+16分格」写音符：notes=[{bar,grid,len,note|pitch_midi,velocity?}] 或 compact='bar,grid,len,pitch[,vel];…'（大批量推荐，更省 token）；"
                     "重复段落优先用 duplicate_bars。velocity 默认 0.8（支持 0.0–1.0；若批内含 >1.0 自动按 MIDI 0–127 除以 127 归一化）；"
                     "支持跨小节长音、subdiv=16/8T/16T；多 Part 轨须显式传 part；"
                     "音名 C4=60（如 E4 / f#3）；mode=append 追加｜replace 覆盖写入"
                     "（只重写本次涉及的小节范围、范围外保留；无「清空」模式）"),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名"},
            "part": {"description": "Part id 或索引；多 Part/偏移 Part 轨必填"},
            "notes": {"type": "array", "items": {"type": "object"}},
            "compact": {"type": "string", "description": "大批量简写：分号或换行分隔的 'bar,grid,len,pitch[,velocity];…'，如 '1,1,1,36,104;1,5,2,E4,110'"},
            "mode": {"type": "string", "enum": ["append", "replace"]},
            "subdiv": {"type": "string", "enum": ["16", "8T", "16T"], "description": "网格：16=十六分音符；8T/16T=八分/十六分三连音"},
        }, "required": ["score_path"]},
        handler=tool_write_notes))

    registry.register(ToolSpec(
        name="duplicate_bars",
        description="整小节复制（段落复制填充·追加式：目标区原有音符保留）：src 小节范围 → dest 起点；track 省略 = 全轨复制（复刻段落）",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "src_start_bar": {"type": "integer"},
            "src_end_bar": {"type": "integer"},
            "dest_start_bar": {"type": "integer"},
            "track": {"description": "轨索引或轨名（缺省=全轨）"},
            "part": {"description": "Part id 或索引（仅指定 track 时可用）"},
        }, "required": ["score_path", "src_start_bar", "src_end_bar", "dest_start_bar"]},
        handler=tool_duplicate_bars))

    registry.register(ToolSpec(
        name="set_track_mix",
        description="调轨音量、声像、静音/独奏、目标总线与 Send 支路（全部经命令层）",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名"},
            "volume": {"type": "number"},
            "pan": {"type": "number"},
            "mute": {"type": "boolean"},
            "solo": {"type": "boolean"},
            "bus": {"type": "string", "description": "目标总线名或 master"},
            "sends": {"type": "object", "description": "{总线名: 发送量 0..1}；整体替换该轨 Send 表"},
        }, "required": ["score_path"]},
        handler=tool_set_track_mix))

    registry.register(ToolSpec(
        name="manage_routing",
        description="管理总线、文件夹混音与轨道文件夹归属；全部通过 EditBatch 命令层执行",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "action": {
                "type": "string",
                "enum": ["add_bus", "remove_bus", "set_bus_mix", "set_folder_mix", "set_track_folder"],
            },
            "name": {"type": "string", "description": "总线名（add_bus 可省略以自动编号）"},
            "folder": {"type": "string", "description": "文件夹名；set_track_folder 传空串表示移出"},
            "track": {"description": "set_track_folder 用：轨索引或轨名"},
            "volume": {"type": "number"},
            "pan": {"type": "number"},
            "mute": {"type": "boolean"},
            "solo": {"type": "boolean"},
            "output": {"type": "string"},
        }, "required": ["score_path", "action"]},
        handler=tool_manage_routing))

    registry.register(ToolSpec(
        name="set_automation",
        description=(
            "写 track/bus/master 自动化曲线（volume/pan/bend/cc1/cc11/cc64）。"
            "支持秒点与 bar/grid/beat 音乐坐标，默认 upsert；物化 lanes 时自动补道。"
        ),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "target": {"type": "string", "enum": ["track", "bus", "master"]},
            "track": {"description": "target=track 时用：轨索引或轨名"},
            "ref": {"type": "string", "description": "target=bus 时用：总线名"},
            "param": {"type": "string", "enum": ["volume", "pan", "bend", "cc1", "cc11", "cc64"]},
            "mode": {"type": "string", "enum": ["upsert", "replace", "delete_range", "clear"]},
            "points": {
                "type": "array",
                "items": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
            },
            "bar_points": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "bar": {"type": "integer"},
                        "grid": {"type": "number"},
                        "beat": {"type": "number"},
                        "value": {"type": "number"},
                    },
                    "required": ["bar", "value"],
                },
            },
            "range_start": {"type": "number"},
            "range_end": {"type": "number"},
            "bar_range": {
                "type": "array",
                "items": {"type": "integer"},
                "minItems": 2,
                "maxItems": 2,
            },
            "output": {"type": "string"},
        }, "required": ["score_path", "param"]},
        handler=tool_set_automation))

    registry.register(ToolSpec(
        name="import_midi",
        description=(
            "导入仓库内 .mid/.midi：new_tracks 新建声部轨，或 merge_into 合并到目标轨/Part；"
            "按 start_bar 对齐并可选采纳 MIDI 速度/拍号；全部经 EditBatch 落定。"
        ),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "midi_path": {
                "type": "string",
                "description": "仓库根相对路径或仓库内绝对路径（.mid/.midi，≤8MB）",
            },
            "mode": {
                "type": "string",
                "enum": ["new_tracks", "merge_into"],
                "description": "new_tracks=新增轨（默认）；merge_into=并入已有轨",
            },
            "target_track": {
                "description": "mode=merge_into 时必填：轨索引或轨名",
            },
            "part": {
                "description": "merge_into 可选：Part id 或索引；多 Part/偏移 Part 轨必填",
            },
            "start_bar": {
                "type": "integer",
                "description": "导入起点小节（1 起，默认 1）",
            },
            "tempo_policy": {
                "type": "string",
                "enum": ["adopt_if_empty", "keep_project", "adopt_midi"],
                "description": "空工程采纳 / 保留工程 / 总是采纳 MIDI 的速度与拍号",
            },
            "output": {"type": "string"},
        }, "required": ["score_path", "midi_path"]},
        handler=tool_import_midi))

    registry.register(ToolSpec(
        name="list_sources",
        description=("检索本机全局音源/插件库（VST3 / SFZ / SF2）：按关键字/类型/角色过滤并返回稳定 source_id；"
                     "找乐器推荐传 role=\"instrument\"（默认过滤 KS/mod-wheel/冷挂陷阱），找效果插件传 role=\"effect\""),
        parameters={"type": "object", "properties": {
            "query": {"type": "string", "description": "关键字（匹配名称/路径/标签/CID，如 cello、Vital、drum）"},
            "kind": {"type": "string", "enum": ["vst3", "sfz", "sf2"], "description": "可选：按类型过滤"},
            "role": {"type": "string", "enum": ["all", "instrument", "effect"], "description": "可选：按角色过滤（instrument 乐器 / effect 效果插件，默认 all）"},
            "favorites_only": {"type": "boolean", "description": "可选：仅返回收藏项"},
            "include_missing": {"type": "boolean", "description": "可选：是否包含已缺失条目（默认 false）"},
            "include_traps": {"type": "boolean", "description": "可选：是否包含 KS/ModWheel/冷挂静音陷阱（默认 false）"},
            "limit": {"type": "integer", "description": "可选：最大返回条数（默认 50，范围 1..200）"},
        }},
        handler=tool_list_sources))

    registry.register(ToolSpec(
        name="mount_source",
        description=("把全局音源库条目挂到指定轨（S4.2）：VST3/SFZ → program+source_id，"
                     "SF2 → 轨级 soundfont；source_id 来自音源库稳定 id"),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（缺省 0）"},
            "source_id": {"type": "string", "description": "vst3:… / sfz:… / sf2:…"},
            "output": {"type": "string"},
        }, "required": ["score_path", "source_id"]},
        handler=tool_mount_source))

    registry.register(ToolSpec(
        name="freeze_track",
        description=("显式冻结一条 MIDI/插件轨（P83）：渲染 BK1 资产到工程 stem 库并落冻结状态；"
                     "冻结后源侧锁定、混音仍可调；VST2/音频轨不支持"),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（缺省 0）"},
            "force": {"type": "boolean", "description": "已冻结时是否重冻（修复 stale）"},
            "output": {"type": "string"},
        }, "required": ["score_path"]},
        handler=tool_freeze_track))

    registry.register(ToolSpec(
        name="unfreeze_track",
        description="解除显式冻结（P83）：恢复插件轨；冻结资产只解 pin，物理清理交 cache/gc",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（缺省 0）"},
            "output": {"type": "string"},
        }, "required": ["score_path"]},
        handler=tool_unfreeze_track))

    registry.register(ToolSpec(
        name="remove_track",
        description="删除轨道（track = 轨索引或轨名，必填）；该轨的 track 层书签引用同步清理（文件夹变空时连 folder 书签）",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（必填）"},
            "output": {"type": "string"},
        }, "required": ["score_path", "track"]},
        handler=tool_remove_track))

    registry.register(ToolSpec(
        name="rename_track",
        description="重命名轨道（track = 轨索引或轨名；new_name = 新名）；重名拒绝，该轨书签引用同步更新",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（必填）"},
            "new_name": {"type": "string", "description": "新轨道名"},
            "output": {"type": "string"},
        }, "required": ["score_path", "track", "new_name"]},
        handler=tool_rename_track))

    registry.register(ToolSpec(
        name="apply_effect",
        description=("给轨/总线/master 应用效果预设（如 piano-pop-reverb / master-limiter；目标效果链整体替换）。"
                     "target 缺省 track（须给 track）；target=bus 须给 ref=总线名；target=master 无需 track"),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（target=track 时必填）"},
            "preset": {"type": "string"},
            "target": {"type": "string", "enum": ["track", "bus", "master"], "description": "目标层（缺省 track）"},
            "ref": {"type": "string", "description": "总线名（target=bus 时必填）"},
        }, "required": ["score_path", "preset"]},
        handler=tool_apply_effect))

    registry.register(ToolSpec(
        name="fx",
        description=("管理效果链与预设卡（add/set_params/remove/preset/apply_card/save_card/open_editor）："
                     "支持内置效果、VST3 source_id 与双载体预设卡；open_editor 实时优先且不新增工具槽；"
                     "save_card 有 live 编辑器时会先抓取最新 state"),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "action": {"type": "string", "enum": ["add", "set_params", "remove", "preset", "apply_card", "save_card", "open_editor"]},
            "target": {"type": "string", "enum": ["track", "bus", "master"], "description": "目标层（缺省 track）"},
            "track": {"description": "轨索引或轨名（target=track 时必填）"},
            "ref": {"type": "string", "description": "总线名（target=bus 时必填）"},
            "type": {"type": "string", "description": "add 用：内置效果名（reverb/brickwall 等）或 vst3"},
            "source_id": {"type": "string", "description": "add / apply_card 用：VST3 source_id"},
            "index": {"type": "integer", "description": "set_params / remove / save_card / apply_card / open_editor 用：效果槽下标"},
            "params": {"type": "object", "description": "add 可选初始参数 / set_params 必填部分更新字典"},
            "preset": {"type": "string", "description": "preset 用：内置效果预设名"},
            "card_id": {"type": "string", "description": "apply_card / save_card 用：用户预设卡 ID"},
            "role": {"type": "string", "enum": ["effect", "instrument"], "description": "save_card 用：效果卡或乐器卡"},
            "name": {"type": "string", "description": "save_card 用：预设卡名称"},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "save_card 可选标签"},
            "notes": {"type": "string", "description": "save_card 可选备注"},
            "capture_state": {"type": "boolean", "description": "save_card 是否捕获二进制状态（默认 true）"},
            "replace": {"type": "boolean", "description": "apply_card 乐器卡不匹配时是否切源替换（默认 false）"},
            "output": {"type": "string"},
        }, "required": ["score_path", "action"]},
        handler=tool_fx))

    registry.register(ToolSpec(
        name="inspect_fx",
        description=("只读按需查询效果链、参数与用户预设卡（cards=true / card_id=...)"),
        parameters={"type": "object", "properties": {
            "project": {"type": "string", "description": "可选：工程名（MCP 场景）"},
            "score_path": {"type": "string", "description": "可选：score json 路径"},
            "target": {"type": "string", "enum": ["track", "bus", "master"]},
            "track": {"description": "可选：轨索引或轨名"},
            "ref": {"type": "string", "description": "可选：总线名"},
            "index": {"type": "integer", "description": "可选：效果槽下标"},
            "kind": {"type": "string", "description": "可选：内置效果类型名"},
            "source_id": {"type": "string", "description": "可选：VST3 效果器 source_id"},
            "cards": {"type": "boolean", "description": "可选：true 列出用户库匹配的预设卡"},
            "card_id": {"type": "string", "description": "可选：查看指定预设卡完整 JSON"},
            "role": {"type": "string", "enum": ["effect", "instrument"], "description": "可选：按 role 过滤预设卡"},
            "query": {"type": "string", "description": "可选：参数名或预设卡关键字筛选"},
            "limit": {"type": "integer", "description": "可选：返回数量上限（默认 30）"},
        }},
        handler=tool_inspect_fx))

    registry.register(ToolSpec(
        name="apply_pattern",
        description=("往鼓轨落内置鼓型：2 套 6/8 术力口型 + 4 套 4/4 常用型；"
                     "多 Part 轨须显式传 part；crash=true 加段头镲"),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（缺省 0）"},
            "part": {"description": "Part id 或索引；多 Part/偏移 Part 轨必填"},
            "pattern": {"type": "string", "enum": list(_DRUM_PATTERNS)},
            "start_bar": {"type": "integer"},
            "bars": {"type": "integer"},
            "crash": {"type": "boolean"},
        }, "required": ["score_path", "pattern"]},
        handler=tool_apply_pattern))

    registry.register(ToolSpec(
        name="analyze_levels",
        description="渲染各轨 stem 测 RMS（整段+最响窗口）+ 混音峰值——多轨音量平衡的判断依据",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "window_sec": {"type": "number"},
        }, "required": ["score_path"]},
        handler=tool_analyze_levels))

    registry.register(ToolSpec(
        name="export_audio",
        description="渲染（含效果链，立体声）→ 导出 mp3（ffmpeg 320k）或 wav",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "out": {"type": "string", "description": "输出路径（mp3 时给 .mp3）"},
            "format": {"type": "string", "enum": ["mp3", "wav"]},
            "bit_depth": {
                "type": "integer",
                "enum": [16, 24, 32],
                "description": "WAV 位深；live 仅支持 16/24/32",
            },
            "sample_rate": {
                "type": "integer",
                "description": "期望采样率；与 live sidecar 不一致时自动离线回退",
            },
            "channels": {
                "type": "integer",
                "description": "声道数；当前 live 复用仅支持立体声（2）",
            },
            "tracks": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "可选轨过滤；非完整 live 图时自动离线回退",
            },
        }, "required": ["score_path", "out"]},
        handler=tool_export_audio))

    registry.register(ToolSpec(
        name="export_midi",
        description="Score → MIDI 文件（含 tempo/拍号/音色；鼓轨走 ch10）",
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "out": {"type": "string", "description": "输出路径（缺省与 score 同目录同名 .mid）"},
        }, "required": ["score_path"]},
        handler=tool_export_midi))

    registry.register(ToolSpec(
        name="read_text",
        description=("读取仓库内文本文件（预设 json / 技能 md / 文档）。整读上限 400KB（截断 60K 字符）；"
                     "大文件（>400KB）须分段：match=子串 定位（带行号，≤50 条）或 offset/limit 按行读段（1-based，limit 默认 200；分段上限 25MB）"),
        parameters={"type": "object", "properties": {
            "path": {"type": "string", "description": "仓库内相对路径或绝对路径（如 presets/arrangements/wotaiko-fast-6-8.json）"},
            "match": {"type": "string", "description": "可选：子串筛选（不区分大小写），返回命中行与行号（最多 50 条）"},
            "offset": {"type": "integer", "description": "可选：起始行号（1-based）"},
            "limit": {"type": "integer", "description": "可选：读取行数（默认 200）"},
        }, "required": ["path"]},
        handler=tool_read_text))

    # ---- 批L L1-3：VST3 参数 / 预设 ----

    registry.register(ToolSpec(
        name="list_instrument_params",
        description=("列 VST3 插件参数（策展层优先：中文别名/建议值；query=子串检索全量机器表；"
                     "有工程上下文时附该轨当前参数 diff）。支持 source_id、plugin（路径或 source_id）、或 score_path/name + track 指轨"),
        parameters={"type": "object", "properties": {
            "source_id": {"type": "string", "description": "VST3 音源 source_id（来自 list_sources，如 vst3:file-...）"},
            "plugin": {"type": "string", "description": "或：VST3 路径（bundle 或内层二进制；亦兼容 source_id）"},
            "score_path": {"type": "string", "description": "或：score json 路径 + track"},
            "name": {"type": "string", "description": "或：工程名（MCP 场景）+ track"},
            "track": {"description": "轨索引或轨名（配合 score_path/name；缺省 0）"},
            "query": {"type": "string", "description": "子串检索参数名/中文别名（可选）"},
            "curated_only": {"type": "boolean", "description": "只看策展层（可选）"},
            "limit": {"type": "integer", "description": "条数上限（默认 40）"},
        }, "required": []},
        handler=tool_list_instrument_params))

    registry.register(ToolSpec(
        name="set_instrument_param",
        description=("设/清 VST3 音源轨一条参数 diff（归一 0..1；不给 value=清除该参数回默认）。"
                     "param 可给名称/中文别名/下标（先 list_instrument_params 核对）——经命令层落定"),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（缺省 0）"},
            "param": {"type": "string", "description": "参数名 / 中文别名 / 下标"},
            "value": {"type": "number", "description": "归一化值 0..1（省略=清除）"},
            "output": {"type": "string"},
        }, "required": ["score_path", "param"]},
        handler=tool_set_instrument_param))

    registry.register(ToolSpec(
        name="load_instrument_preset",
        description=("挂/清 VST3 音源轨预设引用（kind=vstpreset/fxp/state；path 相对=工程内、绝对=只读引用；"
                     "不指定 path=清除）。预设为基座、参数 diff 叠其上——经命令层落定"),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（缺省 0）"},
            "kind": {"type": "string", "enum": ["vstpreset", "fxp", "state"]},
            "path": {"type": "string", "description": "预设文件路径（省略=清除引用）"},
            "output": {"type": "string"},
        }, "required": ["score_path"]},
        handler=tool_load_instrument_preset))

    registry.register(ToolSpec(
        name="open_instrument_editor",
        description=("打开 vst3: 音源轨的插件编辑器窗口；默认等待关窗并把 .state 自动保存为 "
                     "instrument.preset（催捐/授权/界面唤醒类插件的过桥入口；worker 级单窗口）"),
        parameters={"type": "object", "properties": {
            "score_path": {"type": "string"},
            "track": {"description": "轨索引或轨名（缺省 0）"},
            "wait_close": {
                "type": "boolean",
                "default": True,
                "description": "是否等待窗口关闭并自动保存 .state（默认 true）",
            },
            "wait_timeout": {
                "type": "number",
                "description": "同步等待预算（秒；缺省读 TSOV_MCP_EDITOR_WAIT 或 150）",
            },
        }, "required": ["score_path"]},
        handler=tool_open_instrument_editor))
