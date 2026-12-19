from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host import sfizz_state as sfizz_mod
from tsov.host.sfizz_state import (
    build_sfizz_state,
    ensure_sfizz_state,
    find_sfizz_vst3,
    juce_b64_decode,
    juce_b64_encode,
    parse_sfizz_state_path,
    sanitize_sfz_for_sfizz,
)
from tsov.webapp import live_transport as lt
from tsov.webapp.live_transport import LiveTransport, LiveUnsupported
from tsov.webapp.state import EventBus

from unit._cleanup import rmtree_force


class _Project:
    def __init__(self, score: Score, root: Path) -> None:
        self.name = "p87-demo"
        self.root = root
        self.score = score


def _note(pitch: int = 60) -> Note:
    return Note(start=0.0, end=0.5, pitch_midi=pitch, pitch_hz=261.63, velocity=0.8)


def test_juce_b64_roundtrip():
    for raw in (b"", b"a", b"ab", b"abc", b"\x00\x01\xfe\xffhello sfizz!"):
        enc = juce_b64_encode(raw)
        assert juce_b64_decode(enc) == raw


def test_build_and_parse_sfizz_state_with_spaces():
    sfz_path = r"D:\Sound source\VPO\Virtual-Playing-Orchestra3\Strings\1st Violin Sustain.sfz"
    state_bytes = build_sfizz_state(sfz_path)
    assert state_bytes.startswith(b"VC2!")
    assert parse_sfizz_state_path(state_bytes) == sfz_path


def test_build_sfizz_state_rejects_non_ascii():
    with pytest.raises(ValueError, match="ASCII"):
        build_sfizz_state(r"D:\音色库\大提琴.sfz")


def _make_vst3_bundle(root: Path) -> Path:
    bundle = root / "sfizz.vst3"
    inner = bundle / "Contents" / "x86_64-win" / "sfizz.vst3"
    inner.parent.mkdir(parents=True, exist_ok=True)
    inner.write_bytes(b"fake-vst3")
    return bundle


def test_find_sfizz_vst3_env_override_bundle_and_builtin_switch(monkeypatch):
    """环境变量覆盖接受单文件/bundle；TSOV_SFZ_BUILTIN=1 无条件强制回退。"""
    d = Path("output") / f"sfztest-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    try:
        override = d / "override.vst3"
        override.write_bytes(b"fake-vst3")
        bundle = _make_vst3_bundle(d / "bundle-root")
        monkeypatch.setattr(sfizz_mod, "_DEFAULT_SFIZZ_CANDIDATES", ())
        monkeypatch.delenv("TSOV_SFZ_BUILTIN", raising=False)

        monkeypatch.setenv("TSOV_SFIZZ_VST3", str(override))
        assert find_sfizz_vst3() == override.resolve()

        monkeypatch.setenv("TSOV_SFIZZ_VST3", str(bundle))
        assert find_sfizz_vst3() == bundle.resolve()

        monkeypatch.setenv("TSOV_SFZ_BUILTIN", "1")
        assert find_sfizz_vst3() is None
    finally:
        rmtree_force(d)


def test_find_sfizz_vst3_default_order_skips_invalid_bundle(monkeypatch):
    """默认候选按顺序探测；无效 bundle/环境覆盖会跳过，不遮蔽后续有效插件。"""
    d = Path("output") / f"sfztest-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    try:
        invalid_bundle = d / "invalid.vst3"
        invalid_bundle.mkdir()
        first_file = d / "first.vst3"
        first_file.write_bytes(b"fake-vst3")
        valid_bundle = _make_vst3_bundle(d / "bundle-root")

        monkeypatch.delenv("TSOV_SFZ_BUILTIN", raising=False)
        monkeypatch.setenv("TSOV_SFIZZ_VST3", str(invalid_bundle))
        monkeypatch.setattr(
            sfizz_mod,
            "_DEFAULT_SFIZZ_CANDIDATES",
            (invalid_bundle, first_file, valid_bundle),
        )
        assert find_sfizz_vst3() == first_file.resolve()

        monkeypatch.setattr(
            sfizz_mod,
            "_DEFAULT_SFIZZ_CANDIDATES",
            (invalid_bundle, valid_bundle),
        )
        assert find_sfizz_vst3() == valid_bundle.resolve()
    finally:
        rmtree_force(d)


def test_ensure_sfizz_state_idempotent_and_isolated(tmp_path):
    sfz_a = tmp_path / "cello.sfz"
    sfz_b = tmp_path / "violin.sfz"
    sfz_a.write_text("<region> sample=a.wav\n", encoding="utf-8")
    sfz_b.write_text("<region> sample=b.wav\n", encoding="utf-8")

    out_dir = tmp_path / "states"
    st_a1 = ensure_sfizz_state(sfz_a, out_dir=out_dir)
    mtime_a = st_a1.stat().st_mtime_ns
    st_a2 = ensure_sfizz_state(sfz_a, out_dir=out_dir)
    st_b = ensure_sfizz_state(sfz_b, out_dir=out_dir)

    assert st_a1 == st_a2
    assert st_a2.stat().st_mtime_ns == mtime_a
    assert st_a1 != st_b
    assert parse_sfizz_state_path(st_a1.read_bytes()) == str(sfz_a.resolve())
    assert parse_sfizz_state_path(st_b.read_bytes()) == str(sfz_b.resolve())

    with pytest.raises(FileNotFoundError):
        ensure_sfizz_state(tmp_path / "missing.sfz", out_dir=out_dir)


