"""Web -> tsov-host live transport bridge.

The web play button is non-blocking: this service starts/reuses a sidecar for
the project, pushes the current Score into its live graph, and streams playhead
state to SSE at ~30 Hz. VST3 tracks and the bundled GM SoundFont are supported;
projects containing unsupported sources still fall back to the legacy wav path.
"""

from __future__ import annotations

import json
import math
import os
import hashlib
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from ..host.audio_source import AudioClipSource
from ..host.cache import StemStore
from ..host.effect import resolve_vst3_binary
from ..host.freeze import freeze_state
from ..host.host_client import HostClient
from ..host.live import score_to_graph
from ..host.live_editor import (
    LiveEditorError,
    LiveEditorUnavailable,
    register_live_editor_provider,
    unregister_live_editor_provider,
)
from ..host.params import effect_param_ranges
from ..host.sfizz_state import ensure_sfizz_state
from ..host.vst_worker import editor_state_path, note_editor_saved
from ..midi.export import DRUM_BANK, GM_PROGRAMS
from .helpers import score_duration
from .state import EventBus

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_SF2 = _REPO_ROOT / "vendor" / "soundfonts" / "FluidR3_GM.sf2"
_DEFAULT_SFIZZ = Path("D:/VST3/sfizz.vst3")


class LiveUnsupported(RuntimeError):
    """Project cannot be played by the current sidecar."""


def _resolve_plugin(program: str) -> Path | None:
    if not program.startswith("vst3:"):
        return None
    path = Path(program[len("vst3:"):])
    if path.is_file():
        return path.resolve()
    if path.is_dir():
        for inner in sorted(path.glob("Contents/*/*.vst3")):
            if inner.is_file():
                return inner.resolve()
    return None


