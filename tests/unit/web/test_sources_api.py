"""S4.1 音源库 REST：scan/list/favorite/relink（无真实设备依赖）。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from tsov.sources import SourceLibrary
from tsov.web import create_app


def _fake_tree(root: Path) -> None:
    bundle = root / "vst3" / "Fake.vst3" / "Contents" / "Resources"
    bundle.mkdir(parents=True)
    (bundle / "moduleinfo.json").write_text(
        '{"Name": "Fake Synth", "Classes": [{"CID": "ABCDEF0123456789",}]}',
        encoding="utf-8",
    )
    (root / "sfz").mkdir()
    (root / "sfz" / "piano.sfz").write_text("<region> sample=a.wav key=60\n", encoding="utf-8")


def test_sources_api_scan_list_favorite_relink(tmp_path, monkeypatch):
    root = tmp_path / "library"
    root.mkdir()
    _fake_tree(root)
    store = tmp_path / "sources.json"
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(store))

    app = create_app(tmp_path / "output")
    with TestClient(app) as c:
        r = c.post("/api/sources/scan", json={"roots": [str(root)], "force": True})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["total"] == 2

        r = c.get("/api/sources", params={"q": "fake"})
        assert r.status_code == 200, r.text
        rows = r.json()["sources"]
        assert len(rows) == 1
        sid = rows[0]["id"]
        assert rows[0]["kind"] == "vst3"

        r = c.post(f"/api/sources/{sid}/favorite", json={"on": True})
        assert r.status_code == 200, r.text
        assert r.json()["source"]["favorite"] is True

        sfz = next(s for s in SourceLibrary(store).sources.values() if s.kind == "sfz")
        bad = root / "sfz" / "bad.sfz"
        bad.write_text("<region> sample=b.wav key=60\n", encoding="utf-8")
        r = c.post("/api/sources/relink", json={"source_id": sfz.id, "path": str(bad)})
        assert r.status_code == 400
        assert "哈希不符" in r.json()["error"]


def test_sources_api_roots_edit_persist_empty_and_report_errors(tmp_path, monkeypatch):
    """P152：同一个 scan POST 完成目录替换、缺失统计、无效路径反馈与空列表持久化。"""
    first_root = tmp_path / "first"
    first_root.mkdir()
    _fake_tree(first_root)
    second_root = tmp_path / "second"
    second_root.mkdir()
    (second_root / "new.sf2").write_bytes(b"new soundfont")
    invalid_root = tmp_path / "missing-folder"
    store = tmp_path / "sources.json"
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(store))

    with TestClient(create_app(tmp_path / "output")) as client:
        first = client.post("/api/sources/scan", json={"roots": [str(first_root)]})
        assert first.status_code == 200, first.text
        assert first.json()["added"] == 2
        assert first.json()["summary"]["roots"] == [str(first_root)]

        edited = client.post("/api/sources/scan", json={"roots": [str(second_root)]})
        assert edited.status_code == 200, edited.text
        edited_body = edited.json()
        assert edited_body["added"] == 1
        assert edited_body["missing"] == 2
        assert edited_body["errors"] == []
        assert edited_body["summary"]["roots"] == [str(second_root)]
        assert SourceLibrary(store).roots == [str(second_root)]

        invalid = client.post("/api/sources/scan", json={"roots": [str(invalid_root)]})
        assert invalid.status_code == 200, invalid.text
        invalid_body = invalid.json()
        assert invalid_body["missing"] == 3
        assert any("扫描根不存在" in item and str(invalid_root) in item for item in invalid_body["errors"])
        assert SourceLibrary(store).roots == [str(invalid_root)]

        empty = client.post("/api/sources/scan", json={"roots": []})
        assert empty.status_code == 200, empty.text
        assert empty.json()["summary"]["roots"] == []
        assert SourceLibrary(store).roots == []

        # 未传 roots 的后续 agent 调用复用持久空列表，不会恢复内置默认值。
        repeated = client.post("/api/sources/scan", json={})
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["summary"]["roots"] == []


def test_sources_api_reopen_keeps_last_scan_summary(tmp_path, monkeypatch):
    """P152：浏览器刷新后仍能从隔离 sources.json 恢复最近扫描计数与问题。"""
    root = tmp_path / "library"
    root.mkdir()
    _fake_tree(root)
    store = tmp_path / "isolated-sources.json"
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(store))

    with TestClient(create_app(tmp_path / "output")) as client:
        scan = client.post("/api/sources/scan", json={"roots": [str(root)]})
        assert scan.status_code == 200, scan.text
        expected = {key: scan.json()[key] for key in ("added", "updated", "missing", "total", "errors")}

    # A newly created app mirrors a real page refresh/reopen and reads only the isolated library file.
    with TestClient(create_app(tmp_path / "output")) as reopened:
        summary = reopened.get("/api/sources").json()["summary"]
        last_scan = summary.get("last_scan")
        assert isinstance(last_scan, dict), "最近扫描摘要在重开后消失"
        for key, value in expected.items():
            assert last_scan[key] == value
