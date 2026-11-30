from __future__ import annotations

import json
from pathlib import Path

import pytest

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host.cache import StemStore, track_key
from tsov.host.freeze import freeze_fingerprint
from tsov.webapp.live_transport import LiveTransport, LiveUnsupported
from tsov.webapp.state import EventBus


class _Project:
    def __init__(self, score: Score, root: Path) -> None:
        self.name = "p"
        self.root = root
        self.score = score

    def attach_live(self, client) -> None:
        self._live_client = client


def _note(pitch=60):
    return Note(start=0.0, end=0.5, pitch_midi=pitch, pitch_hz=261.63, velocity=0.8)


def test_manifest_selects_vst3_tracks(tmp_path):
    transport = LiveTransport(EventBus())
    project = _Project(
        Score(tracks=[
            Track(name="lead", instrument=Instrument(backend="vst3", program="vst3:vendor/vst3/Dexed.vst3", volume=0.7),
                  notes=[_note()], pan=0.2),
            Track(name="empty"),
        ]),
        tmp_path,
    )
    tracks, selected = transport._manifest_for(project)
    assert selected == [0]
    assert tracks[0]["name"] == "lead"
    assert tracks[0]["gain"] == 0.7
    assert tracks[0]["pan"] == 0.2
    assert Path(tracks[0]["plugin"]).is_absolute()


def test_manifest_maps_gm_tracks_to_sf2(tmp_path):
    transport = LiveTransport(EventBus())
    project = _Project(
        Score(tracks=[
            Track(name="piano", instrument=Instrument(program="piano"), notes=[_note()]),
            Track(name="drums", instrument=Instrument(program="drums"), notes=[_note(36)]),
        ]),
        tmp_path,
    )
    tracks, selected = transport._manifest_for(project)
    assert selected == [0, 1]
    assert tracks[0]["type"] == "sf2"
    assert tracks[0]["bank"] == 0
    assert tracks[0]["program"] == 0
    assert Path(tracks[0]["soundfont"]).is_file()
    assert tracks[1]["bank"] == 128


def test_manifest_uses_track_soundfont_override(tmp_path):
    sf2 = tmp_path / "custom.sf2"
    sf2.write_bytes(b"fake-sf2")
    transport = LiveTransport(EventBus())
    project = _Project(
        Score(tracks=[
            Track(name="piano", instrument=Instrument(program="piano", soundfont=str(sf2)),
                  notes=[_note()]),
        ]),
        tmp_path,
    )
    tracks, _selected = transport._manifest_for(project)
    assert tracks[0]["soundfont"] == str(sf2)


def test_manifest_rejects_vst2_with_clear_hint(tmp_path):
    transport = LiveTransport(EventBus())
    project = _Project(
        Score(tracks=[
            Track(name="old", instrument=Instrument(program="vst2:legacy.dll"), notes=[_note()]),
        ]),
        tmp_path,
    )
    with pytest.raises(LiveUnsupported, match="VST2.*不支持实时"):
        transport._manifest_for(project)


def test_manifest_uses_frozen_asset(tmp_path):
    import numpy as np

    from tsov.host.freeze import freeze_fingerprint

    track = Track(name="frozen", instrument=Instrument(program="piano"), notes=[_note()])
    score = Score(tracks=[track])
    store = StemStore(tmp_path)
    asset_id = track_key(track, 44100)
    store.save(asset_id, np.zeros((44100, 2), dtype=np.float32), 44100)
    track.freeze = {
        "asset_id": asset_id,
        "content_hash": freeze_fingerprint(track, score, 44100),
        "sample_rate": 44100,
        "length": 1.0,
        "rendered_at": "",
    }
    tracks, selected = LiveTransport(EventBus())._manifest_for(_Project(score, tmp_path))
    assert selected == [0]
    assert tracks[0]["type"] == "audio"
    assert Path(tracks[0]["path"]) == store.path_for(asset_id)


