"""P150: use the same sidecar commands for both scheduling policies."""

import json
import os
import socket
import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from tsov.host.host_client import HostClient

ROOT = Path(__file__).resolve().parents[3]
HOST = Path(os.environ.get("TSOV_TEST_HOST", ROOT / "native/tsov-host/build/bin/Release/tsov-host.exe"))


@pytest.mark.skipif(not HOST.is_file(), reason="Requires built native host")
def test_scheduler_preserves_mix_and_dispatch_count(tmp_path, monkeypatch):
    rate = 48000
    source = tmp_path / "pulse.wav"
    sf.write(source, np.linspace(-0.01, 0.01, rate), rate, subtype="PCM_24")
    manifest = tmp_path / "mix.json"
    tracks = [dict(type="audio", path=str(source), gain=(i + 1) / 32) for i in range(20)]
    manifest.write_text(json.dumps(dict(tracks=tracks)), encoding="utf-8")
    monkeypatch.setenv("TSOV_RENDER_STATS", "1")
    outputs = []
    for policy in ("legacy", "auto", "physical"):
        monkeypatch.setenv("TSOV_RENDER_POLICY", policy)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        path = tmp_path / f"{policy}.wav"
        with HostClient(manifest, host=HOST, port=port, device="null", block_size=128) as host:
            host.offline_bounce(str(path), duration=0.5, bit_depth=24)
            state = host.state()["scheduler"]
            if policy == "legacy":
                assert state["performanceCores"] == 0
            if policy != "auto":
                assert state["helperCores"] == 0
            stats = state["bounce"]
            assert stats["blocks"] == 188
            assert state["live"]["blocks"] == 0
            if os.name == "nt" and sys.maxsize > 2**32 and (os.cpu_count() or 0) <= 64:
                assert sum(stats["starts"]) == stats["blocks"] * len(tracks)
        data, sr = sf.read(path)
        assert sr == rate and len(data) == rate // 2 and np.max(np.abs(data)) > 0
        outputs.append(data)
    for output in outputs[1:]:
        np.testing.assert_array_equal(outputs[0], output)
