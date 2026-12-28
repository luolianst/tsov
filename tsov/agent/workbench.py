"""Shared Agent contract. The host supplies execution, never a model-supplied URL."""
from __future__ import annotations

import json
import math
import os
from urllib.parse import quote, urlsplit

from .registry import ToolSpec

ACTIONS = ("play", "play_range", "audition", "pause", "stop", "seek", "start_recording", "stop_recording",
           "highlight_notes")
STATUS_DETAILS = ("loop", "view", "edit_mode", "notes", "automation", "instrument")


def validate(args):
    action = args.get("action")
    if action == "audition_history":
        allowed = {"query", "source", "track", "limit", "offset"}
        if "offset" in args and (type(args["offset"]) is not int or args["offset"] < 0):
            raise ValueError("offset 必须为非负整数")
        if args.keys() - allowed - {"action"}:
            raise ValueError("试听历史查询参数错误")
        if "query" in args and not isinstance(args["query"], str):
            raise ValueError("query 必须是文本")
        if args.get("source") not in (None, "user", "agent"):
            raise ValueError("source 只能是 user 或 agent")
        if "track" in args and (type(args["track"]) is not int or args["track"] < 0):
            raise ValueError("track 必须是非负轨号")
        if "limit" in args and (type(args["limit"]) is not int or not 1 <= args["limit"] <= 1000):
            raise ValueError("limit 必须在 1 至 1000 之间")
        return
    if action not in ACTIONS:
        raise ValueError("未知工作台动作")
    required = {"play_range": {"start", "end"}, "seek": {"start"},
                "start_recording": {"confirmed"},
                "highlight_notes": {"track", "indices", "project_version"}}.get(action, set())
    allowed = {"start"} if action == "play" else required
    if action == "highlight_notes":
        indices = args.get("indices")
        version = args.get("project_version")
        if (type(args.get("track")) is not int or args["track"] < 0 or not isinstance(indices, list)
                or not indices or len(indices) > 256
                or any(type(i) is not int or i < 0 for i in indices)
                or not isinstance(version, str) or not version or len(version) > 80):
            raise ValueError("高亮需要当前工程版本、轨号和有效音符索引")
    if action == "audition":
        allowed = {"tracks", "ranges", "full"}
        tracks = args.get("tracks", [])
        if (not isinstance(tracks, list) or ("tracks" in args and not tracks)
                or any(type(i) is not int or i < 0 for i in tracks)):
            raise ValueError("tracks 应为非空轨号列表")
        ranges = args.get("ranges", [])
        if type(args.get("full", False)) is not bool or ("ranges" in args and args.get("full")):
            raise ValueError("full=true 与 ranges 不能并用")
        if not isinstance(ranges, list) or len(ranges) > 16 or ("ranges" in args and not ranges):
            raise ValueError("请提供 1 至 16 处改动")
        for pair in ranges:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("每处改动需给出起止秒")
            validate({"action": "play_range", "start": pair[0], "end": pair[1]})
    if not required <= args.keys() or args.keys() - allowed - {"action"}:
        raise ValueError(f"{action} 参数错误，需要 {sorted(required)}")
    for key in ("start", "end"):
        if key in args:
            v = args[key]
            if type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= 86400:
                raise ValueError("位置必须为 0 至 86400 秒")
    if action == "play_range" and args["end"] <= args["start"]:
        raise ValueError("结束位置必须晚于开始位置")
    if action == "start_recording" and args["confirmed"] is not True:
        raise ValueError("请先取得用户本次录音的明确同意")


