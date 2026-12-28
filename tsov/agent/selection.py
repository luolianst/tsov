"""Shared selection contract for a bound chat or a local MCP workbench proxy."""
import json

from .registry import ToolSpec


def selection_spec(execute, *, external=False):
    integer = {"type": "integer", "minimum": 0}
    numeric = {"type": "number"}
    def array(items):
        return {"type": "array", "items": items, "minItems": 1}

    props = {
        "operation": {"type": "string", "enum": [
            "select_notes", "copy_notes", "cut_notes", "paste_notes", "edit_notes",
            "shift_notes", "transpose_notes", "highlight_notes", "edit_parts"]},
        "handle": {"type": "string"}, "clipboard": {"type": "string"},
        "tracks": array(integer), "indices": array(integer), "part_ids": array({"type": "string"}),
        "pitch": array(integer), "bars": array(integer), "seconds": array(numeric),
        "beats": numeric, "delta_seconds": numeric, "semitones": {"type": "integer"},
        "velocity": numeric, "track": integer, "at": numeric,
        "part_action": {"type": "string", "enum": ["move", "copy", "linked_copy", "delete"]},
    }
    if external:
        props["project"] = {"type": "string"}

    def run(args):
        data = dict(args)
        project = data.pop("project") if external else None
        data["action"] = "note_selection"
        return json.dumps(execute(project, data), ensure_ascii=False)

    return ToolSpec("note_selection",
        "选区快捷编辑。select_notes 不填条件取用户当前框选；或给 tracks (0 起)，按 indices、part_ids、"
        "bars=[首,末] (1 起含末)、seconds=[起,止) 或 pitch=[低,高] 筛选起音。返回临时 handle。"
        "传 handle 用 edit_notes 一次平移 beats 或 delta_seconds、移调 semitones、设置 velocity (0–1)。"
        "copy_notes/cut_notes 返回 clipboard，paste_notes 给 clipboard、at 秒及可选目标首轨 track。"
        "整段用选中段或明确 part_ids，再 edit_parts 指定 part_action 和相对位移、目标轨。"
        "highlight_notes 仅用户要求时高亮。改谱后重选，不猜测过期目标。",
        {"type": "object", "additionalProperties": False, "properties": props,
         "required": ["project","operation"] if external else ["operation"]}, run)
