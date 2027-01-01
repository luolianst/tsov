"""Workstation and agent share the versioned fast-render action."""
import io
import threading
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from tsov.core.notes import Note
from tsov.core.score import Instrument, Score, Track
from tsov.host.cache import StemStore, track_key
from tsov.host.command import EditBatch
from tsov.host.freeze import freeze_state
from tsov.host.part_bounce import ContinuousRequired
from tsov.host.project import Project
from tsov.web import create_app
from tsov.webapp.helpers import project_state
from tsov.webapp.routes import fast_render


@pytest.fixture
def bench(tmp_path, monkeypatch):
    track = Track(name="Piano", instrument=Instrument(program="vst3:PianoPhysics.vst3", volume=.5),
                  notes=[Note(0, 1, 60, 261)])
    Project.create("piano", Score(tracks=[track]), parent=tmp_path)
    app = create_app(tmp_path)
    state = app.state.tsov
    p = state.get_project("piano", activate=False)
    cli = TestClient(app)
    prefix = "/api/projects/piano"
    opts = dict(request_id="preview1", workers=2, expected_version=project_state(p)["project_version"])

    def fake(*args, **kwargs):
        return SimpleNamespace(audio=np.full((88200, 2), .25, dtype="float32"),
                               workers=1, rendered=(1,), segments=[SimpleNamespace(start=i * 44100, stop=(i + 1) * 44100,
                                                                    render_from=0) for i in range(3)],
                               reasons=("hit", "body", "hit"))

    monkeypatch.setattr(fast_render, "bounce_parts", fake)

    def run(action, **overrides):
        return cli.post(prefix + "/fast-render", json={**opts, "action": action, **overrides})

    return cli, p, prefix, run, state


def test_freeze_asset_pin_guards_history_and_preview(bench):
    cli, p, prefix, run, _ = bench
    ordinary = track_key(p.score.tracks[0], 44100, include_code_fp=False, include_plugin_epoch=False)
    store = StemStore(p.root)
    store.save(ordinary, np.full((100, 2), .7, dtype="float32"), 44100)
    response = run("freeze", track=0)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["tracks"][0]["reused"] == 2
    assert result["tracks"][0]["spans"][1] == dict(start=1, stop=2, preroll=0, reason="body")
    meta = result["freeze"]
    assert meta["render_mode"] == "fast" and meta["asset_id"] != ordinary
    assert p.score.tracks[0].freeze == meta
    assert freeze_state(p.score.tracks[0], p.score, store, 44100)["state"] == "frozen"
    np.testing.assert_allclose(store.load(ordinary), .7)
    assert run("freeze", track=0, force=True).status_code == 409
    assert run("freeze", track=0, expected_version=result["version"]).status_code == 409
    preview = run("preview", track=0, expected_version=result["version"])
    assert preview.json()["mode"] == "frozen"
    assert p.undo() and not p.score.tracks[0].freeze
    assert p.redo() and p.score.tracks[0].freeze == meta
    assert Project.open(p.root).score.tracks[0].freeze == meta


def test_preview_range_download_and_ordinary_cache_separation(bench):
    cli, p, prefix, run, _ = bench
    before = (p.root / "score.json").read_bytes()
    result = run("preview", track=0, bit_depth="32f", range=[.125, .5]).json()
    assert result["mode"] == "fast" and result["bit_depth"] == "FLOAT"
    assert result["tracks"][0]["rendered"] == [1]
    uri = prefix + "/fast-render/audio/" + result["token"]
    response = cli.get(uri)
    assert response.headers["content-type"] == "audio/wav"
    buf, sr = sf.read(io.BytesIO(response.content))
    assert buf.shape == (result["frames"], 2) and len(buf) == round(.5*sr) - round(.125*sr)
    np.testing.assert_allclose(buf, .125)
    assert cli.get(uri + ".wav").status_code == 422
    assert cli.get(uri, headers={"Range": "bytes=0-15"}).content[:4] == b"RIFF"
    assert not StemStore(p.root).keys()
    assert not p.score.tracks[0].freeze and (p.root / "score.json").read_bytes() == before
    assert run("preview", range=[1, 0]).status_code == 400
    assert run("freeze").status_code == 400
    assert run("freeze", track=1).status_code == 404
    assert run("preview", workers=7).status_code == 422