def test_manifest_generates_distinct_sfizz_states_for_multi_sfz_tracks(tmp_path, monkeypatch):
    fake_sfizz = tmp_path / "sfizz.vst3"
    fake_sfizz.write_bytes(b"fake-vst3")
    sfz_a = tmp_path / "cello.sfz"
    sfz_b = tmp_path / "flute.sfz"
    sfz_a.write_text("<region> sample=a.wav\n", encoding="utf-8")
    sfz_b.write_text("<region> sample=b.wav\n", encoding="utf-8")

    state_dir = tmp_path / ".tsov-editor"
    monkeypatch.setattr("tsov.host.sfizz_state._DEFAULT_STATE_DIR", state_dir)
    monkeypatch.setattr(lt, "_resolve_plugin", lambda _prog: fake_sfizz)

    score = Score(tracks=[
        Track(name="cello", instrument=Instrument(backend="sfz", program=f"sfz:{sfz_a}"), notes=[_note(48)]),
        Track(name="flute", instrument=Instrument(backend="sfz", program=f"sfz:{sfz_b}"), notes=[_note(72)]),
    ])
    tracks, selected = LiveTransport(EventBus())._manifest_for(_Project(score, tmp_path))
    assert selected == [0, 1]
    assert tracks[0]["type"] == "vst3" and tracks[1]["type"] == "vst3"
    assert tracks[0]["state"] != tracks[1]["state"]
    assert Path(tracks[0]["state"]).is_file()
    assert Path(tracks[1]["state"]).is_file()
    assert parse_sfizz_state_path(Path(tracks[0]["state"]).read_bytes()) == str(sfz_a.resolve())
    assert parse_sfizz_state_path(Path(tracks[1]["state"]).read_bytes()) == str(sfz_b.resolve())


def test_manifest_rejects_missing_sfz_file_cleanly(tmp_path, monkeypatch):
    fake_sfizz = tmp_path / "sfizz.vst3"
    fake_sfizz.write_bytes(b"fake-vst3")
    monkeypatch.setattr(lt, "_resolve_plugin", lambda _prog: fake_sfizz)

    score = Score(tracks=[
        Track(name="broken", instrument=Instrument(backend="sfz", program=f"sfz:{tmp_path / 'nope.sfz'}"),
              notes=[_note(60)]),
    ])
    with pytest.raises(LiveUnsupported, match="SFZ 轨无法生成 sfizz 实时状态"):
        LiveTransport(EventBus())._manifest_for(_Project(score, tmp_path))


def test_real_sfizz_renders_audible_audio_from_synthesized_state(tmp_path):
    sfizz = Path(r"D:\VST3\sfizz.vst3")
    cello = Path(r"D:\Sound source\VPO\Virtual-Playing-Orchestra3\Strings\cello-SEC-sustain.sfz")
    if not sfizz.exists() or not cello.is_file():
        pytest.skip("宿主机未就位 sfizz.vst3 或 VPO cello-SEC-sustain.sfz")

    import dawdreamer as dd
    import numpy as np

    state_path = ensure_sfizz_state(cello, out_dir=tmp_path)
    eng = dd.RenderEngine(44100, 512)
    proc = eng.make_plugin_processor("sfizz", str(sfizz))
    proc.load_state(str(state_path))
    proc.add_midi_note(48, 100, 0.0, 0.6)
    eng.load_graph([(proc, [])])
    eng.render(0.8)
    audio = np.asarray(eng.get_audio(), dtype=np.float32)
    assert float(np.max(np.abs(audio))) > 0.05


def test_sanitize_sfz_for_sfizz_noop_without_active_delay(tmp_path):
    plain = (
        "// delay_random=0.012 delay=0.09\n"
        "<group> delay_random=0 delay=0 delay_cc1=0.0 ampeg_delay=0.2 amplfo_delay=0.5 pitchlfo_delay=1\n"
        "<region> sample=..\\libs\\a.wav key=60\n"
    )
    assert sanitize_sfz_for_sfizz(plain, tmp_path) is None


