"""P138：tsov-host 命令行参数必须按 Unicode 读取（中文路径 manifest 不得乱码）。"""

from __future__ import annotations

import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_HOST_BIN = _ROOT / "native" / "tsov-host" / "build" / "bin" / "Release" / "tsov-host.exe"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.skipif(not _HOST_BIN.is_file(), reason="缺 tsov-host.exe")
def test_host_accepts_non_ascii_manifest_path(tmp_path):
    manifest = tmp_path / "狂欢曲重录-manifest.json"
    manifest.write_text("[]", encoding="utf-8")
    proc = subprocess.Popen(
        [
            str(_HOST_BIN),
            "--mix-manifest", str(manifest),
            "--serve",
            "--port", str(_free_port()),
            "--device", "null",
            "--sample-rate", "44100",
            "--block-size", "512",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    lines: list[str] = []

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line.rstrip("\r\n"))

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        deadline = time.monotonic() + 15.0
        ready = False
        while time.monotonic() < deadline:
            if any(line.startswith("ipc_ready") for line in lines):
                ready = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        assert ready, f"host 未能用中文 manifest 路径启动（rc={proc.poll()}）：{lines[-8:]}"
        assert proc.poll() is None
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
