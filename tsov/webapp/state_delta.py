"""Version-checked JSON state deltas for opt-in SSE subscribers."""

from __future__ import annotations

import json
from typing import Any

STATE_DELTA_MAX_BYTES = 64 * 1024


def _same_json_value(left: Any, right: Any) -> bool:
    # Python considers True == 1. They produce different JSON and must patch.
    return type(left) is type(right) and left == right


def state_changes(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """Return path operations that reconstruct ``after`` from ``before``.

    Lists of the same length are compared by index, which keeps a single note
    edit small. A structural list change replaces that list in one operation.
    """
    changes: list[dict[str, Any]] = []

    def visit(old: Any, new: Any, path: list[str | int]) -> None:
        if isinstance(old, dict) and isinstance(new, dict):
            for key in old.keys() - new.keys():
                changes.append({"op": "delete", "path": [*path, key]})
            for key, value in new.items():
                if key not in old:
                    changes.append({"op": "set", "path": [*path, key], "value": value})
                else:
                    visit(old[key], value, [*path, key])
            return
        if isinstance(old, list) and isinstance(new, list):
            if len(old) != len(new):
                changes.append({"op": "set", "path": path, "value": new})
            else:
                for index, (old_item, new_item) in enumerate(zip(old, new)):
                    visit(old_item, new_item, [*path, index])
            return
        if not _same_json_value(old, new):
            changes.append({"op": "set", "path": path, "value": new})

    visit(before, after, [])
    return changes


def _version_key(value: object) -> tuple[int, int] | None:
    try:
        disk_mtime, revision = str(value).split(":", 1)
        return int(disk_mtime), int(revision)
    except (TypeError, ValueError):
        return None


def state_update_event(
    previous: dict[str, Any] | None,
    incoming: dict[str, Any],
    *,
    max_delta_bytes: int = STATE_DELTA_MAX_BYTES,
    allow_version_reset: bool = False,
) -> tuple[str, dict[str, Any], str] | None:
    """Choose a small delta or full-state rebase for one queued update.

    The returned text is pre-encoded so callers avoid encoding it twice.
    Same-version metadata changes and external version resets use full state.
    Older queued EventBus snapshots are ignored to prevent reverting the UI.
    """
    if previous is None:
        return "state_updated", incoming, json.dumps(incoming, ensure_ascii=False)
    changes = state_changes(previous, incoming)
    if not changes:
        return None

    candidate = _version_key(incoming.get("project_version"))
    baseline = _version_key(previous.get("project_version"))
    if candidate is None or baseline is None:
        return "state_updated", incoming, json.dumps(incoming, ensure_ascii=False)
    if candidate < baseline:
        if allow_version_reset:
            return "state_updated", incoming, json.dumps(incoming, ensure_ascii=False)
        return None
    if candidate == baseline:
        return "state_updated", incoming, json.dumps(incoming, ensure_ascii=False)

    delta = {
        "project": incoming.get("project"),
        "base_version": previous.get("project_version"),
        "project_version": incoming.get("project_version"),
        "changes": changes,
    }
    encoded = json.dumps(delta, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > max_delta_bytes:
        return "state_updated", incoming, json.dumps(incoming, ensure_ascii=False)
    return "state_delta", delta, encoded
