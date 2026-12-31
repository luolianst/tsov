"""Minimal Python client for the tsov-host sidecar IPC (v0).

Spawns the native host with a mix manifest, connects to its loopback NDJSON
server, and exposes hello/state/transport/shutdown. Restart re-launches the same
manifest so per-track VST3 states are reloaded.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any


class HostError(RuntimeError):
    pass


_LOG = logging.getLogger(__name__)
DEFAULT_HOST = Path(__file__).resolve().parents[2] / "native" / "tsov-host" / "build" / "bin" / "Release" / "tsov-host.exe"
_LOG_LOCK = threading.Lock()
_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|secret|authorization)"
    r"(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)


def _redact_log_text(text: str) -> str:
    clean = re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer [REDACTED]", str(text))
    clean = _SECRET_RE.sub(r"\1\2[REDACTED]", clean)
    return re.sub(r"\bsk-[A-Za-z0-9_-]{12,}\b", "sk-[REDACTED]", clean)


def _write_host_log(message: str) -> None:
    """Write a redacted, correlated event to the bundle log and Python logger."""
    version = os.environ.get("TSOV_VERSION") or "unknown"
    line = (
        f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} | version={version} | "
        f"source=tsov-host-client | {_redact_log_text(message)}"
    )
    log_path = os.environ.get("TSOV_STARTUP_LOG")
    if log_path:
        try:
            path = Path(log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            encoded = (line + "\n").encode("utf-8", errors="replace")
            with _LOG_LOCK:
                fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
                try:
                    os.write(fd, encoded)
                finally:
                    os.close(fd)
        except OSError:
            _LOG.warning("HostClient diagnostic log write failed")
    else:
        _LOG.info("%s", line)


class HostClient:
    def __init__(
        self,
        manifest: str | Path,
        *,
        host: str | Path | None = None,
        port: int = 8765,
        device: str = "",
        device_type: str = "Exclusive",
        sample_rate: float = 48000.0,
        block_size: int = 128,
        input_channels: int = 0,
        monitor: bool = False,
        render_policy: str | None = None,
    ) -> None:
        self.manifest = Path(manifest)
        self.port = port
        self.device = device
        self.device_type = device_type
        self.sample_rate = sample_rate
        self.block_size = block_size
        self.input_channels = int(input_channels)
        self.monitor = bool(monitor)
        self.render_policy = render_policy
        self.root = Path(__file__).resolve().parents[2]
        self.host = Path(host) if host else DEFAULT_HOST
        self.proc: subprocess.Popen[str] | None = None
        self.sock: socket.socket | None = None
        self._reader = None
        self._next_id = 0
        self.info: dict[str, Any] = {}
        self.revision = 0
        self.graph_rev: int | None = None
        self.graph_uncertain = False
        self._io_lock = threading.Lock()
        self._startup_lock = threading.Lock()
        self._startup_cancelled = False
        self._stdout_thread: threading.Thread | None = None
        self._active_request_id: int | None = None

    def _log_native_line(self, line: str) -> None:
        request_id = self._active_request_id
        _write_host_log(f"native_line req={request_id if request_id is not None else '-'} {line}")

    def _drain_host_output(self) -> None:
        stream = self.proc.stdout if self.proc is not None else None
        if stream is None:
            return
        try:
            for line in iter(stream.readline, ""):
                stripped = line.rstrip("\r\n")
                if stripped:
                    self._log_native_line(stripped)
        except (OSError, ValueError):
            pass

    def start(self, timeout: float = 30.0) -> dict[str, Any]:
        started = time.perf_counter()
        _write_host_log(f"op=host.start result=running timeout_ms={int(timeout * 1000)}")
        if not self.manifest.exists():
            _write_host_log(f"op=host.start result=error reason=manifest_missing timeout_ms={int(timeout * 1000)}")
            raise HostError(f"manifest not found: {self.manifest}")
        cmd = [
            str(self.host),
            "--mix-manifest", str(self.manifest),
            "--serve",
            "--port", str(self.port),
        ]
        if self.device:
            cmd += ["--device", self.device]
        cmd += [
            "--device-type", self.device_type,
            "--sample-rate", str(self.sample_rate),
            "--block-size", str(self.block_size),
        ]
        if self.input_channels > 0:
            cmd += ["--input-channels", str(self.input_channels)]
        if self.monitor:
            cmd += ["--monitor"]
        try:
            with self._startup_lock:
                if self._startup_cancelled:
                    raise HostError("host startup cancelled")
                self.proc = subprocess.Popen(
                    cmd,
                    cwd=str(self.root),
                    env=({**os.environ, "TSOV_RENDER_POLICY": self.render_policy}
                         if self.render_policy else None),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
        except OSError as exc:
            _write_host_log(
                f"op=host.start result=error reason=spawn_failed error_type={type(exc).__name__} "
                f"elapsed_ms={int((time.perf_counter() - started) * 1000)} timeout_ms={int(timeout * 1000)}"
            )
            raise

        deadline = time.monotonic() + timeout
        ready = False
        startup_lines: list[str] = []
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline() if self.proc.stdout else ""
            if line:
                stripped = line.rstrip("\r\n")
                if stripped:
                    self._log_native_line(stripped)
                if line.startswith("ipc_ready"):
                    ready = True
                    break
                if stripped:
                    startup_lines = (startup_lines + [stripped])[-40:]
            if self.proc.poll() is not None:
                rem = self.proc.stdout.read() if self.proc.stdout else ""
                if rem:
                    startup_lines.extend(s for s in rem.splitlines() if s.strip())
                detail = "\n".join(startup_lines[-10:]).strip()
                _write_host_log(
                    f"op=host.start result=error reason=process_exit exit_code={self.proc.returncode} "
                    f"elapsed_ms={int((time.perf_counter() - started) * 1000)} timeout_ms={int(timeout * 1000)}"
                )
                raise HostError(
                    f"host exited before IPC ready (code={self.proc.returncode}): {detail}"
                )
            if not line:
                time.sleep(0.01)
        if not ready:
            detail = "\n".join(startup_lines[-10:]).strip()
            self.stop()
            msg = "timeout waiting for ipc_ready" + (f": {detail}" if detail else "")
            _write_host_log(
                f"op=host.start result=timeout elapsed_ms={int((time.perf_counter() - started) * 1000)} "
                f"timeout_ms={int(timeout * 1000)}"
            )
            raise HostError(msg)

        self._stdout_thread = threading.Thread(target=self._drain_host_output, daemon=True,
                                               name="tsov-host-output")
        self._stdout_thread.start()

        while time.monotonic() < deadline:
            try:
                self.sock = socket.create_connection(("127.0.0.1", self.port), timeout=1.0)
                break
            except OSError:
                time.sleep(0.05)
        if self.sock is None:
            self.stop()
            _write_host_log(
                f"op=host.connect result=timeout elapsed_ms={int((time.perf_counter() - started) * 1000)} "
                f"timeout_ms={int(timeout * 1000)}"
            )
            raise HostError("cannot connect to host IPC")
        # 1s connect timeout would otherwise truncate heavy VST3 calls (open_editor / acquire_device).
        self.sock.settimeout(30.0)
        self._reader = self.sock.makefile("r", encoding="utf-8", newline="\n")
        self.info = self.request("hello", {"protocol": 0, "client": "tsov-python"})
        self.revision = int(self.info.get("revision", 0))
        if self.info.get("graph_rev") is not None:
            self.graph_rev = int(self.info["graph_rev"])
        _write_host_log(
            f"op=host.start result=ok elapsed_ms={int((time.perf_counter() - started) * 1000)} "
            f"timeout_ms={int(timeout * 1000)}"
        )
        return self.info

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        if self.sock is None or self._reader is None:
            raise HostError("host is not connected")
        effective_timeout = 30.0 if timeout is None else float(timeout)
        if effective_timeout <= 0:
            raise HostError("request timeout must be greater than zero")
        self._next_id += 1
        request_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
        started = time.perf_counter()
        timeout_ms = int(effective_timeout * 1000)
        _write_host_log(f"req={request_id} op={method} phase=start timeout_ms={timeout_ms}")
        try:
            with self._io_lock:
                self._active_request_id = request_id
                self.sock.settimeout(effective_timeout)
                try:
                    self.sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                    line = self._reader.readline()
                finally:
                    self.sock.settimeout(30.0)
                    self._active_request_id = None
            if not line:
                _write_host_log(
                    f"req={request_id} op={method} phase=end result=closed "
                    f"elapsed_ms={int((time.perf_counter() - started) * 1000)} timeout_ms={timeout_ms}"
                )
                raise HostError("host closed the IPC connection")
            response = json.loads(line)
            if response.get("id") != request_id:
                _write_host_log(
                    f"req={request_id} op={method} phase=end result=protocol_error "
                    f"elapsed_ms={int((time.perf_counter() - started) * 1000)} timeout_ms={timeout_ms}"
                )
                raise HostError(f"unexpected response id: {response}")
            if "error" in response:
                error = response["error"]
                code = error.get("code", "unknown")
                _write_host_log(
                    f"req={request_id} op={method} phase=end result=error error_code={code} "
                    f"elapsed_ms={int((time.perf_counter() - started) * 1000)} timeout_ms={timeout_ms}"
                )
                raise HostError(f"{error.get('code')}: {error.get('message')}")
            _write_host_log(
                f"req={request_id} op={method} phase=end result=ok "
                f"elapsed_ms={int((time.perf_counter() - started) * 1000)} timeout_ms={timeout_ms}"
            )
            return response.get("result")
        except socket.timeout:
            _write_host_log(
                f"req={request_id} op={method} phase=end result=timeout "
                f"elapsed_ms={int((time.perf_counter() - started) * 1000)} timeout_ms={timeout_ms}"
            )
            raise
        except json.JSONDecodeError:
            _write_host_log(
                f"req={request_id} op={method} phase=end result=invalid_json "
                f"elapsed_ms={int((time.perf_counter() - started) * 1000)} timeout_ms={timeout_ms}"
            )
            raise
        except OSError as exc:
            _write_host_log(
                f"req={request_id} op={method} phase=end result=transport_error error_type={type(exc).__name__} "
                f"elapsed_ms={int((time.perf_counter() - started) * 1000)} timeout_ms={timeout_ms}"
            )
            raise

    def state(self) -> dict[str, Any]:
        state = self.request("state")
        self.revision = int(state.get("revision", self.revision))
        if isinstance(state, dict) and state.get("graph_rev") is not None:
            self.graph_rev = int(state["graph_rev"])
        return state

    def load_graph(self, graph: dict[str, Any], revision: int | None = None) -> dict[str, Any]:
        """全量装载活图（tracks[].notes/gain/pan/mute）；服务端 revision 单调递增。"""
        expected = self.revision if revision is None else int(revision)
        result = self.request("load_graph", {"revision": expected, "graph": graph})
        self.revision = int(result.get("revision", self.revision))
        if isinstance(result, dict) and result.get("graph_rev") is not None:
            self.graph_rev = int(result["graph_rev"])
        return result

    def patch(self, ops: list[dict[str, Any]], revision: int | None = None) -> dict[str, Any]:
        """增量 patch（set_notes / set_track_mix）；revision 断档由服务端拒绝（-32001）。"""
        expected = self.revision if revision is None else int(revision)
        result = self.request("patch", {"revision": expected, "ops": ops})
        self.revision = int(result.get("revision", self.revision))
        if isinstance(result, dict) and result.get("graph_rev") is not None:
            self.graph_rev = int(result["graph_rev"])
        return result

    def graph_patch(
        self,
        ops: list[dict[str, Any]],
        *,
        transaction_id: str,
        base_project_rev: int = 0,
        base_graph_rev: int = -1,
    ) -> dict[str, Any]:
        """Apply one all-or-nothing structural graph transaction."""

        started = time.perf_counter()
        try:
            result = self.request(
                "graph_patch",
                {
                    "transaction_id": str(transaction_id),
                    "base_project_rev": int(base_project_rev),
                    "base_graph_rev": int(base_graph_rev),
                    "ops": list(ops),
                },
            )
        except (HostError, TimeoutError) as exc:
            if not isinstance(exc, TimeoutError) and "message thread timeout" not in str(exc):
                raise
            self.graph_uncertain = True
            _write_host_log(
                f"op=graph_patch phase=uncertain project_rev={base_project_rev} "
                f"base_graph_rev={base_graph_rev} ops={len(ops)} "
                f"elapsed_ms={int((time.perf_counter() - started) * 1000)}"
            )
            raise
        if isinstance(result, dict) and result.get("graph_rev") is not None:
            self.graph_rev = int(result["graph_rev"])
        return result

    def transport(self, action: str, **params: Any) -> dict[str, Any]:
        return self.request("transport", {"action": action, **params})

    def pause(self) -> dict[str, Any]:
        return self.transport("pause")

    def set_metronome(
        self,
        enabled: bool,
        tempo: float | None = None,
        time_signature: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"enabled": bool(enabled)}
        if tempo is not None:
            params["tempo"] = float(tempo)
        if time_signature is not None:
            params["time_signature"] = str(time_signature)
        return self.transport("metronome", **params)

    def record_start(self, path: str, channels: int = 1) -> dict[str, Any]:
        return self.request("record_start", {"path": str(path), "channels": int(channels)})

    def record_stop(self) -> dict[str, Any]:
        return self.request("record_stop")

    def record_status(self) -> dict[str, Any]:
        return self.request("record_status")

    # ---------------- live plugin editor / state (W1 protocol) ----------------

    def open_editor(
        self,
        target: str,
        track: int = 0,
        fx_index: int = 0,
        state_path: str | None = None,
        bus: str | None = None,
        *,
        owner_uid: str | None = None,
        slot_uid: str | None = None,
        instance_generation: int | None = None,
        window_uid: str | None = None,
    ) -> dict[str, Any]:
        """Open a track instrument/effect or master-effect editor in the sidecar."""
        params: dict[str, Any] = {
            "target": str(target),
            "track": int(track),
            "fx_index": int(fx_index),
        }
        if state_path:
            params["state_path"] = str(state_path)
        if target == "bus_effect" and bus is not None:
            params["bus"] = str(bus)
        if owner_uid:
            params["owner_uid"] = str(owner_uid)
        if slot_uid:
            params["slot_uid"] = str(slot_uid)
        if instance_generation is not None:
            params["instance_generation"] = int(instance_generation)
        if window_uid:
            params["window_uid"] = str(window_uid)
        return self.request("open_editor", params)

    def close_editor(
        self,
        target: str | None = None,
        track: int | None = None,
        fx_index: int | None = None,
        all: bool = False,
        *,
        slot_uid: str | None = None,
        window_uid: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"all": bool(all)}
        if target is not None:
            params["target"] = str(target)
        if track is not None:
            params["track"] = int(track)
        if fx_index is not None:
            params["fx_index"] = int(fx_index)
        if slot_uid:
            params["slot_uid"] = str(slot_uid)
        if window_uid:
            params["window_uid"] = str(window_uid)
        return self.request("close_editor", params)

    def editor_status(self) -> dict[str, Any]:
        return self.request("editor_status")

    def apply_params(
        self,
        target: str,
        params: dict[str, float],
        track: int = 0,
        fx_index: int = 0,
        bus: str | None = None,
        *,
        slot_uid: str | None = None,
        window_uid: str | None = None,
    ) -> dict[str, Any]:
        request: dict[str, Any] = {
            "target": str(target),
            "track": int(track),
            "fx_index": int(fx_index),
            "params": {str(k): float(v) for k, v in params.items()},
        }
        if target == "bus_effect" and bus is not None:
            request["bus"] = str(bus)
        if slot_uid:
            request["slot_uid"] = str(slot_uid)
        if window_uid:
            request["window_uid"] = str(window_uid)
        return self.request(
            "apply_params",
            request,
        )

    def save_state(
        self,
        target: str,
        state_path: str,
        track: int = 0,
        fx_index: int = 0,
        bus: str | None = None,
        *,
        slot_uid: str | None = None,
        window_uid: str | None = None,
    ) -> dict[str, Any]:
        request: dict[str, Any] = {
            "target": str(target),
            "track": int(track),
            "fx_index": int(fx_index),
            # tsov-host's state RPC historically names this field ``path``.
            "path": str(state_path),
        }
        if target == "bus_effect" and bus is not None:
            request["bus"] = str(bus)
        if slot_uid:
            request["slot_uid"] = str(slot_uid)
        if window_uid:
            request["window_uid"] = str(window_uid)
        return self.request(
            "save_state",
            request,
        )

    def load_state(
        self,
        target: str,
        state_path: str,
        track: int = 0,
        fx_index: int = 0,
        bus: str | None = None,
        *,
        slot_uid: str | None = None,
        window_uid: str | None = None,
    ) -> dict[str, Any]:
        request: dict[str, Any] = {
            "target": str(target),
            "track": int(track),
            "fx_index": int(fx_index),
            "path": str(state_path),
        }
        if target == "bus_effect" and bus is not None:
            request["bus"] = str(bus)
        if slot_uid:
            request["slot_uid"] = str(slot_uid)
        if window_uid:
            request["window_uid"] = str(window_uid)
        return self.request(
            "load_state",
            request,
        )

    def set_effect_bypass(
        self,
        target: str,
        fx_index: int,
        bypass: bool,
        track: int = 0,
        bus: str | None = None,
        *,
        slot_uid: str | None = None,
        window_uid: str | None = None,
    ) -> dict[str, Any]:
        request: dict[str, Any] = {
            "target": str(target),
            "track": int(track),
            "fx_index": int(fx_index),
            "bypass": bool(bypass),
        }
        if target == "bus_effect" and bus is not None:
            request["bus"] = str(bus)
        if slot_uid:
            request["slot_uid"] = str(slot_uid)
        if window_uid:
            request["window_uid"] = str(window_uid)
        return self.request(
            "set_effect_bypass",
            request,
        )

    def offline_bounce(
        self,
        out_wav: str,
        *,
        stems_dir: str | None = None,
        start: float = 0.0,
        duration: float | None = None,
        bit_depth: int = 16,
        tracks: list[int] | None = None,
        timeout: float = 600.0,
    ) -> dict[str, Any]:
        """Render through the already-mounted live host graph."""

        params: dict[str, Any] = {
            "out_wav": str(out_wav),
            "start": float(start),
            "bit_depth": int(bit_depth),
        }
        if stems_dir is not None:
            params["stems_dir"] = str(stems_dir)
        if duration is not None:
            params["duration"] = float(duration)
        if tracks is not None:
            params["tracks"] = [int(track) for track in tracks]
        return self.request("offline_bounce", params, timeout=timeout)

    def shutdown(self) -> None:
        if self.sock is not None:
            try:
                # Teardown should release device & reply fast; never stall 30s on plugin DLLs.
                self.request("shutdown", {"graceful": True}, timeout=3.0)
            except (HostError, OSError):
                pass
        self._close_socket()

    def abort_startup(self) -> bool:
        with self._startup_lock:
            self._startup_cancelled = True
            proc = self.proc
            if proc is None or proc.poll() is not None:
                return False
            proc.terminate()
            return True

    def stop(self) -> None:
        self.shutdown()
        if self.proc is not None:
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2.0)
            self.proc = None

    def restart(self) -> dict[str, Any]:
        self.stop()
        return self.start()

    def _close_socket(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def __enter__(self) -> "HostClient":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()


def _main() -> int:
    parser = argparse.ArgumentParser(description="tsov-host IPC client smoke")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--duration", type=float, default=3.0)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--device", default="")
    parser.add_argument("--device-type", default="Exclusive")
    args = parser.parse_args()

    client = HostClient(args.manifest, host=args.host, port=args.port, device=args.device, device_type=args.device_type)
    try:
        info = client.start()
        print("hello", json.dumps(info, ensure_ascii=False))
        print("play", client.transport("play"))
        time.sleep(args.duration)
        state = client.state()
        print("state", json.dumps(state, ensure_ascii=False))
        print("stop", client.transport("stop"))
    finally:
        client.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
