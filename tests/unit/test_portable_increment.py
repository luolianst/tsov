"""P51. Local fixture only, never contact a release service."""
import hashlib
import importlib.util
import json
from pathlib import Path
import pytest

SCRIPT = Path(__file__).parents[2] / "scripts/bundle-template/update_tsov.py"
INIT = "tsov/__init__.py"
DEP = "tsov/.venv/Lib/site-packages/example/lib.py"


@pytest.fixture
def package(tmp_path):
    spec = importlib.util.spec_from_file_location("updater", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    root = tmp_path / "搬迁后的 目录"
    root.mkdir()
    user = {"output/曲目/score.json": b"song", "sources.json": b"library",
            "tsov-settings.json": b"settings", "presets/user.json": b"tone",
            "tsov/custom.py": b"mine"}
    for path, value in {**user, INIT:b'__version__ = "0.3.1"', DEP:b"old"}.items():
        target = root / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(value)
    files = []
    source = {}
    for name, new in [(DEP,b"new"), (INIT,b'__version__ = "0.3.2"')]:
        old = (root / name).read_bytes()
        digest = hashlib.sha256(new).hexdigest()
        files.append(dict(path=name, before=hashlib.sha256(old).hexdigest(), after=digest, size=len(new)))
        source["objects/" + digest] = new
    plan = dict(platform="win64", base="0.3.1", target="0.3.2", files=files)
    def run(check=lambda: True):
        source["0.3.1.json"] = json.dumps(plan).encode()
        return mod.update(root, lambda k, n:source.get(k), check)
    yield root, plan, source, run, mod
    for path, original in user.items():
        assert (root / path).read_bytes() == original


def test_success_and_repeat(package):
    root, plan, source, run, mod = package
    assert run() == "0.3.2"
    assert (root / DEP).read_bytes() == b"new"
    assert run() is None


def test_launcher_uses_packaged_selfcheck_and_pinned_feed(package, monkeypatch):
    import io
    import types
    root, plan, source, _, mod = package
    source["0.3.1.json"] = json.dumps(plan).encode()
    requests = []
    checks = []

    def serve(url, timeout):
        assert url.startswith(mod.CHANNEL)
        key = url[len(mod.CHANNEL):]
        requests.append(key)
        response = io.BytesIO(source[key])
        response.geturl = lambda: url
        return response

    def selfcheck(argv, **kwargs):
        checks.append(argv)
        assert kwargs["cwd"] == root and mod.version(root) == "0.3.2"
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(mod, "__file__", str(root / "update_tsov.py"))
    monkeypatch.setattr(mod, "urlopen", serve)
    monkeypatch.setattr(mod.subprocess, "run", selfcheck)
    assert mod.main() == 0
    assert requests == ["0.3.1.json", *["objects/" + f["after"] for f in plan["files"]]]
    assert checks == [[str(root/"python-base/python.exe"), str(root/"bootstrap.py"), "check"]]


def test_offline_missing_manifest_leaves_current_version(package, monkeypatch):
    from urllib.error import HTTPError
    root, _, _, _, mod = package
    def missing(url, timeout):
        raise HTTPError(url, 404, "No compatible update", {}, None)
    monkeypatch.setattr(mod, "urlopen", missing)
    assert mod.update(root, mod.fetch, lambda: pytest.fail("no payload to check")) is None
    assert mod.version(root) == "0.3.1"
    assert not list(root.glob(".tsov-update*"))


@pytest.mark.parametrize("failure", ["partial","digest","busy","check","extra","traversal","base","local","duplicate"])
def test_unchanged_on_failure(package, failure, monkeypatch):
    root, plan, source, run, mod = package
    f = plan["files"][0]
    if failure == "busy":
        replace = mod.os.replace
        def busy(a, b):
            if Path(b) == root / INIT and Path(a).name.endswith(".new"):
                raise PermissionError("busy")
            replace(a,b)
        monkeypatch.setattr(mod.os, "replace", busy)
    if failure == "partial":
        source.pop("objects/" + plan["files"][1]["after"])
    if failure == "digest":
        source["objects/" + f["after"]] = b"bad"
    if failure == "extra":
        f["path"] = "sources.json"
    if failure == "traversal":
        f["path"] = "tsov/../sources.json"
    if failure == "base":
        plan["base"] = "0.1.0"
    if failure == "local":
        (root / DEP).write_bytes(b"user edit")
    if failure == "duplicate":
        plan["files"].append(f)
    with pytest.raises((ValueError, OSError, RuntimeError)):
        run(lambda: failure != "check")
    assert mod.version(root) == "0.3.1"
    assert (root / DEP).read_bytes() == (b"user edit" if failure == "local" else b"old")
