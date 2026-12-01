"""用户级 VST 预设卡 REST 路由（P100 · 与 MCP fx/inspect_fx 共享命令层路径 ADR-0017）。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from ...host.preset_apply import build_apply_card_batch, save_card_from_score
from ...preset_cards import PresetCardError, PresetCardLibrary
from ..helpers import project_state


class PresetCardApplyIn(BaseModel):
    card_id: str
    target: str = "track"
    track: int | None = None
    ref: str | None = None
    index: int | None = None
    source_id: str | None = None
    replace: bool = False


class PresetCardSaveIn(BaseModel):
    role: str = "effect"
    target: str = "track"
    track: int | None = None
    ref: str | None = None
    index: int | None = None
    name: str = ""
    card_id: str = ""
    tags: list[str] = Field(default_factory=list)
    notes: str = ""
    capture_state: bool = True


def register(app: FastAPI) -> None:
    def st():
        return app.state.tsov

    @app.get("/api/preset-cards")
    def list_preset_cards(
        q: str = "",
        role: str | None = None,
        plugin_cid: str | None = None,
        tag: str | None = None,
        limit: int = 100,
    ) -> dict:
        try:
            lib = PresetCardLibrary()
            cards = lib.list_cards(
                query=q, role=role, plugin_cid=plugin_cid, tag=tag, limit=limit
            )
            return {
                "root": str(lib.root),
                "count": len(cards),
                "cards": [c.summary_dict() for c in cards],
            }
        except PresetCardError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/preset-cards/{card_id}")
    def get_preset_card(card_id: str) -> dict:
        try:
            return {"card": PresetCardLibrary().get(card_id).to_dict()}
        except PresetCardError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.delete("/api/preset-cards/{card_id}")
    def delete_preset_card(card_id: str) -> dict:
        try:
            ok = PresetCardLibrary().delete_card(card_id)
            if not ok:
                raise HTTPException(404, f"预设卡不存在：{card_id!r}")
            return {"ok": True, "card_id": card_id}
        except PresetCardError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/projects/{name}/preset-cards/apply")
    def apply_preset_card(name: str, body: PresetCardApplyIn) -> dict:
        state = st()
        proj = state.get_project(name)
        try:
            batch, card, _is_append = build_apply_card_batch(
                proj.score,
                body.card_id,
                target=body.target,
                track=body.track,
                ref=body.ref,
                index=body.index,
                source_id=body.source_id,
                replace=body.replace,
            )
            res = proj.apply_batch(
                batch,
                commit_message=f"应用预设卡：{card.name}",
                source="user",
            )
        except (PresetCardError, ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if not res.get("ok"):
            raise HTTPException(400, "；".join(res.get("errors") or ["应用预设卡失败"]))
        state.live.invalidate(name)
        state.bus.publish(name, "state_updated", project_state(proj))
        return {"ok": True, "card_id": card.card_id, "state": project_state(proj)}

    @app.post("/api/projects/{name}/preset-cards/save")
    def save_preset_card(name: str, body: PresetCardSaveIn) -> dict:
        state = st()
        proj = state.get_project(name)
        try:
            card = save_card_from_score(
                proj.score,
                role=body.role,
                target=body.target,
                track=body.track,
                ref=body.ref,
                index=body.index,
                name=body.name,
                card_id=body.card_id,
                tags=body.tags,
                notes=body.notes,
                capture_state=body.capture_state,
            )
        except (PresetCardError, ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "card": card.to_dict()}
