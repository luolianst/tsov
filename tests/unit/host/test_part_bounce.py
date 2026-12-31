"""B-stage checks. Each fake native process produces its own real float WAV."""
import json
import sqlite3
import threading
from concurrent.futures import CancelledError
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from tsov.core.notes import Note
from tsov.core.score import Effect, Instrument, Part, Score, Track
from tsov.host import part_bounce as pb


@pytest.fixture
def rig(tmp_path, monkeypatch):
    binary = tmp_path / "PianoPhysics.vst3"
    binary.write_bytes(b"plugin")
    state = tmp_path / "test.state"
    state.write_bytes(b"preset")
    host = tmp_path / "host.exe"
    host.write_bytes(b"host")
    parts = [Part(str(i), i * 30, 30, [Note(j, j+1, 60, 261) for j in (2, 12, 27)])
             for i in range(3)]
    inst = Instrument(program="vst3:" + binary.name, preset={"kind": "state", "path": state.name})
    score = Score(tracks=[Track(instrument=inst, parts=parts)])

    class Client:
        instances = []
        blocked = False
        fail = None
        entered = threading.Event()
        barrier = None

        def __init__(self, manifest, **kw):
            assert kw["device"] == "null" and kw["render_policy"] == "legacy"
            spec = json.loads(manifest.read_text())["tracks"][0]
            assert Path(spec["state"]) == state and spec["gain"] == 1
            self.sr = kw["sample_rate"]
            self.stopped = False
            self.abort = threading.Event()
            self.instances.append(self)

        def start(self):
            self.entered.set()
            if self.blocked:
                assert self.abort.wait(3)
                raise OSError("interrupted")
            if self.barrier is not None:
                self.barrier.wait(2)

        def load_graph(self, graph):
            self.notes = graph["tracks"][0]["notes"]

        def offline_bounce(self, path, *, duration, bit_depth, timeout):
            assert bit_depth == 32 and timeout > 0
            if self.fail == "plugin":
                raise RuntimeError("instance refused")
            samples = round(duration*self.sr)
            if self.fail == "short":
                samples -= 1
            value = {"silent": 0, "nan": np.nan}.get(self.fail, self.notes[-1]["velocity"])
            data = np.full((samples, 2), value, dtype="float32")
            sf.write(path, data, self.sr, subtype="FLOAT")

        def abort_startup(self):
            self.abort.set()

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(pb, "HostClient", Client)
    monkeypatch.setattr(pb, "_available_bytes", lambda: 4096 * pb._MIB)
    monkeypatch.setattr(pb.os, "cpu_count", lambda: 8)

    def render(**kwargs):
        return pb.bounce_parts(score, 0, project_root=tmp_path, sample_rate=1000, host=host, **kwargs)

    cache = tmp_path / pb.DIRNAME / "fast-parts-v1"
    return render, Client, score.tracks[0], cache / "dry.sqlite3"


def rows(path):
    with closing(sqlite3.connect(path)) as db:
        return dict(db.execute("SELECT key,checksum FROM dry"))


def test_independent_processes_crop_preroll_and_reuse(rig):
    render, client, t, db = rig
    client.barrier = threading.Barrier(3)
    t.notes[2].velocity = .35
    result = render(max_workers=10)
    client.barrier = None
    assert result.workers == 3 and result.rendered == (0, 1, 2)
    assert len(client.instances) == 3 and all(c.stopped for c in client.instances)
    assert result.audio.shape == (89000, 2)
    np.testing.assert_allclose(result.audio[:29990], .35)
    np.testing.assert_allclose(result.audio[29990:30000, 0], np.linspace(.35, .8, 10))
    np.testing.assert_allclose(result.audio[30000:], .8)
    assert len(rows(db)) == 3
    assert not render().rendered and len(client.instances) == 3
    t.notes[0].velocity = .6
    assert render().rendered == (0,)
    t.notes[2].velocity = .25
    changed = render()
    assert changed.rendered == (0, 1)
    assert changed.reasons == ("body", "preroll", "hit")
    t.notes[2].velocity = .35
    assert not render().rendered
    assert not t.freeze


def test_cache_damage_repairs_only_bad_row_and_checks_real_content(rig, tmp_path):
    render, _, _, path = rig
    a = render()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE dry SET pcm=zeroblob(length(pcm)) WHERE key=?", (a.segments[1].key,))
    assert render().reasons == ("hit", "damaged", "hit")
    for name in ("test.state", "PianoPhysics.vst3", "host.exe"):
        (tmp_path / name).write_bytes(b"changed")
        assert render().reasons == ("context",) * 3