def _gm_program_number(program: str) -> int | None:
    if program == "":
        return 0
    if program.isdigit():
        return int(program)
    if program == "drums":
        return 0
    return GM_PROGRAMS.get(program)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _audio_asset_for(project, track, index: int, samplerate: int) -> Path:
    """普通音频轨：用现有 AudioClipSource（含 stretch/fade/多 clip）预拼装成单资产。

    P83 AU1 的 sidecar 音频源当前消费「一条整轨资产」；音频 clip 的伸缩/淡化语义
    仍由 Python 侧唯一实现保证，避免 C++ 再实现一套时间伸缩。

    资产按内容寻址缓存：同一组 clip（路径/偏移/伸缩/淡化不变）且资产比源文件新，
    直接复用——否则每次播放都要重写数百 MB（253s 歌 × 5 轨 ≈ 450MB）。
    """
    clips = track.audio_clips()
    if not clips:
        raise LiveUnsupported(f"音频轨没有 clip：{track.name}")
    resolved = []
    for cl in clips:
        rel = str(cl.get("file") or "")
        path = Path(rel)
        if path.is_absolute() or ".." in path.parts:
            raise LiveUnsupported(f"音频轨路径非法：{track.name} / {rel!r}")
        abs_path = project.root / path
        if not abs_path.is_file():
            raise LiveUnsupported(f"音频文件不存在：{track.name} / {rel}")
        resolved.append({**cl, "path": abs_path})
    digest = hashlib.sha256(
        json.dumps(clips, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    out_dir = project.root.parent / ".tsov-live"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{project.name}-audio-{index}-{digest}.wav"

    fresh = path.is_file() and path.stat().st_size > 44
    if fresh:
        try:
            target_mtime = path.stat().st_mtime_ns
            fresh = all(src["path"].stat().st_mtime_ns <= target_mtime for src in resolved)
        except OSError:
            fresh = False
    if fresh:
        return path.resolve()

    source = AudioClipSource(clips=resolved, samplerate=samplerate)
    duration = float(score_duration(project.score, project.root))
    n_frames = max(1, int(round((duration + 1.0) * samplerate)))
    audio = np.asarray(source.render([], samplerate, n_frames), dtype=np.float32)
    sf.write(str(path), audio, int(samplerate), subtype="FLOAT", format="WAV")
    return path.resolve()


class LiveTransport:
    def __init__(self, bus: EventBus) -> None:
        self.bus = bus
        self._lock = threading.RLock()
        self._client: HostClient | None = None
        self._project = None
        self._project_name = ""
        self._manifest: Path | None = None
        self._manifest_tracks: list[dict[str, Any]] = []
        self._manifest_buses: list[dict[str, Any]] = []
        self._manifest_master_effects: list[dict[str, Any]] = []
        self._manifest_state_signatures: dict[
            tuple[str, int | str, int], tuple | None
        ] = {}
        self._selected: list[int] = []
        self._active_project = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._stop.set()          # 初始=未播放（prewarm 用它判断能不能动设备）
        self._release_timer: threading.Timer | None = None   # 延迟释放设备（P86k）
        self._loop: tuple[float, float] | None = None
        self._last_error = ""
        self._device_type = ""
        self._play_gen = 0        # stop() 只释放「本代」设备：新起播后到的 stop 不杀设备
        self._idle_timer: threading.Timer | None = None   # 停播后的常驻回收计时器
        self._metronome_enabled: bool = False

    # ---------------- lifecycle ----------------

    def activate_project(self, project) -> None:
        """Remember the Web project that editor buttons should target."""

        with self._lock:
            self._active_project = project

    def sync_live_state(self, project) -> dict[str, Any] | None:
        """Project callback: apply tunable/effect changes without process restart."""

        with self._lock:
            if self._client is None or self._project_name != project.name:
                return None
            self._ensure_client(project)
            if self._client is not None:
                self._client.set_metronome(
                    self._metronome_enabled,
                    tempo=float(project.score.tempo),
                    time_signature=str(project.score.time_signature),
                )
            return {"ok": True, "mode": "live"}

    @staticmethod
    def _numeric_params(raw: dict | None) -> dict[str, float]:
        return {
            str(key): float(value)
            for key, value in dict(raw or {}).items()
            if isinstance(value, (int, float)) and not isinstance(value, str)
        }

    @staticmethod
    def _resolve_existing_state(raw: str | Path | None, project) -> str | None:
        if not raw:
            return None
        path = Path(str(raw))
        if not path.is_absolute():
            path = project.root / path
        try:
            return str(path.resolve()) if path.is_file() else None
        except OSError:
            return None

    def _editor_state_for(
        self,
        project,
        *,
        plugin: str,
        target: str,
        track_idx: int,
        fx_idx: int,
    ) -> Path:
        digest = hashlib.sha1(
            f"{project.name}|{target}|{track_idx}|{fx_idx}|{plugin}".encode("utf-8")
        ).hexdigest()[:12]
        stem = "".join(
            ch if ch.isalnum() or ch in "-_." else "_" for ch in Path(plugin).stem
        )[:48] or "plugin"
        root = project.root.parent / ".tsov-editor"
        root.mkdir(parents=True, exist_ok=True)
        return root / f"{stem}-{digest}.state"

    def _manifest_effects_for(
        self,
        project,
        effects: list,
        *,
        target: str,
        track_idx: int,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for fx_idx, fx in enumerate(effects or []):
            kind = str(getattr(fx, "type", "") or "").strip()
            raw_params = dict(getattr(fx, "params", None) or {})
            builtin_ranges = effect_param_ranges()
            if kind in builtin_ranges:
                ranges = builtin_ranges[kind]
                coerced_params: dict[str, float] = {}
                for key, value in raw_params.items():
                    if key not in ranges:
                        continue
                    try:
                        numeric = float(value)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(numeric):
                        continue
                    rng = ranges[key]
                    if rng is not None:
                        lo, hi = rng
                        numeric = min(float(hi), max(float(lo), numeric))
                    coerced_params[str(key)] = float(numeric)
                out.append(
                    {
                        "type": "builtin",
                        "kind": kind,
                        "name": kind,
                        "params": coerced_params,
                        "bypass": not bool(getattr(fx, "enabled", True)),
                    }
                )
                continue
            if kind != "vst3":
                raise LiveUnsupported(
                    f"{target}[{track_idx}] 效果槽 [{fx_idx}] 不支持的效果类型：{kind}"
                )
            raw_plugin = str(raw_params.get("path") or "").strip()
            if not raw_plugin:
                raise LiveUnsupported(
                    f"{target}[{track_idx}] 效果槽 [{fx_idx}] 是 VST3 但缺少插件路径"
                )
            plugin = resolve_vst3_binary(raw_plugin)
            try:
                plugin = str(Path(plugin).resolve())
            except OSError:
                plugin = str(plugin)
            if not Path(plugin).exists():
                raise LiveUnsupported(
                    f"{target}[{track_idx}] 效果槽 [{fx_idx}] VST3 不存在：{raw_plugin}"
                )
            state_path = self._resolve_existing_state(raw_params.get("state_path"), project)
            if state_path is None:
                fallback = self._editor_state_for(
                    project,
                    plugin=plugin,
                    target=target,
                    track_idx=track_idx,
                    fx_idx=fx_idx,
                )
                if fallback.is_file():
                    state_path = str(fallback.resolve())
                else:
                    fallback = editor_state_path(plugin)
                    if fallback.is_file():
                        state_path = str(fallback.resolve())
            item: dict[str, Any] = {
                "type": "vst3",
                "plugin": plugin,
                "params": self._numeric_params(raw_params),
                "bypass": not bool(getattr(fx, "enabled", True)),
                "name": Path(plugin).stem or f"effect-{fx_idx + 1}",
            }
            if state_path:
                item["state"] = state_path
            out.append(item)
        return out

    def _manifest_for(self, project) -> tuple[list[dict[str, Any]], list[int]]:
        tracks: list[dict[str, Any]] = []
        master_effects: list[dict[str, Any]] = []
        selected: list[int] = []
        sample_rate = int(float(os.environ.get("TSOV_LIVE_SAMPLE_RATE", "44100")))
        for index, track in enumerate(project.score.tracks):
            kind = str(getattr(track, "kind", "midi") or "midi")
            if kind == "audio":
                if not track.audio_clips():
                    continue
                asset = _audio_asset_for(project, track, index, sample_rate)
                tracks.append({
                    "type": "audio",
                    "path": str(asset.resolve()),
                    "name": track.name or f"audio {index + 1}",
                    "gain": float(getattr(track.instrument, "volume", 1.0)),
                    "pan": float(track.pan),
                    "bus": str(getattr(track, "bus", "master") or "master"),
                    "note": 60,
                })
                effects = self._manifest_effects_for(
                    project,
                    list(getattr(track.instrument, "effects", None) or []),
                    target="track",
                    track_idx=index,
                )
                if effects:
                    tracks[-1]["effects"] = effects
                selected.append(index)
                continue
            if kind != "midi":
                continue
            if getattr(track, "freeze", None):
                store = StemStore(project.root)
                status = freeze_state(track, project.score, store, sample_rate)
                if status.get("state") != "frozen":
                    reason = "资产缺失" if status.get("state") == "missing" else "资产已过期"
                    raise LiveUnsupported(f"冻结轨「{track.name}」{reason}：请重新冻结或解冻")
                asset = store.path_for(str(status["asset_id"]))
                if not asset.is_file():
                    raise LiveUnsupported(f"冻结轨「{track.name}」资产不存在：{asset.name}")
                tracks.append({
                    "type": "audio",
                    "path": str(asset.resolve()),
                    "name": track.name or f"track {index + 1}",
                    "gain": float(track.instrument.volume),
                    "pan": float(track.pan),
                    "bus": str(getattr(track, "bus", "master") or "master"),
                    "note": 60,
                })
                # Frozen assets already contain the offline effect chain.
                selected.append(index)
                continue
            if not track.notes:
                continue
            program = str(getattr(track.instrument, "program", "") or "")
            preset = getattr(track.instrument, "preset", None) or {}
            state_path = None
            if str(preset.get("kind") or "") == "state" and preset.get("path"):
                state = Path(str(preset["path"]))
                if not state.is_absolute():
                    state = project.root / state
                if state.is_file():
                    state_path = str(state.resolve())

            item: dict[str, Any] = {
                "name": track.name or f"track {index + 1}",
                "gain": float(track.instrument.volume),
                "pan": float(track.pan),
                "bus": str(getattr(track, "bus", "master") or "master"),
                "note": 60,
            }

            if program.startswith("vst3:"):
                plugin = _resolve_plugin(program)
                if plugin is None or not plugin.exists():
                    raise LiveUnsupported(f"VST3 插件不存在：{track.name} / {program}")
                if state_path is None:
                    saved = self._editor_state_for(
                        project,
                        plugin=str(plugin),
                        target="instrument",
                        track_idx=index,
                        fx_idx=0,
                    )
                    if not saved.is_file():
                        saved = editor_state_path(str(plugin))
                    if saved.is_file():
                        state_path = str(saved.resolve())
                item.update({
                    "type": "vst3",
                    "plugin": str(plugin),
                    "params": self._numeric_params(getattr(track.instrument, "params", None)),
                })
                if state_path:
                    item["state"] = state_path
            elif program.startswith("vst2:") or program.lower().endswith(".dll"):
                raise LiveUnsupported(
                    f"VST2 轨不支持实时播放，请先 Freeze 该轨或改走导出：{track.name} / {program}")
            elif program.startswith("sfz:"):
                plugin = _resolve_plugin(f"vst3:{_DEFAULT_SFIZZ}")
                if plugin is None or not plugin.exists():
                    raise LiveUnsupported("sfizz VST3 不可用，无法实时播放 SFZ 轨")
                if state_path is None:
                    raw_sfz = program[len("sfz:"):].strip()
                    if not raw_sfz:
                        raise LiveUnsupported(f"SFZ 轨路径为空：{track.name}")
                    sfz_path = Path(raw_sfz)
                    if not sfz_path.is_absolute():
                        sfz_path = project.root / sfz_path
                    try:
                        state_path = str(ensure_sfizz_state(sfz_path))
                    except (FileNotFoundError, ValueError, OSError) as exc:
                        raise LiveUnsupported(
                            f"SFZ 轨无法生成 sfizz 实时状态（{track.name}）：{exc}"
                        ) from exc
                item.update({"type": "vst3", "plugin": str(plugin), "state": state_path})
            else:
                program_number = _gm_program_number(program)
                if program_number is None:
                    if track.notes:
                        raise LiveUnsupported(f"未知音色程序，暂不支持实时播放：{track.name} / {program}")
                    continue
                sf2_path = Path(str(getattr(track.instrument, "soundfont", "") or _DEFAULT_SF2))
                if not sf2_path.is_absolute():
                    sf2_path = project.root / sf2_path
                if not sf2_path.is_file():
                    raise LiveUnsupported(f"轨级 SoundFont 不存在：{track.name} / {sf2_path}")
                item.update(
                    {
                        "type": "sf2",
                        "soundfont": str(sf2_path),
                        "bank": DRUM_BANK if program == "drums" else 0,
                        "program": program_number,
                    }
                )

            effects = self._manifest_effects_for(
                project,
                list(getattr(track.instrument, "effects", None) or []),
                target="track",
                track_idx=index,
            )
            if effects:
                item["effects"] = effects
            tracks.append(item)
            selected.append(index)

        buses: list[dict[str, Any]] = []
        for bus_idx, bus in enumerate(getattr(project.score, "buses", None) or []):
            buses.append({
                "name": str(bus.name),
                "gain": float(bus.volume),
                "pan": float(bus.pan),
                "mute": bool(getattr(bus, "mute", False)),
                "effects": self._manifest_effects_for(
                    project,
                    list(getattr(bus, "effects", None) or []),
                    target="bus",
                    track_idx=bus_idx,
                ),
            })
        self._manifest_buses = buses

        master_effects = self._manifest_effects_for(
            project,
            list(getattr(getattr(project.score, "master", None), "effects", None) or []),
            target="master",
            track_idx=0,
        )
        self._manifest_master_effects = master_effects
        if not selected:
            raise LiveUnsupported("工程没有可实时播放的 MIDI 轨")
        return tracks, selected

    def _device_types(self) -> list[str]:
        """首选设备类型 + 可选共享模式兜底（S6：独占被浏览器/其他流占用时不静默失败）。

        默认 Exclusive；`TSOV_LIVE_DEVICE_FALLBACK=0` 可禁用兜底。兜底只在启动失败时尝试，
        成功后 `play` payload 带 `device_type`，前端提示「共享模式」。
        """
        primary = os.environ.get("TSOV_LIVE_DEVICE_TYPE", "Exclusive")
        fallback = os.environ.get("TSOV_LIVE_DEVICE_FALLBACK", "Windows Audio")
        out = [primary]
        if fallback and fallback != primary and os.environ.get("TSOV_LIVE_DEVICE_FALLBACK", "") != "0":
            out.append(fallback)
        return out

    def _validate_live_sources(self, project) -> None:
        """播放前复核磁盘源（P83 STL1）：冻结资产缺失/过期、音频 clip 被删都要显式失败。"""
        sample_rate = int(float(os.environ.get("TSOV_LIVE_SAMPLE_RATE", "44100")))
        store = StemStore(project.root)
        for track in project.score.tracks:
            if str(getattr(track, "kind", "midi") or "midi") == "audio":
                for clip in track.audio_clips():
                    raw = str(clip.get("file") or "")
                    path = Path(raw)
                    if not path.is_absolute():
                        path = project.root / raw
                    if not path.is_file():
                        raise LiveUnsupported(f"音频轨「{track.name}」素材不存在：{raw}")
            if getattr(track, "freeze", None):
                status = freeze_state(track, project.score, store, sample_rate)
                if status.get("state") != "frozen":
                    reason = "资产缺失" if status.get("state") == "missing" else "资产已过期"
                    raise LiveUnsupported(f"冻结轨「{track.name}」{reason}：请重新冻结或解冻")

    @staticmethod
    def _prune_assets(project, tracks: list[dict[str, Any]]) -> int:
        """清掉本工程在 `.tsov-live/` 里不再被 manifest 引用的旧音频资产。"""
        keep = {
            Path(str(item["path"])).resolve()
            for item in tracks
            if item.get("type") == "audio" and item.get("path")
        }
        out_dir = project.root.parent / ".tsov-live"
        if not out_dir.is_dir():
            return 0
        prefix = f"{project.name}-audio-"
        removed = 0
        for candidate in out_dir.iterdir():
            if not candidate.name.startswith(prefix) or candidate.suffix.lower() != ".wav":
                continue
            try:
                if candidate.resolve() in keep:
                    continue
                candidate.unlink()
                removed += 1
            except OSError:
                continue
        return removed

    @staticmethod
    def _manifest_document(
        tracks: list[dict[str, Any]],
        master_effects: list[dict[str, Any]],
        buses: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]] | dict[str, list[dict[str, Any]]]:
        """Preserve the historical array form when no bus/master data exists."""

        buses = list(buses or [])
        if buses or master_effects:
            return {
                "tracks": tracks,
                "buses": buses,
                "master_effects": master_effects,
            }
        return tracks

    @staticmethod
    def _read_manifest_parts(
        data: Any,
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        if isinstance(data, list):
            return [dict(x) for x in data if isinstance(x, dict)], [], []
        if isinstance(data, dict):
            tracks = [dict(x) for x in data.get("tracks") or [] if isinstance(x, dict)]
            buses = [dict(x) for x in data.get("buses") or [] if isinstance(x, dict)]
            master = [dict(x) for x in data.get("master_effects") or [] if isinstance(x, dict)]
            return tracks, buses, master
        return [], [], []

    @staticmethod
    def _state_signature(item: dict[str, Any]) -> tuple[str, int, int] | None:
        raw = str(item.get("state") or "").strip()
        if not raw:
            return None
        path = Path(raw)
        try:
            st = path.stat()
            return str(path.resolve()), int(st.st_mtime_ns), int(st.st_size)
        except OSError:
            return None

    @classmethod
    def _state_signatures(
        cls,
        tracks: list[dict[str, Any]],
        master_effects: list[dict[str, Any]],
        buses: list[dict[str, Any]] | None = None,
    ) -> dict[tuple[str, int | str, int], tuple | None]:
        out: dict[tuple[str, int | str, int], tuple | None] = {}
        for engine_track, item in enumerate(tracks):
            if str(item.get("type") or "") == "vst3":
                out[("track", engine_track, 0)] = cls._state_signature(item)
            for fx_index, fx in enumerate(item.get("effects") or []):
                out[("effect", engine_track, fx_index)] = cls._state_signature(fx)
        for fx_index, fx in enumerate(master_effects):
            out[("master_effect", 0, fx_index)] = cls._state_signature(fx)
        for bus in buses or []:
            bus_name = str(bus.get("name") or "")
            for fx_index, fx in enumerate(bus.get("effects") or []):
                out[("bus_effect", bus_name, fx_index)] = cls._state_signature(fx)
        return out

    @classmethod
    def _structural_signature(
        cls,
        tracks: list[dict[str, Any]],
        master_effects: list[dict[str, Any]],
        buses: list[dict[str, Any]] | None = None,
    ) -> tuple:
        def plugin_chain(item: dict[str, Any]) -> tuple:
            return tuple(
                (
                    str(fx.get("type") or ""),
                    str(fx.get("kind") or ""),
                    str(fx.get("plugin") or ""),
                )
                for fx in (item.get("effects") or [])
            )

        track_sig = tuple(
            (
                str(item.get("type") or ""),
                str(item.get("plugin") or ""),
                str(item.get("soundfont") or ""),
                int(item.get("bank", 0) or 0),
                int(item.get("program", 0) or 0),
                str(item.get("path") or ""),
                plugin_chain(item),
            )
            for item in tracks
        )
        master_sig = tuple(
            (
                str(fx.get("type") or ""),
                str(fx.get("kind") or ""),
                str(fx.get("plugin") or ""),
            )
            for fx in master_effects
        )
        bus_sig = tuple(
            (
                str(bus.get("name") or ""),
                plugin_chain(bus),
            )
            for bus in (buses or [])
        )
        return track_sig, master_sig, bus_sig

    def _apply_manifest_hot_updates(
        self,
        client: HostClient,
        previous_tracks: list[dict[str, Any]],
        current_tracks: list[dict[str, Any]],
        previous_master: list[dict[str, Any]],
        current_master: list[dict[str, Any]],
        previous_state_signatures: dict[tuple[str, int | str, int], tuple | None],
        current_state_signatures: dict[tuple[str, int | str, int], tuple | None],
        previous_buses: list[dict[str, Any]] | None = None,
        current_buses: list[dict[str, Any]] | None = None,
    ) -> list[str]:
        """Push only params/bypass/state deltas; structure must already match."""

        actions: list[str] = []

        def update_slot(
            old: dict[str, Any],
            new: dict[str, Any],
            *,
            target: str,
            engine_track: int | str,
            fx_index: int,
            bus_name: str | None = None,
        ) -> None:
            old_params = dict(old.get("params") or {})
            new_params = dict(new.get("params") or {})
            request_kwargs: dict[str, Any] = {
                "track": 0 if target == "bus_effect" else engine_track,
                "fx_index": fx_index,
            }
            if target == "bus_effect" and bus_name is not None:
                request_kwargs["bus"] = bus_name
            if old_params != new_params:
                client.apply_params(target, new_params, **request_kwargs)
                actions.append(f"{target}:{engine_track}:{fx_index}:params")
            state_key = (
                target,
                bus_name if target == "bus_effect" else engine_track,
                fx_index,
            )
            if (
                previous_state_signatures.get(state_key)
                != current_state_signatures.get(state_key)
                and new.get("state")
            ):
                client.load_state(
                    target,
                    str(new["state"]),
                    **request_kwargs,
                )
                actions.append(f"{target}:{engine_track}:{fx_index}:state")
            if "bypass" in old or "bypass" in new:
                old_bypass = bool(old.get("bypass", False))
                new_bypass = bool(new.get("bypass", False))
                if old_bypass != new_bypass:
                    client.set_effect_bypass(
                        target,
                        bypass=new_bypass,
                        **request_kwargs,
                    )
                    actions.append(f"{target}:{engine_track}:{fx_index}:bypass")

        for engine_track, (old_item, new_item) in enumerate(
            zip(previous_tracks, current_tracks)
        ):
            if str(new_item.get("type") or "") == "vst3":
                update_slot(
                    old_item,
                    new_item,
                    target="track",
                    engine_track=engine_track,
                    fx_index=0,
                )
            old_effects = list(old_item.get("effects") or [])
            new_effects = list(new_item.get("effects") or [])
            for fx_index, (old_fx, new_fx) in enumerate(zip(old_effects, new_effects)):
                update_slot(
                    old_fx,
                    new_fx,
                    target="effect",
                    engine_track=engine_track,
                    fx_index=fx_index,
                )

        for fx_index, (old_fx, new_fx) in enumerate(zip(previous_master, current_master)):
            update_slot(
                old_fx,
                new_fx,
                target="master_effect",
                engine_track=0,
                fx_index=fx_index,
            )

        for old_bus, new_bus in zip(previous_buses or [], current_buses or []):
            bus_name = str(new_bus.get("name") or old_bus.get("name") or "")
            old_effects = list(old_bus.get("effects") or [])
            new_effects = list(new_bus.get("effects") or [])
            for fx_index, (old_fx, new_fx) in enumerate(zip(old_effects, new_effects)):
                update_slot(
                    old_fx,
                    new_fx,
                    target="bus_effect",
                    engine_track=bus_name,
                    fx_index=fx_index,
                    bus_name=bus_name,
                )
        return actions

    def _ensure_client(self, project) -> HostClient:
        self.activate_project(project)
        if self._client is not None and self._project_name == project.name:
            previous_tracks = list(self._manifest_tracks)
            previous_buses = list(self._manifest_buses)
            previous_master_effects = list(self._manifest_master_effects)
            previous_state_signatures = dict(self._manifest_state_signatures)
            self._validate_live_sources(project)
            tracks, selected = self._manifest_for(project)
            buses = list(self._manifest_buses)
            master_effects = list(self._manifest_master_effects)
            current_state_signatures = self._state_signatures(
                tracks,
                master_effects,
                buses,
            )
            if self._structural_signature(
                tracks,
                master_effects,
                buses,
            ) == self._structural_signature(
                previous_tracks,
                previous_master_effects,
                previous_buses,
            ):
                try:
                    self._apply_manifest_hot_updates(
                        self._client,
                        previous_tracks,
                        tracks,
                        previous_master_effects,
                        master_effects,
                        previous_state_signatures,
                        current_state_signatures,
                        previous_buses,
                        buses,
                    )
                except Exception as exc:  # noqa: BLE001 - old sidecar/no method => rebuild
                    self._last_error = (
                        f"live hot-update failed, rebuilding sidecar: {type(exc).__name__}: {exc}"
                    )
                else:
                    self._manifest_tracks = tracks
                    self._manifest_buses = buses
                    self._manifest_master_effects = master_effects
                    self._manifest_state_signatures = current_state_signatures
                    self._selected = selected
                    if self._manifest is not None:
                        self._manifest.write_text(
                            json.dumps(
                                self._manifest_document(tracks, master_effects, buses),
                                ensure_ascii=False,
                                indent=2,
                            ),
                            encoding="utf-8",
                        )
                    self._prune_assets(project, tracks)
                    return self._client
            # manifest 级变化（音频 clip / 冻结资产）不进食活图 → 必须重建 sidecar。
        self._shutdown_client()

        tracks, selected = self._manifest_for(project)
        buses = list(self._manifest_buses)
        self._prune_assets(project, tracks)
        out_dir = project.root.parent / ".tsov-live"
        out_dir.mkdir(parents=True, exist_ok=True)
        manifest = out_dir / f"{project.name}-{uuid.uuid4().hex[:8]}.json"
        master_effects = list(self._manifest_master_effects)
        manifest.write_text(
            json.dumps(
                self._manifest_document(tracks, master_effects, buses),
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        device = os.environ.get("TSOV_LIVE_DEVICE", "GP-50")
        sample_rate = float(os.environ.get("TSOV_LIVE_SAMPLE_RATE", "44100"))
        block_size = int(os.environ.get("TSOV_LIVE_BLOCK_SIZE", "132"))
        last_exc: Exception | None = None
        client = None
        used_type = ""
        for device_type in self._device_types():
            client = HostClient(
                manifest,
                port=_free_port(),
                device=device,
                device_type=device_type,
                sample_rate=sample_rate,
                block_size=block_size,
            )
            try:
                client.start()
                graph = score_to_graph(project.score, sample_rate=float(client.info.get("sampleRate", 44100.0)))
                graph["tracks"] = [graph["tracks"][i] for i in selected]
                client.load_graph(graph, revision=0)
                used_type = device_type
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001 —— 换设备类型重试；最终仍失败再抛原异常
                last_exc = exc
                try:
                    client.stop()
                except Exception:  # noqa: BLE001
                    pass
                client = None
        if client is None or last_exc is not None:
            manifest.unlink(missing_ok=True)
            raise last_exc or RuntimeError("live sidecar 启动失败")

        self._device_type = used_type
        if len(self._device_types()) > 1 and used_type != self._device_types()[0]:
            self._last_error = f"独占设备不可用，已回退 {used_type}（共享模式）"
        if len(selected) == len(project.score.tracks):
            project.attach_live(client)
            project._live_sync_callback = self.sync_live_state
        self._client = client
        self._project = project
        self._project_name = project.name
        self._manifest = manifest
        self._manifest_tracks = tracks
        self._manifest_buses = buses
        self._manifest_master_effects = master_effects
        self._manifest_state_signatures = self._state_signatures(
            tracks,
            master_effects,
            buses,
        )
        self._selected = selected
        return client

    def _shutdown_client(self, *, send_stop: bool = True) -> None:
        if self._release_timer is not None:
            self._release_timer.cancel()
            self._release_timer = None
        self._cancel_idle_shutdown()
        old = self._client
        old_project = self._project
        self._client = None
        self._project = None
        self._project_name = ""
        self._manifest_tracks = []
        self._manifest_buses = []
        self._manifest_master_effects = []
        self._manifest_state_signatures = {}
        self._selected = []
        self._loop = None
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        self._thread = None
        if old is not None:
            if send_stop:
                try:
                    old.transport("stop")
                except Exception:  # noqa: BLE001
                    pass
            try:
                old.stop()
            except Exception:  # noqa: BLE001
                pass
        if old_project is not None and getattr(old_project, "_live_client", None) is old:
            old_project._live_client = None
            old_project._live_sync_callback = None
        if self._manifest is not None:
            self._manifest.unlink(missing_ok=True)
            self._manifest = None

    def _cancel_idle_shutdown(self) -> None:
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _schedule_idle_shutdown(self, client: HostClient, gen: int) -> None:
        """停播后常驻 sidecar：保留内存，但空闲超时（默认 600s）自动回收。"""
        self._cancel_idle_shutdown()
        try:
            timeout = float(os.environ.get("TSOV_LIVE_IDLE_SHUTDOWN", "600"))
        except ValueError:
            timeout = 600.0
        if timeout <= 0:
            return
        timer = threading.Timer(timeout, self._idle_shutdown, args=(client, gen))
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    @staticmethod
    def _has_open_editor(client: HostClient) -> bool:
        editor_status_fn = getattr(client, "editor_status", None)
        if not callable(editor_status_fn):
            return False
        try:
            ed = editor_status_fn() or {}
        except Exception:  # noqa: BLE001
            return False
        return bool(ed.get("open")) or bool(ed.get("windows"))

    def _idle_shutdown(self, client: HostClient, gen: int) -> None:
        with self._lock:
            if self._client is client and self._play_gen == gen:
                if self._has_open_editor(client):
                    self._schedule_idle_shutdown(client, gen)
                    return
                self._shutdown_client(send_stop=False)

    # ---------------- device lifecycle（S6 perf：停播释放设备、保活 sidecar） ----------------

    def _acquire_device(self, client: HostClient) -> None:
        """把停播时释放的设备重新开起来（sidecar 与插件保持常驻）。"""
        result = client.transport("acquire_device")
        if not result.get("ok"):
            raise RuntimeError(f"acquire_device: {result.get('error') or 'failed'}")
        for key in ("sampleRate", "blockSize", "outputLatencySamples"):
            if key in result:
                client.info[key] = result[key]

    def _release_delay(self) -> float:
        try:
            return max(0.0, float(os.environ.get("TSOV_LIVE_RELEASE_DELAY", "10")))
        except ValueError:
            return 10.0

    def _schedule_release(self) -> None:
        """停播/预热后**延迟**释放设备（P86k）：短时间内的重播不必重开设备。

        GP-50 独占设备重开一次实测 ~700ms；留住时 Play 只要 2ms。
        超时后 `_release_if_idle` 才真正 release（独占设备不长期占着）。
        """
        if self._release_timer is not None:
            self._release_timer.cancel()
            self._release_timer = None
        delay = self._release_delay()
        if delay <= 0:
            self._release_device()
            return
        timer = threading.Timer(delay, self._release_if_idle)
        timer.daemon = True
        self._release_timer = timer
        timer.start()

    def _release_if_idle(self) -> None:
        with self._lock:
            self._release_timer = None
            if self._client is None or not self._stop.is_set():
                return
            if self._has_open_editor(self._client):
                return
            self._release_device()

    def _release_device(self) -> None:
        """停播：释放 WASAPI/ASIO 设备但保留 sidecar（下次 Play 只重开设备）。"""
        client = self._client
        if client is None:
            return
        outcome: dict[str, object] = {}

        def _send() -> None:
            try:
                outcome["result"] = client.transport("release_device")
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        th = threading.Thread(target=_send, name="tsov-live-release", daemon=True)
        th.start()
        th.join(timeout=0.5)
        if th.is_alive():
            # 设备释放卡住时不能拖住 Web 请求；下次 Play 的 acquire 会显式报错。
            self._last_error = "release_device timed out"
            return
        result = outcome.get("result")
        if not isinstance(result, dict) or not result.get("ok"):
            # 旧版 sidecar / IPC 已断 → 退回整进程关闭（下次播放重建）
            self._shutdown_client(send_stop=False)

    # ---------------- transport ----------------

    def set_metronome(
        self,
        project_name: str,
        enabled: bool,
        *,
        tempo: float | None = None,
        time_signature: str | None = None,
    ) -> dict:
        with self._lock:
            self._metronome_enabled = bool(enabled)
            client = self._client
            if client is not None and self._project_name == project_name:
                client.set_metronome(
                    self._metronome_enabled,
                    tempo=tempo,
                    time_signature=time_signature,
                )
            return {"ok": True, "enabled": self._metronome_enabled}

    def play(
        self,
        project,
        *,
        start: float = 0.0,
        loop: tuple[float, float] | None = None,
        metronome: bool | None = None,
    ) -> dict:
        with self._lock:
            t0 = time.perf_counter()
            if metronome is not None:
                self._metronome_enabled = bool(metronome)
            had_client = self._client is not None and self._project_name == project.name
            if self._release_timer is not None:
                self._release_timer.cancel()
                self._release_timer = None
            self._play_gen += 1
            self._cancel_idle_shutdown()
            client = self._ensure_client(project)
            t_ensure = time.perf_counter() - t0
            try:
                self._acquire_device(client)
            except Exception:  # noqa: BLE001
                # sidecar 活着但设备开不回来（被别的独占程序占了等）→ 换新进程重试一次
                self._shutdown_client()
                client = self._ensure_client(project)
                self._acquire_device(client)
            t_acquire = time.perf_counter() - t0 - t_ensure
            self._loop = loop
            self._stop.clear()
            sample_rate = float(client.info.get("sampleRate", 44100.0))
            loop_start = int(round(loop[0] * sample_rate)) if loop else 0
            loop_end = int(round(loop[1] * sample_rate)) if loop else 0
            client.transport("loop", start=loop_start, end=loop_end)
            position = max(0, int(round(float(start) * sample_rate)))
            client.transport("seek", position=position)
            client.set_metronome(
                self._metronome_enabled,
                tempo=float(project.score.tempo),
                time_signature=str(project.score.time_signature),
            )
            client.transport("play")
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._stream_playhead,
                    args=(client, project.name, sample_rate),
                    name="tsov-live-playhead",
                    daemon=True,
                )
                self._thread.start()
            duration = score_duration(project.score, project.root)
            latency_samples = int(client.info.get("outputLatencySamples", 0) or 0)
            # 诊断：起播耗时分解（冷/温 + ensure/acquire），排查「卡启动引擎」
            print(f"[live] play {project.name}: total={(time.perf_counter() - t0) * 1000:.0f}ms "
                  f"client={'warm' if had_client else 'cold'} "
                  f"ensure={t_ensure * 1000:.0f}ms acquire={t_acquire * 1000:.0f}ms", flush=True)
            payload = {
                "ok": True,
                "mode": "live",
                "duration": duration,
                "start": float(start),
                "loop": list(loop) if loop else None,
                "outputLatencySamples": latency_samples,
                "device_type": self._device_type,
                "device_fallback": bool(self._device_type and self._device_type != self._device_types()[0]),
            }
            self.bus.publish(project.name, "playback_start", {
                "duration": duration, "start": float(start),
                "loop": list(loop) if loop else None, "mode": "live",
            })
            return payload

    def prewarm(self, project) -> dict:
        """P86j：预热——后台起 sidecar + 载入活图，随后立刻释放设备（不发声）。

        第一次 Play 的冷启动（起进程 + 开独占设备 + 装载 N 个 SF2 + 推图，实测 1–7s）
        挪到「打开工程」之后；用户点宿主时只剩 acquire_device（~0.1s）。
        """
        with self._lock:
            if self._client is not None and self._project_name == project.name:
                return {"ok": True, "warmed": True, "reason": "already"}
            if not self._stop.is_set():
                return {"ok": False, "reason": "playing"}
            try:
                t0 = time.perf_counter()
                client = self._ensure_client(project)
                # 预热只留 sidecar 进程与活图在内存，立刻释放独占设备，避免打开/刷新工程后锁死 GP-50 抢占浏览器试听
                if self._release_timer is not None:
                    self._release_timer.cancel()
                    self._release_timer = None
                if not self._has_open_editor(client):
                    self._release_device()
                if self._client is client:
                    self._schedule_idle_shutdown(client, self._play_gen)
                print(f"[live] prewarm {project.name}: {(time.perf_counter() - t0) * 1000:.0f}ms", flush=True)
                return {"ok": True, "warmed": True}
            except Exception as exc:  # noqa: BLE001 —— 预热失败不影响正常播放路径
                self._last_error = f"{type(exc).__name__}: {exc}"
                return {"ok": False, "error": self._last_error}

    def pause(self, project_name: str = "") -> dict:
        """Pause in place while keeping the warm sidecar and loop range."""

        with self._lock:
            self._stop.set()
            client = self._client
            gen = self._play_gen
            sample_rate = 44100.0
            playhead_sec = 0.0
            if client is not None:
                sample_rate = float(client.info.get("sampleRate", sample_rate) or sample_rate)
                outcome: dict[str, object] = {}

                def _send() -> None:
                    try:
                        result = client.transport("pause")
                        state: dict[str, Any] | None = result if isinstance(result, dict) else None
                        raw_playhead = state.get("playhead") if state is not None else None
                        if raw_playhead is None:
                            state = client.state()
                            raw_playhead = state.get("playhead", 0)
                            sample_rate_now = float(
                                state.get("sampleRate", sample_rate) or sample_rate
                            )
                        else:
                            sample_rate_now = sample_rate
                        info_latency = client.info.get("outputLatencySamples", 0) or 0
                        latency_samples = float(
                            state.get("outputLatencySamples", info_latency) or 0
                        ) if state is not None else float(info_latency or 0)
                        outcome["playhead"] = max(
                            0.0,
                            (float(raw_playhead or 0) - latency_samples) / sample_rate_now,
                        )
                    except Exception as exc:  # noqa: BLE001
                        outcome["error"] = exc

                th = threading.Thread(target=_send, name="tsov-live-pause", daemon=True)
                th.start()
                th.join(timeout=1.0)
                raw_playhead = outcome.get("playhead")
                if isinstance(raw_playhead, (int, float)):
                    playhead_sec = max(0.0, float(raw_playhead))
                elif isinstance(outcome.get("error"), Exception):
                    self._last_error = (
                        f"{type(outcome['error']).__name__}: {outcome['error']}"
                    )

            playhead_sec = round(max(0.0, playhead_sec), 6)
            if project_name:
                self.bus.publish(project_name, "playback_pause", {
                    "mode": "live",
                    "playhead": playhead_sec,
                })
            if client is not None and self._client is client and self._play_gen == gen:
                self._schedule_release()
                if self._client is client:
                    self._schedule_idle_shutdown(client, gen)
            return {"ok": True, "playhead": playhead_sec}

    def stop(
        self,
        project_name: str = "",
        *,
        release_now: bool = False,
        seek_to: float | None = None,
    ) -> dict:
        with self._lock:
            self._stop.set()
            client = self._client
            self._loop = None
            gen = self._play_gen
            if client is not None:
                # S6：host 卡死时 stop 不能把 Web 请求一起拖住——发送线程限时 1s，超时丢弃。
                def _send() -> None:
                    try:
                        client.transport("stop")
                        if seek_to is not None:
                            sample_rate = float(
                                client.info.get("sampleRate", 44100.0) or 44100.0
                            )
                            client.transport(
                                "seek",
                                position=max(
                                    0,
                                    int(round(float(seek_to) * sample_rate)),
                                ),
                            )
                    except Exception:  # noqa: BLE001
                        pass

                th = threading.Thread(target=_send, name="tsov-live-stop", daemon=True)
                th.start()
                th.join(timeout=1.0)
            if project_name:
                self.bus.publish(project_name, "playback_stop", {"mode": "live"})
            # 设备释放：试听切入或显式要求时立刻释放；常规停播沿用延迟释放（P86k）保重播手感。
            if self._client is client and self._play_gen == gen:
                if release_now:
                    if self._release_timer is not None:
                        self._release_timer.cancel()
                        self._release_timer = None
                    if not self._has_open_editor(client):
                        self._release_device()
                else:
                    self._schedule_release()
                if self._client is client:
                    self._schedule_idle_shutdown(client, gen)
            return {"ok": True}

    def invalidate(self, project_name: str = "") -> dict:
        """冻结/解冻后丢弃 sidecar：manifest 已变化，下一次 /play 重建。

        调用方应先 stop；这里保留「只影响指定工程」的护栏，避免误杀别的工程。
        """
        with self._lock:
            if project_name and self._project_name not in ("", project_name):
                return {"ok": False, "reason": "other_project"}
            self._shutdown_client()
        return {"ok": True}

    # ---------------- live editor provider protocol ----------------

    def _editor_project(self) -> Any | None:
        return self._active_project if self._active_project is not None else self._project

    def _engine_track(self, score_track_idx: int) -> int:
        try:
            return self._selected.index(int(score_track_idx))
        except ValueError as exc:
            raise LiveEditorUnavailable(
                f"轨 {score_track_idx} 未进入当前实时图，无法打开 live 编辑器"
            ) from exc

    @staticmethod
    def _track_vst3_plugin(project, track_idx: int) -> str:
        if not (0 <= track_idx < len(project.score.tracks)):
            raise LiveEditorError(f"轨下标越界：{track_idx}（共 {len(project.score.tracks)} 轨）")
        program = str(getattr(project.score.tracks[track_idx].instrument, "program", "") or "")
        if not program.startswith("vst3:"):
            raise LiveEditorUnavailable(
                f"轨 {track_idx} 不是 VST3 音源（program={program!r}）"
            )
        return program[len("vst3:"):]

    @staticmethod
    def _effect_vst3_plugin(project, target: str, track_idx: int, fx_idx: int) -> str:
        if target == "master":
            effects = list(getattr(getattr(project.score, "master", None), "effects", None) or [])
        else:
            if not (0 <= track_idx < len(project.score.tracks)):
                raise LiveEditorError(f"轨下标越界：{track_idx}")
            effects = list(project.score.tracks[track_idx].instrument.effects or [])
        if not (0 <= fx_idx < len(effects)):
            raise LiveEditorError(
                f"效果槽越界：{fx_idx}（{'master' if target == 'master' else f'track[{track_idx}]'} 共 {len(effects)} 个）"
            )
        eff = effects[fx_idx]
        if str(getattr(eff, "type", "") or "") != "vst3":
            raise LiveEditorUnavailable(
                f"效果槽 {fx_idx} 不是 VST3（type={getattr(eff, 'type', None)!r}）"
            )
        plugin = str((getattr(eff, "params", None) or {}).get("path") or "").strip()
        if not plugin:
            raise LiveEditorError(f"VST3 效果槽 {fx_idx} 缺少 path")
        return plugin

    @staticmethod
    def _host_effect_index(project, target: str, track_idx: int, score_fx_idx: int) -> int:
        """Map score-chain index to the sidecar's VST3-only effect-chain index."""

        if target == "master":
            effects = list(getattr(getattr(project.score, "master", None), "effects", None) or [])
        else:
            if not (0 <= track_idx < len(project.score.tracks)):
                raise LiveEditorError(f"轨下标越界：{track_idx}")
            effects = list(project.score.tracks[track_idx].instrument.effects or [])
        if not (0 <= score_fx_idx < len(effects)):
            raise LiveEditorError(f"效果槽越界：{score_fx_idx}")
        host_index = 0
        for idx, eff in enumerate(effects):
            if (
                str(getattr(eff, "type", "") or "") != "vst3"
                or not str((getattr(eff, "params", None) or {}).get("path") or "").strip()
            ):
                continue
            if idx == score_fx_idx:
                return host_index
            host_index += 1
        raise LiveEditorUnavailable(
            f"效果槽 {score_fx_idx} 不是可进入实时宿主的 VST3 效果"
        )

    def _keep_device_for_editor(self, client: HostClient) -> None:
        """Keep audio running while a plugin editor is open for live auditioning."""

        if self._release_timer is not None:
            self._release_timer.cancel()
            self._release_timer = None
        if self._stop.is_set() and hasattr(client, "transport"):
            try:
                self._acquire_device(client)
            except Exception:  # noqa: BLE001 —— 设备暂忙时仍允许纯界面编辑
                pass
            if self._client is client:
                self._schedule_idle_shutdown(client, self._play_gen)

    def open_instrument_editor(self, score, track_idx: int) -> dict[str, Any]:
        """Open a track instrument in the active ``tsov-host`` sidecar."""

        del score  # command-layer copies are not the active project identity
        with self._lock:
            project = self._editor_project()
            if project is None:
                raise LiveEditorUnavailable("没有活动工程，无法打开实时插件编辑器")
            plugin = self._track_vst3_plugin(project, int(track_idx))
            try:
                client = self._ensure_client(project)
            except Exception as exc:  # noqa: BLE001
                raise LiveEditorUnavailable(f"实时宿主未就绪：{exc}") from exc
            engine_track = self._engine_track(int(track_idx))
            state_path = self._editor_state_for(
                project,
                plugin=plugin,
                target="instrument",
                track_idx=int(track_idx),
                fx_idx=0,
            )
            result = client.open_editor(
                "track",
                track=engine_track,
                fx_index=0,
                state_path=str(state_path),
            )
            if not isinstance(result, dict):
                raise LiveEditorError("实时宿主 open_editor 未返回状态对象")
            self._keep_device_for_editor(client)
            return {
                **result,
                "ok": bool(result.get("ok", True)),
                "mode": "live",
                "target": "instrument",
                "track": engine_track,
                "score_track": int(track_idx),
                "fx_index": 0,
                "state_path": str(state_path),
            }

    def open_effect_editor(
        self,
        score,
        target: str,
        track_idx: int,
        fx_idx: int,
    ) -> dict[str, Any]:
        """Open a track/master VST3 effect in the active multi-window sidecar."""

        del score
        target = str(target or "track").strip()
        if target == "bus":
            raise LiveEditorUnavailable("总线效果器暂不支持实时编辑器")
        if target not in ("track", "master"):
            raise LiveEditorError(f"未知 effect editor target：{target!r}")
        with self._lock:
            project = self._editor_project()
            if project is None:
                raise LiveEditorUnavailable("没有活动工程，无法打开实时效果编辑器")
            plugin = self._effect_vst3_plugin(project, target, int(track_idx), int(fx_idx))
            try:
                client = self._ensure_client(project)
            except Exception as exc:  # noqa: BLE001
                raise LiveEditorUnavailable(f"实时宿主未就绪：{exc}") from exc
            engine_track = self._engine_track(int(track_idx)) if target == "track" else 0
            state_path = self._editor_state_for(
                project,
                plugin=plugin,
                target=target,
                track_idx=int(track_idx),
                fx_idx=int(fx_idx),
            )
            host_fx = self._host_effect_index(
                project, target, int(track_idx), int(fx_idx)
            )
            host_target = "effect" if target == "track" else "master_effect"
            result = client.open_editor(
                host_target,
                track=engine_track,
                fx_index=host_fx,
                state_path=str(state_path),
            )
            if not isinstance(result, dict):
                raise LiveEditorError("实时宿主 open_editor 未返回状态对象")
            self._keep_device_for_editor(client)
            return {
                **result,
                "ok": bool(result.get("ok", True)),
                "mode": "live",
                "target": target,
                "track": engine_track,
                "fx_index": int(fx_idx),
                "host_fx_index": host_fx,
                "state_path": str(state_path),
            }

    def save_live_state(
        self,
        target: str,
        track_idx: int,
        fx_idx: int,
        state_path: str,
    ) -> dict[str, Any]:
        """Snapshot fresh in-process state without closing the editor/sidecar."""

        with self._lock:
            project = self._editor_project()
            client = self._client
            if project is None or client is None or self._project_name != project.name:
                raise LiveEditorUnavailable("实时宿主未运行，不能抓取 live state")
            target = str(target or "instrument").strip()
            out = Path(state_path).expanduser()
            out.parent.mkdir(parents=True, exist_ok=True)
            if target in ("instrument", "track-instrument"):
                plugin = self._track_vst3_plugin(project, int(track_idx))
                engine_track = self._engine_track(int(track_idx))
                result = client.save_state(
                    "track",
                    str(out),
                    track=engine_track,
                    fx_index=0,
                )
            elif target in ("master", "master_effect"):
                plugin = self._effect_vst3_plugin(project, "master", 0, int(fx_idx))
                host_fx = self._host_effect_index(project, "master", 0, int(fx_idx))
                result = client.save_state(
                    "master_effect",
                    str(out),
                    track=0,
                    fx_index=host_fx,
                )
            elif target in ("track", "effect"):
                plugin = self._effect_vst3_plugin(project, "track", int(track_idx), int(fx_idx))
                engine_track = self._engine_track(int(track_idx))
                host_fx = self._host_effect_index(
                    project, "track", int(track_idx), int(fx_idx)
                )
                result = client.save_state(
                    "effect",
                    str(out),
                    track=engine_track,
                    fx_index=host_fx,
                )
            else:
                raise LiveEditorError(f"未知 live state target：{target!r}")
            if not out.is_file() or out.stat().st_size <= 0:
                raise LiveEditorError(f"实时宿主未写出有效 state：{out}")
            epoch = note_editor_saved(plugin, str(out))
            return {
                **(result if isinstance(result, dict) else {}),
                "ok": True,
                "mode": "live",
                "state_path": str(out.resolve()),
                "editor_epoch": epoch,
            }

    def sync_editor_state(
        self,
        project,
        target: str,
        track_idx: int,
        fx_idx: int,
        state_path: str,
    ) -> dict[str, Any]:
        """Acknowledge an in-process save, invalidate caches, and keep the PID."""

        source = Path(state_path).expanduser()
        if not source.is_file() or source.stat().st_size <= 0:
            return {
                "ok": False,
                "reason": "state_missing",
                "state_path": str(source),
            }
        target = str(target or "instrument").strip()
        target = {
            "track": "instrument",
            "track_instrument": "instrument",
            "master_effect": "master",
            "track_effect": "effect",
        }.get(target, target)
        if target == "instrument":
            plugin = self._track_vst3_plugin(project, int(track_idx))
        elif target == "master":
            plugin = self._effect_vst3_plugin(project, "master", 0, int(fx_idx))
        else:
            plugin = self._effect_vst3_plugin(project, "track", int(track_idx), int(fx_idx))
        with self._lock:
            client = self._client
            if client is None or self._project_name != project.name:
                epoch = note_editor_saved(plugin, str(source.resolve()))
                return {
                    "ok": True,
                    "mode": "worker",
                    "restarted": False,
                    "reason": "live_not_started",
                    "state_path": str(source.resolve()),
                    "editor_epoch": epoch,
                }
            if target == "instrument":
                engine_track = self._engine_track(int(track_idx))
                host_target = "track"
                host_fx = 0
            elif target == "master":
                engine_track = 0
                host_target = "master_effect"
                host_fx = self._host_effect_index(project, "master", 0, int(fx_idx))
            else:
                engine_track = self._engine_track(int(track_idx))
                host_target = "effect"
                host_fx = self._host_effect_index(
                    project, "track", int(track_idx), int(fx_idx)
                )
            state_key = (host_target, engine_track, host_fx)
            try:
                src_stat = source.resolve().stat()
                source_sig: tuple[str, int, int] | None = (
                    str(source.resolve()),
                    int(src_stat.st_mtime_ns),
                    int(src_stat.st_size),
                )
            except OSError:
                source_sig = None
            if (
                source_sig is not None
                and self._manifest_state_signatures.get(state_key) == source_sig
            ):
                loaded = {"ok": True, "already_synced": True, "path": str(source.resolve())}
            else:
                loaded = client.load_state(
                    host_target,
                    str(source.resolve()),
                    track=engine_track,
                    fx_index=host_fx,
                )
                if source_sig is not None:
                    self._manifest_state_signatures[state_key] = source_sig
            epoch = note_editor_saved(plugin, str(source.resolve()))
            if self._stop.is_set() and hasattr(client, "transport"):
                if not self._has_open_editor(client):
                    self._schedule_release()
                    self._schedule_idle_shutdown(client, self._play_gen)
            pid = getattr(getattr(client, "proc", None), "pid", None)
            return {
                **(loaded if isinstance(loaded, dict) else {}),
                "ok": True,
                "mode": "live",
                "restarted": False,
                "client_pid": pid,
                "state_path": str(source.resolve()),
                "editor_epoch": epoch,
            }

    def _normalize_editor_windows(self, windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Expose score indices while retaining sidecar/engine indices."""

        project = self._editor_project()
        if project is None:
            return windows
        out: list[dict[str, Any]] = []
        for raw in windows:
            window = dict(raw)
            target = str(window.get("target") or "")
            engine_track = int(window.get("track", 0) or 0)
            host_fx = int(window.get("fx_index", 0) or 0)
            window["engine_track"] = engine_track
            if target in ("track", "effect") and 0 <= engine_track < len(self._selected):
                score_track = int(self._selected[engine_track])
                window["track"] = score_track
                if target == "effect" and 0 <= score_track < len(project.score.tracks):
                    effects = list(project.score.tracks[score_track].instrument.effects or [])
                    state_path = str(window.get("state_path") or "").strip()
                    for score_fx, _effect in enumerate(effects):
                        expected = self._editor_state_for(
                            project,
                            plugin=str(
                                (getattr(_effect, "params", None) or {}).get("path")
                                or str(window.get("plugin") or "")
                            ),
                            target="track",
                            track_idx=score_track,
                            fx_idx=score_fx,
                        )
                        if state_path and expected.resolve() == Path(state_path).resolve():
                            window["host_fx_index"] = host_fx
                            window["fx_index"] = score_fx
                            break
            elif target == "master_effect":
                effects = list(getattr(project.score.master, "effects", None) or [])
                state_path = str(window.get("state_path") or "").strip()
                for score_fx, effect in enumerate(effects):
                    expected = self._editor_state_for(
                        project,
                        plugin=str(
                            (getattr(effect, "params", None) or {}).get("path")
                            or str(window.get("plugin") or "")
                        ),
                        target="master",
                        track_idx=0,
                        fx_idx=score_fx,
                    )
                    if state_path and expected.resolve() == Path(state_path).resolve():
                        window["host_fx_index"] = host_fx
                        window["fx_index"] = score_fx
                        break
            out.append(window)
        return out

    def editor_status(self, project_name: str = "") -> dict[str, Any]:
        """Merge live multi-window status, falling back to the worker bridge."""

        with self._lock:
            client = self._client
            current_name = self._project_name
        if client is None or (project_name and current_name != project_name):
            from ..host.vst_worker import editor_status as worker_editor_status

            status = dict(worker_editor_status() or {})
            status["mode"] = "worker"
            status["project"] = str(project_name or current_name or "")
            status["active"] = False
            status.setdefault("open", False)
            status.setdefault("path", None)
            status.setdefault("windows", [])
            status.setdefault("count", len(status["windows"]))
            return status
        try:
            status = dict(client.editor_status() or {})
        except Exception as exc:  # noqa: BLE001
            from ..host.vst_worker import editor_status as worker_editor_status

            status = dict(worker_editor_status() or {})
            status.update({
                "mode": "worker",
                "active": False,
                "live_error": f"{type(exc).__name__}: {exc}",
            })
        else:
            windows = self._normalize_editor_windows(list(status.get("windows") or []))
            status["windows"] = windows
            status["count"] = int(status.get("count", len(windows)) or len(windows))
            status["open"] = bool(status.get("open", bool(windows)))
            status["mode"] = "live"
            status["active"] = True
            status["client_pid"] = getattr(getattr(client, "proc", None), "pid", None)
            if "last_closed_epoch" in status and "closed_epoch" not in status:
                status["closed_epoch"] = status["last_closed_epoch"]
        status.setdefault("open", False)
        status.setdefault("path", None)
        status.setdefault("windows", [])
        status.setdefault("count", len(status["windows"]))
        status["project"] = str(project_name or current_name)
        return status

    def seek(self, project_name: str, position: float) -> dict:
        with self._lock:
            client = self._client
            if client is None or self._project_name != project_name:
                return {"ok": False, "reason": "not_started"}
            sample_rate = float(client.info.get("sampleRate", 44100.0))
            client.transport("seek", position=max(0, int(round(float(position) * sample_rate))))
        return {"ok": True}

    def reload_editor_state(self, project_name: str, plugin: str, state_path: str) -> dict:
        """G1：编辑器关窗 state → 更新 manifest 并重启 sidecar 重新加载。

        编辑器仍由 Python vst_worker 持有（P62b）；sidecar 是独立插件实例，
        因此关窗保存 state 后必须重启 sidecar 才能听到同一插件状态。
        """
        with self._lock:
            client = self._client
            if client is None or self._project_name != project_name:
                return {"ok": False, "reason": "not_started"}
            source = Path(state_path)
            if not source.is_file():
                return {"ok": False, "reason": "state_missing", "state_path": str(source)}
            if self._manifest is None or not self._manifest.is_file():
                return {"ok": False, "reason": "manifest_missing"}

            manifest_data = json.loads(self._manifest.read_text(encoding="utf-8"))
            tracks, buses, master_effects = self._read_manifest_parts(manifest_data)
            target = Path(plugin)
            targets = {str(target.resolve())}
            if target.is_dir():
                targets |= {str(p.resolve()) for p in target.glob("Contents/*/*.vst3") if p.is_file()}
            changed = False
            for item in tracks:
                candidate = item.get("plugin")
                if not candidate:
                    continue
                if str(Path(str(candidate)).resolve()) in targets:
                    item["state"] = str(source.resolve())
                    changed = True
            if not changed:
                return {"ok": False, "reason": "track_not_found", "plugin": plugin}
            self._manifest.write_text(
                json.dumps(
                    self._manifest_document(tracks, master_effects, buses),
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            self._manifest_tracks = tracks
            self._manifest_buses = buses
            self._manifest_master_effects = master_effects
            self._manifest_state_signatures = self._state_signatures(
                tracks,
                master_effects,
                buses,
            )

            try:
                previous = client.state()
                was_playing = bool(previous.get("playing"))
                playhead = int(previous.get("playhead", 0) or 0)
            except Exception:  # noqa: BLE001
                was_playing, playhead = False, 0

            try:
                client.restart()
                graph = score_to_graph(
                    self._project.score,
                    sample_rate=float(client.info.get("sampleRate", 44100.0)),
                )
                graph["tracks"] = [graph["tracks"][index] for index in self._selected]
                client.load_graph(graph, revision=0)
                loop = self._loop
                if loop is not None:
                    sample_rate = float(client.info.get("sampleRate", 44100.0))
                    client.transport("loop", start=int(round(loop[0] * sample_rate)),
                                     end=int(round(loop[1] * sample_rate)))
                if was_playing:
                    client.transport("seek", position=max(0, playhead))
                    client.transport("play")
                self._project.attach_live(client)
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"{type(exc).__name__}: {exc}"
                return {"ok": False, "reason": "restart_failed", "error": self._last_error}

            return {"ok": True, "reloaded": True, "revision": int(getattr(client, "revision", 0)),
                    "playing": was_playing, "state_path": str(source.resolve())}

    def state(self) -> dict:
        with self._lock:
            client = self._client
        if client is None:
            return {"ok": False, "mode": "live"}
        try:
            return {"ok": True, "mode": "live", **client.state()}
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            return {"ok": False, "mode": "live", "error": self._last_error}

    def _stream_playhead(self, client: HostClient, project_name: str, sample_rate: float) -> None:
        next_tick = time.monotonic()
        while True:
            if self._stop.is_set():
                break
            try:
                state = client.state()
            except Exception as exc:  # noqa: BLE001
                if not self._stop.is_set():
                    self.bus.publish(project_name, "playback_stop", {
                        "mode": "live", "error": f"{type(exc).__name__}: {exc}",
                    })
                break
            if self._stop.is_set():
                break
            if not state.get("playing"):
                if not self._stop.is_set():
                    self.bus.publish(project_name, "playback_stop", {"mode": "live"})
                break
            playhead = float(state.get("playhead", 0)) / sample_rate
            latency = float(state.get("outputLatencySamples", 0) or 0) / sample_rate
            # The speaker is hearing this far behind the source clock; expose the
            # audible position so the playhead lines up with what the user hears.
            playhead = max(0.0, playhead - latency)
            loop = self._loop
            if loop is not None and playhead >= loop[1]:
                # The host loops at sample boundaries; this only guards a host
                # that reports a stale playhead just past the loop end.
                playhead = float(loop[0])
            if self._stop.is_set():
                break
            self.bus.publish(project_name, "playhead", {
                "playhead": round(max(0.0, playhead), 6),
                "playing": True,
                "xruns": int(state.get("xruns", 0)),
                "masterPeak": float(state.get("masterPeak", 0.0)),
                "masterPeakL": float(
                    state.get("masterPeakL", state.get("masterPeak", 0.0))
                ),
                "masterPeakR": float(
                    state.get("masterPeakR", state.get("masterPeak", 0.0))
                ),
                "outputLatencySamples": int(state.get("outputLatencySamples", 0) or 0),
            })
            next_tick += 1.0 / 30.0
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.monotonic()

    def close(self) -> None:
        with self._lock:
            unregister_live_editor_provider(self)
            self._shutdown_client()
            self._active_project = None
