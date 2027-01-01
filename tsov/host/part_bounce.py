"""Opt-in offline PianoPhysics rendering. Never writes score or frozen assets."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import soundfile as sf

from ..core.score import Score
from .cache import DIRNAME
from .effect import apply_effect_chain, effect_tail_seconds, resolve_vst3_binary
from .host_client import DEFAULT_HOST, HostClient
from .part_render import Segment, frame_events, plan_segments


_MIB = 1024 * 1024
_MAX_WORKERS = 6
_CACHE_LIMIT = 512 * _MIB
_BATCH = threading.Lock()


class ContinuousRequired(RuntimeError):
    """Fast render could not be certified. Caller may render continuously."""


@dataclass(frozen=True)
class PartBounce:
    audio: np.ndarray
    segments: tuple[Segment, ...]
    rendered: tuple[int, ...]  # zero-based, in timeline order
    workers: int
    job_seconds: tuple[float, ...]
    effects_seconds: float
    reasons: tuple[str, ...]


def _available_bytes() -> int:
    if os.name == "nt":
        import ctypes

        # MEMORYSTATUSEX begins with two DWORDs followed by seven DWORDLONGs.
        status = (ctypes.c_ulonglong * 8)()
        status[0] = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return 0
        return int(status[2])
    try:
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return 0


def _revision(*paths: Path) -> str:
    digest = hashlib.sha256(b"piano-native-float32-overlap10-v1")
    for item in paths:
        part = hashlib.sha256()
        with item.open("rb") as f:
            for chunk in iter(lambda: f.read(_MIB), b""):
                part.update(chunk)
        digest.update(part.digest())
    return digest.hexdigest()


def _check_audio(audio, length: int) -> None:
    if (audio.shape != (length, 2) or not np.isfinite(audio).all()
            or max(float(audio.max()), -float(audio.min())) < 1e-6):
        raise ContinuousRequired("invalid_or_silent_audio")


def _checksum(key, data):
    digest = hashlib.sha256(key.encode("ascii"))
    digest.update(data)
    return digest.digest()


def _read(db, segment, dest):
    row = db.execute("SELECT checksum, pcm FROM dry WHERE key=? AND length(pcm)=?",
                     (segment.key, dest.nbytes)).fetchone()
    if row is None or not isinstance(row[1], bytes) or row[0] != _checksum(segment.key, row[1]):
        return False
    audio = np.frombuffer(row[1], dtype="<f4").reshape(dest.shape)
    try:
        length = segment.stop - segment.start
        _check_audio(audio[-length:], length)
    except ContinuousRequired:
        return False
    dest[:] = audio
    return True


def _miss_reason(db, segment, previous, index):
    # Compare with the last successful plan in this track slot. Diagnostics
    # never participate in key generation or admission of cached audio.
    if db.execute("SELECT 1 FROM dry WHERE key=?", (segment.key,)).fetchone():
        return "damaged"
    if index not in previous:
        return "cold"
    a, b, c, context, pre, body = previous[index]
    if context != segment.context_hash:
        return "context"
    if (a, b, c) != (segment.render_from, segment.start, segment.stop):
        return "boundary"
    if body != segment.body_hash:
        return "both" if pre != segment.preroll_hash else "body"
    return "preroll" if pre != segment.preroll_hash else "evicted"


def _publish(db, segments, missing, chunks, check, slot):
    # A single transaction covers all new segments. Never invalidate good rows
    # on a worker failure, failed insert, cancellation or stale snapshot.
    with db:
        for i in missing:
            check()
            seg = segments[i]
            data = memoryview(chunks[i]).cast("B")
            db.execute("INSERT OR REPLACE INTO dry VALUES (?, ?, ?)",
                       (seg.key, _checksum(seg.key, data), data))
        db.execute("DELETE FROM last_plan WHERE slot=?", (slot,))
        db.executemany("INSERT INTO last_plan VALUES (?,?,?,?,?,?,?,?)", [
            (slot, i, s.render_from, s.start, s.stop, s.context_hash, s.preroll_hash, s.body_hash)
            for i, s in enumerate(segments)])
        total = db.execute("SELECT coalesce(sum(length(pcm)),0) FROM dry").fetchone()[0]
        if total > _CACHE_LIMIT:
            for row_id, size in db.execute("SELECT rowid,length(pcm) FROM dry ORDER BY rowid").fetchall():
                db.execute("DELETE FROM dry WHERE rowid=?", (row_id,))
                total -= size
                if total <= _CACHE_LIMIT:
                    break
        check()


def _job(client, segment, events, tempo, sr, out, dest, timeout):
    a, b = segment.render_from, segment.stop
    notes = [dict(start=(start - a) / sr, end=(end - a) / sr, pitch_midi=pitch, velocity=vel)
             for start, end, pitch, vel in events if a <= start < b]
    client.start()
    client.load_graph(dict(tempo=tempo, tracks=[dict(notes=notes, gain=1.0, pan=0, mute=False)]))
    client.offline_bounce(str(out), duration=(b - a) / sr, bit_depth=32, timeout=timeout)
    with sf.SoundFile(out) as f:
        if f.samplerate != sr or f.channels != 2 or len(f) != b - a or f.subtype != "FLOAT":
            raise ContinuousRequired("wrong_bounce_format")
        f.seek(b - a - len(dest))
        if len(f.read(out=dest)) != len(dest):
            raise ContinuousRequired("short_bounce")
    length = b - segment.start
    _check_audio(dest[-length:], length)


def _join(segments, chunks, frames):
    # Crossfade only within the note-free guard interval. Store the unblended
    # overlap with the incoming chunk so changing its neighbour needs no rerender.
    dry = np.zeros((frames, 2), dtype=np.float32)
    for seg, chunk in zip(segments, chunks):
        overlap = len(chunk) - (seg.stop - seg.start)
        if overlap:
            ramp = np.linspace(0, 1, overlap, dtype=np.float32)[:, None]
            prev = dry[seg.start - overlap:seg.start]
            prev += ramp * (chunk[:overlap] - prev)
        dry[seg.start:seg.stop] = chunk[overlap:]
    return dry


def _run_jobs(indices, segments, chunks, jobs, folder, manifest, host, events, tempo, sr, block,
              workers, timeout, check):
    # A new process per miss prevents previous notes or tails leaking between
    # jobs. Dispatch the longest remaining interval first, keeping the queue bounded.
    todo = iter(sorted(indices, key=lambda i: segments[i].render_from - segments[i].stop))
    active = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="dry-bounce") as pool:
        try:
            while True:
                check()
                while len(active) < workers and (i := next(todo, None)) is not None:
                    with socket.socket() as sock:
                        sock.bind(("127.0.0.1", 0))
                        port = sock.getsockname()[1]
                    client = HostClient(manifest, host=host, device="null", port=port, sample_rate=sr,
                                        block_size=block, render_policy="legacy")
                    seg = segments[i]
                    future = pool.submit(_job, client, seg, events, tempo, sr, folder / f"{i}.wav",
                                         chunks[i], timeout)
                    active[future] = (i, client, time.monotonic())
                if not active:
                    return
                done, _ = wait(active, timeout=0.05, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
                    i, client, start = active.pop(future)
                    jobs[i] = time.monotonic() - start
                    client.stop()
                if any(time.monotonic() - start > timeout for _, _, start in active.values()):
                    raise TimeoutError("part render deadline")
                if _available_bytes() < 512 * _MIB:
                    raise ContinuousRequired("memory_pressure")
        finally:
            # abort_startup also terminates a running *private* client and
            # wakes a thread blocked in startup readline or offline_bounce.
            for _, client, _ in active.values():
                client.abort_startup()
            if active:
                wait(active)
            for _, client, _ in active.values():
                client.stop()


def bounce_parts(
    score: Score, track_index: int, *, project_root: Path, sample_rate: int = 44100,
    block_size: int = 512, max_workers: int = 2, timeout: float = 600.0,
    cancel_event: threading.Event | None = None, is_current: Callable[[], bool] | None = None,
    host: Path | None = None,
) -> PartBounce:
    """Render an immutable score snapshot, post inserts and before faders.

    Only the caller may adopt the result, under its project version guard.
    Cancellation and stale snapshots must never trigger a continuous retry.
    """
    if max_workers < 1 or timeout <= 0 or not np.isfinite(timeout):
        raise ValueError("invalid concurrency or timeout")

    def check():
        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError("part render cancelled")
        if is_current is not None and not is_current():
            raise CancelledError("stale render snapshot")

    check()
    if not _BATCH.acquire(blocking=False):
        raise ContinuousRequired("part_renderer_busy")
    try:
        root = Path(project_root).resolve(strict=True)
        if not 0 <= track_index < len(score.tracks):
            raise IndexError(track_index)
        track = score.tracks[track_index]
        inst = track.instrument
        program = inst.program or ""
        if (not program.startswith("vst3:") or Path(program[5:]).name.lower() != "pianophysics.vst3"
                or inst.params or (inst.preset and inst.preset.get("kind") != "state")):
            raise ContinuousRequired("unsupported_source")
        plugin = (root / program[5:]).resolve(strict=True)
        host = Path(host or DEFAULT_HOST).resolve(strict=True)
        paths = [host, Path(resolve_vst3_binary(plugin))]
        spec = dict(uid="dry", name="dry", plugin=str(plugin), gain=1.0)
        if inst.preset:
            state = (root / inst.preset["path"]).resolve(strict=True)
            paths.append(state)
            spec["state"] = str(state)
        revision = _revision(*paths)
        plan = plan_segments(score, track_index, sample_rate=sample_rate, block_size=block_size,
                             source_revision=revision)
        if not plan.segments:
            raise ContinuousRequired(plan.fallback)
        segments = plan.segments
        tail = round(effect_tail_seconds(inst.effects) * sample_rate)
        frames = segments[-1].stop + tail
        budget = _available_bytes() - 768 * _MIB - frames * 8 * 6
        if budget < 0 or frames * 8 > _CACHE_LIMIT:
            raise ContinuousRequired("memory_pressure")
        fade = round(.010 * sample_rate)
        chunks = [np.empty((s.stop - s.start + min(fade, s.start - s.render_from), 2),
                           dtype="<f4") for s in segments]
        cache = root / DIRNAME / "fast-parts-v1"
        cache.mkdir(parents=True, exist_ok=True)
        # Older project repositories ignore WAVs but would commit SQLite
        # files and temporary manifests on the very next Project.apply_batch.
        ignore = cache / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n", encoding="ascii")
        with closing(sqlite3.connect(cache / "dry.sqlite3")) as db:
            db.execute("CREATE TABLE IF NOT EXISTS dry (key TEXT PRIMARY KEY, checksum BLOB, pcm BLOB)")
            db.execute("CREATE TABLE IF NOT EXISTS last_plan "
                       "(slot, idx, pre, start, stop, context_hash, pre_hash, body_hash, PRIMARY KEY(slot,idx))")
            previous = {i: tuple(row) for i, *row in db.execute(
                "SELECT idx,pre,start,stop,context_hash,pre_hash,body_hash FROM last_plan WHERE slot=?",
                (track_index,))}
            reasons = ["hit"] * len(segments)
            missing = []
            for i, seg in enumerate(segments):
                check()
                if not _read(db, seg, chunks[i]):
                    reasons[i] = _miss_reason(db, seg, previous, i)
                    missing.append(i)
            workers = min(len(missing), max_workers, _MAX_WORKERS, os.cpu_count() or 1,
                          budget // (192 * _MIB))
            jobs = [0.0] * len(segments)
            if missing:
                if not workers:
                    raise ContinuousRequired("memory_pressure")
                events = frame_events(track, sample_rate)
                with tempfile.TemporaryDirectory(dir=cache) as tmp:
                    folder = Path(tmp)
                    manifest = folder / "source.json"
                    manifest.write_text(json.dumps(dict(tracks=[spec])), encoding="utf-8")
                    _run_jobs(missing, segments, chunks, jobs, folder, manifest, host, events,
                              score.tempo, sample_rate, block_size, workers, timeout, check)
            check()
            dry = _join(segments, chunks, frames)
            start = time.monotonic()
            audio = apply_effect_chain(dry, sample_rate, inst.effects)
            elapsed = time.monotonic() - start
            _check_audio(audio, frames)
            if _revision(*paths) != revision:
                raise CancelledError("source changed during render")
            check()
            _publish(db, segments, missing, chunks, check, track_index)
            return PartBounce(audio, segments, tuple(missing), workers, tuple(jobs), elapsed, tuple(reasons))
    except sqlite3.DatabaseError as exc:
        raise ContinuousRequired("cache_unavailable") from exc
    finally:
        _BATCH.release()
