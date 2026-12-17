"""批 2（路线 A 单引擎真源）回归测试：P116 / P119 / P120 / P125 / P129。"""

from __future__ import annotations

import json
import socket
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host.host_client import HostClient
from tsov.host.live import score_to_graph
from tsov.webapp import create_app
from tsov.webapp.live_transport import LiveUnsupported, _audio_asset_for

_ROOT = Path(__file__).resolve().parents[2]
_HOST_BIN = _ROOT / "native" / "tsov-host" / "build" / "bin" / "Release" / "tsov-host.exe"
_SF2 = _ROOT / "vendor" / "soundfonts" / "FluidR3_GM.sf2"
_HAS_HOST_AND_SF2 = _HOST_BIN.is_file() and _SF2.is_file()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _note(start: float = 0.0, end: float = 0.4, pitch: int = 60, vel: float = 0.8) -> Note:
    hz = 440.0 * (2.0 ** ((pitch - 69) / 12.0))
    return Note(start=start, end=end, pitch_midi=pitch, pitch_hz=hz, velocity=vel)


# ---------------- P119：实时宿主音频缓存采样率隔离与校验 ----------------


def test_p119_audio_asset_cache_separates_and_validates_samplerate(tmp_path):
    proj_root = tmp_path / "demo"
    audio_dir = proj_root / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    src_wav = audio_dir / "vox.wav"
    sr_src = 44100
    t = np.arange(sr_src, dtype=np.float32) / sr_src
    sf.write(str(src_wav), (0.3 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32), sr_src)

    track = Track(
        name="vox",
        kind="audio",
        audio={"clips": [{"id": "c1", "file": "audio/vox.wav", "start": 0.0, "offset": 0.0, "duration": 1.0}]},
    )
    score = Score(title="demo", tempo=120.0, tracks=[track])

    class _Proj:
        name = "demo"
        root = proj_root

        def __init__(self, sc):
            self.score = sc

    proj = _Proj(score)

    p44 = _audio_asset_for(proj, track, 0, 44100)
    assert sf.info(str(p44)).samplerate == 44100
    mtime44 = p44.stat().st_mtime_ns

    p48 = _audio_asset_for(proj, track, 0, 48000)
    assert p48 != p44
    assert sf.info(str(p48)).samplerate == 48000
    mtime48 = p48.stat().st_mtime_ns

    # 切回 44.1k 与 48k 各自零重写命中
    assert _audio_asset_for(proj, track, 0, 44100).stat().st_mtime_ns == mtime44
    assert _audio_asset_for(proj, track, 0, 48000).stat().st_mtime_ns == mtime48

    # 即使有人把 48k 缓存文件篡改成 44.1k，采样率校验也能识别并重建回 48k
    sf.write(str(p48), np.zeros((4410, 2), dtype=np.float32), 44100)
    rebuilt = _audio_asset_for(proj, track, 0, 48000)
    assert sf.info(str(rebuilt)).samplerate == 48000


# ---------------- P129 + P116 + P120：真实 tsov-host 端到端验收 ----------------


