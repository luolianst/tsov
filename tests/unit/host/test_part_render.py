"""P167 dry instrument planning, without spawning any plugin."""
from dataclasses import replace

import pytest

from tsov.core.notes import Note
from tsov.core.score import Instrument, Part, Score, Track
from tsov.host.part_render import plan_segments


def piano():
    parts = [
        Part(str(i), i * 30, 30, [Note(t, t + 1, 60, 261.63) for t in (2, 12, 27)])
        for i in range(3)
    ]
    return Track(instrument=Instrument(program="vst3:piano"), parts=parts)


def plan(track, *, revision="preset1", sr=44100):
    return plan_segments(Score(tracks=[track]), 0, sample_rate=sr, block_size=512,
                         source_revision=revision)


def keys(track, **kwargs):
    return [s.key for s in plan(track, **kwargs).segments]


def test_part_intervals_keep_release_and_preroll():
    t = piano()
    before = t.to_dict()
    a, b, c = plan(t).segments
    assert a.start == a.render_from == 0
    assert a.stop == b.start == 30 * 44100
    assert b.stop == c.start == 60 * 44100
    assert c.stop == 89 * 44100
    assert b.render_from == 25 * 44100
    assert t.to_dict() == before


def test_single_part_auto_and_chord_crossing():
    t = piano()
    t.parts = [Part("all", 0, 90, t.notes)]
    t.notes.extend(Note(31, 32.4, pitch, 440) for pitch in (60, 64, 67, 72))
    # A second chord crosses the nominal preroll boundary.
    t.notes.append(Note(26, 28, 55, 196))
    # Another note holds until 33 s, so neither side has a safe cut within 1 s.
    assert [s.start for s in plan(t).segments] == [0, 64 * 44100]
    next(n for n in t.notes if n.start == 32).end = 32.4
    a, b, c = plan(t).segments
    assert 32.4 * 44100 < a.stop == b.start <= 33 * 44100
    assert b.render_from <= 26 * 44100
    assert b.stop == c.start == 64 * 44100
    for s in (a, b, c):
        for frame in (s.start, s.render_from):
            assert not any(round(n.start * 44100) < frame < round(n.end * 44100) for n in t.notes)


def test_dry_keys_depend_on_preroll_and_source_but_not_faders():
    t = piano()
    a, b, c = keys(t)
    t.notes[0].velocity = 0.2
    x, y, z = keys(t)
    assert x != a and (y, z) == (b, c)
    t.notes[2].velocity = 0.3
    u, v, w = keys(t)
    assert u != x and v != y and w == z
    t.pan = 0.4
    t.instrument.volume = 0.3
    t.automation = {"volume": [[1, 0.6]]}
    assert keys(t) == [u, v, w]
    original = set(keys(t))
    assert original.isdisjoint(keys(t, revision="preset2"))
    assert original.isdisjoint(keys(t, sr=48000))
    t.instrument.params["attack"] = 0.4
    assert original.isdisjoint(keys(t))


@pytest.mark.parametrize("control", ["cc64", "cc1", "cc11", "bend", "unknown"])
def test_unhandled_controller_requires_continuous_render(control):
    result = plan(replace(piano(), automation={control: [[0, 1]]}))
    assert not result.segments and result.fallback == "performance_events"


def test_no_safe_boundary_or_unverified_source():
    t = piano()
    assert plan(t, revision="").fallback == "unverified_source"
    t.notes.append(Note(0, 89, 60, 261))
    assert plan(t).fallback == "no_safe_cut"
    assert plan(replace(t, kind="audio")).fallback == "unsupported_source"


def test_dense_preroll_and_long_silence_do_not_create_empty_jobs():
    t = piano()
    t.notes.append(Note(15, 29, 55, 196))
    assert [s.start for s in plan(t).segments] == [0, 60 * 44100]
    t = piano()
    t.notes = [t.notes[0], t.notes[-1]]
    assert [s.start for s in plan(t).segments] == [0, 30 * 44100]


def test_empty_and_subframe_notes_do_not_schedule():
    t = piano()
    t.notes = []
    assert plan(t).fallback == "invalid_events"
    t.notes.append(Note(1, 1.000001, 60, 261))
    assert plan(t).fallback == "invalid_events"


def test_no_negative_track_alias_or_invalid_format():
    score = Score(tracks=[piano()])
    with pytest.raises(IndexError):
        plan_segments(score, -1, sample_rate=44100, block_size=512, source_revision="state")
    with pytest.raises(ValueError):
        plan(piano(), sr=0)


def test_auto_cut_moves_earlier_to_find_a_clean_preroll():
    # At 32s, the last usable rest before 27s ends at 17s. A slightly
    # earlier pair of rests works without increasing the maximum preroll.
    t = piano()
    t.parts = None
    t.notes = [Note(a, b, 60, 261) for a, b in
               [(1, 16), (17, 28.4), (28.6, 31), (33, 48)]]
    a, b = plan(t).segments
    assert 28.4 < a.stop / 44100 < 28.6
    assert 16 < b.render_from / 44100 < 17
    assert b.start - b.render_from <= 12 * 44100
