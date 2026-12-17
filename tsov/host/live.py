"""Score -> live graph bridge for the tsov-host IPC (S2.2/S2.5).

The live graph mirrors the realtime subset of ``mix.py``: track routing/sends,
volume/pan automation, folder VCA gain/automation, MIDI performance events,
and bus/master processing. Plugin paths and state blobs stay in the sidecar
manifest. ``LiveBridge`` sends a full graph when the baseline is unknown or
structure changes, and incremental ``patch`` ops for subsequent edits.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any

from ..core.score import Bus, Score
from ..midi.export import _PERF_CC, _densify_points
from .mix import active_automation


def _automation_points(
    automation: dict | None,
    *,
    keys: tuple[str, ...] = ("volume", "pan"),
    include_empty: bool = False,
) -> dict[str, list[list[float]]]:
    source = automation or {}
    return {
        key: [
            [float(point[0]), float(point[1])]
            for point in source.get(key, []) or []
            if point is not None and len(point) >= 2
        ]
        for key in keys
        if (key in source if include_empty else bool(source.get(key)))
    }


def score_to_graph(
    score: Score,
    *,
    sample_rate: float = 44100.0,
    selected_tracks: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Convert a Score into the sidecar's realtime mix graph."""

    folders_def = getattr(score, "folders", None) or {}
    any_solo = any(bool(getattr(track, "solo", False)) for track in score.tracks) or any(
        bool(folder.get("solo"))
        for folder in folders_def.values()
        if isinstance(folder, dict)
    )
    tracks: list[dict[str, Any]] = []
    for track in score.tracks:
        folder_name = str(getattr(track, "folder", "") or "")
        fmod = (
            folders_def.get(folder_name)
            if folder_name and isinstance(folders_def, dict)
            else None
        )
        if not isinstance(fmod, dict):
            fmod = None
        auto = active_automation(track)
        perf_events = [
            {"time": float(time), "kind": str(kind), "value": float(value)}
            for kind in ("bend", *_PERF_CC)
            for time, value in _densify_points(auto.get(kind), float(score.tempo))
        ]
        perf_events.sort(key=lambda event: event["time"])
        notes = [
            {
                "start": float(note.start),
                "end": float(note.end),
                "pitch_midi": int(note.pitch_midi),
                "velocity": float(note.velocity),
            }
            for note in track.notes
        ]
        muted = (
            bool(track.mute)
            or bool(fmod and fmod.get("mute"))
            or (
                any_solo
                and not (
                    bool(getattr(track, "solo", False))
                    or bool(fmod and fmod.get("solo"))
                )
            )
        )
        folder_gain = float(
            fmod.get("volume", 1.0)
            if fmod and fmod.get("volume") is not None
            else 1.0
        )
        folder_auto_raw = (
            (fmod.get("automation") or {}).get("volume")
            if fmod and isinstance(fmod.get("automation"), dict)
            else None
        )
        tracks.append(
            {
                "id": track.name,
                "name": track.name,
                "notes": notes,
                "gain": float(track.instrument.volume),
                "pan": float(track.pan),
                "mute": muted,
                "bus": str(getattr(track, "bus", "master") or "master"),
                "sends": [
                    {"bus": str(bus_name), "amount": float(amount)}
                    for bus_name, amount in sorted(
                        (getattr(track, "sends", None) or {}).items()
                    )
                    if float(amount or 0.0) > 0.0
                ],
                "automation": _automation_points(auto, include_empty=True),
                "folder_gain": folder_gain,
                "folder_automation": [
                    [float(point[0]), float(point[1])]
                    for point in (folder_auto_raw or [])
                    if point is not None and len(point) >= 2
                ],
                "perf_events": perf_events,
            }
        )

    if selected_tracks is not None:
        tracks = [
            tracks[int(index)]
            for index in selected_tracks
            if 0 <= int(index) < len(tracks)
        ]

    buses = []
    for bus in getattr(score, "buses", None) or []:
        buses.append(
            {
                "name": str(bus.name),
                "gain": float(bus.volume),
                "pan": float(bus.pan),
                "mute": bool(getattr(bus, "mute", False)),
                "automation": _automation_points(getattr(bus, "automation", None)),
            }
        )
    master = getattr(score, "master", None) or Bus(name="master")
    return {
        "sample_rate": float(sample_rate),
        "tempo": float(score.tempo),
        "time_signature": str(score.time_signature),
        "tracks": tracks,
        "buses": buses,
        "master": {
            "gain": float(master.volume),
            "pan": float(master.pan),
            "automation": _automation_points(getattr(master, "automation", None)),
        },
    }


_UNSET = object()