@pytest.mark.skipif(not _HAS_HOST_AND_SF2, reason="缺 tsov-host.exe 或 FluidR3_GM.sf2")
def test_p129_and_p116_host_accepts_20_tracks_and_overwrites_same_wav(tmp_path):
    """P129：20 轨 manifest 突破 16 轨上限；P116：同一路径连续两次 offline_bounce 不损坏 RIFF 头。"""
    n_tracks = 20
    manifest_tracks = [
        {
            "name": f"trk-{i}",
            "type": "sf2",
            "soundfont": str(_SF2.resolve()),
            "bank": 0,
            "program": 0,
            "gain": 0.25,
            "pan": 0.0,
            "bus": "master",
            "note": 60,
        }
        for i in range(n_tracks)
    ]
    manifest = {
        "tracks": manifest_tracks,
        "buses": [],
        "master": {"name": "master", "gain": 1.0, "pan": 0.0, "effects": []},
    }
    m_path = tmp_path / "manifest20.json"
    m_path.write_text(json.dumps(manifest), encoding="utf-8")

    score = Score(
        title="twenty",
        tempo=120.0,
        tracks=[
            Track(name=f"trk-{i}", instrument=Instrument(program="piano"), notes=[_note(0.0, 0.25, 60 + (i % 12))])
            for i in range(n_tracks)
        ],
    )
    out_wav = (tmp_path / "same_target.wav").resolve()

    client = HostClient(m_path, port=_free_port(), device="null", sample_rate=48000.0, block_size=256)
    try:
        info = client.start(timeout=30.0)
        startup_timing = info.get("startup_timing")
        assert isinstance(startup_timing, dict), info
        assert startup_timing["total_ms"] >= 0.0
        assert startup_timing["tracks_ms"] >= 0.0
        assert startup_timing["open_ms"] >= 0.0
        assert len(startup_timing["tracks"]) == n_tracks
        assert all(item["type"] == "sf2" and item["ms"] >= 0.0 for item in startup_timing["tracks"])
        client.load_graph(score_to_graph(score, sample_rate=48000.0))

        # 第一次 bounce：16-bit 0.4s
        res1 = client.offline_bounce(str(out_wav), start=0.0, duration=0.4, bit_depth=16)
        assert res1["ok"] is True
        assert len(res1["stems"]) == n_tracks
        info1 = sf.info(str(out_wav))
        assert info1.subtype == "PCM_16" and abs(info1.duration - 0.4) < 0.02

        # 第二次写同一路径：24-bit 0.25s（原 bug 报 No RIFF chunk marker）
        res2 = client.offline_bounce(str(out_wav), start=0.0, duration=0.25, bit_depth=24)
        assert res2["ok"] is True
        info2 = sf.info(str(out_wav))
        assert info2.subtype == "PCM_24" and abs(info2.duration - 0.25) < 0.02
        audio2, _ = sf.read(str(out_wav), dtype="float32")
        assert float(np.max(np.abs(audio2))) > 0.02

        # 第三次写同一路径：32-bit float 0.2s
        res3 = client.offline_bounce(str(out_wav), start=0.0, duration=0.2, bit_depth=32)
        assert res3["ok"] is True
        info3 = sf.info(str(out_wav))
        assert info3.subtype == "FLOAT" and abs(info3.duration - 0.2) < 0.02
    finally:
        client.stop()


@pytest.mark.skipif(not _HAS_HOST_AND_SF2, reason="缺 tsov-host.exe 或 FluidR3_GM.sf2")
def test_p120_normalized_pitch_bend_maps_to_low_center_high_frequencies(tmp_path):
    """P120：归一化 bend=-1 / 0 / +1 映射为 0 / 8192 / 16383，实时宿主产出明显低/中/高基频。"""
    manifest = {
        "tracks": [{
            "name": "lead",
            "type": "sf2",
            "soundfont": str(_SF2.resolve()),
            "bank": 0,
            "program": 80,  # GM Square Lead（纯音色便于测基频）
            "gain": 0.8,
            "pan": 0.0,
            "bus": "master",
            "note": 69,
        }],
        "buses": [],
        "master": {"name": "master", "gain": 1.0, "pan": 0.0, "effects": []},
    }
    m_path = tmp_path / "bend_manifest.json"
    m_path.write_text(json.dumps(manifest), encoding="utf-8")

    def _measure_freq(bend_val: float) -> float:
        score = Score(
            title="bend",
            tempo=120.0,
            tracks=[
                Track(
                    name="lead",
                    instrument=Instrument(program="lead_square"),
                    notes=[_note(0.05, 0.65, pitch=69, vel=0.85)],
                    automation={"bend": [[0.0, bend_val], [0.6, bend_val]]},
                )
            ],
        )
        wav = (tmp_path / f"bend_{bend_val:+.1f}.wav").resolve()
        client = HostClient(m_path, port=_free_port(), device="null", sample_rate=48000.0, block_size=256)
        try:
            client.start(timeout=30.0)
            client.load_graph(score_to_graph(score, sample_rate=48000.0))
            client.offline_bounce(str(wav), start=0.0, duration=0.7, bit_depth=24)
        finally:
            client.stop()
        audio, sr = sf.read(str(wav), dtype="float32")
        seg = audio.mean(axis=1)[int(0.15 * sr) : int(0.55 * sr)]
        spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
        freqs = np.fft.rfftfreq(len(seg), 1.0 / sr)
        mask = (freqs >= 300.0) & (freqs <= 600.0)
        return float(freqs[mask][int(np.argmax(spec[mask]))])

    f_low = _measure_freq(-1.0)
    f_mid = _measure_freq(0.0)
    f_high = _measure_freq(1.0)
    # A4 = 440 Hz，GM 默认 ±2 半音：-1 -> ~392 Hz, 0 -> ~440 Hz, +1 -> ~494 Hz
    assert 380.0 < f_low < 410.0, f"expected ~392Hz, got {f_low}"
    assert 430.0 < f_mid < 450.0, f"expected ~440Hz, got {f_mid}"
    assert 480.0 < f_high < 510.0, f"expected ~494Hz, got {f_high}"


