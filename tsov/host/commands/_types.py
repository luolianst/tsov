"""命令层基础类型与冻结轨守卫。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ...core.score import Score, Track


@dataclass
class EditCommand:
    op: str  # add / remove / set_pitch / set_velocity / set_time / transpose / quantize_time / split_note / merge_notes / shift_notes
    track: int = 0
    index: int | None = None  # 单音符命令的目标下标（add 缺省=末尾追加）
    value: Any = None


@dataclass
class BatchResult:
    ok: bool  # 是否全部命令成功
    applied: int
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"ok": self.ok, "applied": self.applied, "errors": self.errors}



_FROZEN_ALLOWED_OPS = {
    "set_track_mix", "rename_track", "set_track_folder", "move_track",
    "remove_track", "add_lane", "remove_lane", "freeze_track", "unfreeze_track",
    "duplicate_track",
    "open_instrument_editor",
}


def _frozen_track_guard(track: Track, c: EditCommand) -> str | None:
    """P83 LK1：冻结轨源侧锁定；混音/组织/轨管理继续开放。"""
    if not getattr(track, "freeze", None):
        return None
    if c.op in _FROZEN_ALLOWED_OPS:
        return None
    v = c.value if isinstance(c.value, dict) else {}
    target = str(v.get("target") or "track")
    if c.op in ("add_effect", "remove_effect", "set_effect_params") and target != "track":
        return None
    if c.op == "set_automation":
        if target != "track":
            return None
        if str(v.get("param") or "") in ("volume", "pan"):
            return None
        return f"轨道「{track.name}」已冻结：只允许 volume/pan 自动化（{v.get('param')!r} 需先解冻）"
    return f"轨道「{track.name}」已冻结：{c.op} 会改变冻结音频内容，需先解冻"



def _frozen_track_names(score: Score) -> list[str]:
    return [t.name or f"track-{i}" for i, t in enumerate(score.tracks) if getattr(t, "freeze", None)]

