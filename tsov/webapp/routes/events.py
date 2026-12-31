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
from ..state_delta import state_update_event
from ..state import WebState


def register(app: FastAPI) -> None:
    def st() -> WebState:
        return app.state.tsov

    @app.get("/api/projects/{name}/events")
    async def events(
        name: str,
        request: Request,
        close_after: int | None = None,
        state_delta: bool = False,
        since: str | None = None,
    ) -> StreamingResponse:
        """SSE 事件流。close_after=N：产出 N 帧后正常收流（测试用；浏览器缺省无限流）。"""
        state = st()
        if not state.project_exists(name):
            raise HTTPException(404, f"工程不存在：{name!r}")
        score_file = state.project_root(name) / "score.json"
        sub = state.bus.subscribe(name)
        baseline = None
        initial_state = None
        if state_delta:
            # Subscribe first, then build the snapshot off-loop. Publications
            # during this read remain queued and are ordered against baseline.
            def read_baseline():
                return project_state(state.get_project(name, activate=False))

            try:
                baseline = await asyncio.to_thread(read_baseline)
            except BaseException:
                state.bus.unsubscribe(name, sub)
                raise
            if since != baseline.get("project_version"):
                # The subscriber's initial GET and this SSE connection raced,
                # or it reconnected after missing updates. Rebase with one full
                # event before sending any deltas.
                initial_state = baseline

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
            previous_state = baseline
            try:
                yield ": connected\n\n"
                if initial_state is not None:
                    yield (
                        "event: state_updated\n"
                        f"data: {json.dumps(initial_state, ensure_ascii=False)}\n\n"
                    )
                    frames += 1
                    if close_after is not None and frames >= close_after:
                        return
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
                    external = False
                    if time.monotonic() >= probe:
                        stamp, data = await asyncio.to_thread(external_update, stamp)
                        probe = time.monotonic() + interval
                        if data is not None:
                            external = True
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
                        encoded_data = None
                        if msg["event"] == "state_updated":
                            with state.projects_lock:
                                cached = state.projects.get(name)
                            stamp = getattr(cached, "_disk_mtime", stamp)
                        if state_delta and msg["event"] == "state_updated":
                            incoming = msg["data"]
                            update = await asyncio.to_thread(
                                state_update_event, previous_state, incoming, allow_version_reset=external,
                            )
                            if update is None:
                                continue
                            event, payload, encoded_data = update
                            msg = {"event": event, "data": payload}
                            previous_state = incoming
                        if encoded_data is None:
                            encoded_data = json.dumps(msg["data"], ensure_ascii=False)
                        yield (
                            f"event: {msg['event']}\n"
                            f"data: {encoded_data}\n\n"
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