# ---------------- P125：Web /export 优先收敛至 live bounce 并优雅兜底 ----------------


def test_p125_web_export_prefers_live_bounce_and_falls_back_on_unsupported(tmp_path, monkeypatch):
    app = create_app(output_dir=tmp_path)
    client = TestClient(app)

    score = Score(
        title="p125",
        tempo=120.0,
        tracks=[
            Track(name="melody", instrument=Instrument(program="piano"), notes=[_note(0.0, 1.0, 60)]),
            Track(name="empty", instrument=Instrument(program="piano"), notes=[]),
        ],
    ).to_dict()
    r0 = client.post("/api/projects", json={"name": "p125", "score": score})
    assert r0.status_code == 200

    live = app.state.tsov.live
    bounce_calls: list[dict] = []

    def _fake_bounce(proj, *, out_wav, stems_dir=None, start=0.0, duration=None, bit_depth=16, tracks=None):
        bounce_calls.append({"out_wav": out_wav, "stems_dir": stems_dir, "start": start, "duration": duration, "bit_depth": bit_depth})
        sr = 48000
        n = max(1, int(round((duration or 1.0) * sr)))
        buf = np.full((n, 2), 0.25, dtype=np.float32)
        sub = {16: "PCM_16", 24: "PCM_24", 32: "FLOAT"}[int(bit_depth)]
        if out_wav:
            sf.write(out_wav, buf, sr, subtype=sub)
        if stems_dir:
            Path(stems_dir).mkdir(parents=True, exist_ok=True)
            sf.write(str(Path(stems_dir) / "track_0.wav"), buf, sr, subtype=sub)
        return {
            "ok": True,
            "sample_rate": float(sr),
            "duration": float(duration or 1.0),
            "stems": [{"track": 0, "name": "melody", "peak_dbfs": -12.0, "rms_dbfs": -14.0}],
        }

    monkeypatch.setattr(live, "bounce_offline", _fake_bounce)
    monkeypatch.setattr(live, "selected_tracks_for", lambda _name: [0])

    # 1. 优先走 live bounce，产出 mix + 重命名 stems + 补齐空轨 stem + MIDI
    r = client.post(
        "/api/projects/p125/export",
        json={"mix": True, "stems": True, "buses": True, "midi": True, "midi_stems": False, "bit_depth": "24"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["engine"] == "live"
    assert body["bit_depth"] == "PCM_24"
    assert body["samplerate"] == 48000
    assert Path(body["mix"]).is_file()
    assert set(body["stems"].keys()) == {"melody", "empty"}
    assert all(Path(p).is_file() for p in body["stems"].values())
    assert Path(body["midi"]).is_file()
    assert len(bounce_calls) == 1

    # 2. 若实时引擎报 LiveUnsupported（如含 VST2），自动回退离线导出（engine == "offline"）
    def _raise_unsupported(*_a, **_k):
        raise LiveUnsupported("VST2 轨不支持实时播放")

    monkeypatch.setattr(live, "bounce_offline", _raise_unsupported)
    if _SF2.is_file():
        r_fb = client.post(
            "/api/projects/p125/export",
            json={"mix": True, "stems": False, "buses": False, "midi": False},
        )
        assert r_fb.status_code == 200, r_fb.text
        assert r_fb.json()["engine"] == "offline"