@pytest.mark.parametrize("action", ["preview", "freeze"])
def test_cancel_and_conflicting_edit_cannot_publish(bench, monkeypatch, action):
    cli, p, prefix, run, _ = bench
    real = fast_render.bounce_parts
    started = threading.Event()
    release = threading.Event()

    def blocked(*args, **kw):
        started.set()
        assert release.wait(5)
        return real(*args, **kw)

    monkeypatch.setattr(fast_render, "bounce_parts", blocked)
    results = []
    thread = threading.Thread(target=lambda: results.append(run(action, track=0)))
    thread.start()
    try:
        assert started.wait(5)
        assert run("preview", request_id="competing").status_code == 409
        assert not cli.post(prefix + "/fast-render/cancel/wrong").json()["requested"]
        assert cli.post(prefix + "/fast-render/cancel/preview1").json()["requested"]
    finally:
        release.set()
        thread.join(5)
    assert results[0].status_code == 409

    def changed(*args, **kw):
        p.apply_batch(EditBatch().add("set_velocity", 0, 0, .32))
        return real(*args, **kw)

    monkeypatch.setattr(fast_render, "bounce_parts", changed)
    assert run(action, track=0).status_code == 409
    assert not p.score.tracks[0].freeze and p.score.tracks[0].notes[0].velocity == .32
    assert not list((p.root / "exports").rglob("*.wav"))
    assert not StemStore(p.root).keys()


def test_unsupported_fast_freeze_reports_and_preview_falls_back(bench, monkeypatch):
    _, p, _, run, _ = bench

    def unsupported(*args, **kwargs):
        raise ContinuousRequired("no_safe_cut")

    monkeypatch.setattr(fast_render, "bounce_parts", unsupported)
    monkeypatch.setattr("tsov.host.mix.render_track_source",
                        lambda ht, sr, length: np.full((length, 2), .1, dtype="float32"))
    assert run("freeze", track=0).status_code == 409
    assert not p.score.tracks[0].freeze
    response = run("preview")
    assert response.status_code == 200, response.text
    assert response.json()["tracks"][0]["reason"] == "no_safe_cut"


def test_preview_retries_silent_default_instrument_and_replaces_bad_cache(bench, monkeypatch):
    _, p, _, run, _ = bench
    t = p.score.tracks[0]
    t.instrument.program = "vst3:default.vst3"
    store = StemStore(p.root)
    key = store.key_for(t, 44100)
    store.save(key, np.zeros((88200, 2), dtype="float32"), 44100)
    levels = iter([0., .25])
    monkeypatch.setattr("tsov.host.mix.render_track_source",
                        lambda ht, sr, length: np.full((length, 2), next(levels), dtype="float32"))
    result = run("preview", track=0)
    assert result.status_code == 200 and not result.json()["silent_tracks"]
    np.testing.assert_allclose(store.load(key), .25)
    assert run("preview", track=0).status_code == 200


def test_preview_reports_unresolved_silence_without_caching_it(bench, monkeypatch):
    _, p, _, run, _ = bench
    other = Track(name="Other", instrument=Instrument(program="vst3:default.vst3"),
                  notes=[Note(0, 1, 60, 261)])
    p.score.tracks.append(other)
    monkeypatch.setattr("tsov.host.mix.render_track_source",
                        lambda ht, sr, length: np.zeros((length, 2), dtype="float32"))
    result = run("preview")
    assert result.json()["silent_tracks"] == [{"track": 1, "name": "Other"}]
    assert not StemStore(p.root).keys()


def test_final_mix_and_stems_never_use_preview_asset(bench, monkeypatch):
    cli, p, prefix, run, state = bench
    frozen = run("freeze", track=0).json()["freeze"]
    from tsov.webapp.live_transport import LiveUnsupported

    def unsupported(*args, **kwargs):
        raise LiveUnsupported("force offline fallback")

    monkeypatch.setattr(state.live, "bounce_offline", unsupported)
    monkeypatch.setattr("tsov.host.mix.render_track_source",
                        lambda ht, sr, length: np.full((length, 2), .6, dtype="float32"))
    r = cli.post(prefix + "/export", json=dict(mix=True, midi=False, stems=True, allow_silent=True))
    assert r.status_code == 200, r.text
    assert r.json()["render_mode"] == "continuous"
    data, _ = sf.read(r.json()["stems"]["Piano"])
    np.testing.assert_allclose(data, .3, atol=4e-5)
    assert p.score.tracks[0].freeze == frozen


