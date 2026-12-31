"""P83：显式 freeze/unfreeze 路由。

冻结顺序（OP1）：停播 → sidecar 失效 → 离线渲染 BK1 资产 → 命令层写 freeze 状态。
解冻：命令层清状态 → sidecar 失效；资产只解 pin，物理删除交 `cache/gc`。
"""

from __future__ import annotations

import copy
import hashlib
import json
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Query

from ...host.cache import StemStore
from ...host.command import EditBatch
from ...host.freeze import FreezeError, freeze_state, render_freeze_asset
from ..helpers import project_state
from ..models import FreezeIn, UnfreezeIn
from ..state import WebState


def _render_guard_token(score, track_index: int) -> str:
    """渲染期间对整条轨和全局节拍做乐观锁校验，保护用户并发手改。"""
    payload = {
        "track": score.tracks[int(track_index)].to_dict(),
        "tempo": float(score.tempo),
        "time_signature": str(score.time_signature),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _freeze_render_snapshot(project, track_index: int):
    """在 Project 写锁内抓取渲染快照；昂贵离线渲染不占用编辑锁。"""
    with project._lock:
        if not (0 <= int(track_index) < len(project.score.tracks)):
            raise HTTPException(404, f"轨道不存在：{track_index}（共 {len(project.score.tracks)} 轨）")
        score = copy.deepcopy(project.score)
        name = score.tracks[int(track_index)].name
        token = _render_guard_token(score, int(track_index))
    return SimpleNamespace(root=project.root, score=score), token, name


def register(app: FastAPI) -> None:
    from . import fast_render
    fast_render.register(app)

    def st() -> WebState:
        return app.state.tsov

    def _project_and_track(name: str, index: int):
        proj = st().get_project(name)
        with proj._lock:
            if not (0 <= int(index) < len(proj.score.tracks)):
                raise HTTPException(404, f"轨道不存在：{index}（共 {len(proj.score.tracks)} 轨）")
            return proj, proj.score.tracks[int(index)]

    def _playback_snapshot(name: str) -> tuple[bool, int]:
        try:
            state = st().live.state()
            if not state.get("ok"):
                return False, 0
            return bool(state.get("playing")), int(state.get("playhead", 0) or 0)
        except Exception:  # noqa: BLE001
            return False, 0

    def _stop_live_for_freeze(name: str) -> None:
        """冻结/解冻前仅停播，保留热态 sidecar；谱面落盘后由 graph_patch 原地热替换单轨源。"""
        try:
            st().live.stop(name)
        except Exception:  # noqa: BLE001
            pass

    @app.get("/api/projects/{name}/freeze")
    def freeze_info(name: str, track: int = Query(...)) -> dict:
        proj, tr = _project_and_track(name, track)
        store = StemStore(proj.root)
        status = freeze_state(tr, proj.score, store, int(st().engine().samplerate))
        return {"ok": True, "track": int(track), "name": tr.name, **status,
                "freeze": dict(tr.freeze) if tr.freeze else None}

    @app.post("/api/projects/{name}/freeze")
    def freeze(name: str, body: FreezeIn) -> dict:
        proj, _tr = _project_and_track(name, body.track)
        with proj._lock:
            tr = proj.score.tracks[int(body.track)]
            if tr.freeze and not body.force:
                raise HTTPException(409, {"error": f"轨道「{tr.name}」已冻结（重冻需 force=true）",
                                          "state": "frozen", "freeze": dict(tr.freeze)})
            render_project, guard_token, track_name = _freeze_render_snapshot(proj, body.track)
        was_playing, playhead = _playback_snapshot(name)
        _stop_live_for_freeze(name)

        try:
            meta = render_freeze_asset(
                render_project, body.track, samplerate=int(st().engine().samplerate),
                store=StemStore(proj.root),
            )
        except FreezeError as exc:
            raise HTTPException(400, {"error": str(exc), "state": "error", "track": body.track}) from exc
        except Exception as exc:  # noqa: BLE001 —— 插件/采样库失败转结构化错误，不留在裸 500
            raise HTTPException(400, {
                "error": f"冻结渲染失败：{type(exc).__name__}: {exc}",
                "state": "error", "track": body.track,
            }) from exc

        with proj._lock:
            if body.track >= len(proj.score.tracks) or _render_guard_token(proj.score, body.track) != guard_token:
                raise HTTPException(409, {
                    "error": f"冻结「{track_name}」期间工程内容已修改；已保留手改，请重新冻结",
                    "state": "conflict", "track": body.track,
                })
            batch = EditBatch("冻结轨道")
            batch.add("freeze_track", track=int(body.track), value={**meta, "force": bool(body.force)})
            result = proj.apply_batch(batch, f"冻结轨道：{track_name}")
            if not result.get("ok"):
                raise HTTPException(400, {
                    "error": "冻结状态写入被拒：" + "；".join(result.get("errors") or []),
                    "state": "error", "track": body.track,
                })
            frozen_track = proj.score.tracks[int(body.track)]
            frozen_meta = dict(frozen_track.freeze or {})
        st().bus.publish(name, "state_updated", project_state(proj))
        resumed = False
        if was_playing:
            try:
                st().live.play(proj, start=float(playhead) / float(st().engine().samplerate))
                resumed = True
            except Exception:  # noqa: BLE001 —— 恢复失败不回滚冻结，前端提示手动按播放
                resumed = False
        return {
            "ok": True,
            "state": "frozen",
            "track": int(body.track),
            "name": frozen_track.name,
            "freeze": frozen_meta,
            "was_playing": was_playing,
            "resumed": resumed,
            "playhead_samples": playhead,
        }

    @app.post("/api/projects/{name}/unfreeze")
    def unfreeze(name: str, body: UnfreezeIn) -> dict:
        proj, tr = _project_and_track(name, body.track)
        if not tr.freeze:
            raise HTTPException(409, {"error": f"轨道「{tr.name}」未冻结", "state": "unfrozen"})
        was_playing, playhead = _playback_snapshot(name)
        _stop_live_for_freeze(name)
        batch = EditBatch("解冻轨道")
        batch.add("unfreeze_track", track=int(body.track))
        result = proj.apply_batch(batch, f"解冻轨道：{tr.name}")
        if not result.get("ok"):
            raise HTTPException(400, {
                "error": "解冻被拒：" + "；".join(result.get("errors") or []),
                "state": "frozen", "track": body.track,
            })
        st().bus.publish(name, "state_updated", project_state(proj))
        resumed = False
        if was_playing:
            try:
                st().live.play(proj, start=float(playhead) / float(st().engine().samplerate))
                resumed = True
            except Exception:  # noqa: BLE001
                resumed = False
        return {
            "ok": True,
            "state": "unfrozen",
            "track": int(body.track),
            "name": tr.name,
            "was_playing": was_playing,
            "resumed": resumed,
            "playhead_samples": playhead,
        }

    @app.post("/api/projects/{name}/freeze/batch")
    def freeze_batch(name: str, body: dict | None = None) -> dict:
        """P149：多轨 freeze / unfreeze；所有谱面状态经单个 EditBatch 事务提交。"""
        proj = st().get_project(name)
        b = body or {}
        action = str(b.get("action") or "").strip().lower()
        if action not in {"freeze", "unfreeze"}:
            raise HTTPException(400, "action 必须是 freeze 或 unfreeze")
        raw_tracks = b.get("tracks")
        if not isinstance(raw_tracks, list) or not raw_tracks:
            raise HTTPException(400, "tracks 必须是非空轨道索引列表")
        force = b.get("force", False)
        if not isinstance(force, bool):
            raise HTTPException(400, "force 必须是布尔值")

        failed: list[dict] = []
        skipped: list[dict] = []
        targets: list[int] = []
        seen: set[int] = set()
        with proj._lock:
            track_count = len(proj.score.tracks)
        for raw in raw_tracks:
            if type(raw) is not int:
                failed.append({"track": raw, "error": "轨道索引必须是整数"})
                continue
            if raw in seen:
                skipped.append({"track": raw, "error": "重复轨道索引"})
                continue
            seen.add(raw)
            if not (0 <= raw < track_count):
                failed.append({"track": raw, "error": f"轨道不存在：{raw}（共 {track_count} 轨）"})
                continue
            targets.append(raw)

        if action == "freeze":
            candidates: list[int] = []
            with proj._lock:
                snapshot = SimpleNamespace(root=proj.root, score=copy.deepcopy(proj.score))
                for index in targets:
                    if index >= len(proj.score.tracks):
                        failed.append({"track": index, "error": "轨道在操作期间已移除"})
                        continue
                    tr = proj.score.tracks[index]
                    if tr.freeze and not force:
                        skipped.append({"track": index, "name": tr.name, "error": "已冻结；需要 force=true 才重冻"})
                    else:
                        candidates.append(index)
            if not candidates:
                return {"ok": not failed, "action": action, "targets": targets,
                        "completed": [], "skipped": skipped, "failed": failed,
                        "was_playing": False, "resumed": False, "state": project_state(proj)}

            was_playing, playhead = _playback_snapshot(name)
            _stop_live_for_freeze(name)
            rendered: list[dict] = []
            sr = int(st().engine().samplerate)
            for index in candidates:
                try:
                    token = _render_guard_token(snapshot.score, index)
                    track_name = snapshot.score.tracks[index].name
                    with proj._lock:
                        if (index >= len(proj.score.tracks)
                                or _render_guard_token(proj.score, index) != token):
                            failed.append({"track": index, "name": track_name,
                                           "error": "操作期间工程内容已修改，已跳过"})
                            continue
                    meta = render_freeze_asset(
                        snapshot, index, samplerate=sr, store=StemStore(proj.root),
                    )
                    rendered.append({"track": index, "name": track_name,
                                     "token": token, "meta": meta})
                except HTTPException as exc:
                    failed.append({"track": index, "error": str(exc.detail)})
                except Exception as exc:  # noqa: BLE001 —— 记录单轨失败后继续处理其它轨
                    failed.append({"track": index, "error": f"{type(exc).__name__}: {exc}"})

            completed: list[dict] = []
            applied_any = False
            with proj._lock:
                ready: list[dict] = []
                for item in rendered:
                    index = item["track"]
                    if index >= len(proj.score.tracks) or _render_guard_token(proj.score, index) != item["token"]:
                        failed.append({"track": index, "name": item["name"],
                                       "error": "渲染期间工程内容已修改；已保留手改，请重新冻结"})
                    else:
                        ready.append(item)
                if ready:
                    batch = EditBatch("批量冻结轨道")
                    for item in ready:
                        batch.add("freeze_track", track=item["track"],
                                  value={**item["meta"], "force": force})
                    result = proj.apply_batch(batch, f"批量冻结轨道（{len(ready)} 轨）")
                    for item in ready:
                        index = item["track"]
                        current = proj.score.tracks[index]
                        freeze = dict(current.freeze or {})
                        if freeze.get("asset_id") == item["meta"].get("asset_id"):
                            completed.append({"track": index, "name": current.name,
                                              "state": "frozen", "asset_id": freeze.get("asset_id")})
                            applied_any = True
                        else:
                            detail = "；".join(result.get("errors") or []) or "冻结状态未应用"
                            failed.append({"track": index, "name": current.name, "error": detail})
            if applied_any:
                st().bus.publish(name, "state_updated", project_state(proj))
            resumed = False
            if was_playing and not failed and applied_any:
                try:
                    st().live.play(proj, start=float(playhead) / float(sr))
                    resumed = True
                except Exception:  # noqa: BLE001
                    resumed = False
            return {"ok": not failed, "action": action, "targets": targets,
                    "completed": completed, "skipped": skipped, "failed": failed,
                    "was_playing": was_playing, "resumed": resumed,
                    "state": project_state(proj)}

        # unfreeze 不渲染；仍在 EditBatch 前做写锁内 token 核对，防止编号重排后操作到别轨。
        candidates = []
        with proj._lock:
            for index in targets:
                if index >= len(proj.score.tracks):
                    failed.append({"track": index, "error": "轨道在操作期间已移除"})
                    continue
                tr = proj.score.tracks[index]
                if not tr.freeze:
                    skipped.append({"track": index, "name": tr.name, "error": "未冻结"})
                    continue
                candidates.append({"track": index, "name": tr.name,
                                   "token": _render_guard_token(proj.score, index)})
        if not candidates:
            return {"ok": not failed, "action": action, "targets": targets,
                    "completed": [], "skipped": skipped, "failed": failed,
                    "was_playing": False, "resumed": False, "state": project_state(proj)}

        was_playing, playhead = _playback_snapshot(name)
        _stop_live_for_freeze(name)
        completed = []
        applied_any = False
        sr = int(st().engine().samplerate)
        with proj._lock:
            ready = []
            for item in candidates:
                index = item["track"]
                if index >= len(proj.score.tracks) or _render_guard_token(proj.score, index) != item["token"]:
                    failed.append({"track": index, "name": item["name"],
                                   "error": "操作期间工程内容已修改；已跳过"})
                elif not proj.score.tracks[index].freeze:
                    skipped.append({"track": index, "name": item["name"], "error": "已被解冻，跳过"})
                else:
                    ready.append(item)
            if ready:
                batch = EditBatch("批量解冻轨道")
                for item in ready:
                    batch.add("unfreeze_track", track=item["track"])
                result = proj.apply_batch(batch, f"批量解冻轨道（{len(ready)} 轨）")
                for item in ready:
                    index = item["track"]
                    current = proj.score.tracks[index]
                    if current.freeze is None:
                        completed.append({"track": index, "name": current.name, "state": "unfrozen"})
                        applied_any = True
                    else:
                        detail = "；".join(result.get("errors") or []) or "解冻状态未应用"
                        failed.append({"track": index, "name": current.name, "error": detail})
        if applied_any:
            st().bus.publish(name, "state_updated", project_state(proj))
        resumed = False
        if was_playing and not failed and applied_any:
            try:
                st().live.play(proj, start=float(playhead) / float(sr))
                resumed = True
            except Exception:  # noqa: BLE001
                resumed = False
        return {"ok": not failed, "action": action, "targets": targets,
                "completed": completed, "skipped": skipped, "failed": failed,
                "was_playing": was_playing, "resumed": resumed,
                "state": project_state(proj)}

    @app.post("/api/projects/{name}/freeze/repair-stale")
    def repair_stale_freezes(name: str) -> dict:
        """ADR-0031：一键重冻本工程全部过期/缺失冻结轨（走 EditBatch 命令层）。"""
        proj = st().get_project(name)
        sr = int(st().engine().samplerate)
        store = StemStore(proj.root)
        stale_indices = [
            idx
            for idx, tr in enumerate(proj.score.tracks)
            if getattr(tr, "freeze", None)
            and freeze_state(tr, proj.score, store, sr).get("state") != "frozen"
        ]
        if not stale_indices:
            return {
                "ok": True,
                "repaired": [],
                "failed": [],
                "was_playing": False,
                "resumed": False,
                "state": project_state(proj),
            }
        was_playing, playhead = _playback_snapshot(name)
        _stop_live_for_freeze(name)
        rendered: list[tuple[int, str, dict]] = []
        failed: list[dict] = []
        for idx in stale_indices:
            tr = proj.score.tracks[idx]
            try:
                meta = render_freeze_asset(proj, idx, samplerate=sr, store=store)
                rendered.append((idx, tr.name, meta))
            except Exception as exc:  # noqa: BLE001
                failed.append({
                    "track": idx,
                    "name": tr.name,
                    "error": f"{type(exc).__name__}: {exc}",
                })
        repaired: list[dict] = []
        if rendered:
            batch = EditBatch("重冻过期冻结轨")
            for idx, _tname, meta in rendered:
                batch.add("freeze_track", track=int(idx), value={**meta, "force": True})
            result = proj.apply_batch(batch, f"重冻过期冻结轨（{len(rendered)} 轨）")
            if not result.get("ok"):
                raise HTTPException(400, {
                    "error": "重冻状态写入被拒：" + "；".join(result.get("errors") or []),
                    "failed": failed,
                })
            for idx, tname, meta in rendered:
                repaired.append({"track": idx, "name": tname, "asset_id": meta["asset_id"]})
        st().bus.publish(name, "state_updated", project_state(proj))
        resumed = False
        if was_playing and not failed:
            try:
                st().live.play(proj, start=float(playhead) / float(sr))
                resumed = True
            except Exception:  # noqa: BLE001
                resumed = False
        return {
            "ok": len(failed) == 0,
            "repaired": repaired,
            "failed": failed,
            "was_playing": was_playing,
            "resumed": resumed,
            "state": project_state(proj),
        }
