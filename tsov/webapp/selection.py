"""Short-lived project-bound selection and clipboard handles for P17."""
from collections import OrderedDict
from secrets import token_urlsafe
from threading import RLock

from ..host.note_selection import note_batch, part_batch, paste_batch, select
from .helpers import project_state

_FIELDS = {
    "select_notes": {"tracks", "indices", "part_ids", "seconds", "bars", "pitch"},
    "edit_parts": {"handle", "track", "part_action", "beats", "delta_seconds"},
    "edit_notes": {"handle", "beats", "delta_seconds", "velocity", "semitones"},
    "shift_notes": {"handle", "beats", "delta_seconds"},
    "transpose_notes": {"handle", "semitones"},
    "cut_notes": {"handle"}, "copy_notes": {"handle"}, "highlight_notes": {"handle"},
    "paste_notes": {"clipboard", "at", "track"},
}


class Selections:
    def __init__(self):
        self.items = OrderedDict()
        self.lock = RLock()

    def save(self, name, kind, payload):
        token = token_urlsafe(20)
        self.items[token] = (name, kind, payload)
        if len(self.items) > 64:
            self.items.popitem(last=False)
        return token

    def load(self, name, kind, token):
        item = self.items.get(token) if isinstance(token,str) else None
        if item is None or item[:2] != (name,kind):
            raise RuntimeError("选区或剪贴板已失效，请重新选择")
        return item[2]

    def run(self, state, name, data):
        args = dict(data)
        args.pop("action")
        op = args.pop("operation", None)
        if not isinstance(op,str) or op not in _FIELDS or args.keys() - _FIELDS[op]:
            raise ValueError("选区操作或参数无效")
        p = state.get_project(name, activate=False)
        with self.lock:
            # Only a UI-derived selection depends on the active window.
            saved = None if op in ("select_notes","paste_notes") else self.load(name,"sel",args.get("handle"))
            follow = (op == "select_notes" and not args) or (saved and saved[3] is not None)
            status = state.workbench(name, {"action":"status"}) if follow else None
            with p._lock:
                version = f"{p._disk_mtime}:{p._rev}"
                ui = None
                if follow:
                    if (not status.get("available") or status.get("project_version") != version
                            or not status.get("selection")):
                        raise RuntimeError("工作台无有效选区，请重新选择")
                    ui = status["selection"]
                if op == "select_notes":
                    if ui:
                        args = {"tracks":[ui["track"]]}
                        if ui.get("indices"):
                            args["indices"] = ui["indices"]
                        elif ui.get("parts",{}).get("ids"):
                            args["part_ids"] = ui["parts"]["ids"]
                        else:
                            raise ValueError("工作台选区为空")
                    selected, parts = select(p.score, args)
                    handle = self.save(name,"sel",(version,selected,parts,ui))
                    return {"handle":handle,"count":sum(map(len,selected.values())),
                            "tracks":list(selected),"parts":parts,"project_version":version}
                if op == "paste_notes":
                    clipboard = self.load(name,"clip",args.get("clipboard"))
                    batch = paste_batch(p.score, clipboard, args)
                else:
                    original, selected, parts, bound_ui = saved
                    if version != original or ui != bound_ui:
                        raise RuntimeError("选区或工程已改变，请重新选择")
                    if op == "highlight_notes":
                        if len(selected) != 1:
                            raise ValueError("高亮需选择同一轨上的音符")
                        i, indices = next(iter(selected.items()))
                        return state.workbench(name, {"action":"highlight_notes",
                            "project_version":version, "track":i, "indices":indices})
                    if op in ("cut_notes","copy_notes"):
                        if not selected:
                            raise ValueError("空片段没有可复制的音符")
                        clipboard = {i:[p.score.tracks[i].notes[j].to_dict() for j in js]
                                     for i,js in selected.items()}
                        if op == "copy_notes":
                            return {"clipboard":self.save(name,"clip",clipboard)}
                    batch = (part_batch(p.score,parts,args) if op == "edit_parts" else
                             note_batch(p.score,selected,op,args))
                # EditBatch supports partial success elsewhere. Group gestures must be all-or-nothing.
                if any(p.score.tracks[c.track].freeze for c in batch.commands):
                    raise ValueError("选区涉及冻结轨道")
                before = p.score.to_dict()
                candidate, checked = batch.apply(p.score)
                if not checked.ok:
                    raise ValueError("、".join(checked.errors))
                result = p.apply_score(candidate,batch.label,source="agent",expected_score=before)
                if not result["ok"]:
                    raise RuntimeError("、".join(result["errors"]))
                if op == "cut_notes":
                    result["clipboard"] = self.save(name,"clip",clipboard)
        state.bus.publish(name,"state_updated",project_state(p))
        return result
