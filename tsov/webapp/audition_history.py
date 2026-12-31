"""P28 · 工程内试听历史：来源、版本与音频引用。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from ..core.score import parse_time_signature

HISTORY_DIR = Path(".preview-cache") / "auditions"
HISTORY_FILE = HISTORY_DIR / "history.json"
AUDIO_DIR = HISTORY_DIR / "files"
TEMP_DIR = HISTORY_DIR / "tmp"
TEMP_FILE = HISTORY_DIR / "temporary.json"
_lock = threading.RLock()
_AUDIO_NAME = re.compile(r"^[0-9a-f]{32}\.(?:m4a|wav)$")
_TEMP_NAME = re.compile(r"^[0-9a-f]{32}\.wav$")
TEMP_MAX_AGE_SECONDS = 24 * 60 * 60


def _path_under_root(project: Any, relative: Path) -> Path:
    root = Path(project.root).resolve()
    path = (root / relative).resolve()
    if path != root / relative:
        raise ValueError("试听历史不能重定向到其他目录或文件")
    return path


def _history_path(project: Any) -> Path:
    return _path_under_root(project, HISTORY_FILE)


def _audio_dir(project: Any) -> Path:
    return _path_under_root(project, AUDIO_DIR)


def _temporary_dir(project: Any) -> Path:
    return _path_under_root(project, TEMP_DIR)


def _temporary_index(project: Any) -> Path:
    return _path_under_root(project, TEMP_FILE)


def _read(project: Any) -> list[dict[str, Any]]:
    path = _history_path(project)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"试听历史索引无法读取：{exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema") != 1 or not isinstance(payload.get("records"), list):
        raise RuntimeError("试听历史索引格式不受支持")
    return [row for row in payload["records"] if isinstance(row, dict)]


def _write(project: Any, records: list[dict[str, Any]]) -> None:
    path = _history_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps({"schema": 1, "records": records}, ensure_ascii=False, indent=2),
                        encoding="utf-8")
        os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def _read_temporary(project: Any) -> list[dict[str, Any]]:
    path = _temporary_index(project)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"试听临时文件登记无法读取：{exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema") != 1 or not isinstance(payload.get("files"), list):
        raise RuntimeError("试听临时文件登记格式不受支持")
    return [row for row in payload["files"] if isinstance(row, dict)]


def _write_temporary(project: Any, files: list[dict[str, Any]]) -> None:
    path = _temporary_index(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps({"schema": 1, "files": files}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _temporary_path(project: Any, filename: str) -> Path | None:
    if not _TEMP_NAME.fullmatch(str(filename or "")):
        return None
    directory = _temporary_dir(project).resolve()
    path = directory / filename
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if resolved.parent != directory:
        return None
    return path


def register_temporary_audition(project: Any, path: str | Path, *, now: float | None = None) -> dict[str, Any]:
    """登记本次工作台生成并仍可即时回放的 WAV，保存内容指纹用于安全过期清理。"""
    source = Path(path)
    filename = source.name
    target = _temporary_path(project, filename)
    if target is None or source.resolve() != target or source.is_symlink() or not source.is_file():
        raise ValueError("试听临时音频不在登记目录或文件名无效")
    stamp = round(float(now if now is not None else time.time()), 3)
    row = {"file": filename, "sha256": _sha256(source), "created_at": stamp,
           "last_accessed_at": stamp, "protected": False}
    with _lock:
        files = _read_temporary(project)
        if any(item.get("file") == filename for item in files):
            raise RuntimeError("试听临时音频已登记")
        files.append(row)
        _write_temporary(project, files)
    return dict(row)


def touch_temporary_audition(project: Any, filename: str, *, now: float | None = None) -> bool:
    """回放临时 WAV 时续期，防止正在使用的近期片段被过期清理。"""
    path = _temporary_path(project, filename)
    if path is None or path.is_symlink() or not path.is_file():
        return False
    with _lock:
        files = _read_temporary(project)
        found = False
        stamp = round(float(now if now is not None else time.time()), 3)
        for item in files:
            if item.get("file") == filename:
                try:
                    same_content = _sha256(path) == str(item.get("sha256") or "")
                except OSError:
                    same_content = False
                if not same_content:
                    item["protected"] = True
                    _write_temporary(project, files)
                    return False
                item["last_accessed_at"] = stamp
                found = True
                break
        if found:
            _write_temporary(project, files)
        return found


def cleanup_temporary_auditions(
    project: Any, *, now: float | None = None, max_age_seconds: int = TEMP_MAX_AGE_SECONDS,
) -> int:
    """只删登记过、超期、未被历史引用且内容指纹未变的工作台临时 WAV。"""
    stamp = float(now if now is not None else time.time())
    cutoff = stamp - max(0, int(max_age_seconds))
    removed = 0
    with _lock:
        try:
            files = _read_temporary(project)
            history = _read(project)
        except RuntimeError:
            return 0
        references = {
            str(item.get("file") or "")
            for record in history
            for item in (record.get("files") or [])
            if isinstance(item, dict)
        }
        keep: list[dict[str, Any]] = []
        for row in files:
            filename = str(row.get("file") or "")
            try:
                last_seen = float(row.get("last_accessed_at") or row.get("created_at") or stamp)
            except (TypeError, ValueError):
                keep.append({**row, "protected": True})
                continue
            if (row.get("protected") or filename in references or last_seen >= cutoff):
                keep.append(row)
                continue
            path = _temporary_path(project, filename)
            if path is None or path.is_symlink():
                keep.append({**row, "protected": True})
                continue
            if not path.exists():
                continue
            try:
                if _sha256(path) != str(row.get("sha256") or ""):
                    keep.append({**row, "protected": True})
                    continue
                path.unlink()
                removed += 1
            except OSError:
                keep.append(row)
        if len(keep) != len(files) or any(a != b for a, b in zip(keep, files)):
            _write_temporary(project, keep)
    return removed


def _store_audio(project: Any, sources: list[Path]) -> list[tuple[str, str, bool]]:
    """Encode one audition in one process. Publish only a complete set of files."""
    for source in sources:
        if not source.is_file():
            raise FileNotFoundError(f"试听音频不存在：{source}")
    directory = _audio_dir(project)
    directory.mkdir(parents=True, exist_ok=True)
    ids = [uuid4().hex for _ in sources]
    temps = [directory / f".{uid}.tmp.m4a" for uid in ids]
    published = []
    try:
        encoded = False
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg and all(path.suffix.lower() == ".wav" for path in sources):
            args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
            for path in sources:
                args.extend(["-i", str(path)])
            for i, temp in enumerate(temps):
                args.extend(["-map", f"{i}:a:0", "-vn", "-c:a", "aac", "-b:a", "320k",
                             "-movflags", "+faststart", str(temp)])
            try:
                proc = subprocess.run(args, capture_output=True, timeout=180, check=False)
                encoded = proc.returncode == 0 and all(t.is_file() and t.stat().st_size for t in temps)
            except (OSError, subprocess.TimeoutExpired):
                pass
        result = []
        for uid, source, temp in zip(ids, sources, temps, strict=True):
            mp4 = encoded or source.suffix.lower() == ".m4a"
            final = directory / (uid + (".m4a" if mp4 else ".wav"))
            if not encoded:
                shutil.copyfile(source, temp)
            os.replace(temp, final)
            published.append(final)
            result.append((final.name, "audio/mp4" if mp4 else "audio/wav", encoded))
        return result
    except Exception:
        for path in published:
            path.unlink(missing_ok=True)
        raise
    finally:
        for temp in temps:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def register_audition(
    project: Any,
    *,
    source: str,
    tracks: list[int],
    track_names: list[str] | None = None,
    ranges: list[list[float]] | None = None,
    revision: int | None = None,
    seq: int | None = None,
    comparison: str | None = None,
    rendered_score=None,
    files: list[dict[str, Any]],
) -> dict[str, Any]:
    """Copy rendered audio into immutable history files and atomically append metadata."""
    if source not in ("user", "agent"):
        raise ValueError("试听来源必须是 user 或 agent")
    if not files:
        raise ValueError("试听至少需要一个音频文件")
    record_id = uuid4().hex
    stored = _store_audio(project, [Path(item["path"]) for item in files])
    copied: list[dict[str, Any]] = []
    try:
        for item, (name, media_type, encoded) in zip(files, stored, strict=True):
            copied.append({
                "file": name,
                "media_type": media_type,
                "duration": round(float(item.get("duration") or 0), 6),
                "start": round(float(item.get("start") or 0), 6),
                "end": round(float(item.get("end") or 0), 6),
                "encoded_aac": encoded,
            })
        score = rendered_score or getattr(project, "score", None)
        bars = []
        if score is not None:
            num, den = parse_time_signature(score.time_signature)
            span = 240 * num / den / (score.tempo or 120)
            bars = [[math.floor(a / span) + 1, math.ceil(b / span)] for a, b in (ranges or [])]
        record = {
            "id": record_id,
            "created_at": round(time.time(), 3),
            "source": source,
            "tracks": [int(i) for i in tracks],
            "track_names": [str(n) for n in (track_names or [])],
            "ranges": [[round(float(a), 6), round(float(b), 6)] for a, b in (ranges or [])],
            "revision": revision,
            "bars": bars,
            "seq": seq,
            "comparison": str(comparison) if comparison is not None else None,
            "files": copied,
        }
        with _lock:
            records = _read(project)
            records.append(record)
            _write(project, records)
        return _public_record(project, record)
    except Exception:
        # Failed registrations never leave a misleading history row or orphaned files.
        directory = _audio_dir(project)
        for name, _, _ in stored:
            try:
                (directory / name).unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _public_record(project: Any, row: dict[str, Any]) -> dict[str, Any]:
    encoded_project = quote(str(getattr(project, "name", "")), safe="")
    files = []
    for item in row.get("files") or []:
        filename = str(item.get("file") or "")
        path = _audio_dir(project) / filename
        safe = bool(_AUDIO_NAME.fullmatch(filename))
        exists = safe and path.is_file() and path.resolve().is_relative_to(_audio_dir(project).resolve())
        files.append({
            **item,
            "exists": bool(exists),
            "local_path": str(path.resolve()) if exists else None,
            "url": (f"/api/projects/{encoded_project}/audition-history/audio/{filename}" if exists else None),
        })
    return {**row, "files": files, "available": bool(files) and all(f["exists"] for f in files)}


def list_auditions(
    project: Any,
    *,
    query: str = "",
    source: str | None = None,
    track: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Return newest-first project history; missing files stay visible with unavailable status."""
    if source not in (None, "user", "agent"):
        raise ValueError("source 只能是 user 或 agent")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("limit 必须在 1 至 1000 之间")
    if type(offset) is not int or offset < 0:
        raise ValueError("offset 必须为非负整数")
    if track is not None and (type(track) is not int or track < 0):
        raise ValueError("track 必须是非负轨号")
    needle = str(query or "").strip().casefold()
    with _lock:
        rows = list(reversed(_read(project)))
    rows = [row for row in rows if source is None or row.get("source") == source]
    rows = [row for row in rows if track is None or track in (row.get("tracks") or [])]
    if needle:
        rows = [row for row in rows if needle in " ".join((
            str(row.get("id") or ""), str(row.get("source") or ""),
            " ".join(str(x) for x in (row.get("track_names") or [])),
            " ".join(str(x) for x in (row.get("tracks") or [])),
            str(row.get("created_at") or ""),
            " ".join(str(x) for x in (row.get("ranges") or [])),
            " ".join(str(x) for x in (row.get("bars") or [])),
            str(row.get("revision") or ""), str(row.get("seq") or ""),
            str(row.get("comparison") or ""),
        )).casefold()]
    total = len(rows)
    return {"ok": True, "project": str(getattr(project, "name", "")), "total": total,
            "records": [_public_record(project, row) for row in rows[offset:offset+limit]]}


def resolve_history_audio(project: Any, filename: str) -> Path | None:
    if not _AUDIO_NAME.fullmatch(str(filename or "")):
        return None
    with _lock:
        try:
            registered = any(
                item.get("file") == filename
                for record in _read(project)
                for item in (record.get("files") or [])
                if isinstance(item, dict)
            )
        except RuntimeError:
            return None
    if not registered:
        return None
    directory = _audio_dir(project).resolve()
    path = directory / filename
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if resolved.parent != directory or not resolved.is_file():
        return None
    return resolved