def test_apply_fx_once_after_join_including_tail(rig, monkeypatch):
    render, _, t, _ = rig
    clean = render().audio
    t.instrument.effects = [Effect(type="reverb", params={"room_size": .5})]
    seen = []

    def process(data, sr, effects):
        seen.append(data.shape)
        assert not data[len(clean):].any()
        data[:] *= .5
        return data

    with monkeypatch.context() as m:
        m.setattr(pb, "apply_effect_chain", process)
        fx = render()
    assert not fx.rendered and seen == [(92000, 2)]
    np.testing.assert_array_equal(fx.audio[:len(clean)], clean * .5)
    t.instrument.effects = []
    np.testing.assert_array_equal(render().audio, clean)


@pytest.mark.parametrize("fault", ["plugin", "nan", "silent", "short"])
def test_failures_leave_earlier_assets_untouched(rig, fault):
    render, client, t, path = rig
    render()
    previous = rows(path)
    t.notes[2].velocity = .2
    client.fail = fault
    with pytest.raises(RuntimeError):
        render()
    assert rows(path) == previous
    assert all(c.stopped for c in client.instances)
    assert set(path.parent.iterdir()) == {path, path.parent / ".gitignore"}


@pytest.mark.parametrize("reason", ["cancel", "timeout", "stale"])
def test_abort_private_processes_during_startup(rig, reason):
    render, client, _, path = rig
    client.blocked = True
    kwargs = {"cancel_event": client.entered} if reason == "cancel" else {}
    if reason == "stale":
        kwargs["is_current"] = lambda: not client.entered.is_set()
    with pytest.raises(TimeoutError if reason == "timeout" else CancelledError):
        render(timeout=.5 if reason != "timeout" else .02, **kwargs)
    assert client.instances and all(c.abort.is_set() and c.stopped for c in client.instances)
    assert not rows(path) and set(path.parent.iterdir()) == {path, path.parent / ".gitignore"}


def test_transaction_rolls_back_between_inserts(rig, monkeypatch):
    render, _, _, path = rig
    changed = threading.Event()
    checksum = pb._checksum

    def stale(key, data):
        changed.set()
        return checksum(key, data)

    monkeypatch.setattr(pb, "_checksum", stale)
    with pytest.raises(CancelledError):
        render(cancel_event=changed)
    assert changed.is_set() and not rows(path)


def test_memory_and_controller_fallback_before_spawn(rig, monkeypatch):
    render, client, t, _ = rig
    t.automation = {"cc64": [[0, 1]]}
    with pytest.raises(pb.ContinuousRequired, match="performance_events"):
        render()
    t.automation.clear()
    monkeypatch.setattr(pb, "_available_bytes", lambda: 128 * pb._MIB)
    with pytest.raises(pb.ContinuousRequired, match="memory_pressure"):
        render()
    assert not client.instances


def test_preset_change_or_effect_failure_does_not_publish(rig, tmp_path, monkeypatch):
    render, _, _, path = rig

    def changed(audio, sr, effects):
        (tmp_path / "test.state").write_bytes(b"different")
        return audio

    monkeypatch.setattr(pb, "apply_effect_chain", changed)
    with pytest.raises(CancelledError, match="source changed"):
        render()
    assert not rows(path)

    def broken(*args):
        raise ValueError("effect unavailable")

    monkeypatch.setattr(pb, "apply_effect_chain", broken)
    with pytest.raises(ValueError, match="effect unavailable"):
        render()
    assert not rows(path)


def test_invalid_database_requires_continuous_render(rig):
    render, client, _, path = rig
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a database")
    with pytest.raises(pb.ContinuousRequired, match="cache_unavailable"):
        render()
    assert not client.instances


def test_memory_caps_workers_and_cache_eviction_is_bounded(rig, monkeypatch):
    render, _, t, path = rig
    monkeypatch.setattr(pb, "_available_bytes", lambda: 1000 * pb._MIB)
    monkeypatch.setattr(pb, "_CACHE_LIMIT", 800000)
    assert render(max_workers=6).workers == 1
    t.notes[0].velocity = .4
    assert render().rendered == (0,)
    assert len(rows(path)) == 3
    assert not render().rendered
