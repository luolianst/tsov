from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tsov.core.notes import Note
from tsov.core.score import Bus, Effect, Instrument, Score, Track
from tsov.host.host_client import HostClient, HostError
from tsov.webapp.live_transport import LiveSyncError, LiveTransport
from tsov.webapp.state import EventBus


class _Project:
    def __init__(self, score: Score, root: Path, name: str = "p") -> None:
        self.score = score
        self.root = root
        self.name = name
        self._rev = 4

    def attach_live(self, client) -> None:
        self._live_client = client


class _FakeClient:
    def __init__(self, *, patch_error: Exception | None = None) -> None:
        self.info = {"sampleRate": 44100.0}
        self.revision = 3
        self.proc = SimpleNamespace(pid=9876)
        self.patch_error = patch_error
        self.graph_patch_calls: list[tuple[list[dict], dict]] = []
        self.save_state_calls: list[tuple] = []
        self.stopped = 0
        self.editor_status_result: dict = {
            "open": False,
            "windows": [],
            "recent_closed": [],
        }

    def graph_patch(self, ops, **kwargs):
        self.graph_patch_calls.append((list(ops), dict(kwargs)))
        if self.patch_error is not None:
            raise self.patch_error
        self.revision += 1
        return {"ok": True, "graph_rev": self.revision}

    def editor_status(self):
        return dict(self.editor_status_result)

    def save_state(self, target, state_path, track=0, fx_index=0, bus=None):
        Path(state_path).parent.mkdir(parents=True, exist_ok=True)
        Path(state_path).write_bytes(b"saved")
        self.save_state_calls.append((target, str(state_path), int(track), int(fx_index)))
        return {"ok": True}

    def stop(self):
        self.stopped += 1

    def transport(self, action, **params):
        return {"ok": True, "action": action}

    def apply_params(self, *args, **kwargs):
        return {"ok": True}

    def set_effect_bypass(self, *args, **kwargs):
        return {"ok": True}

    def load_state(self, *args, **kwargs):
        return {"ok": True}


class _GraphRevisionConflictClient(_FakeClient):
    def __init__(
        self,
        *,
        state_tracks: list[dict] | None = None,
        conflicts: int = 1,
    ) -> None:
        super().__init__()
        self.graph_rev = 3
        self.state_tracks = list(state_tracks or [])
        self.conflicts = conflicts
        self.state_calls = 0

    def state(self):
        self.state_calls += 1
        self.graph_rev = 4
        return {
            "ok": True,
            "revision": self.revision,
            "graph_rev": self.graph_rev,
            "tracks": list(self.state_tracks),
        }

    def graph_patch(self, ops, **kwargs):
        self.graph_patch_calls.append((list(ops), dict(kwargs)))
        if len(self.graph_patch_calls) <= self.conflicts:
            raise HostError("-32001: graph revision conflict")
        return {"ok": True, "graph_rev": self.graph_rev}


def _note(pitch: int = 60) -> Note:
    return Note(start=0.0, end=0.5, pitch_midi=pitch, pitch_hz=261.63, velocity=0.8)


def _plugin(root: Path, name: str) -> Path:
    path = root / name
    path.write_bytes(b"fake-vst3")
    return path


def _track(name: str, plugin: Path, *, effects: list[Effect] | None = None) -> Track:
    return Track(
        name=name,
        instrument=Instrument(
            backend="vst3",
            program=f"vst3:{plugin}",
            effects=list(effects or []),
        ),
        notes=[_note(60 + len(name))],
    )


