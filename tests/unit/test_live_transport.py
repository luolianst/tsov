from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tsov.core.notes import Note
from tsov.core.score import Bus, Effect, Instrument, Score, Track
from tsov.host.cache import StemStore, track_key
from tsov.host.freeze import freeze_fingerprint
from tsov.host.host_client import HostClient
from tsov.host.params import effect_param_ranges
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


def test_host_client_pause_uses_transport_rpc(monkeypatch):
    """M1：HostClient.pause() 必须发送既有的 transport pause 动作。"""

    client = HostClient("manifest.json")
    calls = []

    def _transport(action, **params):
        calls.append((action, params))
        return {"ok": True, "playhead": 123}

    monkeypatch.setattr(client, "transport", _transport)
    assert client.pause() == {"ok": True, "playhead": 123}
    assert calls == [("pause", {})]


def test_host_client_set_metronome_only_sends_explicit_optional_fields(monkeypatch):
    client = HostClient("manifest.json")
    calls = []

    def _transport(action, **params):
        calls.append((action, params))
        return {"ok": True}

    monkeypatch.setattr(client, "transport", _transport)
    assert client.set_metronome(True, tempo=132.5, time_signature="6/8") == {"ok": True}
    assert client.set_metronome(False) == {"ok": True}
    assert calls == [
        ("metronome", {"enabled": True, "tempo": 132.5, "time_signature": "6/8"}),
        ("metronome", {"enabled": False}),
    ]


def test_manifest_serializes_all_builtin_effects_with_clamped_params():
    expected_kinds = {
        "reverb",
        "delay",
        "compressor",
        "chorus",
        "distortion",
        "gain",
        "highpass",
        "lowpass",
        "limiter",
        "brickwall",
        "phaser",
    }
    ranges = effect_param_ranges()
    assert set(ranges) == expected_kinds

    effects = []
    for kind, params in ranges.items():
        raw = {"unknown_key": 123.0}
        for index, (key, rng) in enumerate(params.items()):
            if rng is None:
                raw[key] = 0.25
                continue
            lo, hi = rng
            raw[key] = hi + 10.0 if index % 2 == 0 else lo - 10.0
        effects.append(Effect(type=kind, params=raw))
    effects[0].enabled = False

    transport = LiveTransport(EventBus())
    out = transport._manifest_effects_for(
        _Project(Score(), Path(".")),
        effects,
        target="track",
        track_idx=2,
    )

    assert len(out) == 11
    assert [item["type"] for item in out] == ["builtin"] * 11
    assert [item["kind"] for item in out] == list(ranges)
    for effect, item in zip(effects, out):
        assert item["name"] == item["kind"]
        expected_params = {}
        for key, (lo, hi) in ranges[item["kind"]].items():
            expected_params[key] = min(float(hi), max(float(lo), effect.params[key]))
        assert item["params"] == expected_params
        assert "unknown_key" not in item["params"]
    assert out[0]["bypass"] is True
    assert all(item["bypass"] is False for item in out[1:])


def test_manifest_rejects_unknown_effect_type_with_slot_context():
    transport = LiveTransport(EventBus())
    with pytest.raises(
        LiveUnsupported,
        match=r"track\[4\] 效果槽 \[2\] 不支持的效果类型：mystery",
    ):
        transport._manifest_effects_for(
            _Project(Score(), Path(".")),
            [Effect(type="gain"), Effect(type="delay"), Effect(type="mystery")],
            target="track",
            track_idx=4,
        )


def test_builtin_param_and_bypass_changes_hot_update_without_restart(monkeypatch):
    class _Client:
        def __init__(self):
            self.params_calls = []
            self.bypass_calls = []

        def apply_params(self, target, params, track=0, fx_index=0):
            self.params_calls.append((target, dict(params), int(track), int(fx_index)))
            return {"ok": True}

        def set_effect_bypass(self, target, fx_index, bypass, track=0):
            self.bypass_calls.append((target, int(fx_index), bool(bypass), int(track)))
            return {"ok": True}

    base_track = {
        "type": "sf2",
        "name": "piano",
        "gain": 1.0,
        "pan": 0.0,
        "note": 60,
        "soundfont": "system.sf2",
        "bank": 0,
        "program": 0,
    }
    old_track = {
        **base_track,
        "effects": [{
            "type": "builtin",
            "kind": "reverb",
            "name": "reverb",
            "params": {"room_size": 0.2},
            "bypass": False,
        }],
    }
    new_track = {
        **base_track,
        "effects": [{
            "type": "builtin",
            "kind": "reverb",
            "name": "reverb",
            "params": {"room_size": 0.8},
            "bypass": True,
        }],
    }
    changed_kind = {
        **base_track,
        "effects": [{
            "type": "builtin",
            "kind": "delay",
            "name": "delay",
            "params": {"delay_seconds": 0.2},
            "bypass": False,
        }],
    }
    assert LiveTransport._structural_signature([old_track], []) == (
        LiveTransport._structural_signature([new_track], [])
    )
    assert LiveTransport._structural_signature([old_track], []) != (
        LiveTransport._structural_signature([changed_kind], [])
    )

    client = _Client()
    transport = LiveTransport(EventBus())
    transport._client = client
    transport._project_name = "p"
    transport._manifest_tracks = [old_track]
    transport._manifest_master_effects = []
    transport._manifest_state_signatures = {}
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_manifest_for", lambda _project: ([new_track], [0]))
    monkeypatch.setattr(transport, "_prune_assets", lambda _project, _tracks: 0)

    def _unexpected_restart(**_kwargs):
        raise AssertionError("built-in parameter edit restarted the sidecar")

    monkeypatch.setattr(transport, "_shutdown_client", _unexpected_restart)
    project = _Project(Score(), Path("."))
    project.name = "p"

    assert transport._ensure_client(project) is client
    assert client.params_calls == [("effect", {"room_size": 0.8}, 0, 0)]
    assert client.bypass_calls == [("effect", 0, True, 0)]


