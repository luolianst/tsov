"""Windowed preview must be a slice of the original full mix."""
import copy
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from tsov.core.notes import Note
from tsov.core.score import Score, Track, Effect, Instrument
from tsov.host.cache import StemStore
from tsov.host.mix import render_buses
from tsov.host.preview_mix import cached_windows
from tsov.host.engine import HostEngine
from tsov.host.session import HostSession
from tsov.host.project import Project
from tsov.webapp.audition import audition
from tsov.webapp import audition_history as history


def _seed(root):
    score = Score(tracks=[Track(name=str(i), notes=[Note(0, 9, 60 + i, 260.0)]) for i in range(2)])
    score.tracks[0].automation = {"pan": [[0, -1], [8, 1]]}
    session = HostSession.from_score(score, samplerate=8000, soundfont="unused.sf2")
    store = StemStore(root)
    for i, tr in enumerate(score.tracks):
        stereo = np.random.default_rng(i).uniform(-.15, .15, (80000, 2)).astype("float32")
        store.save(store.key_for(tr, 8000), stereo, 8000)
    return session, store


@pytest.mark.parametrize("solo", [False, True])
def test_preview_uses_absolute_pan_and_matches_full_mix(tmp_path, solo):
    session, cache = _seed(tmp_path)
    session.score.tracks[0].solo = solo
    expected = render_buses(session, stereo=True, cache=cache)
    cuts = cached_windows(session, cache, [[1.5, 2.5], [7, 8]])
    assert np.array_equal(cuts[0], expected[12000:20000])
    assert np.array_equal(cuts[1], expected[56000:64000])


def test_peak_outside_selection_and_replaced_stem_require_full_mix(tmp_path):
    session, cache = _seed(tmp_path)
    windows = [[1, 2]]
    assert cached_windows(session, cache, windows) is not None
    key = cache.key_for(session.score.tracks[0], 8000)
    loud = np.zeros((80000, 2), dtype=np.float32)
    loud[-1] = 10
    cache.save(key, loud, 8000)
    assert cached_windows(session, cache, windows) is None
    cache.path_for(key).write_bytes(b"broken")
    assert cached_windows(session, cache, windows) is None
    cache.path_for(key).unlink()
    assert cached_windows(session, cache, windows) is None


def test_preview_routing_and_effect_tails_use_original_renderer(tmp_path):
    session, cache = _seed(tmp_path)
    tr = session.score.tracks[0]
    for field, value in [("freeze", {"asset_id": "unknown"}), ("bus", "aux"),
                         ("sends", {"aux": .4}), ("automation", {"volume": [[0, 2]]})]:
        old = getattr(tr, field)
        setattr(tr, field, value)
        assert cached_windows(session, cache, [[1, 2]]) is None
        setattr(tr, field, old)
    session.score.master.effects = [Effect(type="reverb")]
    assert cached_windows(session, cache, [[1, 2]]) is None


@pytest.mark.parametrize(
    ("cached_peer", "loud_cold", "expected_prime", "expected_full"),
    [(True, False, 1, 0), (True, True, 1, 1), (False, False, 2, 0)],
)
def test_audition_cold_stems_and_peak_fallback(
    tmp_path, monkeypatch, cached_peer, loud_cold, expected_prime, expected_full,
):
    from tsov.host import mix as mix_mod

    sr = 8000
    score = Score(tempo=120, tracks=[
        Track(name="changed", notes=[Note(0, 9, 60, 261.63)]),
        Track(name="steady", notes=[Note(0, 9, 64, 329.63)]),
    ])
    project = Project.create("preview", score, parent=tmp_path)
    old_stem = np.full((10 * sr, 2), .02, dtype=np.float32)
    steady_stem = np.full((10 * sr, 2), .03, dtype=np.float32)
    cache = StemStore(project.root)
    if cached_peer:
        cache.save(cache.key_for(score.tracks[0], sr), old_stem, sr)
        cache.save(cache.key_for(score.tracks[1], sr), steady_stem, sr)

    edit = copy.deepcopy(project.score)
    edit.tracks[0].notes[0].velocity = .41
    assert project.apply_score(edit)["ok"]

    render_calls = []

    def render_source(host_track, _samplerate, frames):
        render_calls.append(host_track.track.name)
        value = .02 if host_track.track.name == "changed" else .03
        return np.full((frames, 2), value, dtype=np.float32)

    monkeypatch.setattr(mix_mod, "render_track_source", render_source)
    prime_calls = []

    def prime(ht, samplerate, frames, stem_cache, **_kwargs):
        prime_calls.append(ht.track.name)
        value = 1.5 if loud_cold else .02
        stem = np.full((frames, 2), value, dtype=np.float32)
        stem_cache.save(stem_cache.key_for(ht.track, samplerate), stem, samplerate)
        return stem

    monkeypatch.setattr(mix_mod, "render_cold_stem", prime)
    engine = HostEngine()
    engine.samplerate = sr
    engine.load = lambda current, base_dir=None: HostSession.from_score(
        current, soundfont="unused.sf2", samplerate=sr, base_dir=base_dir,
    )
    full_calls = []

    def full_render(session, *, stereo=True, cache=None, **kwargs):
        full_calls.append(True)
        return render_buses(session, samplerate=sr, stereo=stereo, cache=cache, **kwargs)

    engine.render = full_render
    result = audition(project, engine, {"ranges": [[2, 2.25]]})

    expected_names = {
        0: [],
        1: ["changed"],
        2: ["changed", "steady"],
    }[expected_prime]
    assert prime_calls == expected_names
    assert len(full_calls) == expected_full
    assert render_calls == []  # Cold stems were produced only by the per-track hook.
    audio, actual_sr = sf.read(result["clips"][0]["file"], dtype="float32", always_2d=True)
    assert actual_sr == sr
    expected_session = HostSession.from_score(
        copy.deepcopy(project.score), soundfont="unused.sf2", samplerate=sr, base_dir=project.root,
    )
    try:
        full = render_buses(expected_session, samplerate=sr, stereo=True, cache=StemStore(project.root))
    finally:
        expected_session.close()
    start = round(result["clips"][0]["start"] * sr)
    end = round(result["clips"][0]["end"] * sr)
    # Audition WAVs are PCM16. Compare both sides after identical quantization.
    reference = tmp_path / "reference.wav"
    sf.write(reference, full[start:end], sr, subtype="PCM_16")
    assert np.array_equal(audio, sf.read(reference, dtype="float32", always_2d=True)[0])
    assert result["clips"][0]["duration"] == (end - start) / sr


