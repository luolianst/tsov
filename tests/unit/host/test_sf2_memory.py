"""P150: bound offline synth residency without changing the streaming lifetime."""
from types import SimpleNamespace

import numpy as np
import pytest

from tsov.core.notes import Note
from tsov.core.score import Score, Track
from tsov.host.instrument import SF2Source
from tsov.host.mix import render_buses
from tsov.host.session import HostSession, _LazySource


def _synth_probe(monkeypatch):
    active = set()
    settings = []
    pulls = []

    class Probe:
        def __init__(self, **kwargs):
            settings.append(kwargs)
            assert not active, "the previous offline stem still owns a synth"
            active.add(self)

        def sfload(self, path):
            return 1

        def delete(self):
            active.remove(self)

        def get_samples(self, count):
            pulls.append(count)
            return np.ones(2 * count, dtype=np.int16)

        def noop(self, *args):
            return 0

        system_reset = noteon = noteoff = program_select = noop
        set_reverb_level = set_chorus_level = noop

    monkeypatch.delenv("TSOV_SF2_POOL", raising=False)
    monkeypatch.setattr("tsov.render.fluidsynth_backend._load_fluidsynth",
                        lambda: SimpleNamespace(Synth=Probe, FLUID_FAILED=-1))
    return active, settings, pulls


def test_lazy_offline_stems_drop_synth_and_bound_pull_size(monkeypatch):
    active, settings, pulls = _synth_probe(monkeypatch)
    score = Score(tracks=[Track(name=str(i), notes=[Note(.1, 2.1, 60, 261.63)]) for i in range(20)])
    session = HostSession.from_score(score, soundfont="probe.sf2")
    try:
        out = render_buses(session, stereo=True)
        assert out.shape == (136710, 2)
        assert len(settings) == 20 and not active
        assert all(item["synth.dynamic-sample-loading"] == 1 for item in settings)
        assert all(item["channels"] >= 10 for item in settings)
        assert sum(pulls) == 20 * len(out) and max(pulls) <= 65536
        assert np.all(out > 0)
    finally:
        session.close()


def test_transient_source_released_on_render_failure(monkeypatch):
    active, _, _ = _synth_probe(monkeypatch)
    lazy = _LazySource(lambda: SF2Source("probe.sf2"))
    with pytest.raises(RuntimeError, match="interrupted"):
        with lazy.offline_source():
            assert len(active) == 1
            raise RuntimeError("interrupted")
    assert not active and lazy._src is None
    lazy.close()


def test_streaming_and_non_sf2_sources_stay_owned_until_close(monkeypatch):
    active, _, _ = _synth_probe(monkeypatch)
    lazy = _LazySource(lambda: SF2Source("probe.sf2", program="drums"))
    lazy.note_on(42, 72)
    with lazy.offline_source() as src:
        assert src is lazy._src
    assert active and lazy._src is src
    lazy.note_off(42)
    lazy.close()
    assert not active

    closed = []
    other = _LazySource(lambda: SimpleNamespace(close=lambda: closed.append(True)))
    with other.offline_source() as first:
        pass
    with other.offline_source() as second:
        assert first is second
    assert not closed
    other.close()
    assert closed == [True]