def test_manifest_document_serializes_buses_and_keeps_legacy_array():
    tracks = [{"name": "piano", "bus": "drums"}]
    buses = [{"name": "drums", "gain": 0.6, "pan": 0.1, "mute": False, "effects": []}]
    master = [{"type": "builtin", "kind": "limiter", "name": "limiter", "params": {}}]

    assert LiveTransport._manifest_document(tracks, []) == tracks
    assert LiveTransport._manifest_document(tracks, master) == {
        "tracks": tracks,
        "buses": [],
        "master_effects": master,
    }
    assert LiveTransport._manifest_document(tracks, master, buses) == {
        "tracks": tracks,
        "buses": buses,
        "master_effects": master,
    }


def test_manifest_serializes_bus_effects_and_track_bus(monkeypatch):
    score = Score(
        tracks=[
            Track(
                name="piano",
                instrument=Instrument(program="piano"),
                notes=[_note()],
                bus="drums",
            )
        ],
        buses=[
            Bus(
                name="drums",
                volume=0.6,
                pan=0.2,
                effects=[Effect(type="reverb", params={"room_size": 0.4})],
            )
        ],
    )
    transport = LiveTransport(EventBus())
    project = _Project(score, Path("."))

    tracks, selected = transport._manifest_for(project)

    assert selected == [0]
    assert tracks[0]["bus"] == "drums"
    assert len(transport._manifest_buses) == 1
    bus_item = transport._manifest_buses[0]
    assert bus_item["name"] == "drums"
    assert bus_item["gain"] == 0.6
    assert bus_item["pan"] == 0.2
    assert bus_item["mute"] is False
    assert isinstance(bus_item.get("uid"), str) and bus_item["uid"]
    assert len(bus_item["effects"]) == 1
    fx_item = bus_item["effects"][0]
    assert fx_item["type"] == "builtin"
    assert fx_item["kind"] == "reverb"
    assert fx_item["name"] == "reverb"
    assert fx_item["params"] == {"room_size": 0.4}
    assert fx_item["bypass"] is False
    assert isinstance(fx_item.get("uid"), str) and fx_item["uid"]


