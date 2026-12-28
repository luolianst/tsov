"""上次全曲预览快照（B2：`last-preview.wav` 与结构/音符/混音指纹绑定）。

存放在 `<project.root>/.preview-cache/`（独立于会被 `StemStore.gc` 清理的 `.render-cache/`），
供冷启动尚未就绪时零等待试听，并通过 `state = fresh | stale | missing` 严格区分快照与实时引擎。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import time
from typing import Any
from urllib.parse import quote
import uuid
import wave

from ..host.cache import StemStore
from ..host.host_client import HostError
from .audition_history import register_audition
from .live_transport import LiveSyncError, LiveUnsupported

PREVIEW_DIR_NAME = ".preview-cache"
PREVIEW_WAV_NAME = "last-preview.wav"
PREVIEW_META_NAME = "last-preview.meta.json"


def snapshot_paths(project_root: Path) -> tuple[Path, Path]:
    """Return ``(wav_path, meta_path)`` under ``<project_root>/.preview-cache/``."""

    preview_dir = Path(project_root) / PREVIEW_DIR_NAME
    return preview_dir / PREVIEW_WAV_NAME, preview_dir / PREVIEW_META_NAME


def score_preview_fingerprint(project: Any) -> str:
    """Compute a deterministic fingerprint across score content and referenced audio clips."""

    score = getattr(project, "score", None)
    root = Path(getattr(project, "root", "."))
    payload: dict[str, Any] = {
        "score": score.to_dict() if hasattr(score, "to_dict") else {},
        "clips": [],
    }
    clips_info: list[tuple[str, int, int]] = []
    for track in list(getattr(score, "tracks", None) or []):
        if str(getattr(track, "kind", "midi") or "midi") != "audio":
            continue
        clip_list = track.audio_clips() if callable(getattr(track, "audio_clips", None)) else []
        for clip in clip_list:
            raw = str((clip or {}).get("file") or "").strip()
            if not raw:
                continue
            p = Path(raw)
            if not p.is_absolute():
                p = root / p
            try:
                st = p.stat()
                clips_info.append((raw, int(st.st_size), int(st.st_mtime_ns)))
            except OSError:
                clips_info.append((raw, -1, -1))
    payload["clips"] = sorted(clips_info)
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _wav_duration_seconds(path: Path) -> float:
    try:
        import soundfile as sf

        info = sf.info(str(path))
        if info.frames > 0 and info.samplerate > 0:
            return round(float(info.frames) / float(info.samplerate), 3)
    except Exception:  # noqa: BLE001 -- fallback to stdlib wave
        pass
    try:
        with wave.open(str(path), "rb") as wf:
            frames = int(wf.getnframes())
            rate = int(wf.getframerate() or 1)
            if frames > 0 and rate > 0:
                return round(float(frames) / float(rate), 3)
    except (OSError, wave.Error):
        pass
    return 0.0


def _audio_url(project_name: str, version: int | float | None) -> str:
    encoded = quote(str(project_name or ""), safe="")
    suffix = f"?v={int(round(float(version) * 1000))}" if version else ""
    return f"/api/projects/{encoded}/preview-snapshot/audio{suffix}"


def read_preview_snapshot_status(project: Any) -> dict[str, Any]:
    """Read current snapshot status (`missing` | `fresh` | `stale`) without blocking."""

    root = Path(project.root)
    wav_path, meta_path = snapshot_paths(root)
    current_fp = score_preview_fingerprint(project)
    if not wav_path.is_file():
        return {
            "ok": True,
            "state": "missing",
            "exists": False,
            "rev": None,
            "updated_at": None,
            "duration": 0.0,
            "fingerprint": None,
            "current_fingerprint": current_fp,
            "source": None,
            "url": None,
        }

    meta: dict[str, Any] = {}
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except (OSError, ValueError):
            meta = {}

    snap_fp = str(meta.get("fingerprint") or "").strip() or None
    state = "fresh" if (snap_fp is not None and snap_fp == current_fp) else "stale"
    updated_at = meta.get("updated_at")
    if updated_at is None:
        try:
            updated_at = round(float(wav_path.stat().st_mtime), 3)
        except OSError:
            updated_at = None
    duration = float(meta.get("duration") or 0.0) or _wav_duration_seconds(wav_path)
    rev = meta.get("rev")
    return {
        "ok": True,
        "state": state,
        "exists": True,
        "rev": int(rev) if isinstance(rev, (int, float)) else rev,
        "updated_at": updated_at,
        "duration": round(duration, 3),
        "fingerprint": snap_fp,
        "current_fingerprint": current_fp,
        "source": str(meta.get("source") or "export"),
        "url": _audio_url(getattr(project, "name", ""), updated_at),
    }


def save_preview_snapshot_from_wav(
    project: Any,
    src_wav: str | Path,
    *,
    source: str = "export",
) -> dict[str, Any]:
    """Persist ``last-preview.wav`` + ``last-preview.meta.json`` atomically from a mix WAV."""

    src = Path(src_wav)
    if not src.is_file():
        raise FileNotFoundError(f"预览源音频不存在：{src}")

    wav_path, meta_path = snapshot_paths(Path(project.root))
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_wav = wav_path.with_name(f"{wav_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    shutil.copyfile(src, tmp_wav)
    tmp_wav.replace(wav_path)

    now = round(time.time(), 3)
    duration = _wav_duration_seconds(wav_path)
    fp = score_preview_fingerprint(project)
    rev = int(getattr(project, "_rev", 0) or 0)
    meta = {
        "fingerprint": fp,
        "rev": rev,
        "updated_at": now,
        "duration": duration,
        "source": str(source or "export"),
    }
    tmp_meta = meta_path.with_name(f"{meta_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_meta.replace(meta_path)
    return read_preview_snapshot_status(project)


def publish_preview_snapshot_event(state: Any, project: Any, status: dict[str, Any] | None = None) -> None:
    """Publish current snapshot status over SSE without raising on transient bus issues."""

    payload = dict(status or read_preview_snapshot_status(project))
    try:
        state.bus.publish(project.name, "preview_snapshot", payload)
    except Exception:  # noqa: BLE001
        pass


def rebuild_preview_snapshot(state: Any, project: Any) -> dict[str, Any]:
    """Render a full-mix WAV via live bounce (or offline fallback) and save as preview snapshot."""

    wav_path, _ = snapshot_paths(Path(project.root))
    tmp_dir = wav_path.parent / f"_rebuild-{uuid.uuid4().hex[:8]}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_mix = tmp_dir / "mix.wav"
    render_source = "live_bounce"
    try:
        rendered = False
        try:
            state.live.bounce_offline(
                project,
                out_wav=str(tmp_mix),
                start=0.0,
                bit_depth=16,
            )
            rendered = tmp_mix.is_file()
        except (LiveUnsupported, LiveSyncError, HostError, OSError, RuntimeError):
            rendered = False

        if not rendered:
            render_source = "offline"
            engine = state.engine()
            session = engine.load(project.score, base_dir=project.root)
            try:
                engine.export(
                    session,
                    tmp_dir,
                    mix=True,
                    buses=False,
                    stems=False,
                    midi=False,
                    midi_stems=False,
                    bit_depth=16,
                    cache=StemStore(project.root),
                )
            finally:
                session.close()
            if not tmp_mix.is_file():
                raise RuntimeError("生成预览快照失败：未产出混音音频")

        status = save_preview_snapshot_from_wav(project, tmp_mix, source=render_source)
        duration = float(status.get("duration") or _wav_duration_seconds(tmp_mix))
        tracks = list(range(len(project.score.tracks)))
        history = register_audition(
            project,
            source="user",
            tracks=tracks,
            track_names=[track.name for track in project.score.tracks],
            ranges=[[0.0, duration]],
            revision=int(getattr(project, "_rev", 0) or 0),
            files=[{"path": str(tmp_mix), "start": 0.0, "end": duration, "duration": duration}],
        )
        status["history_id"] = history["id"]
        publish_preview_snapshot_event(state, project, status)
        return status
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