def test_missing_cached_tracks_skips_state_backed_silence_recovery(tmp_path, monkeypatch):
    from tsov.host import preview_mix

    session, cache = _seed(tmp_path)
    cache.path_for(cache.key_for(session.score.tracks[0], session.samplerate)).unlink()
    monkeypatch.setattr(preview_mix, "_silent_sampler", lambda track, _buf: track.name == "0")
    assert cached_windows(session, cache, [[1.5, 2.5]], render_missing=True) is None


def test_multi_cold_plugins_keep_normal_parallel_fallback(tmp_path):
    score = Score(tracks=[
        Track(name="one", instrument=Instrument(program="vst3:plugin-one.vst3"),
              notes=[Note(0, 9, 60, 261.63)]),
        Track(name="two", instrument=Instrument(program="sfz:kit.sfz"),
              notes=[Note(0, 9, 64, 329.63)]),
    ])
    session = HostSession.from_score(score, samplerate=8000, soundfont="unused.sf2")
    cache = StemStore(tmp_path)
    windows = [[1, 2]]
    assert cached_windows(session, cache, windows, render_missing=True) is None


def test_multi_cold_sampler_stems_are_consumed_one_at_a_time(tmp_path, monkeypatch):
    import gc
    import weakref
    from tsov.host import mix as mix_mod

    session, cache = _seed(tmp_path)
    for track in session.score.tracks:
        cache.path_for(cache.key_for(track, session.samplerate)).unlink()
    refs = []
    calls = []

    def render(ht, samplerate, frames, store, **_kwargs):
        if refs:
            gc.collect()
            assert refs[-1]() is None
        stem = np.full((frames, 2), .02 + len(calls) * .01, dtype=np.float32)
        calls.append(ht.track.name)
        store.save(store.key_for(ht.track, samplerate), stem, samplerate)
        refs.append(weakref.ref(stem))
        return stem

    monkeypatch.setattr(mix_mod, "render_cold_stem", render)
    windows = [[1.5, 2.5], [7, 8]]
    chunks = cached_windows(session, cache, windows, render_missing=True)
    assert calls == ["0", "1"]
    assert [len(chunk) for chunk in chunks] == [8000, 8000]


def test_identical_cold_tracks_reuse_stem_but_mix_both_pans(tmp_path, monkeypatch):
    from tsov.host import mix
    score = Score(tracks=[Track(name=name, pan=pan, notes=[Note(0, 9, 60, 261.63)])
                          for name, pan in [("l", -1), ("r", 1)]])
    session = HostSession.from_score(score, samplerate=8000, soundfont="unused.sf2")
    cache = StemStore(tmp_path)
    calls = []

    def render(ht, sr, frames):
        calls.append(ht.track.name)
        return np.full((frames, 2), .125, dtype=np.float32)

    monkeypatch.setattr(mix, "render_track_source", render)
    chunks = cached_windows(session, cache, [[1, 2]], render_missing=True)
    assert calls == ["l"]
    assert np.array_equal(chunks[0], render_buses(session, stereo=True, cache=cache)[8000:16000])
    assert np.all(chunks[0] > 0)


def test_encode_many_uses_one_process_and_falls_back_together(tmp_path, monkeypatch):
    project = SimpleNamespace(root=tmp_path, name="test")
    sources = [tmp_path / f"{i}.wav" for i in range(2)]
    for i, path in enumerate(sources):
        path.write_bytes(bytes([i]))
    calls = []
    def fail(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(history.shutil, "which", lambda _: "ffmpeg")
    monkeypatch.setattr(history.subprocess, "run", fail)
    files = history._store_audio(project, sources)
    assert len(calls) == 1 and calls[0].count("-map") == 2
    assert [k for k in calls[0] if k.endswith(":a:0")] == ["0:a:0", "1:a:0"]
    for i, (name, mime, encoded) in enumerate(files):
        assert not encoded and mime == "audio/wav"
        assert (history._audio_dir(project) / name).read_bytes() == bytes([i])


def test_failed_history_publish_leaves_no_files(tmp_path, monkeypatch):
    project = SimpleNamespace(root=tmp_path, name="test")
    path = tmp_path / "raw.wav"
    path.write_bytes(b"test")
    monkeypatch.setattr(history.shutil, "which", lambda _: None)
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(history, "_write", fail)
    with pytest.raises(OSError, match="disk full"):
        history.register_audition(project, source="agent", tracks=[0], files=[{"path": path}]*2)
    assert not list(history._audio_dir(project).iterdir())