def test_ensure_client_hot_updates_builtin_and_vst3_bus_effects(monkeypatch):
    class _Client:
        def __init__(self):
            self.params_calls = []
            self.bypass_calls = []
            self.load_state_calls = []

        def apply_params(self, target, params, track=0, fx_index=0, bus=None):
            self.params_calls.append(
                (target, dict(params), int(track), int(fx_index), bus)
            )
            return {"ok": True}

        def set_effect_bypass(self, target, fx_index, bypass, track=0, bus=None):
            self.bypass_calls.append(
                (target, int(fx_index), bool(bypass), int(track), bus)
            )
            return {"ok": True}

        def load_state(self, target, state_path, track=0, fx_index=0, bus=None):
            self.load_state_calls.append(
                (target, str(state_path), int(track), int(fx_index), bus)
            )
            return {"ok": True}

    track = {
        "type": "sf2",
        "name": "piano",
        "bus": "drums",
        "gain": 1.0,
        "pan": 0.0,
        "mute": False,
        "note": 60,
        "soundfont": "system.sf2",
        "bank": 0,
        "program": 0,
    }
    old_bus = {
        "name": "drums",
        "gain": 1.0,
        "pan": 0.0,
        "mute": False,
        "effects": [
            {
                "type": "builtin",
                "kind": "reverb",
                "name": "reverb",
                "params": {"room_size": 0.2},
                "bypass": False,
            },
            {
                "type": "vst3",
                "plugin": "C:/Fx.vst3",
                "name": "Fx",
                "params": {"Mix": 0.2},
                "bypass": False,
            },
        ],
    }
    new_bus = {
        **old_bus,
        "effects": [
            {
                **old_bus["effects"][0],
                "params": {"room_size": 0.8},
                "bypass": True,
            },
            {
                **old_bus["effects"][1],
                "params": {"Mix": 0.7},
                "bypass": True,
            },
        ],
    }
    client = _Client()
    transport = LiveTransport(EventBus())
    transport._client = client
    transport._project_name = "p"
    transport._manifest_tracks = [track]
    transport._manifest_buses = [old_bus]
    transport._manifest_master_effects = []
    transport._manifest_state_signatures = {}

    def _current_manifest(_project):
        transport._manifest_buses = [new_bus]
        transport._manifest_master_effects = []
        return [track], [0]

    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_manifest_for", _current_manifest)
    monkeypatch.setattr(transport, "_prune_assets", lambda _project, _tracks: 0)
    monkeypatch.setattr(
        transport,
        "_shutdown_client",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("sidecar restarted")),
    )

    assert transport._ensure_client(_Project(Score(), Path("."))) is client
    assert client.params_calls == [
        ("bus_effect", {"room_size": 0.8}, 0, 0, "drums"),
        ("bus_effect", {"Mix": 0.7}, 0, 1, "drums"),
    ]
    assert client.bypass_calls == [
        ("bus_effect", 0, True, 0, "drums"),
        ("bus_effect", 1, True, 0, "drums"),
    ]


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

    monkeypatch.setenv("TSOV_LIVE_DEVICE_TYPE", "Exclusive")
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
            self.metronome_calls = []

        def set_metronome(self, enabled, tempo=None, time_signature=None):
            self.metronome_calls.append((bool(enabled), tempo, time_signature))
            return {"ok": True}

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
    result = transport.play(project, metronome=False)
    assert client.actions[0] == "acquire_device"
    assert "seek" in client.actions and "play" in client.actions
    assert client.metronome_calls == [(False, 120.0, "4/4")]
    assert client.info["sampleRate"] == 44100.0
    assert "skipped_offline_effects" not in result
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


def test_pause_preserves_loop_and_schedules_warm_idle(monkeypatch):
    """M1：真暂停保留 loop/进程，发布精确播放头，并走延迟释放。"""

    class _Client:
        info = {"sampleRate": 48000.0, "outputLatencySamples": 480}

        def __init__(self):
            self.actions = []

        def transport(self, action, **kwargs):
            self.actions.append(action)
            return {"ok": True, "playhead": 24000, "outputLatencySamples": 480}

    bus = EventBus()
    events = []
    monkeypatch.setattr(bus, "publish", lambda p, e, d: events.append((p, e, d)))
    transport = LiveTransport(bus)
    client = _Client()
    transport._client = client
    transport._loop = (1.0, 3.0)
    release_calls = []
    idle_calls = []
    monkeypatch.setattr(
        transport, "_schedule_release", lambda: release_calls.append(True)
    )
    monkeypatch.setattr(
        transport,
        "_schedule_idle_shutdown",
        lambda c, gen: idle_calls.append((c, gen)),
    )

    result = transport.pause("p")

    assert result == {"ok": True, "playhead": 0.49}
    assert client.actions == ["pause"]
    assert transport._loop == (1.0, 3.0)
    assert events == [("p", "playback_pause", {"mode": "live", "playhead": 0.49})]
    assert release_calls == [True]
    assert idle_calls == [(client, transport._play_gen)]


def test_pause_falls_back_to_state_playhead(monkeypatch):
    """M1：pause RPC 不带 playhead 时，用 state() 的样本数并按延迟换算。"""

    class _Client:
        info = {"sampleRate": 44100.0}

        def transport(self, action, **kwargs):
            assert action == "pause"
            return {"ok": True}

        def state(self):
            return {
                "playing": False,
                "playhead": 44100,
                "outputLatencySamples": 441,
            }

    transport = LiveTransport(EventBus())
    transport._client = _Client()
    monkeypatch.setattr(transport, "_schedule_release", lambda: None)
    monkeypatch.setattr(transport, "_schedule_idle_shutdown", lambda *_: None)
    assert transport.pause() == {"ok": True, "playhead": 0.99}


def test_stream_playhead_skips_stop_event_after_deliberate_pause(monkeypatch):
    """M1：主动 pause/stop 已发布自己的事件，播放头线程不得再补 playback_stop。"""

    class _Client:
        def state(self):
            return {"playing": False, "playhead": 0}

    bus = EventBus()
    events = []
    monkeypatch.setattr(bus, "publish", lambda p, e, d: events.append((e, d)))
    transport = LiveTransport(bus)
    transport._stop.set()
    transport._stream_playhead(_Client(), "p", 44100.0)
    assert events == []


