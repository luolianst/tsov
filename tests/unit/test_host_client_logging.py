from __future__ import annotations

import io
import json
import socket
from pathlib import Path

import pytest

from tsov.host.host_client import HostClient


class _Socket:
    def __init__(self) -> None:
        self.timeouts: list[float] = []
        self.sent: list[bytes] = []

    def settimeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)

    def sendall(self, payload: bytes) -> None:
        self.sent.append(payload)


class _TimeoutReader:
    def readline(self) -> str:
        raise socket.timeout("deadline")


def _client_with_reader(reader) -> HostClient:
    client = HostClient("manifest.json")
    client.sock = _Socket()  # type: ignore[assignment]
    client._reader = reader
    return client


def test_host_requests_write_correlated_timing_without_params(tmp_path: Path, monkeypatch):
    log = tmp_path / "启动日志.txt"
    monkeypatch.setenv("TSOV_STARTUP_LOG", str(log))
    monkeypatch.setenv("TSOV_VERSION", "0.4-test")
    client = _client_with_reader(io.StringIO(json.dumps({"id": 1, "result": {"ok": True}}) + "\n"))

    result = client.request("graph_patch", {"api_key": "must-not-appear"}, timeout=0.25)

    assert result == {"ok": True}
    content = log.read_text(encoding="utf-8")
    assert "version=0.4-test" in content
    assert "req=1 op=graph_patch phase=start timeout_ms=250" in content
    assert "req=1 op=graph_patch phase=end result=ok" in content
    assert "elapsed_ms=" in content
    assert "must-not-appear" not in content


def test_host_request_timeout_is_logged(tmp_path: Path, monkeypatch):
    log = tmp_path / "启动日志.txt"
    monkeypatch.setenv("TSOV_STARTUP_LOG", str(log))
    client = _client_with_reader(_TimeoutReader())

    with pytest.raises(socket.timeout):
        client.request("open_editor", {"track": 0}, timeout=0.01)

    content = log.read_text(encoding="utf-8")
    assert "op=open_editor phase=start timeout_ms=10" in content
    assert "op=open_editor phase=end result=timeout" in content


def test_native_host_failure_line_is_redacted_and_correlated(tmp_path: Path, monkeypatch):
    log = tmp_path / "启动日志.txt"
    monkeypatch.setenv("TSOV_STARTUP_LOG", str(log))
    client = HostClient("manifest.json")
    client._active_request_id = 7

    client._log_native_line("[tsov-host] failed api_key=top-secret op=graph_patch timeout_ms=15000")

    content = log.read_text(encoding="utf-8")
    assert "req=7" in content
    assert "op=graph_patch timeout_ms=15000" in content
    assert "top-secret" not in content
    assert "api_key=[REDACTED]" in content
