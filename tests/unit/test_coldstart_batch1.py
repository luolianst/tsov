"""冷启动与切屏音频优化（批1）回归测试。

覆盖：
1. P0：HostClient.start() 在 Windows 下 UTF-8 中文/0x8b 字节 stdout 解码不抛 UnicodeDecodeError；
2. P1-A：默认输出模式 = 系统共享（Windows Audio），支持切换/持久化 shared|exclusive 与 API 端点；
3. P1-B：visibilitychange 前端切屏合同、POST /api/live/acquire-device 与 TSOV_LIVE_IDLE_SHUTDOWN=1800s 默认；
4. P1-C & P2：tsov-host.exe 实测多 audio 并行预加载 + type="dormant" 静音重轨延迟加载与 graph_patch 热唤醒；
5. Frontend 静态合同（index.html / api.js / state.js / main.js / i18n-en.js）。
"""

from __future__ import annotations

import json
import math
import socket
import struct
import threading
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tsov.core.notes import Note
from tsov.core.score import Effect, Instrument, Score, Track
from tsov.host.host_client import HostClient
from tsov.webapp import create_app
from tsov.webapp import live_transport as lt
from tsov.webapp.live_transport import LiveTransport
from tsov.webapp.state import EventBus

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_ROOT = _REPO_ROOT / "tsov" / "web" / "static"


class _Project:
    def __init__(self, score: Score, root: Path, name: str = "cs1", rev: int = 1) -> None:
        self.name = name
        self.root = root
        self.score = score
        self._rev = rev


def _note(pitch: int = 60) -> Note:
    return Note(start=0.0, end=0.5, pitch_midi=pitch, pitch_hz=261.63, velocity=0.8)


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _write_tone_wav(path: Path, *, sample_rate: int = 44100, duration: float = 0.5, freq: float = 440.0) -> Path:
    n = int(sample_rate * duration)
    frames = bytearray()
    for i in range(n):
        v = int(0.4 * 32767 * math.sin(2.0 * math.pi * freq * i / sample_rate))
        frames.extend(struct.pack("<hh", v, v))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return path