def _bind(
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
    transport._manifest_buses = list(transport._manifest_buses)
    transport._manifest_master_effects = list(transport._manifest_master_effects)
    transport._manifest_state_signatures = transport._state_signatures(
        tracks,
        transport._manifest_master_effects,
        transport._manifest_buses,
    )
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


def _bind_in_memory(
    transport: LiveTransport,
    project: _Project,
    client: _FakeClient,
    previous_tracks: list[dict],
    monkeypatch,
) -> None:
    current_tracks = [
        {
            **previous_tracks[0],
            "effects": [
                {"uid": "slot-a", "type": "builtin", "kind": "reverb"}
            ],
        }
    ]
    transport._client = client
    transport._project = project
    transport._project_name = project.name
    transport._active_project = project
    transport._selected = [0]
    transport._manifest = None
    transport._manifest_tracks = list(previous_tracks)
    transport._manifest_buses = []
    transport._manifest_master_effects = []
    transport._manifest_state_signatures = {}
    monkeypatch.setattr(
        transport,
        "_manifest_for",
        lambda _project: (current_tracks, [0]),
    )
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_prune_assets", lambda *_args: 0)
    monkeypatch.setattr(
        transport,
        "_requires_full_rebuild",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        transport,
        "_apply_manifest_hot_updates",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(transport, "_state_signatures", lambda *_args: {})


def test_host_client_graph_patch_rpc_contract():
    client = HostClient("manifest.json")
    calls: list[tuple[str, dict]] = []
    client.request = lambda method, params=None: calls.append(
        (method, dict(params or {}))
    ) or {"ok": True, "graph_rev": 9}

    result = client.graph_patch(
        [{"op": "move_tracks", "order": [1, 0]}],
        transaction_id="tx-1",
        base_project_rev=12,
        base_graph_rev=3,
    )

    assert result["graph_rev"] == 9 and client.graph_rev == 9 and client.revision == 0
    assert calls == [
        (
            "graph_patch",
            {
                "transaction_id": "tx-1",
                "base_project_rev": 12,
                "base_graph_rev": 3,
                "ops": [{"op": "move_tracks", "order": [1, 0]}],
            },
        )
    ]


def test_track_and_slot_uids_survive_deserialization_reorder_and_replace(tmp_path):
    plugin_a = _plugin(tmp_path, "A.vst3")
    plugin_b = _plugin(tmp_path, "B.vst3")
    score = Score(
        title="p",
        tracks=[
            _track(
                "lead",
                plugin_a,
                effects=[
                    Effect(type="reverb", params={"room_size": 0.4}),
                    Effect(type="vst3", params={"path": str(plugin_b), "Mix": 0.2}),
                ],
            ),
            _track("pad", plugin_b, effects=[Effect(type="compressor", params={})]),
        ],
    )
    project = _Project(score, tmp_path)
    transport = LiveTransport(EventBus())

    first, _ = transport._manifest_for(project)
    lead_uid = first[0]["uid"]
    pad_uid = first[1]["uid"]
    builtin_uid = first[0]["effects"][0]["uid"]
    lead_vst_uid = first[0]["effects"][1]["uid"]
    pad_slot_uid = first[1]["effects"][0]["uid"]

    # Undo/redo style full deserialize: object identity is gone, names/sources align.
    project.score = Score.from_dict(project.score.to_dict())
    project.score.tracks.reverse()
    second, _ = transport._manifest_for(project)
    by_name = {item["name"]: item for item in second}
    assert by_name["lead"]["uid"] == lead_uid
    assert by_name["pad"]["uid"] == pad_uid
    assert by_name["lead"]["effects"][0]["uid"] == builtin_uid
    assert by_name["lead"]["effects"][1]["uid"] == lead_vst_uid
    assert by_name["pad"]["effects"][0]["uid"] == pad_slot_uid

    score_lead = next(track for track in project.score.tracks if track.name == "lead")
    score_lead.instrument.effects.reverse()
    third, _ = transport._manifest_for(project)
    lead_third = next(item for item in third if item["name"] == "lead")
    assert lead_third["effects"][0]["uid"] == lead_vst_uid
    assert lead_third["effects"][1]["uid"] == builtin_uid

    score_lead.instrument.effects[0] = Effect(
        type="vst3",
        params={"path": str(plugin_a), "Mix": 0.9},
    )
    fourth, _ = transport._manifest_for(project)
    lead_fourth = next(item for item in fourth if item["name"] == "lead")
    assert lead_fourth["effects"][0]["uid"] == lead_vst_uid
    assert lead_fourth["effects"][0]["generation"] == 2
    assert lead_fourth["effects"][1]["uid"] == builtin_uid
    assert lead_fourth["effects"][1]["generation"] == 1


def test_editor_state_path_prefers_explicit_then_uid_and_ignores_index_drift(tmp_path):
    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    score = Score(
        title="p",
        tracks=[
            _track(
                "lead",
                plugin,
                effects=[
                    Effect(type="reverb", params={}),
                    Effect(type="vst3", params={"path": str(fx)}),
                ],
            )
        ],
    )
    project = _Project(score, tmp_path)
    transport = LiveTransport(EventBus())
    transport._manifest_for(project)
    _, slot_uid, _ = transport._slot_identity(
        project,
        target="effect",
        track_idx=0,
        fx_idx=1,
    )

    state = transport._editor_state_for(
        project,
        plugin=str(fx),
        target="track",
        track_idx=0,
        fx_idx=1,
        slot_uid=slot_uid,
    )
    explicit = tmp_path / "explicit.state"
    explicit.write_bytes(b"x")
    assert transport._editor_state_for(
        project,
        plugin=str(fx),
        target="track",
        track_idx=0,
        fx_idx=1,
        slot_uid=slot_uid,
        state_path=explicit,
    ) == explicit

    score.tracks[0].instrument.effects.insert(0, Effect(type="compressor", params={}))
    transport._manifest_for(project)
    drifted = transport._editor_state_for(
        project,
        plugin=str(fx),
        target="track",
        track_idx=0,
        fx_idx=2,
        slot_uid=slot_uid,
    )
    assert drifted == state


def test_compile_graph_patch_separates_insert_replace_remove_and_bus_targets():
    transport = LiveTransport(EventBus())
    previous_tracks = [
        {
            "uid": "trk-a",
            "type": "vst3",
            "plugin": "A",
            "effects": [
                {"uid": "slot-builtin", "type": "builtin", "kind": "reverb"},
                {"uid": "slot-vst", "type": "vst3", "plugin": "Old"},
            ],
        },
        {"uid": "trk-b", "type": "sf2", "soundfont": "x", "program": 1},
    ]
    current_tracks = [
        {
            **previous_tracks[0],
            "plugin": "New",
            "effects": [
                {"uid": "slot-new", "type": "builtin", "kind": "compressor"},
                {"uid": "slot-builtin", "type": "builtin", "kind": "reverb"},
                {
                    "uid": "slot-vst",
                    "type": "vst3",
                    "plugin": "NewFx",
                    "generation": 2,
                },
            ],
        },
        previous_tracks[1],
    ]
    previous_buses = [
        {
            "uid": "bus-a",
            "name": "drums",
            "effects": [{"uid": "bus-old", "type": "builtin", "kind": "reverb"}],
        }
    ]
    current_buses = [
        {
            "uid": "bus-a",
            "name": "drums",
            "effects": [
                {"uid": "bus-new", "type": "builtin", "kind": "compressor"},
                {"uid": "bus-old", "type": "builtin", "kind": "reverb"},
            ],
        }
    ]

    ops = transport._compile_graph_patch(
        previous_tracks,
        current_tracks,
        previous_buses=previous_buses,
        current_buses=current_buses,
        previous_master_effects=[],
        current_master_effects=[],
    )
    by_op: dict[str, list[dict]] = {}
    for op in ops:
        by_op.setdefault(str(op["op"]), []).append(op)

    assert "replace_track_source" in by_op
    assert {
        op["slot_uid"]
        for op in by_op["insert_effect"]
        if op["owner_uid"] == "trk-a"
    } == {"slot-new"}
    replace = next(
        op
        for op in by_op["replace_effect"]
        if op["owner_uid"] == "trk-a"
    )
    assert replace["slot_uid"] == "slot-vst"
    assert replace["instance_generation"] == 2
    bus_insert = next(
        op
        for op in by_op["insert_effect"]
        if op["owner_uid"] == "bus-a"
    )
    assert bus_insert["target"] == "bus_effect"
    assert bus_insert["slot_uid"] == "bus-new"


def test_compile_graph_patch_move_order_is_new_position_to_old_index():
    transport = LiveTransport(EventBus())
    previous = [
        {"uid": "a", "type": "sf2"},
        {"uid": "b", "type": "sf2"},
        {"uid": "c", "type": "sf2"},
    ]
    current = [previous[2], previous[0], previous[1]]

    ops = transport._compile_graph_patch(previous, current)

    assert ops == [{"op": "move_tracks", "order": [2, 0, 1]}]


def test_ensure_client_uses_graph_patch_instead_of_process_rebuild(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path, "Inst.vst3")
    score = Score(title="p", tracks=[_track("lead", plugin, effects=[])])
    project = _Project(score, tmp_path)
    fake = _FakeClient()
    transport = LiveTransport(EventBus())
    _bind(transport, project, fake, tmp_path / "manifest.json")
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_prune_assets", lambda _project, _tracks: 0)
    synced: list[tuple] = []
    project._live_bridge = SimpleNamespace(
        client=fake,
        sync=lambda score: synced.append(("sync", score)),
    )

    score.tracks[0].instrument.effects.append(
        Effect(type="reverb", params={"room_size": 0.4})
    )

    assert transport._ensure_client(project) is fake
    assert fake.stopped == 0
    assert len(fake.graph_patch_calls) == 1
    ops, kwargs = fake.graph_patch_calls[0]
    assert ops[0]["op"] == "insert_effect"
    assert kwargs["base_project_rev"] == 4
    assert kwargs["base_graph_rev"] == 3
    assert kwargs["transaction_id"].startswith("tx-")
    assert synced and synced[0][1] is score


def test_graph_patch_unsupported_stages_new_sidecar_after_saving_windows(
    tmp_path, monkeypatch
):
    plugin = _plugin(tmp_path, "Inst.vst3")
    score = Score(title="p", tracks=[_track("lead", plugin, effects=[])])
    project = _Project(score, tmp_path)
    old = _FakeClient(patch_error=HostError("-32601: method not found"))
    saved_state = tmp_path / "open.state"
    old.editor_status_result = {
        "open": True,
        "windows": [
            {
                "target": "track",
                "track": 0,
                "fx_index": 0,
                "state_path": str(saved_state),
            }
        ],
    }
    new = _FakeClient()
    new_manifest = tmp_path / "new-manifest.json"
    transport = LiveTransport(EventBus())
    _bind(transport, project, old, tmp_path / "manifest.json")
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_prune_assets", lambda _project, _tracks: 0)
    monkeypatch.setattr(
        transport,
        "_start_sidecar",
        lambda *args, **kwargs: (new, new_manifest, "Exclusive"),
    )

    score.tracks.append(_track("pad", plugin))
    assert transport._ensure_client(project) is new
    assert old.save_state_calls
    assert old.stopped == 1
    assert transport._client is new
    assert transport.live_sync_status("p")["state"] == "degraded"


def test_failed_staged_rebuild_keeps_old_client_and_marks_degraded(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path, "Inst.vst3")
    score = Score(title="p", tracks=[_track("lead", plugin)])
    project = _Project(score, tmp_path)
    old = _FakeClient(patch_error=HostError("method not found"))
    transport = LiveTransport(EventBus())
    _bind(transport, project, old, tmp_path / "manifest.json")
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_prune_assets", lambda _project, _tracks: 0)
    monkeypatch.setattr(
        transport,
        "_start_sidecar",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("new host failed")),
    )

    score.tracks.append(_track("pad", plugin))
    with pytest.raises(LiveSyncError, match="old sidecar kept"):
        transport._ensure_client(project)

    assert transport._client is old
    assert old.stopped == 0
    status = transport.live_sync_status("p")
    assert status["state"] == "degraded"
    assert "new host failed" in status["error"]


def test_normalize_editor_windows_returns_uid_fields_and_full_chain_index(tmp_path):
    plugin = _plugin(tmp_path, "Inst.vst3")
    fx = _plugin(tmp_path, "Fx.vst3")
    score = Score(
        title="p",
        tracks=[
            _track(
                "lead",
                plugin,
                effects=[
                    Effect(type="reverb", params={}),
                    Effect(type="vst3", params={"path": str(fx)}),
                ],
            )
        ],
    )
    project = _Project(score, tmp_path)
    fake = _FakeClient()
    transport = LiveTransport(EventBus())
    _bind(transport, project, fake, tmp_path / "manifest.json")

    normalized = transport._normalize_editor_windows(
        [{"target": "effect", "track": 0, "fx_index": 1, "plugin": str(fx)}]
    )

    window = normalized[0]
    assert window["track"] == 0
    assert window["score_track"] == 0
    assert window["fx_index"] == 1
    assert window["host_fx_index"] == 1
    assert window["owner_uid"] == transport._manifest_tracks[0]["uid"]
    assert window["slot_uid"] == transport._manifest_tracks[0]["effects"][1]["uid"]
    assert window["instance_generation"] == 1
    assert window["window_uid"].endswith("|1")


def test_frontend_consumes_live_sync_and_reasoned_closures():
    root = Path(__file__).resolve().parents[2] / "tsov" / "web" / "static" / "js"
    warnings = (root / "warnings.js").read_text(encoding="utf-8")
    state = (root / "state.js").read_text(encoding="utf-8")
    main = (root / "main.js").read_text(encoding="utf-8")

    events = (root / "events.js").read_text(encoding="utf-8")

    assert "if (w.window_uid) return String(w.window_uid);" in warnings
    assert "recentCloseReason" in warnings
    assert "reason && reason !== 'user'" in warnings
    assert "liveSync:" in state
    assert "setLiveSync" in main
    assert "announceLiveSync" in main
    assert "'live_sync'" in events


def test_ensure_client_refreshes_graph_rev_and_retries_once(monkeypatch):
    project = _Project(Score(title="p"), Path("."))
    client = _GraphRevisionConflictClient()
    transport = LiveTransport(EventBus())
    previous_tracks = [
        {
            "uid": "trk-a",
            "type": "sf2",
            "soundfont": "x",
            "program": 0,
            "effects": [],
        }
    ]
    _bind_in_memory(
        transport,
        project,
        client,
        previous_tracks,
        monkeypatch,
    )
    client.state_tracks = [{"uid": "trk-a"}]

    assert transport._ensure_client(project) is client
    assert client.state_calls == 1
    assert len(client.graph_patch_calls) == 2
    assert client.graph_patch_calls[0][1]["base_graph_rev"] == 3
    assert client.graph_patch_calls[1][1]["base_graph_rev"] == 4
    assert client.graph_patch_calls[0][1]["transaction_id"] == (
        client.graph_patch_calls[1][1]["transaction_id"]
    )


def test_ensure_client_does_not_retry_when_track_uids_mismatch(monkeypatch):
    project = _Project(Score(title="p"), Path("."))
    client = _GraphRevisionConflictClient(
        state_tracks=[{"uid": "different-track"}]
    )
    transport = LiveTransport(EventBus())
    previous_tracks = [
        {
            "uid": "trk-a",
            "type": "sf2",
            "soundfont": "x",
            "program": 0,
            "effects": [],
        }
    ]
    _bind_in_memory(
        transport,
        project,
        client,
        previous_tracks,
        monkeypatch,
    )

    with pytest.raises(LiveSyncError, match="track uid mismatch"):
        transport._ensure_client(project)

    assert client.state_calls == 1
    assert len(client.graph_patch_calls) == 1
    assert transport._client is client
    assert transport.live_sync_status("p")["state"] == "degraded"


def test_prewarm_existing_client_returns_error_when_sync_fails(monkeypatch):
    project = _Project(Score(title="p"), Path("."))
    client = _FakeClient()
    transport = LiveTransport(EventBus())
    transport._client = client
    transport._project = project
    transport._project_name = project.name

    def fail_sync(_project):
        raise LiveSyncError("sync failed")

    monkeypatch.setattr(transport, "_ensure_latest_live_sync", fail_sync)

    result = transport.prewarm(project)

    assert result == {"ok": False, "error": "LiveSyncError: sync failed"}
