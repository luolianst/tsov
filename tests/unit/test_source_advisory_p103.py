from __future__ import annotations

import json

from tsov.agent.tools import tool_render_wav
from tsov.agent.tools_compose import tool_list_sources
from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host.diagnostics import format_warnings_text, scan_range_warnings
from tsov.sources import Source, SourceLibrary, infer_source_advisory


def test_infer_source_advisory_and_list_sources_gap_hint(tmp_path, monkeypatch):
    src_path = tmp_path / "sources.json"
    lib = SourceLibrary(path=src_path, roots=[])
    lib.sources = {
        "sfz:mixed": Source(
            id="sfz:mixed", kind="sfz", name="choir-MIXED-sustain",
            path="D:/Sound source/VPO/Vocals/choir-MIXED-sustain.sfz",
        ),
        "sfz:female": Source(
            id="sfz:female", kind="sfz", name="choir-FEMALE-sustain",
            path="D:/Sound source/VPO/Vocals/choir-FEMALE-sustain.sfz",
        ),
        "vst3:gr7": Source(
            id="vst3:gr7", kind="vst3", name="Guitar Rig 7",
            path="C:/Program Files/Common Files/VST3/Guitar Rig 7.vst3",
        ),
    }
    lib.save()
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(src_path))

    adv_mixed = infer_source_advisory(lib.get("sfz:mixed"))
    assert adv_mixed is not None and adv_mixed["register_split_midi"] == 67

    d_choir = json.loads(tool_list_sources({"query": "choir"}))
    mixed_item = next(it for it in d_choir["items"] if it["id"] == "sfz:mixed")
    assert mixed_item["advisory"]["register_split_note"] == "G4"
    assert "独唱" in d_choir.get("gap_hint", "")

    d_vocal = json.loads(tool_list_sources({"query": "solo vocal"}))
    assert "未内置独唱人声" in d_vocal.get("gap_hint", "")

    d_guitar = json.loads(tool_list_sources({"query": "electric guitar"}))
    assert "Guitar Rig 7" in d_guitar.get("gap_hint", "")


def test_bbc_cold_silent_and_agml_guitar_search_aliases(tmp_path, monkeypatch):
    src_path = tmp_path / "sources.json"
    lib = SourceLibrary(path=src_path, roots=[])
    lib.sources = {
        "vst3:bbc": Source(
            id="vst3:bbc", kind="vst3", name="BBC Symphony Orchestra (64 Bit)",
            path="C:/Program Files/Common Files/VST3/BBC Symphony Orchestra (64 Bit).vst3",
        ),
        "vst3:agml": Source(
            id="vst3:agml", kind="vst3", name="AGML",
            path="C:/Program Files/Common Files/VST3/AGML.vst3",
        ),
        "vst3:piano": Source(
            id="vst3:piano", kind="vst3", name="PianoPhysics",
            path="C:/Program Files/Common Files/VST3/PianoPhysics.vst3",
        ),
    }
    lib.save()
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(src_path))

    d_default = json.loads(tool_list_sources({"query": ""}))
    ids_default = {it["id"] for it in d_default["items"]}
    assert "vst3:bbc" not in ids_default
    assert "vst3:agml" in ids_default

    d_traps = json.loads(tool_list_sources({"query": "bbc", "include_traps": True}))
    bbc_item = next(it for it in d_traps["items"] if it["id"] == "vst3:bbc")
    assert bbc_item["trap"] == "cold_silent"

    d_agml = json.loads(tool_list_sources({"query": "guitar"}))
    assert [it["id"] for it in d_agml["items"]] == ["vst3:agml"]
    assert "gap_hint" not in d_agml

    d_eguitar = json.loads(tool_list_sources({"query": "electric guitar"}))
    assert "gap_hint" in d_eguitar

    d_piano = json.loads(tool_list_sources({"query": "FinalEncore"}))
    assert [it["id"] for it in d_piano["items"]] == ["vst3:piano"]


def test_scan_range_warnings_detects_choir_mixed_split_crossing(tmp_path, monkeypatch):
    # 1. 跨越 G4 (MIDI 67) -> 产出 register_split_crossing
    sc_cross = Score(
        title="cross",
        tempo=120.0,
        tracks=[
            Track(
                name="Lead_Vocal",
                instrument=Instrument(program="sfz:D:/VPO/Vocals/choir-MIXED-sustain.sfz"),
                notes=[
                    Note(start=0.0, end=0.5, pitch_midi=60, pitch_hz=261.63, velocity=0.8),
                    Note(start=0.5, end=1.0, pitch_midi=69, pitch_hz=440.0, velocity=0.8),
                ],
            )
        ],
    )
    warns = scan_range_warnings(sc_cross)
    assert len(warns) == 1
    w = warns[0]
    assert w["code"] == "register_split_crossing"
    assert w["split_midi"] == 67
    assert w["below_count"] == 1 and w["above_count"] == 1
    txt = format_warnings_text(warns)
    assert "register_split_crossing" in txt and "G4" in txt

    # 2. 全在 >=G4 时不误报跨界
    sc_high = Score(
        title="high",
        tempo=120.0,
        tracks=[
            Track(
                name="High_Choir",
                instrument=Instrument(program="sfz:D:/VPO/Vocals/choir-MIXED-sustain.sfz"),
                notes=[
                    Note(start=0.0, end=0.5, pitch_midi=67, pitch_hz=392.0, velocity=0.8),
                    Note(start=0.5, end=1.0, pitch_midi=72, pitch_hz=523.25, velocity=0.8),
                ],
            )
        ],
    )
    assert scan_range_warnings(sc_high) == []

    # 3. tool_render_wav 附带声部切换提示
    import numpy as np
    import tsov.host as host_mod

    sp = tmp_path / "score.json"
    sp.write_text(json.dumps(sc_cross.to_dict(), ensure_ascii=False), encoding="utf-8")

    class _FakeSession:
        def __init__(self, score):
            self.score = score

        def close(self):
            pass

    class _FakeEngine:
        samplerate = 44100

        def load_score(self, _path):
            return _FakeSession(sc_cross)

        def render(self, _sess, out_wav=None, stereo=False, cache=None, stats=None):
            assert stereo is True
            if stats is not None:
                stats["stem_peaks"] = {}
            return np.zeros((4410, 2), dtype=np.float32)

    monkeypatch.setattr(host_mod, "HostEngine", _FakeEngine)
    out = tool_render_wav({"score_path": str(sp), "out_wav": str(tmp_path / "out.wav")})
    assert "register_split_crossing" in out