def test_private_bounce_prerolls_and_preserves_live_graph(bench, monkeypatch):
    from tsov.webapp import live_transport as live

    cli, p, prefix, run, state = bench
    frozen = run("freeze", track=0).json()["freeze"]
    stopped = []

    class PrivateHost:
        def __init__(self, manifest, **options):
            assert options["device"] == "null"
            assert frozen["asset_id"] not in manifest.read_text(encoding="utf-8")

        def start(self):
            pass

        def load_graph(self, graph, revision):
            assert graph["tracks"][0]["notes"]

        def offline_bounce(self, out_wav, **kwargs):
            assert kwargs["start"] == 0 and kwargs["duration"] == 1
            x = np.repeat([.1, .4], 22050)
            sf.write(out_wav, np.column_stack([x, x]), 44100)
            return dict(sample_rate=44100, stems=[], out_wav=out_wav)

        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(live, "HostClient", PrivateHost)
    monkeypatch.setattr(live, "_resolve_plugin", lambda _: p.root)
    monkeypatch.setattr(state.live, "_ensure_client", lambda *_: pytest.fail("hot graph touched"))
    r = cli.post(prefix + "/live/bounce", json=dict(start=.5, duration=.5))
    assert r.status_code == 200, r.text
    report = r.json()
    assert report["render_mode"] == "continuous" and stopped == [True]
    data, _ = sf.read(report["out_wav"])
    assert data.shape == (22050, 2)
    np.testing.assert_allclose(data, .4, atol=4e-5)
    assert p.score.tracks[0].freeze == frozen


def test_continuous_mix_uses_private_mapping_and_keeps_ordinary_freeze(bench, monkeypatch):
    import json
    from pathlib import Path
    from tsov.host.freeze import freeze_fingerprint
    from tsov.webapp import live_transport as live

    cli, p, prefix, run, state = bench
    fast = run("freeze", track=0).json()["freeze"]
    p.score.tracks.insert(0, Track(name="Empty", instrument=Instrument()))
    ordinary = Track(name="Normal", instrument=Instrument(program="vst3:gone.vst3"),
                     notes=[Note(0, 1, 72, 523)])
    p.score.tracks.append(ordinary)
    key = "f" * 64
    store = StemStore(p.root)
    store.save(key, np.full((88200, 2), .2, dtype="float32"), 44100)
    ordinary.freeze = dict(asset_id=key, sample_rate=44100,
                           content_hash=freeze_fingerprint(ordinary, p.score, 44100))

    class Isolated:
        def __init__(self, manifest, **kwargs):
            data = json.loads(manifest.read_text(encoding="utf-8"))
            sources = data if isinstance(data, list) else data["tracks"]
            assert len(sources) == 2 and sources[0]["type"] == "vst3"
            assert "state" not in sources[0]
            assert Path(sources[1]["path"]) == store.path_for(key)

        def start(self):
            pass

        def load_graph(self, graph, revision):
            assert len(graph["tracks"]) == 2

        def offline_bounce(self, out_wav, **kwargs):
            folder = Path(kwargs["stems_dir"])
            folder.mkdir()
            sf.write(out_wav, np.full((44100, 2), .8), 44100)
            for i, level in enumerate((.6, .2)):
                sf.write(folder / f"track_{i}.wav", np.full((44100, 2), level), 44100)
            return dict(sample_rate=44100, stems=[dict(track=i) for i in (0, 1)])

        def stop(self):
            pass

    monkeypatch.setattr(live, "HostClient", Isolated)
    monkeypatch.setattr(live, "_resolve_plugin", lambda _: p.root)
    monkeypatch.setattr(live, "editor_state_path", lambda _: pytest.fail("global state leaked"))
    monkeypatch.setattr(state.live, "selected_tracks_for", lambda _: pytest.fail("wrong mapping"))
    r = cli.post(prefix + "/export", json=dict(range=[0, 1], midi_stems=True))
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["engine"] == "live" and result["render_mode"] == "continuous"
    assert len(result["midi_stems"]) == 3 and Path(result["midi"]).is_file()
    for name, level in (("Empty", 0), ("Piano", .6), ("Normal", .2)):
        data, _ = sf.read(result["stems"][name])
        np.testing.assert_allclose(data, level, atol=4e-5)
    assert p.score.tracks[1].freeze == fast and ordinary.freeze["asset_id"] == key