class LiveBridge:
    """Incremental score -> sidecar graph bridge (S2.2/S2.5).

    The first sync (or a structural change: track count/name/tempo/time signature
    or bus name/order) uses a full ``load_graph``. Subsequent graph-only edits
    send incremental ops through ``patch``. VST3 params/bypass/state remain in
    LiveTransport's manifest RPC hot path.
    """

    def __init__(
        self,
        client: Any,
        score: Score | None = None,
        *,
        selected_tracks: Sequence[int] | None = None,
    ) -> None:
        self.client = client
        self._selected_tracks: tuple[int, ...] | None = (
            tuple(int(index) for index in selected_tracks)
            if selected_tracks is not None
            else None
        )
        self._last: dict[str, Any] | None = None
        if score is not None and int(getattr(client, "revision", 0)) > 0:
            # The caller has already loaded this score (LiveTransport does this
            # before attach_live); use it as the diff baseline.
            self.seed_baseline(score, selected_tracks=self._selected_tracks)

    def seed_baseline(
        self,
        score: Score,
        *,
        selected_tracks: Sequence[int] | None = _UNSET,
        graph: dict[str, Any] | None = None,
    ) -> None:
        if selected_tracks is not _UNSET:
            self._selected_tracks = (
                tuple(int(index) for index in selected_tracks)
                if selected_tracks is not None
                else None
            )
        if graph is not None:
            self._last = copy.deepcopy(graph)
            return
        self._last = score_to_graph(
            score,
            sample_rate=float((getattr(self.client, "info", {}) or {}).get("sampleRate", 44100.0)),
            selected_tracks=self._selected_tracks,
        )

    def set_selected_tracks(
        self,
        selected_tracks: Sequence[int] | None,
        *,
        reset_baseline: bool = False,
    ) -> None:
        normalized = (
            tuple(int(index) for index in selected_tracks)
            if selected_tracks is not None
            else None
        )
        if reset_baseline or normalized != self._selected_tracks:
            self._last = None
        self._selected_tracks = normalized

    @property
    def revision(self) -> int:
        return int(getattr(self.client, "revision", 0))

    @staticmethod
    def _ops_between(previous: dict[str, Any], current: dict[str, Any]) -> list[dict[str, Any]] | None:
        if len(previous.get("tracks", [])) != len(current.get("tracks", [])):
            return None
        if any(previous.get(key) != current.get(key) for key in ("sample_rate", "tempo", "time_signature")):
            return None
        ops: list[dict[str, Any]] = []
        for index, (old, new) in enumerate(zip(previous["tracks"], current["tracks"])):
            if old.get("name") != new.get("name"):
                return None
            if (
                old.get("notes") != new.get("notes")
                or old.get("perf_events") != new.get("perf_events")
            ):
                ops.append({
                    "op": "set_notes",
                    "track": index,
                    "notes": new.get("notes", []),
                    "perf_events": new.get("perf_events", []),
                })
            mix_keys = (
                "gain",
                "pan",
                "mute",
                "bus",
                "sends",
                "automation",
                "folder_gain",
                "folder_automation",
            )
            if any(old.get(key) != new.get(key) for key in mix_keys):
                ops.append({
                    "op": "set_track_mix",
                    "track": index,
                    "gain": new.get("gain", 1.0),
                    "pan": new.get("pan", 0.0),
                    "mute": bool(new.get("mute", False)),
                    "bus": str(new.get("bus", "master") or "master"),
                    "sends": list(new.get("sends", [])),
                    "automation": dict(new.get("automation", {})),
                    "folder_gain": float(new.get("folder_gain", 1.0)),
                    "folder_automation": list(new.get("folder_automation", [])),
                })

        old_buses = list(previous.get("buses", []))
        new_buses = list(current.get("buses", []))
        if (
            len(old_buses) != len(new_buses)
            or [str(bus.get("name", "")) for bus in old_buses]
            != [str(bus.get("name", "")) for bus in new_buses]
        ):
            return None
        old_bus_by_name = {str(bus.get("name", "")): bus for bus in old_buses}
        for bus in new_buses:
            name = str(bus.get("name", ""))
            if old_bus_by_name[name] != bus:
                ops.append({
                    "op": "set_bus_mix",
                    "bus": name,
                    "gain": float(bus.get("gain", 1.0)),
                    "pan": float(bus.get("pan", 0.0)),
                    "mute": bool(bus.get("mute", False)),
                    "automation": dict(bus.get("automation", {})),
                })

        old_master = previous.get("master")
        new_master = current.get("master")
        if old_master != new_master:
            master = new_master or {}
            ops.append({
                "op": "set_master_mix",
                "gain": float(master.get("gain", 1.0)),
                "pan": float(master.get("pan", 0.0)),
                "automation": dict(master.get("automation", {})),
            })
        return ops

    def sync(
        self,
        score: Score,
        *,
        selected_tracks: Sequence[int] | None = _UNSET,
        force_full: bool = False,
    ) -> dict[str, Any]:
        if selected_tracks is not _UNSET:
            self.set_selected_tracks(selected_tracks, reset_baseline=force_full)
        elif force_full:
            self._last = None
        sample_rate = float((getattr(self.client, "info", {}) or {}).get("sampleRate", 44100.0))
        current = score_to_graph(
            score,
            sample_rate=sample_rate,
            selected_tracks=self._selected_tracks,
        )

        if self._last is None:
            result = self.client.load_graph(current, revision=self.revision)
            self._last = current
            return result

        ops = self._ops_between(self._last, current)
        if ops is None:
            result = self.client.load_graph(current, revision=self.revision)
            self._last = current
            return result
        if not ops:
            return {"ok": True, "revision": self.revision, "ops": 0}
        result = self.client.patch(ops, revision=self.revision)
        self._last = current
        return result
