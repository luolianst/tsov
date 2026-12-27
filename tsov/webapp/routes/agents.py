"""工程上下文（agents.md 双层）路由（M-V8 E4 段1 · Q1.5/Q15）。

- GET  /agents       → 工程 agents.md + 全局 agents-user.md 现状（「AI」页签展示用）
- POST /agents/sync  → 仅重生成工程状态摘要块
- POST /agents/context → 追加历史、生成收尾候选、逐项确认

写路径 = 本路由：UI 按钮与外部 agent 同径（ADR-0017 共享动作路径）。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException

from ... import agents as agents_mod
from ..state import WebState


def _read(p: Path) -> str | None:
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return None


def register(app: FastAPI) -> None:
    def st() -> WebState:
        return app.state.tsov

    @app.get("/api/projects/{name}/agents")
    def agents_get(name: str) -> dict:
        """工程上下文现状：工程 agents.md + 全局 agents-user.md 内容/路径。"""
        proj = st().get_project(name)
        up = agents_mod.user_agents_path()
        return {
            **agents_mod.context_read(proj.root),
            "project_file": str(proj.root / agents_mod.FILE),
            "user_file": str(up),
            "user_md": _read(up),
        }

    @app.post("/api/projects/{name}/agents/sync")
    def agents_sync(name: str) -> dict:
        """刷新工程摘要，全局偏好只报告状态。"""
        proj = st().get_project(name)
        result = agents_context(name, {"action": "sync", "version": agents_mod.context_read(proj.root)["version"]})
        return {"ok": True, "project": result["summary"],
                "user": {"created": False, "exists": agents_mod.user_agents_path().is_file()}}

    @app.post("/api/projects/{name}/agents/context")
    def agents_context(name: str, body: dict) -> dict:
        try:
            return agents_mod.context_action(st().get_project(name), body)
        except agents_mod.ContextConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
