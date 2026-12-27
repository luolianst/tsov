"""P156: a failed sampler load must not poison future whole-song exports."""
import numpy as np
from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host.cache import StemStore
from tsov.host.diagnostics import scan_silent_instruments
from tsov.host.mix import render_buses
from tsov.host.session import HostSession, HostTrack


class Sampler:
    def __init__(self, level):
        self.level = level
        self.calls = 0

    def render(self, notes, samplerate, n_frames):
        self.calls += 1
        return np.full(n_frames, self.level, dtype=np.float32)


def pair():
    tracks = [Track(name=name, notes=[Note(0,.2,60,261.63)],
                    instrument=Instrument(program="vst3:Kontakt 8.vst3",
                                          preset={"kind":"state", "path":name+".state"}))
              for name in ("piano","xiao")]
    return HostSession(Score(tracks=tracks),
                       [HostTrack(tr, Sampler(level)) for tr, level in zip(tracks, (.25, .125))])


def test_existing_silent_stem_must_recover_without_touching_piano(tmp_path):
    session = pair()
    cache = StemStore(tmp_path)
    for tr, level in zip(session.tracks, (.25,0)):
        cache.save(cache.key_for(tr.track,44100),np.full((52920,2),level,np.float32),44100)
    stats = {}
    render_buses(session,cache=cache,stats=stats)
    assert stats["stem_peaks"][1] == .125
    assert [tr.source.calls for tr in session.tracks] == [0,1]


def test_cold_silence_is_reported_and_never_reused(tmp_path):
    session = pair()
    cache = StemStore(tmp_path)
    session.tracks[1].source.level = 0
    stats = {}
    render_buses(session,cache=cache,stats=stats)
    assert [w["track"] for w in scan_silent_instruments(session.score,stats["stem_peaks"])] == [1]
    session.tracks[1].source.level = .125
    stats = {}
    render_buses(session,cache=cache,stats=stats)
    assert stats["stem_peaks"] == {0:.25, 1:.125}
    assert session.tracks[0].source.calls == 1


def test_first_silent_streaming_render_retries_once_in_isolation(tmp_path, monkeypatch):
    from tsov.host import vst_worker as vw
    from pathlib import Path
    session = pair()
    cache = StemStore(tmp_path)
    plugin = str(Path("Kontakt 8.vst3").resolve())
    owner = vw.VstWorker()
    owner._editor_epochs[plugin] = 1
    monkeypatch.setattr(vw, "_GLOBAL", owner)
    monkeypatch.delenv("TSOV_VST_INPROC", raising=False)
    workers = []
    def first_silent(notes, samplerate, n_frames):
        workers.append(vw.current_vst_worker())
        return np.full(n_frames, 0 if len(workers)==1 else .125, dtype=np.float32)
    session.tracks[1].source.render = first_silent
    stats = {}
    render_buses(session,cache=cache,stats=stats)
    assert len(workers) == 2 and workers[1] is not None and workers[1] is not workers[0]
    assert stats["stem_peaks"][1] == .125
    assert stats["sampler_retries"] == [1]
    assert cache.load(cache.key_for(session.tracks[1].track,44100)).max() == .125
