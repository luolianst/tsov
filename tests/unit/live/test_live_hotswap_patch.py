from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tsov.core.notes import Note
from tsov.core.score import Bus, Effect, Instrument, Score, Track
from tsov.host.host_client import HostClient, HostError
from tsov.webapp.live_transport import (
    LiveRequestSuperseded,
    LiveSyncError,
    LiveTransport,
)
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


@pytest.mark.parametrize("failure", [TimeoutError(), HostError("message thread timeout")])
def test_timed_out_patch_marks_graph_uncertain(failure):
    client = HostClient("manifest.json")

    def timeout(*args):
        raise failure

    client.request = timeout
    with pytest.raises(type(failure)):
        client.graph_patch([], transaction_id="tx-timeout")
    assert client.graph_uncertain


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


@pytest.mark.parametrize("before,after,replace", [
    ("0123456789abcdeij", "0123456789abcdefij", "ci"),
    ("abc", "bc", "b"),
    ("abc", "dab", "b"),
    ("ab", "cba", ""),
    ("abcd", "dcxa", "ca"),
])
def test_staging_track_order(before, after, replace):
    transport = LiveTransport(EventBus())
    def specs(order, changed=""):
        return [dict(uid=u, name="same", type="audio", generation=1 + (u in changed))
                for u in order]

    def check(old, new):
        staging = list(old)
        for op in transport._compile_graph_patch(old, new):
            if "expected_index" in op:
                assert staging[op["expected_index"]]["uid"] == op["track_uid"]
            if op["op"] == "remove_track":
                staging.pop(op["expected_index"])
            elif op["op"] == "add_track":
                staging.insert(op["at"], op["spec"])
            elif op["op"] == "replace_track_source":
                staging[op["expected_index"]] = op["source"]
            else:
                assert op["op"] == "move_tracks"
                staging = [staging[i] for i in op["order"]]
        assert staging == new

    check(specs(before), specs(after, replace))
    check(specs(after, replace), specs(before))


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


@pytest.mark.parametrize("outcome", ["late", "queued", "wrong_order", "stale", "unreadable", "newer"])
def test_graph_patch_timeout_checks_receipt_before_reuse(tmp_path, monkeypatch, outcome):
    plugin = _plugin(tmp_path, "Inst.vst3")
    score = Score(title="p", tracks=[_track("lead", plugin, effects=[])])
    project = _Project(score, tmp_path)
    fake = _FakeClient(patch_error=HostError("-32603: message thread timeout"))
    transport = LiveTransport(EventBus())
    _bind(transport, project, fake, tmp_path / "manifest.json")
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_prune_assets", lambda _project, _tracks: 0)
    project._live_bridge = SimpleNamespace(client=fake, sync=lambda score: None)
    uid = transport._manifest_tracks[0]["uid"]
    def state():
        if outcome == "unreadable":
            raise HostError("disconnected")
        tx = fake.graph_patch_calls[-1][1]["transaction_id"]
        return dict(last_patch_id="older" if outcome == "stale" else tx,
                    graph_rev=5 if outcome == "newer" else 4,
                    last_patch_rev=-1 if outcome == "queued" else 4,
                    tracks=[{"uid": "other" if outcome == "wrong_order" else uid}])
    fake.state = state
    score.tracks[0].instrument.effects.append(Effect(type="reverb", params={}))
    if outcome == "late":
        assert transport._ensure_client(project) is fake
        assert not fake.graph_uncertain
        assert transport._ensure_client(project) is fake
    else:
        with pytest.raises(LiveSyncError, match="message thread timeout"):
            transport._ensure_client(project)
        assert fake.graph_uncertain
        assert transport.live_sync_status(project.name)["state"] == "degraded"
        def fail_rebuild(*args, **kwargs):
            raise HostError("candidate failed")
        monkeypatch.setattr(transport, "_start_sidecar", fail_rebuild)
        with pytest.raises(LiveSyncError, match="candidate failed"):
            transport._ensure_client(project)
        assert transport._client is fake and fake.stopped == 0
    assert len(fake.graph_patch_calls) == 1