def specs(execute, *, external=False):
    common = {"project": {"type": "string"}} if external else {}

    def make(name, desc, props, required):
        def handler(args):
            data = dict(args)
            project = data.pop("project") if external else None
            if name == "workbench_status":
                include = data.pop("include", [])
                if data or not isinstance(include, list) or any(x not in STATUS_DETAILS for x in include):
                    raise ValueError("状态查询只接受有效的 include 详情字段")
                data = {"action": "status", "include": list(dict.fromkeys(include))}
            else:
                validate(data)
            return json.dumps(execute(project, data), ensure_ascii=False)
        return ToolSpec(name, desc, {"type": "object", "additionalProperties": False,
                                    "properties": {**common, **props},
                                    "required": [*common, *required]}, handler)

    return (
        make("workbench_status", "只读查询当前唯一活动工作台的工程、选中轨、播放头和选区摘要；include 可按需取 loop/view/edit_mode/notes/automation/instrument。无活动或窗口来源有歧义时返回 available=false。", {
            "include": {"type": "array", "items": {"type": "string", "enum": list(STATUS_DETAILS)},
                        "uniqueItems": True}}, []),
        make("workbench_control", "实时工作台。play 从 start 秒起播（默认 0），play_range 指定 start/end 秒单次试听，"
             "seek 用 start 秒，pause/stop 暂停/停止。仅用户明确要求录音时 start_recording 传 confirmed=true，"
             "stop_recording 停止并入轨。回听改动用 audition，默认最近一次改谱及两侧衔接，"
             "多处传 ranges=[[起秒,止秒],...]，音色诊断传 tracks=[轨号]，仅明确要求全曲才传 full=true。"
             "用户明确要求高亮时，highlight_notes 用当前 project_version、track 和 indices 只更新界面选区。"
             "返回本地 WAV 路径与范围，play 仅给用户播放。", {
                 "action": {"type": "string", "enum": list(ACTIONS)},
                 "tracks": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                 "track": {"type": "integer", "minimum": 0},
                 "indices": {"type": "array", "items": {"type": "integer", "minimum": 0},
                             "minItems": 1, "maxItems": 256},
                 "project_version": {"type": "string", "minLength": 1, "maxLength": 80},
                 "ranges": {"type": "array", "items": {"type": "array", "items": {"type": "number"},
                                                      "minItems": 2, "maxItems": 2}},
                 "full": {"type": "boolean"},
                 "start": {"type": "number", "minimum": 0}, "end": {"type": "number", "minimum": 0},
                 "confirmed": {"type": "boolean"}}, ["action"]),
    )


def history_spec(execute, *, external=False):
    common = {"project": {"type": "string"}} if external else {}
    props = {
        "query": {"type": "string"},
        "source": {"type": "string", "enum": ["user", "agent"]},
        "track": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
        "offset": {"type": "integer", "minimum": 0},
    }

    def handler(args):
        data = dict(args)
        project = data.pop("project") if external else None
        data["action"] = "audition_history"
        validate(data)
        return json.dumps(execute(project, data), ensure_ascii=False)

    return ToolSpec("workbench_history", "只读查询当前工程试听历史，可按文本、来源或轨号筛选；记录含回放 URL 和缺失文件状态。",
                    {"type": "object", "additionalProperties": False,
                     "properties": {**common, **props}, "required": [*common]}, handler)


def comparison_spec(execute, *, external=False):
    props = {"action": {"type": "string", "enum": ["compare", "restore_track", "compare_audio"]},
             "seq": {"type": "integer", "minimum": 1}, "token": {"type": "string"},
             "track": {"type": "integer", "minimum": 0}, "side": {"type": "string", "enum": ["A", "B"]},
             "range_index": {"type": "integer", "minimum": 0}}
    if external:
        props["project"] = {"type": "string"}

    def run(args):
        data = dict(args)
        name = data.pop("project") if external else None
        if data.get("action") not in ("compare", "restore_track", "compare_audio"):
            raise ValueError("未知对比操作")
        return json.dumps(execute(name, data), ensure_ascii=False)

    return ToolSpec("compare_tracks", "compare 查询最近或指定 seq 改动。携返回的 seq、token、track，"
                    "compare_audio 用 side=A/B 和 range_index 回听前后同一区间，restore_track 仅恢复该轨。",
                    {"type": "object", "additionalProperties": False, "properties": props,
                     "required": ["project", "action"] if external else ["action"]}, run)


def remote(store, project, args):
    from .tools_compose import _live_json_request, _live_proxy_enabled, _live_web_url

    root = store.project_root(project).resolve()
    url = _live_web_url()
    parts = urlsplit(url)
    if not _live_proxy_enabled() or parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("工作台控制需要本机 HTTP 服务")
    if args["action"] not in ("status", "audition_history") and not store.allow_write:
        raise ValueError("需要 --allow-write")
    return _live_json_request(url + "/api/projects/" + quote(project, safe="") + "/workbench",
                              method="POST", payload={**args, "root": os.path.normcase(str(root))},
                              timeout=180 if args["action"] in ("audition", "compare_audio") else 30)

