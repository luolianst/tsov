"""Web -> tsov-host live transport bridge.

The web play button is non-blocking: this service starts/reuses a sidecar for
the project, pushes the current Score into its live graph, and streams playhead
state to SSE at ~30 Hz. VST3 tracks and the bundled GM SoundFont are supported;
projects containing unsupported sources still fall back to the legacy wav path.
"""

from __future__ import annotations

import copy
import json
import math
import os
import hashlib
import socket
import tempfile
import threading
import time
import uuid
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from ..host.audio_source import AudioClipSource
from ..host.cache import StemStore
from ..host.effect import resolve_vst3_binary, resolve_vst3_params_batch, resolve_vst3_params_for_host
from ..host.freeze import continuous_score, freeze_state, has_fast_freeze
from ..host.host_client import HostClient, HostError
from ..host.live import score_to_graph
from ..host.live_editor import (
    LiveEditorError,
    LiveEditorUnavailable,
    register_live_editor_provider,
    unregister_live_editor_provider,
)
from ..host.params import effect_param_ranges
from ..host.sfizz_state import ensure_sfizz_state
from ..host.state import global_settings_path, set_global_settings
from ..host.vst_worker import editor_state_path, note_editor_saved
from ..host.editor_state import current_session, destination
from ..midi.export import DRUM_BANK, GM_PROGRAMS
from .helpers import score_duration
from .state import EventBus

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_SF2 = _REPO_ROOT / "vendor" / "soundfonts" / "FluidR3_GM.sf2"
_DEFAULT_SFIZZ = Path("D:/VST3/sfizz.vst3")
_LIVE_BLOCK_SIZES = frozenset({132, 256, 512})
_DEFAULT_LIVE_BLOCK_SIZE = 256
_LIVE_DEVICE_MODES = frozenset({"shared", "exclusive"})
_DEFAULT_LIVE_DEVICE_MODE = "shared"
_DEVICE_TYPE_SHARED = "Windows Audio"
_DEVICE_TYPE_EXCLUSIVE = "Exclusive"


