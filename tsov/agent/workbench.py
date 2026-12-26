"""Shared Agent contract. The host supplies execution, never a model-supplied URL."""
from __future__ import annotations

import json
import math
import os
from urllib.parse import quote, urlsplit

from .registry import ToolSpec

ACTIONS = ("play", "play_range", "pause", "stop", "seek", "start_recording", "stop_recording")


def validate(args):
    action = args.get("action")
    if action not in ACTIONS:
        raise ValueError("未知工作台动作")
    required = {"play_range": {"start", "end"}, "seek": {"start"},
                "start_recording": {"confirmed"}}.get(action, set())
    allowed = {"start"} if action == "play" else required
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
                if data:
                    raise ValueError("状态查询不接受控制参数")
                data = {"action": "status"}
            else:
                validate(data)
            return json.dumps(execute(project, data), ensure_ascii=False)
        return ToolSpec(name, desc, {"type": "object", "additionalProperties": False,
                                    "properties": {**common, **props},
                                    "required": [*common, *required]}, handler)

    return (
        make("workbench_status", "查询工作台实时播放、位置秒、录音及最近网页选区。", {}, []),
        make("workbench_control", "实时工作台。play 从 start 秒起播（默认 0），play_range 指定 start/end 秒单次试听，"
             "seek 用 start 秒，pause/stop 暂停/停止。仅用户明确要求录音时 start_recording 传 confirmed=true，"
             "stop_recording 停止并入轨。播放给用户听，不返回听觉内容。", {
                 "action": {"type": "string", "enum": list(ACTIONS)},
                 "start": {"type": "number", "minimum": 0}, "end": {"type": "number", "minimum": 0},
                 "confirmed": {"type": "boolean"}}, ["action"]),
    )


def remote(store, project, args):
    from .tools_compose import _live_json_request, _live_proxy_enabled, _live_web_url

    root = store.project_root(project).resolve()
    url = _live_web_url()
    parts = urlsplit(url)
    if not _live_proxy_enabled() or parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("工作台控制需要本机 HTTP 服务")
    if args["action"] != "status" and not store.allow_write:
        raise ValueError("需要 --allow-write")
    return _live_json_request(url + "/api/projects/" + quote(project, safe="") + "/workbench",
                              method="POST", payload={**args, "root": os.path.normcase(str(root))}, timeout=30)