def test_stream_playhead_publishes_stop_on_natural_end(monkeypatch):
    """M1：非主动停止时，seeing playing=false 仍发布自然结束事件。"""

    class _Client:
        def state(self):
            return {"playing": False, "playhead": 0}

    bus = EventBus()
    events = []
    monkeypatch.setattr(bus, "publish", lambda p, e, d: events.append((e, d)))
    transport = LiveTransport(bus)
    transport._stop.clear()
    transport._stream_playhead(_Client(), "p", 44100.0)
    assert events == [("playback_stop", {"mode": "live"})]


def test_stop_with_seek_sends_stop_then_seek(monkeypatch):
    """M1：停止回起点时，sidecar stop 后同步 seek，避免播放头仍停在旧位置。"""

    class _Client:
        info = {"sampleRate": 44100.0}

        def __init__(self):
            self.actions = []

        def transport(self, action, **kwargs):
            self.actions.append((action, kwargs))
            return {"ok": True}

    transport = LiveTransport(EventBus())
    client = _Client()
    transport._client = client
    transport._project_name = "p"
    monkeypatch.setattr(transport, "_schedule_release", lambda: None)
    monkeypatch.setattr(transport, "_schedule_idle_shutdown", lambda *_: None)

    assert transport.stop("p", seek_to=3.25) == {"ok": True}
    assert client.actions == [
        ("stop", {}),
        ("seek", {"position": 143325}),
    ]


def test_live_transport_set_metronome_only_forwards_for_active_project():
    class _Client:
        def __init__(self):
            self.calls = []

        def set_metronome(self, enabled, tempo=None, time_signature=None):
            self.calls.append((bool(enabled), tempo, time_signature))
            return {"ok": True}

    client = _Client()
    transport = LiveTransport(EventBus())
    transport._client = client
    transport._project_name = "p"

    assert transport.set_metronome("other", True, tempo=99.0, time_signature="3/4") == {
        "ok": True,
        "enabled": True,
    }
    assert client.calls == []
    assert transport.set_metronome(
        "p",
        False,
        tempo=128.0,
        time_signature="6/8",
    ) == {"ok": True, "enabled": False}
    assert client.calls == [(False, 128.0, "6/8")]


def test_play_pushes_metronome_immediately_before_play(monkeypatch):
    class _AliveThread:
        def is_alive(self):
            return True

    class _Client:
        info = {"sampleRate": 48000.0, "outputLatencySamples": 128}

        def __init__(self):
            self.calls = []

        def set_metronome(self, enabled, tempo=None, time_signature=None):
            self.calls.append(("metronome", bool(enabled), tempo, time_signature))
            return {"ok": True}

        def transport(self, action, **params):
            self.calls.append((action, params))
            return {"ok": True}

    project = _Project(
        Score(
            tempo=132.0,
            time_signature="6/8",
            tracks=[
                Track(
                    name="piano",
                    instrument=Instrument(program="piano"),
                    notes=[_note()],
                )
            ],
        ),
        Path("."),
    )
    client = _Client()
    transport = LiveTransport(EventBus())
    transport._thread = _AliveThread()
    monkeypatch.setattr(transport, "_ensure_client", lambda _project: client)
    monkeypatch.setattr(transport, "_acquire_device", lambda _client: None)
    monkeypatch.setattr("tsov.webapp.live_transport.score_duration", lambda *_args: 1.0)

    result = transport.play(project, start=0.5, metronome=True)

    assert client.calls[-2] == ("metronome", True, 132.0, "6/8")
    assert client.calls[-1] == ("play", {})
    assert transport._metronome_enabled is True
    assert "skipped_offline_effects" not in result


def test_sync_live_state_refreshes_metronome_tempo_without_skipped_payload(monkeypatch):
    class _Client:
        def __init__(self):
            self.calls = []

        def set_metronome(self, enabled, tempo=None, time_signature=None):
            self.calls.append((bool(enabled), tempo, time_signature))
            return {"ok": True}

    project = _Project(
        Score(tempo=144.0, time_signature="7/8", tracks=[]),
        Path("."),
    )
    client = _Client()
    transport = LiveTransport(EventBus())
    transport._client = client
    transport._project_name = "p"
    transport._metronome_enabled = True
    monkeypatch.setattr(transport, "_ensure_client", lambda _project: client)

    assert transport.sync_live_state(project) == {"ok": True, "mode": "live"}
    assert client.calls == [(True, 144.0, "7/8")]


