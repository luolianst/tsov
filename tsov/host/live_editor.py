"""Live editor provider registry (ADR-0020).

``tsov.host`` must not import ``tsov.webapp``.  The Web layer registers its
``LiveTransport`` here, while command handlers only depend on this small,
thread-safe protocol seam.
"""

from __future__ import annotations

import threading
from typing import Any, Protocol, runtime_checkable

from ..core.score import Score


class LiveEditorUnavailable(RuntimeError):
    """The live provider cannot handle this editor request; callers may fall back."""


class LiveEditorError(RuntimeError):
    """The live provider handled the request but failed."""


@runtime_checkable
class LiveEditorProvider(Protocol):
    """Protocol implemented by ``LiveTransport`` (and fakes in tests)."""

    def open_instrument_editor(self, score: Score, track_idx: int) -> dict[str, Any]:
        ...

    def open_effect_editor(
        self,
        score: Score,
        target: str,
        track_idx: int,
        fx_idx: int,
    ) -> dict[str, Any]:
        ...

    def editor_status(self, project_name: str = "") -> dict[str, Any]:
        ...

    def save_live_state(
        self,
        target: str,
        track_idx: int,
        fx_idx: int,
        state_path: str,
    ) -> dict[str, Any]:
        ...


_PROVIDER_LOCK = threading.RLock()
_PROVIDER: LiveEditorProvider | None = None


def register_live_editor_provider(provider: LiveEditorProvider | None) -> None:
    """Replace/clear the process-wide provider.

    Registration is intentionally process-wide because one ``tsov web`` process
    owns one live sidecar.  A ``None`` registration is the explicit cleanup path
    used by WebState shutdown and tests.
    """

    global _PROVIDER
    with _PROVIDER_LOCK:
        _PROVIDER = provider


def get_live_editor_provider() -> LiveEditorProvider | None:
    """Return the currently registered provider, if any."""

    with _PROVIDER_LOCK:
        return _PROVIDER


def unregister_live_editor_provider(provider: LiveEditorProvider | None = None) -> None:
    """Clear the provider, or clear it only when ``provider`` is still current."""

    global _PROVIDER
    with _PROVIDER_LOCK:
        if provider is None or _PROVIDER is provider:
            _PROVIDER = None


def _worker_editor_status(project_name: str) -> dict[str, Any]:
    try:
        from . import vst_worker

        status = dict(vst_worker.editor_status() or {})
    except Exception as exc:  # noqa: BLE001 - status endpoints must stay readable
        status = {
            "open": False,
            "path": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
    status.setdefault("open", False)
    status.setdefault("path", None)
    status.setdefault("windows", [])
    status["mode"] = "worker"
    status["project"] = str(project_name or "")
    status["active"] = False
    return status


def resolve_live_or_worker_editor_status(project_name: str = "") -> dict[str, Any]:
    """Prefer a genuinely active live provider, then fall back to ``vst_worker``."""

    provider = get_live_editor_provider()
    if provider is not None:
        try:
            live = dict(provider.editor_status(str(project_name or "")) or {})
        except Exception as exc:  # noqa: BLE001 - worker fallback remains useful
            live = {"error": f"{type(exc).__name__}: {exc}"}
        if str(live.get("mode") or "") == "live" and bool(live.get("active", True)):
            live.setdefault("windows", [])
            live.setdefault("open", bool(live.get("windows")))
            live.setdefault("project", str(project_name or ""))
            return live
    return _worker_editor_status(str(project_name or ""))