def test_manifest_rejects_stale_frozen_asset(tmp_path):
    import numpy as np

    from tsov.host.freeze import freeze_fingerprint

    track = Track(name="frozen", instrument=Instrument(program="piano"), notes=[_note()])
    score = Score(tracks=[track])
    store = StemStore(tmp_path)
    asset_id = track_key(track, 44100)
    store.save(asset_id, np.zeros((44100, 2), dtype=np.float32), 44100)
    track.freeze = {
        "asset_id": asset_id,
        "content_hash": freeze_fingerprint(track, score, 44100),
        "sample_rate": 44100,
        "length": 1.0,
        "rendered_at": "",
    }
    track.notes[0].end = 1.0
    with pytest.raises(LiveUnsupported, match="过期"):
        LiveTransport(EventBus())._manifest_for(_Project(score, tmp_path))


def test_manifest_audio_track_preassembles_asset(tmp_path):
    import numpy as np
    import soundfile as sf

    (tmp_path / "audio").mkdir()
    sf.write(str(tmp_path / "audio" / "guitar.wav"),
             np.zeros((4410, 2), dtype=np.float32), 44100, subtype="FLOAT")
    track = Track(name="guitar", kind="audio", audio={"clips": [{
        "file": "audio/guitar.wav", "start": 0.0, "src_offset": 0.0,
        "src_len": None, "stretch": 1.0, "fade_in": 0.0, "fade_out": 0.0,
    }]})
    tracks, selected = LiveTransport(EventBus())._manifest_for(_Project(Score(tracks=[track]), tmp_path))
    assert selected == [0]
    assert tracks[0]["type"] == "audio"
    assert Path(tracks[0]["path"]).is_file()


def test_audio_asset_is_cached_between_plays(tmp_path):
    """B：同一组 clip 的音频资产只生成一次（不再每次 Play 重写数百 MB）。"""
    import time

    import numpy as np
    import soundfile as sf

    (tmp_path / "audio").mkdir()
    source = tmp_path / "audio" / "guitar.wav"
    sf.write(str(source), np.zeros((4410, 2), dtype=np.float32), 44100, subtype="FLOAT")
    track = Track(name="guitar", kind="audio", audio={"clips": [{
        "file": "audio/guitar.wav", "start": 0.0, "src_offset": 0.0,
        "src_len": None, "stretch": 1.0, "fade_in": 0.0, "fade_out": 0.0,
    }]})
    project = _Project(Score(tracks=[track]), tmp_path)
    transport = LiveTransport(EventBus())

    first = Path(transport._manifest_for(project)[0][0]["path"])
    mtime = first.stat().st_mtime_ns
    second = Path(transport._manifest_for(project)[0][0]["path"])
    assert second == first
    assert second.stat().st_mtime_ns == mtime        # 命中缓存：没有重写

    time.sleep(0.02)
    source.touch()                                   # 源素材更新 → 缓存失效重建
    transport._manifest_for(project)
    assert first.stat().st_mtime_ns > mtime


def test_prune_live_assets_keeps_current_only(tmp_path):
    """F：只保留当前 manifest 引用的资产，旧代资产清掉（.tsov-live 不再无限膨胀）。"""
    root = tmp_path / "proj"
    root.mkdir()
    out_dir = tmp_path / ".tsov-live"
    out_dir.mkdir()
    keep = out_dir / "proj-audio-0-aaaaaaaaaaaa.wav"
    stale = out_dir / "proj-audio-1-bbbbbbbbbbbb.wav"
    other = out_dir / "other-audio-0-cccccccccccc.wav"
    for p in (keep, stale, other):
        p.write_bytes(b"x" * 64)
    project = _Project(Score(tracks=[]), root)
    project.name = "proj"
    removed = LiveTransport._prune_assets(project, [{"type": "audio", "path": str(keep)}])
    assert removed == 1
    assert keep.is_file() and not stale.is_file() and other.is_file()


