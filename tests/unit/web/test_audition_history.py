"""P28 · 试听历史持久化、来源隔离与精确 A/B 区间。"""
from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import soundfile as sf

from tsov.core.notes import Note
from tsov.core.score import Score, Track
from tsov.webapp.audition import audition
from tsov.webapp.audition_history import (TEMP_MAX_AGE_SECONDS, cleanup_temporary_auditions,
                                          list_auditions, register_audition,
                                          register_temporary_audition, resolve_history_audio,
                                          touch_temporary_audition)


def _write_source(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(path, np.zeros((4410, 2), dtype=np.float32), 44100, subtype="PCM_16")


def test_history_sources_filters_missing_files_and_project_isolation(tmp_path):
    project = SimpleNamespace(root=tmp_path / "a", name="demo", _rev=7)
    other = SimpleNamespace(root=tmp_path / "b", name="other", _rev=1)
    source = project.root / "temp.wav"
    _write_source(source)
    user = register_audition(
        project, source="user", tracks=[0], track_names=["钢琴"], ranges=[[0, .1]],
        revision=7, files=[{"path": str(source), "start": 0, "end": .1, "duration": .1}],
    )
    agent = register_audition(
        project, source="agent", tracks=[0, 2], track_names=["钢琴", "鼓"], ranges=[[2, 3]],
        revision=8, seq=44, comparison="44-A", files=[{"path": str(source), "start": 2, "end": 3, "duration": 1}],
    )
    assert user["source"] == "user" and agent["source"] == "agent"
    assert agent["comparison"] == "44-A" and agent["seq"] == 44
    assert Path(project.root, ".preview-cache", "auditions", "history.json").is_file()

    all_records = list_auditions(project)
    assert all_records["total"] == 2
    assert list_auditions(project, offset=1, limit=1)["records"][0]["id"] == user["id"]
    assert [row["source"] for row in all_records["records"]] == ["agent", "user"]
    assert list_auditions(project, source="user")["records"][0]["id"] == user["id"]
    assert list_auditions(project, query="44-A")["records"][0]["id"] == agent["id"]
    assert list_auditions(project, track=2)["total"] == 1
    assert list_auditions(other)["records"] == []

    stored = Path(project.root, ".preview-cache", "auditions", "files", agent["files"][0]["file"])
    stored.unlink()
    missing = list_auditions(project, source="agent")["records"][0]
    assert missing["available"] is False and missing["files"][0]["exists"] is False
    unregistered = tmp_path / "a" / ".preview-cache" / "auditions" / "files" / (uuid4().hex + ".wav")
    _write_source(unregistered)
    assert resolve_history_audio(project, unregistered.name) is None


class _NoHistory:
    cursor = 0
    entries = []

    @staticmethod
    def can_undo():
        return False


class _FakeSession:
    @staticmethod
    def close():
        return None


class _FakeEngine:
    samplerate = 100

    @staticmethod
    def load(score, *, base_dir):
        return _FakeSession()

    @staticmethod
    def render(session, *, stereo, cache):
        values = np.linspace(-.5, .5, 200, dtype=np.float32)
        return np.column_stack((values, values))


def test_audition_exact_preserves_duration_and_registers_comparison(tmp_path):
    project = SimpleNamespace(
        root=tmp_path,
        name="demo",
        score=Score(tempo=120, tracks=[Track(name="piano", notes=[Note(0, .5, 60, 261.63)])]),
        _rev=12,
        _lock=threading.RLock(),
        journal=_NoHistory(),
    )
    result = audition(project, _FakeEngine(), {
        "ranges": [[1.5, 2.5]], "_exact": True, "_source": "agent", "_comparison": "77-A",
    })
    clip = result["clips"][0]
    samples, samplerate = sf.read(clip["file"], dtype="float32")
    assert samplerate == 100 and samples.shape == (100, 2)
    assert np.max(np.abs(samples[:49])) > .01
    assert np.max(np.abs(samples[51:])) == 0
    assert clip["media_type"] == "audio/wav" and clip["url"].endswith(Path(clip["file"]).name)

    record = list_auditions(project, query="77-A")["records"][0]
    history_file = Path(project.root, ".preview-cache", "auditions", "files", record["files"][0]["file"])
    if shutil.which("ffmpeg"):
        assert history_file.suffix == ".m4a" and record["files"][0]["media_type"] == "audio/mp4"
        proc = subprocess.run([shutil.which("ffmpeg"), "-nostdin", "-v", "error", "-i", str(history_file), "-f", "null", "-"],
                              capture_output=True, check=False, timeout=60)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert record["source"] == "agent" and record["ranges"] == [[1.5, 2.5]]
    assert record["bars"] == [[1, 2]]


def test_temporary_cleanup_only_removes_registered_unchanged_expired_wavs(tmp_path):
    project = SimpleNamespace(root=tmp_path, name="demo", _rev=0)
    directory = tmp_path / ".preview-cache" / "auditions" / "tmp"
    directory.mkdir(parents=True)
    created = 1000.0

    old = directory / (uuid4().hex + ".wav")
    edited = directory / (uuid4().hex + ".wav")
    recently_used = directory / (uuid4().hex + ".wav")
    unregistered = directory / (uuid4().hex + ".wav")
    for path in (old, edited, recently_used, unregistered):
        _write_source(path)
    register_temporary_audition(project, old, now=created)
    register_temporary_audition(project, edited, now=created)
    register_temporary_audition(project, recently_used, now=created)
    edited.write_bytes(edited.read_bytes() + b"modified")
    assert touch_temporary_audition(project, recently_used.name, now=created + TEMP_MAX_AGE_SECONDS - 5)
    assert not touch_temporary_audition(project, unregistered.name, now=created)

    removed = cleanup_temporary_auditions(project, now=created + TEMP_MAX_AGE_SECONDS + 10)
    assert removed == 1
    assert not old.exists()
    assert edited.is_file() and recently_used.is_file() and unregistered.is_file()