def test_stream_playhead_publishes_stereo_master_peaks(monkeypatch):
    class _Client:
        def state(self):
            return {
                "playing": True,
                "playhead": 22050,
                "outputLatencySamples": 0,
                "masterPeak": 0.8,
                "masterPeakL": 0.25,
                "masterPeakR": 0.5,
            }

    bus = EventBus()
    events = []
    monkeypatch.setattr(bus, "publish", lambda p, e, d: events.append((e, d)))
    transport = LiveTransport(bus)
    transport._stop.clear()
    monkeypatch.setattr(
        "tsov.webapp.live_transport.time.sleep",
        lambda _delay: transport._stop.set(),
    )

    transport._stream_playhead(_Client(), "p", 44100.0)

    assert len(events) == 1
    ev_name, ev_data = events[0]
    assert ev_name == "playhead"
    expected_core = {
        "playhead": 0.5,
        "playing": True,
        "xruns": 0,
        "masterPeak": 0.8,
        "masterPeakL": 0.25,
        "masterPeakR": 0.5,
        "outputLatencySamples": 0,
    }
    for key, expected_val in expected_core.items():
        assert ev_data[key] == expected_val
    assert ev_data["block_size"] == transport._block_size


def test_play_returns_timing_with_monkeypatched_ensure_client(monkeypatch):
    class _AliveThread:
        def is_alive(self):
            return True

    class _Client:
        info = {"sampleRate": 48000.0, "outputLatencySamples": 128}

        def transport(self, action, **params):
            return {"ok": True}

        def set_metronome(self, enabled, tempo=None, time_signature=None):
            return {"ok": True}

    project = _Project(
        Score(
            tracks=[
                Track(
                    name="piano",
                    instrument=Instrument(program="piano"),
                    notes=[_note()],
                )
            ]
        ),
        Path("."),
    )
    client = _Client()
    transport = LiveTransport(EventBus())
    transport._thread = _AliveThread()
    monkeypatch.setattr(transport, "_ensure_client", lambda _p: client)
    monkeypatch.setattr(transport, "_acquire_device", lambda _client: None)

    result = transport.play(project)

    timing = result["timing_ms"]
    for key in (
        "sync_wait_ms",
        "lock_wait_ms",
        "ensure_ms",
        "acquire_ms",
        "transport_ms",
        "total_ms",
    ):
        assert isinstance(timing[key], (int, float))
        assert timing[key] >= 0
    assert timing["acquire_retried"] is False
    assert timing["ensure_detail"] == {}


def test_play_marks_acquire_retry_after_device_rebuild(monkeypatch):
    class _AliveThread:
        def is_alive(self):
            return True

    class _Client:
        info = {"sampleRate": 44100.0, "outputLatencySamples": 0}

        def transport(self, action, **params):
            return {"ok": True}

        def set_metronome(self, enabled, tempo=None, time_signature=None):
            return {"ok": True}

    project = _Project(
        Score(
            tracks=[
                Track(
                    name="piano",
                    instrument=Instrument(program="piano"),
                    notes=[_note()],
                )
            ]
        ),
        Path("."),
    )
    client = _Client()
    transport = LiveTransport(EventBus())
    transport._thread = _AliveThread()
    ensure_calls = []
    acquire_calls = []
    shutdown_calls = []

    def _ensure(_project):
        ensure_calls.append(True)
        return client

    def _acquire(_client):
        acquire_calls.append(True)
        if len(acquire_calls) == 1:
            raise RuntimeError("device busy")

    monkeypatch.setattr(transport, "_ensure_client", _ensure)
    monkeypatch.setattr(transport, "_acquire_device", _acquire)
    monkeypatch.setattr(
        transport,
        "_shutdown_client",
        lambda **_kwargs: shutdown_calls.append(True),
    )

    result = transport.play(project)

    assert result["timing_ms"]["acquire_retried"] is True
    assert len(ensure_calls) == 2
    assert len(acquire_calls) == 2
    assert shutdown_calls == [True]


def test_prewarm_parses_vst3_params_without_holding_lifecycle_lock(monkeypatch):
    class _Client:
        info = {"sampleRate": 44100.0}

        def transport(self, action, **params):
            return {"ok": True}

    project = _Project(
        Score(
            tracks=[
                Track(
                    name="piano",
                    instrument=Instrument(program="piano"),
                    notes=[_note()],
                )
            ]
        ),
        Path("."),
    )
    client = _Client()
    transport = LiveTransport(EventBus())
    probe = {}

    def _prewarm_params(_project):
        def _probe_lock():
            acquired = transport._lifecycle_lock.acquire(blocking=False)
            probe["acquired"] = acquired
            if acquired:
                transport._lifecycle_lock.release()

        thread = threading.Thread(target=_probe_lock)
        thread.start()
        thread.join(timeout=2)
        assert not thread.is_alive()

    def _ensure(_project):
        transport._client = client
        transport._project = project
        transport._project_name = project.name
        return client

    monkeypatch.setattr(transport, "_prewarm_vst3_param_cache", _prewarm_params)
    monkeypatch.setattr(transport, "_ensure_client", _ensure)
    monkeypatch.setattr(transport, "_schedule_idle_shutdown", lambda *_args: None)

    result = transport.prewarm(project)

    assert result["ok"] is True
    assert probe == {"acquired": True}