def test_existing_client_revalidates_frozen_asset(tmp_path):
    import numpy as np

    from tsov.host.freeze import freeze_fingerprint

    track = Track(name="frozen", instrument=Instrument(program="piano"), notes=[_note()])
    score = Score(tracks=[track])
    store = StemStore(tmp_path)
    asset_id = track_key(track, 44100)
    store.save(asset_id, np.zeros((44100, 2), dtype=np.float32), 44100)
    track.freeze = {
        "asset_id": asset_id, "content_hash": freeze_fingerprint(track, score, 44100),
        "sample_rate": 44100, "length": 1.0, "rendered_at": "",
    }
    transport = LiveTransport(EventBus())
    transport._client = object()
    transport._project_name = "p"
    project = _Project(score, tmp_path)
    project.name = "p"
    store.path_for(asset_id).unlink()
    with pytest.raises(LiveUnsupported, match="资产缺失"):
        transport._ensure_client(project)


def test_device_fallback_to_shared(tmp_path, monkeypatch):
    """S6：Exclusive 启动失败 → 自动尝试 Windows Audio 共享，并标记 device_fallback。"""
    import tsov.webapp.live_transport as lt

    class _FakeClient:
        attempts: list[str] = []

        def __init__(self, manifest, *, port, device, device_type, sample_rate, block_size):
            self.device_type = device_type
            self.info = {"sampleRate": 44100.0, "outputLatencySamples": 132}

        def start(self):
            _FakeClient.attempts.append(self.device_type)
            if self.device_type == "Exclusive":
                raise RuntimeError("device busy")

        def stop(self):
            pass

        def load_graph(self, graph, revision=0):
            self.revision = revision

    monkeypatch.setattr(lt, "HostClient", _FakeClient)
    _FakeClient.attempts = []
    transport = lt.LiveTransport(EventBus())
    project = _Project(
        Score(tracks=[Track(name="piano", instrument=Instrument(program="piano"), notes=[_note()])]),
        tmp_path,
    )
    client = transport._ensure_client(project)
    assert _FakeClient.attempts == ["Exclusive", "Windows Audio"]
    assert transport._device_type == "Windows Audio"
    assert client.revision == 0


def test_stop_times_out_on_hung_host():
    """S6：sidecar 无响应时 /play/stop 不能无限阻塞 Web 请求。"""
    import time
    import tsov.webapp.live_transport as lt

    class _Hang:
        def transport(self, *args, **kwargs):
            time.sleep(5)

    transport = lt.LiveTransport(EventBus())
    transport._client = _Hang()
    t0 = time.monotonic()
    r = transport.stop("p")
    assert r["ok"] is True
    assert time.monotonic() - t0 < 1.8


def test_stop_releases_device_but_keeps_sidecar(monkeypatch):
    """S6 perf：Stop 释放设备但保留 sidecar（下次 Play 只重开设备，不重建进程）。

    P86k 之后 stop 是**延迟**释放（默认 10s，留住设备让重播 2ms）——这里设 0 验立刻释放。
    """
    monkeypatch.setenv("TSOV_LIVE_RELEASE_DELAY", "0")
    class _Client:
        info = {"sampleRate": 44100.0}

        def __init__(self):
            self.transports = []
            self.stopped = False

        def transport(self, action, **kwargs):
            self.transports.append(action)
            if action == "release_device":
                return {"ok": True, "device_released": True}
            return {"ok": True}

        def stop(self):
            self.stopped = True

    transport = LiveTransport(EventBus())
    client = _Client()
    transport._client = client
    transport._project_name = "p"
    r = transport.stop("p")
    assert r["ok"] is True
    assert client.transports[0] == "stop"
    assert "release_device" in client.transports
    assert client.stopped is False           # 进程保活
    assert transport._client is client       # 仍绑定，下次 Play 复用


