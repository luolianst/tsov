from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tsov.agent.tools_compose import tool_fx
from tsov.agent.tools import build_default_registry
from tsov.core.notes import Note
from tsov.core.score import Bus, Effect, Instrument, Score, Track
from tsov.host.command import EditBatch
from tsov.host.host_client import HostClient
from tsov.host.live_editor import (
    LiveEditorUnavailable,
    get_live_editor_provider,
    register_live_editor_provider,
    resolve_live_or_worker_editor_status,
)
from tsov.host.project import Project
from tsov.preset_cards import PresetCardLibrary
from tsov.webapp.app import create_app
from tsov.webapp.live_transport import LiveTransport
from tsov.webapp.state import EventBus


@pytest.fixture(autouse=True)
def _clean_live_provider():
    register_live_editor_provider(None)
    yield
    register_live_editor_provider(None)


class _Project:
    def __init__(self, score: Score, root: Path, name: str = "p") -> None:
        self.score = score
        self.root = root
        self.name = name

    def attach_live(self, client) -> None:
        self._live_client = client


class _FakeClient:
    def __init__(self) -> None:
        self.info = {"sampleRate": 44100.0}
        self.revision = 1
        self.proc = SimpleNamespace(pid=4321)
        self.started = 0
        self.stopped = 0
        self.restarts = 0
        self.graphs: list[dict] = []
        self.params_calls: list[tuple] = []
        self.bypass_calls: list[tuple] = []
        self.load_state_calls: list[tuple] = []
        self.save_state_calls: list[tuple] = []
        self.open_editor_calls: list[tuple] = []
        self.metronome_calls: list[tuple] = []
        self.editor_status_result: dict = {
            "open": False,
            "count": 0,
            "windows": [],
            "last_closed_epoch": 2,
            "last_saved_state_path": "",
        }

    def start(self):
        self.started += 1
        return self.info

    def stop(self):
        self.stopped += 1

    def restart(self):
        self.restarts += 1
        return self.info

    def load_graph(self, graph, revision=0):
        self.graphs.append(graph)
        self.revision = max(1, int(revision) + 1)
        return {"ok": True, "revision": self.revision}

    def apply_params(self, target, params, track=0, fx_index=0, bus=None):
        call = (target, dict(params), int(track), int(fx_index))
        self.params_calls.append(call + ((str(bus),) if bus is not None else ()))
        return {"ok": True}

    def set_effect_bypass(self, target, fx_index, bypass, track=0, bus=None):
        call = (target, int(fx_index), bool(bypass), int(track))
        self.bypass_calls.append(call + ((str(bus),) if bus is not None else ()))
        return {"ok": True}

    def set_metronome(self, enabled, tempo=None, time_signature=None):
        self.metronome_calls.append((bool(enabled), tempo, time_signature))
        return {"ok": True}

    def load_state(self, target, state_path, track=0, fx_index=0, bus=None):
        call = (target, str(state_path), int(track), int(fx_index))
        self.load_state_calls.append(call + ((str(bus),) if bus is not None else ()))
        return {"ok": True}

    def save_state(self, target, state_path, track=0, fx_index=0):
        Path(state_path).parent.mkdir(parents=True, exist_ok=True)
        Path(state_path).write_bytes(b"FRESH-LIVE-STATE")
        self.save_state_calls.append((target, str(state_path), int(track), int(fx_index)))
        return {"ok": True}

    def open_editor(self, target, track=0, fx_index=0, state_path=None):
        self.open_editor_calls.append((target, int(track), int(fx_index), str(state_path or "")))
        Path(str(state_path)).parent.mkdir(parents=True, exist_ok=True)
        Path(str(state_path)).write_bytes(b"LIVE")
        return {
            "ok": True,
            "target": target,
            "track": int(track),
            "fx_index": int(fx_index),
            "state_path": str(state_path or ""),
        }

    def editor_status(self):
        return dict(self.editor_status_result)

    def state(self):
        return {"playing": False, "playhead": 0}

    def transport(self, action, **params):
        return {"ok": True, "action": action}


def _note(pitch: int = 60) -> Note:
    return Note(start=0.0, end=0.5, pitch_midi=pitch, pitch_hz=261.63, velocity=0.8)


def _plugin(root: Path, name: str = "Fx.vst3") -> Path:
    path = root / name
    path.write_bytes(b"fake-vst3")
    return path


def _score(plugin: Path, fx: Path | None = None, *, master: bool = True) -> Score:
    fx = fx or plugin
    track_effect = Effect(
        type="vst3",
        params={"path": str(fx), "Mix": 0.35, "text": "ignored"},
    )
    track_effect.enabled = True
    score = Score(
        title="live",
        tracks=[
            Track(
                name="lead",
                instrument=Instrument(
                    backend="vst3",
                    program=f"vst3:{plugin}",
                    params={"Cutoff": 0.4, "Label": "ignored"},
                    effects=[track_effect],
                ),
                notes=[_note()],
            )
        ],
    )
    if master:
        score.master.effects.append(Effect(type="vst3", params={"path": str(fx), "Drive": 0.2}))
    return score


