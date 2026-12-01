"""MCP 资源（批F F1-4）：projects / summary / score 模板。

`tsov://projects/{name}/render.png` 留 F3（卷帘 PNG 组件需新建）。
"""

from __future__ import annotations

import json
from urllib.parse import unquote

import mcp_types as types

from .sessions import McpError, ProjectStore

PROJECTS_URI = "tsov://projects"
_PROJ_PREFIX = "tsov://projects/"
EFFECTS_KINDS_URI = "tsov://effects/kinds"
_EFFECT_SRC_PREFIX = "tsov://effects/source/"
KNOWLEDGE_PACKS_URI = "tsov://knowledge/packs"
PRESET_CARDS_URI = "tsov://presets/cards"
_PRESET_CARD_PREFIX = "tsov://presets/cards/"


class ResourceHub:
    """资源注册与读取（URI 一律原样返回；name 段 percent-decode）。"""

    def __init__(self, store: ProjectStore):
        self.store = store

    # ---- 列举 ----

    def list_static(self) -> list[types.Resource]:
        return [
            types.Resource(
                name="projects",
                uri=PROJECTS_URI,
                mime_type="application/json",
                description="tsov 工程列表（name/title/tracks/notes/mtime）",
            ),
            types.Resource(
                name="effects-kinds",
                uri=EFFECTS_KINDS_URI,
                mime_type="application/json",
                description="内置效果器种类、参数范围与默认值清单（含 vst3 挂载说明）",
            ),
            types.Resource(
                name="knowledge-packs",
                uri=KNOWLEDGE_PACKS_URI,
                mime_type="application/json",
                description="本地可用风格簇知识卡包索引与分段读取口径（read_text match/offset/limit）",
            ),
            types.Resource(
                name="preset-cards",
                uri=PRESET_CARDS_URI,
                mime_type="application/json",
                description="用户级 VST 预设卡索引（~/.tsov/presets/，乐器+效果器双载体）",
            ),
        ]

    def list_templates(self) -> list[types.ResourceTemplate]:
        return [
            types.ResourceTemplate(
                name="project-summary",
                uri_template=_PROJ_PREFIX + "{name}/summary",
                mime_type="application/json",
                description="工程摘要（速度/调号/轨道清单/音符总数/文件夹）",
            ),
            types.ResourceTemplate(
                name="project-score",
                uri_template=_PROJ_PREFIX + "{name}/score",
                mime_type="application/json",
                description="score.json 全文（大谱注意体量）",
            ),
            types.ResourceTemplate(
                name="project-effects",
                uri_template=_PROJ_PREFIX + "{name}/effects",
                mime_type="application/json",
                description="工程各轨 / 总线 / master 当前效果链清单",
            ),
            types.ResourceTemplate(
                name="project-render-png",
                uri_template=_PROJ_PREFIX + "{name}/render.png",
                mime_type="image/png",
                description="钢琴卷帘 PNG（服务端渲染；给外部 agent 看谱面）",
            ),
            types.ResourceTemplate(
                name="effect-source-params",
                uri_template=_EFFECT_SRC_PREFIX + "{source_id}",
                mime_type="application/json",
                description="按需自省 VST3 效果插件的真实参数名、物理单位与范围",
            ),
            types.ResourceTemplate(
                name="preset-card-detail",
                uri_template=_PRESET_CARD_PREFIX + "{card_id}",
                mime_type="application/json",
                description="读取单张用户 VST 预设卡完整元数据与 param_diff",
            ),
        ]

    # ---- 读取 ----

    def read(self, uri: str) -> types.ReadResourceResult:
        if uri == PROJECTS_URI:
            return self._text(uri, self.store.list_projects())
        if uri == KNOWLEDGE_PACKS_URI:
            from .prompts import collect_knowledge_packs

            packs = collect_knowledge_packs(repo_root=self.store.repo_root)
            return self._text(uri, {
                "count": len(packs),
                "packs": packs,
                "read_protocol": (
                    "卡包普遍 >400KB（禁不带参数整读）：先 read_text(path=..., offset=1, limit=200) 看目录，"
                    "再 match=关键词 定位行号，再用 offset=行号, limit=40 读卡段。"
                ),
            })
        if uri == PRESET_CARDS_URI:
            from ..preset_cards import PresetCardError, PresetCardLibrary

            try:
                plib = PresetCardLibrary()
                cards = [c.summary_dict() for c in plib.list_cards(limit=200)]
            except PresetCardError as exc:
                raise McpError(str(exc)) from exc
            return self._text(uri, {"count": len(cards), "root": str(plib.root), "cards": cards})
        if uri.startswith(_PRESET_CARD_PREFIX):
            from ..preset_cards import PresetCardError, PresetCardLibrary

            cid = unquote(uri[len(_PRESET_CARD_PREFIX):]).strip()
            try:
                card = PresetCardLibrary().get(cid)
            except PresetCardError as exc:
                raise McpError(str(exc)) from exc
            return self._text(uri, card.to_dict())
        if uri == EFFECTS_KINDS_URI:
            from ..host.effect import effect_kinds, param_defaults, param_spec

            defaults = param_defaults()
            kinds = {
                k: {"params": param_spec(k), "defaults": defaults.get(k, {})}
                for k in effect_kinds() if k != "vst3"
            }
            return self._text(uri, {"kinds": kinds, "supports_vst3": True})
        if uri.startswith(_EFFECT_SRC_PREFIX):
            from ..core.score import Effect
            from ..host.effect import inspect_effect_params, resolve_vst3_binary
            from ..sources import SourceError, load_library

            sid = unquote(uri[len(_EFFECT_SRC_PREFIX):]).strip()
            try:
                src = load_library().get(sid)
            except SourceError as exc:
                raise McpError(str(exc)) from exc
            if src.kind != "vst3":
                raise McpError(f"source_id 须为 vst3 效果插件：{sid}")
            eff = Effect(type="vst3", params={"path": resolve_vst3_binary(src.path)})
            return self._text(uri, inspect_effect_params(eff, limit=100))
        if uri.startswith(_PROJ_PREFIX):
            rest = uri[len(_PROJ_PREFIX):]
            name_part, sep, kind = rest.rpartition("/")
            if sep:
                name = unquote(name_part)
                if kind == "summary":
                    return self._text(uri, self.store.project_status(name))
                if kind == "score":
                    proj = self.store.get_project(name)
                    return self._text(uri, proj.score.to_dict())
                if kind == "effects":
                    proj = self.store.get_project(name)
                    sc = proj.score
                    return self._text(uri, {
                        "project": name,
                        "tracks": [
                            {
                                "index": i,
                                "name": tr.name,
                                "effects": [{"index": j, "type": e.type, "params": e.params}
                                            for j, e in enumerate(tr.instrument.effects)],
                            }
                            for i, tr in enumerate(sc.tracks) if tr.instrument.effects
                        ],
                        "buses": [
                            {
                                "name": b.name,
                                "effects": [{"index": j, "type": e.type, "params": e.params}
                                            for j, e in enumerate(b.effects)],
                            }
                            for b in (getattr(sc, "buses", []) or []) if b.effects
                        ],
                        "master": [
                            {"index": j, "type": e.type, "params": e.params}
                            for j, e in enumerate(sc.master.effects)
                        ],
                    })
                if kind == "render.png":
                    import base64

                    from .png import render_roll_png

                    proj = self.store.get_project(name)
                    png = render_roll_png(proj)
                    return types.ReadResourceResult(
                        contents=[
                            types.BlobResourceContents(
                                uri=uri,
                                mime_type="image/png",
                                blob=base64.b64encode(png).decode("ascii"),
                            )
                        ]
                    )
        raise McpError(f"未知资源 URI：{uri}")

    # ---- 工具 ----

    def _text(self, uri: str, obj) -> types.ReadResourceResult:
        payload = json.dumps(obj, ensure_ascii=False, default=str)
        return types.ReadResourceResult(
            contents=[types.TextResourceContents(uri=uri, mime_type="application/json", text=payload)]
        )
