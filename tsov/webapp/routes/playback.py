"""后端宿主播放域路由：play / play-stop（M-V8 E1；F5 自 tsov/web.py 拆出）。"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from ..live_transport import (
    LiveEditorError,
    LiveEditorUnavailable,
    LiveSyncError,
    LiveUnsupported,
)
from ..preview_snapshot import (
    publish_preview_snapshot_event,
    read_preview_snapshot_status,
    rebuild_preview_snapshot,
    save_preview_snapshot_from_wav,
    snapshot_paths,
)
from ...host.command import EditBatch
from ...host.editor_state import check_destination
from ...host.host_client import HostError
from ..helpers import project_state
from ..models import (
    LiveBlockSizeIn,
    LiveBounceIn,
    LiveDeviceModeIn,
    LiveOpenEditorIn,
    MetronomeIn,
    PlayIn,
    ReloadStateIn,
    SeekIn,
    SyncEditorStateIn,
)
from ..state import WebState


def _resolve_live_path(
    state: WebState,
    proj: Any,
    raw: str | None,
    *,
    default: Path | None = None,
) -> Path:
    """Resolve a live artifact path while keeping it inside project/output roots."""

    value = str(raw or "").strip()
    candidate = Path(value).expanduser() if value else default
    if candidate is None:
        raise HTTPException(400, "路径不能为空")
    try:
        if not candidate.is_absolute():
            candidate = Path(proj.root) / candidate
        resolved = candidate.resolve()
        project_root = Path(proj.root).resolve()
        output_root = Path(state.output_dir).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(400, f"非法路径：{raw!r}") from exc
    allowed = (
        resolved == project_root
        or project_root in resolved.parents
        or resolved == output_root
        or output_root in resolved.parents
    )
    if not allowed:
        raise HTTPException(400, f"路径必须位于工程目录或 output/ 内：{raw!r}")
    return resolved


def _persist_editor_state(
    state: WebState,
    proj: Any,
    *,
    target: str,
    track: int,
    fx_index: int,
    state_path: str,
    saved_in_process: bool = False,
) -> dict:
    """Persist a closed editor state through EditBatch and hot-sync the sidecar."""

    normalized = str(target or "instrument").strip().lower()
    path_text = str(state_path or "").strip()
    if not path_text:
        raise HTTPException(400, "state_path 不能为空")
    state_file = Path(path_text).expanduser()
    if not state_file.is_absolute():
        state_file = Path(proj.root) / state_file
    path_text = str(state_file.resolve())

    batch = EditBatch(label="sync_editor_state")
    sync_target = ""
    if normalized in ("instrument", "track"):
        batch.add(
            "save_instrument_state",
            track=int(track),
            value={"kind": "state", "state_path": path_text},
        )
        sync_target = "instrument"
    elif normalized in ("effect", "track_effect"):
        batch.add(
            "set_effect_state",
            track=int(track),
            index=int(fx_index),
            value={
                "target": "track",
                "index": int(fx_index),
                "state_path": path_text,
            },
        )
        sync_target = "effect"
    elif normalized in ("master", "master_effect"):
        batch.add(
            "set_effect_state",
            track=0,
            index=int(fx_index),
            value={
                "target": "master",
                "index": int(fx_index),
                "state_path": path_text,
            },
        )
        sync_target = "master"
    else:
        raise HTTPException(
            400,
            f"未知 target：{target!r}（instrument / track / master）",
        )

    if not state_file.is_file() or not state_file.stat().st_size:
        raise HTTPException(409, "插件状态缺失或为空，未修改工程")
    with proj._lock:
        try:
            check_destination(proj, sync_target, int(track), int(fx_index), state_file)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        result = proj.apply_batch(batch, commit_message="同步插件编辑器状态", source="user")
    if int(result.get("applied") or 0) == 0:
        raise HTTPException(400, "；".join(result.get("errors") or ["编辑器状态未写回"]))
    try:
        synced = state.live.sync_editor_state(
            proj,
            sync_target,
            int(track),
            int(fx_index),
            path_text,
            saved_in_process=saved_in_process,
        )
    except Exception as exc:  # noqa: BLE001 - preserve score, surface IPC/plugin error
        raise HTTPException(
            409,
            f"编辑器状态同步失败：{type(exc).__name__}: {exc}",
        ) from exc
    if not synced.get("ok"):
        raise HTTPException(400, str(synced.get("reason") or "编辑器状态同步失败"))
    if result.get("changed"):
        state.bus.publish(proj.name, "state_updated", project_state(proj))
    return {
        **synced,
        "score_changed": bool(result.get("changed")),
        "state": proj.score.to_dict(),
    }


def _window_matches(
    window: dict[str, Any],
    opened: dict[str, Any],
    *,
    track: int,
    fx: int | None,
) -> bool:
    for key in ("window_uid", "slot_uid"):
        expected = str(opened.get(key) or "").strip()
        if expected and expected == str(window.get(key) or "").strip():
            return True
    target = str(opened.get("target") or "instrument").strip()
    raw_target = str(window.get("target") or "").strip()
    target_ok = (
        (target == "instrument" and raw_target == "track")
        or (target == "effect" and raw_target == "effect")
        or target == raw_target
    )
    if not target_ok:
        return False
    raw_track = window.get("score_track", window.get("track", -1))
    try:
        actual_track = int(raw_track)
    except (TypeError, ValueError):
        actual_track = -1
    if actual_track != int(track):
        return False
    if fx is None:
        return True
    raw_fx = window.get("fx_index", -1)
    try:
        actual_fx = int(raw_fx)
    except (TypeError, ValueError):
        actual_fx = -1
    return actual_fx == int(fx)


def _watch_editor_close(
    state: WebState,
    proj: Any,
    opened: dict[str, Any],
    body: LiveOpenEditorIn,
) -> dict[str, Any]:
    target = "instrument" if body.fx is None else "effect"
    track = int(opened.get("score_track", body.track) or 0)
    fx_index = int(opened.get("fx_index", body.fx or 0) or 0)
    started_at = time.monotonic()
    deadline = started_at + max(0.0, float(body.timeout))
    settle_until = started_at + 1.5
    seen = False
    while time.monotonic() < deadline:
        try:
            status = state.live.editor_status(proj.name)
        except Exception:  # noqa: BLE001 -- poll retries until timeout
            time.sleep(0.2)
            continue
        if status.get("syncing"):
            time.sleep(0.2)
            continue
        windows = [
            dict(window)
            for window in (status.get("windows") or [])
            if isinstance(window, dict)
        ]
        matched = any(
            _window_matches(window, opened, track=track, fx=body.fx)
            for window in windows
        )
        if matched:
            seen = True
        elif seen or not status.get("open"):
            if not seen and time.monotonic() < settle_until:
                time.sleep(0.2)
                continue
            state_path = str(opened.get("state_path") or "").strip()
            persisted = False
            if state_path:
                # P133: 若 recent_closed 明确记录同一窗口已在活进程内完成 saveState，
                # 通知 sync_editor_state 仅登记签名并跳过冗余 load_state 回推。
                saved_in_process = False
                try:
                    wanted_path = str(Path(state_path).expanduser().resolve())
                except OSError:
                    wanted_path = state_path
                opened_win_uid = str(opened.get("window_uid") or "").strip()
                opened_slot_uid = str(opened.get("slot_uid") or "").strip()
                opened_gen = opened.get("instance_generation")
                for rec in reversed(status.get("recent_closed") or []):
                    if not isinstance(rec, dict):
                        continue
                    rec_path_raw = str(rec.get("state_path") or "").strip()
                    if not rec_path_raw:
                        continue
                    try:
                        rec_path = str(Path(rec_path_raw).expanduser().resolve())
                    except OSError:
                        rec_path = rec_path_raw
                    if rec_path != wanted_path:
                        continue
                    rec_win_uid = str(rec.get("window_uid") or "").strip()
                    rec_slot_uid = str(rec.get("slot_uid") or "").strip()
                    rec_gen = rec.get("instance_generation")
                    if (
                        (opened_win_uid and rec_win_uid == opened_win_uid)
                        or (
                            opened_slot_uid
                            and rec_slot_uid == opened_slot_uid
                            and (opened_gen is None or rec_gen == opened_gen)
                        )
                        or (not opened_win_uid and not opened_slot_uid)
                    ):
                        if rec.get("save_attempted") and not rec.get("saved_ok"):
                            return {"closed": True, "persisted": False, "error": "插件状态保存失败"}
                        saved_in_process = bool(rec.get("saved_ok"))
                        break
                try:
                    current_project = state.get_project(proj.name)
                    _persist_editor_state(
                        state,
                        current_project,
                        target=target,
                        track=track,
                        fx_index=fx_index,
                        state_path=state_path,
                        saved_in_process=saved_in_process,
                    )
                    persisted = True
                except Exception as exc:  # one close event, no duplicate commits
                    return {"closed": True, "persisted": False, "state_path": state_path,
                            "error": str(exc)}
            return {"closed": True, "persisted": persisted, "state_path": state_path}
        time.sleep(0.2)
    return {"closed": False, "persisted": False, "timed_out": True}


def register(app: FastAPI) -> None:
    def st() -> WebState:
        return app.state.tsov

    @app.get("/api/live/status")
    def live_status(project: str | None = None) -> dict:
        state = st()
        proj = state.get_project(project) if project else None
        return state.live.status(project=proj)

    @app.post("/api/live/block-size")
    def live_block_size(body: LiveBlockSizeIn) -> dict:
        if body.block_size not in (132, 256, 512):
            raise HTTPException(400, "block_size 必须为 132、256 或 512")
        try:
            return st().live.set_block_size(body.block_size)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except HostError as exc:
            raise HTTPException(502, f"实时宿主重启失败：{exc}") from exc

    @app.post("/api/live/device-mode")
    def live_device_mode(body: LiveDeviceModeIn) -> dict:
        """切换音频输出模式（shared=系统共享，exclusive=WASAPI 独占），持久化并在空闲时重启宿主。"""
        try:
            return st().live.set_device_mode(body.mode)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except HostError as exc:
            raise HTTPException(502, f"实时宿主切换输出模式失败：{exc}") from exc

    @app.post("/api/live/release-device")
    def live_release_device() -> dict:
        """P126：立即释放实时宿主占用的音频驱动（停播并交还声卡，保留插件热态）。"""
        return st().live.release_device_now()

    @app.post("/api/live/acquire-device")
    def live_acquire_device() -> dict:
        """切回 TSOV 页面时按需预占已休眠设备的音频驱动（空闲即维持延迟释放计时）。"""
        return st().live.acquire_device_now()

    @app.post("/api/projects/{name}/play")
    def play(name: str, body: PlayIn | None = None) -> dict:
        """后端实时宿主播放（一次只跑一个，忙时 409）。

        M-V8 E1：body.start = 起始秒（播放轴定位）；body.loop = [a, b] 区间循环
        （循环时阻塞直到 `/play/stop`）。
        """
        proj = st().get_project(name)
        start = float(body.start or 0.0) if body else 0.0
        loop = None
        if body and body.loop is not None:
            if len(body.loop) != 2:
                raise HTTPException(400, "loop 需 [a, b] 两元素")
            a, b = float(body.loop[0]), float(body.loop[1])
            if a < 0 or b <= a:
                raise HTTPException(400, f"loop 区间非法：{a}/{b}")
            loop = (a, b)

        try:
            return st().live.play(
                proj,
                start=start,
                loop=loop,
                metronome=body.metronome if body else None,
            )
        except LiveUnsupported as exc:
            raise HTTPException(409, f"实时引擎不支持该工程：{exc}") from exc
        except LiveSyncError as exc:
            raise HTTPException(503, f"实时图同步未就绪：{exc}") from exc
        except HostError as exc:
            raise HTTPException(502, f"实时宿主启动或加载失败：{exc}") from exc

    @app.post("/api/projects/{name}/metronome")
    def metronome(name: str, body: MetronomeIn) -> dict:
        """Toggle the sidecar metronome and refresh tempo/time-signature."""

        proj = st().get_project(name)
        return st().live.set_metronome(
            name,
            body.enabled,
            tempo=float(proj.score.tempo),
            time_signature=str(proj.score.time_signature),
        )

    @app.post("/api/projects/{name}/play/pause")
    def play_pause(name: str) -> dict:
        """Pause live playback at its current playhead without shutting down the host."""

        st().get_project(name)
        return st().live.pause(name)

    @app.post("/api/projects/{name}/seek")
    def seek(name: str, body: SeekIn) -> dict:
        """播放轴定位（live sidecar；未启动时回 not_started，前端仍更新本地轴）。"""
        st().get_project(name)
        return st().live.seek(name, float(body.position))

    @app.post("/api/projects/{name}/live/prewarm")
    def prewarm(name: str) -> dict:
        """P86j：预热实时宿主（起 sidecar + 载图后立刻释放设备，不发声）。

        打开工程后前端 fire-and-forget 调一次——第一次点宿主从冷启 1–7s 降到 ~0.1s。
        """
        proj = st().get_project(name)
        return st().live.prewarm(proj)

    @app.post("/api/projects/{name}/live/bounce")
    def live_bounce(name: str, body: LiveBounceIn) -> dict:
        """Reuse mounted state except when fast freezes require a private continuous bounce."""

        state = st()
        proj = state.get_project(name)
        default_out = Path(proj.root) / ".render-cache" / "live_bounce.wav"
        out_wav = _resolve_live_path(state, proj, body.out_wav, default=default_out)
        stems_dir = (
            _resolve_live_path(state, proj, body.stems_dir)
            if str(body.stems_dir or "").strip()
            else None
        )
        try:
            report = state.live.bounce_offline(
                proj,
                out_wav=str(out_wav),
                stems_dir=str(stems_dir) if stems_dir is not None else None,
                start=float(body.start),
                duration=body.duration,
                bit_depth=int(body.bit_depth),
                tracks=body.tracks,
            )
            if (
                float(body.start) == 0.0
                and body.duration is None
                and body.tracks is None
                and ("render_revision" not in report or report["render_revision"] == proj._rev)
                and out_wav.is_file()
            ):
                try:
                    snap = save_preview_snapshot_from_wav(proj, out_wav, source="live_bounce")
                    publish_preview_snapshot_event(state, proj, snap)
                except Exception:  # noqa: BLE001 -- snapshot update never breaks bounce
                    pass
            return report
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (LiveSyncError, LiveEditorError, LiveUnsupported) as exc:
            raise HTTPException(409, f"实时宿主同步失败：{exc}") from exc
        except HostError as exc:
            raise HTTPException(502, f"实时宿主离线导出失败：{exc}") from exc

    @app.get("/api/projects/{name}/preview-snapshot/status")
    def preview_snapshot_status(name: str) -> dict:
        """查询当前工程的上次全曲预览快照状态（missing / fresh / stale）。"""
        proj = st().get_project(name)
        return read_preview_snapshot_status(proj)

    @app.post("/api/projects/{name}/preview-snapshot/rebuild")
    def preview_snapshot_rebuild(name: str) -> dict:
        """经共享动作路径生成或刷新工程的 last-preview.wav 快照。"""
        state = st()
        proj = state.get_project(name)
        try:
            return rebuild_preview_snapshot(state, proj)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"生成预览快照失败：{exc}") from exc

    @app.get("/api/projects/{name}/preview-snapshot/audio")
    def preview_snapshot_audio(name: str) -> FileResponse:
        """返回上次保存的工程预览快照音频（last-preview.wav）。"""
        proj = st().get_project(name)
        wav_path, _ = snapshot_paths(proj.root)
        if not wav_path.is_file():
            raise HTTPException(404, "尚未生成工程预览快照")
        return FileResponse(
            path=str(wav_path),
            media_type="audio/wav",
            filename=f"{name}-last-preview.wav",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/projects/{name}/live/open-editor")
    def live_open_editor(name: str, body: LiveOpenEditorIn) -> dict:
        """Open a live editor and optionally persist state after it is closed."""

        state = st()
        proj = state.get_project(name)
        try:
            if body.fx is None:
                opened = state.live.open_instrument_editor(proj.score, int(body.track), project=proj)
            else:
                opened = state.live.open_effect_editor(
                    proj.score, "track", int(body.track), int(body.fx), project=proj,
                )
        except (LiveUnsupported, LiveEditorUnavailable, LiveSyncError, HostError) as exc:
            raise HTTPException(409, f"无法打开实时编辑器：{exc}") from exc
        except LiveEditorError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not isinstance(opened, dict):
            raise HTTPException(502, "实时宿主未返回编辑器状态")
        if opened.get("superseded"):
            return {**opened, "wait_close": False, "watch_started": False}
        if not body.wait_close:
            return {**opened, "wait_close": False, "watch_started": False}
        if body.sync_wait:
            watch_result = _watch_editor_close(state, proj, dict(opened), body)
            return {**opened, **watch_result, "wait_close": True, "watch_started": False}
        threading.Thread(
            target=_watch_editor_close,
            args=(state, proj, dict(opened), body),
            name=f"tsov-live-editor-watch-{name}",
            daemon=True,
        ).start()
        return {**opened, "wait_close": True, "watch_started": True}

    @app.post("/api/projects/{name}/live/reload-state")
    def reload_state(name: str, body: ReloadStateIn) -> dict:
        """G1：插件编辑器关窗保存的 state → 更新 manifest 并重启 sidecar。"""
        st().get_project(name)
        return st().live.reload_editor_state(name, body.plugin, body.state_path)

    @app.post("/api/projects/{name}/live/sync-editor-state")
    def sync_editor_state(name: str, body: SyncEditorStateIn) -> dict:
        """Persist editor state through EditBatch and hot-sync the live sidecar.

        This is the W3 close-window fast path: a live editor has already updated
        the in-process plugin, so no PID restart is needed.
        """

        proj = st().get_project(name)
        fx_index = int(body.fx_index if body.fx_index is not None else body.index)
        return _persist_editor_state(
            st(),
            proj,
            target=body.target,
            track=int(body.track),
            fx_index=fx_index,
            state_path=body.state_path,
        )

    @app.post("/api/projects/{name}/play/stop")
    def play_stop(
        name: str,
        release: bool = False,
        seek: float | None = None,
    ) -> dict:
        """停止播放；可选 seek（秒）让 sidecar 播放头同步回到目标位置。"""
        st().get_project(name)  # 工程存在性校验
        result: dict = {"ok": True}
        try:
            live_result = st().live.stop(
                name,
                release_now=bool(release),
                seek_to=seek,
            )
            if isinstance(live_result, dict):
                result = live_result
        except Exception:  # noqa: BLE001
            pass
        return result
