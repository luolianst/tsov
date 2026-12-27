"""make_bundle（网盘一键包打包器）纯函数单测 —— E3 网盘包（2026-10-04）。

只测不落盘/不拷贝的逻辑（版本读取、过滤规则、目录白名单）；全流程 GB 级实测走人工验收（output/netdisk-bundle-2026-10-04/）。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_make_bundle():
    spec = importlib.util.spec_from_file_location("make_bundle_mod", ROOT / "scripts" / "make_bundle.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_bootstrap():
    spec = importlib.util.spec_from_file_location(
        "bundle_bootstrap_mod", ROOT / "scripts" / "bundle-template" / "bootstrap.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_read_version_matches_package():
    import tsov

    mod = _load_make_bundle()
    assert mod.read_version() == tsov.__version__


def test_ignore_rules():
    mod = _load_make_bundle()
    # 普通源码目录：缓存 + 禁品都排除
    out = mod._ignore(r"C:\b\tsov", [".env", "main.py", "__pycache__", "x.pyc"])
    assert ".env" in out and "__pycache__" in out and "x.pyc" in out and "main.py" not in out
    # venv 内部：保留 pyc（启动更快），但 .env 仍永远排除
    keep = mod._ignore(r"C:\b\tsov\.venv\Lib\site-packages", ["__pycache__", "x.pyc", ".env"])
    assert "x.pyc" not in keep and "__pycache__" not in keep
    assert ".env" in keep
    # GAME venv 同理
    keep2 = mod._ignore(r"C:\b\vendor\GAME\.venv\Lib\site-packages", ["x.pyc"])
    assert "x.pyc" not in keep2


def test_whitelists():
    mod = _load_make_bundle()
    for d in ("tsov", "vendor", "scripts", "docs", "presets"):
        assert d in mod.ROOT_DIRS
    assert ".env.example" in mod.ROOT_FILES
    assert ".env" not in mod.ROOT_FILES


def test_git_tracked_has_no_process_archives():
    """docs 打包以公开面为准：跟踪集内不得含过程档案类文件。"""
    mod = _load_make_bundle()
    tracked = mod.git_tracked_files()
    assert "docs/glossary.md" in tracked
    assert not [x for x in tracked if "讨论记录" in x or "复述单" in x]


def test_gate_stage_zero_tolerance(tmp_path: Path):
    """门禁：stage 出现非公开面文件必须中止。"""
    mod = _load_make_bundle()
    tracked = {"docs/glossary.md"}
    stage = tmp_path / "stage"
    (stage / "docs").mkdir(parents=True)
    (stage / "docs" / "glossary.md").write_text("ok", encoding="utf-8")
    (stage / "bootstrap.py").write_text("ok", encoding="utf-8")
    mod.gate_stage(stage, tracked)  # 干净 → 通过
    (stage / "docs" / "内部档案.md").write_text("leak", encoding="utf-8")
    with pytest.raises(SystemExit):
        mod.gate_stage(stage, tracked)


def test_copy_docs_public_keeps_docs_prefix(tmp_path: Path):
    """docs 复制必须落在 stage/docs/ 下（保留相对路径；曾因剥前缀落错位被门禁抓出）。"""
    mod = _load_make_bundle()
    n = mod.copy_docs_public(tmp_path, {"docs/glossary.md"})
    assert n == 1
    assert (tmp_path / "docs" / "glossary.md").is_file()


def test_bundle_only_allows_release_host_and_public_docs(tmp_path: Path):
    mod = _load_make_bundle()
    assert mod.copy_docs_public(tmp_path, {"docs/tasks/private.md", "docs/archive/old.md"}) == 0
    host = tmp_path / mod.HOST_EXE
    host.parent.mkdir(parents=True)
    host.write_bytes(b"test")
    mod.gate_stage(tmp_path, set())
    host.with_suffix(".pdb").touch()
    with pytest.raises(SystemExit):
        mod.gate_stage(tmp_path, set())


def test_minimal_runtime_closure_is_web_only():
    """最小运行时闭包包含 dawdreamer，不含 torch/转录/分离等重型依赖。"""
    mod = _load_make_bundle()
    names = {d.metadata.get("Name", "").lower() for d in mod.minimal_runtime_closure()}
    for needed in ("fastapi", "uvicorn", "numpy", "soundfile", "pretty_midi", "mcp", "dawdreamer"):
        assert needed in names
    for excluded in ("torch", "transformers", "librosa", "scipy",
                     "audio-separator", "noisereduce", "onnxruntime"):
        assert excluded not in names


def test_vendor_whitelist_gate(tmp_path: Path):
    mod = _load_make_bundle()
    for rel in mod.VENDOR_FILES:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    (tmp_path / "vendor" / "README.txt").write_text("ok", encoding="utf-8")
    mod.gate_vendor_minimal(tmp_path)
    extra = tmp_path / "vendor" / "GAME" / "model.pt"
    extra.parent.mkdir(parents=True)
    extra.write_bytes(b"x")
    with pytest.raises(SystemExit):
        mod.gate_vendor_minimal(tmp_path)


def test_default_paths_stay_inside_repo():
    mod = _load_make_bundle()
    assert str(mod.DEFAULT_STAGE).lower().startswith(str(ROOT).lower())
    assert str(mod.DEFAULT_OUT_DIR).lower().startswith(str(ROOT).lower())


def test_bundle_cleanup_removes_bootstrap_log_and_source_caches(tmp_path: Path):
    mod = _load_make_bundle()
    root = tmp_path / "bundle"
    log = root / "启动日志.txt"
    log.parent.mkdir(parents=True)
    log.write_text("selftest residue", encoding="utf-8")
    source_cache = root / "tsov" / "host" / "__pycache__"
    source_cache.mkdir(parents=True)
    (source_cache / "host_client.pyc").write_bytes(b"cache")
    venv_cache = root / "tsov" / ".venv" / "Lib" / "site-packages" / "__pycache__"
    venv_cache.mkdir(parents=True)
    (venv_cache / "dependency.pyc").write_bytes(b"kept startup cache")

    result = mod.cleanup_stage_runtime_artifacts(root)

    assert result == {"logs": 1, "caches": 1}
    assert not log.exists()
    assert not source_cache.exists()
    assert (venv_cache / "dependency.pyc").is_file()


def test_bundle_bootstrap_diagnostics_redact_secrets_and_explain_bound_ports(capsys):
    bootstrap = _load_bootstrap()
    text = bootstrap._redact_log_text(
        "api_key=super-secret Authorization: Bearer top-secret sk-abcdefghijklmnop"
    )
    assert "super-secret" not in text
    assert "top-secret" not in text
    assert "sk-abcdefghijklmnop" not in text
    assert "[REDACTED]" in text

    assert bootstrap._is_port_bind_failure(["[WinError 10013] cannot listen on 127.0.0.1:8790"])
    bootstrap._print_port_recovery(8790)
    output = capsys.readouterr().out
    assert "Get-NetTCPConnection -State Bound -LocalPort 8790" in output
    assert "启动tsov.bat --port 8791" in output


def test_bundle_launcher_template_has_persistent_startup_log_and_crlf():
    data = (ROOT / "scripts" / "bundle-template" / "start-tsov.bat").read_bytes()
    crlf = data.count(b"\r\n")
    assert crlf > 0
    assert data.count(b"\n") == crlf
    assert "启动日志.txt".encode("utf-8") in data
    assert b"python-base_missing" in data


def test_bound_port_and_sfz_diagnostics(tmp_path, capsys, monkeypatch):
    import socket
    bootstrap = _load_bootstrap()
    monkeypatch.setattr(bootstrap, "LOG_PATH", tmp_path / "check.log")
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        port = bound.getsockname()[1]
        failures = []
        assert bootstrap._pick_port(port, 2, failures) != port
        assert failures[0][0] == port
    path = tmp_path / "piano.sfz"
    path.write_text("<region> sample=钢琴/音.wav key=60", encoding="utf-8")
    assert bootstrap._check_sfz(path) == 1
    assert "纯英文目录" in capsys.readouterr().out
    missing = tmp_path / "missing.sfz"
    assert bootstrap._check_sfz(missing) == 1
    assert "找不到 SFZ" in capsys.readouterr().out
