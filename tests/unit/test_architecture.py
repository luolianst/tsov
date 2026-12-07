"""架构红线：五层单向依赖、模块无环与架构地图防漂移。"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
TSOV_ROOT = REPO_ROOT / "tsov"
ARCH_DOC = REPO_ROOT / "docs" / "architecture.md"

SKIPPED_DIRS = frozenset({".venv", "__pycache__"})
IGNORED_TOP_LEVEL_DIRS = frozenset({"output", "web"})

LAYER_BY_TOP_LEVEL = {
    "cli": 0,
    "web": 0,
    "web_actions": 0,
    "webapp": 0,
    "mcp": 0,
    "pipeline": 0,
    "agent": 1,
    "agents": 1,
    "arrange": 1,
    "analysis": 1,
    "tune": 1,
    "chain": 1,
    "staging": 1,
    "eval": 1,
    "presets": 1,
    "host": 2,
    "dsp": 3,
    "render": 3,
    "midi": 3,
    "llm_client": 3,
    "sources": 3,
    "track_templates": 3,
    "preset_cards": 3,
    "core": 4,
    "env": 4,
}

KNOWN_INTRA_PKG_CYCLES = frozenset(
    {
        frozenset({"tsov.render.backend", "tsov.render.fluidsynth_backend"}),
        frozenset({"tsov.host.freeze", "tsov.host.mix"}),
        frozenset({"tsov.host.plugin_maps", "tsov.host.vst_worker"}),
        frozenset({"tsov.webapp.live_transport", "tsov.webapp.state"}),
    }
)

ARCH_MODULE_RE = re.compile(r"`tsov/([a-zA-Z0-9_]+)(?:/|\.py)`")
REQUIRED_SIDECAR_ANCHORS = frozenset(
    {
        "`native/tsov-host/Source/`",
        "`tsov/web/static/`",
        "`knowledge/`",
        "`skills/`",
        "`presets/`",
    }
)


@dataclass(frozen=True)
class ImportRecord:
    """一条解析到真实 tsov 模块的导入边。"""

    source_module: str
    target_module: str
    path: Path
    line: int


@dataclass(frozen=True)
class LayerViolation:
    """一条可定位的反向跨层依赖。"""

    path: Path
    line: int
    source_module: str
    target_module: str
    source_layer: int
    target_layer: int

    def __str__(self) -> str:
        return (
            f"{self.path}:{self.line}: {self.source_module}（L{self.source_layer}）"
            f"不得反向导入 {self.target_module}（L{self.target_layer}）"
        )


def _iter_python_files(tsov_root: Path) -> Iterable[Path]:
    """稳定遍历源码，且在进入子目录前剪掉环境与缓存目录。"""

    for current, dirnames, filenames in os.walk(tsov_root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIPPED_DIRS)
        base = Path(current)
        for filename in sorted(filenames):
            if filename.endswith(".py"):
                yield base / filename


def _module_name(tsov_root: Path, path: Path) -> str:
    relative = path.relative_to(tsov_root)
    parts = list(relative.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join((tsov_root.name, *parts))


def discover_top_level_modules_from_python_paths(paths: Iterable[Path]) -> set[str]:
    """从相对路径纯函数式发现顶层模块，便于合成负向自测。"""

    discovered: set[str] = set()
    for path in paths:
        if path.suffix != ".py":
            continue
        parts = path.parts
        if len(parts) == 1:
            if parts[0] != "__init__.py" and not parts[0].startswith("_"):
                discovered.add(path.stem)
        elif parts[0] not in SKIPPED_DIRS | IGNORED_TOP_LEVEL_DIRS:
            discovered.add(parts[0])
    return discovered


def discover_top_level_modules(tsov_root: Path) -> set[str]:
    """只发现真实 Python 顶层模块，排除私有模块与纯资产目录。"""

    relative_paths = (
        path.relative_to(tsov_root) for path in _iter_python_files(tsov_root)
    )
    return discover_top_level_modules_from_python_paths(relative_paths)


def _resolve_from_base(
    node: ast.ImportFrom,
    source_module: str,
    source_is_package: bool,
) -> str | None:
    if node.level == 0:
        return node.module

    package = source_module if source_is_package else source_module.rpartition(".")[0]
    relative = "." * node.level + (node.module or "")
    try:
        return importlib.util.resolve_name(relative, package)
    except (ImportError, ValueError):
        return None


def collect_imports_from_sources(
    tsov_root: Path,
    sources: Mapping[Path, str],
) -> list[ImportRecord]:
    """从内存源码映射纯函数式解析导入，便于永久合成负向自测。"""

    modules = {_module_name(tsov_root, path): path for path in sources}
    known = set(modules)
    records: dict[tuple[str, str, Path, int], ImportRecord] = {}

    for path, source in sorted(sources.items(), key=lambda item: str(item[0])):
        source_module = _module_name(tsov_root, path)
        source_is_package = path.name == "__init__.py"
        tree = ast.parse(source, filename=str(path))

        for node in ast.walk(tree):
            targets: set[str] = set()

            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in known:
                        targets.add(alias.name)

            elif isinstance(node, ast.ImportFrom):
                base = _resolve_from_base(node, source_module, source_is_package)
                if base is None:
                    continue
                if base in known:
                    targets.add(base)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    child = f"{base}.{alias.name}"
                    if child in known:
                        targets.add(child)

            targets.discard("tsov")
            targets.discard(source_module)
            for target in sorted(targets):
                record = ImportRecord(source_module, target, path, node.lineno)
                records[(source_module, target, path, node.lineno)] = record

    return sorted(
        records.values(),
        key=lambda item: (str(item.path), item.line, item.source_module, item.target_module),
    )


def collect_imports(tsov_root: Path) -> list[ImportRecord]:
    """扫描全部导入，包括延迟导入、TYPE_CHECKING 与所有相对导入。"""

    sources = {
        path: path.read_text(encoding="utf-8-sig")
        for path in _iter_python_files(tsov_root)
    }
    return collect_imports_from_sources(tsov_root, sources)


def _top_level_name(module: str) -> str | None:
    parts = module.split(".")
    if len(parts) < 2 or parts[0] != "tsov":
        return None
    return parts[1]


def find_layer_violations(
    imports: Iterable[ImportRecord],
    layer_by_top_level: Mapping[str, int] = LAYER_BY_TOP_LEVEL,
) -> list[LayerViolation]:
    """返回所有 importer_layer > target_layer 的非法导入。"""

    violations: list[LayerViolation] = []
    for record in imports:
        source_top = _top_level_name(record.source_module)
        target_top = _top_level_name(record.target_module)
        if source_top not in layer_by_top_level or target_top not in layer_by_top_level:
            continue
        source_layer = layer_by_top_level[source_top]
        target_layer = layer_by_top_level[target_top]
        if source_layer > target_layer:
            violations.append(
                LayerViolation(
                    record.path,
                    record.line,
                    record.source_module,
                    record.target_module,
                    source_layer,
                    target_layer,
                )
            )
    return sorted(
        violations,
        key=lambda item: (str(item.path), item.line, item.source_module, item.target_module),
    )


def find_sccs(graph: Mapping[str, Iterable[str]]) -> set[frozenset[str]]:
    """Tarjan 强连通分量；仅返回节点数大于 1 的分量。"""

    nodes = set(graph)
    for targets in graph.values():
        nodes.update(targets)

    next_index = 0
    indices: dict[str, int] = {}
    lowlinks: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: set[frozenset[str]] = set()

    def visit(node: str) -> None:
        nonlocal next_index
        indices[node] = next_index
        lowlinks[node] = next_index
        next_index += 1
        stack.append(node)
        on_stack.add(node)

        for target in graph.get(node, ()):
            if target not in indices:
                visit(target)
                lowlinks[node] = min(lowlinks[node], lowlinks[target])
            elif target in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[target])

        if lowlinks[node] != indices[node]:
            return
        component: list[str] = []
        while True:
            member = stack.pop()
            on_stack.remove(member)
            component.append(member)
            if member == node:
                break
        if len(component) > 1:
            components.add(frozenset(component))

    for node in sorted(nodes):
        if node not in indices:
            visit(node)
    return components


def build_top_level_graph(
    imports: Iterable[ImportRecord],
    top_level_modules: Iterable[str],
) -> dict[str, set[str]]:
    """把子模块导入折叠为顶层图，同一顶层模块内部的边不参与跨包环检测。"""

    graph = {f"tsov.{name}": set() for name in top_level_modules}
    for record in imports:
        source = _top_level_name(record.source_module)
        target = _top_level_name(record.target_module)
        if source is None or target is None or source == target:
            continue
        source_node = f"tsov.{source}"
        target_node = f"tsov.{target}"
        if source_node in graph and target_node in graph:
            graph[source_node].add(target_node)
    return graph


def _is_package_registration_edge(record: ImportRecord) -> bool:
    """豁免包 __init__ 到直属子模块的注册表自导入。"""

    return (
        record.path.name == "__init__.py"
        and record.target_module.rpartition(".")[0] == record.source_module
    )


def build_module_graph(imports: Iterable[ImportRecord]) -> dict[str, set[str]]:
    graph: dict[str, set[str]] = {}
    for record in imports:
        graph.setdefault(record.source_module, set())
        graph.setdefault(record.target_module, set())
        if record.source_module == record.target_module:
            continue
        if _is_package_registration_edge(record):
            continue
        graph[record.source_module].add(record.target_module)
    return graph


def find_intra_package_cycles(graph: Mapping[str, Iterable[str]]) -> set[frozenset[str]]:
    """保留同一顶层包内部的子模块强连通分量。"""

    cycles: set[frozenset[str]] = set()
    for component in find_sccs(graph):
        package_roots = {_top_level_name(node) for node in component}
        if len(package_roots) == 1 and None not in package_roots:
            cycles.add(component)
    return cycles


def check_cycle_ratchet(
    observed: Iterable[frozenset[str]],
    known: Iterable[frozenset[str]] = KNOWN_INTRA_PKG_CYCLES,
) -> tuple[set[frozenset[str]], set[frozenset[str]]]:
    """返回（新增环，已解但仍登记的白名单项）。"""

    observed_set = set(observed)
    known_set = set(known)
    return observed_set - known_set, known_set - observed_set


def find_layer_map_drift(
    disk_modules: Iterable[str],
    layer_by_top_level: Mapping[str, int] = LAYER_BY_TOP_LEVEL,
) -> tuple[set[str], set[str]]:
    """返回（磁盘未归层模块，映射表幽灵模块）。"""

    disk = set(disk_modules)
    mapped = set(layer_by_top_level)
    return disk - mapped, mapped - disk


def extract_arch_doc_modules(doc_text: str) -> set[str]:
    return {match.group(1) for match in ARCH_MODULE_RE.finditer(doc_text)}


def check_arch_doc_sync(
    disk_modules: Iterable[str],
    doc_text: str,
    max_lines: int = 120,
) -> None:
    """双向校验模块地图、必需侧车锚点和行数上限。"""

    disk = set(disk_modules)
    documented = extract_arch_doc_modules(doc_text)
    problems: list[str] = []

    missing_modules = sorted(disk - documented)
    extra_modules = sorted(documented - disk)
    missing_sidecars = sorted(anchor for anchor in REQUIRED_SIDECAR_ANCHORS if anchor not in doc_text)
    line_count = len(doc_text.splitlines())

    if missing_modules:
        problems.append(f"地图漏列顶层模块：{', '.join(missing_modules)}")
    if extra_modules:
        problems.append(f"地图含冗余或幽灵模块：{', '.join(extra_modules)}")
    if missing_sidecars:
        problems.append(f"地图缺少必需侧车锚点：{', '.join(missing_sidecars)}")
    if line_count > max_lines:
        problems.append(f"地图超过行数上限 {max_lines}：实际 {line_count} 行")
    if problems:
        raise AssertionError("；".join(problems))


def test_repository_top_level_modules_are_exactly_layer_mapped() -> None:
    discovered = discover_top_level_modules(TSOV_ROOT)
    missing, ghosts = find_layer_map_drift(discovered)

    assert discovered, "未发现任何 tsov 顶层模块"
    assert not missing, f"磁盘新增但未归层：{sorted(missing)}"
    assert not ghosts, f"映射表残留幽灵模块：{sorted(ghosts)}"
    assert discovered == set(LAYER_BY_TOP_LEVEL)


def test_repository_imports_follow_five_layer_direction() -> None:
    imports = collect_imports(TSOV_ROOT)
    violations = find_layer_violations(imports)

    assert imports, "AST 扫描未收集到任何内部导入"
    assert not violations, "存在反向跨层导入：\n" + "\n".join(map(str, violations))


def test_repository_top_level_modules_are_acyclic() -> None:
    modules = discover_top_level_modules(TSOV_ROOT)
    graph = build_top_level_graph(collect_imports(TSOV_ROOT), modules)
    cycles = find_sccs(graph)

    assert not cycles, f"顶层模块存在循环依赖：{sorted(map(sorted, cycles))}"


def test_repository_intra_package_cycles_match_frozen_ratchet() -> None:
    graph = build_module_graph(collect_imports(TSOV_ROOT))
    observed = find_intra_package_cycles(graph)
    new_cycles, stale_entries = check_cycle_ratchet(observed)

    assert not new_cycles, f"发现未登记包内环：{sorted(map(sorted, new_cycles))}"
    assert not stale_entries, f"白名单已解环但未删除：{sorted(map(sorted, stale_entries))}"


def test_repository_architecture_map_sync_and_line_budget() -> None:
    doc_text = ARCH_DOC.read_text(encoding="utf-8")
    modules = discover_top_level_modules(TSOV_ROOT)
    line_count = len(doc_text.splitlines())

    check_arch_doc_sync(modules, doc_text)
    assert 80 <= line_count <= 120, f"架构地图应为 80～120 行，实际 {line_count} 行"


def test_negative_core_to_host_covers_top_level_delayed_and_type_checking() -> None:
    root = Path("synthetic/tsov")
    sources = {
        root / "__init__.py": "",
        root / "core" / "__init__.py": "from tsov import host\n",
        root / "core" / "late.py": "def load():\n    from tsov.host import project\n",
        root / "core" / "typed.py": (
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from tsov.host import project\n"
        ),
        root / "host" / "__init__.py": "",
        root / "host" / "project.py": "",
    }

    imports = collect_imports_from_sources(root, sources)
    violations = find_layer_violations(imports, {"core": 4, "host": 2})
    message = "\n".join(map(str, violations))

    assert {violation.path.name for violation in violations} >= {"__init__.py", "late.py", "typed.py"}
    assert {violation.target_module for violation in violations} >= {"tsov.host", "tsov.host.project"}
    assert str(root / "core" / "__init__.py") in message
    assert str(root / "core" / "late.py") in message
    assert str(root / "core" / "typed.py") in message
    assert all(violation.source_layer == 4 and violation.target_layer == 2 for violation in violations)


def test_negative_cycle_checks_catch_top_level_new_intra_and_stale_whitelist() -> None:
    root = Path("synthetic/tsov")
    by_package = {
        "a": {"__init__.py": "from tsov import b\n"},
        "b": {"__init__.py": "from tsov import a\n"},
        "cyc": {
            "__init__.py": "from . import one\n",
            "one.py": "from .two import ping\n",
            "two.py": "from .one import ping\n",
        },
    }
    sources = {
        root / package / filename: source
        for package, package_sources in by_package.items()
        for filename, source in package_sources.items()
    }

    imports = collect_imports_from_sources(root, sources)
    top_modules = discover_top_level_modules_from_python_paths(
        path.relative_to(root) for path in sources
    )
    top_graph = build_top_level_graph(imports, top_modules)
    assert find_sccs(top_graph) == {frozenset({"tsov.a", "tsov.b"})}

    intra_cycles = find_intra_package_cycles(build_module_graph(imports))
    observed_cycle = frozenset({"tsov.cyc.one", "tsov.cyc.two"})
    stale_cycle = frozenset({"tsov.old.one", "tsov.old.two"})
    assert observed_cycle in intra_cycles

    new_cycles, stale_entries = check_cycle_ratchet(intra_cycles, {stale_cycle})
    assert observed_cycle in new_cycles
    assert stale_entries == {stale_cycle}


def test_negative_layer_drift_and_non_package_discovery() -> None:
    paths = [
        Path("alpha/__init__.py"),
        Path("assets/readme.txt"),
        Path("output/generated.py"),
        Path("web/static/app.css"),
        Path("__init__.py"),
        Path("_private.py"),
        Path("beta.py"),
    ]

    assert discover_top_level_modules_from_python_paths(paths) == {"alpha", "beta"}

    missing, ghosts = find_layer_map_drift({"alpha", "beta"}, {"alpha": 0, "ghost": 1})
    assert missing == {"beta"}
    assert ghosts == {"ghost"}


def test_negative_architecture_map_rejects_missing_extra_sidecar_and_budget() -> None:
    base_doc = _synthetic_arch_doc({"core", "web"})

    with pytest.raises(AssertionError, match="地图漏列顶层模块.*host"):
        check_arch_doc_sync({"core", "host", "web"}, base_doc)

    extra_doc = _synthetic_arch_doc({"core", "host", "web"})
    with pytest.raises(AssertionError, match="地图含冗余或幽灵模块.*host"):
        check_arch_doc_sync({"core", "web"}, extra_doc)

    sidecar_missing = base_doc.replace("`knowledge/`", "")
    with pytest.raises(AssertionError, match="缺少必需侧车锚点.*knowledge"):
        check_arch_doc_sync({"core", "web"}, sidecar_missing)

    with pytest.raises(AssertionError, match="超过行数上限 120"):
        check_arch_doc_sync({"core", "web"}, base_doc + "\n" * 121)


def _synthetic_arch_doc(modules: Iterable[str]) -> str:
    module_lines = [
        "`tsov/web.py`" if module == "web" else f"`tsov/{module}/`"
        for module in sorted(modules)
    ]
    lines = [
        "# 合成架构地图",
        "",
        *module_lines,
        "",
        *REQUIRED_SIDECAR_ANCHORS,
        "",
    ]
    return "\n".join(lines)