def test_sanitize_sfz_strips_delay_opcodes_and_resolves_paths(tmp_path):
    sfz_dir = tmp_path / "Strings"
    sfz_dir.mkdir()
    text = (
        '<control>\n'
        'default_path=..\\libs\\Viola Section\\\n'
        '#include "common.sfz"\n'
        '<group> delay_random=0.012 ampeg_release=1.6\n'
        'delay=0.09\n'
        'delay_cc1=0.08 delay_oncc1=0.05\n'
        'ampeg_delay=0.2 amplfo_delay=0.5 pitchlfo_delay=1\n'
        '<region> sample=susvib\\4 A-PB.wav lokey=55 hikey=55 // keep comment\n'
        '<region> sample=*sine key=60\n'
    )
    sanitized = sanitize_sfz_for_sfizz(text, sfz_dir)
    assert sanitized is not None
    assert "delay_random" not in sanitized
    assert "delay=0.09" not in sanitized
    assert "delay_cc1" not in sanitized
    assert "delay_oncc1" not in sanitized
    assert "ampeg_delay=0.2" in sanitized
    assert "amplfo_delay=0.5" in sanitized
    assert "pitchlfo_delay=1" in sanitized
    assert "default_path" not in sanitized
    expected_inc = str((sfz_dir / "common.sfz").resolve())
    expected_wav = str((tmp_path / "libs" / "Viola Section" / "susvib" / "4 A-PB.wav").resolve())
    assert f'#include "{expected_inc}"' in sanitized
    assert f"sample={expected_wav} lokey=55 hikey=55 // keep comment" in sanitized
    assert "sample=*sine key=60" in sanitized


def test_sanitize_sfz_strips_plain_delay_without_delay_random(tmp_path):
    sfz_dir = tmp_path / "Brass"
    sfz_dir.mkdir()
    sfz = sfz_dir / "trombone-SEC-accent.sfz"
    sfz.write_text(
        "<group>\ndelay=0.10\n<region> sample=3_C.wav key=48\n",
        encoding="utf-8",
    )
    st = ensure_sfizz_state(sfz, out_dir=tmp_path / "states")
    embedded = Path(parse_sfizz_state_path(st.read_bytes()))
    assert embedded.name.startswith("sfizz-safe-")
    proxy_text = embedded.read_text(encoding="utf-8")
    assert "delay=0.10" not in proxy_text
    assert str((sfz_dir / "3_C.wav").resolve()) in proxy_text


def test_ensure_sfizz_state_generates_idempotent_safe_proxy_for_delay_random(tmp_path):
    sfz_dir = tmp_path / "Strings"
    sfz_dir.mkdir()
    sfz = sfz_dir / "violin.sfz"
    sfz.write_text(
        "<group>\ndelay_random=0.012\n<region> sample=4_A.wav key=69\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "states"
    st1 = ensure_sfizz_state(sfz, out_dir=out_dir)
    embedded1 = Path(parse_sfizz_state_path(st1.read_bytes()))
    assert embedded1.parent == out_dir.resolve()
    assert embedded1.name.startswith("sfizz-safe-")
    assert embedded1.is_file()
    proxy_text = embedded1.read_text(encoding="utf-8")
    assert "delay_random" not in proxy_text
    assert str((sfz_dir / "4_A.wav").resolve()) in proxy_text

    mtime_state = st1.stat().st_mtime_ns
    mtime_proxy = embedded1.stat().st_mtime_ns
    st2 = ensure_sfizz_state(sfz, out_dir=out_dir)
    assert st2 == st1
    assert st2.stat().st_mtime_ns == mtime_state
    assert embedded1.stat().st_mtime_ns == mtime_proxy


def test_real_sfizz_solo_violin_no_stuck_note_regression(tmp_path):
    """回归：sfizz 1.2.3 + VPO 独奏小提琴在 delay_random 规避后不再于紧邻短音处挂音。"""
    sfizz = Path(r"D:\VST3\sfizz.vst3")
    violin = Path(r"D:\Sound source\VPO\Virtual-Playing-Orchestra3\Strings\1st-violin-SOLO-sustain.sfz")
    if not sfizz.exists() or not violin.is_file():
        pytest.skip("宿主机未就位 sfizz.vst3 或 VPO 1st-violin-SOLO-sustain.sfz")

    import dawdreamer as dd
    import numpy as np

    state_path = ensure_sfizz_state(violin, out_dir=tmp_path)
    embedded = Path(parse_sfizz_state_path(state_path.read_bytes()))
    assert embedded.name.startswith("sfizz-safe-")

    sr = 48000
    eng = dd.RenderEngine(sr, 128)
    proc = eng.make_plugin_processor("sfizz", str(sfizz))
    proc.load_state(str(state_path))
    # 实测原 SFZ 在 bs=128/48kHz 下 100% 挂音的最小双音对（D5 -> C#5）
    proc.add_midi_note(74, 80, 1.706, 0.105)
    proc.add_midi_note(73, 102, 1.824, 0.117)
    eng.load_graph([(proc, [])])
    eng.render(7.0)
    mono = np.asarray(eng.get_audio(), dtype=np.float32).mean(axis=0)
    body_peak = float(np.max(np.abs(mono[int(1.7 * sr) : int(3.0 * sr)])))
    tail_rms = float(np.sqrt(np.mean(mono[int(5.0 * sr) :] ** 2)))
    assert body_peak > 0.05
    assert tail_rms < 1e-3
