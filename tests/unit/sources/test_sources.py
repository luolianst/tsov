"""S4.1 全局音源库：稳定 id / 增量扫描 / 缺失 / relink / 搜索。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tsov.sources import SourceError, SourceLibrary
from tsov.core.score import Instrument, Score, Track
from tsov.host.project import Project
from tsov.host.command import EditBatch


def _vst3(root: Path, name: str = "Fake.vst3", cid: str = "ABCDEF0123456789") -> Path:
    bundle = root / name
    res = bundle / "Contents" / "Resources"
    res.mkdir(parents=True)
    # 真实 VST3 moduleinfo 常见尾随逗号；解析器只取 CID/Name，不要求严格 JSON
    (res / "moduleinfo.json").write_text(
        '{\n  "Name": "Fake Synth",\n  "Classes": [\n'
        '    {"CID": "' + cid + '", "Category": "Audio Module Class", "Name": "Fake Synth",},\n'
        '  ],\n}\n',
        encoding="utf-8",
    )
    return bundle


def _tree(root: Path) -> None:
    _vst3(root / "vst3")
    (root / "sfz").mkdir()
    (root / "sfz" / "piano.sfz").write_text("<region> sample=a.wav key=60\n", encoding="utf-8")
    (root / "sf2").mkdir()
    (root / "sf2" / "kit.sf2").write_bytes(b"fake-sf2")


def test_scan_stable_ids_and_summary(tmp_path):
    root = tmp_path / "sources"
    root.mkdir()
    _tree(root)
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    summary = lib.scan()

    assert summary["added"] == 3
    assert summary["missing"] == 0
    assert summary["total"] == 3
    ids = {s.id for s in lib.sources.values()}
    assert "vst3:abcdef0123456789" in ids
    assert any(x.startswith("sfz:") for x in ids)
    assert any(x.startswith("sf2:") for x in ids)
    assert (tmp_path / "sources.json").is_file()

    # 重新加载后 id 稳定
    again = SourceLibrary(tmp_path / "sources.json")
    assert {s.id for s in again.sources.values()} == ids


def test_duplicate_sfz_prefers_complete_sample_copy(tmp_path):
    """同内容 SFZ 多副本：优先保留采样文件找得到的目录（VPO extracted vs 完整包）。"""
    root = tmp_path / "sources"
    broken = root / "a-broken"
    full = root / "z-full"
    broken.mkdir(parents=True)
    full.mkdir(parents=True)
    text = "<region> sample=hit.wav key=60\n"
    (broken / "same.sfz").write_text(text, encoding="utf-8")
    (full / "same.sfz").write_text(text, encoding="utf-8")
    (full / "hit.wav").write_bytes(b"RIFF-fake")
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    sfz = next(s for s in lib.sources.values() if s.kind == "sfz")
    assert Path(sfz.path) == (full / "same.sfz").resolve()
    assert any("采样更完整" in e for e in lib.errors)


def test_duplicate_sfz_handles_spaces_in_sample_path_and_ascii_tiebreak(tmp_path):
    """P94 回归：sample= 路径含空格（如 1st Violins）不能截断误判 0/N；同完整度优先 ASCII 路径。"""
    root = tmp_path / "sources"
    broken = root / "a-broken"
    full = root / "z-full"
    broken.mkdir(parents=True)
    (full / "1st Violins").mkdir(parents=True)
    text = "<region> sample=1st Violins/sus g3.wav lokey=g3 hikey=g#3\n"
    (broken / "violin.sfz").write_text(text, encoding="utf-8")
    (full / "violin.sfz").write_text(text, encoding="utf-8")
    (full / "1st Violins" / "sus g3.wav").write_bytes(b"RIFF-fake")

    cjk_dir = root / "a-中文包"
    ascii_dir = root / "z-ascii"
    cjk_dir.mkdir(parents=True)
    ascii_dir.mkdir(parents=True)
    tie_text = "<region> sample=ok.wav key=60\n"
    (cjk_dir / "tie.sfz").write_text(tie_text, encoding="utf-8")
    (cjk_dir / "ok.wav").write_bytes(b"RIFF-fake")
    (ascii_dir / "tie.sfz").write_text(tie_text, encoding="utf-8")
    (ascii_dir / "ok.wav").write_bytes(b"RIFF-fake")

    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    by_name = {s.name: Path(s.path) for s in lib.sources.values() if s.kind == "sfz"}
    assert by_name["violin"] == (full / "violin.sfz").resolve()
    assert by_name["tie"] == (ascii_dir / "tie.sfz").resolve()


def test_rescan_after_move_keeps_content_id(tmp_path):
    root = tmp_path / "sources"
    root.mkdir()
    _tree(root)
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    sfz = next(s for s in lib.sources.values() if s.kind == "sfz")
    sid = sfz.id
    moved = root / "sfz" / "renamed.sfz"
    (root / "sfz" / "piano.sfz").rename(moved)

    summary = lib.scan()
    assert summary["added"] == 0
    assert summary["total"] == 3
    got = lib.get(sid)
    assert Path(got.path) == moved.resolve()
    assert got.missing is False


def test_missing_and_relink_content_guard(tmp_path):
    root = tmp_path / "sources"
    root.mkdir()
    _tree(root)
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    sfz = next(s for s in lib.sources.values() if s.kind == "sfz")
    sid, original = sfz.id, Path(sfz.path)
    original.unlink()
    summary = lib.scan()
    assert summary["missing"] == 1
    assert lib.get(sid).missing is True

    wrong = root / "sfz" / "wrong.sfz"
    wrong.write_text("<region> sample=b.wav key=60\n", encoding="utf-8")
    with pytest.raises(SourceError, match="哈希不符"):
        lib.relink(sid, wrong)

    original.write_text("<region> sample=a.wav key=60\n", encoding="utf-8")
    fixed = lib.relink(sid, original)
    assert fixed.missing is False
    assert fixed.content_hash


def test_vst3_relink_rejects_class_mismatch(tmp_path):
    root = tmp_path / "sources"
    root.mkdir()
    bundle = _vst3(root)
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    src = next(s for s in lib.sources.values() if s.kind == "vst3")
    other = _vst3(root / "other", name="Other.vst3", cid="FFFF0000")
    with pytest.raises(SourceError, match="身份不符"):
        lib.relink(src.id, other)


def test_search_favorite_recent(tmp_path):
    root = tmp_path / "sources"
    root.mkdir()
    _tree(root)
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    sfz = next(s for s in lib.sources.values() if s.kind == "sfz")
    lib.set_favorite(sfz.id, True)
    lib.mark_recent(sfz.id)
    lib.save()

    again = SourceLibrary(tmp_path / "sources.json")
    rows = again.search("piano")
    assert rows and rows[0].id == sfz.id
    assert rows[0].favorite is True
    assert again.search("", kind="vst3")[0].kind == "vst3"
    assert again.search("", favorites_only=True)[0].id == sfz.id


def test_mount_source_command(tmp_path, monkeypatch):
    root = tmp_path / "sources"
    root.mkdir()
    _tree(root)
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(tmp_path / "sources.json"))
    vst = next(s for s in lib.sources.values() if s.kind == "vst3")
    sfz = next(s for s in lib.sources.values() if s.kind == "sfz")

    score = Score(title="mount", tracks=[Track(name="lead", instrument=Instrument(program="piano"))])
    project = Project.create("mount", score, parent=tmp_path)
    batch = EditBatch(label="mount").add("mount_source", track=0,
                                         value={"source_id": vst.id})
    result = project.apply_batch(batch)
    assert result["applied"] == 1 and not result["errors"], result
    inst = project.score.tracks[0].instrument
    assert inst.program == f"vst3:{vst.path}"
    assert inst.source_id == vst.id

    batch = EditBatch(label="mount-sfz").add(
        "mount_source", track=0, value={"source_id": sfz.id})
    result = project.apply_batch(batch)
    assert result["applied"] == 1 and not result["errors"], result
    assert project.score.tracks[0].instrument.program == f"sfz:{sfz.path}"
    assert project.score.tracks[0].instrument.source_id == sfz.id
    assert project.score.tracks[0].instrument.soundfont == ""

    # S4.2：SF2 轨级挂载——保留合法 GM program（默认空=钢琴），写轨级 soundfont
    sf2 = next(s for s in lib.sources.values() if s.kind == "sf2")
    batch = EditBatch(label="mount-sf2").add(
        "mount_source", track=0, value={"source_id": sf2.id})
    result = project.apply_batch(batch)
    assert result["applied"] == 1 and not result["errors"], result
    inst = project.score.tracks[0].instrument
    assert inst.program == ""
    assert inst.source_id == sf2.id
    assert inst.soundfont == sf2.path
    assert inst.params == {} and inst.preset is None


def test_mount_sf2_preserves_valid_gm_program(tmp_path, monkeypatch):
    root = tmp_path / "sources"
    root.mkdir()
    _tree(root)
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(tmp_path / "sources.json"))
    sf2 = next(s for s in lib.sources.values() if s.kind == "sf2")
    score = Score(title="sf2-drums", tracks=[Track(name="drums", instrument=Instrument(program="drums"))])
    project = Project.create("sf2-drums", score, parent=tmp_path)
    result = project.apply_batch(
        EditBatch(label="mount-sf2-drums").add(
            "mount_source", track=0, value={"source_id": sf2.id})
    )
    assert result["applied"] == 1 and not result["errors"], result
    inst = project.score.tracks[0].instrument
    assert inst.program == "drums"
    assert inst.soundfont == sf2.path


def _vst3_file(root: Path, name: str = "Single.vst3",
               payload: bytes = b"fake-vst3-binary") -> Path:
    """Windows 单文件 VST3（非目录 bundle）夹具。"""
    root.mkdir(parents=True, exist_ok=True)
    p = root / name
    p.write_bytes(payload)
    return p


def test_single_file_vst3_is_scanned_with_file_id(tmp_path):
    """单文件 .vst3 也要入册；身份 = 文件名+大小指纹（无 moduleinfo 可取 CID）。"""
    root = tmp_path / "sources"
    root.mkdir()
    _vst3_file(root / "vst3")
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    summary = lib.scan()
    assert summary["added"] == 1 and summary["total"] == 1
    src = next(iter(lib.sources.values()))
    assert src.kind == "vst3" and src.name == "Single"
    assert src.id.startswith("vst3:file-") and src.class_id == ""


def test_single_file_vst3_id_stable_across_directory_move(tmp_path):
    root = tmp_path / "sources"
    root.mkdir()
    f = _vst3_file(root / "a")
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    sid = next(iter(lib.sources.values())).id
    moved = root / "b" / "Single.vst3"
    moved.parent.mkdir()
    f.rename(moved)
    summary = lib.scan()
    assert summary["added"] == 0 and summary["missing"] == 0
    got = lib.get(sid)
    assert Path(got.path) == moved.resolve() and got.missing is False


def test_bundle_inner_binary_not_double_counted(tmp_path):
    """bundle 内层 Contents/... 的 .vst3 不算独立条目。"""
    root = tmp_path / "sources"
    root.mkdir()
    bundle = _vst3(root)
    inner = bundle / "Contents" / "x86_64-win"
    inner.mkdir(parents=True)
    (inner / "Fake.vst3").write_bytes(b"inner")
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    assert len(lib.sources) == 1
    assert next(iter(lib.sources.values())).class_id == "ABCDEF0123456789"


def test_single_file_vst3_relink_after_removal(tmp_path):
    root = tmp_path / "sources"
    root.mkdir()
    f = _vst3_file(root / "a")
    lib = SourceLibrary(tmp_path / "sources.json", roots=[str(root)])
    lib.scan()
    sid = next(iter(lib.sources.values())).id
    f.unlink()
    assert lib.scan()["missing"] == 1
    other = _vst3_file(root / "b", name="Single-renamed.vst3",
                       payload=b"different-len-payload")
    out = lib.relink(sid, other)
    assert out.missing is False and Path(out.path) == other.resolve()
    txt = root / "not-a-plugin.txt"
    txt.write_text("x", encoding="utf-8")
    with pytest.raises(SourceError):
        lib.relink(sid, txt)


def test_load_preserves_custom_roots_from_file(tmp_path):
    """P152 回归：默认构造须读取 sources.json 已保存的自定义 roots；缺省时回退 DEFAULT_ROOTS。"""
    from tsov.sources import DEFAULT_ROOTS

    custom_root = tmp_path / "custom-vst"
    custom_root.mkdir()
    db = tmp_path / "sources.json"
    db.write_text(
        json.dumps({"schema_version": 1, "roots": [str(custom_root)], "sources": []}),
        encoding="utf-8",
    )
    loaded = SourceLibrary(db)
    assert loaded.roots == [str(custom_root)]

    empty_db = tmp_path / "empty.json"
    empty_db.write_text(json.dumps({"schema_version": 1, "sources": []}), encoding="utf-8")
    fallback = SourceLibrary(empty_db)
    assert fallback.roots == list(DEFAULT_ROOTS)


def test_empty_roots_are_a_persistent_explicit_setting(tmp_path):
    """P152：roots=[] 表示已清空；重启后保持空列表，缺省字段仍使用默认目录。"""
    db = tmp_path / "sources.json"
    lib = SourceLibrary(db, roots=[])
    lib.scan()

    reloaded = SourceLibrary(db)
    assert reloaded.roots == []
    assert reloaded.scan()["missing"] == 0
    assert SourceLibrary(db).roots == []


def test_scan_roots_trim_and_deduplicate(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    lib = SourceLibrary(tmp_path / "sources.json", roots=[])
    result = lib.scan(roots=[f" {root} ", str(root), "  "])
    assert result["total"] == 0
    assert lib.roots == [str(root)]
