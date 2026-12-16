"""Consolidated session-cached static architectural fitness and contract suite (E0)."""
from __future__ import annotations

import ast
import concurrent.futures
import configparser
import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path

import jsonschema
import pytest

import kardenwort_desk as desk
from tests.static import CANONICAL_TEST_MANIFEST, FROZEN_LEGACY_TEST_FILES
from tests.static.conftest import AstParseCache, format_violation


class CircularDependencyError(AssertionError):
    """Raised when the Desk top-level module import graph contains a cycle."""


BANNED_CORE_IMPORTS = frozenset({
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
})
BANNED_PURE_IO_IMPORTS = BANNED_CORE_IMPORTS | frozenset({"os", "pathlib", "shutil"})
BANNED_SHELL_MODULES = frozenset({
    "kardenwort_desk",
    "kardenwort_controller",
    "kardenwort_db",
    "http_server",
})
BANNED_FS_WRITE_CALLS = frozenset({"open", "write_text", "write_bytes", "remove", "unlink", "rmdir"})
BANNED_DYNAMIC_CALLS = frozenset({"open", "exec", "eval", "__import__"})
BANNED_IO_ATTR_CALLS = frozenset({"execute", "cursor", "connect", "urlopen", "get_connection"})

PURE_DOMAIN_MODULES = (
    "kardenwort_state_contract",
    "kardenwort_preference_contract",
    "kardenwort_restore_projection",
    "kardenwort_configuration",
    "kardenwort_isolation",
    "kardenwort_translation_validation",
    "kardenwort_theme",
    "kardenwort_lookup_flow",
    "kardenwort_lemma_routing",
    "kardenwort_controller_routes",
    "text_tokenizer",
    "b64util",
)
EXTRACTED_PURE_BOUNDARY_MODULES = (
    "kardenwort_alignment",
    "kardenwort_grammar",
    "kardenwort_reword",
    "kardenwort_provider_diagnostics",
    "kardenwort_provider_state",
    "kardenwort_progressive_completion",
    "kardenwort_extraction",
    "kardenwort_enrichment",
)
PURE_DESK_LINGUISTIC_FUNCS = frozenset({
    "format_lemma_article_tooltip",
    "format_pos_tooltip",
    "format_gender_tooltip",
    "format_gender_badge",
    "format_classification_tooltip",
    "aggregate_sequential_distinct",
    "sort_pos_tags",
    "normalize_pos_tag",
    "sanitize_bracketed_field",
})
BOUNDED_EXTRACTED_MODULES = (
    "b64util",
    "http_server",
    "kardenwort_alignment",
    "kardenwort_assets",
    "kardenwort_audio",
    "kardenwort_audio_runtime",
    "kardenwort_audio_windows",
    "kardenwort_client_views",
    "kardenwort_configuration",
    "kardenwort_controller_lifetime",
    "kardenwort_controller_routes",
    "kardenwort_delivery",
    "kardenwort_enrichment",
    "kardenwort_events",
    "kardenwort_extraction",
    "kardenwort_grammar",
    "kardenwort_isolation",
    "kardenwort_lemma_routing",
    "kardenwort_lookup_flow",
    "kardenwort_preference_contract",
    "kardenwort_preferences",
    "kardenwort_progressive_completion",
    "kardenwort_progressive_context",
    "kardenwort_provider_diagnostics",
    "kardenwort_provider_state",
    "kardenwort_render_preparation",
    "kardenwort_restore_projection",
    "kardenwort_reword",
    "kardenwort_sqlite_preferences",
    "kardenwort_state_backup",
    "kardenwort_state_contract",
    "kardenwort_state_http",
    "kardenwort_state_runtime",
    "kardenwort_theme",
    "kardenwort_translation_validation",
    "kardenwort_unresolved_work",
)
GOVERNED_SHELL_SLICES: dict[str, frozenset[str]] = {
    "kardenwort_db.py": frozenset({
        "get_connection",
        "_configure_connection",
        "_apply_migration",
        "_wal_size",
    }),
    "kardenwort_desk.py": frozenset({
        "enrich_session_intellifiller",
        "sqlite_provider_database",
        "storage_backend_setting",
        "_translation_stage_error",
        "require_import_lemma",
        "persist_retext",
        "query_intellifiller_server",
        "_dispatch_intellifiller_request",
        "_parse_lemma_batch_size",
        "_load_optional_anki_mapping",
        "_parse_hover_highlight_config",
        "run_lookup_flow",
        "translate_lemmas_fast_path",
        "_lookup_row_coord",
        "_lookup_resolve_config_options",
        "_lookup_fetch_sentence_translations",
        "_lookup_try_restore_cached",
        "_lookup_acquire_working_rows",
        "_record_wordfill_changes",
        "_lookup_apply_wordfill_for_lemma",
        "_lookup_apply_wordfill",
        "_lookup_persist_sentence_stage",
        "_lookup_translate_missing_lemmas",
        "_lookup_save_session_checked",
        "_lookup_run_enrichment_and_save",
        "_fast_path_check_ips",
        "_fast_path_is_cooled",
        "_fast_path_is_host_offline",
        "_fast_path_call_translate_text",
        "_fast_path_retry_legacy_translate_text",
        "_fast_path_record_failure",
        "_fast_path_handle_tier_exception",
        "_fast_path_try_single_candidate",
        "_fast_path_advance_single_index",
        "_fast_path_try_terminal_argos",
        "_fast_path_finalize_single_failure",
        "_fast_path_translate_single",
        "_fast_path_fill_aligned_parts",
        "_fast_path_try_tier0_semicolon",
        "_fast_path_try_tier1_numbered",
        "_fast_path_try_tier2_newline",
        "_fast_path_run_tier3_concurrent",
        "_fast_path_run_chunked",
        "_fast_path_apply_offline_precheck",
        "_fast_path_resolve_initial_provider",
        "_fast_path_run_batch_tiers",
    }),
    "kardenwort_controller.py": frozenset({
        "_dispatch_route",
        "_resolve_render_flow_fn",
        "_state_request",
        "committed_delivery",
        "_execute_enrich_lemma",
        "_prepare_sqlite_retry_text",
        "_commit_sqlite_retry",
        "_reword_failure",
        "_reword_secrets",
        "_reword_sources",
        "_reword_skip",
        "_reword_has_lemmas",
        "_build_translation_sidecar_args",
        "_parse_positive_int_option",
        "_parse_non_negative_float_option",
        "_parse_bool_option",
        "run_controller",
        "_controller_binding",
        "_initialize_controller",
        "_controller_cleanup",
        "_controller_runtime",
        "_start_monitor",
        "_supervision_loop",
        "_supervise_service",
        "spawn_service",
        "_reuse_healthy_service",
        "_service_script_available",
        "_launch_service",
        "_create_service_process",
        "_await_service_health",
        "_join_monitor",
        "_stop_services",
        "_finish_progressive_task",
        "stop",
        "shutdown",
        "close",
        "retext_session",
        "_persist_retext_updates",
        "_retext_memo",
        "_retext_path",
        "_prepare_legacy_retext",
        "_retext_maps",
        "_persist_retext_rows",
        "_cache_retext_result",
        "_read_retext_sentences",
        "_read_retext_source",
        "_retext_providers",
        "_translate_retext",
        "_align_retext",
        "_publish_retext_result",
    }),
}

SQL_TABLE_AUDIT_MODULES = (
    "kardenwort_db.py",
    "kardenwort_sqlite_preferences.py",
    "kardenwort_client_views.py",
    "kardenwort_save_receipts.py",
)
CORE_REQUIRED_SQLITE_TABLES = frozenset({
    "sessions",
    "sentences",
    "words",
    "projects",
    "project_sessions",
    "overview_selections",
    "save_receipts",
    "preferences",
    "client_view_state",
    "session_provider_state",
})
CANONICAL_HYGIENE_TIERS = ("unit", "integration", "e2e", "ahk")
INTERNAL_DB_MOCK_TARGETS = (
    "KardenwortDB",
    "SqliteStorageAdapter",
    "kardenwort_db",
    "sqlite3",
    "StorageRouter",
)
MOCK_CALL_NAMES = frozenset({"patch", "MagicMock", "Mock", "AsyncMock"})
COMPILER_COUPLING_MARKERS = (
    "@ts-check",
    "@ts-ignore",
    "@ts-nocheck",
    "<reference path=",
    "@type ",
    "import('",
    'import("',
)
REMEDIATED_FAIL_FAST_FUNCTIONS: dict[str, frozenset[str]] = {
    "kardenwort_controller.py": frozenset({
        "_build_translation_sidecar_args",
        "_parse_positive_int_option",
        "_parse_non_negative_float_option",
        "_parse_bool_option",
        "_setup_service_definitions",
        "create_session",
    }),
    "kardenwort_desk.py": frozenset({
        "record_session_active_provider",
        "get_session_active_providers",
        "_parse_lemma_batch_size",
        "translate_lemmas_fast_path",
        "_load_optional_anki_mapping",
        "execute_export",
        "execute_selected_pipeline",
        "cmd_reprocess_worker",
        "cross_pollinate_from_siblings",
    }),
}

_DRAFT_2020_12_URI = "https://json-schema.org/draft/2020-12/schema"
_FSM_SCHEMA_URI = "https://kardenwort.dev/schemas/fsm/v1"
_ERR_LITERAL_RE = re.compile(r"\bERR_[A-Z0-9_]+\b")
_MIGRATION_PREFIX_RE = re.compile(r"^(\d+)")
_SQL_STATEMENT_RE = re.compile(
    r"\b(?:SELECT|INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE|DELETE\s+FROM|CREATE\s+TABLE)\b",
    re.I,
)
_SQL_CTE_RE = re.compile(
    r"\b(?:WITH(?:\s+RECURSIVE)?|,)\s+([a-z_][a-z0-9_]*)\s*(?:\([^)]*\))?\s*AS\s*\(",
    re.I,
)
_SQL_TABLE_RE = re.compile(r'\b(?:FROM|INTO|UPDATE|JOIN)\s+["`]?([a-z_][a-z0-9_]*)["`]?', re.I)
_SQL_IGNORED_TOKENS = frozenset({"select", "values", "set", "where", "overview_selections_new"})


def _extract_node_imports(node: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(node, ast.Import):
        for alias in node.names:
            names.add(alias.name)
            names.add(alias.name.split(".")[0])
    elif isinstance(node, ast.ImportFrom) and node.module:
        names.add(node.module)
        names.add(node.module.split(".")[0])
    return names


def _collect_imports(tree: ast.AST) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        imported.update(_extract_node_imports(node))
    return imported


def _collect_call_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    direct: set[str] = set()
    attrs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                direct.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                attrs.add(node.func.attr)
    return direct, attrs


def _cyclomatic_complexity(node: ast.AST) -> int:
    count = 1
    for child in ast.walk(node):
        count += isinstance(child, (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.IfExp))
        if isinstance(child, ast.BoolOp):
            count += len(child.values) - 1
        if isinstance(child, ast.comprehension):
            count += 1 + len(child.ifs)
    return count


def _module_functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _dfs_cycle(node: str, graph: dict[str, set[str]], color: dict[str, int], stack: list[str]) -> None:
    color[node] = 1
    stack.append(node)
    for neighbor in sorted(graph.get(node, ())):
        state = color.get(neighbor, 0)
        if state == 1:
            cycle = " -> ".join(stack[stack.index(neighbor):] + [neighbor])
            raise CircularDependencyError(
                format_violation(
                    rule="Top-level Desk Python modules MUST form a strictly acyclic dependency graph.",
                    because=f"Circular import cycle detected: {cycle}.",
                    fix="Break the cycle by extracting shared pure contracts into an inward leaf module.",
                )
            )
        if state == 0:
            _dfs_cycle(neighbor, graph, color, stack)
    stack.pop()
    color[node] = 2


def _assert_acyclic_graph(graph: dict[str, set[str]]) -> None:
    color: dict[str, int] = {}
    stack: list[str] = []
    for module_name in sorted(graph):
        if color.get(module_name, 0) == 0:
            _dfs_cycle(module_name, graph, color, stack)


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    doc_ids: set[int] = set()
    scoped = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        body = getattr(node, "body", None) if isinstance(node, scoped) else None
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            if isinstance(body[0].value.value, str):
                doc_ids.add(id(body[0].value))
    return doc_ids


def _joined_str_text(node: ast.JoinedStr) -> str:
    parts = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
    return " ".join(parts)


def _joined_str_child_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            ids.update(id(val) for val in node.values)
    return ids


def _iter_non_doc_strings(tree: ast.AST) -> list[str]:
    excluded = _docstring_node_ids(tree) | _joined_str_child_ids(tree)
    strings: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            strings.append(_joined_str_text(node))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in excluded:
            strings.append(node.value)
    return strings


def _tables_in_sql_text(text: str) -> set[str]:
    ctes = {match.lower() for match in _SQL_CTE_RE.findall(text)}
    excluded = ctes | _SQL_IGNORED_TOKENS
    return {
        low
        for table in _SQL_TABLE_RE.findall(text)
        for low in (table.lower(),)
        if low not in excluded and not low.startswith("sqlite_")
    }


def _extract_sql_tables(tree: ast.AST) -> set[str]:
    tables: set[str] = set()
    for text in _iter_non_doc_strings(tree):
        if _SQL_STATEMENT_RE.search(text):
            tables.update(_tables_in_sql_text(text))
    return tables


def _migration_sort_key(path: Path) -> tuple[int, int, str]:
    match = _MIGRATION_PREFIX_RE.match(path.name)
    if match:
        return (0, int(match.group(1)), path.name)
    return (1, 0, path.name)


def _calls_symbol(node: ast.AST, symbol: str) -> bool:
    direct, attrs = _collect_call_names(node)
    return symbol in direct or symbol in attrs


def _handler_catches_type_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return False
    return any(isinstance(n, ast.Name) and n.id == "TypeError" for n in ast.walk(handler.type))


def _handler_mentions_task_type(handler: ast.ExceptHandler) -> bool:
    return any(isinstance(n, ast.Constant) and n.value == "task_type" for n in ast.walk(handler))


def _is_dispatch_shim_handler(handler: ast.ExceptHandler) -> bool:
    if not _handler_catches_type_error(handler):
        return False
    return _handler_mentions_task_type(handler) or _calls_symbol(handler, "dispatch_single_provider")


def _run_node_check(js_path: Path) -> tuple[Path, int, str]:
    result = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, timeout=15)
    return js_path, result.returncode, result.stderr.strip()


def _is_time_sleep_attr(func: ast.Attribute) -> bool:
    return func.attr == "sleep" and isinstance(func.value, ast.Name) and func.value.id == "time"


def _call_is_sleep_or_timeout(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        if func.attr == "wait_for_timeout":
            return "wait_for_timeout"
        return "time.sleep" if _is_time_sleep_attr(func) else None
    if isinstance(func, ast.Name) and func.id == "sleep":
        return "sleep"
    return None


def _call_target_label(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return None


def _call_arg_text(node: ast.Call) -> str:
    parts: list[str] = []
    for arg in node.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            parts.append(arg.value)
        elif isinstance(arg, ast.Name):
            parts.append(arg.id)
    return " ".join(parts)


def _call_mocks_internal_db(node: ast.Call) -> str | None:
    if _call_target_label(node) not in {"patch", "object", "setattr"}:
        return None
    combined = _call_arg_text(node)
    for forbidden in INTERNAL_DB_MOCK_TARGETS:
        if forbidden in combined:
            return forbidden
    return None


def _count_function_mocks(func: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    total = 0
    for node in ast.walk(func):
        if isinstance(node, ast.Call) and _call_target_label(node) in MOCK_CALL_NAMES:
            total += 1
    return total


def _audit_call_issues(tree: ast.Module, label: str) -> list[str]:
    issues: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        sleep_hit = _call_is_sleep_or_timeout(node)
        if sleep_hit:
            issues.append(f"{label}:{node.lineno} forbidden {sleep_hit}()")
        db_hit = _call_mocks_internal_db(node)
        if db_hit:
            issues.append(f"{label}:{node.lineno} forbidden internal DB mock targeting {db_hit}")
    return issues


def _audit_canonical_test_tree(tree: ast.Module, label: str) -> list[str]:
    issues = _audit_call_issues(tree, label)
    for func in _module_functions(tree):
        if func.name.startswith("test_") and _count_function_mocks(func) > 3:
            count = _count_function_mocks(func)
            issues.append(f"{label}:{func.lineno} {func.name} uses {count} mocks (> 3 limit)")
    return issues


def _write_temp_template_config(repo_root: Path, tmp_path: Path) -> Path:
    cfg = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    cfg.read(repo_root / "config.ini.template", encoding="utf-8-sig")
    if cfg.has_section("environment"):
        for key in list(cfg["environment"].keys()):
            cfg.set("environment", key, str(tmp_path))
    mapping = tmp_path / "anki-mapping.ini"
    mapping.write_text("", encoding="utf-8")
    cfg.set("settings", "anki_mapping_file", str(mapping))
    target = tmp_path / "template_copy.ini"
    with target.open("w", encoding="utf-8") as handle:
        cfg.write(handle)
    return target


def _write_minimal_empty_defaults_config(tmp_path: Path) -> Path:
    mapping = tmp_path / "minimal-anki-mapping.ini"
    mapping.write_text("", encoding="utf-8")
    target = tmp_path / "minimal.ini"
    target.write_text(f"[settings]\nanki_mapping_file = {mapping}\n", encoding="utf-8")
    return target


def _validate_fsm_schema_document(data: dict, rel: str) -> None:
    assert "version" in data and "domain" in data, format_violation(
        rule="FSM JSON contract tables MUST declare 'version' and 'domain'.",
        because=f"{rel} is missing required top-level FSM metadata.",
        fix=f"Restore 'version' and 'domain' fields in {rel}.",
    )
    if data["domain"] == "backend_dispatch":
        required = {"strategies", "routing_table"}
    else:
        required = {"initial_state", "states", "events", "transitions"}
    missing = sorted(required - set(data))
    assert not missing, format_violation(
        rule="FSM JSON contract tables MUST declare complete state/transition tables.",
        because=f"{rel} is missing required keys: {missing}.",
        fix=f"Add missing FSM keys {missing} to {rel}.",
    )


def _check_pure_module(ast_cache: AstParseCache, path: Path, banned_imports: frozenset[str]) -> list[str]:
    tree = ast_cache.parse(path)
    imports = _collect_imports(tree)
    direct_calls, attr_calls = _collect_call_names(tree)
    issues: list[str] = []
    bad_io = sorted(imports & banned_imports)
    if bad_io:
        issues.append(f"{path.name}: banned I/O imports {bad_io}")
    bad_shell = sorted(imports & BANNED_SHELL_MODULES)
    if bad_shell:
        issues.append(f"{path.name}: shell imports {bad_shell}")
    bad_calls = sorted((direct_calls & BANNED_DYNAMIC_CALLS) | (attr_calls & (BANNED_FS_WRITE_CALLS - {"open"})))
    if bad_calls:
        issues.append(f"{path.name}: forbidden calls {bad_calls}")
    return issues


def test_pure_domain_and_core_modules_have_no_io_or_shell_imports(ast_cache: AstParseCache, repo_root: Path) -> None:
    violations: list[str] = []
    for name in PURE_DOMAIN_MODULES:
        violations.extend(_check_pure_module(ast_cache, repo_root / f"{name}.py", BANNED_PURE_IO_IMPORTS))
    for name in EXTRACTED_PURE_BOUNDARY_MODULES:
        violations.extend(_check_pure_module(ast_cache, repo_root / f"{name}.py", BANNED_CORE_IMPORTS))
    assert not violations, format_violation(
        rule="Pure functional core and contract modules MUST NOT import I/O, UI, DB, network, or shell modules.",
        because="; ".join(violations),
        fix="Move I/O or shell coordination out of the pure module into an imperative shell adapter.",
    )


def test_pure_linguistic_functions_in_desk_have_no_db_or_io_calls(ast_cache: AstParseCache, repo_root: Path) -> None:
    tree = ast_cache.parse(repo_root / "kardenwort_desk.py")
    found: set[str] = set()
    violations: list[str] = []
    for func in _module_functions(tree):
        if func.name in PURE_DESK_LINGUISTIC_FUNCS:
            found.add(func.name)
            _, attrs = _collect_call_names(func)
            illegal = sorted(attrs & BANNED_IO_ATTR_CALLS)
            if illegal:
                violations.append(f"{func.name}: {illegal}")
    missing = sorted(PURE_DESK_LINGUISTIC_FUNCS - found)
    assert not missing and not violations, format_violation(
        rule="Pure linguistic helpers in kardenwort_desk.py MUST remain present and free of DB/network calls.",
        because=f"missing={missing}, violations={violations}",
        fix="Keep linguistic formatting/sorting helpers pure and pass fetched data in as plain arguments.",
    )


def test_no_dispatch_single_provider_typeerror_shim_in_desk(ast_cache: AstParseCache, repo_root: Path) -> None:
    tree = ast_cache.parse(repo_root / "kardenwort_desk.py")
    shim_lines = [
        handler.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Try) and any(_calls_symbol(stmt, "dispatch_single_provider") for stmt in node.body)
        for handler in node.handlers
        if _is_dispatch_shim_handler(handler)
    ]
    assert not shim_lines, format_violation(
        rule="Production code MUST NOT wrap dispatch_single_provider in TypeError fallback shims.",
        because=f"Found TypeError shim handler(s) in kardenwort_desk.py at line(s): {shim_lines}.",
        fix="Update callers/tests to the canonical dispatch_single_provider signature and remove the shim.",
    )


def test_full_desk_module_dependency_graph_is_acyclic(ast_cache: AstParseCache, repo_root: Path) -> None:
    paths = ast_cache.desk_module_paths()
    module_names = {p.stem for p in paths}
    graph = {p.stem: _collect_imports(ast_cache.parse(p)) & module_names for p in paths}
    assert len(graph) >= 35, format_violation(
        rule="Top-level Desk module dependency graph MUST cover all Desk modules.",
        because=f"Only discovered {len(graph)} top-level Desk modules in {repo_root}.",
        fix="Verify top-level kardenwort_*.py, text_tokenizer.py, b64util.py, and http_server.py exist.",
    )
    _assert_acyclic_graph(graph)


def test_cycle_detector_raises_circular_dependency_error() -> None:
    with pytest.raises(CircularDependencyError, match=r"a -> b -> a"):
        _assert_acyclic_graph({"a": {"b"}, "b": {"a"}})
    with pytest.raises(CircularDependencyError, match=r"a -> b -> c -> a"):
        _assert_acyclic_graph({"a": {"b"}, "b": {"c"}, "c": {"a"}})


def test_extracted_modules_meet_cyclomatic_complexity_ceiling(ast_cache: AstParseCache, repo_root: Path) -> None:
    violations: list[str] = []
    for name in BOUNDED_EXTRACTED_MODULES:
        tree = ast_cache.parse(repo_root / f"{name}.py")
        for func in _module_functions(tree):
            score = _cyclomatic_complexity(func)
            if score > 7:
                violations.append(f"{name}.py:{func.name}={score}")
    assert not violations, format_violation(
        rule="All extracted Desk modules MUST keep every function at cyclomatic complexity CC <= 7.",
        because=f"Complexity ceiling exceeded: {violations}.",
        fix="Extract cohesive pure helper functions or use table-driven dispatch to reduce CC to <= 7.",
    )


def _check_slice_file(
    ast_cache: AstParseCache,
    repo_root: Path,
    filename: str,
    expected_names: frozenset[str],
) -> tuple[list[str], list[str]]:
    tree = ast_cache.parse(repo_root / filename)
    measured = {f.name: _cyclomatic_complexity(f) for f in _module_functions(tree) if f.name in expected_names}
    missing = [f"{filename}:{name}" for name in sorted(expected_names - set(measured))]
    over = [f"{filename}:{name}={score}" for name, score in sorted(measured.items()) if score > 7]
    return missing, over


def test_governed_shell_slices_meet_cyclomatic_complexity_ceiling(ast_cache: AstParseCache, repo_root: Path) -> None:
    missing: list[str] = []
    violations: list[str] = []
    for filename, expected_names in GOVERNED_SHELL_SLICES.items():
        file_missing, file_over = _check_slice_file(ast_cache, repo_root, filename, expected_names)
        missing.extend(file_missing)
        violations.extend(file_over)
    assert not missing and not violations, format_violation(
        rule="Governed shell slice functions MUST remain present and at cyclomatic complexity CC <= 7.",
        because=f"missing={missing}, over_ceiling={violations}.",
        fix="Decompose branching inside governed shell helpers into pure helpers with CC <= 7.",
    )


def test_sqlite_migrations_integrity_and_table_parity(ast_cache: AstParseCache, repo_root: Path) -> None:
    migration_files = sorted((repo_root / "schemas" / "migrations").glob("*.sql"), key=_migration_sort_key)
    assert len(migration_files) >= 17, format_violation(
        rule="SQLite migration directory MUST contain all canonical forward-only SQL migrations.",
        because=f"Found only {len(migration_files)} migration files under schemas/migrations/.",
        fix="Restore missing SQL migration files under schemas/migrations/.",
    )
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        for sql_file in migration_files:
            try:
                conn.executescript(sql_file.read_text(encoding="utf-8"))
            except sqlite3.Error as exc:
                pytest.fail(
                    format_violation(
                        rule="All schemas/migrations/*.sql MUST apply cleanly to an empty SQLite database.",
                        because=f"Migration {sql_file.name} raised sqlite3.Error: {exc}.",
                        fix=f"Fix SQL DDL/DML syntax or dependency ordering in schemas/migrations/{sql_file.name}.",
                    )
                )
        integrity = conn.execute("PRAGMA integrity_check;").fetchall()
        fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
        migrated_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
            ).fetchall()
        }
    finally:
        conn.close()

    assert integrity == [("ok",)] and not fk_errors, format_violation(
        rule="Migrated in-memory SQLite schema MUST pass PRAGMA integrity_check and foreign_key_check.",
        because=f"integrity_check={integrity}, foreign_key_check={fk_errors}.",
        fix="Inspect foreign-key constraints and table definitions in schemas/migrations/*.sql.",
    )
    referenced_tables: set[str] = set()
    for mod_name in SQL_TABLE_AUDIT_MODULES:
        referenced_tables.update(_extract_sql_tables(ast_cache.parse(repo_root / mod_name)))
    missing_tables = sorted((referenced_tables | CORE_REQUIRED_SQLITE_TABLES) - migrated_tables)
    assert not missing_tables, format_violation(
        rule="Every SQLite table referenced by DB/state modules MUST exist after applying schemas/migrations/*.sql.",
        because=f"Tables referenced in Python but absent from migrated schema: {missing_tables}.",
        fix="Add a forward-only SQL migration creating the missing table(s) or fix the table name typo.",
    )


def test_all_json_schemas_are_valid(repo_root: Path) -> None:
    schema_files = sorted((repo_root / "schemas").rglob("*.json"))
    assert len(schema_files) >= 11, format_violation(
        rule="schemas/ MUST contain all canonical JSON contract schemas.",
        because=f"Only discovered {len(schema_files)} JSON files under schemas/.",
        fix="Verify schemas/config, schemas/fsm, schemas/ipc, and schemas/error_catalog.json exist.",
    )
    for path in schema_files:
        rel = path.relative_to(repo_root).as_posix()
        data = json.loads(path.read_text(encoding="utf-8"))
        schema_uri = data.get("$schema")
        if schema_uri == _DRAFT_2020_12_URI:
            jsonschema.Draft202012Validator.check_schema(data)
        elif schema_uri == _FSM_SCHEMA_URI:
            _validate_fsm_schema_document(data, rel)
        else:
            pytest.fail(
                format_violation(
                    rule="Every schemas/**/*.json file MUST declare a recognized $schema URI.",
                    because=f"{rel} declares unrecognized $schema={schema_uri!r}.",
                    fix=f"Use {_DRAFT_2020_12_URI!r} or {_FSM_SCHEMA_URI!r} in {rel}.",
                )
            )


def test_error_catalog_and_production_err_literal_parity(ast_cache: AstParseCache, repo_root: Path) -> None:
    catalog_path = repo_root / "schemas" / "error_catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(catalog).validate(
        {"version": catalog["version"], "error_codes": catalog["error_codes"]}
    )
    code_list = [entry["code"] for entry in catalog["error_codes"]]
    assert len(code_list) == len(set(code_list)), format_violation(
        rule="schemas/error_catalog.json MUST NOT contain duplicate error codes.",
        because=f"Detected duplicate entries among {len(code_list)} catalog codes.",
        fix="Deduplicate error_codes entries in schemas/error_catalog.json.",
    )
    catalog_codes = set(code_list)
    enum_codes = {member.value for member in desk.ErrorCode}
    assert catalog_codes == enum_codes == set(desk._VALID_ERROR_CODES), format_violation(
        rule="schemas/error_catalog.json, ErrorCode enum, and _VALID_ERROR_CODES MUST stay 1:1 synchronized.",
        because=(
            f"catalog_only={sorted(catalog_codes - enum_codes)}, "
            f"enum_only={sorted(enum_codes - catalog_codes)}, "
            f"frozenset_diff={sorted(enum_codes ^ set(desk._VALID_ERROR_CODES))}."
        ),
        fix="Synchronize schemas/error_catalog.json and kardenwort_desk.ErrorCode.",
    )
    emitted: set[str] = set()
    for mod_path in ast_cache.desk_module_paths():
        for text in _iter_non_doc_strings(ast_cache.parse(mod_path)):
            emitted.update(_ERR_LITERAL_RE.findall(text))
    unregistered = sorted(emitted - catalog_codes)
    assert not unregistered, format_violation(
        rule="Every ERR_* string literal emitted by production Desk modules MUST be registered in error_catalog.json.",
        because=f"Unregistered ERR_* literals found: {unregistered}.",
        fix="Register each new ERR_* code in schemas/error_catalog.json and kardenwort_desk.ErrorCode.",
    )


def _assert_loaded_template_owner_defaults(repo_root: Path, tmp_path: Path) -> None:
    loaded_cfg, loaded_paths, loaded_gd, _ = desk.load_config(_write_temp_template_config(repo_root, tmp_path))
    actual = (
        loaded_cfg.get("settings", "default_language"),
        loaded_cfg.get("triggers", "run_lemma_enrichment"),
        loaded_paths.get("storage_backend"),
        loaded_gd.get("server_enabled"),
    )
    assert actual == ("en", "manual", "sqlite", True), format_violation(
        rule="load_config(config.ini.template) MUST preserve all four Owner Item 11A defaults.",
        because=f"Loaded tuple (lang, enrich, backend, server_enabled)={actual!r}.",
        fix="Ensure load_config and _migrate_config preserve template defaults without overriding them.",
    )


def test_config_template_and_runtime_default_parity(repo_root: Path, tmp_path: Path) -> None:
    tpl = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    tpl.read(repo_root / "config.ini.template", encoding="utf-8-sig")
    expected_template = {
        ("settings", "default_language"): "en",
        ("triggers", "run_lemma_enrichment"): "manual",
        ("storage", "backend"): "sqlite",
        ("server", "enabled"): "true",
        ("server", "api_key"): "",
        ("sentences_mode", "sentence_deduplicate_pos_aware"): "true",
        ("sentences_mode", "overview_deduplicate_pos_aware"): "false",
        ("settings", "deduplicate_pos_aware"): "true",
    }
    mismatches = {
        f"[{s}] {k}": (tpl.get(s, k, fallback="<MISSING>").strip(), exp)
        for (s, k), exp in expected_template.items()
        if tpl.get(s, k, fallback="<MISSING>").strip() != exp
    }
    assert not mismatches, format_violation(
        rule="config.ini.template MUST uphold Owner Item 11A, Item 3A, and scrubbed secret defaults.",
        because=f"Template mismatches (actual, expected): {mismatches}.",
        fix="Restore canonical defaults in config.ini.template.",
    )
    _assert_loaded_template_owner_defaults(repo_root, tmp_path)
    # Owner Item 11A strict runtime fallback parity (empty config matches config.ini.template defaults).
    min_cfg, min_paths, min_gd, _ = desk.load_config(_write_minimal_empty_defaults_config(tmp_path))
    fallback_checks = {
        "default_language": (min_cfg.get("settings", "default_language", fallback=""), {"en"}),
        "run_lemma_enrichment": (min_cfg.get("triggers", "run_lemma_enrichment", fallback=""), {"manual"}),
        "storage.backend": (min_paths.get("storage_backend"), {"sqlite"}),
        "server.enabled": (min_gd.get("server_enabled"), {True}),
    }
    unexpected = {k: val for k, (val, allowed) in fallback_checks.items() if val not in allowed}
    assert not unexpected, format_violation(
        rule="Empty-config runtime fallback defaults MUST match Owner Item 11A (en, manual, sqlite, True).",
        because=f"Unexpected empty-config runtime fallback values: {unexpected}.",
        fix="Align empty-config runtime fallbacks to Owner Item 11A (en, manual, sqlite, True).",
    )


def _tier_entry_issue(tier: str, entry: Path, allowed: frozenset[str]) -> str | None:
    if entry.is_dir():
        return None if entry.name == "__pycache__" else f"unexpected subdirectory tests/{tier}/{entry.name}/"
    if entry.is_file() and entry.suffix == ".py" and entry.name not in allowed:
        return f"unlisted canonical test file tests/{tier}/{entry.name}"
    return None


def _check_single_tier_dir(tier: str, tier_dir: Path, allowed: frozenset[str]) -> list[str]:
    if not tier_dir.is_dir():
        return [f"missing canonical directory tests/{tier}/"]
    issues = [_tier_entry_issue(tier, entry, allowed) for entry in sorted(tier_dir.iterdir())]
    return [item for item in issues if item is not None]


def _check_canonical_tier_files(tests_dir: Path) -> list[str]:
    issues: list[str] = []
    for tier, allowed in CANONICAL_TEST_MANIFEST.items():
        issues.extend(_check_single_tier_dir(tier, tests_dir / tier, allowed))
    return issues


def test_canonical_and_legacy_test_file_manifests_prevent_bloat(repo_root: Path) -> None:
    tests_dir = repo_root / "tests"
    actual_legacy = {p.name for p in tests_dir.glob("test_*.py")}
    added_legacy = sorted(actual_legacy - FROZEN_LEGACY_TEST_FILES)
    missing_legacy = sorted(FROZEN_LEGACY_TEST_FILES - actual_legacy)
    tier_issues = _check_canonical_tier_files(tests_dir)
    holdout_exists = (tests_dir / "holdout").exists()
    assert not added_legacy and not missing_legacy and not tier_issues and not holdout_exists, format_violation(
        rule="Tests MUST conform to the fixed canonical file manifest and frozen 299-file legacy baseline.",
        because=(
            f"added_legacy={added_legacy}, missing_legacy={missing_legacy}, "
            f"tier_issues={tier_issues}, public_holdout_exists={holdout_exists}."
        ),
        fix="Fold new assertions into the matching existing canonical domain/UC test file; keep holdout external.",
    )


def test_all_javascript_files_pass_node_syntax_check(repo_root: Path) -> None:
    js_files = sorted(list((repo_root / "web").rglob("*.js")) + list((repo_root / "assets").rglob("*.js")))
    assert len(js_files) >= 21, format_violation(
        rule="Static JS syntax gate MUST scan all bundled web/ and assets/ JavaScript files.",
        because=f"Expected at least 21 JS files, found {len(js_files)}.",
        fix="Verify web/ and assets/ JS sources are present.",
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_run_node_check, js_files))
    failures = [f"{p.relative_to(repo_root).as_posix()}: {err}" for p, rc, err in results if rc != 0]
    assert not failures, format_violation(
        rule="All bundled JavaScript files MUST pass `node --check` cleanly.",
        because="; ".join(failures),
        fix="Fix the reported JavaScript syntax error(s) and re-run E0.",
    )


def test_bundled_javascript_has_no_compiler_coupling(repo_root: Path) -> None:
    js_root = repo_root / "web" / "js"
    banned_files = [
        p.relative_to(repo_root).as_posix()
        for p in sorted(list(js_root.rglob("*.d.ts")) + list(js_root.rglob("jsconfig.json")))
    ]
    marker_hits = [
        f"{p.relative_to(repo_root).as_posix()}:{marker}"
        for p in sorted(js_root.rglob("*.js"))
        for marker in COMPILER_COUPLING_MARKERS
        if marker in p.read_text(encoding="utf-8")
    ]
    assert not banned_files and not marker_hits, format_violation(
        rule="Bundled web/js/ MUST remain plain JavaScript with zero TypeScript compiler coupling.",
        because=f"banned_files={banned_files}, marker_hits={marker_hits}.",
        fix="Remove TypeScript declaration files, jsconfig.json, and @ts-*/@type/import() compiler pragmas.",
    )


def test_canonical_suites_enforce_no_sleep_no_db_mocks_and_three_mock_limit(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    violations: list[str] = []
    for tier in CANONICAL_HYGIENE_TIERS:
        for test_file in sorted((repo_root / "tests" / tier).glob("test_*.py")):
            rel = test_file.relative_to(repo_root).as_posix()
            violations.extend(_audit_canonical_test_tree(ast_cache.parse(test_file), rel))
    assert not violations, format_violation(
        rule="Canonical suites MUST contain zero time.sleep/wait_for_timeout, zero DB mocks, and <= 3 mocks/test.",
        because="; ".join(violations),
        fix="Replace sleeps with condition polling, use real isolated SQLite, and extract pure helpers if > 3 mocks.",
    )


def test_canonical_hygiene_scanner_catches_forbidden_patterns() -> None:
    sample = (
        "import time\n"
        "from unittest.mock import MagicMock, patch\n"
        "def test_bad(page):\n"
        "    time.sleep(0.1)\n"
        "    page.wait_for_timeout(500)\n"
        "    with patch('kardenwort_db.KardenwortDB'):\n"
        "        a, b, c, d = MagicMock(), MagicMock(), MagicMock(), MagicMock()\n"
    )
    findings = _audit_canonical_test_tree(ast.parse(sample, filename="probe.py"), "probe.py")
    joined = "\n".join(findings)
    assert (
        "time.sleep" in joined
        and "wait_for_timeout" in joined
        and "KardenwortDB" in joined
        and "> 3 limit" in joined
    ), format_violation(
        rule="Canonical test-hygiene AST scanner MUST detect sleep, wait_for_timeout, DB mocks, and > 3 mocks.",
        because=f"Scanner missed one or more synthetic violations: {findings}.",
        fix="Verify _audit_canonical_test_tree checks all four prohibited test patterns.",
    )


def _is_broad_silent_except_handler(handler: ast.ExceptHandler) -> bool:
    if len(handler.body) != 1 or not isinstance(handler.body[0], (ast.Pass, ast.Continue)):
        return False
    if handler.type is None:
        return True
    return any(
        isinstance(node, ast.Name) and node.id in {"Exception", "BaseException"}
        for node in ast.walk(handler.type)
    )


def _find_silent_except_violations(
    ast_cache: AstParseCache,
    repo_root: Path,
    filename: str,
    target_funcs: frozenset[str],
) -> tuple[list[str], list[str]]:
    tree = ast_cache.parse(repo_root / filename)
    found: set[str] = set()
    violations: list[str] = []
    for func in _module_functions(tree):
        if func.name not in target_funcs:
            continue
        found.add(func.name)
        for node in ast.walk(func):
            if isinstance(node, ast.ExceptHandler) and _is_broad_silent_except_handler(node):
                violations.append(f"{filename}:{node.lineno} in {func.name}")
    missing = [f"{filename}:{name}" for name in sorted(target_funcs - found)]
    return missing, violations


def test_remediated_controller_and_desk_functions_have_no_silent_except_pass(
    ast_cache: AstParseCache,
    repo_root: Path,
) -> None:
    missing: list[str] = []
    violations: list[str] = []
    for filename, target_funcs in REMEDIATED_FAIL_FAST_FUNCTIONS.items():
        file_missing, file_hits = _find_silent_except_violations(ast_cache, repo_root, filename, target_funcs)
        missing.extend(file_missing)
        violations.extend(file_hits)
    assert not missing and not violations, format_violation(
        rule=(
            "Remediated controller/desk functions MUST NOT silently swallow exceptions "
            "with `except Exception: pass/continue`."
        ),
        because=f"missing={missing}, silent_swallowers={violations}.",
        fix=(
            "Fail fast with ValueError on invalid explicit config/mapping, "
            "or narrow exception types and log via logger.warning."
        ),
    )


def test_silent_except_scanner_catches_forbidden_handlers() -> None:
    sample = (
        "def bad():\n"
        "    try:\n"
        "        pass\n"
        "    except Exception:\n"
        "        pass\n"
        "    for _ in range(1):\n"
        "        try:\n"
        "            pass\n"
        "        except Exception:\n"
        "            continue\n"
        "    try:\n"
        "        pass\n"
        "    except:\n"
        "        pass\n"
        "    try:\n"
        "        pass\n"
        "    except ValueError as exc:\n"
        "        logger.warning('%s', exc)\n"
    )
    tree = ast.parse(sample, filename="probe_silent.py")
    flagged = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.ExceptHandler) and _is_broad_silent_except_handler(node)
    ]
    assert len(flagged) == 3, format_violation(
        rule="Hashimoto silent-except scanner MUST flag broad pass/continue handlers and allow narrowed logged ones.",
        because=f"Expected exactly 3 flagged handlers in synthetic probe, got lines={flagged}.",
        fix="Verify _is_broad_silent_except_handler catches Exception/BaseException/bare pass/continue only.",
    )


