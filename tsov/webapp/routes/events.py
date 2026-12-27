"""SSE 事件流域路由（F5 自 tsov/web.py 拆出）。

心跳间隔经 `config.SSE_HEARTBEAT_SEC` 动态读取（测试打桩点）。
"""

from __future__ import annotations

import asyncio
import json
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

from .. import config
from ..helpers import project_state
from ..state import WebState


def register(app: FastAPI) -> None:
    def st() -> WebState:
        return app.state.tsov

    @app.get("/api/projects/{name}/events")
    async def events(name: str, request: Request, close_after: int | None = None) -> StreamingResponse:
        """SSE 事件流。close_after=N：产出 N 帧后正常收流（测试用；浏览器缺省无限流）。"""
        state = st()
        if not state.project_exists(name):
            raise HTTPException(404, f"工程不存在：{name!r}")
        score_file = state.project_root(name) / "score.json"
        sub = state.bus.subscribe(name)

        def external_update(previous):
            # External MCP edits do not publish to this process's EventBus.
            # Only stat the subscribed file. Never activate a background tab's editor.
            try:
                stamp = score_file.stat().st_mtime_ns
                if stamp == previous:
                    return previous, None
                project = state.get_project(name, activate=False)
                return stamp, project_state(project)
            except (OSError, HTTPException):
                return previous, None

        async def gen():
            frames = 0
            try:
                yield ": connected\n\n"
                with state.projects_lock:
                    cached = state.projects.get(name)
                stamp = getattr(cached, "_disk_mtime", None)
                if stamp is None:
                    try:
                        stamp = score_file.stat().st_mtime_ns
                    except OSError:
                        return
                interval = min(1.0, config.SSE_HEARTBEAT_SEC)
                probe = time.monotonic() + interval
                heartbeat = time.monotonic() + config.SSE_HEARTBEAT_SEC
                while True:
                    if await request.is_disconnected():
                        break
                    msg = None
                    if time.monotonic() >= probe:
                        stamp, data = await asyncio.to_thread(external_update, stamp)
                        probe = time.monotonic() + interval
                        if data is not None:
                            msg = {"event": "state_updated", "data": data}
                    if msg is None:
                        wait = min(probe, heartbeat) - time.monotonic()
                        if wait > 0:
                            try:
                                msg = await asyncio.wait_for(sub.queue.get(), timeout=wait)
                            except asyncio.TimeoutError:
                                continue
                    if msg is None:
                        yield ": ping\n\n"
                    else:
                        if msg["event"] == "state_updated":
                            with state.projects_lock:
                                cached = state.projects.get(name)
                            stamp = getattr(cached, "_disk_mtime", stamp)
                        yield (
                            f"event: {msg['event']}\n"
                            f"data: {json.dumps(msg['data'], ensure_ascii=False)}\n\n"
                        )
                    heartbeat = time.monotonic() + config.SSE_HEARTBEAT_SEC
                    frames += 1
                    if close_after is not None and frames >= close_after:
                        break
            finally:
                state.bus.unsubscribe(name, sub)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )
