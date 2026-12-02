"""
test_architectural_boundaries.py
Verifies automated architectural boundary verification and pure functional core isolation via AST inspection.
Codifies the protocol defined in architectural-fitness-testing/SKILL.md.
"""

import ast
from pathlib import Path
import pytest


BANNED_CORE_IMPORTS = {
    "sqlite3",
    "PyQt6",
    "PySide6",
    "tkinter",
    "http.server",
    "socket",
    "urllib",
    "requests",
    "subprocess",
    "aiohttp",
}

BANNED_PURE_IO_IMPORTS = BANNED_CORE_IMPORTS | {"os", "pathlib", "shutil"}

BANNED_SHELL_MODULES = {
    "kardenwort_desk",
    "kardenwort_controller",
    "kardenwort_db",
    "http_server",
}

BANNED_FS_WRITE_CALLS = {
    "open",
    "write_text",
    "write_bytes",
    "remove",
    "unlink",
    "rmdir",
}

PURE_DOMAIN_MODULES = (
    "kardenwort_state_contract",
    "kardenwort_preference_contract",
    "kardenwort_restore_projection",
    "kardenwort_configuration",
    "kardenwort_translation_validation",
    "kardenwort_theme",
    "text_tokenizer",
    "b64util",
)

ROOT_DIR = Path(__file__).resolve().parent.parent


class CircularDependencyError(AssertionError):
    """Raised when the Desk module import graph contains a direct or transitive cycle."""


def _collect_module_imports(filepath: Path):
    with open(filepath, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=str(filepath))

    imported_names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.name)
                imported_names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_names.add(node.module)
                imported_names.add(node.module.split(".")[0])
    return tree, imported_names


def _discover_desk_modules(root_dir: Path) -> list[Path]:
    modules = sorted(root_dir.glob("kardenwort_*.py")) + [
        root_dir / "text_tokenizer.py",
        root_dir / "b64util.py",
    ]
    for module_path in modules:
        assert module_path.exists(), f"Expected Desk module not found at {module_path}"
    return modules


def _build_desk_import_graph(root_dir: Path) -> dict[str, set[str]]:
    modules = _discover_desk_modules(root_dir)
    module_names = {path.stem for path in modules}
    graph: dict[str, set[str]] = {}
    for path in modules:
        _, imports = _collect_module_imports(path)
        graph[path.stem] = imports & module_names
    return graph


def _assert_acyclic_import_graph(graph: dict[str, set[str]]) -> None:
    color: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=visited
    stack: list[str] = []

    def dfs(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for neighbor in sorted(graph.get(node, ())):
            state = color.get(neighbor, 0)
            if state == 1:
                cycle_start = stack.index(neighbor)
                cycle = stack[cycle_start:] + [neighbor]
                raise CircularDependencyError(
                    "Circular dependency detected: " + " -> ".join(cycle)
                )
            if state == 0:
                dfs(neighbor)
        stack.pop()
        color[node] = 2

    for module_name in sorted(graph):
        if color.get(module_name, 0) == 0:
            dfs(module_name)


def test_text_tokenizer_is_pure_functional_core():
    """
    Verifies that text_tokenizer.py is an isolated, pure functional core with zero I/O imports.
    """
    tokenizer_path = ROOT_DIR / "text_tokenizer.py"
    assert tokenizer_path.exists(), f"text_tokenizer.py not found at {tokenizer_path}"

    _, imports = _collect_module_imports(tokenizer_path)

    # 1. Assert zero banned I/O, UI, network, or DB imports
    violations = imports.intersection(BANNED_CORE_IMPORTS)
    assert not violations, f"Illegal I/O or UI imports detected in pure text_tokenizer core: {violations}"

    # 2. Assert zero backward dependencies on outer imperative shell modules
    shell_violations = imports.intersection(BANNED_SHELL_MODULES)
    assert not shell_violations, f"text_tokenizer imports outer shell modules: {shell_violations}"


def test_b64util_is_pure_utility():
    """
    Verifies that b64util.py contains zero database, UI, or networking imports.
    """
    b64_path = ROOT_DIR / "b64util.py"
    if b64_path.exists():
        _, imports = _collect_module_imports(b64_path)
        violations = imports.intersection(BANNED_CORE_IMPORTS)
        assert not violations, f"Illegal imports in b64util: {violations}"


@pytest.mark.parametrize("module_name", PURE_DOMAIN_MODULES)
def test_pure_domain_and_contract_modules_have_no_io_or_shell_imports(module_name):
    """
    Verifies via AST inspection across all pure domain and contract modules that none
    import database, UI, HTTP, or filesystem write primitives or outer shell modules.
    """
    module_path = ROOT_DIR / f"{module_name}.py"
    assert module_path.exists(), f"Pure domain module not found: {module_path}"

    tree, imports = _collect_module_imports(module_path)

    banned_imports = imports & BANNED_PURE_IO_IMPORTS
    assert not banned_imports, f"Illegal I/O or UI imports in {module_name}: {sorted(banned_imports)}"

    shell_imports = imports & BANNED_SHELL_MODULES
    assert not shell_imports, f"Pure module {module_name} imports shell modules: {sorted(shell_imports)}"

    fs_write_calls = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "open":
                fs_write_calls.add("open")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in BANNED_FS_WRITE_CALLS - {"open"}:
                fs_write_calls.add(node.func.attr)
    assert not fs_write_calls, f"Forbidden filesystem write call(s) in {module_name}: {sorted(fs_write_calls)}"


def test_pure_linguistic_functions_have_no_db_or_io_nodes():
    """
    Verifies via AST inspection that pure linguistic helper functions in kardenwort_desk.py
    contain zero database executions, cursor queries, or socket I/O.
    """
    desk_path = ROOT_DIR / "kardenwort_desk.py"
    with open(desk_path, "r", encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=str(desk_path))

    pure_func_names = {
        "format_lemma_article_tooltip",
        "format_pos_tooltip",
        "format_gender_tooltip",
        "format_gender_badge",
        "format_classification_tooltip",
        "aggregate_sequential_distinct",
        "sort_pos_tags",
        "normalize_pos_tag",
        "sanitize_bracketed_field",
    }

    found_funcs = set()
    banned_call_patterns = {"execute", "cursor", "connect", "urlopen", "get_connection"}

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in pure_func_names:
                found_funcs.add(node.name)
                # Walk statements inside the function body
                for child in ast.walk(node):
                    if isinstance(child, ast.Call):
                        if isinstance(child.func, ast.Attribute):
                            assert child.func.attr not in banned_call_patterns, (
                                f"Pure function '{node.name}' calls forbidden I/O method '{child.func.attr}'"
                            )

    assert pure_func_names.issubset(found_funcs), (
        f"Missing expected pure linguistic functions: {pure_func_names - found_funcs}"
    )


def test_dependency_acyclicity():
    """
    Verifies acyclic dependency flow between database, controller, and tokenizer layers.
    text_tokenizer must never import kardenwort_db, and kardenwort_db must not import kardenwort_controller.
    """
    db_path = ROOT_DIR / "kardenwort_db.py"
    _, db_imports = _collect_module_imports(db_path)
    assert "kardenwort_controller" not in db_imports, "Circular dependency: kardenwort_db imports kardenwort_controller"
    assert "kardenwort_desk" not in db_imports, "Circular dependency: kardenwort_db imports kardenwort_desk"


def test_full_desk_module_dependency_graph_is_acyclic():
    """
    Builds the full AST import graph across all top-level Desk Python modules
    (kardenwort_*.py, text_tokenizer.py, b64util.py) and enforces strict acyclicity.
    """
    graph = _build_desk_import_graph(ROOT_DIR)
    assert len(graph) >= 30, f"Unexpectedly small Desk module graph: {sorted(graph)}"
    assert {
        "kardenwort_desk",
        "kardenwort_controller",
        "kardenwort_db",
        "text_tokenizer",
        "b64util",
    }.issubset(graph.keys())
    _assert_acyclic_import_graph(graph)


def test_cycle_detector_raises_circular_dependency_error():
    """
    Verifies that _assert_acyclic_import_graph detects direct and transitive cycles
    and raises CircularDependencyError.
    """
    with pytest.raises(CircularDependencyError, match=r"a -> b -> a"):
        _assert_acyclic_import_graph({"a": {"b"}, "b": {"a"}})
    with pytest.raises(CircularDependencyError, match=r"a -> b -> c -> a"):
        _assert_acyclic_import_graph({"a": {"b"}, "b": {"c"}, "c": {"a"}})


def _calls_dispatch_single_provider(node: ast.AST) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Name) and func.id == "dispatch_single_provider":
                return True
            if isinstance(func, ast.Attribute) and func.attr == "dispatch_single_provider":
                return True
    return False


def _handler_catches_type_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return False
    return any(isinstance(n, ast.Name) and n.id == "TypeError" for n in ast.walk(handler.type))


def _handler_references_task_type(handler: ast.ExceptHandler) -> bool:
    return any(
        isinstance(n, ast.Constant) and n.value == "task_type"
        for n in ast.walk(handler)
    )


def test_no_dispatch_single_provider_typeerror_shim_in_production():
    """
    Verifies zero TypeError compatibility shims wrapping dispatch_single_provider
    for stale test mocks remain in kardenwort_desk.py.
    """
    desk_path = ROOT_DIR / "kardenwort_desk.py"
    tree = ast.parse(desk_path.read_text(encoding="utf-8"), filename=str(desk_path))

    shim_lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and any(_calls_dispatch_single_provider(stmt) for stmt in node.body):
            for handler in node.handlers:
                if _handler_catches_type_error(handler) and (
                    _handler_references_task_type(handler) or _calls_dispatch_single_provider(handler)
                ):
                    shim_lines.append(handler.lineno)

    assert shim_lines == [], (
        f"Found production TypeError shim around dispatch_single_provider at line(s): {shim_lines}"
    )