def test_stop_release_falls_back_to_shutdown_for_old_sidecar(monkeypatch):
    """旧 sidecar 不认识 release_device → 退回整进程关闭（设备必须释放）。"""
    monkeypatch.setenv("TSOV_LIVE_RELEASE_DELAY", "0")
    class _Client:
        info = {}

        def __init__(self):
            self.stopped = False

        def transport(self, action, **kwargs):
            if action == "release_device":
                raise RuntimeError("method not found")
            return {"ok": True}

        def stop(self):
            self.stopped = True

    transport = LiveTransport(EventBus())
    client = _Client()
    transport._client = client
    transport._project_name = "p"
    transport.stop("p")
    assert client.stopped is True
    assert transport._client is None


def test_idle_shutdown_reclaims_warm_sidecar(monkeypatch):
    """常驻 sidecar 空闲超时后回收（默认 600s，可配）——设备已释放，内存别一直占着。"""
    import time

    monkeypatch.setenv("TSOV_LIVE_IDLE_SHUTDOWN", "0.1")

    class _Client:
        info = {}

        def __init__(self):
            self.stopped = False

        def transport(self, action, **kwargs):
            return {"ok": True}

        def stop(self):
            self.stopped = True

    transport = LiveTransport(EventBus())
    client = _Client()
    transport._client = client
    transport._project_name = "p"
    transport.stop("p")
    time.sleep(0.5)
    assert client.stopped is True
    assert transport._client is None


def test_project_switch_shuts_down_warm_client(tmp_path, monkeypatch):
    """换工程必须丢掉旧 sidecar（漏关会让旧工程的活图/设备常驻，甚至串音）。"""
    import tsov.webapp.live_transport as lt

    transport = LiveTransport(EventBus())
    transport._client = object()
    transport._project_name = "old"
    stopped = []
    monkeypatch.setattr(transport, "_shutdown_client",
                        lambda **kwargs: stopped.append(kwargs.get("send_stop", True)))
    monkeypatch.setattr(transport, "_manifest_for",
                        lambda _p: ([{"type": "sf2", "name": "p", "gain": 1.0, "pan": 0.0,
                                      "note": 60, "soundfont": "x", "bank": 0, "program": 0}], [0]))

    def _no_spawn(*args, **kwargs):
        raise RuntimeError("no spawn in this test")

    monkeypatch.setattr(lt, "HostClient", _no_spawn)
    project = _Project(
        Score(tracks=[Track(name="piano", instrument=Instrument(program="piano"), notes=[_note()])]),
        tmp_path,
    )
    project.name = "new"
    with pytest.raises(RuntimeError):
        transport._ensure_client(project)
    assert stopped, "切换到别的工程时没有关闭旧 sidecar"


def test_play_acquires_device_after_release(tmp_path, monkeypatch):
    """停播释放设备后，再 Play 先 acquire_device 再 loop/seek/play（不重建 sidecar）。"""
    class _Client:
        info = {"sampleRate": 44100.0, "outputLatencySamples": 132}
        revision = 1

        def __init__(self):
            self.actions = []

        def transport(self, action, **kwargs):
            self.actions.append(action)
            if action == "acquire_device":
                return {"ok": True, "sampleRate": 44100.0, "blockSize": 132,
                        "outputLatencySamples": 132}
            return {"ok": True}

        def state(self):
            return {"playing": False, "playhead": 0}

    project = _Project(
        Score(tracks=[Track(name="piano", instrument=Instrument(program="piano"), notes=[_note()])]),
        tmp_path,
    )
    transport = LiveTransport(EventBus())
    client = _Client()
    monkeypatch.setattr(transport, "_ensure_client", lambda _p: client)
    transport.play(project)
    assert client.actions[0] == "acquire_device"
    assert "seek" in client.actions and "play" in client.actions
    assert client.info["sampleRate"] == 44100.0
    transport.stop("p")