def test_mute_syncs_after_cold_start_with_empty_track_and_hot_add_track(
    tmp_path, monkeypatch
):
    """Regression: cold start with an empty track must still attach LiveBridge
    and keep melody mute/notes synced across hot add/move/remove track edits."""

    from tsov.host.command import EditBatch
    from tsov.host.project import Project

    class _SidecarClient:
        def __init__(self, track_count: int) -> None:
            self.info = {"sampleRate": 44100.0}
            self.revision = 0
            self.graph_rev = 0
            self.tracks: list[dict] = [
                {"mute": False, "notes": []} for _ in range(track_count)
            ]
            self.graph_patch_ops: list[list[dict]] = []
            self.patches: list[list[dict]] = []
            self.loads: list[dict] = []

        def load_graph(self, graph: dict, revision: int = 0) -> dict:
            incoming = list(graph.get("tracks") or [])
            if len(incoming) > len(self.tracks):
                raise RuntimeError(
                    "graph has more tracks than the sidecar manifest (restart required)"
                )
            for idx, item in enumerate(incoming):
                self.tracks[idx] = {
                    "name": item.get("name"),
                    "mute": bool(item.get("mute", False)),
                    "notes": list(item.get("notes") or []),
                }
            self.loads.append(graph)
            self.revision = int(revision) + 1
            return {"ok": True, "revision": self.revision}

        def patch(self, ops: list[dict], revision: int = 0) -> dict:
            for op in ops:
                kind = op.get("op")
                idx = int(op.get("track", -1))
                assert 0 <= idx < len(self.tracks)
                if kind == "set_track_mix":
                    self.tracks[idx]["mute"] = bool(op.get("mute", False))
                elif kind == "set_notes":
                    self.tracks[idx]["notes"] = list(op.get("notes") or [])
            self.patches.append(list(ops))
            self.revision = int(revision) + 1
            return {"ok": True, "revision": self.revision}

        def graph_patch(self, ops: list[dict], **_kwargs) -> dict:
            self.graph_patch_ops.append(list(ops))
            for op in ops:
                kind = op.get("op")
                if kind == "add_track":
                    at = int(op.get("at", len(self.tracks)))
                    self.tracks.insert(at, {"name": None, "mute": False, "notes": []})
                elif kind == "remove_track":
                    idx = int(op["expected_index"])
                    self.tracks.pop(idx)
                elif kind == "move_tracks":
                    order = [int(i) for i in op["order"]]
                    self.tracks = [self.tracks[i] for i in order]
            self.graph_rev += 1
            return {"ok": True, "graph_rev": self.graph_rev}

        def set_metronome(self, _enabled: bool, **_kwargs) -> dict:
            return {"ok": True}

        def transport(self, _action: str, **_kwargs) -> dict:
            return {"ok": True}

        def stop(self) -> None:
            return None

    score = Score(
        title="carnival",
        tempo=170.0,
        tracks=[
            Track(name="melody", instrument=Instrument(program="piano"), notes=[_note(64)]),
            Track(name="轨道 2", instrument=Instrument(program="piano"), notes=[]),
        ],
    )
    proj = Project.create("carnival", score, parent=tmp_path)
    transport = LiveTransport(EventBus())
    created: list[_SidecarClient] = []

    def _fake_start_sidecar(project, *, tracks, buses, master_effects, selected):
        from tsov.host.live import score_to_graph

        client = _SidecarClient(len(tracks))
        graph = score_to_graph(project.score, sample_rate=44100.0, selected_tracks=selected)
        client.load_graph(graph, revision=0)
        manifest = tmp_path / "live-manifest.json"
        manifest.write_text("[]", encoding="utf-8")
        created.append(client)
        return client, manifest, "Windows Audio"

    monkeypatch.setattr(transport, "_start_sidecar", _fake_start_sidecar)
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_prune_assets", lambda _project, _tracks: 0)

    # 1. Cold start while 轨道 2 is empty (selected=[0], len(tracks)=2)
    client = transport._ensure_client(proj)
    assert len(created) == 1
    assert proj._live_client is client
    assert proj._live_bridge is not None
    assert proj._live_sync_callback == transport.sync_live_state
    assert len(client.tracks) == 1
    assert client.tracks[0]["mute"] is False

    # 2. Mute melody while 轨道 2 is still empty -> incremental patch hits engine track 0
    res = proj.apply_batch(
        EditBatch("静音").add("set_track_mix", track=0, value={"mute": True})
    )
    assert res["applied"] == 1
    assert client.tracks[0]["mute"] is True

    # 3. Add a note to empty 轨道 2 -> graph_patch adds engine track 1, load_graph syncs both
    res = proj.apply_batch(
        EditBatch("加音符").add(
            "set_notes",
            track=1,
            value=[{"start": 0.0, "end": 0.5, "pitch_midi": 60, "velocity": 0.8}],
        )
    )
    assert res["applied"] == 1
    transport._ensure_latest_live_sync(proj)
    assert len(client.tracks) == 2
    assert client.tracks[0]["name"] == "melody"
    assert client.tracks[0]["mute"] is True
    assert client.tracks[1]["name"] == "轨道 2"
    assert client.tracks[1]["mute"] is False
    assert len(client.tracks[1]["notes"]) == 1

    # 4. Reorder track 0 -> 1 (轨道 2 becomes track 0, melody becomes track 1)
    res = proj.apply_batch(EditBatch("排序").add("move_track", track=0, value={"to": 1}))
    assert res["applied"] == 1
    transport._ensure_latest_live_sync(proj)
    assert [t["name"] for t in client.tracks] == ["轨道 2", "melody"]
    assert [t["mute"] for t in client.tracks] == [False, True]

    # 5. Remove note from 轨道 2 (becomes empty again, selected=[1]) -> no track-count error
    res = proj.apply_batch(EditBatch("删音符").add("set_notes", track=0, value=[]))
    assert res["applied"] == 1
    transport._ensure_latest_live_sync(proj)
    assert len(client.tracks) == 1
    assert client.tracks[0]["name"] == "melody"
    assert client.tracks[0]["mute"] is True

    # 6. Unmute melody (score track 1 -> engine track 0)
    res = proj.apply_batch(
        EditBatch("取消静音").add("set_track_mix", track=1, value={"mute": False})
    )
    assert res["applied"] == 1
    assert client.tracks[0]["mute"] is False
    transport._shutdown_client(send_stop=False)


