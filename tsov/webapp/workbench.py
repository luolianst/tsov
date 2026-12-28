"""Per-host workbench controls. Web chat binds its own project, MCP verifies its root."""
from __future__ import annotations

import os
import re
import threading
import time
import math

from fastapi import HTTPException
from fastapi.responses import FileResponse

from ..agent.workbench import validate
from .audition import CACHE, audition
from .audition_history import (list_auditions, resolve_history_audio,
                               touch_temporary_audition)
from .helpers import project_state, score_duration
from .record import _recorder


def register(app):
    from . import track_compare
    from .selection import Selections
    selections = Selections()
    state = app.state.tsov
    contexts = {}
    lock = threading.RLock()
    context_ttl = 15.0

    @app.post("/api/projects/{name}/workbench/selection")
    def selection(name: str, body: dict):
        if not state.project_exists(name):
            raise HTTPException(404, "工程不存在")
        client_id = body.get("client_id")
        if client_id is None:
            # Compatibility for the pre-P161 endpoint and its existing tests.
            client_id = "legacy:" + name
        if (not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", client_id)):
            raise HTTPException(400, "无效工作台标识")
        active_flag = body.get("active", True)
        if type(active_flag) is not bool:
            raise HTTPException(400, "无效工作台活动标记")
        if active_flag is False:
            with lock:
                contexts.pop(client_id, None)
            return {"ok": True, "active": False}
        allowed = {"client_id", "active", "project_revision", "project_version", "selected_track",
                   "selected_tracks", "selection", "part_selection", "track", "indices", "playhead",
                   "playing", "loop", "loop_on", "visible_range", "view", "view_mode", "single_track", "tool"}
        if body.keys() - allowed:
            raise HTTPException(400, "工作台状态含未知字段")
        try:
            project = state.get_project(name, activate=False)
        except Exception as exc:
            raise HTTPException(404, "工程不存在") from exc
        revision = int(getattr(project, "_rev", 0) or 0)
        version = f"{int(getattr(project, '_disk_mtime', 0) or 0)}:{revision}"
        supplied_revision = body.get("project_revision")
        supplied_version = body.get("project_version")
        if supplied_revision is not None and (type(supplied_revision) is not int or supplied_revision < 0):
            raise HTTPException(400, "无效工程版本")
        if supplied_version is not None and (not isinstance(supplied_version, str) or len(supplied_version) > 80):
            raise HTTPException(400, "无效工程版本")
        if ((supplied_revision is not None and supplied_revision != revision)
                or (supplied_version is not None and supplied_version != version)):
            raise HTTPException(409, "工程内容已变化，请重新确认选区")
        if client_id.startswith("legacy:") and supplied_revision is None and supplied_version is None:
            supplied_revision, supplied_version = revision, version

        tracks = project.score.tracks
        selected_track = body.get("selected_track")
        raw_selection = body.get("selection")
        if raw_selection is None and ("track" in body or "indices" in body):
            raw_selection = {"track": body.get("track"), "indices": body.get("indices")}
        if raw_selection is None:
            raw_selection = {"track": selected_track if type(selected_track) is int else 0, "indices": []}
        if not isinstance(raw_selection, dict):
            raise HTTPException(400, "无效音符选区")
        track, indices = raw_selection.get("track"), raw_selection.get("indices", [])
        if selected_track is None:
            selected_track = track
        if (type(track) is not int or not 0 <= track < len(tracks)
                or type(selected_track) is not int or not 0 <= selected_track < len(tracks)
                or track != selected_track or not isinstance(indices, list) or len(indices) > 256
                or any(type(i) is not int or i < 0 or i >= len(tracks[track].notes) for i in indices)):
            raise HTTPException(400, "无效音符选区")
        indices = list(dict.fromkeys(indices))
        selected_tracks = body.get("selected_tracks", [selected_track])
        if (not isinstance(selected_tracks, list) or len(selected_tracks) > len(tracks)
                or any(type(i) is not int or not 0 <= i < len(tracks) for i in selected_tracks)):
            raise HTTPException(400, "无效轨道选择")
        if selected_track not in selected_tracks:
            selected_tracks = [*selected_tracks, selected_track]

        part_selection = body.get("part_selection")
        if part_selection is not None:
            if not isinstance(part_selection, dict):
                raise HTTPException(400, "无效片段选区")
            part_track = part_selection.get("track")
            ids = part_selection.get("ids")
            primary_id = part_selection.get("primary_id")
            part_version = part_selection.get("content_version")
            if (part_selection.get("project", name) != name or type(part_track) is not int
                    or not 0 <= part_track < len(tracks) or not isinstance(ids, list) or not ids or len(ids) > 64
                    or part_track != selected_track
                    or any(not isinstance(x, str) or not x or len(x) > 160 for x in ids)
                    or len(set(ids)) != len(ids) or primary_id not in ids
                    or not isinstance(part_version, str) or not part_version or len(part_version) > 160
                    or part_selection.get("project_revision", supplied_revision) != revision
                    or part_selection.get("project_version", supplied_version) != version):
                raise HTTPException(400, "无效或过期片段选区")
            part_selection = {"track": part_track, "ids": ids[:], "primary_id": primary_id,
                              "content_version": part_version, "project_revision": revision,
                              "project_version": version}

        playhead = body.get("playhead", 0.0)
        if (type(playhead) not in (int, float) or not math.isfinite(playhead) or not 0 <= playhead <= 86400):
            raise HTTPException(400, "无效播放头位置")
        playing = body.get("playing", False)
        if type(playing) is not bool:
            raise HTTPException(400, "无效播放状态")
        loop_on = body.get("loop_on", False)
        if type(loop_on) is not bool:
            raise HTTPException(400, "无效循环状态")
        loop = body.get("loop")
        if loop is not None and (not isinstance(loop, dict) or type(loop.get("start")) not in (int, float)
                                 or type(loop.get("end")) not in (int, float)
                                 or not math.isfinite(loop["start"]) or not math.isfinite(loop["end"])
                                 or loop["start"] < 0 or loop["end"] <= loop["start"]):
            raise HTTPException(400, "无效循环区间")
        visible_range = body.get("visible_range")
        if visible_range is not None and (not isinstance(visible_range, dict)
                or type(visible_range.get("start")) not in (int, float)
                or type(visible_range.get("end")) not in (int, float)
                or not math.isfinite(visible_range["start"]) or not math.isfinite(visible_range["end"])
                or visible_range["start"] < 0 or visible_range["end"] <= visible_range["start"]):
            raise HTTPException(400, "无效可见范围")
        view = body.get("view") or {}
        if not isinstance(view, dict):
            raise HTTPException(400, "无效视图状态")
        context = {
            "client_id": client_id, "project": name, "updated_at": time.monotonic(),
            "project_revision": revision if supplied_revision is None else supplied_revision,
            "project_version": version if supplied_version is None else supplied_version,
            "selected_track": selected_track, "selected_tracks": list(dict.fromkeys(selected_tracks)),
            "selection": {"track": track, "indices": indices}, "part_selection": part_selection,
            "playhead": float(playhead), "playing": playing,
            "loop": dict(loop) if loop else None, "loop_on": loop_on,
            "visible_range": dict(visible_range) if visible_range else None,
            "view": {k: view[k] for k in ("scrollSec", "pxPerSec", "midiTop", "pxPerSemi")
                     if k in view and type(view[k]) in (int, float) and math.isfinite(view[k])},
            "view_mode": body.get("view_mode") if body.get("view_mode") in ("lanes", "single") else "lanes",
            "single_track": body.get("single_track") if type(body.get("single_track")) is int else None,
            "tool": str(body.get("tool") or "smart")[:32],
        }
        with lock:
            contexts[client_id] = context
        return {"ok": True}

    @app.post("/api/projects/{name}/compare")
    def compare_tracks(name: str, body: dict):
        try:
            return track_compare.compare(state, name, body, source="user")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    def run(name, data):
        action = data["action"]
        if action == "note_selection":
            return selections.run(state, name, data)
        if action in track_compare.ACTIONS:
            return track_compare.compare(state, name, data)
        if action != "status":
            validate(data)
        if action == "highlight_notes":
            project = state.get_project(name, activate=False)
            revision = int(getattr(project, "_rev", 0) or 0)
            version = f"{int(getattr(project, '_disk_mtime', 0) or 0)}:{revision}"
            if data["project_version"] != version:
                raise HTTPException(409, "工程内容已变化，请重新读取工作台状态")
            ti = data["track"]
            indices = list(dict.fromkeys(data["indices"]))
            if ti >= len(project.score.tracks) or any(i >= len(project.score.tracks[ti].notes) for i in indices):
                raise HTTPException(400, "高亮目标超出当前音符范围")
            state.bus.publish(name, "highlight_notes", {
                "project": name, "project_version": version, "track": ti, "indices": indices,
            })
            return {"ok": True, "project": name, "track": ti, "indices": indices,
                    "project_version": version}
        if action == "audition":
            return audition(state.get_project(name), state.engine(), data)
        if action == "audition_history":
            return list_auditions(
                state.get_project(name),
                query=data.get("query", ""),
                source=data.get("source"),
                track=data.get("track"),
                limit=data.get("limit", 100),
                offset=data.get("offset", 0),
            )
        start_record, stop_record, record_status = state.record_commands
        live = state.live
        with lock:
            status = live.status()
            here = status["project"] == name
            if action not in ("status", "stop_recording") and status["playing"] and not here:
                raise HTTPException(409, "其他工程正在播放")
            if action in ("pause", "stop", "seek") and not here:
                raise HTTPException(409, "请先播放目标工程")
            if action == "status":
                include = data.get("include", [])
                details = {"loop", "view", "edit_mode", "notes", "automation", "instrument"}
                if (set(data) - {"action", "include"} or not isinstance(include, list)
                        or any(not isinstance(x, str) or x not in details for x in include)):
                    raise HTTPException(400, "无效状态详情字段")
                now = time.monotonic()
                with lock:
                    for client_id, context in list(contexts.items()):
                        if now - context["updated_at"] > context_ttl:
                            contexts.pop(client_id, None)
                    active = [dict(x) for x in contexts.values()]
                if not active:
                    return {"available": False, "reason": "no_active_workbench",
                            "message": "没有可确认来源的活动工作台状态"}
                if len(active) != 1:
                    return {"available": False, "reason": "multiple_workbenches",
                            "message": "同时有多个活动工作台，无法判断要读取哪一个", "window_count": len(active)}
                ctx = active[0]
                if ctx["project"] != name:
                    return {"available": False, "reason": "different_project",
                            "message": "活动工作台当前打开的是其他工程"}
                project = state.projects.get(name)
                if project is None:
                    return {"available": False, "reason": "project_unloaded",
                            "message": "当前工程尚未载入工作台"}
                current_rev = int(getattr(project, "_rev", 0) or 0)
                current_version = f"{int(getattr(project, '_disk_mtime', 0) or 0)}:{current_rev}"
                if (ctx["project_revision"] != current_rev or ctx["project_version"] != current_version):
                    stale_snapshot = live.state() if here else {}
                    stale_rate = stale_snapshot.get("sampleRate") or status.get("sample_rate") or 44100
                    stale_position = ctx["playhead"]
                    if "playhead" in stale_snapshot:
                        stale_position = max(0, stale_snapshot["playhead"] -
                                             (stale_snapshot.get("outputLatencySamples") or 0)) / stale_rate
                    stale_recording = (_recorder.project == name and bool(record_status(name)["recording"]))
                    return {"available": False, "reason": "stale_workbench_state",
                            "message": "工作台状态对应旧内容，请刷新或重新选择", "project": name,
                            "project_revision": current_rev, "project_version": current_version,
                            "playing": bool(here and status.get("playing")),
                            "playhead": {"seconds": round(float(stale_position), 6),
                                         "playing": bool(here and status.get("playing"))},
                            "recording": stale_recording}
                snapshot = live.state() if here else {}
                rate = snapshot.get("sampleRate") or status.get("sample_rate") or 44100
                position = ctx["playhead"]
                if "playhead" in snapshot:
                    position = max(0, snapshot["playhead"] - (snapshot.get("outputLatencySamples") or 0)) / rate
                playing = bool(here and status.get("playing")) or ctx["playing"]
                recording = (_recorder.project == name and bool(record_status(name)["recording"]))
                ti = ctx["selected_track"]
                with project._lock:
                    track = project.score.tracks[ti]
                    selection_value = {"track": ctx["selection"]["track"],
                                       "indices": ctx["selection"]["indices"][:],
                                       "note_count": len(ctx["selection"]["indices"])}
                    if ctx["part_selection"]:
                        selection_value["parts"] = dict(ctx["part_selection"])
                        selection_value["part_count"] = len(ctx["part_selection"]["ids"])
                    result = {
                        "available": True, "project": name, "project_revision": current_rev,
                        "project_version": current_version,
                        "selected_track": {"index": ti, "name": track.name},
                        "selected_tracks": [{"index": i, "name": project.score.tracks[i].name}
                                            for i in ctx["selected_tracks"]],
                        "playhead": {"seconds": round(float(position), 6), "playing": playing},
                        "recording": recording,
                        "selection": selection_value if selection_value["note_count"] or ctx["part_selection"] else None,
                    }
                    if "loop" in include:
                        result["loop"] = {"enabled": ctx["loop_on"], "range": ctx["loop"]}
                    if "view" in include:
                        result["view"] = {"visible_range": ctx["visible_range"], **ctx["view"]}
                    if "edit_mode" in include:
                        result["edit_mode"] = {"view": ctx["view_mode"], "single_track": ctx["single_track"],
                                                "tool": ctx["tool"]}
                    if "notes" in include:
                        notes = []
                        for index in ctx["selection"]["indices"]:
                            n = track.notes[index]
                            notes.append({"index": index, "start": n.start, "end": n.end,
                                          "pitch_midi": n.pitch_midi, "velocity": n.velocity})
                        result["notes"] = notes
                        if ctx["part_selection"]:
                            parts = {p.id: p for p in (track.parts or [])}
                            result["selected_parts"] = [
                                {"id": part_id, "start": parts[part_id].start, "length": parts[part_id].length,
                                 "notes": [n.to_dict() for n in parts[part_id].notes[:256]]}
                                for part_id in ctx["part_selection"]["ids"] if part_id in parts]
                    if "automation" in include:
                        result["automation"] = {"track": ti, "curves": dict(track.automation),
                                                 "lanes": list(track.lanes or [])}
                    if "instrument" in include:
                        instrument = track.instrument
                        result["instrument"] = {"backend": instrument.backend, "program": instrument.program,
                                                 "volume": instrument.volume, "params": dict(instrument.params),
                                                 "source_id": instrument.source_id,
                                                 "effects": [{"type": e.type, "params": dict(e.params)}
                                                             for e in instrument.effects],
                                                 "preset_kind": (instrument.preset or {}).get("kind")}
                return result
            if action == "start_recording":
                result = start_record(name, {})
                state.bus.publish(name, "agent_record", {"active": True})
                return {"recording": result["recording"], "mode": result.get("mode")}
            if action == "stop_recording":
                if _recorder.project != name:
                    raise HTTPException(409, "本工程没有正在进行的录音")
                try:
                    result = stop_record(name, {"add_track": True})
                finally:
                    if not record_status(name)["recording"]:
                        state.bus.publish(name, "agent_record", {"active": False})
                return {k: result[k] for k in ("file", "seconds", "added")}
            if action in ("play", "play_range"):
                previous = state.projects.get(name)
                project = state.get_project(name)
                if data.get("start", 0) >= score_duration(project.score, project.root):
                    raise HTTPException(400, "起播位置超出工程")
                if previous is not project:
                    state.bus.publish(name, "state_updated", project_state(project))
                result = live.play(project, start=data.get("start", 0), until=data.get("end"))
                return {"ok": result["ok"], "start": result["start"], "end": data.get("end"),
                        "duration": result["duration"]}
            if action == "seek":
                result = live.seek(name, data["start"])
                if result.get("ok") and not status["playing"]:
                    state.bus.publish(name, "playback_pause", {"mode": "live", "playhead": data["start"]})
                return result
            if action == "pause":
                return live.pause(name)
            return live.stop(name)

    state.workbench = run

    @app.post("/api/projects/{name}/workbench/audition")
    def hear_changes(name: str, body: dict):
        try:
            data = {**body, "action": "audition"}
            validate(data)
            return audition(state.get_project(name), state.engine(), {**data, "_source": "user"})
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/projects/{name}/workbench/audition/{file}")
    def clip(name: str, file: str):
        root = state.project_root(name).resolve()
        path = root / CACHE / file
        project = state.get_project(name)
        if (not re.fullmatch(r"[0-9a-f]{32}\.wav", file)
                or not touch_temporary_audition(project, file) or not path.is_file()
                or not path.resolve().is_relative_to(root)):
            raise HTTPException(404, "回听片段不存在")
        return FileResponse(path, media_type="audio/wav")

    @app.get("/api/projects/{name}/audition-history")
    def audition_history(name: str, q: str = "", source: str | None = None,
                         track: int | None = None, limit: int = 100, offset: int = 0):
        if not state.project_exists(name):
            raise HTTPException(404, "工程不存在")
        try:
            return list_auditions(state.get_project(name, activate=False), query=q, source=source,
                                   track=track, limit=limit, offset=offset)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/projects/{name}/audition-history/audio/{file}")
    def audition_history_audio(name: str, file: str):
        if not state.project_exists(name):
            raise HTTPException(404, "工程不存在")
        path = resolve_history_audio(state.get_project(name, activate=False), file)
        if path is None:
            raise HTTPException(404, "试听历史音频不存在")
        media_type = "audio/mp4" if path.suffix.lower() == ".m4a" else "audio/wav"
        return FileResponse(path, media_type=media_type, headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/api/projects/{name}/workbench")
    def workbench(name: str, body: dict):
        if body.pop("root", None) != os.path.normcase(str(state.project_root(name).resolve())):
            raise HTTPException(409, "MCP 与工作台工程目录不匹配")
        if not state.project_exists(name):
            raise HTTPException(404, "工程不存在")
        try:
            if "action" not in body:
                raise ValueError("缺少工作台动作")
            return run(name, body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