def test_frontend_skeleton_and_workspace_tabs_hashimoto_guards(repo_root: Path) -> None:
    app_js = (repo_root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    assert r"/\.\.\.$/" not in app_js, format_violation(
        rule="web/js/app.js MUST NOT detect skeleton placeholders using trailing-ellipsis regex `/\\.\\.\\.$/`.",
        because="Found `/\\.\\.\\.$/` heuristic in web/js/app.js, risking deletion of real ellipsis translations.",
        fix="Use explicit `data-skeleton-placeholder=\"true\"` markers and bounded legacy label allowlist.",
    )
    tabs_js = (repo_root / "web" / "js" / "components" / "WorkspaceTabs.js").read_text(encoding="utf-8")
    match = re.search(r"function\s+formatProviderSkeletonLabel\s*\([^)]*\)\s*\{[^}]*\}", tabs_js, re.S)
    assert match is not None, format_violation(
        rule="WorkspaceTabs.js MUST define formatProviderSkeletonLabel delegating fail-fast to window.",
        because="Could not locate function formatProviderSkeletonLabel in web/js/components/WorkspaceTabs.js.",
        fix="Restore canonical fail-fast formatProviderSkeletonLabel delegator in WorkspaceTabs.js.",
    )
    body = match.group(0)
    forbidden_keys = [k for k in ("'argos':", "'google':", "'deepl':", "'intellifiller':") if k in body]
    has_throw = "throw new Error('Required canonical formatProviderSkeletonLabel helper is unavailable')" in body
    assert has_throw and not forbidden_keys, format_violation(
        rule="WorkspaceTabs.formatProviderSkeletonLabel MUST delegate fail-fast with zero inline fallback map.",
        because=f"has_throw={has_throw}, forbidden_inline_map_keys={forbidden_keys}.",
        fix="Delete inline provider label map and throw Error when window.formatProviderSkeletonLabel is absent.",
    )

    # Owner Decision 4A: zero "cached:sqlite" / 'cached:sqlite' literals in production Python or JS
    prod_sources: list[Path] = sorted(repo_root.glob("kardenwort_*.py"))
    prod_sources.extend(sorted((repo_root / "web" / "js").rglob("*.js")))
    prod_sources.extend(sorted((repo_root / "assets").glob("*.js")))
    cached_hits = [
        str(p.relative_to(repo_root))
        for p in prod_sources
        if ("'cached:sqlite'" in p.read_text(encoding="utf-8") or '"cached:sqlite"' in p.read_text(encoding="utf-8"))
    ]
    assert not cached_hits, format_violation(
        rule="Production Python and JS files MUST contain zero 'cached:sqlite' literals (Owner Decision 4A).",
        because=f"Found 'cached:sqlite' literal(s) in: {cached_hits}.",
        fix="Remove synthetic cached:sqlite tooltip/guard literals; omit synthetic cache attribution.",
    )

    # Trailing-ellipsis blocker guard in app.js and translation-validation.js
    tv_js = (repo_root / "web" / "js" / "translation-validation.js").read_text(encoding="utf-8")
    ellipsis_hits = [
        label
        for label, src in (("web/js/app.js", app_js), ("web/js/translation-validation.js", tv_js))
        if (".endsWith('...')" in src or '.endsWith("...")' in src or ".slice(-3)" in src)
    ]
    assert not ellipsis_hits, format_violation(
        rule="app.js and translation-validation.js MUST NOT use trailing-ellipsis text heuristics.",
        because=f"Found trailing-ellipsis heuristic in: {ellipsis_hits}.",
        fix="Determine unfinished state from skeleton DOM markers, stored failures, or bounded legacy labels.",
    )

    # WorkspaceTabs shadow / drifted fallback guard
    assert "function syncSelectionsToCardsAndState(" not in tabs_js, format_violation(
        rule="WorkspaceTabs.js MUST NOT define a local shadow syncSelectionsToCardsAndState stub.",
        because="Found local `function syncSelectionsToCardsAndState(` in web/js/components/WorkspaceTabs.js.",
        fix="Delegate fail-fast to canonical window.syncSelectionsToCardsAndState.",
    )
    gtbp_match = re.search(r"function\s+getTextBaseProvider\s*\([^)]*\)\s*\{[^}]*\}", tabs_js, re.S)
    gtbp_body = gtbp_match.group(0) if gtbp_match else ""
    assert "throw new Error('Required canonical getTextBaseProvider helper is unavailable')" in gtbp_body, (
        format_violation(
            rule="WorkspaceTabs.getTextBaseProvider MUST delegate fail-fast to window.getTextBaseProvider.",
            because="Missing fail-fast throw in WorkspaceTabs.js getTextBaseProvider.",
            fix="Delete inline bootstrap/DOM fallback and throw when window.getTextBaseProvider is unavailable.",
        )
    )


_CORE_DOCUMENTED_API_ROUTES: tuple[str, ...] = (
    "/api/v1/health",
    "/api/v1/shutdown",
    "/session/render",
    "/api/v1/render",
    "/session/status",
    "/events",
    "/api/v1/events",
    "/session/save",
    "/session/save-receipt",
    "/session/reword",
    "/session/retext",
    "/session/export",
    "/api/v1/export",
    "/api/v1/client-view",
    "/api/v1/config",
    "/api/v1/set-language",
    "/api/v1/browser-state/import",
    "/internal/selection",
    "/verify-language",
    "/api/v1/confirm-language",
    "/api/v1/audio/synthesize",
    "/lookup",
    "/api/v1/lookup",
    "/api/v1/tag",
    "/admin",
    "/api/v1/admin/sessions*",
    "/api/v1/admin/projects*",
    "/api/v1/admin/projects/synthesize",
    "/api/v1/admin/sessions/batch-delete",
)
_CONTRACT_ROUTE_TOKEN_RE = re.compile(r"`(/[a-zA-Z0-9_/*.\-]+)`")


def _controller_handler_methods(ast_cache: AstParseCache, repo_root: Path) -> set[str]:
    tree = ast_cache.parse(repo_root / "kardenwort_controller.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "ControllerRequestHandler":
            return {
                item.name
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
    return set()


def _route_covered_by_exact_paths(endpoint: str, exact_paths: frozenset[str]) -> bool:
    if endpoint.endswith("*"):
        prefix = endpoint[:-1]
        return any(path.startswith(prefix) for path in exact_paths)
    return endpoint in exact_paths


def _wiki_documented_api_routes() -> list[str]:
    wiki_root = os.environ.get("KARDENWORT_WIKI_ROOT", "").strip()
    if not wiki_root:
        return []
    contract_path = Path(wiki_root) / "contracts" / "20261213181510-service-api-sse-and-error-contracts.md"
    if not contract_path.is_file():
        return []
    text = contract_path.read_text(encoding="utf-8")
    section_match = re.search(r"## 2\. Canonical HTTP REST Surface(.*?)## 3\.", text, re.S)
    if section_match is None:
        return []
    return _CONTRACT_ROUTE_TOKEN_RE.findall(section_match.group(1))


def test_controller_declarative_route_table_parity(ast_cache: AstParseCache, repo_root: Path) -> None:
    import kardenwort_controller_routes as routes
    from kardenwort_state_http import STATE_ROUTES

    exact_paths = routes.all_declared_exact_paths()
    assert len(routes.EXACT_ROUTE_TABLE) == len(routes.EXACT_ROUTES_BY_PATH), format_violation(
        rule="EXACT_ROUTE_TABLE MUST NOT contain duplicate path entries.",
        because=f"table_len={len(routes.EXACT_ROUTE_TABLE)}, unique_len={len(routes.EXACT_ROUTES_BY_PATH)}.",
        fix="Deduplicate path entries in kardenwort_controller_routes.EXACT_ROUTE_TABLE.",
    )
    handler_methods = _controller_handler_methods(ast_cache, repo_root)
    missing_handlers = sorted(routes.all_declared_handler_names() - handler_methods)
    assert not missing_handlers, format_violation(
        rule="Every handler referenced by kardenwort_controller_routes MUST exist on ControllerRequestHandler.",
        because=f"Missing ControllerRequestHandler methods: {missing_handlers}.",
        fix="Implement or align each missing handler method on ControllerRequestHandler.",
    )
    missing_state_routes = sorted(set(STATE_ROUTES) - exact_paths)
    assert not missing_state_routes, format_violation(
        rule="Every STATE_ROUTES entry MUST be declared in kardenwort_controller_routes.EXACT_ROUTE_TABLE.",
        because=f"Unregistered STATE_ROUTES: {missing_state_routes}.",
        fix="Add the missing state routes to kardenwort_controller_routes.EXACT_ROUTE_TABLE.",
    )
    unresolved = [
        path
        for path in sorted(exact_paths)
        if routes.allowed_methods_for_path(path) is None or routes.resolve_route(path, {}) is None
    ]
    assert not unresolved, format_violation(
        rule="Every declared exact route MUST resolve allowed methods and a target handler cleanly.",
        because=f"Unresolved exact routes: {unresolved}.",
        fix="Ensure EXACT_ROUTE_TABLE, ROUTE_ALLOWED_METHODS, and resolve_route remain consistent.",
    )
    expected_contract_routes = sorted(set(_CORE_DOCUMENTED_API_ROUTES) | set(_wiki_documented_api_routes()))
    missing_contract_routes = [
        ep for ep in expected_contract_routes if not _route_covered_by_exact_paths(ep, exact_paths)
    ]
    assert not missing_contract_routes, format_violation(
        rule="Declarative controller route table MUST cover every canonical documented HTTP API route.",
        because=f"Missing documented routes in EXACT_ROUTE_TABLE: {missing_contract_routes}.",
        fix="Register missing endpoints in kardenwort_controller_routes.EXACT_ROUTE_TABLE.",
    )


_JS_NOISE_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/')
_JS_DECISION_RE = re.compile(r"\b(?:if|for|while|case|catch)\b|&&|\|\||\?")
_APP_JS_STRANGLED_LINE_CEILING = 12500
_REQUIRED_APP_JS_DELEGATIONS: tuple[str, ...] = (
    "window.LemmaFormatters",
    "window.TranslationProviderSync",
    "window.SkeletonLifecycle",
    "window.DeskWatchdog",
    "window.DeskAudioResolver",
)
_GOVERNED_JS_SLICES: dict[str, tuple[str, ...]] = {
    "web/js/components/LemmaTable.js": (
        "formatProviderSkeletonLabel",
        "stripProvenancePrefix",
        "formatProvenanceTooltip",
        "formatTranslationCellTooltip",
        "toUnicodeBoldChar",
        "toUnicodeBold",
        "parseTargetTokenIndices",
        "extractComponentWords",
        "addWordsToMap",
        "isStemMatch",
        "collectSlugMatches",
        "isSlugComponent",
        "collectComponentTargetWords",
        "collectInflectedTargetWords",
        "splitSentenceTokens",
        "isWordToken",
        "shouldBoldToken",
        "boldSentenceTokens",
        "formatInflectedTooltip",
        "readBootGrammarConfig",
        "getGrammarConfig",
        "grammarArray",
        "normalizeGenderCode",
        "hasLeadingGermanArticle",
        "trimPosPart",
        "isNonNounOnlyPos",
        "isGermanPronounOrLower",
        "resolveTooltipLang",
        "formatGermanLemmaTooltip",
        "formatLemmaTooltip",
        "lookupPosFullName",
        "formatPosPart",
        "formatPosTooltip",
        "endsWithAny",
        "mascSuffixMinLen",
        "femSuffixMinLen",
        "neutSuffixMinLen",
        "matchMascSuffix",
        "matchesFemInSuffix",
        "matchFemSuffix",
        "matchNeutSuffix",
        "detectGermanGenderSuffix",
        "isAiProvenance",
        "lookupGenderFullName",
        "formatGenderTooltip",
        "formatPrefixedClassification",
        "formatRoleClassification",
        "formatClassificationTooltip",
        "normalizeExistingGenderBadge",
        "formatGenderBadge",
    ),
    "web/js/components/TranslationView.js": (
        "readDomProvider",
        "getTextBaseProvider",
        "getLemmaBaseProvider",
        "normalizeProviderName",
        "capitalizeProviderName",
        "parseProviderTaskFlags",
        "syncProviderState",
        "rewriteSkeletonSpanTag",
        "rewriteSkeletonMarkup",
        "applySkeletonLabelToNode",
        "syncTextContainerSkeletons",
        "getWorkspaceCards",
        "syncCardTextSkeletons",
        "syncLemmaTableSkeletons",
        "syncCardWordSkeleton",
        "syncCardWordSkeletons",
        "updateActiveProvider",
    ),
    "web/js/translation-validation.js": (
        "cellHasProvenance",
        "hasPendingAttr",
        "cellHasPendingSkeleton",
        "isUnfinishedTranslationText",
        "parseAudioBoolFlag",
        "readBootUiScope",
        "readAudioRmbScopes",
        "readRawAudioRmbPlay",
        "readRawAudioRmbSource",
        "resolveAudioRmbConfig",
        "hasOwn",
        "hasNonEmptyId",
        "positiveSentenceKey",
        "indexAppRowCoords",
        "indexAppRowProvenance",
        "getAppStateRows",
        "indexAppRowEntry",
        "buildAppRowsCoordIndex",
        "lookupCompositeProvenance",
        "hasSingleCoordProv",
        "hasNoCoordProv",
        "findSentencedProvenanceFallback",
        "hasTokenOrder",
        "findRowProvenanceFallback",
        "sameNormLemma",
        "candidateRowIdMatches",
        "candidateLemmaCompatible",
        "matchSingleCoordCandidate",
        "matchMultiCoordByLemma",
        "findDirectSentencedRow",
        "lookupCompositeRow",
        "resolveSentencedCardAppRow",
        "isSentenceMismatch",
        "resolveFallbackCardAppRow",
        "resolveCardAppRow",
        "isStatusFinishedObj",
        "isAppStateFinished",
        "isAppStateFailed",
        "tdHasStoredFailure",
        "countDomTranslationFailures",
        "resolveActiveTabSeqFromDom",
        "resolveActiveTabSeqFromTabs",
        "resolveActiveTabSeq",
        "hasSkeletonMarkup",
        "hasWordPendingFlag",
        "isCardWordPending",
        "isCardTextStillPending",
        "countInactiveCardPending",
        "countActiveCardPending",
        "translationContainerHasSkel",
        "inspectTranslationContainerPending",
        "countCardListPending",
        "countPendingSkeletons",
        "wordHasAnySkeleton",
        "clearWordPendingFlags",
        "resolveAppRowTrans",
        "resolveAppRowMorph",
        "applyDefinedField",
        "applyAppRowMetaToWord",
        "applyAppRowTransToWord",
        "applyAppRowTextFieldsToWord",
        "applyAppRowMorphToWord",
        "normalizeCardWordSkeleton",
        "normalizeCardModelSkeletons",
        "rebindWorkspaceTabsAfterNormalize",
        "normalizeCardSkeletons",
        "parsePositiveSecondsMs",
        "extractTimeoutMsFromObject",
        "throwMalformedBootstrapJson",
        "parseBootstrapJson",
        "readBootstrapDomTimeoutMs",
        "readBootstrapTimeoutMs",
        "isTableCellOrScrollWrapper",
        "clearEmptyCellSkeletonMeta",
        "isSkeletonPlaceholderNode",
        "removeSkeletonClassesAndAttrs",
        "hasSkeletonClass",
        "stripSingleNestedSkeletonNode",
        "stripNestedSkeletonNodes",
        "stripTextContainerSkeleton",
        "resolveTableCellTarget",
        "resolveScrollTarget",
        "stripTableCellSkeleton",
        "stripLeafSkeletonNode",
        "stripSkeletonPlaceholderNode",
    ),
    "web/js/services/sse.js": (
        "isWatchdogWebMode",
        "readDomZid",
        "readQueryZid",
        "readBodyZid",
        "resolveWatchdogZid",
        "clearWatchdogHandles",
        "isOfflineNavigator",
        "isWatchdogTranslatingStage",
        "isWatchdogDataBusy",
        "isWatchdogDataFinished",
        "hasWatchdogUpdatePayload",
        "readStatusProviderPair",
        "applyGeneralWatchdogProvider",
        "applyWatchdogStatusProviders",
        "attachWatchdogVisibilityListener",
        "onWatchdogOnline",
        "onWatchdogFocusTick",
        "attachWatchdogNetworkListeners",
        "createWatchdogState",
        "getActiveElapsedMs",
        "stopPolling",
        "stopWatchdogTimers",
        "completeWatchdog",
        "enterHeartbeatFallback",
        "onBudgetExpired",
        "pauseWatchdogTimer",
        "resumeWatchdogTimer",
        "stripDomAndCardSkeletons",
        "applyProbePayload",
        "probePostTimeoutStatus",
        "executeCleanSkeletonStrip",
        "extendBusyBudget",
        "unwrapStatusData",
        "canExtendBusyBudget",
        "dispatchWatchdogUpdate",
        "handleCleanupStatusData",
        "handleCleanupError",
        "parseStatusCleanupResponse",
        "cleanupOrphanSkeletons",
        "shouldSkipPoll",
        "handlePollBudgetChecks",
        "restoreActivePollingIfBusy",
        "handlePollStatusData",
        "handlePollError",
        "pollSessionStatus",
        "startWatchdogPolling",
        "onVisibilityChange",
        "connectSse",
        "isRelevantWatchdogEvent",
        "onWatchdogStreamEvent",
        "bindWatchdogGlobals",
        "initWatchdog",
    ),
    "web/js/features/audio.js": (
        "isPendingTransCell",
        "requireUnfinishedValidator",
        "isTransColCell",
        "findRowTransCell",
        "getRowTranslationToPlay",
        "readBootUiConfig",
        "toAudioFlagBool",
        "effectiveRmbSource",
        "isRmbPlayEnabled",
        "cellTrimmedText",
        "readRowLemmaAndInflected",
        "getRowWordsToPlay",
        "resolveRowRmbAudio",
        "splitNonEmptyCommaParts",
        "getCleanConstituentInflection",
        "getExpandedConstituentInflection",
        "hasDelimitedCompoundChars",
        "isExactSpanRowMatch",
        "isStemSpanRowMatch",
        "evaluateSpanRowCandidate",
        "findBestSpanRowMatch",
        "isCompoundMismatch",
        "resolveInflectionFromRow",
        "resolveLemmaFromRow",
        "readSpanTextInfo",
        "getSpanSpecificSpokenWord",
        "pushDistinctSpoken",
        "pickRowSpokenTerm",
        "collectRowsSpokenTerms",
        "collectDirectMatchRows",
        "matchesExactCaseRow",
        "narrowExactCaseRows",
        "resolveDirectInflectionTerm",
        "resolveDirectMatchTerms",
        "resolveUnmatchedTokenWords",
        "hasTokenRows",
        "collectSingleTokenWords",
        "getSingleTokenWordsToPlay",
        "getCompoundWordsToPlay",
    ),
    "web/js/app.js": (
        "requireLemmaFormatters",
        "requireTranslationProviderSync",
        "requireSkeletonLifecycle",
        "buildAppRowsCoordIndex",
        "findRowProvenanceFallback",
        "countPendingSkeletons",
        "normalizeCardSkeletons",
        "readBootstrapTimeoutMs",
        "stripSkeletonPlaceholderNode",
        "initWatchdog",
        "requireAudioResolver",
        "isTranslationColumnCell",
        "bootstrapUiConfig",
        "isAudioRmbEnabled",
        "resolveTableRowRmbAudio",
        "getTableRowWordsToPlay",
        "getSingleTokenWordsToPlay",
    ),
}


def _extract_js_function_body(source: str, name: str) -> str | None:
    match = re.search(r"\bfunction\s+" + re.escape(name) + r"\s*\([^)]*\)\s*\{", source)
    if match is None:
        return None
    rest = _JS_NOISE_RE.sub('""', source[match.end():])
    depth = 1
    for idx, ch in enumerate(rest):
        depth += (ch == "{") - (ch == "}")
        if depth == 0:
            return rest[:idx]
    return None


def _measure_js_slice_file(repo_root: Path, rel_path: str, names: tuple[str, ...]) -> tuple[list[str], list[str]]:
    source = (repo_root / rel_path).read_text(encoding="utf-8")
    missing: list[str] = []
    over_ceiling: list[str] = []
    for name in names:
        body = _extract_js_function_body(source, name)
        if body is None:
            missing.append(f"{rel_path}:{name}")
            continue
        complexity = 1 + len(_JS_DECISION_RE.findall(body))
        if complexity > 7:
            over_ceiling.append(f"{rel_path}:{name}(CC={complexity})")
    return missing, over_ceiling


def test_extracted_frontend_slices_enforce_cc_ceiling_and_exports(repo_root: Path) -> None:
    missing: list[str] = []
    over_ceiling: list[str] = []
    for rel_path, names in _GOVERNED_JS_SLICES.items():
        file_missing, file_over = _measure_js_slice_file(repo_root, rel_path, names)
        missing.extend(file_missing)
        over_ceiling.extend(file_over)
    assert not missing and not over_ceiling, format_violation(
        rule="All Step 7/7 extracted frontend JS slices and app.js delegators MUST stay at CC <= 7.",
        because=f"missing={missing}, over_ceiling={over_ceiling}.",
        fix="Decompose any extracted JS helper exceeding CC=7 into cohesive pure sub-functions.",
    )
    app_js = (repo_root / "web" / "js" / "app.js").read_text(encoding="utf-8")
    app_lines = len(app_js.splitlines())
    missing_delegations = [sym for sym in _REQUIRED_APP_JS_DELEGATIONS if sym not in app_js]
    assert app_lines < _APP_JS_STRANGLED_LINE_CEILING and not missing_delegations, format_violation(
        rule=(
            "web/js/app.js MUST stay strangled below 12,500 lines and delegate to all "
            "extracted frontend modular slices."
        ),
        because=f"app_js_lines={app_lines}, missing_delegations={missing_delegations}.",
        fix="Keep extracted helpers inside registered web/js modules instead of duplicating them in app.js.",
    )


def test_monolith_asts_are_parsed_at_most_once_per_session(ast_cache: AstParseCache, repo_root: Path) -> None:
    desk_parses = ast_cache.parse_count(repo_root / "kardenwort_desk.py")
    ctrl_parses = ast_cache.parse_count(repo_root / "kardenwort_controller.py")
    assert desk_parses == 1 and ctrl_parses == 1, format_violation(
        rule="Large monolith files MUST be parsed into AST at most once per static pytest session.",
        because=f"kardenwort_desk.py parses={desk_parses}, kardenwort_controller.py parses={ctrl_parses}.",
        fix="Route all static AST checks through the session-scoped ast_cache fixture in tests/static/conftest.py.",
    )
