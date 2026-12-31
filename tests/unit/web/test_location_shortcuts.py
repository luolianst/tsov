from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from tsov.host import locations
from tsov.webapp.app import create_app
from tsov.webapp.routes import basic


def _request(
    *, host: str = "127.0.0.1:8790", client: str = "127.0.0.1", origin: str | None = None,
    fetch_site: str | None = None, forwarded_for: str | None = None,
) -> Request:
    headers = [(b"host", host.encode("ascii"))]
    if origin is not None:
        headers.append((b"origin", origin.encode("ascii")))
    if fetch_site is not None:
        headers.append((b"sec-fetch-site", fetch_site.encode("ascii")))
    if forwarded_for is not None:
        headers.append((b"x-forwarded-for", forwarded_for.encode("ascii")))
    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/locations/demo",
        "raw_path": b"/api/locations/demo",
        "query_string": b"",
        "headers": headers,
        "client": (client, 40000),
        "server": ("127.0.0.1", 8790),
        "root_path": "",
    })


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "output" / "demo"
    root.mkdir(parents=True)
    (root / "score.json").write_text("{}", encoding="utf-8")
    return root


def test_directory_request_requires_loopback_local_host_and_matching_origin():
    basic._require_local_directory_request(
        _request(origin="http://127.0.0.1:8790")
    )
    basic._require_local_directory_request(_request(origin=None))

    for request in (
        _request(client="192.0.2.10"),
        _request(host="example.com"),
        _request(host="localhost/path"),
        _request(host="user@localhost:8790"),
        _request(origin="https://example.com"),
        _request(origin="http://127.0.0.1:8790/path"),
        _request(host="127.0.0.1:8790", origin="http://127.0.0.1:8791"),
        _request(origin=None, fetch_site="cross-site"),
        _request(forwarded_for="203.0.113.5"),
    ):
        with pytest.raises(HTTPException) as error:
            basic._require_local_directory_request(request)
        assert error.value.status_code == 403


def test_location_table_uses_only_fixed_categories(tmp_path: Path, monkeypatch):
    root = _project(tmp_path)
    source_file = tmp_path / "config" / "sources.json"
    presets = tmp_path / "config" / "presets"
    presets.mkdir(parents=True)
    log_file = tmp_path / "启动日志.txt"
    monkeypatch.setenv("TSOV_SOURCES_PATH", str(source_file))
    monkeypatch.setenv("TSOV_PRESETS_DIR", str(presets))
    monkeypatch.setenv("TSOV_STARTUP_LOG", str(log_file))

    rows = locations.list_locations(root)
    by_key = {row["category"]: row for row in rows}

    assert set(by_key) == {"project", "exports", "presets", "sources", "cache", "logs"}
    assert by_key["project"]["path"] == str(root.resolve())
    assert by_key["exports"]["path"] == str((root / "exports").resolve())
    assert by_key["presets"]["path"] == str(presets.resolve())
    assert by_key["sources"]["path"] == str(source_file.resolve())
    assert by_key["logs"]["path"] == str(log_file.resolve())
    assert by_key["exports"]["openable"] is False
    assert by_key["presets"]["openable"] is True


def test_open_location_launches_only_the_whitelisted_category(tmp_path: Path, monkeypatch):
    root = _project(tmp_path)
    exports = root / "exports"
    exports.mkdir()
    opened: list[Path] = []
    monkeypatch.setattr(locations, "_open_in_explorer", opened.append)

    result = locations.open_location("exports", root)

    assert result["category"] == "exports"
    assert opened == [exports.resolve()]
    with pytest.raises(ValueError, match="未知目录类别"):
        locations.open_location("C:/arbitrary/path", root)


def test_project_junction_escape_is_visible_but_never_opened(tmp_path: Path, monkeypatch):
    root = _project(tmp_path)
    opened: list[Path] = []
    real_within = locations._within

    def escaped_exports(base: Path, target: Path) -> bool:
        if target.name in {"exports", ".stem-cache"}:
            return False
        return real_within(base, target)

    monkeypatch.setattr(locations, "_within", escaped_exports)
    monkeypatch.setattr(locations, "_open_in_explorer", opened.append)

    rows = {row["category"]: row for row in locations.list_locations(root)}
    for category in ("exports", "cache"):
        assert rows[category]["openable"] is False
        assert rows[category]["reason"] == "outside_project"
        with pytest.raises(ValueError, match="工程以外"):
            locations.open_location(category, root)
    assert opened == []


@pytest.mark.skipif(os.name != "nt", reason="实际目录联接仅在 Windows 可创建")
def test_real_directory_junction_escape_is_visible_but_never_opened(tmp_path: Path, monkeypatch):
    root = _project(tmp_path)
    outside = tmp_path / "outside-target"
    outside.mkdir()
    link = root / "exports"
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"当前 Windows 环境不能创建 junction：{result.stderr or result.stdout}")
    opened: list[Path] = []
    monkeypatch.setattr(locations, "_open_in_explorer", opened.append)
    try:
        row = {item["category"]: item for item in locations.list_locations(root)}["exports"]
        assert row["openable"] is False
        assert row["reason"] == "outside_project"
        with pytest.raises(ValueError, match="工程以外"):
            locations.open_location("exports", root)
        assert opened == []
        assert outside.is_dir()  # 拒绝打开不会删除或改写联接目标
    finally:
        if link.exists() or link.is_symlink():
            link.rmdir()


def test_locations_api_lists_paths_and_rejects_extra_open_fields(tmp_path: Path, monkeypatch):
    root = _project(tmp_path)
    app = create_app(output_dir=root.parent)
    monkeypatch.setattr(basic, "_require_local_directory_request", lambda request: None)
    opened: list[tuple[str, Path]] = []

    def fake_open(category: str, project_root: str | Path):
        opened.append((category, Path(project_root)))
        return {"category": category, "path": str(Path(project_root) / category)}

    monkeypatch.setattr(basic, "open_location", fake_open)
    client = TestClient(app)

    listing = client.get("/api/locations/demo")
    assert listing.status_code == 200
    assert [row["category"] for row in listing.json()["locations"]] == [
        "project", "exports", "presets", "sources", "cache", "logs"
    ]

    rejected = client.post("/api/locations/demo", json={"category": "project", "path": "C:/"})
    assert rejected.status_code == 400
    assert opened == []

    accepted = client.post("/api/locations/demo", json={"category": "project"})
    assert accepted.status_code == 200
    assert accepted.json()["opened"] is True
    assert opened == [("project", root)]
