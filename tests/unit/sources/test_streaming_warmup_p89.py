from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from tsov.core.notes import Note
from tsov.host import plugin_maps
from tsov.host.instrument import VST3Source


def test_mtron_v3_map_valid_and_warmup_lookup():
    map_file = Path(__file__).resolve().parents[3] / "presets" / "v3-maps" / "m-tron-select-2.json"
    assert map_file.is_file()
    doc = json.loads(map_file.read_text(encoding="utf-8"))
    assert plugin_maps.validate_map(doc) == []
    assert plugin_maps.warmup_seconds_for(r"C:\Program Files\Common Files\VST3\M-Tron Select 2.vst3") == 0.3
    assert plugin_maps.warmup_seconds_for(r"C:\Program Files\Common Files\VST3\Kontakt 8.vst3") == 2.0
    assert plugin_maps.warmup_seconds_for(r"C:\Program Files\Common Files\VST3\Vital.vst3") == 0.0

    kontakt_map = Path(__file__).resolve().parents[3] / "presets" / "v3-maps" / "kontakt-8.json"
    assert kontakt_map.is_file()
    assert plugin_maps.validate_map(json.loads(kontakt_map.read_text(encoding="utf-8"))) == []


def test_streaming_warmup_eliminates_first_pass_attenuation_and_is_deterministic(tmp_path, monkeypatch):
    monkeypatch.setenv("TSOV_VST_INPROC", "1")
    mtron = tmp_path / "M-Tron Select 2.vst3"
    mtron.write_bytes(b"fake-vst3")
    vital = tmp_path / "Vital.vst3"
    vital.write_bytes(b"fake-vst3")

    render_durations: list[tuple[str, float]] = []

    class _FakeProc:
        def __init__(self, path: str) -> None:
            self.path = path
            self.render_count = 0
            self.notes: list[tuple] = []

        def get_num_input_channels(self):
            return 0

        def get_num_output_channels(self):
            return 2

        def get_latency_samples(self):
            return 0

        def get_parameters_description(self):
            return []

        def clear_midi(self):
            self.notes.clear()

        def add_midi_note(self, pitch, vel, t_on, dur):
            self.notes.append((pitch, vel, t_on, dur))

    class _FakeEngine:
        def __init__(self, sr: int, block: int) -> None:
            self.sr = sr
            self.proc: _FakeProc | None = None
            self.last_audio = np.zeros((2, 1), dtype=np.float32)

        def make_plugin_processor(self, _name: str, path: str) -> _FakeProc:
            return _FakeProc(path)

        def load_graph(self, graph) -> None:
            self.proc = graph[0][0]

        def render(self, duration: float) -> None:
            assert self.proc is not None
            self.proc.render_count += 1
            render_durations.append((Path(self.proc.path).name, float(duration)))
            n_frames = max(1, int(round(duration * self.sr)))
            # 模拟流式采样器：第 1 遍衰减(0.2)，第 2 遍起满幅(1.0)且完全确定性
            gain = 0.2 if self.proc.render_count == 1 else 1.0
            amp = gain if self.proc.notes else 0.0
            t = np.arange(n_frames, dtype=np.float32)
            wave = amp * np.sin(2.0 * np.pi * 440.0 * t / float(self.sr))
            self.last_audio = np.stack([wave, wave], axis=0).astype(np.float32)

        def get_audio(self):
            return self.last_audio

    monkeypatch.setitem(sys.modules, "dawdreamer", SimpleNamespace(RenderEngine=_FakeEngine))

    notes = [Note(start=0.0, end=0.25, pitch_midi=60, pitch_hz=261.63, velocity=0.8)]
    s1 = VST3Source(str(mtron))
    a1 = s1.render(notes, 44100, 4410)
    s2 = VST3Source(str(mtron))
    a2 = s2.render(notes, 44100, 4410)

    # M-Tron 触发 0.3s 热身遍，因此首次正式 render 即满幅(peak ≈ 1.0)且两次独立渲染完全一致
    assert float(np.max(np.abs(a1))) > 0.95
    assert float(np.max(np.abs(a1 - a2))) == 0.0
    mtron_calls = [d for name, d in render_durations if name == "M-Tron Select 2.vst3"]
    assert mtron_calls[0] == 0.3 and len(mtron_calls) == 4  # (0.3 warmup + 0.1 render) * 2

    # 非白名单插件 Vital 零热身遍
    render_durations.clear()
    sv = VST3Source(str(vital))
    sv.render(notes, 44100, 4410)
    assert len(render_durations) == 1


def test_inproc_plugin_keeps_owner_when_request_threads_change(monkeypatch):
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from tsov.host import instrument

    owners = []
    monkeypatch.setattr(instrument, "get_worker", lambda: None)
    monkeypatch.setitem(sys.modules, "dawdreamer", SimpleNamespace())

    def load(self, sr):
        owners.append(threading.current_thread())
        self._engine = self._proc = object()

    monkeypatch.setattr(instrument.VST3Source, "_load", load)
    for _ in range(2):
        with ThreadPoolExecutor(1) as requests:
            source = requests.submit(instrument.VST3Source, "fixture.vst3").result()
            requests.submit(source.close).result()
    assert owners[0] is owners[1]
    assert owners[0].is_alive()