def _bind_transport(
    transport: LiveTransport,
    project: _Project,
    client: _FakeClient,
    manifest: Path,
) -> None:
    tracks, selected = transport._manifest_for(project)
    transport._client = client
    transport._project = project
    transport._project_name = project.name
    transport._active_project = project
    transport._selected = selected
    transport._manifest = manifest
    transport._manifest_tracks = tracks
    transport._manifest_master_effects = list(transport._manifest_master_effects)
    manifest.write_text(
        json.dumps(
            transport._manifest_document(
                tracks,
                transport._manifest_master_effects,
                transport._manifest_buses,
            ),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_host_client_live_editor_rpc_methods():
    client = HostClient("manifest.json")
    calls: list[tuple[str, dict]] = []
    client.request = lambda method, params=None: calls.append((method, dict(params or {}))) or {"ok": True}

    client.open_editor(
        "effect",
        track=2,
        fx_index=3,
        state_path="C:/state/effect.state",
    )
    client.close_editor(target="track", track=2, fx_index=0, all=False)
    client.editor_status()
    client.apply_params("track", {"Cutoff": 0.7}, track=1)
    client.save_state("master_effect", "C:/state/master.state", fx_index=4)
    client.load_state("effect", "C:/state/effect.state", track=2, fx_index=3)
    client.set_effect_bypass("effect", 3, True, track=2)
    client.open_editor("bus_effect", fx_index=2, state_path="C:/state/bus.state", bus="drums")
    client.apply_params("bus_effect", {"Mix": 0.5}, fx_index=2, bus="drums")
    client.save_state("bus_effect", "C:/state/bus.state", fx_index=2, bus="drums")
    client.load_state("bus_effect", "C:/state/bus.state", fx_index=2, bus="drums")
    client.set_effect_bypass("bus_effect", 2, False, bus="drums")

    assert calls[0] == (
        "open_editor",
        {
            "target": "effect",
            "track": 2,
            "fx_index": 3,
            "state_path": "C:/state/effect.state",
        },
    )
    assert calls[1] == (
        "close_editor",
        {"all": False, "target": "track", "track": 2, "fx_index": 0},
    )
    assert calls[2][0] == "editor_status"
    assert calls[3] == (
        "apply_params",
        {"target": "track", "track": 1, "fx_index": 0, "params": {"Cutoff": 0.7}},
    )
    assert calls[4] == (
        "save_state",
        {
            "target": "master_effect",
            "track": 0,
            "fx_index": 4,
            "path": "C:/state/master.state",
        },
    )
    assert calls[5] == (
        "load_state",
        {
            "target": "effect",
            "track": 2,
            "fx_index": 3,
            "path": "C:/state/effect.state",
        },
    )
    assert calls[6] == (
        "set_effect_bypass",
        {"target": "effect", "track": 2, "fx_index": 3, "bypass": True},
    )
    assert calls[7] == (
        "open_editor",
        {
            "target": "bus_effect",
            "track": 0,
            "fx_index": 2,
            "state_path": "C:/state/bus.state",
            "bus": "drums",
        },
    )
    assert calls[8] == (
        "apply_params",
        {
            "target": "bus_effect",
            "track": 0,
            "fx_index": 2,
            "params": {"Mix": 0.5},
            "bus": "drums",
        },
    )
    assert calls[9] == (
        "save_state",
        {
            "target": "bus_effect",
            "track": 0,
            "fx_index": 2,
            "path": "C:/state/bus.state",
            "bus": "drums",
        },
    )
    assert calls[10] == (
        "load_state",
        {
            "target": "bus_effect",
            "track": 0,
            "fx_index": 2,
            "path": "C:/state/bus.state",
            "bus": "drums",
        },
    )
    assert calls[11] == (
        "set_effect_bypass",
        {"target": "bus_effect", "track": 0, "fx_index": 2, "bypass": False, "bus": "drums"},
    )


def test_manifest_track_master_effects_params_state_and_builtins(tmp_path):
    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    state = tmp_path / "lead.state"
    state.write_bytes(b"state")
    score = _score(plugin, fx)
    score.tracks[0].instrument.preset = {"kind": "state", "path": str(state)}
    score.tracks[0].instrument.effects[0].params["state_path"] = str(state)
    score.tracks[0].instrument.effects.append(Effect(type="reverb", params={"room_size": 0.5}))
    score.master.effects.append(Effect(type="brickwall", params={"ceiling_db": -1.0}))
    transport = LiveTransport(EventBus())
    project = _Project(score, tmp_path)

    tracks, selected = transport._manifest_for(project)

    assert selected == [0]
    assert tracks[0]["params"] == {"Cutoff": 0.4}
    assert tracks[0]["effects"][0]["type"] == "vst3"
    assert tracks[0]["effects"][0]["params"] == {"Mix": 0.35}
    assert tracks[0]["effects"][0]["bypass"] is False
    assert Path(tracks[0]["effects"][0]["state"]).is_file()
    assert transport._manifest_master_effects[0]["type"] == "vst3"
    assert transport._manifest_master_effects[0]["params"] == {"Drive": 0.2}
    builtin_effect = tracks[0]["effects"][1]
    assert builtin_effect.pop("uid")
    assert builtin_effect.pop("generation") == 1
    assert builtin_effect == {
        "type": "builtin",
        "kind": "reverb",
        "name": "reverb",
        "params": {"room_size": 0.5},
        "bypass": False,
    }
    builtin_master = transport._manifest_master_effects[1]
    assert builtin_master.pop("uid")
    assert builtin_master.pop("generation") == 1
    assert builtin_master == {
        "type": "builtin",
        "kind": "brickwall",
        "name": "brickwall",
        "params": {"ceiling_db": -1.0},
        "bypass": False,
    }

    document = transport._manifest_document(
        tracks,
        transport._manifest_master_effects,
        transport._manifest_buses,
    )
    assert isinstance(document, dict)
    assert document["tracks"] == tracks
    assert document["buses"] == transport._manifest_buses
    assert document["master_effects"] == transport._manifest_master_effects
    # Historical no-master manifests remain arrays for old readers/tests.
    assert transport._manifest_document(tracks, []) == tracks


def test_manifest_serializes_bus_mix_and_builtin_vst3_effects(tmp_path):
    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    score = _score(plugin, fx, master=False)
    score.tracks[0].bus = "drums"
    score.buses = [
        SimpleNamespace(
            name="drums",
            volume=0.6,
            pan=0.25,
            mute=True,
            effects=[
                Effect(type="reverb", params={"room_size": 0.4}),
                Effect(type="vst3", params={"path": str(fx), "Mix": 0.3}),
            ],
        )
    ]
    transport = LiveTransport(EventBus())

    tracks, selected = transport._manifest_for(_Project(score, tmp_path))
    document = transport._manifest_document(
        tracks,
        transport._manifest_master_effects,
        transport._manifest_buses,
    )

    assert selected == [0]
    assert tracks[0]["bus"] == "drums"
    bus = transport._manifest_buses[0]
    assert bus.pop("uid")
    for effect in bus["effects"]:
        assert effect.pop("uid")
        assert effect.pop("generation") == 1
    assert bus == {
        "name": "drums",
        "gain": 0.6,
        "pan": 0.25,
        "mute": True,
        "effects": [
            {
                "type": "builtin",
                "kind": "reverb",
                "name": "reverb",
                "params": {"room_size": 0.4},
                "bypass": False,
            },
            {
                "type": "vst3",
                "plugin": str(fx.resolve()),
                "params": {"Mix": 0.3},
                "bypass": False,
                "name": "Fx",
            },
        ],
    }
    assert document["tracks"] == tracks
    assert document["buses"] == transport._manifest_buses
    assert document["master_effects"] == []


def test_ensure_client_hot_updates_bus_builtin_and_vst3_effects(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    score = _score(plugin, fx, master=False)
    score.tracks[0].bus = "drums"
    score.buses = [
        Bus(
            name="drums",
            effects=[
                Effect(type="reverb", params={"room_size": 0.2}),
                Effect(type="vst3", params={"path": str(fx), "Mix": 0.2}),
            ],
        )
    ]
    project = _Project(score, tmp_path)
    fake = _FakeClient()
    transport = LiveTransport(EventBus())
    _bind_transport(transport, project, fake, tmp_path / "manifest.json")
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_prune_assets", lambda _project, _tracks: 0)

    def _unexpected_restart(**_kwargs):
        raise AssertionError("bus effect edit restarted the sidecar")

    monkeypatch.setattr(transport, "_shutdown_client", _unexpected_restart)
    score.buses[0].effects[0].params["room_size"] = 0.8
    score.buses[0].effects[0].enabled = False
    score.buses[0].effects[1].params["Mix"] = 0.7
    score.buses[0].effects[1].enabled = False

    assert transport._ensure_client(project) is fake
    assert fake.restarts == 0
    assert ("bus_effect", {"room_size": 0.8}, 0, 0, "drums") in fake.params_calls
    assert ("bus_effect", {"Mix": 0.7}, 0, 1, "drums") in fake.params_calls
    assert ("bus_effect", 0, True, 0, "drums") in fake.bypass_calls
    assert ("bus_effect", 1, True, 0, "drums") in fake.bypass_calls


def test_play_does_not_report_builtin_effects_as_skipped(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path, "Inst.vst3")
    score = _score(plugin, plugin, master=False)
    score.tracks[0].instrument.effects.insert(0, Effect(type="reverb", params={}))
    project = _Project(score, tmp_path)
    fake = _FakeClient()
    transport = LiveTransport(EventBus())

    def _ensure(_project):
        transport._manifest_for(project)
        return fake

    monkeypatch.setattr(transport, "_ensure_client", _ensure)
    result = transport.play(project)
    transport.stop("p", release_now=True)
    transport._cancel_idle_shutdown()

    assert "skipped_offline_effects" not in result
    assert fake.metronome_calls == [(False, 120.0, "4/4")]


def test_ensure_client_hot_updates_params_bypass_and_state_without_restart(
    tmp_path, monkeypatch
):
    import tsov.webapp.live_transport as lt

    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    inst_state = tmp_path / "inst.state"
    fx_state = tmp_path / "fx.state"
    master_state = tmp_path / "master.state"
    inst_state.write_bytes(b"inst-1")
    fx_state.write_bytes(b"fx-1")
    master_state.write_bytes(b"master-1")
    score = _score(plugin, fx)
    score.tracks[0].instrument.preset = {"kind": "state", "path": str(inst_state)}
    score.tracks[0].instrument.effects[0].params["state_path"] = str(fx_state)
    score.master.effects[0].params["state_path"] = str(master_state)
    project = _Project(score, tmp_path)
    fake = _FakeClient()
    monkeypatch.setattr(lt, "HostClient", lambda *a, **k: fake)
    monkeypatch.setenv("TSOV_LIVE_DEVICE_FALLBACK", "0")
    transport = LiveTransport(EventBus())

    assert transport._ensure_client(project) is fake
    assert fake.started == 1

    score.tracks[0].instrument.params["Cutoff"] = 0.8
    score.tracks[0].instrument.effects[0].params["Mix"] = 0.6
    score.tracks[0].instrument.effects[0].enabled = False
    score.master.effects[0].params["Drive"] = 0.9
    score.master.effects[0].enabled = False
    inst_state.write_bytes(b"inst-2-longer")
    fx_state.write_bytes(b"fx-2-longer")
    master_state.write_bytes(b"master-2-longer")

    assert transport._ensure_client(project) is fake
    assert fake.started == 1
    assert fake.restarts == 0
    assert ("track", {"Cutoff": 0.8}, 0, 0) in fake.params_calls
    assert ("effect", {"Mix": 0.6}, 0, 0) in fake.params_calls
    assert ("effect", 0, True, 0) in fake.bypass_calls
    assert ("master_effect", {"Drive": 0.9}, 0, 0) in fake.params_calls
    assert ("master_effect", 0, True, 0) in fake.bypass_calls
    assert any(
        call[:2] == ("track", str(inst_state.resolve())) for call in fake.load_state_calls
    ), fake.load_state_calls
    assert any(
        call[:2] == ("effect", str(fx_state.resolve())) for call in fake.load_state_calls
    ), fake.load_state_calls
    assert any(
        call[:2] == ("master_effect", str(master_state.resolve()))
        for call in fake.load_state_calls
    ), fake.load_state_calls


def test_live_provider_open_instrument_and_effect_with_multi_window_status(tmp_path):
    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    project = _Project(_score(plugin, fx), tmp_path)
    fake = _FakeClient()
    fake.editor_status_result = {
        "open": True,
        "count": 2,
        "windows": [
            {"target": "track", "track": 0, "fx_index": 0, "plugin": "Inst"},
            {"target": "effect", "track": 0, "fx_index": 0, "plugin": "Fx"},
        ],
        "last_closed_epoch": 3,
        "last_saved_plugin": "Fx",
        "last_saved_state_path": str(tmp_path / "saved.state"),
    }
    transport = LiveTransport(EventBus())
    _bind_transport(transport, project, fake, tmp_path / "manifest.json")

    inst = transport.open_instrument_editor(project.score, 0)
    eff = transport.open_effect_editor(project.score, "track", 0, 0)
    status = transport.editor_status("p")
    transport._cancel_idle_shutdown()

    assert inst["ok"] and eff["ok"]
    assert fake.open_editor_calls[0][0] == "track"
    assert fake.open_editor_calls[1][0] == "effect"
    assert Path(inst["state_path"]).parent == tmp_path.parent / ".tsov-editor"
    assert Path(eff["state_path"]).is_relative_to(tmp_path.parent / ".tsov-editor")
    assert status["mode"] == "live" and status["active"] is True
    assert status["count"] == 2 and len(status["windows"]) == 2
    assert status["closed_epoch"] == 3


def test_effect_editor_uses_real_full_chain_index_with_builtin(tmp_path):
    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    score = _score(plugin, fx, master=False)
    score.tracks[0].instrument.effects.insert(0, Effect(type="reverb", params={"room_size": 0.5}))
    project = _Project(score, tmp_path)
    fake = _FakeClient()
    transport = LiveTransport(EventBus())
    _bind_transport(transport, project, fake, tmp_path / "manifest.json")

    result = transport.open_effect_editor(project.score, "track", 0, 1)
    transport._cancel_idle_shutdown()

    assert result["fx_index"] == 1
    assert result["host_fx_index"] == 1
    assert fake.open_editor_calls[0][0:3] == ("effect", 0, 1)


class _Provider:
    def __init__(self) -> None:
        self.instrument_calls: list[tuple] = []
        self.effect_calls: list[tuple] = []
        self.state_calls: list[tuple] = []
        self.active = True
        self.mode = "live"

    def open_instrument_editor(self, score, track_idx):
        self.instrument_calls.append((score, track_idx))
        return {"ok": True, "target": "track", "track": track_idx}

    def open_effect_editor(self, score, target, track_idx, fx_idx):
        self.effect_calls.append((score, target, track_idx, fx_idx))
        return {"ok": True, "target": target, "track": track_idx, "fx_index": fx_idx}

    def editor_status(self, project_name=""):
        return {
            "mode": self.mode,
            "active": self.active,
            "open": True,
            "project": project_name,
            "windows": [],
        }

    def save_live_state(self, target, track_idx, fx_idx, state_path):
        Path(state_path).write_bytes(b"FRESH-PROVIDER-STATE")
        self.state_calls.append((target, track_idx, fx_idx, state_path))
        return {"ok": True, "state_path": state_path}


def test_command_open_editors_use_live_provider_and_keep_score_unchanged(tmp_path):
    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    score = _score(plugin, fx)
    provider = _Provider()
    register_live_editor_provider(provider)

    new_score, result = EditBatch().add("open_instrument_editor", track=0).apply(score)
    assert result.ok and new_score.to_dict() == score.to_dict()
    assert provider.instrument_calls[0][1] == 0

    new_score, result = EditBatch().add(
        "open_effect_editor",
        track=0,
        value={"target": "track", "index": 0},
    ).apply(score)
    assert result.ok and new_score.to_dict() == score.to_dict()
    assert provider.effect_calls[0][1:] == ("track", 0, 0)

    new_score, result = EditBatch().add(
        "open_effect_editor",
        track=0,
        value={"target": "master", "index": 0},
    ).apply(score)
    assert result.ok and new_score.to_dict() == score.to_dict()
    assert provider.effect_calls[1][1:] == ("master", 0, 0)


def test_command_editors_fall_back_to_vst_worker_when_live_unavailable(tmp_path, monkeypatch):
    import tsov.host.vst_worker as vw

    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    score = _score(plugin, fx)

    class _Unavailable:
        def open_instrument_editor(self, score, track_idx):
            raise LiveEditorUnavailable("no live host")

        def open_effect_editor(self, score, target, track_idx, fx_idx):
            raise LiveEditorUnavailable("no live host")

        def editor_status(self, project_name=""):
            return {"mode": "worker", "active": False}

        def save_live_state(self, *args):
            raise LiveEditorUnavailable("no live host")

    register_live_editor_provider(_Unavailable())
    opened: list[str] = []
    monkeypatch.setattr(vw, "open_editor", lambda path, **kwargs: opened.append(path) or {"opened": True})

    _, inst = EditBatch().add("open_instrument_editor", track=0).apply(score)
    _, eff = EditBatch().add(
        "open_effect_editor",
        track=0,
        value={"target": "track", "index": 0},
    ).apply(score)

    assert inst.ok and eff.ok
    assert opened == [str(plugin), str(fx)]


def test_command_editors_preserve_live_unavailable_reason_when_fallback_fails(tmp_path, monkeypatch):
    import tsov.host.vst_worker as vw

    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    score = _score(plugin, fx)

    class _Unavailable:
        def open_instrument_editor(self, score, track_idx):
            raise LiveEditorUnavailable("host not ready")

        def open_effect_editor(self, score, target, track_idx, fx_idx):
            raise LiveEditorUnavailable("fx host not ready")

        def editor_status(self, project_name=""):
            return {"mode": "worker", "active": False}

        def save_live_state(self, *args):
            raise LiveEditorUnavailable("no live host")

    def _boom(path, **kwargs):
        raise RuntimeError("No module named 'dawdreamer'")

    register_live_editor_provider(_Unavailable())
    monkeypatch.setattr(vw, "open_editor", _boom)

    _, inst = EditBatch().add("open_instrument_editor", track=0).apply(score)
    _, eff = EditBatch().add(
        "open_effect_editor",
        track=0,
        value={"target": "track", "index": 0},
    ).apply(score)

    assert not inst.ok and "host not ready" in inst.errors[0] and "dawdreamer" in inst.errors[0]
    assert not eff.ok and "fx host not ready" in eff.errors[0] and "dawdreamer" in eff.errors[0]


def test_state_persistence_ops_are_journaled_and_undoable(tmp_path):
    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    inst_state = tmp_path / "inst.state"
    fx_state = tmp_path / "fx.state"
    inst_state.write_bytes(b"inst")
    fx_state.write_bytes(b"fx")
    project = Project.create("editor-undo", _score(plugin, fx), parent=tmp_path)
    batch = EditBatch(label="save editor states")
    batch.add(
        "save_instrument_state",
        track=0,
        value={"state_path": str(inst_state)},
    )
    batch.add(
        "set_effect_state",
        track=0,
        index=0,
        value={"target": "track", "index": 0, "state_path": str(fx_state)},
    )

    result = project.apply_batch(batch)
    assert result["ok"] and result["changed"] is True
    assert project.score.tracks[0].instrument.preset["path"] == str(inst_state)
    assert project.score.tracks[0].instrument.effects[0].params["state_path"] == str(fx_state)
    assert project.undo() is True
    assert project.score.tracks[0].instrument.preset is None
    assert "state_path" not in project.score.tracks[0].instrument.effects[0].params
    assert project.redo() is True
    assert project.score.tracks[0].instrument.preset["path"] == str(inst_state)
    assert project.score.tracks[0].instrument.effects[0].params["state_path"] == str(fx_state)


def test_fx_open_editor_tool_uses_command_path(tmp_path):
    plugin = _plugin(tmp_path, "Fx.vst3")
    score = _score(plugin, plugin, master=False)
    score_path = tmp_path / "score.json"
    score_path.write_text(json.dumps(score.to_dict(), ensure_ascii=False), encoding="utf-8")
    provider = _Provider()
    register_live_editor_provider(provider)

    message = tool_fx({
        "score_path": str(score_path),
        "action": "open_editor",
        "target": "track",
        "track": 0,
        "index": 0,
    })

    assert "已打开效果编辑器" in message
    assert provider.effect_calls[0][1:] == ("track", 0, 0)
    assert "open_editor" in build_default_registry().get("fx").parameters["properties"]["action"]["enum"]
    assert "open_effect_editor" not in {spec.name for spec in build_default_registry().specs()}


def test_fx_save_card_snapshots_fresh_live_state(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path, "Fx.vst3")
    score = _score(plugin, plugin, master=False)
    score_path = tmp_path / "score.json"
    score_path.write_text(json.dumps(score.to_dict(), ensure_ascii=False), encoding="utf-8")
    presets = tmp_path / "presets"
    monkeypatch.setenv("TSOV_PRESETS_DIR", str(presets))
    provider = _Provider()
    register_live_editor_provider(provider)

    message = tool_fx({
        "score_path": str(score_path),
        "action": "save_card",
        "target": "track",
        "track": 0,
        "index": 0,
        "card_id": "live-fx-card",
        "name": "Live FX",
    })

    assert "已抓取实时 state" in message
    assert provider.state_calls
    card = PresetCardLibrary(presets).get("live-fx-card")
    blob = PresetCardLibrary(presets).resolve_blob_path(card)
    assert blob is not None and blob.read_bytes() == b"FRESH-PROVIDER-STATE"


def test_editor_status_and_sync_endpoint_keep_live_pid(tmp_path):
    import tsov.host.vst_worker as vw

    plugin = _plugin(tmp_path, "Inst.vst3")
    score = _score(plugin, plugin, master=False)
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    (project_dir / "score.json").write_text(
        json.dumps(score.to_dict(), ensure_ascii=False),
        encoding="utf-8",
    )
    app = create_app(tmp_path)
    state = app.state.tsov
    proj = state.get_project("proj")
    fake = _FakeClient()
    fake.editor_status_result = {
        "open": True,
        "count": 2,
        "windows": [
            {"target": "track", "track": 0, "fx_index": 0},
            {"target": "effect", "track": 0, "fx_index": 0},
        ],
        "last_closed_epoch": 5,
    }
    last_closed = tmp_path.parent / ".tsov-editor" / "closed.state"
    last_closed.parent.mkdir(parents=True, exist_ok=True)
    last_closed.write_bytes(b"closed")
    manifest = tmp_path.parent / ".tsov-live" / "proj-test.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    _bind_transport(state.live, proj, fake, manifest)

    with TestClient(app) as client:
        status = client.get("/api/projects/proj/instrument/editor-status")
        assert status.status_code == 200, status.text
        body = status.json()
        assert body["mode"] == "live" and body["active"] is True
        assert body["count"] == 2 and len(body["windows"]) == 2
        assert body["closed_epoch"] == 5

        synced = client.post(
            "/api/projects/proj/live/sync-editor-state",
            json={
                "target": "track",
                "track": 0,
                "index": 0,
                "state_path": str(last_closed),
            },
        )
        assert synced.status_code == 200, synced.text
        payload = synced.json()
        assert payload["mode"] == "live" and payload["restarted"] is False
        assert payload["client_pid"] == 4321
        assert fake.restarts == 0
        assert fake.load_state_calls[-1][0] == "track"
        assert proj.score.tracks[0].instrument.preset["path"] == str(last_closed)
        assert vw.plugin_epoch(str(plugin)) >= 1

        effect_state = tmp_path / "effect.state"
        effect_state.write_bytes(b"effect-state")
        synced_fx = client.post(
            "/api/projects/proj/live/sync-editor-state",
            json={
                "target": "effect",
                "track": 0,
                "fx_index": 0,
                "state_path": str(effect_state),
            },
        )
        assert synced_fx.status_code == 200, synced_fx.text
        assert synced_fx.json()["restarted"] is False
        assert proj.score.tracks[0].instrument.effects[0].params["state_path"] == str(
            effect_state
        )
        assert fake.load_state_calls[-1][0] == "effect"


def test_live_editor_registry_and_worker_status_fallback(monkeypatch):
    import tsov.host.vst_worker as vw

    provider = _Provider()
    register_live_editor_provider(provider)
    assert get_live_editor_provider() is provider
    live = resolve_live_or_worker_editor_status("demo")
    assert live["mode"] == "live" and live["project"] == "demo"

    provider.active = False
    monkeypatch.setattr(
        vw,
        "editor_status",
        lambda: {"open": False, "path": None, "worker_pid": None},
    )
    worker = resolve_live_or_worker_editor_status("demo")
    assert worker["mode"] == "worker" and worker["active"] is False


def test_idle_shutdown_skips_when_editor_window_open(monkeypatch):
    import time
    from tsov.webapp.live_transport import LiveTransport
    from tsov.webapp.state import EventBus

    monkeypatch.setenv("TSOV_LIVE_IDLE_SHUTDOWN", "0.08")

    class _OpenEditorClient:
        info = {}

        def __init__(self) -> None:
            self.stopped = False
            self.window_open = True

        def transport(self, action, **kwargs):
            return {"ok": True}

        def editor_status(self):
            return {"open": self.window_open, "windows": [{"target": "track"}] if self.window_open else []}

        def stop(self):
            self.stopped = True

    transport = LiveTransport(EventBus())
    client = _OpenEditorClient()
    transport._client = client
    transport._project_name = "demo"
    transport.stop("demo")
    time.sleep(0.22)
    assert client.stopped is False
    assert transport._client is client

    client.window_open = False
    time.sleep(0.22)
    assert client.stopped is True
    assert transport._client is None


def test_open_editor_acquires_device_and_sync_schedules_release(tmp_path, monkeypatch):
    from tsov.webapp.live_transport import LiveTransport
    from tsov.webapp.state import EventBus

    monkeypatch.setenv("TSOV_LIVE_RELEASE_DELAY", "0.05")
    plugin = _plugin(tmp_path, "Inst.vst3")
    project = _Project(_score(plugin, None, master=False), tmp_path)

    class _TransportSpyClient(_FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.actions: list[str] = []

        def transport(self, action, **params):
            self.actions.append(str(action))
            return {"ok": True, "sampleRate": 44100.0, "blockSize": 128}

    fake = _TransportSpyClient()
    transport = LiveTransport(EventBus())
    _bind_transport(transport, project, fake, tmp_path / "manifest.json")

    res = transport.open_instrument_editor(project.score, 0)
    transport._cancel_idle_shutdown()
    assert res["ok"] is True
    assert "acquire_device" in fake.actions
    assert "release_device" not in fake.actions

    state = tmp_path / "saved.state"
    state.write_bytes(b"ok")
    fake.editor_status_result = {"open": False, "windows": []}
    transport.sync_editor_state(project, "instrument", 0, 0, str(state))
    transport._cancel_idle_shutdown()
    import time

    time.sleep(0.15)
    assert "release_device" in fake.actions


def test_release_if_idle_skips_while_editor_window_open(tmp_path, monkeypatch):
    import time
    from tsov.webapp.live_transport import LiveTransport
    from tsov.webapp.state import EventBus

    monkeypatch.setenv("TSOV_LIVE_RELEASE_DELAY", "0.05")
    plugin = _plugin(tmp_path, "Inst.vst3")
    project = _Project(_score(plugin, None, master=False), tmp_path)

    class _SpyClient(_FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.actions: list[str] = []

        def transport(self, action, **params):
            self.actions.append(str(action))
            return {"ok": True}

    fake = _SpyClient()
    fake.editor_status_result = {"open": True, "windows": [{"target": "track"}]}
    transport = LiveTransport(EventBus())
    _bind_transport(transport, project, fake, tmp_path / "manifest.json")

    transport.stop(project.name, release_now=False)
    transport._cancel_idle_shutdown()
    time.sleep(0.15)
    assert "release_device" not in fake.actions


def test_stop_release_now_skips_when_editor_window_open(tmp_path):
    from tsov.webapp.live_transport import LiveTransport
    from tsov.webapp.state import EventBus

    plugin = _plugin(tmp_path, "Inst.vst3")
    project = _Project(_score(plugin, None, master=False), tmp_path)

    class _SpyClient(_FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.actions: list[str] = []

        def transport(self, action, **params):
            self.actions.append(str(action))
            return {"ok": True}

    fake = _SpyClient()
    fake.editor_status_result = {"open": True, "windows": [{"target": "track"}]}
    transport = LiveTransport(EventBus())
    _bind_transport(transport, project, fake, tmp_path / "manifest.json")

    transport.stop(project.name, release_now=True)
    transport._cancel_idle_shutdown()
    assert "release_device" not in fake.actions


def test_sync_editor_state_deduplicates_matching_state_signature(tmp_path):
    from tsov.webapp.live_transport import LiveTransport
    from tsov.webapp.state import EventBus

    plugin = _plugin(tmp_path, "Inst.vst3")
    project = _Project(_score(plugin, None, master=False), tmp_path)
    fake = _FakeClient()
    transport = LiveTransport(EventBus())
    _bind_transport(transport, project, fake, tmp_path / "manifest.json")

    state_file = tmp_path / "saved.state"
    state_file.write_bytes(b"live-state")
    first = transport.sync_editor_state(project, "instrument", 0, 0, str(state_file))
    transport._cancel_idle_shutdown()
    second = transport.sync_editor_state(project, "instrument", 0, 0, str(state_file))
    transport._cancel_idle_shutdown()

    assert first["ok"] is True and second["ok"] is True
    assert second.get("already_synced") is True
    assert len(fake.load_state_calls) == 1


def test_sync_editor_state_key_matches_hot_update_and_skips_in_process_reload(tmp_path):
    """P133: 乐器轨签名键须与 _state_signatures/_apply_manifest_hot_updates 一致，且同进程关窗免重载。"""
    import time
    from tsov.webapp.live_transport import LiveTransport
    from tsov.webapp.state import EventBus

    plugin = _plugin(tmp_path, "Inst.vst3")
    project = _Project(_score(plugin, None, master=False), tmp_path)
    state_file = tmp_path / "inst.state"
    state_file.write_bytes(b"v1-state")
    project.score.tracks[0].instrument.preset = {"kind": "state", "path": str(state_file)}

    fake = _FakeClient()
    transport = LiveTransport(EventBus())
    _bind_transport(transport, project, fake, tmp_path / "manifest.json")

    # 模拟 JUCE 关窗在进程内刚完成 saveState 并改写磁盘文件
    time.sleep(0.01)
    state_file.write_bytes(b"v2-in-process-saved")
    res = transport.sync_editor_state(
        project,
        "instrument",
        0,
        0,
        str(state_file),
        saved_in_process=True,
    )
    transport._cancel_idle_shutdown()
    assert res["ok"] is True
    assert res.get("saved_in_process") is True
    assert len(fake.load_state_calls) == 0

    # 紧接着走 _apply_manifest_hot_updates（模拟 /live/bounce）：键名命中，0 次 load_state
    tracks, _ = transport._manifest_for(project)
    cur_sigs = transport._state_signatures(tracks, [], [])
    actions = transport._apply_manifest_hot_updates(
        fake,
        transport._manifest_tracks,
        tracks,
        [],
        [],
        dict(transport._manifest_state_signatures),
        cur_sigs,
    )
    assert actions == []
    assert len(fake.load_state_calls) == 0

    # 若外部进程修改了磁盘 .state 文件，仍应触发 1 次 load_state
    time.sleep(0.01)
    state_file.write_bytes(b"v3-external-replaced-state")
    cur_sigs_ext = transport._state_signatures(tracks, [], [])
    actions_ext = transport._apply_manifest_hot_updates(
        fake,
        transport._manifest_tracks,
        tracks,
        [],
        [],
        dict(transport._manifest_state_signatures),
        cur_sigs_ext,
    )
    assert any(a.endswith(":state") for a in actions_ext)
    assert len(fake.load_state_calls) == 1


def test_host_client_start_preserves_pre_exit_error_lines(tmp_path, monkeypatch):
    import tsov.host.host_client as hc
    from tsov.host.host_client import HostClient, HostError

    exe = tmp_path / "tsov-host.exe"
    exe.write_bytes(b"exe")
    manifest = tmp_path / "manifest.json"
    manifest.write_text("[]", encoding="utf-8")

    class _FakeProc:
        def __init__(self):
            self.pid = 999
            self.returncode = 4
            self._lines = iter(
                [
                    "Initializing LSRLib...\n",
                    "track load failed: track 1 effect 1 params failed: unknown parameter: threshold_db\n",
                ]
            )
            self._polled = 0

        @property
        def stdout(self):
            return self

        def readline(self):
            return next(self._lines, "")

        def read(self):
            return ""

        def poll(self):
            self._polled += 1
            return None if self._polled == 1 else self.returncode

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            pass

    monkeypatch.setattr(hc.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    client = HostClient(manifest, host=exe)
    with pytest.raises(HostError) as excinfo:
        client.start(timeout=2.0)
    msg = str(excinfo.value)
    assert "code=4" in msg
    assert "unknown parameter: threshold_db" in msg


def test_resolve_vst3_params_maps_pedalboard_physical_bool_and_enum(tmp_path, monkeypatch):
    import sys
    import types
    import tsov.host.effect as eff

    fx_bin = tmp_path / "RealFx.vst3"
    fx_bin.write_bytes(b"MZ" + b"\x00" * 4096)

    class _FakeParam:
        def __init__(self, index: int, display_name: str, ptype, curve, rng=None):
            self.index = index
            self._display_name = display_name
            self.type = ptype
            self.range = rng if rng is not None else ((0.0, 100.0) if ptype is float else (False, True))
            self.valid_values = ["Slow", "Fast"] if ptype is str else None
            self._curve = curve

        def get_raw_value_for(self, val):
            return self._curve(val)

        def __str__(self):
            return f'<FakeParam name="{self._display_name}">'

    fake_plugin = SimpleNamespace(
        parameters={
            "threshold_db": _FakeParam(0, "Threshold", float, lambda v: (v + 60.0) / 60.0, rng=(-60.0, 0.0)),
            "hpf_on_off": _FakeParam(11, "HPF On/Off", bool, lambda v: 1.0 if v else 0.0),
            "compress": _FakeParam(3, "Compress", str, lambda v: 1.0 if v == "Fast" else 0.0),
            "mix": _FakeParam(4, "Mix", float, lambda v: v / 100.0, rng=(0.0, 100.0)),
        }
    )
    fake_pb = types.ModuleType("pedalboard")
    fake_pb.load_plugin = lambda _p: fake_plugin
    monkeypatch.setitem(sys.modules, "pedalboard", fake_pb)
    eff._VST3_NORMALIZED_PARAM_CACHE.clear()

    mapped = eff.resolve_vst3_params_for_host(
        str(fx_bin),
        {
            "path": str(fx_bin),
            "threshold_db": -18,
            "hpf_on_off": True,
            "compress": "Fast",
            "Mix": 0.35,
            "bad_enum": "Nope",
        },
    )
    assert mapped["0"] == pytest.approx(0.7)
    assert mapped["11"] == pytest.approx(1.0)
    assert mapped["3"] == pytest.approx(1.0)
    assert mapped["Mix"] == pytest.approx(0.35)
    assert "bad_enum" not in mapped


def test_play_route_returns_502_with_detail_on_host_error(tmp_path, monkeypatch):
    from tsov.host.host_client import HostError

    monkeypatch.setattr("tsov.webapp.config.AGENT_SESSION_DIR", str(tmp_path / "agent-sessions"))
    app = create_app(output_dir=tmp_path)

    class _FailLive:
        def play(self, *args, **kwargs):
            raise HostError("host exited before IPC ready (code=4): boom")

        def stop(self, *args, **kwargs):
            return {"ok": True}

        def close(self):
            pass

    app.state.tsov.live = _FailLive()
    client = TestClient(app)
    created = client.post(
        "/api/projects",
        json={
            "name": "p",
            "score": {
                "title": "p",
                "tempo": 120.0,
                "time_signature": "4/4",
                "key_candidates": [],
                "tracks": [
                    {
                        "name": "piano",
                        "instrument": {"backend": "fluidsynth", "program": "piano", "volume": 1.0, "effects": []},
                        "notes": [],
                    }
                ],
                "meta": {},
            },
        },
    )
    assert created.status_code == 200
    resp = client.post("/api/projects/p/play", json={})
    assert resp.status_code == 502
    assert "boom" in resp.json()["error"]


def test_resolve_vst3_params_skips_probe_for_normalized_display_params(tmp_path, monkeypatch):
    import sys
    import types
    import tsov.host.effect as eff

    fx_bin = tmp_path / "NormalizedFx.vst3"
    fx_bin.write_bytes(b"MZ" + b"\x00" * 4096)
    load_calls: list[str] = []

    fake_pb = types.ModuleType("pedalboard")

    def _load_plugin(path):
        load_calls.append(str(path))
        raise AssertionError("已归一化显示名不应触发 pedalboard.load_plugin")

    fake_pb.load_plugin = _load_plugin
    monkeypatch.setitem(sys.modules, "pedalboard", fake_pb)
    monkeypatch.setattr(eff, "_VST3_NORMALIZED_PARAM_CACHE", {})

    mapped = eff.resolve_vst3_params_for_host(
        str(fx_bin),
        {"A Amp EG Attack": 0.3, "Mix": 0.35},
    )

    assert load_calls == []
    assert mapped == {"A Amp EG Attack": 0.3, "Mix": 0.35}


def test_resolve_vst3_params_keeps_snake_case_probe(tmp_path, monkeypatch):
    import sys
    import types
    import tsov.host.effect as eff

    fx_bin = tmp_path / "SnakeCaseFx.vst3"
    fx_bin.write_bytes(b"MZ" + b"\x00" * 4096)
    load_calls: list[str] = []

    class _FakeParam:
        index = 4
        type = float
        range = (0.0, 100.0)
        valid_values = None

        def get_raw_value_for(self, value):
            return float(value) / 100.0

        def __str__(self):
            return '<FakeParam name="Mix">'

    fake_plugin = SimpleNamespace(parameters={"mix": _FakeParam()})
    fake_pb = types.ModuleType("pedalboard")

    def _load_plugin(path):
        load_calls.append(str(path))
        return fake_plugin

    fake_pb.load_plugin = _load_plugin
    monkeypatch.setitem(sys.modules, "pedalboard", fake_pb)
    monkeypatch.setenv("TSOV_FX_INPROC", "1")
    monkeypatch.setattr(eff, "_VST3_NORMALIZED_PARAM_CACHE", {})

    mapped = eff.resolve_vst3_params_for_host(str(fx_bin), {"mix": 0.5})

    assert load_calls == [str(fx_bin)]
    assert mapped == {"4": pytest.approx(0.005)}


def test_resolve_vst3_params_disk_cache_survives_memory_clear(tmp_path, monkeypatch):
    import sys
    import types
    import tsov.host.effect as eff

    fx_bin = tmp_path / "CachedFx.vst3"
    fx_bin.write_bytes(b"MZ" + b"\x00" * 4096)
    cache_path = tmp_path / "vst3-param-cache.json"
    probe_calls: list[tuple[str, list[tuple[str, object]]]] = []

    fake_pb = types.ModuleType("pedalboard")

    def _load_plugin(_path):
        raise AssertionError("子进程探针测试不应在父进程调用 load_plugin")

    _load_plugin.__module__ = "pedalboard"
    fake_pb.load_plugin = _load_plugin
    monkeypatch.setitem(sys.modules, "pedalboard", fake_pb)
    monkeypatch.setenv("TSOV_VST3_PARAM_CACHE_PATH", str(cache_path))
    monkeypatch.delenv("TSOV_VST3_PARAM_CACHE_DISABLE", raising=False)
    monkeypatch.delenv("TSOV_FX_INPROC", raising=False)
    monkeypatch.setattr(eff, "_VST3_NORMALIZED_PARAM_CACHE", {})

    def _probe(resolved, pairs):
        probe_calls.append((resolved, list(pairs)))
        return [("0", 0.42) for _ in pairs]

    monkeypatch.setattr(eff, "_probe_resolve_vst3_params_subprocess", _probe)

    first = eff.resolve_vst3_params_for_host(str(fx_bin), {"threshold_db": -18})
    assert first == {"0": pytest.approx(0.42)}
    assert cache_path.is_file()

    eff._VST3_NORMALIZED_PARAM_CACHE.clear()
    second = eff.resolve_vst3_params_for_host(str(fx_bin), {"threshold_db": -18})

    assert second == first
    assert len(probe_calls) == 1
