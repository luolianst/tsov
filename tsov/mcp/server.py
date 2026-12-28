"""MCP 服务组装（批F F1+F2）：lowlevel Server + 回调式 handlers。

设计要点（契约 §2 / §5）：
- 只读工具 schema **原样**来自注册表；**写工具工程化**：参数 score_path/output → `name`（工程名），
  经命令层落定（`proj.apply_score`；ADR-0019 快照窗口：可 undo/redo，收藏点走 git）并回执 diff；
  重操作工具保持文件路径语义（护栏：路径须在仓库内）。
- 分级：read 常开；write/heavy 需 `--allow-write`（未开 = 不注册）；play_score/use_skill 不暴露。
- 写互斥：`<工程>/.tsov-lock`（活锁拒绝、陈旧回收）；写前 Web 共存守卫（warn/strict/off）。
- 错误 → CallToolResult(isError=True)（可读文本；不裸崩、不吞类型）。
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from pathlib import Path

import anyio
import mcp_types as types
from mcp.server.lowlevel import Server

from .resources import ResourceHub
from .sessions import McpError, ProjectStore

_PROJECT_PROP = {"type": "string", "description": "工程名（output/ 下的目录名）"}

# 会话层（MCP 自有工具）：(名, 级[ R 常开 / B 需 --allow-write], 描述, schema)
SESSION_TOOL_DEFS = [
    (
        "project_context", "R", "接手前读取本工程 agents.md 原话、历史和版本。"
        "需要跨曲偏好时传 include_preferences=true，冲突时以本曲为准。",
        {"type": "object", "additionalProperties": False,
         "properties": {"project": _PROJECT_PROP, "include_preferences": {"type": "boolean"}},
         "required": ["project"]},
    ),
    (
        "update_project_context", "B",
        "先读 project_context。append 追加单行历史，source 写来源，保留旧决定及变更理由。"
        "本曲偏好推断用 inferred，跨曲候选用 candidate，创作中不打断。sync 刷新摘要。"
        "仅收尾时 closeout 集中展示，逐条取得同意后 confirm 传 candidates 和 confirmed=true。"
        "明显切换编曲方向前先 direction，text 为当前方向简称。留档失败需告知，小改无需留档。",
        {"type": "object", "additionalProperties": False, "required": ["project", "version", "action"],
         "properties": {"project": _PROJECT_PROP, "version": {"type": "string"},
                        "action": {"type": "string", "enum": ["append", "sync", "closeout", "confirm", "direction"]},
                        "kind": {"type": "string", "enum": ["intent", "proposal", "decision", "applied", "preference", "inferred", "candidate"]},
                        "candidates": {"type": "array", "items": {"type": "string"}, "minItems": 1, "uniqueItems": True},
                        "source": {"type": "string"}, "text": {"type": "string"},
                        "candidate": {"type": "string"}, "confirmed": {"type": "boolean"}}},
    ),
    (
        "list_projects", "R",
        "列出全部 tsov 工程（name/title/tracks/notes/mtime，最近修改在前）。",
        {"type": "object", "properties": {}},
    ),
    (
        "open_project", "R",
        "打开工程（校验存在与防穿越），返回与 project_status 相同的摘要。",
        {"type": "object", "properties": {"project": _PROJECT_PROP}, "required": ["project"]},
    ),
    (
        "project_status", "R",
        "工程摘要：速度/调号/轨道清单（名/音源/音符数）/音符总数/文件夹。",
        {"type": "object", "properties": {"project": _PROJECT_PROP}, "required": ["project"]},
    ),
    (
        "list_history", "R",
        "工程 git 历史（commit 摘要行，最近在前）。",
        {
            "type": "object",
            "properties": {"project": _PROJECT_PROP, "limit": {"type": "integer", "description": "条数（默认 20）"}},
            "required": ["project"],
        },
    ),
    (
        "create_project", "B",
        "新建工程（output/<name>/；git init + 基线；可从已有 score JSON 复制，省略 source 则建空白工程含 1 条空 piano 轨）。",
        {
            "type": "object",
            "properties": {
                "project": _PROJECT_PROP,
                "source": {"type": "string", "description": "可选：源 score JSON 路径（相对仓库根）；省略则建空白工程"},
                "title": {"type": "string", "description": "可选：谱面标题"},
                "tempo": {"type": "number", "description": "可选：速度 BPM（空白工程默认 120）"},
                "time_signature": {"type": "string", "description": "可选：拍号如 4/4、6/8（空白工程默认 4/4）"},
            },
            "required": ["project"],
        },
    ),
    (
        "undo", "B",
        "撤销一次编辑（journal 快照窗口游标；零 commit 语义 ADR-0019）。",
        {"type": "object", "properties": {"project": _PROJECT_PROP}, "required": ["project"]},
    ),
    (
        "redo", "B",
        "重做下一次快照（游标前移）。",
        {"type": "object", "properties": {"project": _PROJECT_PROP}, "required": ["project"]},
    ),
    (
        "rollback", "B",
        "git 回滚到指定版本（默认 HEAD~1；收藏点 = fav/<时间> 标签名）。",
        {
            "type": "object",
            "properties": {"project": _PROJECT_PROP, "rev": {"type": "string", "description": "目标 rev（默认 HEAD~1）"}},
            "required": ["project"],
        },
    ),
]

# 注册表工具分级（契约 §2.2 / 附录 §8）
READ_REGISTRY_TOOLS = (
    "load_score", "list_dir", "read_text", "detect_key",
    "list_instrument_params", "list_sources", "inspect_fx",
)
WRITE_REGISTRY_TOOLS = (
    "edit_score", "set_tempo", "create_track", "write_notes", "duplicate_bars",
    "set_track_mix", "set_automation", "manage_routing", "import_midi",
    "apply_effect", "fx", "apply_pattern", "remove_track", "rename_track",
    "mount_source",
    "freeze_track", "unfreeze_track",
    "set_instrument_param", "load_instrument_preset", "open_instrument_editor",
)
HEAVY_REGISTRY_TOOLS = (
    "render_wav", "export_audio", "export_midi", "analyze_levels",
    "voice_to_score", "transcribe", "understand",
)
_LEVEL_TAG = {}
_LEVEL_TAG.update({n: "[只读]" for n in READ_REGISTRY_TOOLS})
_LEVEL_TAG.update({n: "[写]" for n in WRITE_REGISTRY_TOOLS})
_LEVEL_TAG.update({n: "[重操作]" for n in HEAVY_REGISTRY_TOOLS})

# 写工具工程化：剥掉文件路径参数（score_path/output/path），换工程名 name
_STRIP_PROPS = ("score_path", "output", "path")
# 例外：语义参数不可剥——load_instrument_preset 的 path = 预设文件（Q5：相对=工程内）
_KEEP_PROPS = {"load_instrument_preset": ("path",)}


def _dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _tsov_version() -> str:
    try:
        from .. import __version__

        return str(__version__)
    except Exception:  # noqa: BLE001
        return "0"


def _write_schema(spec) -> dict:
    """写工具 MCP schema：注册表 schema 去掉文件路径参数、加 name（其余原样）。"""
    params = copy.deepcopy(spec.parameters or {})
    props = params.setdefault("properties", {})
    strip = [k for k in _STRIP_PROPS if k not in _KEEP_PROPS.get(spec.name, ())]
    for k in strip:
        props.pop(k, None)
    req = [r for r in (params.get("required") or []) if r not in strip]
    props["project"] = _PROJECT_PROP
    params["required"] = list(dict.fromkeys(["project", *req]))
    return params


def _read_args_for_store(store, spec, args: dict) -> dict:
    """读工具 name→score_path 收口：工程名经 ProjectStore 解析。

    handler 内部的 name 解析硬编码仓库根（output/<name>），与 store 的 --root
    不一致时会误报「工程不存在」（验收 V1 A1b 缺陷根因）——在服务层统一换算。
    """
    nm = str(args.get("project") or args.get("name") or "").strip()
    if not nm or args.get("score_path"):
        return args
    props = (spec.parameters or {}).get("properties", {})
    if "score_path" not in props:
        return args
    out = dict(args)
    out["score_path"] = str(store.project_root(nm) / "score.json")
    return out


def _project_name_for_args(store, args: dict) -> str:
    """从工程名或 score_path 反推待 flush 的工程名（无上下文 → 空串）。"""
    nm = str((args or {}).get("project") or (args or {}).get("_live_project") or "").strip()
    if nm:
        return nm
    raw = (args or {}).get("score_path")
    if not raw:
        return ""
    try:
        score_path = Path(str(raw)).resolve()
        rel = score_path.parent.relative_to(store.output_dir.resolve())
    except (OSError, ValueError):
        return ""
    return rel.parts[0] if len(rel.parts) == 1 else ""


def _live_project_for_args(store, args: dict) -> str:
    """只给与 score_path 唯一对应的当前 workspace 工程注入 live 上下文。"""
    name = _project_name_for_args(store, args)
    if not name:
        return ""
    try:
        root = store.project_root(name).resolve()
        raw_score = (args or {}).get("score_path")
        if raw_score and Path(str(raw_score)).resolve().parent != root:
            return ""
    except (McpError, OSError, RuntimeError, ValueError):
        return ""
    return name


def build_server(store: ProjectStore) -> Server:
    """组装 MCP server（按 store 的开关决定注册面）。"""
    from ..agent.tools import build_default_registry
    from ..core.score import Score

    registry = build_default_registry()
    from ..agent.workbench import history_spec, remote, specs
    workbench = {s.name: s for s in specs(lambda p, a: remote(store, p, a), external=True)
                 if store.allow_write or s.name in ("workbench_status", "workbench_history")}
    history = history_spec(lambda p, a: remote(store, p, a), external=True)
    workbench[history.name] = history
    if store.allow_write:
        from ..agent.workbench import comparison_spec
        from ..agent.selection import selection_spec
        edit = selection_spec(lambda p, a: remote(store, p, a), external=True)
        workbench[edit.name] = edit
        spec = comparison_spec(lambda p, a: remote(store, p, a), external=True)
        workbench[spec.name] = spec
    enabled: list[str] = list(READ_REGISTRY_TOOLS)
    if store.allow_write:
        enabled += list(WRITE_REGISTRY_TOOLS) + list(HEAVY_REGISTRY_TOOLS)
    resources = ResourceHub(store)
    session_defs = [d for d in SESSION_TOOL_DEFS if d[1] == "R" or store.allow_write]

    # ---- tools ----

    async def on_list_tools(ctx, params):  # noqa: ARG001
        tools = [
            types.Tool(name=nm, description=desc, input_schema=schema)
            for nm, _lv, desc, schema in session_defs
        ]
        for nm in enabled:
            spec = registry.get(nm)
            schema = (
                _write_schema(spec)
                if nm in WRITE_REGISTRY_TOOLS
                else (spec.parameters or {"type": "object", "properties": {}})
            )
            tools.append(
                types.Tool(
                    name=nm,
                    description=f"{_LEVEL_TAG.get(nm, '')} {spec.description}".strip(),
                    input_schema=schema,
                )
            )
        tools.extend(types.Tool(name=s.name, description=s.description, input_schema=s.parameters)
                     for s in workbench.values())
        return types.ListToolsResult(tools=tools)

    # ---- 会话工具 ----

    def _call_session_tool(name: str, args: dict) -> str:
        if name == "list_projects":
            return _dump(store.list_projects())
        nm = str((args or {}).get("project") or (args or {}).get("name") or "").strip()
        if name in ("project_context", "update_project_context"):
            from .. import agents
            root = store.project_root(nm)
            if name == "project_context":
                context = agents.context_read(root)
                if args.get("include_preferences") is True:
                    context["host_preferences"] = agents.preference_lines(store.repo_root / agents.USER_FILE)
                return _dump(context)
            store.web_guard_note()
            with store.write_lock(nm):
                return _dump(agents.context_action(store.get_project(nm),
                             {k: v for k, v in args.items() if k != "project"},
                             user_path=store.repo_root / agents.USER_FILE))
        if nm and name != "create_project":
            store.flush_pending_editors(nm)

        if name in ("open_project", "project_status"):
            store.get_project(nm)  # 打开即校验
            return _dump(store.project_status(nm))

        if name == "list_history":
            proj = store.get_project(nm)
            limit = int((args or {}).get("limit") or 20)
            return _dump({"project": proj.name, "history": proj.log(limit)})

        if name == "create_project":
            return _dump(
                store.create_project(
                    nm,
                    str((args or {}).get("source") or ""),
                    title=(args or {}).get("title"),
                    tempo=(args or {}).get("tempo"),
                    time_signature=(args or {}).get("time_signature"),
                )
            )

        if name in ("undo", "redo", "rollback"):
            note = store.web_guard_note()
            with store.write_lock(nm):
                proj = store.get_project(nm)   # 锁内复核（外部改动 → 重载）
                if name == "undo":
                    ok = bool(proj.undo())
                elif name == "redo":
                    ok = bool(proj.redo())
                else:
                    ok = bool(proj.rollback(str((args or {}).get("rev") or "HEAD~1")))
                state = {"ok": ok, "can_undo": proj.can_undo, "can_redo": proj.can_redo}
            text = _dump({"project": nm, "action": name, **state})
            if note:
                text += "\n\n" + note
            return text

        raise McpError(f"未知会话工具：{name}")

    # ---- 写工具（工程名语义 → 命令层落定） ----

    def _pending_editor_info(score, args: dict) -> tuple[int, str] | None:
        raw = args.get("track", 0)
        if isinstance(raw, int) or str(raw).strip().lstrip("+-").isdigit():
            track = int(raw)
            if not (0 <= track < len(score.tracks)):
                return None
        else:
            name = str(raw).strip()
            track = next((i for i, item in enumerate(score.tracks) if item.name == name), -1)
            if track < 0:
                return None
        program = str(getattr(score.tracks[track].instrument, "program", "") or "")
        if not program.startswith("vst3:"):
            return None
        plugin_path = str(Path(program[len("vst3:"):]).resolve())
        return track, plugin_path

    def _call_live_editor(proj_name: str, args: dict, note: str | None) -> str | None:
        """Synchronous live editor path: Web owns the EditBatch and the real score."""
        wait_close = bool(args.get("wait_close", True))
        if not wait_close:
            return None
        proj = store.get_project(proj_name)
        pending_info = _pending_editor_info(proj.score, args)
        if pending_info is None:
            return None
        track_index = pending_info[0]
        try:
            timeout = float(
                args.get("wait_timeout")
                or os.environ.get("TSOV_MCP_EDITOR_WAIT", "150")
                or 150
            )
        except (TypeError, ValueError):
            timeout = 150.0
        from ..agent.tools_compose import _proxy_live_open_editor

        try:
            result, _reason = _proxy_live_open_editor(
                proj_name,
                track_index,
                wait_close=True,
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001 - never fall back after an ambiguous POST
            raise McpError(
                f"open_instrument_editor live 代理失败（未启动 worker，避免双开）："
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if result is None:
            return None

        closed = bool(result.get("closed"))
        persisted = bool(result.get("persisted"))
        state_path = str(result.get("state_path") or "").strip() or None
        preset = None
        if persisted:
            refreshed = store.refresh_project(proj_name)
            if 0 <= track_index < len(refreshed.score.tracks):
                preset = getattr(
                    refreshed.score.tracks[track_index].instrument,
                    "preset",
                    None,
                )
        if persisted:
            message = (
                f"[live-proxy] track[{track_index}] 插件窗口已关闭；"
                f"Web 已通过 EditBatch 写回 state ← {state_path or '（已确认）'}"
            )
        elif closed:
            message = (
                f"[live-proxy] track[{track_index}] 插件窗口已关闭，"
                "但 Web 未确认 state 持久化"
            )
        else:
            message = (
                f"[live-proxy] track[{track_index}] 插件窗口仍打开；"
                "同步等待已超时，未启动第二个 worker 窗口"
            )
        payload = {
            "project": proj_name,
            "tool": "open_instrument_editor",
            "ok": bool(closed and persisted),
            "applied": 1 if persisted else 0,
            "errors": (
                None
                if persisted
                else [str(result.get("error") or "Web live 未确认编辑器 state 持久化")]
            ),
            "commit": None,
            "seq": None,
            "diff": None,
            "action": "editor",
            "pending": not closed,
            "closed": closed,
            "persisted": persisted,
            "state_updated": persisted,
            "live_proxy": True,
            "live_proxy_persisted": persisted,
            "state_path": state_path,
            "preset": preset,
            "message": message,
        }
        text = _dump(payload)
        return text + ("\n\n" + note if note else "")

    def _call_write(name: str, args: dict) -> str:
        spec = registry.get(name)
        args = dict(args)
        props = (spec.parameters or {}).get("properties", {})
        proj_name = str(args.pop("project", "") or "").strip()
        if not proj_name and "name" not in props:
            # 旧客户端兼容；rename_track 的 name 是新轨名，绝不当作工程名
            proj_name = str(args.pop("name", "") or "").strip()
        if not proj_name:
            raise McpError(f"{name} 需要 project（工程名）")
        store.flush_pending_editors(proj_name)
        note = store.web_guard_note()
        if name == "open_instrument_editor":
            live_text = _call_live_editor(proj_name, args, note)
            if live_text is not None:
                return live_text
        with store.write_lock(proj_name):
            proj = store.get_project(proj_name)   # 锁内复核（外部改动 → 重载）
            with tempfile.TemporaryDirectory(prefix="tsov-mcp-") as td:
                work_in = Path(td) / "in.json"
                work_out = Path(td) / "out.json"
                work_in.write_text(
                    json.dumps(proj.score.to_dict(), ensure_ascii=False), encoding="utf-8"
                )
                hargs = {
                    **args,
                    "score_path": str(work_in),
                    "output": str(work_out),
                    "_project_root": str(proj.root),
                    "_live_project": proj_name,
                    "_repo_root": str(store.repo_root),
                }
                if "path" not in _KEEP_PROPS.get(name, ()):
                    hargs.pop("path", None)
                hargs.pop("_editor_output", None)
                handler_msg = spec.handler(hargs)
                fx_action = str(args.get("action") or "").strip().lower() if name == "fx" else ""
                if name == "open_instrument_editor" and not work_out.is_file():
                    pending_info = _pending_editor_info(proj.score, args)
                    if pending_info is not None:
                        store.register_pending_editor(
                            proj_name, pending_info[0], pending_info[1], hargs.get("_editor_output")
                        )
                    text = _dump({
                        "project": proj_name,
                        "tool": name,
                        "ok": True,
                        "action": str(args.get("action") or "editor"),
                        "pending": True,
                        "message": handler_msg or "插件编辑器已打开；关闭后将在下次访问工程时同步状态",
                    })
                    return text + ("\n\n" + note if note else "")
                if name == "fx" and fx_action in ("save_card", "open_editor"):
                    # 动作型工具（写外部用户目录或开弹窗，不产谱、不判「新旧谱一致」失败）
                    text = _dump({
                        "project": proj_name,
                        "tool": name,
                        "ok": True,
                        "action": str(args.get("action") or "editor"),
                        "message": handler_msg or "插件编辑器已打开（无谱面改动）",
                    })
                    return text + ("\n\n" + note if note else "")
                outp = work_out if work_out.is_file() else work_in
                if not outp.is_file():
                    raise McpError(f"{name} 未产出谱文件（handler 契约异常）")
                new_score = Score.from_dict(json.loads(outp.read_text(encoding="utf-8")))
            if name == "open_instrument_editor" and hargs.get("_editor_output"):
                # A window can outlive a Web edit. Re-read under the write lock and
                # commit just this slot, never the full score from before the wait.
                from ..host.command import EditBatch
                from ..host.editor_state import check_destination

                track_idx = _pending_editor_info(new_score, args)[0]
                proj = store.get_project(proj_name)
                with proj._lock:
                    try:
                        check_destination(proj, "instrument", track_idx, 0, hargs["_editor_output"])
                    except ValueError as exc:
                        raise McpError(str(exc)) from exc
                    res = proj.apply_batch(
                        EditBatch(label=name).add(
                            "save_instrument_state", track=track_idx,
                            value={"state_path": hargs["_editor_output"]},
                        ),
                        commit_message=f"MCP：{name}（{proj_name}）", source="agent",
                    )
                    new_score = proj.score
            else:
                res = proj.apply_score(
                    new_score, commit_message=f"MCP：{name}（{proj_name}）", source="agent"
                )
        if not res.get("ok") and int(res.get("applied") or 0) == 0:
            raise McpError(f"{name} 未写入：" + "；".join(res.get("errors") or ["未知原因"]))
        payload = {
            "project": proj_name,
            "tool": name,
            "ok": res.get("ok"),
            "applied": res.get("applied"),
            "errors": res.get("errors"),
            "commit": res.get("commit"),
            "seq": res.get("seq"),
            "diff": res.get("diff"),
        }
        if name == "open_instrument_editor":
            pending_info = _pending_editor_info(new_score, args)
            if pending_info is not None:
                track_idx = pending_info[0]
                payload["preset"] = getattr(
                    new_score.tracks[track_idx].instrument,
                    "preset",
                    None,
                )
            else:
                payload["preset"] = None
        if isinstance(handler_msg, str) and handler_msg.strip():
            payload["message"] = handler_msg
        text = _dump(payload)
        if note:
            text += "\n\n" + note
        return text

    # ---- 重操作工具（文件路径语义 + 仓库护栏） ----

    def _call_heavy(name: str, args: dict) -> str:
        proj_name = _project_name_for_args(store, args)
        if proj_name:
            store.flush_pending_editors(proj_name)
        if name in ("analyze_levels", "export_audio"):
            live_project = _live_project_for_args(store, args)
            if live_project:
                args = dict(args)
                args["_live_project"] = live_project
                args["_output_root"] = str(store.output_dir)
                args["_repo_root"] = str(store.repo_root)
        repo = store.repo_root
        for key in ("score_path", "output", "audio", "path", "out", "out_wav", "wav"):
            v = (args or {}).get(key)
            if not v:
                continue
            p = Path(str(v))
            full = (p if p.is_absolute() else (repo / p)).resolve()
            if full != repo and repo not in full.parents:
                raise McpError(f"重操作路径越出仓库范围（{key}）：{v!r}")
        note = store.web_guard_note()
        out = registry.get(name).handler(dict(args or {}))
        text = out if isinstance(out, str) else _dump(out)
        if note:
            text += "\n\n" + note
        return text

    # ---- 总入口 ----

    session_names = {d[0] for d in session_defs}

    async def on_call_tool(ctx, params):  # noqa: ARG001
        name = str(params.name)
        args = dict(params.arguments or {})

        def _dispatch() -> str:
            if name in workbench:
                return workbench[name].handler(args)
            if name in session_names:
                return _call_session_tool(name, args)
            if name in WRITE_REGISTRY_TOOLS and name in enabled:
                return _call_write(name, args)
            if name in HEAVY_REGISTRY_TOOLS and name in enabled:
                return _call_heavy(name, args)
            if name in READ_REGISTRY_TOOLS:
                spec = registry.get(name)
                read_args = _read_args_for_store(store, spec, args)
                proj_name = _project_name_for_args(store, read_args)
                if proj_name:
                    store.flush_pending_editors(proj_name)
                out = spec.handler(read_args)
                return out if isinstance(out, str) else _dump(out)
            raise McpError(f"工具不可用：{name}（未注册——写/重操作需 --allow-write；见契约 §2）")

        heavy = name in HEAVY_REGISTRY_TOOLS and name in enabled
        cancel_ev = threading.Event() if heavy else None
        if heavy:
            try:
                budget = float(os.environ.get("TSOV_MCP_RENDER_BUDGET", "165") or 165)
            except (TypeError, ValueError):
                budget = 165.0
            deadline = time.monotonic() + budget
            if name in ("analyze_levels", "export_audio", "render_wav"):
                args["_cancel_event"] = cancel_ev
                args["_deadline"] = deadline

        try:
            # 释放 anyio 事件循环：重操作（render_wav / analyze_levels）不再卡死其他会话的只读/写调用
            text = await anyio.to_thread.run_sync(_dispatch, abandon_on_cancel=True)
        except BaseException as e:
            if cancel_ev is not None:
                cancel_ev.set()
            if isinstance(e, anyio.get_cancelled_exc_class()):
                raise
            if isinstance(e, McpError):
                return types.CallToolResult(content=[types.TextContent(type="text", text=str(e))], is_error=True)
            if not isinstance(e, Exception):
                raise
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"{type(e).__name__}: {e}")], is_error=True
            )
        return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=False)

    # ---- resources ----

    async def on_list_resources(ctx, params):  # noqa: ARG001
        return types.ListResourcesResult(resources=resources.list_static())

    async def on_list_resource_templates(ctx, params):  # noqa: ARG001
        return types.ListResourceTemplatesResult(resource_templates=resources.list_templates())

    async def on_read_resource(ctx, params):  # noqa: ARG001
        return resources.read(str(params.uri))

    # ---- prompts ----

    async def on_list_prompts(ctx, params):  # noqa: ARG001
        from .prompts import list_prompts

        return types.ListPromptsResult(prompts=list_prompts())

    async def on_get_prompt(ctx, params):  # noqa: ARG001
        from .prompts import get_prompt

        args = dict(params.arguments) if params.arguments else None
        return get_prompt(str(params.name), args)

    # ---- 组装 ----

    return Server(
        "tsov",
        version=_tsov_version(),
        instructions=(
            "tsov（the shape of voice）MCP 服务：读写本机 tsov 工程的工具与资源。"
            "工程 = 仓库 output/ 下含 score.json 的目录。接口为 Experimental（契约："
            "docs/tasks/v0.2/MCP接口-契约-2026-10-12.md）。写操作默认关闭（--allow-write 开启）；"
            "写工具以工程名（name）寻址，改动经命令层落定（快照窗口可 undo/redo）。"
            "先读 project_context。归纳本曲偏好用 update_project_context，跨曲候选仅收尾统一确认。"
            "切换编曲方向前用 direction 收藏当前方案，微调无需收藏。"
        ),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_list_resource_templates=on_list_resource_templates,
        on_read_resource=on_read_resource,
        on_list_prompts=on_list_prompts,
        on_get_prompt=on_get_prompt,
    )