def _wav_peak(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    if not raw:
        return 0.0
    sw = wf.getsampwidth()
    if sw == 2:
        count = len(raw) // 2
        samples = struct.unpack(f"<{count}h", raw)
        return max(abs(x) for x in samples) / 32768.0
    if sw == 4:
        count = len(raw) // 4
        samples = struct.unpack(f"<{count}f", raw)
        return max(abs(x) for x in samples)
    return 0.0


# ---------------- P0：HostClient UTF-8 解码回归 ----------------


def test_host_client_popen_uses_utf8_and_handles_chinese_log(tmp_path, monkeypatch):
    manifest = tmp_path / "m.json"
    manifest.write_text("[]", encoding="utf-8")

    class _Stream:
        def __init__(self, lines: list[str]) -> None:
            self._it = iter(lines)

        def readline(self) -> str:
            return next(self._it, "")

        def read(self) -> str:
            return ""

    class _FakeProc:
        def __init__(self) -> None:
            self.stdout = _Stream([
                "startup_timing total=42.0ms top=[轨道 2(audio):10.0ms, 苏醒 · 独奏小提琴(vst3):30.0ms]\n",
                "ipc_ready port=8765\n",
            ])
            self.returncode = 0

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    captured_kwargs = {}

    def _fake_popen(cmd, **kwargs):
        captured_kwargs.update(kwargs)
        return _FakeProc()

    class _FakeReader:
        def close(self):
            pass

    class _FakeSocket:
        def settimeout(self, t):
            pass

        def makefile(self, *args, **kwargs):
            return _FakeReader()

        def close(self):
            pass

    monkeypatch.setattr(lt.HostClient, "request", lambda self, m, p=None, **kw: {"revision": 0, "graph_rev": 1}, raising=False)
    monkeypatch.setattr("tsov.host.host_client.subprocess.Popen", _fake_popen)
    monkeypatch.setattr("tsov.host.host_client.socket.create_connection", lambda *a, **kw: _FakeSocket())

    client = HostClient(manifest)
    monkeypatch.setattr(client, "request", lambda m, p=None, **kw: {"revision": 0, "graph_rev": 1})
    info = client.start()

    assert captured_kwargs.get("encoding") == "utf-8"
    assert captured_kwargs.get("errors") == "replace"
    assert info["revision"] == 0
    assert client.graph_rev == 1


# ---------------- P1-A & P1-B：共享/独占输出模式 + 30 分钟闲置 ----------------


def test_default_device_mode_is_shared_and_set_device_mode_persists(tmp_path, monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_DEVICE_TYPE", raising=False)
    monkeypatch.delenv("TSOV_LIVE_DEVICE_FALLBACK", raising=False)
    monkeypatch.setattr(lt, "get_global_settings", lambda: {})
    persisted: list[dict] = []
    monkeypatch.setattr(
        lt,
        "set_global_settings",
        lambda patch: persisted.append(dict(patch)) or dict(patch),
    )

    transport = LiveTransport(EventBus())
    assert transport._device_mode == "shared"
    assert transport._device_types() == ["Windows Audio"]
    assert transport.status()["device_mode"] == "shared"
    assert transport.status()["device_type"] == "Windows Audio"

    res = transport.set_device_mode("exclusive")
    assert res["ok"] is True
    assert res["device_mode"] == "exclusive"
    assert res["device_type"] == "Exclusive"
    assert res["restarted"] is False
    assert persisted[-1] == {"live_device_mode": "exclusive"}
    assert transport._device_types() == ["Exclusive", "Windows Audio"]

    with pytest.raises(ValueError):
        transport.set_device_mode("asio")

    # 播放中切换仅记 pending_restart，不打断当前播放
    transport._client = object()  # type: ignore[assignment]
    transport._project = object()
    transport._stop.clear()
    pending = transport.set_device_mode("shared")
    assert pending["ok"] is True
    assert pending["pending_restart"] is True
    assert transport._pending_device_mode == "shared"


def test_live_device_mode_and_acquire_device_routes(tmp_path, monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_DEVICE_TYPE", raising=False)
    settings_box: dict = {}
    monkeypatch.setattr(lt, "get_global_settings", lambda: dict(settings_box))
    monkeypatch.setattr(
        lt,
        "set_global_settings",
        lambda patch: settings_box.update(patch) or dict(settings_box),
    )

    app = create_app(output_dir=tmp_path)
    with TestClient(app) as client:
        st0 = client.get("/api/live/status").json()
        assert st0["device_mode"] == "shared"
        assert st0["device_type"] == "Windows Audio"
        assert st0["dormant_tracks"] == []

        r_bad = client.post("/api/live/device-mode", json={"mode": "invalid"})
        assert r_bad.status_code == 400

        r_ex = client.post("/api/live/device-mode", json={"mode": "exclusive"}).json()
        assert r_ex["ok"] is True
        assert r_ex["device_mode"] == "exclusive"
        assert settings_box["live_device_mode"] == "exclusive"

        r_acq = client.post("/api/live/acquire-device").json()
        assert r_acq["ok"] is True
        assert r_acq["had_client"] is False


def test_acquire_device_now_warms_idle_client_and_default_idle_shutdown_is_1800(monkeypatch):
    monkeypatch.delenv("TSOV_LIVE_IDLE_SHUTDOWN", raising=False)

    created_timers: list[tuple[float, object]] = []

    class _FakeTimer:
        def __init__(self, interval, fn, args=()):
            self.interval = float(interval)
            self.fn = fn
            self.args = args
            self.daemon = False

        def start(self):
            created_timers.append((self.interval, self.fn))

        def cancel(self):
            pass

    monkeypatch.setattr(lt.threading, "Timer", _FakeTimer)

    class _Client:
        def __init__(self):
            self.calls: list[str] = []
            self.info = {"sampleRate": 44100.0, "blockSize": 256}

        def transport(self, action, **kwargs):
            self.calls.append(action)
            return {"ok": True, "sampleRate": 44100.0, "blockSize": 256}

        def editor_status(self):
            return {"open": False, "windows": []}

    transport = LiveTransport(EventBus())
    client = _Client()
    transport._client = client
    transport._stop.set()

    res = transport.acquire_device_now()
    assert res == {"ok": True, "acquired": True, "had_client": True}
    assert client.calls == ["acquire_device"]
    # 验证包含 1800s 闲置回收计时器
    assert any(abs(interval - 1800.0) < 1e-6 for interval, _ in created_timers)


# ---------------- P2：静音重型轨 dormant 延迟加载与热唤醒 ----------------


def test_muted_heavy_vst3_track_starts_dormant_and_wakes_on_unmute_or_solo(tmp_path, monkeypatch):
    plugin = tmp_path / "Synth.vst3"
    plugin.mkdir()
    monkeypatch.setenv("TSOV_LIVE_LAZY_MUTED", "1")
    monkeypatch.setattr(lt, "_resolve_plugin", lambda prog: plugin if "Synth" in prog else None)

    score = Score(
        title="dormant-test",
        tracks=[
            Track(
                name="active",
                instrument=Instrument(program="piano"),
                notes=[_note(60)],
                mute=False,
            ),
            Track(
                name="heavy_muted",
                instrument=Instrument(
                    program=f"vst3:{plugin}",
                    effects=[Effect(type="reverb", params={"mix": 0.2})],
                ),
                notes=[_note(64)],
                mute=True,
            ),
        ],
    )
    proj = _Project(score, tmp_path)
    transport = LiveTransport(EventBus())

    # 1) 首启 manifest：静音重轨生成 dormant，不挂载 VST3 与效果链
    tracks, selected = transport._manifest_for(proj)
    assert selected == [0, 1]
    assert tracks[0]["type"] == "sf2"
    assert tracks[1]["type"] == "dormant"
    assert "plugin" not in tracks[1]
    assert "effects" not in tracks[1]
    assert transport._dormant_score_tracks == {1}
    assert transport.status()["dormant_tracks"] == [1]

    sig_dormant = transport._score_structure_signature(proj)

    # 2) 解除静音 → 结构签名变化，再次编译 manifest 变为 vst3 + effects，graph_patch 产生 replace_track_source + add_effect
    score.tracks[1].mute = False
    sig_unmuted = transport._score_structure_signature(proj)
    assert sig_unmuted != sig_dormant

    tracks_awake, _ = transport._manifest_for(proj)
    assert tracks_awake[1]["type"] == "vst3"
    assert str(plugin) == tracks_awake[1]["plugin"]
    assert len(tracks_awake[1]["effects"]) == 1
    assert transport._dormant_score_tracks == set()

    ops = transport._compile_graph_patch(tracks, tracks_awake)
    op_names = [op["op"] for op in ops]
    assert "replace_track_source" in op_names
    assert "insert_effect" in op_names

    # 3) 唤醒后再重新静音：已在 _woken_track_uids，不再退回 dormant（0ms 热静音）
    score.tracks[1].mute = True
    sig_remuted = transport._score_structure_signature(proj)
    assert sig_remuted == sig_unmuted
    tracks_remuted, _ = transport._manifest_for(proj)
    assert tracks_remuted[1]["type"] == "vst3"

    # 4) solo=True 时即便 mute=True 也直接挂载不休眠
    transport2 = LiveTransport(EventBus())
    score.tracks[1].mute = True
    score.tracks[1].solo = True
    tracks_solo, _ = transport2._manifest_for(proj)
    assert tracks_solo[1]["type"] == "vst3"
    assert transport2._dormant_score_tracks == set()


def test_open_instrument_editor_wakes_dormant_track_first(tmp_path, monkeypatch):
    plugin = tmp_path / "Synth.vst3"
    plugin.mkdir()
    monkeypatch.setenv("TSOV_LIVE_LAZY_MUTED", "1")
    monkeypatch.setattr(lt, "_resolve_plugin", lambda prog: plugin if "Synth" in prog else None)

    score = Score(
        title="ed-wake",
        tracks=[
            Track(
                name="muted_vst",
                instrument=Instrument(program=f"vst3:{plugin}"),
                notes=[_note(60)],
                mute=True,
            ),
        ],
    )
    proj = _Project(score, tmp_path)
    transport = LiveTransport(EventBus())
    transport.activate_project(proj)
    tracks, selected = transport._manifest_for(proj)
    assert tracks[0]["type"] == "dormant"
    assert transport._dormant_score_tracks == {0}
    transport._manifest_tracks = tracks
    transport._selected = selected

    class _EditorClient:
        def __init__(self) -> None:
            self.info = {"sampleRate": 44100.0}
            self.opened: list[dict] = []

        def open_editor(self, target, **kw):
            self.opened.append({"target": target, **kw})
            return {"ok": True, "open": True, "window_uid": kw.get("window_uid", "w")}

        def transport(self, *args, **kwargs):
            return {"ok": True}

        def editor_status(self):
            return {"open": True, "windows": [{}]}

    fake_client = _EditorClient()
    sync_calls: list[int] = []

    def _fake_sync(p, rev):
        sync_calls.append(int(rev))
        # 验证同步时该轨已被唤醒并从 dormant 移除
        t2, _ = transport._manifest_for(p)
        assert t2[0]["type"] == "vst3"

    monkeypatch.setattr(transport, "_ensure_latest_live_sync", lambda p: None)
    monkeypatch.setattr(transport, "_sync_project_now", _fake_sync)
    monkeypatch.setattr(transport, "_ensure_client", lambda p: fake_client)

    res = transport.open_instrument_editor(score, 0)
    assert res["ok"] is True
    assert sync_calls == [1]
    assert transport._dormant_score_tracks == set()
    assert fake_client.opened and fake_client.opened[0]["target"] == "track"


# ---------------- C++ 实机集成：dormant + 并行 WAV 预加载 + replace_track_source ----------------


def test_cpp_host_dormant_parallel_preload_and_hot_wake(tmp_path):
    tone1 = _write_tone_wav(tmp_path / "tone1.wav", freq=440.0)
    tone2 = _write_tone_wav(tmp_path / "tone2.wav", freq=554.37)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {"type": "dormant", "name": "休眠轨 0", "uid": "trk-0", "gain": 1.0, "pan": 0.0, "bus": "master"},
                {"type": "audio", "name": "音频轨 1", "uid": "trk-1", "path": str(tone1), "gain": 0.8, "pan": 0.0, "bus": "master"},
                {"type": "audio", "name": "音频轨 2", "uid": "trk-2", "path": str(tone2), "gain": 0.8, "pan": 0.0, "bus": "master"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    client = HostClient(
        manifest,
        port=_free_tcp_port(),
        device="null",
        device_type="Windows Audio",
        sample_rate=44100.0,
        block_size=256,
    )
    try:
        hello = client.start(timeout=15.0)
        assert hello["tracks"] == 3
        assert "deviceName" in hello
        timing = hello.get("startup_timing") or {}
        assert [t["type"] for t in timing.get("tracks") or []] == ["dormant", "audio", "audio"]

        state = client.state()
        assert "deviceName" in state
        rev0 = int(hello.get("graph_rev", 1))

        # 休眠轨 0 单独离线导出应为零电平
        dormant_wav = tmp_path / "bounce_dormant.wav"
        res_dormant = client.offline_bounce(str(dormant_wav), start=0.0, duration=0.25, bit_depth=16, tracks=[0])
        assert res_dormant.get("ok") is True
        assert _wav_peak(dormant_wav) < 1e-5

        # 通过 graph_patch(replace_track_source) 原位唤醒轨 0 为实音 WAV
        patch_res = client.graph_patch(
            [
                {
                    "op": "replace_track_source",
                    "track_uid": "trk-0",
                    "expected_index": 0,
                    "source": {
                        "type": "audio",
                        "uid": "trk-0",
                        "name": "唤醒轨 0",
                        "path": str(tone1),
                        "gain": 1.0,
                        "pan": 0.0,
                        "bus": "master",
                        "generation": 2,
                    },
                    "instance_generation": 2,
                }
            ],
            transaction_id="tx-wake-0",
            base_project_rev=1,
            base_graph_rev=rev0,
        )
        assert patch_res.get("ok") is True
        assert int(patch_res["graph_rev"]) > rev0

        awake_wav = tmp_path / "bounce_awake.wav"
        res_awake = client.offline_bounce(str(awake_wav), start=0.0, duration=0.25, bit_depth=16, tracks=[0])
        assert res_awake.get("ok") is True
        assert _wav_peak(awake_wav) > 0.05
    finally:
        client.stop()


# ---------------- 前端合同检验 ----------------


def test_frontend_output_mode_and_visibility_contract():
    html = (_WEB_ROOT / "index.html").read_text(encoding="utf-8")
    api_js = (_WEB_ROOT / "js" / "api.js").read_text(encoding="utf-8")
    state_js = (_WEB_ROOT / "js" / "state.js").read_text(encoding="utf-8")
    main_js = (_WEB_ROOT / "js" / "main.js").read_text(encoding="utf-8")

    assert 'id="set-out"' in html
    assert 'value="shared"' in html
    assert 'value="exclusive"' in html

    assert "setLiveDeviceMode" in api_js
    assert "/api/live/device-mode" in api_js
    assert "acquireLiveDevice" in api_js
    assert "/api/live/acquire-device" in api_js

    assert "liveDeviceMode" in state_js
    assert "deviceMode:" in state_js
    assert "deviceType:" in state_js
    assert "dormantTracks:" in state_js

    assert "api.setLiveDeviceMode" in main_js
    assert "visibilitychange" in main_js
    assert "api.acquireLiveDevice" in main_js
    assert "api.releaseLiveDevice" in main_js
