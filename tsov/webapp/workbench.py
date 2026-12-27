"""Per-host workbench controls. Web chat binds its own project, MCP verifies its root."""
from __future__ import annotations

import os
import re
import threading
import time

from fastapi import HTTPException
from fastapi.responses import FileResponse

from ..agent.workbench import validate
from .audition import CACHE, audition
from .helpers import project_state, score_duration
from .record import _recorder


def register(app):
    state = app.state.tsov
    selections = {}
    lock = threading.RLock()

    @app.post("/api/projects/{name}/workbench/selection")
    def selection(name: str, body: dict):
        if not state.project_exists(name):
            raise HTTPException(404, "工程不存在")
        track, indices = body.get("track"), body.get("indices")
        if (type(track) is not int or track < 0 or not isinstance(indices, list)
                or len(indices) > 256 or any(type(i) is not int or i < 0 for i in indices)):
            raise HTTPException(400, "无效选区")
        selections[name] = (time.monotonic(), track, indices)
        return {"ok": True}

    def run(name, data):
        action = data["action"]
        if action != "status":
            validate(data)
        if action == "audition":
            return audition(state.get_project(name), state.engine(), data)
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
                snapshot = live.state() if here else {}
                rate = snapshot.get("sampleRate") or status["sample_rate"]
                position = None
                if "playhead" in snapshot:
                    position = max(0, snapshot["playhead"] - (snapshot.get("outputLatencySamples") or 0)) / rate
                sel = selections.get(name)
                age = time.monotonic() - sel[0] if sel else None
                recording = (_recorder.project == name and bool(record_status(name)["recording"]))
                return {"project": name, "playing": here and status["playing"], "position": position,
                        "recording": recording, "selection": None if age is None or age > 60 else
                        {"track": sel[1], "indices": sel[2], "age_seconds": round(age, 2)}}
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
            return run(name, {**body, "action": "audition"})
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/projects/{name}/workbench/audition/{file}")
    def clip(name: str, file: str):
        root = state.project_root(name).resolve()
        path = root / CACHE / file
        if (not re.fullmatch(r"[0-9a-f]{32}\.wav", file) or not path.is_file()
                or not path.resolve().is_relative_to(root)):
            raise HTTPException(404, "回听片段不存在")
        return FileResponse(path, media_type="audio/wav")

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