def _validated_live_device_mode(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in _LIVE_DEVICE_MODES else None


def _resolve_live_device_mode() -> str:
    """Resolve env TSOV_LIVE_DEVICE_TYPE > global settings > 'shared'."""

    env_value = str(os.environ.get("TSOV_LIVE_DEVICE_TYPE", "") or "").strip()
    if env_value:
        return "exclusive" if "exclusive" in env_value.lower() else "shared"
    configured = _validated_live_device_mode(
        get_global_settings().get("live_device_mode")
    )
    return configured or _DEFAULT_LIVE_DEVICE_MODE


def get_global_settings() -> dict[str, Any]:
    """Read the global settings file without raising on missing/corrupt data."""

    try:
        data = json.loads(global_settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _validated_live_block_size(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        size = int(value)
    except (TypeError, ValueError):
        return None
    return size if size in _LIVE_BLOCK_SIZES else None


def _resolve_live_block_size() -> int:
    """Resolve env > global settings > 256, accepting only supported sizes."""

    env_value = os.environ.get("TSOV_LIVE_BLOCK_SIZE")
    if env_value is not None:
        return _validated_live_block_size(env_value) or _DEFAULT_LIVE_BLOCK_SIZE
    configured = _validated_live_block_size(
        get_global_settings().get("live_block_size")
    )
    return configured or _DEFAULT_LIVE_BLOCK_SIZE


class LiveUnsupported(RuntimeError):
    """Project cannot be played by the current sidecar."""


class LiveSyncError(RuntimeError):
    """The latest project revision could not reach the live graph in time."""


class LiveRequestSuperseded(RuntimeError):
    """A newer live-host request replaced this one while it was waiting."""


class LiveControlWorker:
    """Single-flight, latest-wins background sync queue for one project."""

    def __init__(self, transport: "LiveTransport", project_name: str) -> None:
        self.transport = transport
        self.project_name = str(project_name)
        self._cond = threading.Condition()
        self._project = None
        self._target_rev = 0
        self._running_rev = 0
        initial = transport.live_sync_status(project_name)
        self._synced_rev = int(initial.get("synced_rev", 0) or 0)
        self._failed_rev = 0
        self._error = ""
        self._state = "idle"
        self._closed = False
        self._thread = threading.Thread(
            target=self._run,
            name=f"tsov-live-sync-{self.project_name}",
            daemon=True,
        )
        self._thread.start()

    def _status(self) -> dict[str, Any]:
        pending = self._target_rev if self._target_rev > self._synced_rev else 0
        return {
            "state": self._state,
            "pending_rev": int(pending),
            "synced_rev": int(self._synced_rev),
            "error": self._error or None,
        }

    def submit(self, project, project_rev: int) -> dict[str, Any]:
        rev = int(project_rev)
        with self._cond:
            if self._closed:
                raise LiveSyncError(f"live sync worker for {self.project_name!r} is closed")
            # 只保留最新目标工程与修订号；中间的重复请求在真正消费前直接合并。
            self._project = project
            self._target_rev = max(self._target_rev, rev)
            self._state = "syncing"
            self._error = ""
            status = self._status()
            self._cond.notify_all()
        self.transport._publish_live_sync(self.project_name, status)
        return {
            "ok": True,
            "queued": True,
            "state": "syncing",
            "project_rev": rev,
        }

    def mark_synced(self, project_rev: int) -> None:
        rev = int(project_rev)
        with self._cond:
            if self._closed:
                return
            self._synced_rev = max(self._synced_rev, rev)
            self._target_rev = max(self._target_rev, self._synced_rev)
            if self._running_rev == 0 and self._project is None:
                self._failed_rev = 0
                self._error = ""
                self._state = "ready"
            self._cond.notify_all()

    def mark_degraded(self, project_rev: int, error: str) -> None:
        rev = int(project_rev)
        with self._cond:
            if self._closed:
                return
            if self._running_rev == 0 and self._project is None and rev >= self._target_rev:
                self._failed_rev = max(self._failed_rev, rev)
                self._error = str(error)
                self._state = "degraded"
            self._cond.notify_all()

    def cancel_if_idle(self) -> bool:
        with self._cond:
            if self._running_rev != 0 or self._project is not None:
                return False
            self._closed = True
            self._target_rev = self._synced_rev
            self._state = "idle"
            self._error = ""
            self._cond.notify_all()
            return True

    def wait_for(self, project_rev: int, timeout: float) -> None:
        rev = int(project_rev)
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while True:
                if self._closed:
                    raise LiveSyncError("live sync worker was cancelled")
                if self._running_rev == 0 and self._synced_rev >= rev:
                    return
                if (
                    self._running_rev == 0
                    and self._failed_rev >= rev
                    and self._state == "degraded"
                ):
                    raise LiveSyncError(
                        self._error or f"live sync failed at project_rev={self._failed_rev}"
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LiveSyncError(
                        f"live sync timeout: waiting project_rev={rev}, "
                        f"pending={max(0, self._target_rev - self._synced_rev)}"
                    )
                self._cond.wait(timeout=remaining)

    def wait_for_pending(self, project_rev: int, timeout: float) -> None:
        """Wait for queued/running work up to `project_rev`, without hanging if idle."""
        rev = int(project_rev)
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._cond:
            while True:
                if self._closed:
                    return
                if self._running_rev == 0 and self._synced_rev >= rev:
                    return
                if (
                    self._running_rev == 0
                    and self._failed_rev >= rev
                    and self._state == "degraded"
                ):
                    raise LiveSyncError(
                        self._error or f"live sync failed at project_rev={self._failed_rev}"
                    )
                # No active or queued job on this worker can reach `rev`
                # (e.g. inline sync already ran or sidecar was shut down).
                if (
                    self._running_rev == 0
                    and self._project is None
                    and self._target_rev < rev
                ):
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LiveSyncError(
                        f"live sync timeout: waiting project_rev={rev}, "
                        f"pending={max(0, self._target_rev - self._synced_rev)}"
                    )
                self._cond.wait(timeout=remaining)

    def cancel(self) -> None:
        with self._cond:
            self._closed = True
            self._project = None
            self._target_rev = self._synced_rev
            self._state = "idle"
            self._error = ""
            self._cond.notify_all()

    def is_running(self) -> bool:
        with self._cond:
            return self._running_rev != 0

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._closed and self._project is None:
                    self._cond.wait()
                if self._closed:
                    return
                project = self._project
                self._project = None
                rev = int(self._target_rev)
                self._running_rev = rev
                status = self._status()
            self.transport._publish_live_sync(self.project_name, status)
            try:
                self.transport._sync_project_now(project, rev)
            except Exception as exc:  # noqa: BLE001 — 状态必须落 degraded，worker 继续接新修订
                with self._cond:
                    self._running_rev = 0
                    self._failed_rev = rev
                    self._state = "degraded"
                    self._error = f"{type(exc).__name__}: {exc}"
                    status = self._status()
                    self._cond.notify_all()
                self.transport._publish_live_sync(self.project_name, status)
                continue
            with self._cond:
                self._running_rev = 0
                self._synced_rev = max(self._synced_rev, rev)
                self._failed_rev = 0
                self._error = ""
                self._state = (
                    "syncing" if self._target_rev > self._synced_rev else "ready"
                )
                status = self._status()
                self._cond.notify_all()
            self.transport._publish_live_sync(self.project_name, status)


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
    sr = int(samplerate)
    digest = hashlib.sha256(
        json.dumps(
            {"sr": sr, "clips": clips},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()[:12]
    out_dir = project.root.parent / ".tsov-live"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{project.name}-audio-{index}-{sr}-{digest}.wav"

    fresh = path.is_file() and path.stat().st_size > 44
    if fresh:
        try:
            target_mtime = path.stat().st_mtime_ns
            # P119：缓存复用必须同时校验采样率与源文件 mtime，防止 44.1↔48kHz 错用旧率缓存
            fresh = (
                int(sf.info(str(path)).samplerate) == sr
                and all(src["path"].stat().st_mtime_ns <= target_mtime for src in resolved)
            )
        except Exception:  # noqa: BLE001 — 损坏或不可读缓存直接重建
            fresh = False
    if fresh:
        return path.resolve()

    source = AudioClipSource(clips=resolved, samplerate=sr)
    duration = float(score_duration(project.score, project.root))
    n_frames = max(1, int(round((duration + 1.0) * sr)))
    audio = np.asarray(source.render([], sr, n_frames), dtype=np.float32)
    sf.write(str(path), audio, sr, subtype="FLOAT", format="WAV")
    return path.resolve()


class LiveTransport:
    def __init__(self, bus: EventBus) -> None:
        self.bus = bus
        self._active_lock = threading.Lock()
        self._session_lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._operation_lock = threading.Lock()
        # Serialize only the final host transport intent. Slow host RPCs never
        # run while _operation_lock is held, but stop must land after an
        # already-started play sequence.
        self._transport_intent_lock = threading.Lock()
        self._operation_local = threading.local()
        self._operation_seq = 0
        self._operation_project_key: tuple[int, int] | None = None
        self._joined_prewarm_id: int | None = None
        # Only unpublished cold candidates are tracked. Committed hosts and
        # editor processes never enter this map.
        self._pending_cold_clients: dict[int, tuple[HostClient, set[int]]] = {}
        self._live_operation: dict[str, Any] = {
            "request_id": 0,
            "state": "idle",
            "project": None,
            "action": None,
            "phase": None,
            "started_at": None,
            "elapsed_ms": 0.0,
            "error": None,
            "retryable": False,
        }
        self._workers_lock = threading.Lock()
        self._workers: dict[str, LiveControlWorker] = {}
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
        # Session-stable identities survive Score deserialization, undo/redo,
        # track reorder and effect-chain edits. The public score schema remains
        # untouched; UIDs are mirrored in the live manifest instead.
        self._identity_by_project: dict[str, dict[str, Any]] = {}
        self._selected: list[int] = []
        self._active_project = None
        self._live_sync_status: dict[str, Any] = {
            "state": "idle",
            "pending_rev": 0,
            "synced_rev": 0,
            "error": None,
        }
        self._pending_rev = 0
        self._synced_rev = 0
        self._sync_status_by_project: dict[str, dict[str, Any]] = {}
        self._project_structure_signature: tuple | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._stop.set()          # 初始=未播放（prewarm 用它判断能不能动设备）
        self._release_timer: threading.Timer | None = None   # 延迟释放设备（P86k）
        self._loop: tuple[float, float] | None = None
        self._last_error = ""
        self._last_ensure_timing: dict[str, float] = {}
        self._device_type = ""
        self._device_mode = _resolve_live_device_mode()
        self._pending_device_mode: str | None = None
        self._block_size = _resolve_live_block_size()
        self._pending_block_size: int | None = None
        self._block_restart_inflight = False
        self._woken_track_uids: set[str] = set()
        self._dormant_score_tracks: set[int] = set()
        self._progressive_pending_tracks: list[int] = []
        self._progressive_total_active: int = 0
        self._warmup_current_track: str = ""
        self._warmup_gen: int = 0
        self._warmup_inflight: tuple[int, ...] = ()
        self._warmup_retry = False
        self._preview_end: float | None = None
        self._play_gen = 0        # stop() 只释放「本代」设备：新起播后到的 stop 不杀设备
        self._invalidate_seq = 0
        self._client_invalidate_seq = 0
        self._idle_timer: threading.Timer | None = None   # 停播后的常驻回收计时器
        self._metronome_enabled: bool = False
        self._release_timeout: float = 2.0
        self._stop_send_timeout: float = 1.0
        self._last_loaded_graph: dict[str, Any] | None = None

    def _live_operation_snapshot(self, project_name: str = "") -> dict[str, Any]:
        with self._operation_lock:
            operation = dict(self._live_operation)
        if project_name and str(operation.get("project") or "") not in (
            "",
            project_name,
        ):
            return {
                "request_id": 0,
                "state": "idle",
                "project": project_name,
                "action": None,
                "phase": None,
                "elapsed_ms": 0.0,
                "error": None,
                "retryable": False,
            }
        started_at = operation.pop("started_at", None)
        if operation.get("state") == "loading" and started_at is not None:
            operation["elapsed_ms"] = round(
                max(0.0, time.monotonic() - float(started_at)) * 1000,
                1,
            )
        else:
            operation["elapsed_ms"] = round(
                max(0.0, float(operation.get("elapsed_ms", 0.0) or 0.0)), 1
            )
        return operation

    def _publish_live_operation(self, operation: dict[str, Any]) -> None:
        public = dict(operation)
        public.pop("started_at", None)
        self.bus.publish(str(public.get("project") or ""), "live_operation", public)

    @staticmethod
    def _operation_key(project) -> tuple[int, int] | None:
        if isinstance(project, str):
            return None
        return id(project), int(getattr(project, "_rev", 0) or 0)

    def _begin_live_operation(self, project: Any, action: str) -> int:
        project_name = project if isinstance(project, str) else str(getattr(project, "name", "") or "")
        superseded_id = None
        with self._operation_lock:
            current = self._live_operation
            key = self._operation_key(project)
            loading = current.get("state") == "loading"
            same_project_loading = loading and current.get("project") == project_name
            if same_project_loading and action == "prewarm":
                # A delayed page-open request must never supersede a foreground command.
                return 0
            join = (
                same_project_loading and action == "play" and current.get("action") == "prewarm"
                and current.get("phase") in ("loading_plugin_graph", "starting_host")
                and key is not None and key == self._operation_project_key
            )
            self._joined_prewarm_id = current["request_id"] if join else None
            self._operation_project_key = key
            self._operation_seq += 1
            request_id = self._operation_seq
            self._live_operation = {
                "request_id": request_id,
                "state": "loading",
                "project": str(project_name),
                "action": str(action),
                "phase": "waiting_for_prewarm" if join else "queued",
                "started_at": time.monotonic(),
                "elapsed_ms": 0.0,
                "error": None,
                "retryable": False,
            }
            snapshot = dict(self._live_operation)
            if join:
                for _client, owners in self._pending_cold_clients.values():
                    if current["request_id"] in owners:
                        owners.add(request_id)
            elif loading:
                superseded_id = int(current.get("request_id", 0) or 0)
        if superseded_id:
            self._abort_pending_cold_clients({superseded_id})
        self._publish_live_operation(snapshot)
        return request_id

    def _register_pending_cold_client(self, client: HostClient) -> None:
        request_id = self._current_operation_id()
        if request_id is None:
            return
        with self._operation_lock:
            current_id = int(self._live_operation.get("request_id", 0) or 0)
            if request_id not in (current_id, self._joined_prewarm_id):
                return
            owners = {request_id}
            if request_id == self._joined_prewarm_id and current_id:
                owners.add(current_id)
            self._pending_cold_clients[id(client)] = (client, owners)

    def _forget_pending_cold_client(self, client: HostClient) -> None:
        with self._operation_lock:
            self._pending_cold_clients.pop(id(client), None)

    def _abort_and_forget_pending_cold_client_locked(self, client: HostClient) -> bool:
        """Abort one unpublished candidate while publication is excluded."""
        pending = self._pending_cold_clients.pop(id(client), None)
        if pending is None:
            return False
        abort = getattr(client, "abort_startup", None)
        if not callable(abort):
            return False
        try:
            return bool(abort())
        except Exception:  # noqa: BLE001 -- owning request finishes candidate cleanup
            return False

    def _abort_pending_cold_clients(self, request_ids: set[int]) -> int:
        with self._operation_lock:
            # Keep this brief termination under the same lock as publication.
            # If commit wins, it removes the client before cancellation can
            # see it. If cancellation wins, commit will observe the cancelled
            # request and cannot publish the terminated process.
            aborted = 0
            for client, owners in list(self._pending_cold_clients.values()):
                if owners.intersection(request_ids):
                    aborted += self._abort_and_forget_pending_cold_client_locked(client)
            return aborted

    def _set_live_operation_phase(self, request_id: int | None, phase: str) -> None:
        if request_id is None:
            return
        with self._operation_lock:
            if (
                int(self._live_operation.get("request_id", 0) or 0) != int(request_id)
                or self._live_operation.get("state") != "loading"
            ):
                return
            self._live_operation["phase"] = str(phase)
            snapshot = dict(self._live_operation)
        self._publish_live_operation(snapshot)

    def _finish_live_operation(
        self,
        request_id: int,
        *,
        state: str,
        error: str | None = None,
    ) -> None:
        with self._operation_lock:
            if (
                int(self._live_operation.get("request_id", 0) or 0) != int(request_id)
                or self._live_operation.get("state") != "loading"
            ):
                return
            started_at = self._live_operation.get("started_at")
            elapsed_ms = (
                max(0.0, time.monotonic() - float(started_at)) * 1000
                if started_at is not None
                else float(self._live_operation.get("elapsed_ms", 0.0) or 0.0)
            )
            self._live_operation.update({
                "state": str(state),
                "phase": str(state),
                "elapsed_ms": round(elapsed_ms, 1),
                "error": error,
                "retryable": str(state) == "failed",
                "started_at": None,
            })
            snapshot = dict(self._live_operation)
        self._publish_live_operation(snapshot)

    def _run_live_operation(self, project: Any, action: str, callback):
        project_name = str(getattr(project, "name", "") or "")
        request_id = self._begin_live_operation(project, action)
        if not request_id:
            return {"ok": False, "superseded": True, "project": project_name, "action": action}
        previous_id = getattr(self._operation_local, "request_id", None)
        self._operation_local.request_id = request_id
        try:
            result = callback()
        except LiveRequestSuperseded:
            return {
                "ok": False,
                "superseded": True,
                "project": project_name,
                "action": action,
            }
        except Exception as exc:
            self._finish_live_operation(
                request_id,
                state="failed",
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        else:
            if isinstance(result, dict) and result.get("ok") is False:
                self._finish_live_operation(
                    request_id,
                    state="failed",
                    error=str(
                        result.get("error")
                        or result.get("reason")
                        or "实时宿主加载失败"
                    ),
                )
            else:
                self._finish_live_operation(request_id, state="ready")
            return result
        finally:
            self._operation_local.request_id = previous_id

    def _current_operation_id(self) -> int | None:
        value = getattr(self._operation_local, "request_id", None)
        return int(value) if value is not None else None

    def _assert_live_request_current(self) -> None:
        request_id = self._current_operation_id()
        if request_id is None:
            return
        with self._operation_lock:
            if (
                request_id not in (self._live_operation.get("request_id"), self._joined_prewarm_id)
                or self._live_operation.get("state") != "loading"
            ):
                raise LiveRequestSuperseded("实时宿主请求已被更新操作取代")

    def _assert_live_project_current(self, project_name: str) -> None:
        request_id = self._current_operation_id()
        if request_id is None:
            return
        with self._operation_lock:
            if (
                str(self._live_operation.get("project") or "") != str(project_name)
                or self._live_operation.get("state") != "loading"
            ):
                raise LiveRequestSuperseded("工程切换或停播已取消旧的实时加载请求")

    def _commit_client_if_current(
        self,
        project,
        client: HostClient,
        manifest: Path,
        used_type: str,
        tracks: list[dict[str, Any]],
        buses: list[dict[str, Any]],
        master_effects: list[dict[str, Any]],
        selected: list[int],
        *,
        invalidate_seq: int | None = None,
        loaded_graph: dict[str, Any] | None = None,
    ) -> bool:
        """Atomically validate the active request and publish its new client."""

        request_id = self._current_operation_id()
        if request_id is None:
            self._commit_client(
                project,
                client,
                manifest,
                used_type,
                tracks,
                buses,
                master_effects,
                selected,
                invalidate_seq=invalidate_seq,
                loaded_graph=loaded_graph,
            )
            self._forget_pending_cold_client(client)
            return True
        with self._operation_lock:
            # Only the cold graph is shared. Progress and terminal events still
            # belong exclusively to the foreground request's own id.
            joined = (
                request_id == self._joined_prewarm_id
                and self._operation_key(project) == self._operation_project_key
                and invalidate_seq == self._invalidate_seq
            )
            if (
                (self._live_operation.get("request_id") != request_id and not joined)
                or self._live_operation.get("state") != "loading"
                or str(self._live_operation.get("project") or "")
                != str(getattr(project, "name", "") or "")
            ):
                self._abort_and_forget_pending_cold_client_locked(client)
                return False
            try:
                self._commit_client(
                    project,
                    client,
                    manifest,
                    used_type,
                    tracks,
                    buses,
                    master_effects,
                    selected,
                    invalidate_seq=invalidate_seq,
                    loaded_graph=loaded_graph,
                )
            except Exception:
                with self._session_lock:
                    published = self._client is client
                if published:
                    self._pending_cold_clients.pop(id(client), None)
                else:
                    self._abort_and_forget_pending_cold_client_locked(client)
                raise
            else:
                self._pending_cold_clients.pop(id(client), None)
            return True

    def _operation_phase(self, phase: str) -> None:
        self._set_live_operation_phase(self._current_operation_id(), phase)

    def _cancel_live_operation(self, project_name: str = "") -> bool:
        cancelled, _request_id = self._cancel_live_operation_with_id(project_name)
        return cancelled

    def _cancel_live_operation_with_id(
        self,
        project_name: str = "",
    ) -> tuple[bool, int]:
        with self._operation_lock:
            operation = self._live_operation
            current_project = str(operation.get("project") or "")
            request_id = int(operation.get("request_id", 0) or 0)
            if (
                operation.get("state") != "loading"
                or (project_name and current_project != str(project_name))
            ):
                return False, request_id
            started_at = operation.get("started_at")
            elapsed_ms = (
                max(0.0, time.monotonic() - float(started_at)) * 1000
                if started_at is not None
                else float(operation.get("elapsed_ms", 0.0) or 0.0)
            )
            operation.update({
                "state": "cancelled",
                "phase": "cancelled",
                "elapsed_ms": round(elapsed_ms, 1),
                "error": None,
                "retryable": False,
                "started_at": None,
            })
            snapshot = dict(operation)
        self._abort_pending_cold_clients({request_id})
        self._publish_live_operation(snapshot)
        return True, request_id

    # ---------------- lifecycle ----------------

    def activate_project(self, project) -> None:
        """Remember the Web project that editor buttons should target."""

        with self._active_lock:
            self._active_project = project

    def sync_live_state(self, project) -> dict[str, Any] | None:
        """Queue structural/cold sync; run a small hot update inline when idle."""

        project_rev = int(getattr(project, "_rev", 0) or 0)
        with self._session_lock:
            client = self._client
            project_name = self._project_name
            known_structure = self._project_structure_signature
        if client is None or project_name != project.name:
            return self._enqueue_live_sync(project, project_rev)

        worker = self._worker_for(project.name, create=False)
        if worker is not None and worker.is_running():
            return self._enqueue_live_sync(project, project_rev)
        structure = self._score_structure_signature(project)
        if known_structure is not None and structure != known_structure:
            return self._enqueue_live_sync(project, project_rev)
        if not self._lifecycle_lock.acquire(blocking=False):
            return self._enqueue_live_sync(project, project_rev)
        try:
            status = {
                "state": "syncing",
                "pending_rev": project_rev,
                "synced_rev": self.live_sync_status(project.name).get("synced_rev", 0),
                "error": None,
            }
            self._publish_live_sync(project.name, status)
            self._sync_project_now(project, project_rev)
            if worker is not None:
                worker.mark_synced(project_rev)
            ready = {
                "state": "ready",
                "pending_rev": 0,
                "synced_rev": project_rev,
                "error": None,
            }
            self._publish_live_sync(project.name, ready)
            return {"ok": True, "mode": "live"}
        except Exception as exc:  # noqa: BLE001 — 编辑已落盘；同步失败只报 degraded
            err_msg = f"{type(exc).__name__}: {exc}"
            if worker is not None:
                worker.mark_degraded(project_rev, err_msg)
            self._publish_live_sync(project.name, {
                "state": "degraded",
                "pending_rev": project_rev,
                "synced_rev": self.live_sync_status(project.name).get("synced_rev", 0),
                "error": err_msg,
            })
            return {"ok": False, "state": "degraded", "error": err_msg}
        finally:
            self._lifecycle_lock.release()

    def _warmup_snapshot(self) -> dict[str, Any]:
        with self._session_lock:
            pending = list(dict.fromkeys((*self._warmup_inflight, *self._progressive_pending_tracks)))
            total = max(int(self._progressive_total_active), len(pending))
            ready = max(0, total - len(pending))
            current = str(self._warmup_current_track or "")
        return {
            "active": bool(pending),
            "ready": ready,
            "total": total,
            "current_track": current,
            "pending_tracks": pending,
        }

    def live_sync_status(self, project_name: str = "") -> dict[str, Any]:
        """Return the last published sync snapshot without touching lifecycle locks."""

        warmup = self._warmup_snapshot()
        with self._session_lock:
            name = str(project_name or self._project_name or "")
            if name and name in self._sync_status_by_project:
                out = dict(self._sync_status_by_project[name])
                out.setdefault("warmup", warmup)
                return out
            if not name or name == self._project_name:
                out = dict(self._live_sync_status)
                out.setdefault("warmup", warmup)
                return out
        return {
            "state": "idle",
            "pending_rev": 0,
            "synced_rev": 0,
            "error": None,
            "warmup": warmup,
        }

    def _publish_live_sync(self, project_name: str, status: dict[str, Any]) -> None:
        warmup = (
            dict(status["warmup"])
            if isinstance(status.get("warmup"), dict)
            else self._warmup_snapshot()
        )
        snapshot = {
            "state": str(status.get("state") or "idle"),
            "pending_rev": int(status.get("pending_rev", 0) or 0),
            "synced_rev": int(status.get("synced_rev", 0) or 0),
            "error": status.get("error"),
            "warmup": warmup,
        }
        with self._session_lock:
            self._sync_status_by_project[project_name] = dict(snapshot)
            if not self._project_name or self._project_name == project_name:
                self._live_sync_status = dict(snapshot)
                self._pending_rev = snapshot["pending_rev"]
                self._synced_rev = snapshot["synced_rev"]
        self.bus.publish(project_name, "live_sync", dict(snapshot))

    def _worker_for(
        self, project_name: str, *, create: bool
    ) -> LiveControlWorker | None:
        with self._workers_lock:
            worker = self._workers.get(project_name)
            if worker is None and create:
                worker = LiveControlWorker(self, project_name)
                self._workers[project_name] = worker
            return worker

    def _enqueue_live_sync(self, project, project_rev: int) -> dict[str, Any]:
        worker = self._worker_for(project.name, create=True)
        assert worker is not None
        return worker.submit(project, project_rev)

    @staticmethod
    def _effect_chain_structure(effects: list) -> tuple:
        out: list[tuple] = []
        for effect in effects or []:
            kind = str(getattr(effect, "type", "") or "")
            params = dict(getattr(effect, "params", None) or {})
            out.append(
                (
                    kind,
                    str(params.get("path") or "") if kind == "vst3" else "",
                )
            )
        return tuple(out)

    @staticmethod
    def _lazy_muted_enabled() -> bool:
        return str(os.environ.get("TSOV_LIVE_LAZY_MUTED", "1") or "1").strip() != "0"

    @staticmethod
    def _progressive_enabled() -> bool:
        return str(os.environ.get("TSOV_LIVE_PROGRESSIVE", "1") or "1").strip() != "0"

    @staticmethod
    def _progressive_min_heavy() -> int:
        try:
            return max(2, int(os.environ.get("TSOV_LIVE_PROGRESSIVE_MIN_HEAVY", "4")))
        except ValueError:
            return 4

    @staticmethod
    def _progressive_initial_heavy() -> int:
        try:
            return max(1, int(os.environ.get("TSOV_LIVE_PROGRESSIVE_INITIAL", "2")))
        except ValueError:
            return 2

    @staticmethod
    def _progressive_batch_size() -> int:
        try:
            return max(1, int(os.environ.get("TSOV_LIVE_PROGRESSIVE_BATCH", "1")))
        except ValueError:
            return 1

    @staticmethod
    def _is_heavy_midi_track(track: Any) -> bool:
        kind = str(getattr(track, "kind", "midi") or "midi")
        if kind != "midi" or getattr(track, "freeze", None) or not getattr(track, "notes", None):
            return False
        program = str(getattr(getattr(track, "instrument", None), "program", "") or "")
        return program.startswith(("vst3:", "sfz:"))

    def _compute_progressive_deferred_indices(
        self,
        project: Any,
        aligned_tracks: list[dict[str, Any]],
    ) -> set[int]:
        tracks = list(getattr(getattr(project, "score", None), "tracks", None) or [])
        unmuted_heavy: list[int] = []
        for idx, track in enumerate(tracks):
            if not self._is_heavy_midi_track(track):
                continue
            if bool(getattr(track, "mute", False)) and not bool(getattr(track, "solo", False)):
                continue
            unmuted_heavy.append(idx)

        with self._session_lock:
            is_cold = self._client is None or self._project_name != project.name
            existing_pending = set(self._progressive_pending_tracks)
            woken_uids = set(self._woken_track_uids)

        if is_cold:
            if not self._progressive_enabled() or len(unmuted_heavy) < self._progressive_min_heavy():
                return set()
            priority: set[int] = set()
            for idx in unmuted_heavy:
                track = tracks[idx]
                uid = str((aligned_tracks[idx] or {}).get("uid") or "")
                if bool(getattr(track, "solo", False)) or (uid and uid in woken_uids):
                    priority.add(idx)
            initial_budget = self._progressive_initial_heavy()
            non_priority_taken = 0
            for idx in unmuted_heavy:
                if idx in priority:
                    continue
                if non_priority_taken < initial_budget:
                    priority.add(idx)
                    non_priority_taken += 1
            return {idx for idx in unmuted_heavy if idx not in priority}

        deferred: set[int] = set()
        for idx in unmuted_heavy:
            if idx not in existing_pending:
                continue
            if bool(getattr(tracks[idx], "solo", False)):
                continue
            uid = str((aligned_tracks[idx] or {}).get("uid") or "")
            if uid and uid in woken_uids:
                continue
            deferred.add(idx)
        return deferred

    def _track_should_start_dormant(self, track: Any, track_uid: str) -> bool:
        if not self._lazy_muted_enabled():
            return False
        if not self._is_heavy_midi_track(track):
            return False
        if track_uid and track_uid in self._woken_track_uids:
            return False
        return bool(getattr(track, "mute", False)) and not bool(getattr(track, "solo", False))

    def _requested_editor_track(self, project, index: int) -> bool:
        """Only the originating editor request can include an otherwise empty MIDI track."""
        target = getattr(self._operation_local, "editor_target", None)
        return target is not None and target[0] is project and target[1] == index

    def _score_structure_signature(self, project) -> tuple:
        """Cheap structural identity; deliberately excludes notes/params/mix values."""

        score = project.score
        tracks: list[tuple] = []
        lazy_enabled = self._lazy_muted_enabled()
        with self._session_lock:
            dormant_tracks = set(self._dormant_score_tracks)
            progressive_pending = set(self._progressive_pending_tracks)
        for index, track in enumerate(score.tracks):
            kind = str(getattr(track, "kind", "midi") or "midi")
            if kind == "audio":
                if not track.audio_clips():
                    continue
                clip_sig = tuple(
                    tuple(sorted((str(key), str(value)) for key, value in dict(clip).items()))
                    for clip in track.audio_clips()
                )
                tracks.append(("audio", clip_sig, self._effect_chain_structure(
                    list(getattr(track.instrument, "effects", None) or [])
                )))
                continue
            if kind != "midi" or (not track.notes and not self._requested_editor_track(project, index)):
                continue
            freeze = getattr(track, "freeze", None)
            if freeze:
                tracks.append((
                    "freeze",
                    json.dumps(freeze, sort_keys=True, ensure_ascii=False, default=str),
                ))
                continue
            inst = track.instrument
            is_progressive_dormant = (
                index in progressive_pending
                and self._is_heavy_midi_track(track)
                and not bool(getattr(track, "solo", False))
            )
            is_muted_dormant = (
                lazy_enabled
                and index in dormant_tracks
                and self._is_heavy_midi_track(track)
                and bool(getattr(track, "mute", False))
                and not bool(getattr(track, "solo", False))
            )
            if is_progressive_dormant or is_muted_dormant:
                tracks.append((
                    "dormant",
                    str(getattr(inst, "program", "") or ""),
                ))
                continue
            tracks.append((
                "midi",
                str(getattr(inst, "program", "") or ""),
                str(getattr(inst, "soundfont", "") or ""),
                self._effect_chain_structure(list(getattr(inst, "effects", None) or [])),
            ))
        buses = tuple(
            (
                str(bus.name),
                self._effect_chain_structure(list(getattr(bus, "effects", None) or [])),
            )
            for bus in (getattr(score, "buses", None) or [])
        )
        master = self._effect_chain_structure(
            list(getattr(getattr(score, "master", None), "effects", None) or [])
        )
        return tuple(tracks), buses, master

    def _attach_project_live(
        self,
        project,
        client: HostClient,
        selected: list[int],
        *,
        seed_baseline: bool = True,
        loaded_graph: dict[str, Any] | None = None,
    ) -> None:
        """Bind project edits to the active sidecar with the exact selected track map."""

        if project is None:
            return
        attach = getattr(project, "attach_live", None)
        if callable(attach):
            attach(client)
        project._live_sync_callback = self.sync_live_state
        bridge = getattr(project, "_live_bridge", None)
        if bridge is not None and getattr(bridge, "client", None) is client:
            if seed_baseline and int(getattr(client, "revision", 0)) > 0:
                seed = getattr(bridge, "seed_baseline", None)
                if callable(seed):
                    if loaded_graph is not None:
                        try:
                            seed(project.score, selected_tracks=selected, graph=loaded_graph)
                        except TypeError:
                            seed(project.score, selected_tracks=selected)
                    else:
                        seed(project.score, selected_tracks=selected)
                    return
            set_selected = getattr(bridge, "set_selected_tracks", None)
            if callable(set_selected):
                set_selected(selected, reset_baseline=not seed_baseline)

    @staticmethod
    def _sync_bridge(
        project,
        client: HostClient,
        selected: list[int],
        *,
        force_full: bool = False,
    ) -> bool:
        bridge = getattr(project, "_live_bridge", None)
        if bridge is None or getattr(bridge, "client", None) is not client:
            return False
        set_selected = getattr(bridge, "set_selected_tracks", None)
        if callable(set_selected):
            set_selected(selected, reset_baseline=force_full)
        bridge.sync(project.score)
        return True

    def _sync_project_now(self, project, project_rev: int) -> None:
        """Lifecycle-locked canonical sync: sidecar graph + manifest + metronome."""

        with self._lifecycle_lock:
            client = self._ensure_client(project)
            with self._session_lock:
                selected = list(self._selected)
            latest_rev = max(int(project_rev), int(getattr(project, "_rev", 0) or 0))
            self._sync_bridge(project, client, selected)
            client.set_metronome(
                self._metronome_enabled,
                tempo=float(project.score.tempo),
                time_signature=str(project.score.time_signature),
            )
            with self._session_lock:
                self._project_structure_signature = self._score_structure_signature(project)
                self._synced_rev = max(self._synced_rev, latest_rev)
                self._pending_rev = 0
            worker = self._worker_for(project.name, create=False)
            if worker is not None:
                worker.mark_synced(latest_rev)

    def _ensure_latest_live_sync(self, project) -> None:
        project_rev = int(getattr(project, "_rev", 0) or 0)
        worker = self._worker_for(project.name, create=False)
        prior_degraded = False
        if worker is not None:
            try:
                timeout = float(os.environ.get("TSOV_LIVE_SYNC_TIMEOUT", "30"))
            except ValueError:
                timeout = 30.0
            try:
                worker.wait_for_pending(project_rev, timeout)
            except LiveSyncError as exc:
                # P128：先前某次后台同步失败落入 degraded 时，不永久锁死 503，
                # 在点播/导出前做一次受控自愈（先直同步，仍坏且无开窗则重建一次 sidecar）。
                msg = str(exc)
                if ("timeout" in msg and "message thread timeout" not in msg) or "cancelled" in msg:
                    raise
                prior_degraded = True
        elif project_rev <= 0:
            return
        with self._session_lock:
            synced = int(self._synced_rev)
            client = self._client
            current_name = self._project_name
        if (
            not prior_degraded
            and client is not None
            and getattr(client, "graph_uncertain", False) is not True
            and current_name == project.name
            and synced >= project_rev
        ):
            return
        try:
            self._sync_project_now(project, project_rev)
        except (LiveSyncError, HostError) as first_exc:
            with self._session_lock:
                broken_client = self._client if self._project_name == project.name else None
            if (
                broken_client is None
                or getattr(broken_client, "graph_uncertain", False) is True
                or self._has_open_editor(broken_client)
            ):
                raise LiveSyncError(str(first_exc)) from first_exc
            self._shutdown_client(send_stop=False)
            try:
                self._sync_project_now(project, project_rev)
            except (LiveSyncError, HostError) as retry_exc:
                raise LiveSyncError(str(retry_exc)) from retry_exc
        self._publish_live_sync(project.name, {
            "state": "ready",
            "pending_rev": 0,
            "synced_rev": max(project_rev, int(self._synced_rev)),
            "error": None,
        })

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

    @staticmethod
    def _new_identity_uid(prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:16]}"

    @staticmethod
    def _track_source_fingerprint(track) -> tuple[str, ...]:
        kind = str(getattr(track, "kind", "midi") or "midi")
        if kind == "audio":
            clips = tuple(
                tuple(sorted((str(key), str(value)) for key, value in dict(clip).items()))
                for clip in track.audio_clips()
            )
            return ("audio", clips)
        if getattr(track, "freeze", None):
            return (
                "freeze",
                json.dumps(
                    dict(track.freeze),
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                ),
            )
        inst = track.instrument
        program = str(getattr(inst, "program", "") or "")
        if program.startswith("vst3:"):
            plugin = _resolve_plugin(program)
            return ("vst3", str(plugin or program[len("vst3:"):]).lower())
        if program.startswith("sfz:"):
            return ("sfz", program[len("sfz:"):].lower())
        if program.startswith("vst2:") or program.lower().endswith(".dll"):
            return ("vst2", program.lower())
        return (
            "sf2",
            program.lower(),
            str(getattr(inst, "soundfont", "") or "").lower(),
        )

    @staticmethod
    def _effect_instance_fingerprint(effect) -> tuple[str, str, str]:
        kind = str(getattr(effect, "type", "") or "").strip().lower()
        params = dict(getattr(effect, "params", None) or {})
        if kind == "vst3":
            return ("vst3", "", str(params.get("path") or "").lower())
        return ("builtin", kind, "")

    @staticmethod
    def _window_uid(owner_uid: str, slot_uid: str, generation: int) -> str:
        return f"{owner_uid}|{slot_uid}|{int(generation)}"

    @staticmethod
    def _effect_identity(
        uid: str,
        *,
        ref,
        fingerprint: tuple[str, str, str],
        generation: int = 1,
    ) -> dict[str, Any]:
        return {
            "uid": str(uid),
            "ref": ref,
            "instance_fingerprint": fingerprint,
            "generation": max(1, int(generation)),
        }

    def _align_effect_identities(
        self,
        previous: list[dict[str, Any]],
        effects: list,
    ) -> list[dict[str, Any]]:
        """Align slots by object identity, then instance sequence.

        Builtin and VST3 effects are one chain. Exact instance matches follow
        effects through reorder/insert/remove; equal-length unmatched gaps are
        treated as in-place replacements so the slot UID survives while its
        generation advances.
        """

        current_fps = [self._effect_instance_fingerprint(fx) for fx in effects]
        matches: list[dict[str, Any] | None] = [None] * len(effects)
        used: set[int] = set()

        for current_idx, effect in enumerate(effects):
            for old_idx, entry in enumerate(previous):
                if old_idx in used:
                    continue
                if entry.get("ref") is not effect:
                    continue
                matches[current_idx] = entry
                used.add(old_idx)
                break

        for current_idx, fp in enumerate(current_fps):
            if matches[current_idx] is not None:
                continue
            for old_idx, entry in enumerate(previous):
                if old_idx in used:
                    continue
                if entry.get("instance_fingerprint") == fp:
                    matches[current_idx] = entry
                    used.add(old_idx)
                    break

        unmatched_current = [i for i, entry in enumerate(matches) if entry is None]
        unmatched_previous = [i for i in range(len(previous)) if i not in used]
        if len(previous) == len(effects):
            for current_idx, old_idx in zip(unmatched_current, unmatched_previous):
                matches[current_idx] = previous[old_idx]
                used.add(old_idx)

        out: list[dict[str, Any]] = []
        for current_idx, effect in enumerate(effects):
            fp = current_fps[current_idx]
            old = matches[current_idx]
            if old is None:
                entry = self._effect_identity(
                    self._new_identity_uid("fx"),
                    ref=effect,
                    fingerprint=fp,
                    generation=1,
                )
            else:
                generation = int(old.get("generation", 1) or 1)
                if old.get("instance_fingerprint") != fp:
                    generation += 1
                entry = self._effect_identity(
                    str(old.get("uid") or self._new_identity_uid("fx")),
                    ref=effect,
                    fingerprint=fp,
                    generation=generation,
                )
            try:
                effect._tsov_slot_uid = entry["uid"]
                effect._tsov_instance_generation = entry["generation"]
            except (AttributeError, TypeError):
                pass
            out.append(entry)
        return out

    def _align_track_identities(
        self,
        previous: list[dict[str, Any]],
        tracks: list,
    ) -> list[dict[str, Any]]:
        """Keep a track UID across object reuse, undo/redo and reorder."""

        matches: list[dict[str, Any] | None] = [None] * len(tracks)
        used: set[int] = set()

        for current_idx, track in enumerate(tracks):
            for old_idx, entry in enumerate(previous):
                if old_idx in used:
                    continue
                if entry.get("ref") is not track:
                    continue
                matches[current_idx] = entry
                used.add(old_idx)
                break

        # Exact name+source is the strongest deserialized identity.
        for current_idx, track in enumerate(tracks):
            if matches[current_idx] is not None:
                continue
            signature = (str(getattr(track, "name", "") or ""), self._track_source_fingerprint(track))
            for old_idx, entry in enumerate(previous):
                if old_idx in used:
                    continue
                if entry.get("signature") == signature:
                    matches[current_idx] = entry
                    used.add(old_idx)
                    break

        # Renaming an unchanged source or changing a source on a stable named
        # track still represents the same track.
        for current_idx, track in enumerate(tracks):
            if matches[current_idx] is not None:
                continue
            name = str(getattr(track, "name", "") or "")
            source = self._track_source_fingerprint(track)
            for old_idx, entry in enumerate(previous):
                if old_idx in used:
                    continue
                if (
                    str(entry.get("name") or "") == name
                    or entry.get("source_fingerprint") == source
                ):
                    matches[current_idx] = entry
                    used.add(old_idx)
                    break

        out: list[dict[str, Any]] = []
        for current_idx, track in enumerate(tracks):
            source = self._track_source_fingerprint(track)
            old = matches[current_idx]
            if old is None:
                entry = {
                    "uid": self._new_identity_uid("trk"),
                    "ref": track,
                    "name": str(getattr(track, "name", "") or ""),
                    "source_fingerprint": source,
                    "signature": (str(getattr(track, "name", "") or ""), source),
                    "generation": 1,
                }
            else:
                generation = int(old.get("generation", 1) or 1)
                if old.get("source_fingerprint") != source:
                    generation += 1
                entry = {
                    **old,
                    "ref": track,
                    "name": str(getattr(track, "name", "") or ""),
                    "source_fingerprint": source,
                    "signature": (str(getattr(track, "name", "") or ""), source),
                    "generation": generation,
                }
            try:
                track._tsov_track_uid = entry["uid"]
                track._tsov_instance_generation = entry["generation"]
            except (AttributeError, TypeError):
                pass
            out.append(entry)
        return out

    def _identity_state_for(self, project_name: str) -> dict[str, Any]:
        with self._session_lock:
            return self._identity_by_project.get(
                str(project_name),
                {"tracks": [], "buses": [], "master_effects": []},
            )

    def _slot_identity(
        self,
        project,
        *,
        target: str,
        track_idx: int,
        fx_idx: int,
    ) -> tuple[str, str, int]:
        """Return ``(owner_uid, slot_uid, generation)`` for a score slot."""

        state = self._identity_state_for(project.name)
        if target == "master":
            effects = list(getattr(getattr(project.score, "master", None), "effects", None) or [])
            entries = list(state.get("master_effects") or [])
            if not (0 <= fx_idx < len(effects)) or fx_idx >= len(entries):
                raise LiveEditorError(f"效果槽越界：{fx_idx}")
            entry = entries[fx_idx]
            return "master", str(entry["uid"]), int(entry.get("generation", 1) or 1)
        if not (0 <= track_idx < len(project.score.tracks)):
            raise LiveEditorError(f"轨下标越界：{track_idx}")
        track = project.score.tracks[track_idx]
        uid = str(getattr(track, "_tsov_track_uid", "") or "")
        generation = int(getattr(track, "_tsov_instance_generation", 1) or 1)
        if not uid:
            # A direct unit-test call may bypass _manifest_for. Derive a
            # deterministic session key without mutating the score schema.
            uid = f"track-{track_idx}"
        if target in ("instrument", "track-instrument"):
            return uid, f"{uid}:source", generation
        effects = list(getattr(track.instrument, "effects", None) or [])
        owner_entry = next(
            (entry for entry in state.get("tracks", []) if entry.get("ref") is track),
            {},
        )
        entries = list(owner_entry.get("effects") or [])
        if not (0 <= fx_idx < len(effects)):
            raise LiveEditorError(f"效果槽越界：{fx_idx}")
        if fx_idx < len(entries):
            entry = entries[fx_idx]
            return uid, str(entry["uid"]), int(entry.get("generation", 1) or 1)
        slot_uid = str(
            getattr(effects[fx_idx], "_tsov_slot_uid", "")
            or f"{uid}:fx:{fx_idx}"
        )
        return uid, slot_uid, int(
            getattr(effects[fx_idx], "_tsov_instance_generation", 1) or 1
        )

    def _locate_slot_by_state_path(
        self,
        project,
        target: str,
        state_path: str | Path,
    ) -> tuple[int, int, str, int] | None:
        """Resolve an old window's stable state file to its current slot."""

        try:
            wanted = Path(state_path).expanduser().resolve()
        except OSError:
            return None

        def same(expected: Path) -> bool:
            try:
                return expected.expanduser().resolve() == wanted
            except OSError:
                return False

        if target == "instrument":
            for track_idx, track in enumerate(project.score.tracks):
                program = str(getattr(track.instrument, "program", "") or "")
                if not program.startswith("vst3:"):
                    continue
                _, slot_uid, generation = self._slot_identity(
                    project,
                    target="instrument",
                    track_idx=track_idx,
                    fx_idx=0,
                )
                preset = getattr(track.instrument, "preset", None) or {}
                explicit = (
                    self._resolve_existing_state(preset.get("path"), project)
                    if str(preset.get("kind") or "") == "state"
                    else None
                )
                expected = self._editor_state_for(
                    project,
                    plugin=program[len("vst3:"):],
                    target="instrument",
                    track_idx=track_idx,
                    fx_idx=0,
                    slot_uid=slot_uid,
                    state_path=explicit,
                )
                if same(expected):
                    return track_idx, 0, slot_uid, generation
            return None

        if target == "master":
            effects = list(getattr(project.score.master, "effects", None) or [])
            for fx_idx, effect in enumerate(effects):
                if str(getattr(effect, "type", "") or "") != "vst3":
                    continue
                plugin = str((getattr(effect, "params", None) or {}).get("path") or "")
                _, slot_uid, generation = self._slot_identity(
                    project,
                    target="master",
                    track_idx=0,
                    fx_idx=fx_idx,
                )
                explicit = self._resolve_existing_state(
                    (getattr(effect, "params", None) or {}).get("state_path"),
                    project,
                )
                expected = self._editor_state_for(
                    project,
                    plugin=plugin,
                    target="master",
                    track_idx=0,
                    fx_idx=fx_idx,
                    slot_uid=slot_uid,
                    state_path=explicit,
                )
                if same(expected):
                    return fx_idx, fx_idx, slot_uid, generation
            return None

        for track_idx, track in enumerate(project.score.tracks):
            effects = list(getattr(track.instrument, "effects", None) or [])
            for fx_idx, effect in enumerate(effects):
                if str(getattr(effect, "type", "") or "") != "vst3":
                    continue
                plugin = str((getattr(effect, "params", None) or {}).get("path") or "")
                _, slot_uid, generation = self._slot_identity(
                    project,
                    target="effect",
                    track_idx=track_idx,
                    fx_idx=fx_idx,
                )
                explicit = self._resolve_existing_state(
                    (getattr(effect, "params", None) or {}).get("state_path"),
                    project,
                )
                expected = self._editor_state_for(
                    project,
                    plugin=plugin,
                    target="track",
                    track_idx=track_idx,
                    fx_idx=fx_idx,
                    slot_uid=slot_uid,
                    state_path=explicit,
                )
                if same(expected):
                    return track_idx, fx_idx, slot_uid, generation
        return None

    def _editor_state_for(
        self,
        project,
        *,
        plugin: str,
        target: str,
        track_idx: int,
        fx_idx: int,
        slot_uid: str | None = None,
        state_path: str | Path | None = None,
    ) -> Path:
        if state_path:
            explicit = Path(str(state_path))
            if not explicit.is_absolute():
                explicit = project.root / explicit
            return explicit
        if slot_uid:
            key = f"{project.name}|{target}|{slot_uid}|{plugin}"
        else:
            # Legacy compatibility for callers/windows that predate UIDs.
            key = f"{project.name}|{target}|{track_idx}|{fx_idx}|{plugin}"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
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
        owner_uid: str = "",
        slot_identities: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for fx_idx, fx in enumerate(effects or []):
            identity = (
                slot_identities[fx_idx]
                if slot_identities is not None and fx_idx < len(slot_identities)
                else {}
            )
            slot_uid = str(
                identity.get("uid")
                or getattr(fx, "_tsov_slot_uid", "")
                or f"{owner_uid or target}:fx:{fx_idx}"
            )
            generation = int(
                identity.get("generation")
                or getattr(fx, "_tsov_instance_generation", 1)
                or 1
            )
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
                        "uid": slot_uid,
                        "generation": generation,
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
                    slot_uid=slot_uid,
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
                "params": resolve_vst3_params_for_host(plugin, raw_params),
                "bypass": not bool(getattr(fx, "enabled", True)),
                "name": Path(plugin).stem or f"effect-{fx_idx + 1}",
                "uid": slot_uid,
                "generation": generation,
            }
            if state_path:
                item["state"] = state_path
            out.append(item)
        return out

    def _prewarm_vst3_param_cache(self, project) -> None:
        requests: list[tuple[str, dict | None]] = []
        lazy_enabled = self._lazy_muted_enabled()
        progressive_enabled = self._progressive_enabled()
        raw_tracks = list(getattr(project.score, "tracks", None) or [])
        with self._session_lock:
            has_client = self._client is not None and self._project_name == project.name
            dormant_tracks = set(self._dormant_score_tracks)
            pending_tracks = set(self._progressive_pending_tracks)
        cold_deferred: set[int] = set()
        if not has_client and progressive_enabled:
            unmuted_heavy = [
                i for i, tr in enumerate(raw_tracks)
                if self._is_heavy_midi_track(tr)
                and not (bool(getattr(tr, "mute", False)) and not bool(getattr(tr, "solo", False)))
            ]
            if len(unmuted_heavy) >= self._progressive_min_heavy():
                prio = {i for i in unmuted_heavy if bool(getattr(raw_tracks[i], "solo", False))}
                taken = 0
                budget = self._progressive_initial_heavy()
                for i in unmuted_heavy:
                    if i not in prio and taken < budget:
                        prio.add(i)
                        taken += 1
                cold_deferred = {i for i in unmuted_heavy if i not in prio}
        for idx, track in enumerate(raw_tracks):
            if getattr(track, "freeze", None):
                continue
            if idx in cold_deferred or idx in pending_tracks:
                continue
            if (
                lazy_enabled
                and self._is_heavy_midi_track(track)
                and bool(getattr(track, "mute", False))
                and not bool(getattr(track, "solo", False))
                and (not has_client or idx in dormant_tracks)
            ):
                continue
            inst = getattr(track, "instrument", None)
            program = str(getattr(inst, "program", "") or "")
            if program.startswith("vst3:"):
                plugin = _resolve_plugin(program)
                inst_params = getattr(inst, "params", None)
                if plugin is not None and inst_params:
                    requests.append((str(plugin), inst_params))
            for fx in getattr(inst, "effects", None) or []:
                if getattr(fx, "type", None) == "vst3":
                    raw = dict(getattr(fx, "params", None) or {})
                    if raw.get("path"):
                        requests.append((str(raw["path"]), raw))
        for bus in getattr(project.score, "buses", None) or []:
            for fx in getattr(bus, "effects", None) or []:
                if getattr(fx, "type", None) == "vst3":
                    raw = dict(getattr(fx, "params", None) or {})
                    if raw.get("path"):
                        requests.append((str(raw["path"]), raw))
        for fx in getattr(getattr(project.score, "master", None), "effects", None) or []:
            if getattr(fx, "type", None) == "vst3":
                raw = dict(getattr(fx, "params", None) or {})
                if raw.get("path"):
                    requests.append((str(raw["path"]), raw))
        if requests:
            resolve_vst3_params_batch(requests)

    def _manifest_for(
        self, project, *, continuous_tracks: frozenset[int] = frozenset(),
    ) -> tuple[list[dict[str, Any]], list[int]]:
        self._validate_live_sources(project)
        self._prewarm_vst3_param_cache(project)
        tracks: list[dict[str, Any]] = []
        master_effects: list[dict[str, Any]] = []
        selected: list[int] = []
        previous_identity = self._identity_state_for(project.name)
        aligned_tracks = self._align_track_identities(
            list(previous_identity.get("tracks") or []),
            list(project.score.tracks),
        )
        track_effects: dict[int, list[dict[str, Any]]] = {}
        muted_dormant_indices: set[int] = set()
        progressive_dormant_list: list[int] = []
        deferred_progressive = self._compute_progressive_deferred_indices(project, aligned_tracks)
        woken_heavy_uids: set[str] = set()
        sample_rate = int(float(os.environ.get("TSOV_LIVE_SAMPLE_RATE", "44100")))
        for index, track in enumerate(project.score.tracks):
            kind = str(getattr(track, "kind", "midi") or "midi")
            if kind == "audio":
                if not track.audio_clips():
                    continue
                track_identity = aligned_tracks[index]
                effect_identities = self._align_effect_identities(
                    list(track_identity.get("effects") or []),
                    list(getattr(track.instrument, "effects", None) or []),
                )
                track_effects[index] = effect_identities
                asset = _audio_asset_for(project, track, index, sample_rate)
                tracks.append({
                    "type": "audio",
                    "path": str(asset.resolve()),
                    "name": track.name or f"audio {index + 1}",
                    "gain": float(getattr(track.instrument, "volume", 1.0)),
                    "pan": float(track.pan),
                    "bus": str(getattr(track, "bus", "master") or "master"),
                    "note": 60,
                    "uid": str(track_identity["uid"]),
                    "generation": int(track_identity.get("generation", 1) or 1),
                })
                effects = self._manifest_effects_for(
                    project,
                    list(getattr(track.instrument, "effects", None) or []),
                    target="track",
                    track_idx=index,
                    owner_uid=str(track_identity["uid"]),
                    slot_identities=effect_identities,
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
                track_identity = aligned_tracks[index]
                track_effects[index] = []
                tracks.append({
                    "type": "audio",
                    "path": str(asset.resolve()),
                    "name": track.name or f"track {index + 1}",
                    "gain": float(track.instrument.volume),
                    "pan": float(track.pan),
                    "bus": str(getattr(track, "bus", "master") or "master"),
                    "note": 60,
                    "uid": str(track_identity["uid"]),
                    "generation": int(track_identity.get("generation", 1) or 1),
                })
                # Frozen assets already contain the offline effect chain.
                selected.append(index)
                continue
            if not track.notes and not self._requested_editor_track(project, index):
                continue
            track_identity = aligned_tracks[index]
            track_uid = str(track_identity["uid"])
            muted_dormant = self._track_should_start_dormant(track, track_uid)
            prog_dormant = (not muted_dormant) and (index in deferred_progressive)
            if muted_dormant or prog_dormant:
                track_effects[index] = []
                tracks.append({
                    "type": "dormant",
                    "name": track.name or f"track {index + 1}",
                    "gain": float(track.instrument.volume),
                    "pan": float(track.pan),
                    "bus": str(getattr(track, "bus", "master") or "master"),
                    "note": 60,
                    "uid": track_uid,
                    "generation": int(track_identity.get("generation", 1) or 1),
                })
                if muted_dormant:
                    muted_dormant_indices.add(index)
                else:
                    progressive_dormant_list.append(index)
                selected.append(index)
                continue
            if self._is_heavy_midi_track(track):
                woken_heavy_uids.add(track_uid)
            effect_identities = self._align_effect_identities(
                list(track_identity.get("effects") or []),
                list(getattr(track.instrument, "effects", None) or []),
            )
            track_effects[index] = effect_identities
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
                "uid": str(track_identity["uid"]),
                "generation": int(track_identity.get("generation", 1) or 1),
            }

            if program.startswith("vst3:"):
                plugin = _resolve_plugin(program)
                if plugin is None or not plugin.exists():
                    raise LiveUnsupported(f"VST3 插件不存在：{track.name} / {program}")
                # A fast source uses its explicit state or plugin defaults, never
                # a shared editor snapshot left behind by a different project.
                if state_path is None and index not in continuous_tracks:
                    saved = self._editor_state_for(
                        project,
                        plugin=str(plugin),
                        target="instrument",
                        track_idx=index,
                        fx_idx=0,
                        slot_uid=f"{track_identity['uid']}:source",
                        state_path=state_path,
                    )
                    # P127：Kontakt 等多音色宿主容器禁止跨轨/跨工程回退读取全局共享 editor_state_path，
                    # 防止新挂或清空预设后被旧音色强行覆盖。
                    if not saved.is_file() and "kontakt" not in plugin.name.lower():
                        saved = editor_state_path(str(plugin))
                    if saved.is_file():
                        state_path = str(saved.resolve())
                item.update({
                    "type": "vst3",
                    "plugin": str(plugin),
                    "params": resolve_vst3_params_for_host(
                        str(plugin), getattr(track.instrument, "params", None)
                    ),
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
                # P127：SFZ 轨始终按当前 sfz 路径生成 sfizz state，避免被换源残留的 VST3 preset 劫持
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
                owner_uid=str(track_identity["uid"]),
                slot_identities=effect_identities,
            )
            if effects:
                item["effects"] = effects
            tracks.append(item)
            selected.append(index)

        previous_buses = list(previous_identity.get("buses") or [])
        buses: list[dict[str, Any]] = []
        bus_identity_out: list[dict[str, Any]] = []
        used_bus_indexes: set[int] = set()
        for bus_idx, bus in enumerate(getattr(project.score, "buses", None) or []):
            matched_idx: int | None = None
            for old_idx, old in enumerate(previous_buses):
                if old_idx not in used_bus_indexes and old.get("ref") is bus:
                    matched_idx = old_idx
                    break
            if matched_idx is None:
                for old_idx, old in enumerate(previous_buses):
                    if old_idx in used_bus_indexes:
                        continue
                    if str(old.get("name") or "") == str(bus.name):
                        matched_idx = old_idx
                        break
            old_bus = previous_buses[matched_idx] if matched_idx is not None else {}
            if matched_idx is not None:
                used_bus_indexes.add(matched_idx)
            bus_uid = str(old_bus.get("uid") or self._new_identity_uid("bus"))
            effect_identities = self._align_effect_identities(
                list(old_bus.get("effects") or []),
                list(getattr(bus, "effects", None) or []),
            )
            try:
                bus._tsov_bus_uid = bus_uid
            except (AttributeError, TypeError):
                pass
            buses.append({
                "name": str(bus.name),
                "uid": bus_uid,
                "gain": float(bus.volume),
                "pan": float(bus.pan),
                "mute": bool(getattr(bus, "mute", False)),
                "effects": self._manifest_effects_for(
                    project,
                    list(getattr(bus, "effects", None) or []),
                    target="bus",
                    track_idx=bus_idx,
                    owner_uid=bus_uid,
                    slot_identities=effect_identities,
                ),
            })
            bus_identity_out.append({
                "uid": bus_uid,
                "ref": bus,
                "name": str(bus.name),
                "effects": effect_identities,
            })

        previous_master_effects = list(
            previous_identity.get("master_effects") or []
        )
        master_effect_identities = self._align_effect_identities(
            previous_master_effects,
            list(getattr(getattr(project.score, "master", None), "effects", None) or []),
        )
        master_effects = self._manifest_effects_for(
            project,
            list(getattr(getattr(project.score, "master", None), "effects", None) or []),
            target="master",
            track_idx=0,
            owner_uid="master",
            slot_identities=master_effect_identities,
        )
        selected_identity = [
            {
                **aligned_tracks[index],
                "effects": list(track_effects.get(index, [])),
            }
            for index in selected
        ]
        with self._session_lock:
            self._manifest_buses = buses
            self._manifest_master_effects = master_effects
            self._progressive_pending_tracks = list(progressive_dormant_list)
            self._progressive_total_active = max(0, len(selected) - len(muted_dormant_indices))
            self._dormant_score_tracks = set(muted_dormant_indices) | set(progressive_dormant_list)
            self._woken_track_uids.update(woken_heavy_uids)
            self._identity_by_project[project.name] = {
                "tracks": selected_identity,
                "buses": bus_identity_out,
                "master_effects": master_effect_identities,
            }
        if not selected:
            raise LiveUnsupported(
                "工程里还没有可播放的内容（空轨不发声）——先写音符、导入音频或录一段"
            )
        return tracks, selected

    def _device_types(self) -> list[str]:
        """首选设备类型 + 可选共享模式兜底。

        未显式设环境变量 `TSOV_LIVE_DEVICE_TYPE` 时遵循 `self._device_mode`：
        - `"shared"`（默认）：仅 `Windows Audio`（系统共享，切屏/看视频零冲突）；
        - `"exclusive"`：首选 `Exclusive`，默认允许回退 `Windows Audio`（`TSOV_LIVE_DEVICE_FALLBACK=0` 禁用）。
        """
        env_primary = str(os.environ.get("TSOV_LIVE_DEVICE_TYPE", "") or "").strip()
        if env_primary:
            primary = env_primary
        elif self._device_mode == "exclusive":
            primary = _DEVICE_TYPE_EXCLUSIVE
        else:
            return [_DEVICE_TYPE_SHARED]

        fallback = os.environ.get("TSOV_LIVE_DEVICE_FALLBACK", _DEVICE_TYPE_SHARED)
        out = [primary]
        if (
            fallback
            and fallback != primary
            and os.environ.get("TSOV_LIVE_DEVICE_FALLBACK", "") != "0"
        ):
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
            track_uid = str(item.get("uid") or f"track:{engine_track}")
            if str(item.get("type") or "") == "vst3":
                out[("track", track_uid, 0)] = cls._state_signature(item)
            for fx_index, fx in enumerate(item.get("effects") or []):
                slot_uid = str(fx.get("uid") or f"effect:{track_uid}:{fx_index}")
                out[("effect", slot_uid, 0)] = cls._state_signature(fx)
        for fx_index, fx in enumerate(master_effects):
            slot_uid = str(fx.get("uid") or f"master:{fx_index}")
            out[("master_effect", slot_uid, 0)] = cls._state_signature(fx)
        for bus in buses or []:
            bus_name = str(bus.get("name") or "")
            bus_uid = str(bus.get("uid") or bus_name)
            for fx_index, fx in enumerate(bus.get("effects") or []):
                slot_uid = str(fx.get("uid") or f"bus:{bus_uid}:{fx_index}")
                out[("bus_effect", slot_uid, 0)] = cls._state_signature(fx)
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
        """Push params/bypass/state deltas for unchanged UID-backed instances."""

        actions: list[str] = []

        def update_slot(
            old: dict[str, Any],
            new: dict[str, Any],
            *,
            target: str,
            engine_track: int,
            fx_index: int,
            state_key: tuple[str, int | str, int],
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

        old_tracks = {
            str(item.get("uid") or f"track:{idx}"): (idx, item)
            for idx, item in enumerate(previous_tracks)
        }
        for engine_track, new_item in enumerate(current_tracks):
            track_uid = str(new_item.get("uid") or f"track:{engine_track}")
            old_pair = old_tracks.get(track_uid)
            old_item = old_pair[1] if old_pair is not None else {}
            same_source = bool(
                old_item
                and str(old_item.get("type") or "") == str(new_item.get("type") or "")
                and str(old_item.get("plugin") or "") == str(new_item.get("plugin") or "")
                and str(old_item.get("soundfont") or "") == str(new_item.get("soundfont") or "")
                and int(old_item.get("program", 0) or 0)
                == int(new_item.get("program", 0) or 0)
                and str(old_item.get("path") or "") == str(new_item.get("path") or "")
            )
            if same_source and str(new_item.get("type") or "") == "vst3":
                update_slot(
                    old_item,
                    new_item,
                    target="track",
                    engine_track=engine_track,
                    fx_index=0,
                    state_key=("track", track_uid, 0),
                )
            old_effects = list(old_item.get("effects") or [])
            new_effects = list(new_item.get("effects") or [])
            old_effects_by_uid = {
                str(fx.get("uid") or f"effect:{track_uid}:{idx}"): fx
                for idx, fx in enumerate(old_effects)
            }
            for fx_index, new_fx in enumerate(new_effects):
                slot_uid = str(
                    new_fx.get("uid") or f"effect:{track_uid}:{fx_index}"
                )
                old_fx = old_effects_by_uid.get(slot_uid)
                if old_fx is None:
                    continue
                if self._manifest_effect_signature(old_fx) != self._manifest_effect_signature(new_fx):
                    continue
                update_slot(
                    old_fx,
                    new_fx,
                    target="effect",
                    engine_track=engine_track,
                    fx_index=fx_index,
                    state_key=("effect", slot_uid, 0),
                )

        old_master_by_uid = {
            str(fx.get("uid") or f"master:{idx}"): fx
            for idx, fx in enumerate(previous_master)
        }
        for fx_index, new_fx in enumerate(current_master):
            slot_uid = str(new_fx.get("uid") or f"master:{fx_index}")
            old_fx = old_master_by_uid.get(slot_uid)
            if old_fx is None:
                continue
            if self._manifest_effect_signature(old_fx) != self._manifest_effect_signature(new_fx):
                continue
            update_slot(
                old_fx,
                new_fx,
                target="master_effect",
                engine_track=0,
                fx_index=fx_index,
                state_key=("master_effect", slot_uid, 0),
            )

        old_buses = {
            str(bus.get("uid") or bus.get("name") or idx): bus
            for idx, bus in enumerate(previous_buses or [])
        }
        for new_bus in current_buses or []:
            old_bus = old_buses.get(
                str(new_bus.get("uid") or new_bus.get("name") or "")
            )
            if old_bus is None:
                continue
            bus_name = str(new_bus.get("name") or old_bus.get("name") or "")
            old_effects = list(old_bus.get("effects") or [])
            new_effects = list(new_bus.get("effects") or [])
            old_effects_by_uid = {
                str(fx.get("uid") or f"bus:{bus_name}:{idx}"): fx
                for idx, fx in enumerate(old_effects)
            }
            for fx_index, new_fx in enumerate(new_effects):
                slot_uid = str(
                    new_fx.get("uid") or f"bus:{bus_name}:{fx_index}"
                )
                old_fx = old_effects_by_uid.get(slot_uid)
                if old_fx is None:
                    continue
                if self._manifest_effect_signature(old_fx) != self._manifest_effect_signature(new_fx):
                    continue
                update_slot(
                    old_fx,
                    new_fx,
                    target="bus_effect",
                    engine_track=0,
                    fx_index=fx_index,
                    state_key=("bus_effect", slot_uid, 0),
                    bus_name=bus_name,
                )
        return actions

    @staticmethod
    def _manifest_source_signature(item: dict[str, Any]) -> tuple:
        return (
            str(item.get("type") or ""),
            str(item.get("plugin") or ""),
            str(item.get("soundfont") or ""),
            int(item.get("bank", 0) or 0),
            int(item.get("program", 0) or 0),
            str(item.get("path") or ""),
        )

    @staticmethod
    def _manifest_effect_signature(item: dict[str, Any]) -> tuple:
        return (
            str(item.get("type") or ""),
            str(item.get("kind") or ""),
            str(item.get("plugin") or ""),
        )

    def _compile_effect_ops(
        self,
        *,
        owner_uid: str,
        previous: list[dict[str, Any]],
        current: list[dict[str, Any]],
        target: str | None = None,
    ) -> list[dict[str, Any]]:
        """Compile one effect chain, keeping insert and replace distinct."""

        old_by_uid = {
            str(fx.get("uid") or f"legacy:{idx}"): (idx, fx)
            for idx, fx in enumerate(previous)
        }
        current_uids = {
            str(fx.get("uid") or f"legacy:{idx}")
            for idx, fx in enumerate(current)
        }
        ops: list[dict[str, Any]] = []

        common_target = {"target": target} if target else {}
        for old_idx in range(len(previous) - 1, -1, -1):
            old = previous[old_idx]
            slot_uid = str(old.get("uid") or f"legacy:{old_idx}")
            if slot_uid in current_uids:
                continue
            ops.append({
                "op": "remove_effect",
                "owner_uid": str(owner_uid),
                "slot_uid": slot_uid,
                "expected_index": int(old_idx),
                **common_target,
            })

        for new_idx, new in enumerate(current):
            slot_uid = str(new.get("uid") or f"legacy:{new_idx}")
            old_pair = old_by_uid.get(slot_uid)
            if old_pair is None:
                ops.append({
                    "op": "insert_effect",
                    "owner_uid": str(owner_uid),
                    "slot_uid": slot_uid,
                    "at": int(new_idx),
                    "effect": dict(new),
                    **common_target,
                })
                continue
            old_idx, old = old_pair
            if self._manifest_effect_signature(old) != self._manifest_effect_signature(new):
                ops.append({
                    "op": "replace_effect",
                    "owner_uid": str(owner_uid),
                    "slot_uid": slot_uid,
                    "expected_index": int(old_idx),
                    "instance_generation": int(new.get("generation", 1) or 1),
                    "effect": dict(new),
                    **common_target,
                })

        old_common = [
            str(fx.get("uid") or f"legacy:{idx}")
            for idx, fx in enumerate(previous)
            if str(fx.get("uid") or f"legacy:{idx}") in current_uids
        ]
        new_common = [
            str(fx.get("uid") or f"legacy:{idx}")
            for idx, fx in enumerate(current)
            if str(fx.get("uid") or f"legacy:{idx}") in old_by_uid
        ]
        if old_common != new_common and new_common:
            ops.append({
                "op": "reorder_effects",
                "owner_uid": str(owner_uid),
                "ordered_slot_uids": new_common,
                **common_target,
            })
        return ops

    def _compile_graph_patch(
        self,
        previous_tracks: list[dict[str, Any]],
        current_tracks: list[dict[str, Any]],
        *,
        previous_buses: list[dict[str, Any]] | None = None,
        current_buses: list[dict[str, Any]] | None = None,
        previous_master_effects: list[dict[str, Any]] | None = None,
        current_master_effects: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Compile manifest delta into the locked all-or-nothing op language."""

        previous_buses = list(previous_buses or [])
        current_buses = list(current_buses or [])
        previous_master_effects = list(previous_master_effects or [])
        current_master_effects = list(current_master_effects or [])
        ops: list[dict[str, Any]] = []

        old_tracks = {
            str(item.get("uid") or f"legacy-track:{idx}"): (idx, item)
            for idx, item in enumerate(previous_tracks)
        }
        current_uid_set = {
            str(item.get("uid") or f"legacy-track:{idx}")
            for idx, item in enumerate(current_tracks)
        }
        for old_idx in range(len(previous_tracks) - 1, -1, -1):
            item = previous_tracks[old_idx]
            track_uid = str(item.get("uid") or f"legacy-track:{old_idx}")
            if track_uid in current_uid_set:
                continue
            ops.append({
                "op": "remove_track",
                "track_uid": track_uid,
                "expected_index": int(old_idx),
            })

        # The native transaction validates each op against the staging graph.
        # Removals have already compacted it; inserts shift later replacements.
        staging = [uid for uid in old_tracks if uid in current_uid_set]
        new_uid_order = []
        for new_idx, item in enumerate(current_tracks):
            track_uid = str(item.get("uid") or f"legacy-track:{new_idx}")
            new_uid_order.append(track_uid)
            old_pair = old_tracks.get(track_uid)
            if old_pair is None:
                staging.insert(new_idx, track_uid)
                ops.append({
                    "op": "add_track",
                    "track_uid": track_uid,
                    "at": int(new_idx),
                    "spec": dict(item),
                })
                continue
            _, old = old_pair
            state_cleared = bool(old.get("state")) and not item.get("state")
            audio_regenerated = (
                str(item.get("type") or "") == "audio"
                and int(item.get("generation", 1) or 1) != int(old.get("generation", 1) or 1)
            )
            if (
                self._manifest_source_signature(old) != self._manifest_source_signature(item)
                or state_cleared
                or audio_regenerated
            ):
                source = dict(item)
                source.pop("effects", None)
                ops.append({
                    "op": "replace_track_source",
                    "track_uid": track_uid,
                    "expected_index": staging.index(track_uid),
                    "source": source,
                    "instance_generation": int(item.get("generation", 1) or 1),
                })
            ops.extend(
                self._compile_effect_ops(
                    owner_uid=track_uid,
                    previous=list(old.get("effects") or []),
                    current=list(item.get("effects") or []),
                )
            )

        if staging != new_uid_order:
            positions = {uid: idx for idx, uid in enumerate(staging)}
            ops.append({
                "op": "move_tracks",
                # New position k takes the Track previously at order[k].
                "order": [positions[uid] for uid in new_uid_order],
            })

        old_buses = {
            str(bus.get("uid") or bus.get("name") or f"legacy-bus:{idx}"): (
                idx,
                bus,
            )
            for idx, bus in enumerate(previous_buses)
        }
        current_bus_uids = {
            str(bus.get("uid") or bus.get("name") or f"legacy-bus:{idx}")
            for idx, bus in enumerate(current_buses)
        }
        for old_idx, bus in enumerate(previous_buses):
            bus_uid = str(bus.get("uid") or bus.get("name") or f"legacy-bus:{old_idx}")
            if bus_uid not in current_bus_uids:
                ops.append({
                    "op": "remove_bus",
                    "bus_uid": bus_uid,
                    "name": str(bus.get("name") or ""),
                })
        for new_idx, bus in enumerate(current_buses):
            bus_uid = str(bus.get("uid") or bus.get("name") or f"legacy-bus:{new_idx}")
            old_pair = old_buses.get(bus_uid)
            if old_pair is None:
                ops.append({
                    "op": "add_bus",
                    "bus_uid": bus_uid,
                    "name": str(bus.get("name") or ""),
                    "at": int(new_idx),
                    "spec": dict(bus),
                })
                continue
            if str(old_pair[1].get("name") or "") != str(bus.get("name") or ""):
                ops.append({
                    "op": "remove_bus",
                    "bus_uid": bus_uid,
                    "name": str(old_pair[1].get("name") or ""),
                })
                ops.append({
                    "op": "add_bus",
                    "bus_uid": bus_uid,
                    "name": str(bus.get("name") or ""),
                    "at": int(new_idx),
                    "spec": dict(bus),
                })
                continue
            ops.extend(
                self._compile_effect_ops(
                    owner_uid=bus_uid,
                    previous=list(old_pair[1].get("effects") or []),
                    current=list(bus.get("effects") or []),
                    target="bus_effect",
                )
            )

        ops.extend(
            self._compile_effect_ops(
                owner_uid="master",
                previous=previous_master_effects,
                current=current_master_effects,
                target="master_effect",
            )
        )
        return ops

    def _requires_full_rebuild(
        self,
        project,
        *,
        client: HostClient | None = None,
    ) -> bool:
        """Only device-format changes are inherently unsupported in-place."""

        if client is None:
            return False
        requested = float(os.environ.get("TSOV_LIVE_SAMPLE_RATE", "44100"))
        configured = getattr(client, "sample_rate", None)
        if configured is not None:
            return abs(requested - float(configured)) > 0.5
        actual = float((getattr(client, "info", {}) or {}).get("sampleRate", requested))
        return abs(requested - actual) > 0.5

    @staticmethod
    def _graph_patch_unsupported(exc: Exception) -> bool:
        text = f"{type(exc).__name__}: {exc}".lower()
        return any(
            marker in text
            for marker in (
                "-32601",
                "method not found",
                "unknown method",
                "not supported",
                "unsupported",
                "protocol",
                "requires_full_rebuild",
                "requires full rebuild",
            )
        )

    @staticmethod
    def _is_graph_revision_conflict(exc_or_text: object) -> bool:
        text = (
            exc_or_text
            if isinstance(exc_or_text, str)
            else f"{type(exc_or_text).__name__}: {exc_or_text}"
        ).lower()
        return "-32001" in text or "graph revision conflict" in text

    def _save_editor_states_for_rebuild(self, client: HostClient) -> list[dict[str, Any]]:
        saved: list[dict[str, Any]] = []
        editor_status_fn = getattr(client, "editor_status", None)
        if not callable(editor_status_fn):
            return saved
        try:
            status = dict(editor_status_fn() or {})
        except Exception:  # noqa: BLE001
            return saved
        for raw in status.get("windows") or []:
            if not isinstance(raw, dict):
                continue
            state_path = str(raw.get("state_path") or "").strip()
            target = str(raw.get("target") or "").strip()
            if not state_path or not target:
                continue
            try:
                request = {
                    "track": int(raw.get("track", 0) or 0),
                    "fx_index": int(raw.get("fx_index", 0) or 0),
                }
                if raw.get("bus"):
                    request["bus"] = str(raw["bus"])
                result = client.save_state(target, state_path, **request)
                saved.append({
                    "target": target,
                    "state_path": state_path,
                    "ok": bool(result.get("ok", True)) if isinstance(result, dict) else True,
                })
            except Exception as exc:  # noqa: BLE001 — best effort; rebuild still reports failure
                saved.append({
                    "target": target,
                    "state_path": state_path,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                })
        return saved

    @staticmethod
    def _write_manifest_atomic(path: Path, document: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        temp.write_text(
            json.dumps(document, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temp.replace(path)

    def _start_sidecar(
        self,
        project,
        *,
        tracks: list[dict[str, Any]],
        buses: list[dict[str, Any]],
        master_effects: list[dict[str, Any]],
        selected: list[int],
    ) -> tuple[HostClient, Path, str]:
        out_dir = project.root.parent / ".tsov-live"
        out_dir.mkdir(parents=True, exist_ok=True)
        # P138：文件名保持纯 ASCII——tsov-host 的 C++ main 在 Windows 上拿 ANSI/GBK argv，
        # 中文项目名进路径会被误读成乱码 → "manifest load failed: manifest not found"。
        manifest = out_dir / f"manifest-{uuid.uuid4().hex[:8]}.json"
        self._write_manifest_atomic(
            manifest,
            self._manifest_document(tracks, master_effects, buses),
        )

        # 便携包/干净机无 GP-50：未显式指定 TSOV_LIVE_DEVICE 时用空串让 tsov-host 选系统默认设备；
        # 若显式指定了设备名但本机不存在（output device not found），自动回落默认设备再试一轮。
        requested_device = os.environ.get("TSOV_LIVE_DEVICE", "").strip()
        device_candidates = [requested_device]
        if requested_device:
            device_candidates.append("")
        sample_rate = float(os.environ.get("TSOV_LIVE_SAMPLE_RATE", "44100"))
        with self._session_lock:
            block_size = int(self._block_size)
        last_exc: Exception | None = None
        client: HostClient | None = None
        for device_index, device in enumerate(device_candidates):
            for device_type in self._device_types():
                client = HostClient(
                    manifest,
                    port=_free_port(),
                    device=device,
                    device_type=device_type,
                    sample_rate=sample_rate,
                    block_size=block_size,
                )
                self._register_pending_cold_client(client)
                try:
                    self._operation_phase("starting_host")
                    self._assert_live_request_current()
                    client.start()
                    self._assert_live_request_current()
                    graph = score_to_graph(
                        project.score,
                        sample_rate=float(client.info.get("sampleRate", 44100.0)),
                    )
                    graph["tracks"] = [graph["tracks"][index] for index in selected]
                    self._operation_phase("loading_plugin_graph")
                    self._assert_live_request_current()
                    client.load_graph(graph, revision=0)
                    self._assert_live_request_current()
                    self._last_loaded_graph = graph
                    return client, manifest, device_type
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    try:
                        client.stop()
                    except Exception:  # noqa: BLE001
                        pass
                    self._forget_pending_cold_client(client)
                    client = None
                    try:
                        self._assert_live_request_current()
                    except LiveRequestSuperseded:
                        manifest.unlink(missing_ok=True)
                        raise
            if device_index + 1 < len(device_candidates):
                if not (last_exc and "output device not found" in str(last_exc)):
                    break
        manifest.unlink(missing_ok=True)
        raise last_exc or RuntimeError("live sidecar 启动失败")

    def _ensure_client(self, project) -> HostClient:
        if self._current_operation_id() is None:
            return self._run_live_operation(
                project,
                "load",
                lambda: self._ensure_client_impl(project),
            )
        return self._ensure_client_impl(project)

    def _ensure_client_impl(self, project) -> HostClient:
        def record_phase(name: str, started_at: float) -> None:
            self._last_ensure_timing[name] = round(
                (time.perf_counter() - started_at) * 1000,
                1,
            )

        with self._lifecycle_lock:
            self._operation_phase("checking_live_sources")
            self._last_ensure_timing = {
                "manifest_ms": 0.0,
                "patch_ms": 0.0,
                "hot_ms": 0.0,
                "bridge_ms": 0.0,
                "sidecar_ms": 0.0,
            }
            self.activate_project(project)
            with self._session_lock:
                start_invalidate_seq = self._invalidate_seq
                existing_client = self._client
                existing_name = self._project_name
                previous_tracks = list(self._manifest_tracks)
                previous_buses = list(self._manifest_buses)
                previous_master_effects = list(self._manifest_master_effects)
                previous_state_signatures = dict(self._manifest_state_signatures)
                existing_manifest = self._manifest

            if existing_client is not None and existing_name == project.name:
                self._validate_live_sources(project)
                manifest_started = time.perf_counter()
                tracks, selected = self._manifest_for(project)
                record_phase("manifest_ms", manifest_started)
                with self._session_lock:
                    buses = list(self._manifest_buses)
                    master_effects = list(self._manifest_master_effects)
                current_state_signatures = self._state_signatures(
                    tracks,
                    master_effects,
                    buses,
                )
                patch_started = time.perf_counter()
                ops = self._compile_graph_patch(
                    previous_tracks,
                    tracks,
                    previous_buses=previous_buses,
                    current_buses=buses,
                    previous_master_effects=previous_master_effects,
                    current_master_effects=master_effects,
                )

                # Never replay a delta on top of an unconfirmed late commit.
                uncertain = getattr(existing_client, "graph_uncertain", False) is True
                requires_rebuild = uncertain or self._requires_full_rebuild(
                    project, client=existing_client,
                )
                patch_error: Exception | None = None
                if ops and not requires_rebuild:
                    self._operation_phase("graph_patch")
                    graph_patch_fn = getattr(existing_client, "graph_patch", None)
                    if not callable(graph_patch_fn):
                        patch_error = HostError("graph_patch method not supported")
                    else:
                        transaction_id = f"tx-{uuid.uuid4().hex}"
                        base_project_rev = int(getattr(project, "_rev", 0) or 0)
                        raw_graph_rev = getattr(existing_client, "graph_rev", None)
                        if raw_graph_rev is None:
                            raw_graph_rev = getattr(existing_client, "revision", -1)
                        base_graph_rev = (
                            int(raw_graph_rev) if raw_graph_rev is not None else -1
                        )

                        def call_graph_patch():
                            try:
                                return graph_patch_fn(
                                    ops,
                                    transaction_id=transaction_id,
                                    base_project_rev=base_project_rev,
                                    base_graph_rev=base_graph_rev,
                                )
                            except HostError as exc:
                                if "message thread timeout" not in str(exc):
                                    raise
                                # A native timeout response leaves IPC usable. A
                                # socket timeout does not, so never poll in that case.
                                existing_client.graph_uncertain = True
                                started = time.perf_counter()
                                try:
                                    snap = existing_client.state()
                                    rev = snap.get("graph_rev")
                                    confirmed = (
                                        snap.get("last_patch_id") == transaction_id
                                        and isinstance(rev, int) and rev > base_graph_rev
                                        and snap.get("last_patch_rev") == rev
                                        and [t["uid"] for t in snap["tracks"]]
                                        == [t["uid"] for t in tracks]
                                    )
                                except Exception as read_error:
                                    raise HostError(
                                        f"message thread timeout, readback failed: {type(read_error).__name__}"
                                    ) from exc
                                finally:
                                    record_phase("patch_readback_ms", started)
                                if not confirmed:
                                    raise
                                return {"ok": True, "graph_rev": rev, "transaction_id": transaction_id}

                        def retry_after_conflict():
                            nonlocal base_graph_rev
                            state_fn = getattr(existing_client, "state", None)
                            if not callable(state_fn):
                                raise HostError(
                                    "graph revision conflict: state() unavailable"
                                )
                            state_snap = state_fn()
                            if not isinstance(state_snap, dict):
                                raise HostError(
                                    "graph revision conflict: state refresh invalid"
                                )

                            host_tracks = state_snap.get("tracks")
                            previous_uids = [
                                str(track.get("uid") or "")
                                for track in previous_tracks
                            ]
                            previous_uses_uids = bool(previous_tracks) and all(
                                isinstance(track, dict)
                                and bool(str(track.get("uid") or ""))
                                for track in previous_tracks
                            )
                            host_tracks_have_uids = (
                                isinstance(host_tracks, list)
                                and bool(host_tracks)
                                and all(
                                    isinstance(track, dict) and "uid" in track
                                    for track in host_tracks
                                )
                            )
                            if previous_uses_uids and host_tracks_have_uids:
                                host_uids = [
                                    str(track.get("uid") or "")
                                    for track in host_tracks
                                ]
                                if host_uids != previous_uids:
                                    raise HostError(
                                        "graph revision conflict: track uid mismatch"
                                    )

                            refreshed_graph_rev = getattr(
                                existing_client, "graph_rev", None
                            )
                            if refreshed_graph_rev is None:
                                refreshed_graph_rev = state_snap.get("graph_rev")
                            if refreshed_graph_rev is None:
                                raise HostError(
                                    "graph revision conflict: "
                                    "refreshed state has no graph_rev"
                                )
                            base_graph_rev = int(refreshed_graph_rev)
                            return call_graph_patch()

                        def finish_conflict_retry():
                            try:
                                retried = retry_after_conflict()
                            except Exception as exc:  # noqa: BLE001
                                error = (
                                    "graph_patch failed: "
                                    f"{type(exc).__name__}: {exc}"
                                )
                                self._publish_live_sync(project.name, {
                                    "state": "degraded",
                                    "pending_rev": int(getattr(project, "_rev", 0) or 0),
                                    "synced_rev": self.live_sync_status(project.name).get("synced_rev", 0),
                                    "error": error,
                                })
                                raise LiveSyncError(error) from exc

                            if not isinstance(retried, dict):
                                retried = {}
                            if retried.get("requires_full_rebuild"):
                                error = "graph_patch requested requires_full_rebuild"
                            elif retried.get("ok") is False:
                                error = str(
                                    retried.get("error") or "graph_patch rejected"
                                )
                            else:
                                return retried
                            self._publish_live_sync(project.name, {
                                "state": "degraded",
                                "pending_rev": int(getattr(project, "_rev", 0) or 0),
                                "synced_rev": self.live_sync_status(project.name).get("synced_rev", 0),
                                "error": error,
                            })
                            raise LiveSyncError(error)

                        try:
                            patch_result = call_graph_patch()
                        except Exception as exc:  # noqa: BLE001
                            patch_error = exc
                            if self._is_graph_revision_conflict(exc):
                                patch_result = finish_conflict_retry()
                                patch_error = None
                            elif not self._graph_patch_unsupported(exc):
                                self._publish_live_sync(project.name, {
                                    "state": "degraded",
                                    "pending_rev": int(getattr(project, "_rev", 0) or 0),
                                    "synced_rev": self.live_sync_status(project.name).get("synced_rev", 0),
                                    "error": f"graph_patch failed: {type(exc).__name__}: {exc}",
                                })
                                raise LiveSyncError(
                                    f"graph_patch failed: {type(exc).__name__}: {exc}"
                                ) from exc
                        else:
                            if not isinstance(patch_result, dict):
                                patch_result = {}
                            if patch_result.get("requires_full_rebuild"):
                                patch_error = HostError(
                                    "graph_patch requested requires_full_rebuild"
                                )
                            elif patch_result.get("ok") is False:
                                error = str(patch_result.get("error") or "graph_patch rejected")
                                if self._is_graph_revision_conflict(error):
                                    patch_result = finish_conflict_retry()
                                else:
                                    self._publish_live_sync(project.name, {
                                        "state": "degraded",
                                        "pending_rev": int(getattr(project, "_rev", 0) or 0),
                                        "synced_rev": self.live_sync_status(project.name).get("synced_rev", 0),
                                        "error": error,
                                    })
                                    raise LiveSyncError(error)

                    # A committed graph must not be patched again from the old
                    # manifest if a later hot update, bridge sync or save fails.
                    if patch_error is None:
                        existing_client.graph_uncertain = True
                    self._assert_live_project_current(project.name)

                record_phase("patch_ms", patch_started)
                if requires_rebuild or patch_error is not None:
                    if not requires_rebuild and not self._graph_patch_unsupported(patch_error):
                        raise LiveSyncError(str(patch_error))
                    saved_states = self._save_editor_states_for_rebuild(existing_client)
                    sidecar_started = time.perf_counter()
                    self._last_loaded_graph = None
                    self._operation_phase("rebuilding_live_graph")
                    try:
                        new_client, new_manifest, used_type = self._start_sidecar(
                            project,
                            tracks=tracks,
                            buses=buses,
                            master_effects=master_effects,
                            selected=selected,
                        )
                    except Exception as exc:  # noqa: BLE001 — old live graph must survive
                        self._last_loaded_graph = None
                        error = (
                            "live staged rebuild failed; old sidecar kept: "
                            f"{type(exc).__name__}: {exc}"
                        )
                        self._last_error = error
                        self._publish_live_sync(project.name, {
                            "state": "degraded",
                            "pending_rev": int(getattr(project, "_rev", 0) or 0),
                            "synced_rev": self.live_sync_status(project.name).get("synced_rev", 0),
                            "error": error,
                        })
                        raise LiveSyncError(error) from exc

                    loaded_graph = self._last_loaded_graph
                    self._last_loaded_graph = None
                    record_phase("sidecar_ms", sidecar_started)
                    old_manifest = existing_manifest
                    old_project = self._project
                    if not self._commit_client_if_current(
                        project,
                        new_client,
                        new_manifest,
                        used_type,
                        tracks,
                        buses,
                        master_effects,
                        selected,
                        invalidate_seq=start_invalidate_seq,
                        loaded_graph=loaded_graph,
                    ):
                        try:
                            new_client.stop()
                        except Exception:  # noqa: BLE001 -- stale staged sidecar cleanup
                            pass
                        self._forget_pending_cold_client(new_client)
                        new_manifest.unlink(missing_ok=True)
                        self._last_loaded_graph = None
                        raise LiveRequestSuperseded(
                            "工程切换或停播已取消旧的实时加载请求"
                        )
                    try:
                        existing_client.transport("stop")
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        existing_client.stop()
                    except Exception:  # noqa: BLE001
                        pass
                    if old_project is not None and getattr(old_project, "_live_client", None) is existing_client:
                        old_project._live_client = None
                        old_project._live_sync_callback = None
                    if old_manifest is not None:
                        old_manifest.unlink(missing_ok=True)
                    reason = type(patch_error).__name__ if patch_error else "Device change"
                    if uncertain:
                        reason = "Unconfirmed graph patch"
                    self._last_error = (
                        f"{reason}: "
                        "staged full rebuild completed; saved open editor states="
                        f"{sum(1 for item in saved_states if item.get('ok'))}"
                    )
                    self._publish_live_sync(project.name, {
                        "state": "degraded",
                        "pending_rev": int(getattr(project, "_rev", 0) or 0),
                        "synced_rev": int(getattr(project, "_rev", 0) or 0),
                        "error": self._last_error,
                    })
                    return new_client

                hot_started = time.perf_counter()
                try:
                    self._apply_manifest_hot_updates(
                        existing_client,
                        previous_tracks,
                        tracks,
                        previous_master_effects,
                        master_effects,
                        previous_state_signatures,
                        current_state_signatures,
                        previous_buses,
                        buses,
                    )
                except Exception as exc:  # noqa: BLE001
                    self._publish_live_sync(project.name, {
                        "state": "degraded",
                        "pending_rev": int(getattr(project, "_rev", 0) or 0),
                        "synced_rev": self.live_sync_status(project.name).get("synced_rev", 0),
                        "error": f"live hot-update failed: {type(exc).__name__}: {exc}",
                    })
                    raise LiveSyncError(
                        f"live hot-update failed: {type(exc).__name__}: {exc}"
                    ) from exc
                record_phase("hot_ms", hot_started)

                structural_graph_ops = any(
                    str(op.get("op") or "")
                    in {
                        "add_track",
                        "remove_track",
                        "move_tracks",
                        "add_bus",
                        "remove_bus",
                    }
                    for op in ops
                )
                bridge = getattr(project, "_live_bridge", None)
                bridge_attached = (
                    bridge is not None
                    and getattr(bridge, "client", None) is existing_client
                )
                reattached = False
                if (
                    not bridge_attached
                    and getattr(project, "_live_client", None) is not existing_client
                ):
                    self._attach_project_live(
                        project,
                        existing_client,
                        selected,
                        seed_baseline=False,
                    )
                    reattached = True
                elif getattr(project, "_live_client", None) is existing_client:
                    project._live_sync_callback = self.sync_live_state
                bridge = getattr(project, "_live_bridge", None)
                if bridge is not None and getattr(bridge, "client", None) is existing_client:
                    bridge_started = time.perf_counter()
                    self._sync_bridge(
                        project,
                        existing_client,
                        selected,
                        force_full=structural_graph_ops or reattached,
                    )
                    record_phase("bridge_ms", bridge_started)
                if existing_manifest is not None:
                    self._write_manifest_atomic(
                        existing_manifest,
                        self._manifest_document(tracks, master_effects, buses),
                    )
                with self._session_lock:
                    self._project = project
                    self._manifest_tracks = tracks
                    self._manifest_buses = buses
                    self._manifest_master_effects = master_effects
                    self._manifest_state_signatures = current_state_signatures
                    self._selected = selected
                    self._project_structure_signature = self._score_structure_signature(project)
                    if ops:
                        existing_client.graph_uncertain = False
                self._prune_assets(project, tracks)
                return existing_client

            if existing_client is not None:
                self._shutdown_client()

            with self._session_lock:
                cold_invalidate_seq = self._invalidate_seq
            manifest_started = time.perf_counter()
            tracks, selected = self._manifest_for(project)
            record_phase("manifest_ms", manifest_started)
            with self._session_lock:
                buses = list(self._manifest_buses)
                master_effects = list(self._manifest_master_effects)
            self._prune_assets(project, tracks)
            sidecar_started = time.perf_counter()
            self._last_loaded_graph = None
            self._operation_phase("loading_plugin_graph")
            try:
                client, manifest, used_type = self._start_sidecar(
                    project,
                    tracks=tracks,
                    buses=buses,
                    master_effects=master_effects,
                    selected=selected,
                )
            finally:
                loaded_graph = self._last_loaded_graph
                self._last_loaded_graph = None
            record_phase("sidecar_ms", sidecar_started)
            if not self._commit_client_if_current(
                project,
                client,
                manifest,
                used_type,
                tracks,
                buses,
                master_effects,
                selected,
                invalidate_seq=cold_invalidate_seq,
                loaded_graph=loaded_graph,
            ):
                try:
                    client.stop()
                except Exception:  # noqa: BLE001 -- stale sidecar is best-effort cleanup
                    pass
                self._forget_pending_cold_client(client)
                manifest.unlink(missing_ok=True)
                raise LiveRequestSuperseded(
                    "工程切换或停播已取消旧的实时加载请求"
                )
            self._assert_live_request_current()
            self._start_progressive_warmup(project, client)
            return client

    def _sync_progressive_batch(
        self, project: Any, indices: list[int], revision: int,
    ) -> None:
        """Promote sources under the lifecycle lock, expose readiness only after sync."""
        with self._session_lock:
            generation = self._warmup_gen
            previous = (self._identity_by_project.get(project.name) or {}).get("tracks") or []
            aligned = self._align_track_identities(list(previous), list(project.score.tracks))
            batch = tuple(i for i in indices if i in self._progressive_pending_tracks)
            if not batch:
                return
            uids = {str((aligned[i] or {}).get("uid") or "") for i in batch if 0 <= i < len(aligned)}
            added = uids - self._woken_track_uids - {""}
            self._warmup_inflight = batch
            self._woken_track_uids.update(added)
            for i in batch:
                self._progressive_pending_tracks.remove(i)
                self._dormant_score_tracks.discard(i)
            self._project_structure_signature = None
        try:
            self._sync_project_now(project, revision)
        except Exception:
            with self._session_lock:
                if generation == self._warmup_gen:
                    self._woken_track_uids.difference_update(added)
                    self._progressive_pending_tracks = list(dict.fromkeys(
                        (*batch, *self._progressive_pending_tracks)
                    ))
                    self._dormant_score_tracks.update(batch)
                    self._project_structure_signature = None
                    self._warmup_retry = True
            raise
        finally:
            with self._session_lock:
                if generation == self._warmup_gen:
                    self._warmup_inflight = ()

    def _start_progressive_warmup(self, project: Any, client: HostClient) -> None:
        """Warm deferred unmuted heavy tracks in the background via graph_patch."""

        with self._session_lock:
            if not self._progressive_pending_tracks or self._client is not client:
                return
            self._warmup_gen += 1
            gen = self._warmup_gen
            self._warmup_retry = False
        project_name = str(getattr(project, "name", "") or "")

        def current() -> bool:
            return (self._warmup_gen == gen and self._client is client
                    and self._project is project)

        def _worker() -> None:
            while True:
                # Choose the batch after taking ownership. A play, editor or
                # export may already have promoted it while we were waiting.
                with self._lifecycle_lock:
                    with self._session_lock:
                        if not current():
                            return
                        batch = self._progressive_pending_tracks[:self._progressive_batch_size()]
                        revision = int(getattr(project, "_rev", 0) or 0)
                        synced = self._synced_rev
                        self._warmup_current_track = ""
                        if batch:
                            idx = batch[0]
                            tracks = project.score.tracks
                            name = getattr(tracks[idx], "name", "") if 0 <= idx < len(tracks) else ""
                            self._warmup_current_track = str(name or f"track {idx + 1}")
                    if batch:
                        if project_name:
                            self._publish_live_sync(project_name, {
                                "state": "syncing", "pending_rev": max(synced, revision),
                                "synced_rev": synced, "error": None,
                            })
                        try:
                            self._sync_progressive_batch(project, batch, revision)
                        except Exception as exc:  # noqa: BLE001 -- preserve retry queue
                            with self._session_lock:
                                if not current():
                                    return
                                self._warmup_current_track = ""
                            if project_name:
                                self._publish_live_sync(project_name, {
                                    "state": "degraded", "pending_rev": revision,
                                    "synced_rev": self._synced_rev,
                                    "error": f"{type(exc).__name__}: {exc}",
                                })
                            return
                    with self._session_lock:
                        if not current():
                            return
                        done = not self._progressive_pending_tracks
                        self._warmup_current_track = ""
                    if done:
                        if project_name:
                            self._publish_live_sync(project_name, {
                                "state": "ready", "pending_rev": 0,
                                "synced_rev": max(self._synced_rev, revision), "error": None,
                            })
                        return
                time.sleep(0.02)

        threading.Thread(
            target=_worker,
            name="tsov-live-progressive-warmup",
            daemon=True,
        ).start()

    def _commit_client(
        self,
        project,
        client: HostClient,
        manifest: Path,
        used_type: str,
        tracks: list[dict[str, Any]],
        buses: list[dict[str, Any]],
        master_effects: list[dict[str, Any]],
        selected: list[int],
        *,
        invalidate_seq: int | None = None,
        loaded_graph: dict[str, Any] | None = None,
    ) -> None:
        self._device_type = used_type
        if len(self._device_types()) > 1 and used_type != self._device_types()[0]:
            self._last_error = f"独占设备不可用，已回退 {used_type}（共享模式）"
        self._attach_project_live(
            project,
            client,
            selected,
            seed_baseline=True,
            loaded_graph=loaded_graph,
        )
        current_state_signatures = self._state_signatures(
            tracks,
            master_effects,
            buses,
        )
        with self._session_lock:
            self._client = client
            self._project = project
            self._project_name = project.name
            self._manifest = manifest
            self._manifest_tracks = tracks
            self._manifest_buses = buses
            self._manifest_master_effects = master_effects
            self._manifest_state_signatures = current_state_signatures
            self._selected = selected
            self._project_structure_signature = self._score_structure_signature(project)
            self._client_invalidate_seq = int(
                self._invalidate_seq if invalidate_seq is None else invalidate_seq
            )

    def _shutdown_client(self, *, send_stop: bool = True) -> None:
        with self._lifecycle_lock:
            if self._release_timer is not None:
                self._release_timer.cancel()
                self._release_timer = None
            self._cancel_idle_shutdown()
            with self._session_lock:
                old = self._client
                old_project = self._project
                old_manifest = self._manifest
                old_name = self._project_name
                self._client = None
                self._project = None
                self._project_name = ""
                self._manifest = None
                self._manifest_tracks = []
                self._manifest_buses = []
                self._manifest_master_effects = []
                self._manifest_state_signatures = {}
                self._selected = []
                self._project_structure_signature = None
                self._client_invalidate_seq = 0
                self._pending_block_size = None
                self._pending_device_mode = None
                self._woken_track_uids.clear()
                self._dormant_score_tracks.clear()
                self._progressive_pending_tracks.clear()
                self._progressive_total_active = 0
                self._warmup_inflight = ()
                self._warmup_retry = False
                self._warmup_current_track = ""
                self._warmup_gen += 1
                self._live_sync_status = {
                    "state": "idle",
                    "pending_rev": 0,
                    "synced_rev": 0,
                    "error": None,
                }
                self._pending_rev = 0
                self._synced_rev = 0
                if old_name:
                    self._sync_status_by_project[old_name] = dict(self._live_sync_status)
                    worker = self._worker_for(old_name, create=False)
                    if worker is not None and worker.cancel_if_idle():
                        with self._workers_lock:
                            if self._workers.get(old_name) is worker:
                                self._workers.pop(old_name, None)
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
            if old_manifest is not None:
                old_manifest.unlink(missing_ok=True)

    def _cancel_idle_shutdown(self) -> None:
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _schedule_idle_shutdown(self, client: HostClient, gen: int) -> None:
        """停播后常驻 sidecar：保留内存，但空闲超时（默认 1800s / 30 分钟）自动回收。"""
        self._cancel_idle_shutdown()
        try:
            timeout = float(os.environ.get("TSOV_LIVE_IDLE_SHUTDOWN", "1800"))
        except ValueError:
            timeout = 1800.0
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
        with self._lifecycle_lock:
            with self._session_lock:
                current = self._client
                current_gen = self._play_gen
            if current is client and current_gen == gen:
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
            # 默认延迟 10s 释放设备（P86k）：短时间连续暂停/点播/调位置复用热驱动（~2ms），
            # 超过 10s 空闲后自动交还声卡；也支持顶栏「释放驱动」按钮或设 TSOV_LIVE_RELEASE_DELAY=0 立即释放。
            return max(0.0, float(os.environ.get("TSOV_LIVE_RELEASE_DELAY", "10")))
        except ValueError:
            return 10.0

    def _schedule_release(self) -> None:
        """停播/暂停后延迟释放设备（默认 10s 保热播手感；可通过 TSOV_LIVE_RELEASE_DELAY 调整）。"""
        if self._release_timer is not None:
            self._release_timer.cancel()
            self._release_timer = None
        delay = self._release_delay()
        if delay <= 0:
            with self._session_lock:
                client = self._client
            if client is not None and not self._has_open_editor(client):
                self._release_device()
            return
        timer = threading.Timer(delay, self._release_if_idle)
        timer.daemon = True
        self._release_timer = timer
        timer.start()

    def _release_if_idle(self) -> None:
        with self._lifecycle_lock:
            self._release_timer = None
            with self._session_lock:
                client = self._client
            if client is None or not self._stop.is_set():
                return
            if self._has_open_editor(client):
                return
            self._release_device()

    def _release_device(self) -> None:
        """停播：释放 WASAPI/ASIO 设备但保留 sidecar（下次 Play 只重开设备）。"""
        with self._session_lock:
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
        th.join(timeout=max(0.05, float(getattr(self, "_release_timeout", 2.0))))
        if th.is_alive():
            # 驱动释放超时时强制关闭 sidecar 交还声卡，避免独占锁死。
            self._last_error = "release_device timed out"
            self._shutdown_client(send_stop=False)
            return
        result = outcome.get("result")
        if not isinstance(result, dict) or not result.get("ok"):
            # 旧版 sidecar / IPC 已断 → 退回整进程关闭（下次播放重建）
            self._shutdown_client(send_stop=False)

    def release_device_now(self) -> dict[str, Any]:
        """P126：用户/agent 显式立即释放音频驱动（停播并交还声卡，保留 sidecar 与插件热态）。"""
        with self._session_lock:
            client = self._client
            project_name = self._project_name
            was_playing = not self._stop.is_set()
        if client is None:
            return {"ok": True, "released": False, "had_client": False}
        if was_playing:
            self.stop(project_name, release_now=True)
        if self._release_timer is not None:
            self._release_timer.cancel()
            self._release_timer = None
        # 用户显式请求立即交还声卡时，即便存在打开的插件窗也执行 release_device
        self._release_device()
        with self._session_lock:
            still_current = self._client is client
            play_gen = self._play_gen
        if still_current:
            self._schedule_idle_shutdown(client, play_gen)
        return {"ok": True, "released": True, "had_client": True}

    def acquire_device_now(self) -> dict[str, Any]:
        """切回页面时按需重新打开休眠中的实时宿主设备，保留闲置自动释放计时。"""
        with self._session_lock:
            client = self._client
            was_playing = not self._stop.is_set()
            play_gen = self._play_gen
        if client is None:
            return {"ok": True, "acquired": False, "had_client": False}
        if was_playing:
            return {
                "ok": True,
                "acquired": True,
                "had_client": True,
                "already_playing": True,
            }
        with self._lifecycle_lock:
            with self._session_lock:
                current = self._client
                if current is not client:
                    return {"ok": True, "acquired": False, "had_client": False}
                if not self._stop.is_set():
                    return {
                        "ok": True,
                        "acquired": True,
                        "had_client": True,
                        "already_playing": True,
                    }
            if self._release_timer is not None:
                self._release_timer.cancel()
                self._release_timer = None
            try:
                self._acquire_device(client)
            except Exception as exc:  # noqa: BLE001 -- advisory warmup on focus return
                self._last_error = f"{type(exc).__name__}: {exc}"
                return {
                    "ok": False,
                    "acquired": False,
                    "had_client": True,
                    "error": self._last_error,
                }
            if not self._has_open_editor(client):
                self._schedule_release()
            with self._session_lock:
                if self._client is client:
                    self._schedule_idle_shutdown(client, play_gen)
        return {"ok": True, "acquired": True, "had_client": True}

    def _live_metrics_from_state(
        self,
        state: dict[str, Any],
        *,
        block_size: int,
    ) -> dict[str, Any]:
        def number(key: str) -> float:
            try:
                value = float(state.get(key, 0.0) or 0.0)
            except (TypeError, ValueError):
                return 0.0
            return value if math.isfinite(value) else 0.0

        raw_tracks = state.get("overloadedTracks")
        overloaded: list[int] = []
        if isinstance(raw_tracks, list):
            for value in raw_tracks:
                if isinstance(value, bool):
                    continue
                if isinstance(value, float) and not value.is_integer():
                    continue
                try:
                    index = int(value)
                except (TypeError, ValueError):
                    continue
                if index >= 0 and index not in overloaded:
                    overloaded.append(index)
        if overloaded:
            # Native slots omit e.g. empty audio tracks. Rank in engine space,
            # then return project indices for both the status API and SSE.
            tracks = state.get("tracks")
            if isinstance(tracks, list):
                def cost(index: int) -> float:
                    if index >= len(tracks) or not isinstance(tracks[index], dict):
                        return 0.0
                    value = tracks[index].get("lastRenderUs")
                    return value if isinstance(value, (float, int)) and math.isfinite(value) else 0.0

                overloaded.sort(key=cost, reverse=True)
            with self._session_lock:
                if self._selected:
                    overloaded = [self._selected[i] for i in overloaded if i < len(self._selected)]
        actual_block = _validated_live_block_size(
            state.get("blockSize", state.get("block_size"))
        )
        return {
            "render_load": number("renderLoad"),
            "peak_render_load": number("peakRenderLoad"),
            "overloaded_tracks": overloaded,
            "budget_us": number("budgetUs"),
            "block_size": actual_block or int(block_size),
        }

    @staticmethod
    def _score_contains_vst2(score: Any) -> bool:
        """Return True when an instrument/effect uses the unsupported VST2 graph path."""

        if not hasattr(score, "tracks"):
            return False

        def is_vst2(value: object) -> bool:
            text = str(value or "").strip().lower()
            return text == "vst2" or text.startswith("vst2:")

        def effects_contain_vst2(effects: object) -> bool:
            if not isinstance(effects, list):
                return False
            return any(is_vst2(getattr(effect, "type", "")) for effect in effects)

        for track in list(getattr(score, "tracks", None) or []):
            instrument = getattr(track, "instrument", None)
            if instrument is None:
                continue
            if is_vst2(getattr(instrument, "program", "")):
                return True
            if effects_contain_vst2(getattr(instrument, "effects", None)):
                return True
        for bus in list(getattr(score, "buses", None) or []):
            if effects_contain_vst2(getattr(bus, "effects", None)):
                return True
        master = getattr(score, "master", None)
        return bool(
            master is not None
            and effects_contain_vst2(getattr(master, "effects", None))
        )

    def status(self, project: Any | None = None) -> dict[str, Any]:
        """Expose live-host health, load metrics and graph compatibility."""

        requested_name = (
            str(getattr(project, "name", "") or "") if project is not None else ""
        )
        with self._session_lock:
            client = self._client
            current_name = self._project_name
            configured_block = int(self._block_size)
            configured_mode = str(self._device_mode)
            warming = bool(self._warmup_inflight)
            dormant_tracks = sorted(self._dormant_score_tracks.union(self._warmup_inflight))
            stopped = self._stop.is_set()
        operation = self._live_operation_snapshot(requested_name or current_name)
        state: dict[str, Any] = {}
        operation_busy = (
            operation.get("state") in {"loading", "failed", "cancelled"}
            and (
                not requested_name
                or str(operation.get("project") or "") in {requested_name, current_name}
            )
        )
        requested_client_matches = not requested_name or requested_name == current_name
        if client is not None and requested_client_matches and not operation_busy and not warming:
            try:
                snapshot = client.state()
                if isinstance(snapshot, dict):
                    state = snapshot
            except Exception:  # noqa: BLE001 -- status must remain observable when IPC is stale
                state = {}
        metrics = self._live_metrics_from_state(
            state,
            block_size=configured_block,
        )
        try:
            sample_rate = int(
                round(
                    float(
                        state.get(
                            "sampleRate",
                            getattr(client, "info", {}).get("sampleRate", 44100.0),
                        )
                        or 44100.0
                    )
                )
            )
        except (AttributeError, TypeError, ValueError):
            sample_rate = 44100
        running = client is not None
        playing = (
            bool(state.get("playing"))
            if "playing" in state
            else bool(running and not stopped)
        )
        graph_compatible = True
        incompatible_reason: str | None = None
        project_name = getattr(project, "name", None) if project is not None else None
        if (
            running
            and project is not None
            and current_name
            and str(project_name or "") == current_name
            and self._score_contains_vst2(getattr(project, "score", None))
        ):
            graph_compatible = False
            incompatible_reason = "contains vst2 plugin"
        device_types = self._device_types()
        active_device_type = str(
            getattr(client, "device_type", "") or self._device_type or device_types[0]
        )
        # An explicit empty device is a release. A busy IPC channel is unknown.
        info = getattr(client, "info", None) or {}
        device_name = str(state.get("deviceName", info.get("deviceName")) or "")
        device_open = bool(device_name) if "deviceName" in state else None
        counter = state.get("xruns")
        xruns = counter if device_open and type(counter) is int and counter >= 0 else None
        warmup = self._warmup_snapshot()
        return {
            "running": running,
            "project": current_name or None,
            "playing": playing,
            "block_size": metrics["block_size"],
            "sample_rate": sample_rate,
            "device_mode": configured_mode,
            "device_type": active_device_type,
            "device_name": device_name,
            "device_open": device_open,
            "xruns": xruns,
            "plugin_load": operation,
            "loading": operation.get("state") == "loading",
            "dormant_tracks": dormant_tracks,
            "warmup": warmup,
            "warmup_active": warmup["active"],
            "warmup_ready": warmup["ready"],
            "warmup_total": warmup["total"],
            "warmup_current_track": warmup["current_track"],
            "render_load": metrics["render_load"],
            "peak_render_load": metrics["peak_render_load"],
            "overloaded_tracks": metrics["overloaded_tracks"],
            "budget_us": metrics["budget_us"],
            "graph_compatible": graph_compatible,
            "graph_incompatible_reason": incompatible_reason,
        }

    def _restart_idle_sidecar(self, project: Any, client: HostClient) -> None:
        """Restart an idle sidecar with current block_size / device_types, preserving state."""

        with self._lifecycle_lock:
            with self._session_lock:
                if self._client is not client:
                    raise RuntimeError("live sidecar changed before sidecar restart")
                if not self._stop.is_set():
                    raise RuntimeError("cannot restart the live sidecar while playing")
                block_size = int(self._block_size)
                selected = list(self._selected)
                loop = self._loop
                metronome = self._metronome_enabled
            previous: dict[str, Any] = {}
            try:
                snapshot = client.state()
                if isinstance(snapshot, dict):
                    previous = snapshot
            except Exception:  # noqa: BLE001 -- restart remains best-effort
                previous = {}
            playhead = int(previous.get("playhead", 0) or 0)
            self._save_editor_states_for_rebuild(client)
            close_editors = getattr(client, "close_editor", None)
            if callable(close_editors):
                try:
                    close_editors(all=True)
                except Exception:  # noqa: BLE001
                    pass
            client.block_size = block_size
            device_candidates = self._device_types()
            last_exc: Exception | None = None
            used_type = str(getattr(client, "device_type", "") or device_candidates[0])
            restarted_ok = False
            for candidate_type in device_candidates:
                client.device_type = candidate_type
                try:
                    client.restart()
                    used_type = candidate_type
                    restarted_ok = True
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
            if not restarted_ok:
                raise last_exc or RuntimeError("live sidecar restart failed")
            self._device_type = used_type
            graph = score_to_graph(
                project.score,
                sample_rate=float(client.info.get("sampleRate", 44100.0)),
            )
            graph["tracks"] = [graph["tracks"][index] for index in selected]
            client.load_graph(graph, revision=0)
            if loop is not None:
                sample_rate = float(client.info.get("sampleRate", 44100.0))
                client.transport(
                    "loop",
                    start=int(round(loop[0] * sample_rate)),
                    end=int(round(loop[1] * sample_rate)),
                )
            client.transport("seek", position=max(0, playhead))
            client.set_metronome(
                metronome,
                tempo=float(project.score.tempo),
                time_signature=str(project.score.time_signature),
            )
            self._attach_project_live(
                project,
                client,
                selected,
                seed_baseline=True,
                loaded_graph=graph,
            )

    def _restart_for_block_size(self, project: Any, client: HostClient) -> None:
        """Backward-compatible wrapper for restarting an idle sidecar."""

        self._restart_idle_sidecar(project, client)

    def _apply_pending_block_size_now(self) -> None:
        """Apply playback-deferred block-size / device-mode restarts once idle."""

        with self._session_lock:
            if self._block_restart_inflight:
                return
            pending_block = self._pending_block_size
            pending_mode = self._pending_device_mode
            if (
                (pending_block is None and pending_mode is None)
                or self._client is None
                or not self._stop.is_set()
            ):
                return
            self._block_restart_inflight = True
        try:
            with self._session_lock:
                project = self._project
                if project is None or not self._stop.is_set():
                    return
            self._ensure_latest_live_sync(project)
            with self._lifecycle_lock:
                with self._session_lock:
                    client = self._client
                    project = self._project
                    pending_block = self._pending_block_size
                    pending_mode = self._pending_device_mode
                    if (
                        (pending_block is None and pending_mode is None)
                        or client is None
                        or project is None
                        or not self._stop.is_set()
                    ):
                        return
                needs_block_restart = (
                    pending_block is not None
                    and _validated_live_block_size(getattr(client, "block_size", None)) != pending_block
                )
                desired_type = self._device_types()[0]
                needs_mode_restart = (
                    pending_mode is not None
                    and str(getattr(client, "device_type", "") or "") != desired_type
                )
                if needs_block_restart or needs_mode_restart:
                    self._restart_idle_sidecar(project, client)
                with self._session_lock:
                    self._pending_block_size = None
                    self._pending_device_mode = None
                if not self._has_open_editor(client):
                    self._schedule_release()
        except Exception as exc:  # noqa: BLE001 -- keep pending and retry on next idle point
            self._last_error = f"{type(exc).__name__}: {exc}"
        finally:
            with self._session_lock:
                self._block_restart_inflight = False

    def _schedule_pending_block_size_restart(self) -> None:
        with self._session_lock:
            if (
                (self._pending_block_size is None and self._pending_device_mode is None)
                or self._block_restart_inflight
                or not self._stop.is_set()
            ):
                return
        threading.Thread(
            target=self._apply_pending_block_size_now,
            name="tsov-live-block-size-restart",
            daemon=True,
        ).start()

    def set_block_size(self, block_size: int) -> dict[str, Any]:
        """Persist the live block size and apply it now when the host is idle."""

        size = _validated_live_block_size(block_size)
        if size is None:
            raise ValueError("block_size must be one of 132, 256, 512")
        set_global_settings({"live_block_size": size})
        with self._session_lock:
            self._block_size = size
            initial_client = self._client
            project = self._project
            playing = initial_client is not None and not self._stop.is_set()
        if initial_client is None:
            with self._session_lock:
                self._pending_block_size = None
            return {"ok": True, "block_size": size, "restarted": False}
        if playing:
            with self._session_lock:
                self._pending_block_size = size
            return {
                "ok": True,
                "block_size": size,
                "restarted": False,
                "pending_restart": True,
            }
        if project is None:
            return {"ok": True, "block_size": size, "restarted": False}
        try:
            self._ensure_latest_live_sync(project)
        except Exception as exc:  # noqa: BLE001 -- setting remains persisted for next start
            self._last_error = f"{type(exc).__name__}: {exc}"
            with self._session_lock:
                self._pending_block_size = size
            return {
                "ok": False,
                "block_size": size,
                "restarted": False,
                "error": self._last_error,
            }
        with self._session_lock:
            client = self._client
            project = self._project
            stopped = self._stop.is_set()
        if client is None or project is None:
            with self._session_lock:
                self._pending_block_size = None
            return {"ok": True, "block_size": size, "restarted": False}
        if not stopped:
            with self._session_lock:
                self._pending_block_size = size
            return {
                "ok": True,
                "block_size": size,
                "restarted": False,
                "pending_restart": True,
            }
        replaced_by_sync = client is not initial_client
        if _validated_live_block_size(getattr(client, "block_size", None)) == size:
            with self._session_lock:
                self._pending_block_size = None
            return {
                "ok": True,
                "block_size": size,
                "restarted": replaced_by_sync,
            }
        with self._session_lock:
            self._pending_block_size = size
        try:
            self._restart_for_block_size(project, client)
        except RuntimeError as exc:
            if str(exc) == "cannot restart the live sidecar while playing":
                return {
                    "ok": True,
                    "block_size": size,
                    "restarted": False,
                    "pending_restart": True,
                }
            self._last_error = f"{type(exc).__name__}: {exc}"
            return {
                "ok": False,
                "block_size": size,
                "restarted": False,
                "error": self._last_error,
            }
        except Exception as exc:  # noqa: BLE001 -- keep the persisted setting visible
            self._last_error = f"{type(exc).__name__}: {exc}"
            try:
                with self._lifecycle_lock:
                    self._shutdown_client(send_stop=False)
                    self._ensure_client(project)
            except Exception as recovery_exc:  # noqa: BLE001
                self._last_error = (
                    f"{type(exc).__name__}: {exc}; "
                    f"recovery failed: {type(recovery_exc).__name__}: {recovery_exc}"
                )
            else:
                with self._session_lock:
                    self._pending_block_size = None
                return {"ok": True, "block_size": size, "restarted": True}
            return {
                "ok": False,
                "block_size": size,
                "restarted": False,
                "error": self._last_error,
            }
        with self._session_lock:
            self._pending_block_size = None
        return {"ok": True, "block_size": size, "restarted": True}

    def set_device_mode(self, mode: str) -> dict[str, Any]:
        """Persist the live audio output mode ('shared' or 'exclusive') and apply when idle."""

        normalized = _validated_live_device_mode(mode)
        if normalized is None:
            raise ValueError("mode must be 'shared' or 'exclusive'")
        set_global_settings({"live_device_mode": normalized})
        with self._session_lock:
            self._device_mode = normalized
            initial_client = self._client
            project = self._project
            playing = initial_client is not None and not self._stop.is_set()
        preferred_type = self._device_types()[0]
        if initial_client is None:
            with self._session_lock:
                self._pending_device_mode = None
            return {
                "ok": True,
                "device_mode": normalized,
                "device_type": preferred_type,
                "restarted": False,
            }
        if playing:
            with self._session_lock:
                self._pending_device_mode = normalized
            return {
                "ok": True,
                "device_mode": normalized,
                "device_type": str(getattr(initial_client, "device_type", "") or preferred_type),
                "restarted": False,
                "pending_restart": True,
            }
        if project is None:
            return {
                "ok": True,
                "device_mode": normalized,
                "device_type": preferred_type,
                "restarted": False,
            }
        try:
            self._ensure_latest_live_sync(project)
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            with self._session_lock:
                self._pending_device_mode = normalized
            return {
                "ok": False,
                "device_mode": normalized,
                "device_type": preferred_type,
                "restarted": False,
                "error": self._last_error,
            }
        with self._session_lock:
            client = self._client
            project = self._project
            stopped = self._stop.is_set()
        if client is None or project is None:
            with self._session_lock:
                self._pending_device_mode = None
            return {
                "ok": True,
                "device_mode": normalized,
                "device_type": preferred_type,
                "restarted": False,
            }
        if not stopped:
            with self._session_lock:
                self._pending_device_mode = normalized
            return {
                "ok": True,
                "device_mode": normalized,
                "device_type": str(getattr(client, "device_type", "") or preferred_type),
                "restarted": False,
                "pending_restart": True,
            }
        replaced_by_sync = client is not initial_client
        current_type = str(getattr(client, "device_type", "") or "")
        if current_type == preferred_type:
            with self._session_lock:
                self._pending_device_mode = None
            return {
                "ok": True,
                "device_mode": normalized,
                "device_type": current_type or preferred_type,
                "restarted": replaced_by_sync,
            }
        with self._session_lock:
            self._pending_device_mode = normalized
        try:
            self._restart_idle_sidecar(project, client)
        except RuntimeError as exc:
            if str(exc) == "cannot restart the live sidecar while playing":
                return {
                    "ok": True,
                    "device_mode": normalized,
                    "device_type": str(getattr(client, "device_type", "") or preferred_type),
                    "restarted": False,
                    "pending_restart": True,
                }
            self._last_error = f"{type(exc).__name__}: {exc}"
            return {
                "ok": False,
                "device_mode": normalized,
                "device_type": preferred_type,
                "restarted": False,
                "error": self._last_error,
            }
        except Exception as exc:  # noqa: BLE001
            self._last_error = f"{type(exc).__name__}: {exc}"
            try:
                with self._lifecycle_lock:
                    self._shutdown_client(send_stop=False)
                    self._ensure_client(project)
            except Exception as recovery_exc:  # noqa: BLE001
                self._last_error = (
                    f"{type(exc).__name__}: {exc}; "
                    f"recovery failed: {type(recovery_exc).__name__}: {recovery_exc}"
                )
            else:
                with self._session_lock:
                    self._pending_device_mode = None
                    active_type = str(self._device_type or preferred_type)
                return {
                    "ok": True,
                    "device_mode": normalized,
                    "device_type": active_type,
                    "restarted": True,
                }
            return {
                "ok": False,
                "device_mode": normalized,
                "device_type": preferred_type,
                "restarted": False,
                "error": self._last_error,
            }
        with self._session_lock:
            self._pending_device_mode = None
            active_type = str(self._device_type or preferred_type)
        if not self._has_open_editor(client):
            self._schedule_release()
        return {
            "ok": True,
            "device_mode": normalized,
            "device_type": active_type,
            "restarted": True,
        }

    def selected_tracks_for(self, project_name: str) -> list[int]:
        """Return engine->score track index mapping for the currently bound project."""
        with self._session_lock:
            if self._project_name != project_name:
                return []
            return list(self._selected)

    def bounce_offline(
        self,
        project: Any,
        *,
        out_wav: str,
        stems_dir: str | None = None,
        start: float = 0.0,
        duration: float | None = None,
        bit_depth: int = 16,
        tracks: list[int] | None = None,
    ) -> dict[str, Any]:
        """Use the mounted graph unless a fast freeze requires a private continuous graph."""

        if duration is not None:
            duration = float(duration)
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError("duration must be greater than zero")
        start = float(start)
        if not math.isfinite(start):
            raise ValueError("start must be finite")
        if has_fast_freeze(project.score):
            with project._lock:
                snapshot = copy.copy(project)
                snapshot.score = copy.deepcopy(project.score)
            private = _ContinuousBounce(self.bus)
            with self._session_lock:
                private._identity_by_project[project.name] = copy.deepcopy(
                    self._identity_state_for(project.name))
            try:
                result = private.render(
                    snapshot, out_wav, stems_dir, max(0.0, start), duration, bit_depth, tracks,
                    self._block_size,
                )
                result["render_revision"] = snapshot._rev
                return result
            except (OSError, sf.LibsndfileError) as exc:
                raise HostError(f"连续整轨渲染失败：{exc}") from exc
        self._ensure_latest_live_sync(project)
        with self._lifecycle_lock:
            # P134: 冷启动时须先拉起 sidecar（可能入队 progressive_pending_tracks），
            # 再同步唤醒全部未决休眠轨，否则首轮 offline_bounce 会把未唤醒轨渲成静音。
            client = self._ensure_client(project)
            # A staged recovery can replace the original client during wakeup.
            client = self._wake_all_progressive_tracks(project) or client
        if duration is None:
            duration = max(0.001, float(score_duration(project.score, project.root)))
        try:
            return client.offline_bounce(
                str(out_wav),
                stems_dir=str(stems_dir) if stems_dir is not None else None,
                start=max(0.0, start),
                duration=duration,
                bit_depth=int(bit_depth),
                tracks=list(tracks) if tracks is not None else None,
            )
        finally:
            # P126 / P125：离线 bounce 完成后，若处于非播放态且无打开编辑器，立即释放音频驱动，
            # 防止冷启 bounce 把独占声卡（如 GP-50）继续锁在后台。
            with self._session_lock:
                still_current = self._client is client
                stopped = self._stop.is_set()
                play_gen = self._play_gen
            if still_current and stopped:
                if self._release_timer is not None:
                    self._release_timer.cancel()
                    self._release_timer = None
                if not self._has_open_editor(client):
                    self._release_device()
                with self._session_lock:
                    if self._client is client:
                        self._schedule_idle_shutdown(client, play_gen)

    # ---------------- transport ----------------

    def set_metronome(
        self,
        project_name: str,
        enabled: bool,
        *,
        tempo: float | None = None,
        time_signature: str | None = None,
    ) -> dict:
        with self._session_lock:
            self._metronome_enabled = bool(enabled)
            client = self._client
            active_name = self._project_name
            enabled_now = self._metronome_enabled
        if client is not None and active_name == project_name:
            client.set_metronome(
                enabled_now,
                tempo=tempo,
                time_signature=time_signature,
            )
        return {"ok": True, "enabled": enabled_now}

    def play(
        self,
        project,
        *,
        start: float = 0.0,
        until: float | None = None,
        loop: tuple[float, float] | None = None,
        metronome: bool | None = None,
    ) -> dict:
        return self._run_live_operation(
            project,
            "play",
            lambda: self._play_impl(
                project,
                start=start,
                until=until,
                loop=loop,
                metronome=metronome,
            ),
        )

    def _play_impl(
        self,
        project,
        *,
        start: float = 0.0,
        until: float | None = None,
        loop: tuple[float, float] | None = None,
        metronome: bool | None = None,
    ) -> dict:
        play_started = time.perf_counter()
        sync_started = time.perf_counter()
        self._apply_pending_block_size_now()
        self._ensure_latest_live_sync(project)
        self._assert_live_request_current()
        sync_wait_ms = round((time.perf_counter() - sync_started) * 1000, 1)

        lock_wait_started = time.perf_counter()
        with self._lifecycle_lock:
            self._assert_live_request_current()
            lock_wait_ms = round(
                (time.perf_counter() - lock_wait_started) * 1000,
                1,
            )
            if metronome is not None:
                self._metronome_enabled = bool(metronome)
            with self._session_lock:
                had_client = self._client is not None and self._project_name == project.name
                self._play_gen += 1
            self._cancel_idle_shutdown()

            self._last_ensure_timing = {}
            ensure_started = time.perf_counter()
            client = self._ensure_client(project)
            self._assert_live_request_current()
            if self._warmup_retry:
                self._start_progressive_warmup(project, client)
            current_rev = int(getattr(project, "_rev", 0) or 0)
            with self._session_lock:
                synced_now = int(self._synced_rev)
                selected_now = list(self._selected)
            if current_rev > synced_now:
                self._sync_bridge(project, client, selected_now)
                with self._session_lock:
                    self._synced_rev = max(self._synced_rev, current_rev)
                    self._pending_rev = 0
            ensure_ms = round((time.perf_counter() - ensure_started) * 1000, 1)
            ensure_detail = dict(self._last_ensure_timing or {})

            acquire_started = time.perf_counter()
            acquire_retried = False
            acquire_retry_reason = ""
            self._operation_phase("acquiring_audio_device")
            try:
                self._acquire_device(client)
            except Exception as exc:  # noqa: BLE001
                # sidecar 活着但设备开不回来（被别的独占程序占了等）→ 换新进程重试一次
                acquire_retried = True
                acquire_retry_reason = (
                    f"{type(exc).__name__}: {exc}".replace("\n", " ")
                )
                self._shutdown_client()
                client = self._ensure_client(project)
                self._acquire_device(client)
            self._assert_live_request_current()
            acquire_ms = round((time.perf_counter() - acquire_started) * 1000, 1)

            transport_started = time.perf_counter()
            self._operation_phase("starting_playback")
            with self._transport_intent_lock:
                # Stop and play are ordered by this lock. Cancellation is
                # checked after entering it, so an old request cannot start
                # after a stop that already acquired the intent boundary.
                self._assert_live_request_current()
                self._loop = loop
                self._preview_end = until
                self._stop.clear()
                sample_rate = float(client.info.get("sampleRate", 44100.0))
                loop_start = int(round(loop[0] * sample_rate)) if loop else 0
                loop_end = int(round(loop[1] * sample_rate)) if loop else 0
                client.transport("loop", start=loop_start, end=loop_end)
                self._assert_live_request_current()
                position = max(0, int(round(float(start) * sample_rate)))
                client.transport("seek", position=position)
                client.set_metronome(
                    self._metronome_enabled,
                    tempo=float(project.score.tempo),
                    time_signature=str(project.score.time_signature),
                )
                self._assert_live_request_current()
                client.transport("play")
                # _release_if_idle takes the lifecycle lock too. Keep the
                # fallback armed until the playback handoff actually succeeds.
                if self._release_timer is not None:
                    self._release_timer.cancel()
                    self._release_timer = None
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._stream_playhead,
                    args=(client, project.name, sample_rate),
                    name="tsov-live-playhead",
                    daemon=True,
                )
                self._thread.start()
            transport_ms = round(
                (time.perf_counter() - transport_started) * 1000,
                1,
            )
            duration = score_duration(project.score, project.root)
            latency_samples = int(client.info.get("outputLatencySamples", 0) or 0)
            startup_timing = (
                dict(client.info.get("startup_timing"))
                if not had_client and isinstance(client.info.get("startup_timing"), dict)
                else None
            )
            startup_note = ""
            if startup_timing is not None:
                open_ms = float(startup_timing.get("open_ms", 0.0) or 0.0)
                top_tracks = sorted(
                    list(startup_timing.get("tracks") or []),
                    key=lambda item: float(item.get("ms", 0.0) or 0.0),
                    reverse=True,
                )[:3]
                top_txt = ",".join(
                    f"{item.get('name', '?')}:{float(item.get('ms', 0.0) or 0.0):.0f}ms"
                    for item in top_tracks
                )
                startup_note = f" startup(open={open_ms:.1f}ms,top=[{top_txt}])"
            # 诊断：起播耗时分解（冷/温 + ensure/acquire），排查「卡启动引擎」
            total_ms = round((time.perf_counter() - play_started) * 1000, 1)
            print(
                f"[live] play {project.name}: total={total_ms:.1f}ms "
                f"client={'warm' if had_client else 'cold'} "
                f"sync_wait={sync_wait_ms:.1f}ms lock_wait={lock_wait_ms:.1f}ms "
                f"ensure={ensure_ms:.1f}ms"
                f"(manifest={float(ensure_detail.get('manifest_ms', 0.0)):.1f},"
                f"sidecar={float(ensure_detail.get('sidecar_ms', 0.0)):.1f}) "
                f"acquire={acquire_ms:.1f}ms retried={acquire_retried} "
                f"acquire_retry_reason={acquire_retry_reason or 'none'} "
                f"transport={transport_ms:.1f}ms{startup_note}",
                flush=True,
            )
            timing_payload: dict[str, Any] = {
                "sync_wait_ms": sync_wait_ms,
                "lock_wait_ms": lock_wait_ms,
                "ensure_ms": ensure_ms,
                "acquire_ms": acquire_ms,
                "acquire_retried": acquire_retried,
                "transport_ms": transport_ms,
                "total_ms": total_ms,
                "ensure_detail": ensure_detail,
            }
            if startup_timing is not None:
                timing_payload["startup_timing"] = startup_timing
            payload = {
                "ok": True,
                "mode": "live",
                "duration": duration,
                "start": float(start),
                "loop": list(loop) if loop else None,
                "outputLatencySamples": latency_samples,
                "device_type": self._device_type,
                "device_fallback": bool(self._device_type and self._device_type != self._device_types()[0]),
                "timing_ms": timing_payload,
            }
            self.bus.publish(project.name, "playback_start", {
                "duration": duration, "start": float(start),
                "loop": list(loop) if loop else None, "mode": "live",
            })
            return payload

    def prewarm(self, project) -> dict:
        return self._run_live_operation(
            project,
            "prewarm",
            lambda: self._prewarm_impl(project),
        )

    def _prewarm_impl(self, project) -> dict:
        """P86j：预热——后台起 sidecar + 载入活图，随后立刻释放设备（不发声）。

        第一次 Play 的冷启动（起进程 + 开独占设备 + 装载 N 个 SF2 + 推图，实测 1–7s）
        挪到「打开工程」之后；用户点宿主时只剩 acquire_device（~0.1s）。
        """
        total_started = time.perf_counter()
        with self._session_lock:
            client_now = self._client
            current_name = self._project_name
            stopped = self._stop.is_set()
        if not stopped:
            return {"ok": False, "reason": "playing"}
        try:
            if client_now is not None and current_name == project.name:
                self._ensure_latest_live_sync(project)
                self._assert_live_request_current()
                return {"ok": True, "warmed": True, "reason": "already"}
            param_started = time.perf_counter()
            self._operation_phase("prewarming_plugin_parameters")
            self._prewarm_vst3_param_cache(project)
            param_ms = round((time.perf_counter() - param_started) * 1000, 1)
            self._ensure_latest_live_sync(project)
            self._assert_live_project_current(project.name)
            with self._lifecycle_lock:
                self._assert_live_request_current()
                with self._session_lock:
                    client_now = self._client
                    current_name = self._project_name
                if client_now is not None and current_name == project.name:
                    return {"ok": True, "warmed": True, "reason": "already"}
                client = self._ensure_client(project)
                self._assert_live_request_current()
                # Standalone prewarm releases immediately. A queued play can
                # take the device directly, with normal idle release as backup.
                with self._operation_lock:
                    handing_off = (
                        self._joined_prewarm_id == self._current_operation_id()
                        and self._live_operation.get("state") == "loading"
                    )
                if self._release_timer is not None:
                    self._release_timer.cancel()
                    self._release_timer = None
                if handing_off:
                    self._schedule_release()
                elif not self._has_open_editor(client):
                    self._release_device()
                with self._session_lock:
                    still_current = self._client is client
                    play_gen = self._play_gen
                if still_current:
                    self._schedule_idle_shutdown(client, play_gen)
                total_ms = round((time.perf_counter() - total_started) * 1000, 1)
                startup_timing = (
                    dict(client.info.get("startup_timing"))
                    if isinstance(client.info.get("startup_timing"), dict)
                    else None
                )
                startup_note = ""
                if startup_timing is not None:
                    open_ms = float(startup_timing.get("open_ms", 0.0) or 0.0)
                    top_tracks = sorted(
                        list(startup_timing.get("tracks") or []),
                        key=lambda item: float(item.get("ms", 0.0) or 0.0),
                        reverse=True,
                    )[:3]
                    top_txt = ",".join(
                        f"{item.get('name', '?')}:{float(item.get('ms', 0.0) or 0.0):.0f}ms"
                        for item in top_tracks
                    )
                    startup_note = f" startup(open={open_ms:.1f}ms,top=[{top_txt}])"
                print(
                    f"[live] prewarm {project.name}: param={param_ms:.1f}ms "
                    f"total={total_ms:.1f}ms{startup_note}",
                    flush=True,
                )
                result_payload: dict[str, Any] = {"ok": True, "warmed": True}
                if startup_timing is not None:
                    result_payload["startup_timing"] = startup_timing
                return result_payload
        except LiveRequestSuperseded:
            raise
        except Exception as exc:  # noqa: BLE001 —— 预热失败不影响正常播放路径
            self._last_error = f"{type(exc).__name__}: {exc}"
            return {"ok": False, "error": self._last_error}

    def pause(self, project_name: str = "") -> dict:
        """Pause in place while keeping the warm sidecar and loop range."""

        with self._session_lock:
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
        with self._session_lock:
            still_current = client is not None and self._client is client and self._play_gen == gen
        if still_current:
            self._schedule_release()
            with self._session_lock:
                still_current = self._client is client
            if still_current:
                self._schedule_idle_shutdown(client, gen)
        self._schedule_pending_block_size_restart()
        return {"ok": True, "playhead": playhead_sec}

    def stop(
        self,
        project_name: str = "",
        *,
        release_now: bool = False,
        seek_to: float | None = None,
    ) -> dict:
        cancelled_loading, expected_operation_id = (
            self._cancel_live_operation_with_id(project_name)
        )
        with self._session_lock:
            if project_name and self._project_name not in ("", project_name):
                result = {"ok": False, "reason": "other_project"}
                if cancelled_loading:
                    result["cancelled_loading"] = True
                return result
            self._stop.set()
            client = self._client
            self._loop = None
            gen = self._play_gen
        if client is not None:
            # S6：host 卡死时 stop 不能把 Web 请求一起拖住——发送线程限时 1s，超时丢弃。
            def _send() -> None:
                try:
                    with self._transport_intent_lock:
                        self._stop.set()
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
            th.join(timeout=max(0.0, float(self._stop_send_timeout)))
            stop_timed_out = th.is_alive()
        else:
            stop_timed_out = False
        if project_name:
            self.bus.publish(project_name, "playback_stop", {"mode": "live"})
        if stop_timed_out and client is not None:
            # S6 / P126：sidecar 连 stop 都已卡死，直接关停交还音频驱动，不再叠加等待 release_device。
            threading.Thread(
                target=self._shutdown_client_if_current,
                args=(client, expected_operation_id),
                kwargs={"send_stop": False},
                name="tsov-live-stop-timeout-shutdown",
                daemon=True,
            ).start()
            result = {"ok": True}
            if cancelled_loading:
                result["cancelled_loading"] = True
            return result
        # 设备释放：试听切入或显式要求时立刻释放；常规停播沿用延迟释放（P86k）保重播手感。
        with self._session_lock:
            still_current = client is not None and self._client is client and self._play_gen == gen
        if still_current:
            if release_now:
                if self._release_timer is not None:
                    self._release_timer.cancel()
                    self._release_timer = None
                if not self._has_open_editor(client):
                    self._release_device()
            else:
                self._schedule_release()
            with self._session_lock:
                still_current = self._client is client
            if still_current:
                self._schedule_idle_shutdown(client, gen)
        self._schedule_pending_block_size_restart()
        result = {"ok": True}
        if cancelled_loading:
            result["cancelled_loading"] = True
        return result

    def _shutdown_client_if_current(
        self,
        expected_client: HostClient,
        expected_operation_id: int,
        *,
        send_stop: bool,
    ) -> bool:
        """Shut down a timed-out client only if no newer request replaced it."""

        with self._lifecycle_lock:
            with self._operation_lock:
                if int(self._live_operation.get("request_id", 0) or 0) != int(
                    expected_operation_id
                ):
                    return False
            with self._session_lock:
                if self._client is not expected_client:
                    return False
            # The lifecycle lock prevents a newer client from being committed
            # between the identity check and shutdown. It is reentrant here.
            self._shutdown_client(send_stop=send_stop)
            return True

    def invalidate(self, project_name: str = "", *, wait: bool = False) -> dict:
        """冻结/解冻后丢弃 sidecar：manifest 已变化，下一次 /play 重建。

        调用方应先 stop；常规场景关停放在后台，冻结/解冻路线传 wait=True 同步收尾，
        避免后续读写与异步关停竞态。这里保留「只影响指定工程」的护栏，避免误杀别的工程。
        """
        with self._session_lock:
            current_name = self._project_name
            if project_name and current_name not in ("", project_name):
                return {"ok": False, "reason": "other_project"}
            self._invalidate_seq += 1
            invalidate_seq = self._invalidate_seq
            target_client = self._client
            target_project = self._project
            if target_project is not None and getattr(target_project, "_live_client", None) is target_client:
                target_project._live_client = None
                target_project._live_sync_callback = None
        if project_name:
            worker = self._worker_for(project_name, create=False)
            if worker is not None:
                worker.cancel()
                with self._workers_lock:
                    if self._workers.get(project_name) is worker:
                        self._workers.pop(project_name, None)
            self._publish_live_sync(project_name, {
                "state": "idle",
                "pending_rev": 0,
                "synced_rev": 0,
                "error": None,
            })

        def _invalidate_background() -> None:
            with self._lifecycle_lock:
                with self._session_lock:
                    active_name = self._project_name
                    current_client = self._client
                    client_seq = self._client_invalidate_seq
                if project_name and active_name not in ("", project_name):
                    return
                if current_client is None:
                    return
                # Do not kill a sidecar whose manifest was read after this invalidate().
                if current_client is not target_client and client_seq >= invalidate_seq:
                    return
                self._shutdown_client()

        if wait:
            _invalidate_background()
        else:
            threading.Thread(
                target=_invalidate_background,
                name="tsov-live-invalidate",
                daemon=True,
            ).start()
        return {"ok": True}

    # ---------------- live editor provider protocol ----------------

    def _editor_project(self) -> Any | None:
        with self._active_lock:
            active_project = self._active_project
        if active_project is not None:
            return active_project
        with self._session_lock:
            return self._project

    def _engine_track(self, score_track_idx: int) -> int:
        with self._session_lock:
            selected = list(self._selected)
        try:
            return selected.index(int(score_track_idx))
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
        """Map a score-chain index to the sidecar's full builtin+VST3 chain."""

        if target == "master":
            effects = list(getattr(getattr(project.score, "master", None), "effects", None) or [])
        else:
            if not (0 <= track_idx < len(project.score.tracks)):
                raise LiveEditorError(f"轨下标越界：{track_idx}")
            effects = list(project.score.tracks[track_idx].instrument.effects or [])
        if not (0 <= score_fx_idx < len(effects)):
            raise LiveEditorError(f"效果槽越界：{score_fx_idx}")
        effect = effects[score_fx_idx]
        if str(getattr(effect, "type", "") or "") != "vst3":
            raise LiveEditorUnavailable(
                f"效果槽 {score_fx_idx} 不是可进入实时宿主的 VST3 效果"
            )
        return int(score_fx_idx)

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
            with self._session_lock:
                still_current = self._client is client
                play_gen = self._play_gen
            if still_current:
                self._schedule_idle_shutdown(client, play_gen)

    @staticmethod
    def _open_editor_rpc(
        client: HostClient,
        target: str,
        **params: Any,
    ) -> dict[str, Any]:
        """Call the newer UID-aware RPC, retaining old test/worker stubs."""

        try:
            return client.open_editor(target, **params)
        except TypeError as exc:
            if "unexpected keyword" not in str(exc):
                raise
            legacy = {
                key: params[key]
                for key in ("track", "fx_index", "state_path", "bus")
                if key in params
            }
            return client.open_editor(target, **legacy)

    @staticmethod
    def _close_stale_editor_rpc(
        client: HostClient,
        target: str,
        *,
        track: int,
        fx_index: int,
        slot_uid: str,
        window_uid: str,
    ) -> None:
        """Best-effort close for an editor opened by a superseded request."""

        close_editor = getattr(client, "close_editor", None)
        if not callable(close_editor):
            return
        try:
            close_editor(
                target,
                track=int(track),
                fx_index=int(fx_index),
                slot_uid=str(slot_uid),
                window_uid=str(window_uid),
            )
        except TypeError as exc:
            if "unexpected keyword" not in str(exc):
                return
            try:
                close_editor(target, track=int(track), fx_index=int(fx_index))
            except Exception:  # noqa: BLE001 -- stale cleanup is best effort
                pass
        except Exception:  # noqa: BLE001 -- stale cleanup is best effort
            pass

    @staticmethod
    def _load_state_rpc(
        client: HostClient,
        target: str,
        state_path: str,
        *,
        track: int,
        fx_index: int,
        slot_uid: str | None = None,
        window_uid: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "track": int(track),
            "fx_index": int(fx_index),
        }
        if slot_uid:
            params["slot_uid"] = str(slot_uid)
        if window_uid:
            params["window_uid"] = str(window_uid)
        try:
            return client.load_state(target, state_path, **params)
        except TypeError as exc:
            if "unexpected keyword" not in str(exc):
                raise
            return client.load_state(
                target,
                state_path,
                track=int(track),
                fx_index=int(fx_index),
            )

    def _wake_all_progressive_tracks(self, project: Any) -> HostClient | None:
        """Promote all remaining progressive dormant tracks synchronously before export/bounce."""

        with self._session_lock:
            pending = list(self._progressive_pending_tracks)
            if not pending:
                return
            self._warmup_gen += 1
            self._warmup_retry = False
            self._warmup_current_track = ""
            revision = int(getattr(project, "_rev", 0) or 0)
        # Keep each synchronous patch within the same loading budget as
        # progressive playback. Never bounce an intermediate graph.
        size = self._progressive_batch_size()
        for offset in range(0, len(pending), size):
            with self._session_lock:
                if (self._client is None or self._project_name != project.name
                        or int(getattr(project, "_rev", 0) or 0) != revision):
                    raise LiveSyncError("唤醒音源时工程已变化，请重新导出")
            self._sync_progressive_batch(project, pending[offset:offset + size], revision)
        with self._session_lock:
            if (self._progressive_pending_tracks or self._client is None
                    or self._project_name != project.name
                    or int(getattr(project, "_rev", 0) or 0) != revision):
                raise LiveSyncError("导出前音源尚未全部就绪，请重试")
            client = self._client
        self._publish_live_sync(project.name, {
            "state": "ready", "pending_rev": 0,
            "synced_rev": max(self._synced_rev, revision), "error": None,
        })
        return client

    def _wake_dormant_track_if_needed(self, project: Any, track_idx: int) -> None:
        """Promote a dormant heavy track before opening an instrument/effect editor."""

        idx = int(track_idx)
        with self._session_lock:
            if idx not in self._dormant_score_tracks:
                return
            selected = list(self._selected)
            manifest_tracks = list(self._manifest_tracks)
            track_uid = ""
            if idx in selected:
                engine_idx = selected.index(idx)
                if 0 <= engine_idx < len(manifest_tracks):
                    track_uid = str(manifest_tracks[engine_idx].get("uid") or "")
            if not track_uid:
                prev_tracks = list(
                    (self._identity_by_project.get(project.name) or {}).get("tracks") or []
                )
                aligned = self._align_track_identities(
                    prev_tracks,
                    list(getattr(project.score, "tracks", None) or []),
                )
                if 0 <= idx < len(aligned):
                    track_uid = str(aligned[idx].get("uid") or "")
            if track_uid:
                self._woken_track_uids.add(track_uid)
            if idx in self._progressive_pending_tracks:
                self._progressive_pending_tracks.remove(idx)
            self._dormant_score_tracks.discard(idx)
            self._project_structure_signature = None
        self._sync_project_now(project, int(getattr(project, "_rev", 0) or 0))

    def open_instrument_editor(
        self,
        score,
        track_idx: int,
        *,
        project: Any | None = None,
    ) -> dict[str, Any]:
        """Open a track instrument in the active ``tsov-host`` sidecar."""
        project = project or self._editor_project()
        session = current_session()
        if project and session and session.root != project.root.resolve():
            raise LiveEditorUnavailable("实时宿主已切换工程")
        if project is None:
            raise LiveEditorUnavailable("没有活动工程，无法打开实时插件编辑器")
        previous = getattr(self._operation_local, "editor_target", None)
        self._operation_local.editor_target = (project, int(track_idx))
        try:
            return self._run_live_operation(
                project,
                "open_editor",
                lambda: self._open_instrument_editor_for_project(project, int(track_idx)),
            )
        finally:
            self._operation_local.editor_target = previous

    def _open_instrument_editor_for_project(
        self, project: Any, track_idx: int
    ) -> dict[str, Any]:
        """Open an instrument editor after the caller registered its live intent."""

        self._ensure_latest_live_sync(project)
        self._assert_live_request_current()
        with self._lifecycle_lock:
            self._wake_dormant_track_if_needed(project, track_idx)
            self._assert_live_request_current()
            plugin = self._track_vst3_plugin(project, track_idx)
            try:
                client = self._ensure_client(project)
            except LiveRequestSuperseded:
                raise
            except Exception as exc:  # noqa: BLE001
                raise LiveEditorUnavailable(f"实时宿主未就绪：{exc}") from exc
            self._assert_live_request_current()
            engine_track = self._engine_track(track_idx)
            owner_uid, slot_uid, generation = self._slot_identity(
                project,
                target="instrument",
                track_idx=track_idx,
                fx_idx=0,
            )
            state_path = destination(project.root, project.score, "instrument", track_idx, 0)
            window_uid = self._window_uid(owner_uid, slot_uid, generation)
            self._operation_phase("opening_plugin_editor")
            self._assert_live_request_current()
            result = self._open_editor_rpc(
                client,
                "track",
                track=engine_track,
                fx_index=0,
                state_path=str(state_path),
                owner_uid=owner_uid,
                slot_uid=slot_uid,
                instance_generation=generation,
                window_uid=window_uid,
            )
            if not isinstance(result, dict):
                raise LiveEditorError("实时宿主 open_editor 未返回状态对象")
            try:
                self._assert_live_request_current()
            except LiveRequestSuperseded:
                self._close_stale_editor_rpc(
                    client,
                    "track",
                    track=engine_track,
                    fx_index=0,
                    slot_uid=slot_uid,
                    window_uid=str(result.get("window_uid") or window_uid),
                )
                raise
            self._keep_device_for_editor(client)
            return {
                **result,
                "ok": bool(result.get("ok", True)),
                "mode": "live",
                "target": "instrument",
                "track": engine_track,
                "score_track": track_idx,
                "fx_index": 0,
                "state_path": str(state_path),
                "window_uid": str(result.get("window_uid") or window_uid),
                "owner_uid": owner_uid,
                "slot_uid": slot_uid,
                "instance_generation": generation,
            }

    def open_effect_editor(
        self,
        score,
        target: str,
        track_idx: int,
        fx_idx: int,
        *,
        project: Any | None = None,
    ) -> dict[str, Any]:
        """Open a track/master VST3 effect in the active multi-window sidecar."""
        target = str(target or "track").strip()
        if target == "bus":
            raise LiveEditorUnavailable("总线效果器暂不支持实时编辑器")
        if target not in ("track", "master"):
            raise LiveEditorError(f"未知 effect editor target：{target!r}")
        project = project or self._editor_project()
        session = current_session()
        if project and session and session.root != project.root.resolve():
            raise LiveEditorUnavailable("实时宿主已切换工程")
        if project is None:
            raise LiveEditorUnavailable("没有活动工程，无法打开实时效果编辑器")
        return self._run_live_operation(
            project,
            "open_editor",
            lambda: self._open_effect_editor_for_project(
                project, target, int(track_idx), int(fx_idx)
            ),
        )

    def _open_effect_editor_for_project(
        self,
        project: Any,
        target: str,
        track_idx: int,
        fx_idx: int,
    ) -> dict[str, Any]:
        self._ensure_latest_live_sync(project)
        self._assert_live_request_current()
        with self._lifecycle_lock:
            if target == "track":
                self._wake_dormant_track_if_needed(project, track_idx)
            self._assert_live_request_current()
            plugin = self._effect_vst3_plugin(project, target, track_idx, fx_idx)
            try:
                client = self._ensure_client(project)
            except LiveRequestSuperseded:
                raise
            except Exception as exc:  # noqa: BLE001
                raise LiveEditorUnavailable(f"实时宿主未就绪：{exc}") from exc
            self._assert_live_request_current()
            engine_track = self._engine_track(track_idx) if target == "track" else 0
            owner_uid, slot_uid, generation = self._slot_identity(
                project,
                target=target,
                track_idx=track_idx,
                fx_idx=fx_idx,
            )
            if target == "master":
                track_idx = 0
            state_path = destination(
                project.root, project.score, "master" if target == "master" else "effect",
                track_idx, fx_idx,
            )
            host_fx = self._host_effect_index(
                project, target, int(track_idx), int(fx_idx)
            )
            host_target = "effect" if target == "track" else "master_effect"
            window_uid = self._window_uid(owner_uid, slot_uid, generation)
            self._operation_phase("opening_plugin_editor")
            self._assert_live_request_current()
            result = self._open_editor_rpc(
                client,
                host_target,
                track=engine_track,
                fx_index=host_fx,
                state_path=str(state_path),
                owner_uid=owner_uid,
                slot_uid=slot_uid,
                instance_generation=generation,
                window_uid=window_uid,
            )
            if not isinstance(result, dict):
                raise LiveEditorError("实时宿主 open_editor 未返回状态对象")
            try:
                self._assert_live_request_current()
            except LiveRequestSuperseded:
                self._close_stale_editor_rpc(
                    client,
                    host_target,
                    track=engine_track,
                    fx_index=host_fx,
                    slot_uid=slot_uid,
                    window_uid=str(result.get("window_uid") or window_uid),
                )
                raise
            self._keep_device_for_editor(client)
            return {
                **result,
                "ok": bool(result.get("ok", True)),
                "mode": "live",
                "target": target,
                "track": engine_track,
                "fx_index": fx_idx,
                "host_fx_index": host_fx,
                "state_path": str(state_path),
                "window_uid": str(result.get("window_uid") or window_uid),
                "owner_uid": owner_uid,
                "slot_uid": slot_uid,
                "instance_generation": generation,
            }

    def save_live_state(
        self,
        target: str,
        track_idx: int,
        fx_idx: int,
        state_path: str,
    ) -> dict[str, Any]:
        """Snapshot fresh in-process state without closing the editor/sidecar."""

        with self._lifecycle_lock:
            project = self._editor_project()
            with self._session_lock:
                client = self._client
                current_name = self._project_name
            if project is None or client is None or current_name != project.name:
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
        *,
        slot_uid: str | None = None,
        instance_generation: int | None = None,
        saved_in_process: bool = False,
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
        located = self._locate_slot_by_state_path(project, target, source)
        if located is not None:
            track_idx, fx_idx, located_slot_uid, located_generation = located
            slot_uid = slot_uid or located_slot_uid
            instance_generation = instance_generation or located_generation
        if target == "instrument":
            plugin = self._track_vst3_plugin(project, int(track_idx))
        elif target == "master":
            plugin = self._effect_vst3_plugin(project, "master", 0, int(fx_idx))
        else:
            plugin = self._effect_vst3_plugin(project, "track", int(track_idx), int(fx_idx))
        with self._lifecycle_lock:
            with self._session_lock:
                client = self._client
                current_name = self._project_name
            if client is None or current_name != project.name:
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
                owner_uid, resolved_slot_uid, generation = self._slot_identity(
                    project,
                    target="instrument",
                    track_idx=int(track_idx),
                    fx_idx=0,
                )
            elif target == "master":
                engine_track = 0
                host_target = "master_effect"
                host_fx = self._host_effect_index(project, "master", 0, int(fx_idx))
                owner_uid, resolved_slot_uid, generation = self._slot_identity(
                    project,
                    target="master",
                    track_idx=0,
                    fx_idx=int(fx_idx),
                )
            else:
                engine_track = self._engine_track(int(track_idx))
                host_target = "effect"
                host_fx = self._host_effect_index(
                    project, "track", int(track_idx), int(fx_idx)
                )
                owner_uid, resolved_slot_uid, generation = self._slot_identity(
                    project,
                    target="effect",
                    track_idx=int(track_idx),
                    fx_idx=int(fx_idx),
                )
            slot_uid = slot_uid or resolved_slot_uid
            instance_generation = instance_generation or generation
            # P133: 乐器轨在 _state_signatures / _apply_manifest_hot_updates 中以
            # ("track", track_uid, 0) 为键（不含 ":source" 后缀），统一键名避免缓存永不命中。
            sig_uid = owner_uid if host_target == "track" else slot_uid
            state_key = (host_target, sig_uid, 0)
            try:
                src_stat = source.resolve().stat()
                source_sig: tuple[str, int, int] | None = (
                    str(source.resolve()),
                    int(src_stat.st_mtime_ns),
                    int(src_stat.st_size),
                )
            except OSError:
                source_sig = None
            with self._session_lock:
                previous_signature = self._manifest_state_signatures.get(state_key)
            if saved_in_process:
                # P133: 关窗时同一活进程刚执行 saveState 写出磁盘文件，无需再把大状态回推给主线程。
                loaded = {
                    "ok": True,
                    "already_synced": True,
                    "saved_in_process": True,
                    "path": str(source.resolve()),
                }
                if source_sig is not None:
                    with self._session_lock:
                        self._manifest_state_signatures[state_key] = source_sig
            elif (
                source_sig is not None
                and previous_signature == source_sig
            ):
                loaded = {"ok": True, "already_synced": True, "path": str(source.resolve())}
            else:
                loaded = self._load_state_rpc(
                    client,
                    host_target,
                    str(source.resolve()),
                    track=engine_track,
                    fx_index=host_fx,
                    slot_uid=slot_uid,
                    window_uid=self._window_uid(
                        owner_uid,
                        slot_uid,
                        int(instance_generation or 1),
                    ),
                )
                if source_sig is not None:
                    with self._session_lock:
                        self._manifest_state_signatures[state_key] = source_sig
            epoch = note_editor_saved(plugin, str(source.resolve()))
            if self._stop.is_set() and hasattr(client, "transport"):
                if not self._has_open_editor(client):
                    self._schedule_release()
                    with self._session_lock:
                        play_gen = self._play_gen
                    self._schedule_idle_shutdown(client, play_gen)
            pid = getattr(getattr(client, "proc", None), "pid", None)
            return {
                **(loaded if isinstance(loaded, dict) else {}),
                "ok": True,
                "mode": "live",
                "restarted": False,
                "client_pid": pid,
                "state_path": str(source.resolve()),
                "editor_epoch": epoch,
                "owner_uid": owner_uid,
                "slot_uid": slot_uid,
                "instance_generation": int(instance_generation or 1),
            }

    def _normalize_editor_windows(self, windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Expose score indices and stable editor identities side by side."""

        project = self._editor_project()
        if project is None:
            return windows
        with self._session_lock:
            selected = list(self._selected)
            manifest_tracks = list(self._manifest_tracks)
            manifest_master = list(self._manifest_master_effects)
        out: list[dict[str, Any]] = []
        for raw in windows:
            window = dict(raw)
            target = str(window.get("target") or "")
            engine_track = int(window.get("track", 0) or 0)
            host_fx = int(window.get("fx_index", 0) or 0)
            window["engine_track"] = engine_track
            if target in ("track", "effect") and 0 <= engine_track < len(selected):
                score_track = int(selected[engine_track])
                window["track"] = score_track
                window["score_track"] = score_track
                manifest_track = (
                    manifest_tracks[engine_track]
                    if engine_track < len(manifest_tracks)
                    else {}
                )
                owner_uid = str(
                    window.get("owner_uid")
                    or manifest_track.get("uid")
                    or f"track:{score_track}"
                )
                if target == "track":
                    slot_uid = str(window.get("slot_uid") or f"{owner_uid}:source")
                    generation = int(
                        window.get("instance_generation")
                        or manifest_track.get("generation", 1)
                        or 1
                    )
                    window["host_fx_index"] = 0
                    window["fx_index"] = 0
                else:
                    effects = list(manifest_track.get("effects") or [])
                    score_fx = host_fx
                    requested_slot = str(window.get("slot_uid") or "")
                    if requested_slot:
                        for idx, effect in enumerate(effects):
                            if str(effect.get("uid") or "") == requested_slot:
                                score_fx = idx
                                break
                    if 0 <= score_fx < len(effects):
                        manifest_effect = effects[score_fx]
                        slot_uid = str(
                            requested_slot
                            or manifest_effect.get("uid")
                            or f"{owner_uid}:fx:{score_fx}"
                        )
                        generation = int(
                            window.get("instance_generation")
                            or manifest_effect.get("generation", 1)
                            or 1
                        )
                    else:
                        slot_uid = requested_slot
                        generation = int(window.get("instance_generation") or 1)
                    window["host_fx_index"] = int(score_fx)
                    window["fx_index"] = int(score_fx)
                window["owner_uid"] = owner_uid
                window["slot_uid"] = slot_uid
                window["instance_generation"] = generation
                window["window_uid"] = str(
                    window.get("window_uid")
                    or self._window_uid(owner_uid, slot_uid, generation)
                )
            elif target == "master_effect":
                requested_slot = str(window.get("slot_uid") or "")
                score_fx = host_fx
                if requested_slot:
                    for idx, effect in enumerate(manifest_master):
                        if str(effect.get("uid") or "") == requested_slot:
                            score_fx = idx
                            break
                if 0 <= score_fx < len(manifest_master):
                    manifest_effect = manifest_master[score_fx]
                    slot_uid = str(
                        requested_slot
                        or manifest_effect.get("uid")
                        or f"master:fx:{score_fx}"
                    )
                    generation = int(
                        window.get("instance_generation")
                        or manifest_effect.get("generation", 1)
                        or 1
                    )
                else:
                    slot_uid = requested_slot
                    generation = int(window.get("instance_generation") or 1)
                window["owner_uid"] = "master"
                window["slot_uid"] = slot_uid
                window["instance_generation"] = generation
                window["window_uid"] = str(
                    window.get("window_uid")
                    or self._window_uid("master", slot_uid, generation)
                )
                window["host_fx_index"] = int(score_fx)
                window["fx_index"] = int(score_fx)
            out.append(window)
        return out

    def editor_status(self, project_name: str = "") -> dict[str, Any]:
        """Merge live multi-window status, falling back to the worker bridge."""

        with self._session_lock:
            client = self._client
            current_name = self._project_name
            sync_status = dict(self._live_sync_status)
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
        if not self._lifecycle_lock.acquire(blocking=False):
            return {
                "mode": "live",
                "active": False,
                "open": False,
                "path": None,
                "windows": [],
                "count": 0,
                "project": str(project_name or current_name),
                "syncing": True,
                "live_sync": sync_status,
            }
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
        finally:
            self._lifecycle_lock.release()
        status.setdefault("open", False)
        status.setdefault("path", None)
        status.setdefault("windows", [])
        status.setdefault("count", len(status["windows"]))
        status["project"] = str(project_name or current_name)
        return status

    def seek(self, project_name: str, position: float) -> dict:
        with self._session_lock:
            client = self._client
            current_name = self._project_name
        if client is None or current_name != project_name:
            return {"ok": False, "reason": "not_started"}
        with self._session_lock:
            sample_rate = float(client.info.get("sampleRate", 44100.0))
        client.transport("seek", position=max(0, int(round(float(position) * sample_rate))))
        return {"ok": True}

    def reload_editor_state(self, project_name: str, plugin: str, state_path: str) -> dict:
        """G1：编辑器关窗 state → 更新 manifest 并重启 sidecar 重新加载。

        编辑器仍由 Python vst_worker 持有（P62b）；sidecar 是独立插件实例，
        因此关窗保存 state 后必须重启 sidecar 才能听到同一插件状态。
        """
        with self._lifecycle_lock:
            with self._session_lock:
                client = self._client
                current_name = self._project_name
                manifest_path = self._manifest
                project = self._project
                selected = list(self._selected)
            if client is None or current_name != project_name:
                return {"ok": False, "reason": "not_started"}
            source = Path(state_path)
            if not source.is_file():
                return {"ok": False, "reason": "state_missing", "state_path": str(source)}
            if manifest_path is None or not manifest_path.is_file():
                return {"ok": False, "reason": "manifest_missing"}

            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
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
            manifest_path.write_text(
                json.dumps(
                    self._manifest_document(tracks, master_effects, buses),
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            with self._session_lock:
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
                    project.score,
                    sample_rate=float(client.info.get("sampleRate", 44100.0)),
                )
                graph["tracks"] = [graph["tracks"][index] for index in selected]
                client.load_graph(graph, revision=0)
                loop = self._loop
                if loop is not None:
                    sample_rate = float(client.info.get("sampleRate", 44100.0))
                    client.transport("loop", start=int(round(loop[0] * sample_rate)),
                                     end=int(round(loop[1] * sample_rate)))
                if was_playing:
                    client.transport("seek", position=max(0, playhead))
                    client.transport("play")
                if project is not None:
                    self._attach_project_live(project, client, selected, seed_baseline=True)
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"{type(exc).__name__}: {exc}"
                return {"ok": False, "reason": "restart_failed", "error": self._last_error}

            return {"ok": True, "reloaded": True, "revision": int(getattr(client, "revision", 0)),
                    "playing": was_playing, "state_path": str(source.resolve())}

    def state(self) -> dict:
        with self._session_lock:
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
            generation = self._play_gen
            try:
                state = client.state()
            except Exception as exc:  # noqa: BLE001
                if not self._stop.is_set():
                    self.bus.publish(project_name, "playback_stop", {
                        "mode": "live", "error": f"{type(exc).__name__}: {exc}",
                    })
                    self._stop.set()
                    self._schedule_pending_block_size_restart()
                break
            if self._stop.is_set():
                break
            if not state.get("playing"):
                if not self._stop.is_set():
                    self.bus.publish(project_name, "playback_stop", {"mode": "live"})
                    self._stop.set()
                    self._schedule_pending_block_size_restart()
                break
            playhead = float(state.get("playhead", 0)) / sample_rate
            latency = float(state.get("outputLatencySamples", 0) or 0) / sample_rate
            # The speaker is hearing this far behind the source clock; expose the
            # audible position so the playhead lines up with what the user hears.
            playhead = max(0.0, playhead - latency)
            end = self._preview_end
            if end is not None and playhead >= end:
                with self._lifecycle_lock:
                    if (generation == self._play_gen and self._client is client
                            and not self._stop.is_set() and self._preview_end == end):
                        self._preview_end = None
                        self.pause(project_name)
                        if self._thread is threading.current_thread():
                            self._thread = None
                        break
                continue
            loop = self._loop
            if loop is not None and playhead >= loop[1]:
                # The host loops at sample boundaries; this only guards a host
                # that reports a stale playhead just past the loop end.
                playhead = float(loop[0])
            if self._stop.is_set():
                break
            metrics = self._live_metrics_from_state(
                state,
                block_size=self._block_size,
            )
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
                "render_load": metrics["render_load"],
                "peak_render_load": metrics["peak_render_load"],
                "overloaded_tracks": metrics["overloaded_tracks"],
                "budget_us": metrics["budget_us"],
                "block_size": metrics["block_size"],
            })
            next_tick += 1.0 / 30.0
            delay = next_tick - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                next_tick = time.monotonic()

    def close(self) -> None:
        with self._lifecycle_lock:
            unregister_live_editor_provider(self)
            with self._workers_lock:
                workers = list(self._workers.values())
                self._workers.clear()
            for worker in workers:
                worker.cancel()
            self._shutdown_client()
        with self._active_lock:
            self._active_project = None


class _ContinuousBounce(LiveTransport):
    """Use the same manifest compiler with private identities and no device or lazy tracks."""

    @staticmethod
    def _progressive_enabled() -> bool:
        return False

    @staticmethod
    def _lazy_muted_enabled() -> bool:
        return False

    def render(self, project, out_wav, stems_dir, start, duration, bit_depth, tracks, block_size):
        continuous = frozenset(i for i, tr in enumerate(project.score.tracks)
                               if (tr.freeze or {}).get("render_mode") == "fast")
        project.score = continuous_score(project.score, project.root)
        sources, selected = self._manifest_for(project, continuous_tracks=continuous)
        sr = int(float(os.environ.get("TSOV_LIVE_SAMPLE_RATE", "44100")))
        graph = score_to_graph(project.score, sample_rate=sr, selected_tracks=selected)
        if duration is None:
            duration = max(.001, score_duration(project.score, project.root))
        first = int(start * sr + .5)
        count = max(1, int(duration * sr + .5))
        root = project.root.parent / ".tsov-live"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root, prefix="continuous-") as tmp:
            manifest = Path(tmp) / "manifest.json"
            self._write_manifest_atomic(manifest, self._manifest_document(
                sources, self._manifest_master_effects, self._manifest_buses))
            client = HostClient(manifest, port=_free_port(), device="null",
                                sample_rate=sr, block_size=block_size)
            try:
                client.start()
                client.load_graph(graph, revision=0)
                # Seeking would lose held notes, pedal state and effect history.
                seconds = (first + count) / sr
                report = client.offline_bounce(
                    str(Path(tmp) / "mix.wav") if out_wav else "",
                    stems_dir=str(Path(tmp) / "stems") if stems_dir or first else None,
                    start=0, duration=seconds, bit_depth=int(bit_depth), tracks=tracks,
                    timeout=max(900., seconds * 6),
                )
            finally:
                client.stop()
            if stems_dir and {int(s["track"]) for s in report["stems"]} != set(tracks or range(len(selected))):
                raise HostError("连续渲染的分轨清单不完整")
            pending = []
            if out_wav:
                mix = Path(tmp) / "mix.wav"
                peak, rms = _prepare_window(mix, sr, first, count)
                pending.append((mix, Path(out_wav)))
                report.update(out_wav=str(out_wav), master_peak_dbfs=peak, master_rms_dbfs=rms)
            if stems_dir or first:
                for stem in report["stems"]:
                    name = f"track_{int(stem['track'])}.wav"
                    src = Path(tmp) / "stems" / name
                    peak, rms = _prepare_window(src, sr, first, count)
                    dst = Path(stems_dir) / name if stems_dir else None
                    if dst:
                        pending.append((src, dst))
                    stem.update(wav=str(dst or ""), peak_dbfs=peak, rms_dbfs=rms)
                report["stems_dir"] = str(stems_dir or "")
            for src, dst in pending:
                dst.parent.mkdir(parents=True, exist_ok=True)
                src.replace(dst)
            report.update(render_mode="continuous", selected_tracks=selected, duration=count / sr)
            return report


def _prepare_window(src: Path, sr: int, first: int, count: int) -> tuple[float, float]:
    """Validate private WAVs and measure only the requested frames before publishing."""
    if not src.is_file():
        raise HostError(f"连续渲染缺少文件 {src.name}")
    cropped = src.with_suffix(".cut.wav")
    peak = power = 0.
    with sf.SoundFile(src) as audio:
        if audio.samplerate != sr or len(audio) != first + count or audio.channels != 2:
            raise HostError(f"连续渲染长度或采样率不符 {src.name}")
        audio.seek(first)
        writer = sf.SoundFile(cropped, "w", sr, audio.channels, subtype=audio.subtype) if first else nullcontext()
        with writer as out:
            for block in audio.blocks(65536):
                if not np.isfinite(block).all():
                    raise HostError(f"连续渲染含无效采样 {src.name}")
                peak = max(peak, float(np.max(np.abs(block))))
                power += float(np.sum(block * block))
                if out is not None:
                    out.write(block)
        rms = math.sqrt(power / (count * audio.channels))
    if first:
        cropped.replace(src)

    def dbfs(level: float) -> float:
        return max(-144., 20 * math.log10(level)) if level > 0 else -144.

    return dbfs(peak), dbfs(rms)
