"""P167 planning for optional fast, dry VST3 renders. No plugin or file I/O."""
from __future__ import annotations

import hashlib
import json
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

from ..core.score import Score, Track


@dataclass(frozen=True)
class Segment:
    # Render [render_from, stop), then retain only [start, stop).
    render_from: int
    start: int
    stop: int
    key: str
    context_hash: str
    preroll_hash: str
    body_hash: str


@dataclass(frozen=True)
class SegmentPlan:
    segments: tuple[Segment, ...] = ()
    fallback: str | None = None


def frame_events(track: Track, sample_rate: int):
    """Use exactly the same ordered input for dry keys and host requests."""
    events = [(round(n.start * sample_rate), round(n.end * sample_rate), n.pitch_midi, n.velocity)
              for n in track.notes]
    events.sort(key=lambda e: e[0])  # stable for simultaneous attacks
    return events


def _rests(events, margin):
    """Interior frame ranges. Union overlapping notes before measuring gaps."""
    end = 0
    for start, stop, *_ in events:
        if end and start - end >= 2 * margin:
            yield end + margin, start - margin
        end = max(end, stop)


def _boundaries(events, targets, sr, *, automatic):
    rests = list(_rests(events, max(1, round(sr * 0.02))))
    left = [a for a, _ in rests]
    if not left:
        return
    last = 0
    end = max(event[1] for event in events)
    for target in targets:
        pos = bisect_right(left, target)
        nearby = rests[max(0, pos - 1):pos + 1]
        cut = min((max(a, min(target, b)) for a, b in nearby), key=lambda f: abs(target - f))
        if abs(cut - target) > sr or min(cut - last, end - cut) < 8 * sr:
            continue
        # Extend preroll into the preceding rest instead of reattacking held notes.
        wanted = cut - 5 * sr
        i = bisect_right(left, wanted) - 1
        pre = min(wanted, rests[i][1]) if i >= 0 else 0
        if automatic and cut - pre > 12 * sr:
            # Dense phrases can leave a valid rest at the nominal cut but no
            # clean way to start its preroll. Try an earlier pair of rests.
            latest = pre + 12 * sr
            j = bisect_right(left, latest) - 1
            if j < 0:
                continue
            cut = min(latest, rests[j][1])
            if target - cut > 4 * sr or cut - last < 8 * sr:
                continue
            wanted = cut - 5 * sr
            i = bisect_right(left, wanted) - 1
            pre = min(wanted, rests[i][1]) if i >= 0 else 0
        if cut - pre > 12 * sr:
            continue
        if bisect_left(events, (last,)) == bisect_left(events, (cut,)):
            continue  # two proposed cuts in one long rest
        yield cut, pre
        last = cut


def plan_segments(
    score: Score, track_index: int, *, sample_rate: int, block_size: int, source_revision: str,
) -> SegmentPlan:
    """Plan a snapshot. Caller supplies a verified plugin, state and renderer revision.

    Empty plans require continuous rendering. Keys identify dry instrument audio
    only. Downstream inserts, automation and mixing must run after concatenation.
    """
    if not 0 <= track_index < len(score.tracks):
        raise IndexError(track_index)
    if sample_rate <= 0 or block_size <= 0:
        raise ValueError("invalid render format")
    track = score.tracks[track_index]
    inst = track.instrument
    if track.kind != "midi" or not (inst.program or "").startswith("vst3:"):
        return SegmentPlan(fallback="unsupported_source")
    if not source_revision:
        return SegmentPlan(fallback="unverified_source")
    if any(k not in {"volume", "pan"} and v for k, v in track.automation.items()):
        return SegmentPlan(fallback="performance_events")

    sr = sample_rate
    events = frame_events(track, sr)
    if not events or any(a < 0 or b <= a for a, b, *_ in events):
        return SegmentPlan(fallback="invalid_events")
    end = max(e[1] for e in events)
    parts = sorted({round(p.start * sr) for p in track.parts or ()})
    targets = parts[1:] if len(parts) > 1 else range(32 * sr, end, 32 * sr)
    bounds = [(0, 0), *_boundaries(events, targets, sr, automatic=len(parts) < 2)]
    if len(bounds) == 1:
        return SegmentPlan(fallback="no_safe_cut")
    bounds.append((end + sr, 0))  # one second of instrument release, before FX
    context = ("fast-dry-v1", source_revision, sr, block_size, score.tempo,
               score.time_signature, inst.program, inst.source_id, inst.params, inst.preset)
    def digest(value):
        data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(data.encode()).hexdigest()

    context_hash = digest(context)
    segments = []
    for (start, pre), (stop, _) in zip(bounds, bounds[1:]):
        # Both ends are in rests. No note can start earlier and carry into pre.
        inputs = events[bisect_left(events, (pre,)):bisect_left(events, (stop,))]
        payload = (context, pre, start, stop, inputs)
        split = bisect_left(inputs, (start,))
        segments.append(Segment(pre, start, stop, digest(payload), context_hash,
                                digest(inputs[:split]), digest(inputs[split:])))
    return SegmentPlan(tuple(segments))
