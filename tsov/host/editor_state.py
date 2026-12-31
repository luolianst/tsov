"""P155: separate the immutable input preset from each editor's output file."""
from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class EditorSession:
    root: Path
    created_audio: list[Path] = field(default_factory=list)
    output: Path | None = None
    slot: tuple | None = None

    def prepare(self, score, target, track, index):
        self.slot = (score, target, track, index)

    def worker_request(self):
        score, target, track, index = self.slot
        inst = score.master if target == "master" else score.tracks[track].instrument
        if target == "instrument":
            preset = dict(inst.preset or {})
            params = dict(inst.params or {})
        else:
            fx = inst.effects[index].params or {}
            preset = {"kind": "state", "path": fx["state_path"]} if fx.get("state_path") else {}
            params = dict(fx.get("params") or {})
        if preset.get("path"):
            preset["path"] = str((self.root / preset["path"]).resolve())
        self.output = destination(self.root, score, target, track, index)
        return self.output, {"preset": preset or None, "params": params}


_current: ContextVar[EditorSession | None] = ContextVar("editor_session", default=None)


@contextmanager
def editor_session(root):
    """Carry the project root across EditBatch.apply without changing the score."""
    session = EditorSession(Path(root).resolve())
    token = _current.set(session)
    try:
        yield session
    finally:
        _current.reset(token)


def current_session():
    return _current.get()


def slot_key(root, score, target, track, index):
    """Ignore unrelated edits, but reject a different owner, preset or parameter set."""
    owner = score.master if target == "master" else score.tracks[track]
    inst = owner if target == "master" else owner.instrument
    if target == "instrument":
        data = [inst.program, inst.preset, inst.params]
    else:
        effect = inst.effects[index]
        data = [effect.type, effect.params]
    fields = [str(Path(root).resolve()), target, track, index, getattr(owner, "name", ""), data]
    encoded = json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()[:32]


def destination(root, score, target, track, index):
    directory = Path(root).resolve().parent / ".tsov-editor"
    directory.mkdir(parents=True, exist_ok=True)
    key = slot_key(root, score, target, track, index)
    return directory / f"edit-{key}-{uuid.uuid4().hex}.state"


def check_destination(project, target, track, index, path):
    """Legacy explicit imports are still valid. Window outputs must match their owner."""
    path = Path(path).resolve()
    if not path.name.startswith("edit-") or path.parent.name != ".tsov-editor":
        return
    if path.parent == project.root.resolve().parent / ".tsov-editor":
        try:
            key = slot_key(project.root, project.score, target, track, index)
            if path.name.startswith(f"edit-{key}-"):
                return
        except (IndexError, AttributeError):
            pass
    raise ValueError("插件状态冲突：工程、轨道或音色在开窗后已改变，未采用旧窗口结果")