def test_manifest_rejects_unknown_program_with_notes(tmp_path):
    transport = LiveTransport(EventBus())
    project = _Project(
        Score(tracks=[Track(name="odd", instrument=Instrument(program="theremin"), notes=[_note()])]),
        tmp_path,
    )
    with pytest.raises(LiveUnsupported):
        transport._manifest_for(project)


class _ReloadClient:
    info = {"sampleRate": 44100.0}
    revision = 1

    def __init__(self):
        self.restarted = False
        self.loaded = None
        self.transports = []

    def state(self):
        return {"playing": False, "playhead": 0}

    def restart(self):
        self.restarted = True
        self.revision = 0
        return {"sampleRate": 44100.0}

    def load_graph(self, graph, revision=0):
        self.loaded = graph
        self.revision = 1
        return {"ok": True, "revision": 1}

    def transport(self, action, **params):
        self.transports.append((action, params))
        return {"ok": True}


def test_reload_editor_state_updates_manifest_and_restarts(tmp_path):
    plugin = tmp_path / "A.vst3"
    plugin.write_bytes(b"plugin")
    state = tmp_path / "A.state"
    state.write_bytes(b"state")
    project = _Project(
        Score(tracks=[Track(name="lead", instrument=Instrument(program=f"vst3:{plugin}"),
                            notes=[_note()])]),
        tmp_path,
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"name": "lead", "plugin": str(plugin), "state": ""}]),
                        encoding="utf-8")
    client = _ReloadClient()
    transport = LiveTransport(EventBus())
    transport._client = client
    transport._project = project
    transport._project_name = "p"
    transport._manifest = manifest
    transport._selected = [0]

    result = transport.reload_editor_state("p", str(plugin), str(state))

    assert result["ok"] is True
    assert client.restarted is True
    assert client.loaded is not None
    assert json.loads(manifest.read_text(encoding="utf-8"))[0]["state"] == str(state.resolve())


def test_prewarm_releases_device_immediately(tmp_path, monkeypatch):
    """prewarm 只做进程与活图预热，必须立刻释放独占设备，避免打开页面后锁死 GP-50 抢占浏览器试听。"""
    monkeypatch.setenv("TSOV_LIVE_RELEASE_DELAY", "10")

    class _Client:
        info = {"sampleRate": 44100.0}

        def __init__(self):
            self.actions = []

        def transport(self, action, **kwargs):
            self.actions.append(action)
            if action == "release_device":
                return {"ok": True, "device_released": True}
            return {"ok": True}

        def stop(self):
            pass

    project = _Project(
        Score(tracks=[Track(name="piano", instrument=Instrument(program="piano"), notes=[_note()])]),
        tmp_path,
    )
    transport = LiveTransport(EventBus())
    client = _Client()

    def _fake_ensure(_proj):
        transport._client = client
        transport._project = project
        transport._project_name = project.name
        return client

    monkeypatch.setattr(transport, "_ensure_client", _fake_ensure)
    res = transport.prewarm(project)
    assert res["ok"] is True and res["warmed"] is True
    assert "release_device" in client.actions
    assert transport._release_timer is None
    transport._cancel_idle_shutdown()


def test_stop_release_now_bypasses_delay(monkeypatch):
    """stop(release_now=True) 绕过 10s 延迟，立刻释放设备（供浏览器试听切入）。"""
    monkeypatch.setenv("TSOV_LIVE_RELEASE_DELAY", "10")

    class _Client:
        info = {"sampleRate": 44100.0}

        def __init__(self):
            self.actions = []

        def transport(self, action, **kwargs):
            self.actions.append(action)
            if action == "release_device":
                return {"ok": True, "device_released": True}
            return {"ok": True}

        def stop(self):
            pass

    transport = LiveTransport(EventBus())
    client = _Client()
    transport._client = client
    transport._project_name = "p"
    res = transport.stop("p", release_now=True)
    assert res["ok"] is True
    assert client.actions == ["stop", "release_device"]
    assert transport._release_timer is None
    transport._cancel_idle_shutdown()