def test_committed_patch_with_failed_hot_update_cannot_be_replayed(tmp_path, monkeypatch):
    score = Score(title="p", tracks=[_track("lead", _plugin(tmp_path, "Inst.vst3"), effects=[])])
    project = _Project(score, tmp_path)
    client = _FakeClient()
    transport = LiveTransport(EventBus())
    _bind(transport, project, client, tmp_path / "manifest.json")
    monkeypatch.setattr(transport, "_validate_live_sources", lambda project: None)
    score.tracks[0].instrument.effects.append(Effect(type="reverb", params={}))

    def fail(*args, **kwargs):
        raise HostError("late update failed")

    monkeypatch.setattr(transport, "_apply_manifest_hot_updates", fail)
    monkeypatch.setattr(transport, "_start_sidecar", fail)
    with pytest.raises(LiveSyncError, match="hot-update failed"):
        transport._ensure_client(project)
    assert client.graph_uncertain
    with pytest.raises(LiveSyncError, match="staged rebuild failed"):
        transport._ensure_client(project)
    assert len(client.graph_patch_calls) == 1
    assert client.stopped == 0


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
    root = Path(__file__).resolve().parents[3] / "tsov" / "web" / "static" / "js"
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


def test_live_operation_status_is_pollable_without_host_state_rpc(tmp_path, monkeypatch):
    project = _Project(Score(title="p"), tmp_path)
    fake = _FakeClient()
    state_calls: list[bool] = []
    fake.state = lambda: state_calls.append(True) or {"playing": False}
    transport = LiveTransport(EventBus())
    transport._client = fake
    transport._project = project
    transport._project_name = project.name
    transport._active_project = project
    monkeypatch.setattr(transport, "_schedule_release", lambda: None)
    monkeypatch.setattr(transport, "_schedule_idle_shutdown", lambda *_args: None)

    request_id = transport._begin_live_operation("p", "play")
    transport._operation_local.request_id = request_id
    snapshot = transport.status(project)

    assert snapshot["loading"] is True
    assert snapshot["plugin_load"]["state"] == "loading"
    assert snapshot["plugin_load"]["action"] == "play"
    assert state_calls == []

    assert transport.stop("p")["cancelled_loading"] is True
    with pytest.raises(LiveRequestSuperseded, match="实时宿主请求已被更新操作取代"):
        transport._assert_live_request_current()
    assert transport.status(project)["plugin_load"]["state"] == "cancelled"