def test_midi_only_skips_audio_in_web_and_host(bench, monkeypatch, tmp_path):
    from tsov.host.export import export_matrix

    cli, p, prefix, run, state = bench
    run("freeze", track=0)
    monkeypatch.setattr(state.live, "bounce_offline", lambda *a, **kw: pytest.fail("live audio"))
    monkeypatch.setattr("tsov.host.export.render_buses", lambda *a, **kw: pytest.fail("offline audio"))
    opts = dict(mix=False, stems=False, buses=False, midi=True, midi_stems=True)
    result = cli.post(prefix + "/export", json=opts)
    assert result.status_code == 200 and len(result.json()["files"]) == 2
    session = state.engine().load(p.score, base_dir=p.root)
    try:
        assert len(export_matrix(session, tmp_path / "midi-only", **opts)["files"]) == 2
    finally:
        session.close()


def test_continuous_failure_never_retries_with_fast_audio(bench, monkeypatch):
    from tsov.webapp.live_transport import LiveUnsupported

    cli, p, prefix, run, state = bench
    frozen = run("freeze", track=0).json()["freeze"]

    def fail_live(*args, **kwargs):
        raise LiveUnsupported("no native host")

    def fail_offline(ht, sr, length):
        assert not ht.track.freeze
        raise RuntimeError("plugin failed")

    monkeypatch.setattr(state.live, "bounce_offline", fail_live)
    monkeypatch.setattr("tsov.host.mix.render_track_source", fail_offline)
    r = cli.post(prefix + "/export", json={"allow_silent": True})
    assert r.status_code == 502 and "连续整轨渲染失败" in r.text
    assert not list((p.root / "exports").rglob("*.wav"))
    assert p.score.tracks[0].freeze == frozen


def test_missing_saved_state_does_not_substitute_default(bench):
    cli, p, prefix, run, _ = bench
    run("freeze", track=0)
    p.score.tracks[0].instrument.preset = dict(kind="state", path="missing.state")
    for endpoint in ("/live/bounce", "/export"):
        r = cli.post(prefix + endpoint, json={})
        assert r.status_code == 400 and "音色状态文件缺失" in r.text
    assert p.score.tracks[0].freeze["render_mode"] == "fast"


def test_host_file_commands_share_continuous_projection(bench, tmp_path, monkeypatch):
    _, p, _, run, state = bench
    run("freeze", track=0)
    path = p.root / "score.json"
    original = path.read_bytes()
    engine = state.engine()

    def render(ht, sr, length):
        assert not ht.track.freeze
        return np.full((length, 2), .6, dtype="float32")

    monkeypatch.setattr("tsov.host.mix.render_track_source", render)
    wav = engine.render_score(path, tmp_path / "host.wav")
    report = engine.export_score_file(path, tmp_path / "matrix", midi=False)
    assert report["render_mode"] == "continuous"
    for file in (wav, report["mix"], report["stems"]["Piano"]):
        data, _ = sf.read(file)
        np.testing.assert_allclose(data, .3, atol=4e-5)
    assert path.read_bytes() == original


def test_direct_bounce_bad_stem_preserves_previous_mix(bench, monkeypatch):
    from pathlib import Path
    from tsov.webapp import live_transport as live

    cli, p, prefix, run, _ = bench
    run("freeze", track=0)
    prev = p.root / "prior.wav"
    sf.write(prev, np.full((100, 2), .1), 44100)
    raw = prev.read_bytes()
    stopped = []

    class Broken:
        def __init__(self, manifest, **kwargs):
            self.folder = manifest.parent

        def start(self):
            pass

        def load_graph(self, graph, revision):
            pass

        def offline_bounce(self, out_wav, **kwargs):
            sf.write(out_wav, np.ones((44100, 2)), 44100)
            folder = Path(kwargs["stems_dir"])
            folder.mkdir()
            sf.write(folder / "track_0.wav", np.ones((10, 2)), 44100)
            return dict(sample_rate=44100, stems=[dict(track=0)])

        def stop(self):
            stopped.append(self.folder)

    monkeypatch.setattr(live, "_resolve_plugin", lambda _: p.root)
    monkeypatch.setattr(live, "HostClient", Broken)
    r = cli.post(prefix + "/live/bounce", json=dict(duration=1, out_wav="prior.wav", stems_dir="stems"))
    assert r.status_code == 502 and "长度或采样率" in r.text
    assert len(stopped) == 1 and not stopped[0].exists()
    assert prev.read_bytes() == raw and not (p.root / "stems").exists()
