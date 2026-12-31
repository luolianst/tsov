"""Short auditions from direct-to-master stems and safe cold sampler renders."""
from __future__ import annotations

from functools import lru_cache

import numpy as np
import soundfile as sf

from ..core.score import Bus
from .mix import _silent_sampler, apply_track_mix


def _stamp(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=512)
def _peak(path, stamp):
    """Only cache the global peak of a particular file generation."""
    peak = 0.0
    for block in sf.blocks(str(path), blocksize=65536, dtype="float32"):
        value = float(np.max(np.abs(block)))
        if not np.isfinite(value):
            return float("inf")
        peak = max(peak, value)
    return peak


def preview_frames(session):
    """Check that there are no effect tails or stateful routing."""
    score = session.score
    if score.master != Bus() or score.folders or score.buses:
        return None
    for ht in session.tracks:
        tr = ht.track
        if (tr.kind != "midi" or tr.freeze or tr.instrument.effects or tr.sends
                or tr.bus != "master" or (tr.automation or {}).get("volume")):
            return None
    return max(1, round((session.duration + 1.0) * session.samplerate))


def _window_context(session, cache, windows):
    sr = session.samplerate
    frames = preview_frames(session)
    if frames is None:
        return None
    spans = [(round(a * sr), round(b * sr)) for a, b in windows]
    if (any(a < 0 or b <= a or b > frames for a, b in spans)
            or sum(b - a for a, b in spans) >= frames):
        return None
    solo = any(ht.track.solo for ht in session.tracks)
    active = [
        (idx, ht.track, cache.path_for(cache.key_for(ht.track, sr)))
        for idx, ht in enumerate(session.tracks)
        if not ht.track.mute and (not solo or ht.track.solo)
    ]
    return sr, frames, spans, active


def _add_track_windows(outputs, spans, times, track, read_chunk):
    """Apply one track's absolute-time mix settings to each requested slice."""
    for (start, end), timeline, output in zip(spans, times, outputs):
        chunk = read_chunk(start, end)
        if len(chunk) != end - start:
            return False
        output += apply_track_mix(chunk, track, timeline)
    return True


def cached_windows(session, cache, windows, *, render_missing=False):
    """Mix slices at their absolute times when the full master cannot clip.

    Cold tracks still produce complete reusable stems. Avoid partial synthesis
    for tails and preserve the normal parallel and streaming recovery paths.
    """
    from .mix import render_cold_stem

    context = _window_context(session, cache, windows)
    if context is None:
        return None
    sr, frames, spans, active = context
    cold = {idx: tr for idx, tr, path in active if not path.is_file()}
    if cold:
        if not render_missing or any(_silent_sampler(tr, np.zeros(1)) for tr in cold.values()):
            return None
        if len(cold) > 1 and any(str(tr.instrument.program).startswith(("vst3:", "sfz:")) for tr in cold.values()):
            return None

    times = [np.arange(a, b, dtype=np.float64) / sr for a, b in spans]
    outputs = [np.zeros((b - a, 2), dtype=np.float32) for a, b in spans]
    bound = 0.0
    for idx, tr, path in active:
        # A preceding track can have filled this same key since the probe.
        if idx in cold and not path.is_file():
            stem = render_cold_stem(session.tracks[idx], sr, frames, cache)
            try:
                peak = max(float(stem.max()), -float(stem.min())) if stem.size else 0.0
                bound += peak * abs(float(tr.instrument.volume))
                if not bound < 0.99 or _silent_sampler(tr, np.asarray([peak])):
                    return None
                if not _add_track_windows(outputs, spans, times, tr, lambda a, b: stem[a:b]):
                    return None
            finally:
                del stem
            continue

        try:
            stamp = _stamp(path)
            peak = _peak(path, stamp)
            bound += peak * abs(float(tr.instrument.volume))
            if not bound < 0.99 or _silent_sampler(tr, np.asarray([peak])):
                return None
            with sf.SoundFile(str(path)) as stream:
                if stream.channels != 2 or stream.samplerate != sr or len(stream) != frames:
                    return None

                def read_chunk(a, b):
                    stream.seek(a)
                    return stream.read(b - a, dtype="float32", always_2d=True)

                if not _add_track_windows(outputs, spans, times, tr, read_chunk):
                    return None
            if stamp != _stamp(path):
                return None
        except (OSError, RuntimeError, ValueError):
            return None
    return outputs