def test_latest_play_request_wins_after_shared_cold_load(tmp_path, monkeypatch):
    project = _Project(Score(title="p"), tmp_path)
    transport = LiveTransport(EventBus())
    client = _FakeClient()
    client.info["sampleRate"] = 44100.0
    client.set_metronome = lambda *_args, **_kwargs: {"ok": True}
    transport_calls: list[tuple[str, dict]] = []
    client.transport = lambda action, **kwargs: transport_calls.append(
        (str(action), dict(kwargs))
    ) or {"ok": True}
    entered_load = threading.Event()
    release_load = threading.Event()
    second_begun = threading.Event()
    call_lock = threading.Lock()
    ensure_calls = 0
    begin_calls = 0

    monkeypatch.setattr(transport, "_ensure_latest_live_sync", lambda _project: None)
    monkeypatch.setattr(transport, "_acquire_device", lambda _client: None)
    monkeypatch.setattr(transport, "_sync_bridge", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(transport, "_stream_playhead", lambda *_args: None)

    def slow_ensure(_project):
        nonlocal ensure_calls
        with call_lock:
            ensure_calls += 1
            is_first = ensure_calls == 1
        if is_first:
            entered_load.set()
            assert release_load.wait(3.0)
        return client

    original_begin = transport._begin_live_operation

    def observe_begin(project_name, action):
        nonlocal begin_calls
        request_id = original_begin(project_name, action)
        if action == "play":
            begin_calls += 1
            if begin_calls == 2:
                second_begun.set()
        return request_id

    monkeypatch.setattr(transport, "_ensure_client", slow_ensure)
    monkeypatch.setattr(transport, "_begin_live_operation", observe_begin)
    first_result: list[dict] = []
    second_result: list[dict] = []
    first = threading.Thread(
        target=lambda: first_result.append(transport.play(project, start=1.0)),
        daemon=True,
    )
    second = threading.Thread(
        target=lambda: second_result.append(transport.play(project, start=2.0)),
        daemon=True,
    )
    first.start()
    assert entered_load.wait(2.0)
    second.start()
    assert second_begun.wait(2.0)
    release_load.set()
    first.join(timeout=4.0)
    second.join(timeout=4.0)

    assert not first.is_alive()
    assert not second.is_alive()
    assert first_result[0]["superseded"] is True
    assert second_result[0]["mode"] == "live"
    assert [action for action, _params in transport_calls].count("play") == 1
    seek_positions = [
        params.get("position")
        for action, params in transport_calls
        if action == "seek"
    ]
    assert seek_positions == [88200]


def test_stop_is_serialized_after_an_inflight_play_sequence(tmp_path, monkeypatch):
    project = _Project(Score(title="p"), tmp_path)
    transport = LiveTransport(EventBus())
    client = _FakeClient()
    transport._client = client
    transport._project_name = project.name
    client.set_metronome = lambda *_args, **_kwargs: {"ok": True}
    entered_loop = threading.Event()
    release_loop = threading.Event()
    stop_cancelled = threading.Event()
    actions: list[str] = []

    def transport_call(action, **_kwargs):
        actions.append(str(action))
        if action == "loop":
            entered_loop.set()
            assert release_loop.wait(3.0)
        return {"ok": True}

    client.transport = transport_call
    monkeypatch.setattr(transport, "_ensure_latest_live_sync", lambda _project: None)
    monkeypatch.setattr(transport, "_ensure_client", lambda _project: client)
    monkeypatch.setattr(transport, "_acquire_device", lambda _client: None)
    monkeypatch.setattr(transport, "_sync_bridge", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(transport, "_stream_playhead", lambda *_args: None)
    monkeypatch.setattr(transport, "_schedule_release", lambda: None)
    monkeypatch.setattr(transport, "_schedule_idle_shutdown", lambda *_args: None)
    original_cancel = transport._cancel_live_operation_with_id

    def observe_cancel(project_name=""):
        result = original_cancel(project_name)
        stop_cancelled.set()
        return result

    monkeypatch.setattr(transport, "_cancel_live_operation_with_id", observe_cancel)

    play_result: list[dict] = []
    play_thread = threading.Thread(
        target=lambda: play_result.append(transport.play(project, start=1.0)),
        daemon=True,
    )
    play_thread.start()
    assert entered_loop.wait(2.0)

    stop_result: list[dict] = []
    stop_thread = threading.Thread(
        target=lambda: stop_result.append(transport.stop("p")),
        daemon=True,
    )
    stop_thread.start()
    assert stop_cancelled.wait(2.0)
    release_loop.set()
    play_thread.join(timeout=4.0)
    stop_thread.join(timeout=4.0)

    assert not play_thread.is_alive()
    assert not stop_thread.is_alive()
    assert stop_result[0]["ok"] is True
    assert actions[-1] == "stop"
    assert "play" not in actions
    assert play_result[0]["superseded"]


def test_client_commit_and_stop_cancellation_have_one_atomic_order(tmp_path, monkeypatch):
    project = _Project(Score(title="p"), tmp_path)
    transport = LiveTransport(EventBus())
    client = _FakeClient()
    request_id = transport._begin_live_operation("p", "load")
    commit_entered = threading.Event()
    release_commit = threading.Event()
    cancel_started = threading.Event()
    commit_result: list[bool] = []
    cancel_result: list[bool] = []

    def delayed_commit(*_args, **_kwargs):
        commit_entered.set()
        assert release_commit.wait(3.0)

    monkeypatch.setattr(transport, "_commit_client", delayed_commit)

    def commit():
        transport._operation_local.request_id = request_id
        commit_result.append(
            transport._commit_client_if_current(
                project,
                client,
                tmp_path / "manifest.json",
                "Windows Audio",
                [],
                [],
                [],
                [],
            )
        )

    def cancel():
        cancel_started.set()
        cancel_result.append(transport._cancel_live_operation("p"))

    commit_thread = threading.Thread(target=commit, daemon=True)
    commit_thread.start()
    assert commit_entered.wait(2.0)
    lock_was_held = not transport._operation_lock.acquire(blocking=False)
    if not lock_was_held:
        transport._operation_lock.release()
    assert lock_was_held
    cancel_thread = threading.Thread(target=cancel, daemon=True)
    cancel_thread.start()
    assert cancel_started.wait(2.0)
    assert not cancel_result

    release_commit.set()
    commit_thread.join(timeout=3.0)
    cancel_thread.join(timeout=3.0)

    assert not commit_thread.is_alive()
    assert not cancel_thread.is_alive()
    assert commit_result == [True]
    assert cancel_result == [True]


def test_superseded_editor_rpc_closes_its_stale_window(tmp_path, monkeypatch):
    plugin = _plugin(tmp_path, "Instrument.vst3")
    project = _Project(Score(tracks=[_track("track", plugin)]), tmp_path)
    client = _FakeClient()
    close_calls: list[tuple] = []
    client.close_editor = (
        lambda *args, **kwargs: close_calls.append((args, kwargs)) or {"ok": True}
    )
    transport = LiveTransport(EventBus())
    monkeypatch.setattr(transport, "_ensure_latest_live_sync", lambda _project: None)
    monkeypatch.setattr(transport, "_wake_dormant_track_if_needed", lambda *_args: None)
    monkeypatch.setattr(transport, "_ensure_client", lambda _project: client)
    monkeypatch.setattr(transport, "_engine_track", lambda _track_idx: 0)
    monkeypatch.setattr(
        transport,
        "_slot_identity",
        lambda *_args, **_kwargs: ("owner", "slot", 1),
    )
    monkeypatch.setattr(
        transport,
        "_editor_state_for",
        lambda *_args, **_kwargs: tmp_path / "editor.state",
    )

    def supersede_during_open(_client, _target, **_kwargs):
        transport._begin_live_operation("p", "newer_action")
        return {"ok": True, "window_uid": "opened-by-old-request"}

    monkeypatch.setattr(transport, "_open_editor_rpc", supersede_during_open)
    result = transport.open_instrument_editor(
        project.score,
        0,
        project=project,
    )

    assert result["superseded"] is True
    assert len(close_calls) == 1
    assert close_calls[0][0][0] == "track"
    assert close_calls[0][1]["window_uid"] == "opened-by-old-request"


def test_stop_timeout_shutdown_waits_in_background_for_lifecycle_lock():
    transport = LiveTransport(EventBus())
    client = _FakeClient()
    stop_entered = threading.Event()
    release_host_stop = threading.Event()
    client_stopped = threading.Event()

    def blocked_transport(action, **_kwargs):
        if action == "stop":
            stop_entered.set()
            release_host_stop.wait(2.0)
        return {"ok": True}

    client.transport = blocked_transport
    client.stop = lambda: client_stopped.set()
    transport._client = client
    transport._project_name = "p"
    transport._stop_send_timeout = 0.02

    transport._lifecycle_lock.acquire()
    try:
        result = transport.stop("p")
        assert result == {"ok": True}
        assert stop_entered.wait(1.0)
        assert client_stopped.is_set() is False
        assert transport._client is client
    finally:
        transport._lifecycle_lock.release()

    release_host_stop.set()
    assert client_stopped.wait(2.0)
    assert transport._client is None


def test_timeout_shutdown_does_not_stop_a_newer_client():
    transport = LiveTransport(EventBus())
    stale_client = _FakeClient()
    current_client = _FakeClient()
    old_request_id = transport._begin_live_operation("p", "play")
    transport._client = stale_client
    transport._begin_live_operation("p", "newer_play")
    transport._client = current_client

    shut_down = transport._shutdown_client_if_current(
        stale_client,
        old_request_id,
        send_stop=False,
    )

    assert shut_down is False
    assert stale_client.stopped == 0
    assert transport._client is current_client


@pytest.mark.parametrize("case", ["join", "cancel", "edit", "reopen", "failed"])
def test_play_during_cold_prewarm(tmp_path, monkeypatch, case):
    """A waiting play may reuse one load, without inheriting its terminal state."""
    project = _Project(Score(title="p"), tmp_path)
    target = _Project(project.score, tmp_path) if case == "reopen" else project
    live = LiveTransport(EventBus())
    entered, release, queued = threading.Event(), threading.Event(), threading.Event()
    clients, events, plays, results = [], [], [], {}
    releases = []
    monkeypatch.setenv("TSOV_LIVE_RELEASE_DELAY", "10")
    monkeypatch.setattr(live, "_validate_live_sources", lambda p: None)
    monkeypatch.setattr(live, "_manifest_for", lambda p: ([], []))
    monkeypatch.setattr(live, "_prune_assets", lambda *args: 0)
    monkeypatch.setattr(live, "_ensure_latest_live_sync", lambda p: None)
    monkeypatch.setattr(live, "_sync_bridge", lambda *args, **kw: None)
    monkeypatch.setattr(live, "_acquire_device", lambda client: None)
    monkeypatch.setattr(live, "_release_device", lambda: releases.append("released"))
    monkeypatch.setattr(live, "_schedule_idle_shutdown", lambda *args: None)
    monkeypatch.setattr(live, "_stream_playhead", lambda *args: None)

    def publish(name, kind, payload):
        if kind == "live_operation":
            events.append(payload)
            if payload["action"] == "play":
                queued.set()

    def start(p, **kwargs):
        client = _FakeClient()
        clients.append(client)
        client.set_metronome = lambda *args, **kw: None
        client.transport = lambda action, **kw: plays.append((action, kw))
        if len(clients) == 1:
            entered.set()
            assert release.wait(5)
            if case == "failed":
                raise RuntimeError("warmup failed")
        path = tmp_path / f"{len(clients)}.json"
        path.touch()
        return client, path, "Windows Audio"

    monkeypatch.setattr(live.bus, "publish", publish)
    monkeypatch.setattr(live, "_start_sidecar", start)
    warm = threading.Thread(target=lambda: results.update(warm=live.prewarm(project)))
    play = threading.Thread(target=lambda: results.update(play=live.play(target, start=2)))
    warm.start()
    assert entered.wait(3)
    play.start()
    try:
        assert queued.wait(3)
        if case == "cancel":
            assert live._cancel_live_operation("p")
        if case == "edit":
            project._rev += 1
    finally:
        release.set()
        warm.join(5)
        play.join(5)
    assert not warm.is_alive() and not play.is_alive()
    if case == "cancel":
        assert results["play"]["superseded"] and not plays
        assert len(clients) == 1 and clients[0].stopped == 1
        assert live._live_operation_snapshot()["state"] == "cancelled"
        return
    assert len(clients) == (1 if case == "join" else 2)
    assert results["play"]["mode"] == "live"
    assert live._project is target and live._client is clients[-1]
    assert [p["position"] for a, p in plays if a == "seek"] == [88200]
    assert [e["action"] for e in events if e["state"] == "ready"] == ["play"]
    if case == "join":
        assert any(e["phase"] == "waiting_for_prewarm" for e in events)
        assert releases == [] and live._release_timer is None


def test_stop_during_device_start_skips_graph_and_fallback(tmp_path, monkeypatch):
    project = _Project(Score(title="p"), tmp_path)
    live = LiveTransport(EventBus())
    calls = []

    class StartingClient(_FakeClient):
        def __init__(self, manifest, **kwargs):
            super().__init__()
            self.manifest = manifest

        def start(self):
            calls.append("start")
            live.stop(project.name)

        def load_graph(self, *args, **kwargs):
            calls.append("load")

        def stop(self):
            calls.append("stop")

    monkeypatch.setattr("tsov.webapp.live_transport.HostClient", StartingClient)
    monkeypatch.setattr(live, "_device_types", lambda: ["first", "fallback"])
    result = live._run_live_operation(project, "play", lambda: live._start_sidecar(
        project, tracks=[], buses=[], master_effects=[], selected=[],
    ))
    assert calls == ["start", "stop"]
    assert result["superseded"] and live._live_operation_snapshot()["state"] == "cancelled"


def test_late_prewarm_does_not_replace_play(tmp_path):
    project = _Project(Score(title="p"), tmp_path)
    live = LiveTransport(EventBus())
    request = live._begin_live_operation(project, "play")
    assert live.prewarm(project)["superseded"]
    current = live._live_operation_snapshot()
    assert current["action"] == "play" and current["request_id"] == request
    assert current["state"] == "loading"


@pytest.mark.parametrize("blocked_phase", ["starting_host", "loading_plugin_graph"])
@pytest.mark.parametrize("cancel_kind", ["stop", "project_switch"])
def test_cancel_cold_start_aborts_candidate_and_retry_does_not_touch_active_host(
    tmp_path, monkeypatch, blocked_phase, cancel_kind
):
    project_root = tmp_path / "project"
    project_root.mkdir()
    project = _Project(Score(title="p"), project_root)
    live = LiveTransport(EventBus())
    active = _FakeClient()
    live._client = active
    live._project = project
    live._project_name = project.name
    live._stop.set()
    monkeypatch.setattr(live, "_device_types", lambda: ["Windows Audio"])
    monkeypatch.setattr(live, "_manifest_for", lambda p: ([], []))
    monkeypatch.setattr(live, "_write_manifest_atomic", lambda path, data: Path(path).touch())
    monkeypatch.setattr(live, "_schedule_release", lambda: None)
    entered, aborted = threading.Event(), threading.Event()
    clients = []

    class Candidate(_FakeClient):
        def __init__(self, manifest, **kwargs):
            super().__init__()
            self.info["sampleRate"] = 44100.0
            self.manifest = manifest
            self.abort_count = 0
            clients.append(self)

        def start(self):
            if self is clients[0] and blocked_phase == "starting_host":
                entered.set()
                assert aborted.wait(2)

        def load_graph(self, *args, **kwargs):
            if self is clients[0] and blocked_phase == "loading_plugin_graph":
                entered.set()
                assert aborted.wait(2)

        def abort_startup(self):
            self.abort_count += 1
            aborted.set()
            return True

    monkeypatch.setattr("tsov.webapp.live_transport.HostClient", Candidate)
    result = []
    loading = threading.Thread(
        target=lambda: result.append(live._run_live_operation(
            project, "prewarm", lambda: live._start_sidecar(
                project, tracks=[], buses=[], master_effects=[], selected=[],
            ),
        )),
        daemon=True,
    )
    loading.start()
    assert entered.wait(1)
    started = time.monotonic()
    stopped = None
    replacement_id = None
    if cancel_kind == "stop":
        stopped = live.stop(project.name)
    else:
        other = _Project(Score(title="other"), tmp_path, name="other")
        replacement_id = live._begin_live_operation(other, "play")
    assert time.monotonic() - started < 1.0
    loading.join(2)
    assert not loading.is_alive()
    if cancel_kind == "stop":
        assert stopped and stopped["cancelled_loading"] is True
    else:
        status = live._live_operation_snapshot("other")
        assert status["request_id"] == replacement_id and status["state"] == "loading"
        assert live._cancel_live_operation("other")
    assert result and result[0]["superseded"] is True
    assert clients[0].abort_count == 1 and clients[0].stopped == 1
    assert active.stopped == 0

    retried = live._run_live_operation(
        project, "play", lambda: live._start_sidecar(
            project, tracks=[], buses=[], master_effects=[], selected=[],
        ),
    )
    assert retried[0] is clients[-1] and len(clients) == 2
    assert active.stopped == 0
    retried[0].stop()
    live._forget_pending_cold_client(retried[0])
    retried[1].unlink(missing_ok=True)


def test_commit_and_cancel_do_not_abort_a_published_host(tmp_path, monkeypatch):
    project = _Project(Score(title="p"), tmp_path)
    live = LiveTransport(EventBus())
    live._stop.set()
    monkeypatch.setattr(live, "_schedule_release", lambda: None)
    entered, finish_commit, stop_started = threading.Event(), threading.Event(), threading.Event()
    result, stopped = [], []

    class Candidate(_FakeClient):
        def __init__(self):
            super().__init__()
            self.abort_count = 0

        def abort_startup(self):
            self.abort_count += 1
            return True

    client = Candidate()

    def commit(*args, **kwargs):
        entered.set()
        assert finish_commit.wait(2)
        live._client = client
        live._project = project
        live._project_name = project.name

    monkeypatch.setattr(live, "_commit_client", commit)

    def load():
        def publish():
            live._register_pending_cold_client(client)
            return live._commit_client_if_current(
                project, client, tmp_path / "manifest.json", "Windows Audio",
                [], [], [], [],
            )
        result.append(live._run_live_operation(project, "prewarm", publish))

    worker = threading.Thread(target=load, daemon=True)
    worker.start()
    assert entered.wait(1)

    def stop():
        stop_started.set()
        stopped.append(live.stop(project.name))

    stopper = threading.Thread(target=stop, daemon=True)
    stopper.start()
    assert stop_started.wait(1)
    finish_commit.set()
    worker.join(2)
    stopper.join(2)
    assert not worker.is_alive() and not stopper.is_alive()
    assert result == [True]
    assert live._client is client
    assert id(client) not in live._pending_cold_clients
    assert client.abort_count == 0
    assert stopped and stopped[0]["ok"] is True


def test_failed_commit_aborts_and_forgets_only_candidate(tmp_path, monkeypatch):
    project = _Project(Score(title="p"), tmp_path)
    live = LiveTransport(EventBus())

    class Candidate(_FakeClient):
        def __init__(self):
            super().__init__()
            self.abort_count = 0

        def abort_startup(self):
            self.abort_count += 1
            return True

    client = Candidate()

    def fail_commit(*args, **kwargs):
        raise RuntimeError("commit failed")

    monkeypatch.setattr(live, "_commit_client", fail_commit)

    def publish():
        live._register_pending_cold_client(client)
        return live._commit_client_if_current(
            project, client, tmp_path / "manifest.json", "Windows Audio",
            [], [], [], [],
        )

    with pytest.raises(RuntimeError, match="commit failed"):
        live._run_live_operation(project, "prewarm", publish)
    assert id(client) not in live._pending_cold_clients
    assert client.abort_count == 1
    assert live._client is None


def test_host_client_abort_before_spawn_prevents_process_creation(monkeypatch, tmp_path):
    from tsov.host import host_client

    manifest = tmp_path / "manifest.json"
    manifest.touch()
    client = HostClient(manifest)
    spawned = []
    monkeypatch.setattr(host_client.subprocess, "Popen", lambda *a, **kw: spawned.append(True))
    assert client.abort_startup() is False
    with pytest.raises(HostError, match="startup cancelled"):
        client.start()
    assert spawned == []


def test_host_client_abort_during_ipc_ready_wait_unblocks_start(monkeypatch, tmp_path):
    from tsov.host import host_client

    manifest = tmp_path / "manifest.json"
    manifest.touch()
    finished = threading.Event()
    spawned = threading.Event()

    class FakeProcess:
        returncode = None

        class Reader:
            def readline(self):
                assert finished.wait(1)
                return ""

            def read(self):
                return ""

        stdout = Reader()

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 1
            finished.set()

        def wait(self, timeout=None):
            return self.returncode

    process = FakeProcess()

    def popen(*args, **kwargs):
        spawned.set()
        return process

    monkeypatch.setattr(host_client.subprocess, "Popen", popen)
    client = HostClient(manifest)
    errors = []

    def start():
        try:
            client.start()
        except Exception as exc:  # noqa: BLE001 -- expected IPC closure after process termination
            errors.append(exc)

    worker = threading.Thread(target=start)
    worker.start()
    assert spawned.wait(1)
    assert client.abort_startup() is True
    worker.join(1)
    assert not worker.is_alive()
    assert errors and isinstance(errors[0], HostError)
    assert process.poll() == 1


def test_switching_project_discards_stale_cold_sidecar(tmp_path, monkeypatch):
    project = _Project(Score(title="old"), tmp_path, name="old")
    transport = LiveTransport(EventBus())
    fake = _FakeClient()
    manifest = tmp_path / "stale-manifest.json"
    entered_load = threading.Event()
    release_load = threading.Event()
    committed: list[object] = []
    result: list[dict] = []
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_prune_assets", lambda *_args: 0)
    monkeypatch.setattr(
        transport,
        "_manifest_for",
        lambda _project: ([{"type": "sf2", "soundfont": "fake.sf2", "effects": []}], [0]),
    )

    def delayed_sidecar(_project, **_kwargs):
        entered_load.set()
        assert release_load.wait(3.0)
        manifest.write_text("[]", encoding="utf-8")
        return fake, manifest, "Windows Audio"

    monkeypatch.setattr(transport, "_start_sidecar", delayed_sidecar)
    monkeypatch.setattr(
        transport,
        "_commit_client",
        lambda *_args, **_kwargs: committed.append("committed"),
    )

    worker = threading.Thread(
        target=lambda: result.append(transport._ensure_client(project)),
        daemon=True,
    )
    worker.start()
    assert entered_load.wait(2.0)
    transport._begin_live_operation("new-project", "play")
    release_load.set()
    worker.join(timeout=4.0)

    assert not worker.is_alive()
    assert result[0]["superseded"] is True
    assert committed == []
    assert fake.stopped == 1
    assert not manifest.exists()


def test_failed_live_load_is_retryable_and_retry_clears_failure(tmp_path, monkeypatch):
    project = _Project(Score(title="p"), tmp_path)
    transport = LiveTransport(EventBus())
    monkeypatch.setattr(transport, "_validate_live_sources", lambda _project: None)
    monkeypatch.setattr(transport, "_prune_assets", lambda *_args: 0)
    monkeypatch.setattr(
        transport,
        "_manifest_for",
        lambda _project: ([{"type": "sf2", "soundfont": "fake.sf2", "effects": []}], [0]),
    )
    monkeypatch.setattr(
        transport,
        "_start_sidecar",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("plugin load failed")),
    )

    with pytest.raises(RuntimeError, match="plugin load failed"):
        transport._ensure_client(project)
    failed = transport.status(project)["plugin_load"]
    assert failed["state"] == "failed"
    assert failed["retryable"] is True

    client = _FakeClient()
    monkeypatch.setattr(
        transport,
        "_start_sidecar",
        lambda *_args, **_kwargs: (
            client,
            tmp_path / "retry-manifest.json",
            "Windows Audio",
        ),
    )
    monkeypatch.setattr(transport, "_commit_client", lambda *_args, **_kwargs: None)
    assert transport._ensure_client(project) is client
    retried = transport.status(project)["plugin_load"]
    assert retried["state"] == "ready"
    assert retried["error"] is None


def test_frontend_surfaces_live_plugin_loading_and_retry_state():
    root = Path(__file__).resolve().parents[3] / "tsov" / "web" / "static" / "js"
    state = (root / "state.js").read_text(encoding="utf-8")
    main = (root / "main.js").read_text(encoding="utf-8")
    playback = (root / "playback.js").read_text(encoding="utf-8")
    events = (root / "events.js").read_text(encoding="utf-8")

    assert "liveOperation" in state
    assert "status.plugin_load" in main
    assert "live_operation" in events
    assert "实时插件加载失败，可重试" in playback
    assert "r.superseded" in playback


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