def test_restart_for_block_size_preserves_sync_callback_and_selected_map(tmp_path):
    from tsov.host.project import Project

    class _Client:
        def __init__(self) -> None:
            self.info = {"sampleRate": 44100.0}
            self.revision = 0
            self.block_size = 256
            self.loads: list[dict] = []

        def state(self) -> dict:
            return {"playhead": 0}

        def restart(self) -> None:
            self.revision = 0

        def load_graph(self, graph: dict, revision: int = 0) -> dict:
            self.loads.append(graph)
            self.revision = int(revision) + 1
            return {"ok": True, "revision": self.revision}

        def transport(self, _action: str, **_kwargs) -> dict:
            return {"ok": True}

        def set_metronome(self, _enabled: bool, **_kwargs) -> dict:
            return {"ok": True}

    score = Score(
        title="blk",
        tracks=[
            Track(name="empty", instrument=Instrument(program="piano"), notes=[]),
            Track(name="melody", instrument=Instrument(program="piano"), notes=[_note(64)]),
        ],
    )
    proj = Project.create("blk", score, parent=tmp_path)
    client = _Client()
    transport = LiveTransport(EventBus())
    transport._client = client
    transport._project = proj
    transport._project_name = proj.name
    transport._selected = [1]
    transport._stop.set()

    transport._restart_for_block_size(proj, client)

    assert proj._live_sync_callback == transport.sync_live_state
    assert proj._live_bridge is not None
    assert proj._live_bridge._selected_tracks == (1,)
    assert [t["name"] for t in client.loads[-1]["tracks"]] == ["melody"]


# ---------------- P138：中文工程名 manifest 路径 + 空工程提示 ----------------


def test_p138_live_manifest_filename_stays_ascii_for_non_ascii_project(tmp_path, monkeypatch):
    """tsov-host 的 C++ main 在 Windows 上按 ANSI 读 argv：manifest 文件名必须纯 ASCII。"""

    import tsov.webapp.live_transport as live_transport_mod

    recorded: list[Path] = []

    class _FakeHostClient:
        def __init__(self, manifest, **_kwargs):
            recorded.append(Path(manifest))

        def start(self):
            raise RuntimeError("fake host unavailable")

        def stop(self):
            return None

    monkeypatch.setattr(live_transport_mod, "HostClient", _FakeHostClient)
    project = SimpleNamespace(name="狂欢曲重录", root=tmp_path / "狂欢曲重录")
    transport = LiveTransport(EventBus())
    with pytest.raises(RuntimeError, match="fake host unavailable"):
        transport._start_sidecar(
            project,
            tracks=[{"type": "audio", "path": "x.wav", "name": "录音"}],
            buses=[],
            master_effects=[],
            selected=[0],
        )
    assert recorded, "HostClient 未被构造"
    assert recorded[0].name.isascii(), recorded[0].name
    assert recorded[0].parent.name == ".tsov-live"


