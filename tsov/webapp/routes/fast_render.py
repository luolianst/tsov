"""Shared workbench and agent operations for fast freeze and preview WAVs."""
from __future__ import annotations

import copy
import math
import tempfile
import threading
import uuid
from concurrent.futures import CancelledError
from pathlib import Path

import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from ...host.cache import StemStore
from ...host.command import EditBatch
from ...host.device import write_wav
from ...host.diagnostics import scan_silent_instruments
from ...host.export import _slice_range, _subtype_of
from ...host.freeze import save_fast_asset
from ...host.mix import render_buses
from ...host.part_bounce import ContinuousRequired, bounce_parts
from ...host.vst_worker import VstWorkerCancelled
from ..helpers import project_state
from ..models import FastRenderIn


def _version(proj):
    return f"{proj._disk_mtime}:{proj._rev}"


def _render(state, proj, body, cancel, commit_lock):
    def current():
        with proj._lock:
            return (_version(proj) == body.expected_version
                    and (proj.root / "score.json").stat().st_mtime_ns == proj._disk_mtime
                    and state.projects.get(proj.name) is proj)

    def guard():
        if cancel.is_set():
            raise CancelledError()
        if not current():
            raise HTTPException(409, "工程已变化，已丢弃本次结果")

    with proj._lock:
        guard()
        score = copy.deepcopy(proj.score)
    idx = body.track
    if idx is not None and idx >= len(score.tracks):
        raise HTTPException(404, "轨道不存在")
    engine = state.engine()
    sr = int(engine.samplerate)
    store = StemStore(proj.root)
    details = []
    result = dict(ok=True, request_id=body.request_id, action=body.action,
                  track=idx, samplerate=sr, tracks=details)

    def segmented(i):
        audio = bounce_parts(score, i, project_root=proj.root, sample_rate=sr,
                             max_workers=body.workers, cancel_event=cancel, is_current=current)
        details.append(dict(track=i, mode="fast", segments=len(audio.segments),
                            reused=len(audio.segments)-len(audio.rendered),
                            rendered=list(audio.rendered), workers=audio.workers,
                            spans=[dict(start=s.start / sr, stop=s.stop / sr, preroll=s.render_from / sr,
                                        reason=why) for s, why in zip(audio.segments, audio.reasons)]))
        return audio.audio

    if body.action == "freeze":
        if idx is None or body.range is not None:
            raise HTTPException(400, "快速冻结需要指定一条完整轨道")
        track = score.tracks[idx]
        if track.freeze and not body.force:
            raise HTTPException(409, "轨道已冻结，请明确选择重冻")
        audio = segmented(idx)
        guard()
        with commit_lock, proj._lock:
            guard()
            meta = save_fast_asset(store, score, idx, sr, audio)
            batch = EditBatch("快速冻结").add("freeze_track", track=idx, value={**meta, "force": body.force})
            applied = proj.apply_batch(batch, expected_version=body.expected_version)
            if not applied.get("ok"):
                raise HTTPException(409, "；".join(applied.get("errors") or ["快速冻结未写入"]))
            result.update(mode="fast", freeze=dict(proj.score.tracks[idx].freeze), version=_version(proj))
        state.bus.publish(proj.name, "state_updated", project_state(proj))
        return result

    subtype = _subtype_of(body.bit_depth)
    if body.range is not None:
        a, b = body.range
        if not (0 <= a < b and math.isfinite(b)):
            raise HTTPException(400, "试听选段无效")

    def preview_source(i, tr):
        guard()
        if tr.freeze:
            details.append(dict(track=i, mode="frozen", source=tr.freeze.get("render_mode", "continuous")))
        elif (tr.instrument.program or "").startswith("vst3:") and tr.notes:
            if Path(tr.instrument.program[5:]).name.lower() == "pianophysics.vst3":
                try:
                    return segmented(i)
                except ContinuousRequired as exc:
                    # Only planned incompatibilities may use ordinary rendering.
                    if str(exc) not in {"unsupported_source", "performance_events", "no_safe_cut"}:
                        raise
                    details.append(dict(track=i, mode="continuous", reason=str(exc)))
        return None

    session = engine.load(score, base_dir=proj.root)
    stats = {}
    try:
        audio = render_buses(session, sr, only_track=idx, cache=store,
                             include_bus_processing=idx is None, include_master_processing=idx is None,
                             preview_source=preview_source, cancel_event=cancel, stats=stats)
    finally:
        session.close()
    guard()
    if body.range is not None:
        audio = _slice_range(audio, sr, body.range)
    if not np.isfinite(audio).all() or not np.any(audio):
        raise HTTPException(409, "试听没有有效声音，请检查静音、独奏及选段")
    silent = scan_silent_instruments(score, stats.get("stem_peaks", {}))
    # Only a completed, current WAV is addressable by the download route.
    folder = proj.root / "exports" / "previews"
    folder.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    final = folder / f"{token}.wav"
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        staging = Path(tmp) / "preview.wav"
        write_wav(audio, staging, sr, subtype=subtype)
        with commit_lock, proj._lock:
            guard()
            staging.replace(final)
    modes = {item["mode"] for item in details}
    mode = "fast" if "fast" in modes else ("frozen" if "frozen" in modes else "continuous")
    return dict(result, mode=mode, file=str(final.relative_to(proj.root).as_posix()), token=token,
                silent_tracks=[dict(track=w["track"], name=w["name"]) for w in silent],
                frames=len(audio), bit_depth=subtype, range=body.range, version=body.expected_version)


def register(app: FastAPI) -> None:
    jobs = {}
    lock = threading.Lock()

    @app.post("/api/projects/{name}/fast-render/cancel/{request_id}")
    def cancel_render(name: str, request_id: str):
        with lock:
            cancel = jobs.get((name, request_id))
            if cancel is not None:
                cancel.set()
            return {"ok": True, "requested": cancel is not None}

    @app.post("/api/projects/{name}/fast-render")
    def fast_render(name: str, body: FastRenderIn):
        state = app.state.tsov
        proj = state.get_project(name, activate=False)
        key = (name, body.request_id)
        cancel = threading.Event()
        with lock:
            if any(n == name for n, _ in jobs):
                raise HTTPException(409, "本工程正在快速渲染")
            jobs[key] = cancel
        try:
            return _render(state, proj, body, cancel, lock)
        except (CancelledError, VstWorkerCancelled) as exc:
            raise HTTPException(409, "快速渲染已取消" if cancel.is_set() else "工程或音源已变化，已丢弃结果") from exc
        except ContinuousRequired as exc:
            raise HTTPException(409, f"无法分段，请使用普通模式（{exc}）") from exc
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(400, f"快速渲染失败 · {exc}") from exc
        finally:
            with lock:
                jobs.pop(key, None)

    @app.get("/api/projects/{name}/fast-render/audio/{token}")
    def preview_file(name: str, token: uuid.UUID):
        root = app.state.tsov.project_root(name).resolve()
        path = (root / "exports" / "previews" / f"{token.hex}.wav").resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise HTTPException(404, "试听文件不存在")
        return FileResponse(path, media_type="audio/wav", filename=f"preview-{token.hex[:8]}.wav",
                            content_disposition_type="inline")