def test_p138_empty_project_play_error_mentions_playable_content(tmp_path):
    transport = LiveTransport(EventBus())
    project = _Project(
        Score(tracks=[Track(name="melody", instrument=Instrument(program="piano"), notes=[])]),
        tmp_path,
    )
    with pytest.raises(LiveUnsupported, match="还没有可播放的内容"):
        transport._manifest_for(project)


def test_empty_vst3_only_enters_graph_for_requested_editor(tmp_path, monkeypatch):
    """P153. Selecting a preset must work before the first note is written."""
    plugin = tmp_path / "Piano.vst3"
    plugin.touch()
    project = _Project(Score(tracks=[
        Track(name=name, instrument=Instrument(program=f"vst3:{plugin}"), notes=[])
        for name in ("other", "piano")
    ]), tmp_path)
    transport = LiveTransport(EventBus())
    monkeypatch.setattr(transport, "_prewarm_vst3_param_cache", lambda p: None)
    monkeypatch.setattr(transport, "_validate_live_sources", lambda p: None)
    observed = []

    def inspect(p):
        tracks, selected = transport._manifest_for(p)
        observed.append((selected, [item["type"] for item in tracks]))
        raise RuntimeError("end of probe")

    monkeypatch.setattr(transport, "_ensure_client", inspect)
    from tsov.webapp.live_transport import LiveEditorUnavailable
    with pytest.raises(LiveEditorUnavailable):
        transport.open_instrument_editor(project.score, 1, project=project)
    assert observed == [([1], ["vst3"])]
    assert all(not t.notes for t in project.score.tracks)
    with pytest.raises(LiveUnsupported, match="还没有可播放的内容"):
        transport._manifest_for(project)


def test_host_client_defaults_to_system_output_device():
    """便携包/干净机没有 GP-50：HostClient 默认设备应为空串（由 tsov-host 选系统默认设备）。"""
    assert HostClient("manifest.json").device == ""


def test_start_sidecar_default_device_and_fallback(monkeypatch, tmp_path):
    """未设 TSOV_LIVE_DEVICE → 传空设备；显式设备不存在 → 自动回落空设备再试。"""
    import tsov.webapp.live_transport as live_transport_mod

    seen_devices: list[str] = []

    class _FakeHostClient:
        def __init__(self, manifest, **kwargs):
            self.device = str(kwargs.get("device") or "")
            self.device_type = kwargs.get("device_type")
            self.info = {"sampleRate": 44100.0}
            seen_devices.append(self.device)

        def start(self):
            if self.device:
                raise RuntimeError(f"manifest load failed: output device not found: {self.device}")

        def load_graph(self, graph, revision=0):
            self.graph = graph
            return {"ok": True}

        def stop(self):
            return None

    monkeypatch.setattr(live_transport_mod, "HostClient", _FakeHostClient)
    monkeypatch.setattr(live_transport_mod.LiveTransport, "_device_types", lambda self: ["Windows Audio"])
    monkeypatch.delenv("TSOV_LIVE_DEVICE", raising=False)
    project = _Project(
        Score(tracks=[Track(name="piano", instrument=Instrument(program="piano"), notes=[_note()])]),
        tmp_path / "proj",
    )
    project.name = "p"
    transport = LiveTransport(EventBus())
    tracks = [{"type": "sf2", "name": "piano"}]
    client, manifest, device_type = transport._start_sidecar(
        project, tracks=tracks, buses=[], master_effects=[], selected=[0]
    )
    assert seen_devices == [""]
    assert device_type == "Windows Audio"
    manifest.unlink(missing_ok=True)

    seen_devices.clear()
    monkeypatch.setenv("TSOV_LIVE_DEVICE", "NoSuchDeviceXYZ")
    client, manifest, _ = transport._start_sidecar(
        project, tracks=tracks, buses=[], master_effects=[], selected=[0]
    )
    assert seen_devices == ["NoSuchDeviceXYZ", ""]
    manifest.unlink(missing_ok=True)


def test_preview_ends_on_audible_clock(monkeypatch):
    transport = LiveTransport(EventBus())
    transport._stop.clear()
    transport._preview_end = 1.0
    ticks = iter([1000, 1010])
    client = SimpleNamespace(state=lambda: {"playing": True, "playhead": next(ticks),
                                             "outputLatencySamples": 10})
    transport._client = client
    events = []
    monkeypatch.setattr(transport.bus, "publish", lambda p, e, d: events.append(e))
    monkeypatch.setattr(transport, "pause", lambda name: events.append("paused " + name))
    transport._stream_playhead(client, "demo", 1000)
    assert events == ["playhead", "paused demo"]
    assert transport._preview_end is None
