"""External pytest plugin emitting finalized JSON collection/execution reports and E1 purity enforcement."""
from __future__ import annotations

import json
import os
import platform
import sys
import time
import unittest.mock as _unittest_mock
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
ALLOWED_PHASE_KEYS = frozenset({"setup", "call", "teardown"})
FORBIDDEN_E1_FIXTURES = frozenset({
    "tmp_path",
    "tmpdir",
    "tmp_path_factory",
    "tmpdir_factory",
    "monkeypatch",
    "capfd",
    "capsys",
    "capfdbinary",
    "capsysbinary",
    "mocker",
})
_E1_FORBIDDEN_AUDIT_EVENTS = frozenset({
    "subprocess.Popen",
    "os.system",
    "os.spawn",
    "os.exec",
    "socket.connect",
    "socket.bind",
    "socket.getaddrinfo",
    "os.chdir",
    "os.mkdir",
    "os.remove",
    "os.unlink",
    "os.rename",
    "os.rmdir",
    "sqlite3.connect",
})


def _norm_dir_prefix(path_str: str) -> tuple[str, str]:
    cleaned = os.path.normcase(os.path.abspath(path_str)).rstrip("\\/")
    return cleaned, cleaned + os.sep


_STDLIB_DIR_NORM, _STDLIB_DIR_PREFIX = _norm_dir_prefix(os.path.dirname(os.__file__))
_STDLIB_PREFIXES: tuple[tuple[str, str], ...] = tuple(
    _norm_dir_prefix(p)
    for p in (os.path.dirname(os.__file__), sys.prefix, sys.base_prefix)
    if p
)
_MAX_RECORDED_PURITY_VIOLATIONS = 64
_MAX_ERROR_TEXT_CHARS = 400
_PLUGIN_FILE_NORM = os.path.normcase(os.path.abspath(__file__))
_HARNESS_REL_PATHS = (
    "tests/conftest.py",
    "tests/live_asset_firewall.py",
    "tests/owned_config_support.py",
)


def _classify_report_outcome(report: Any) -> str:
    if hasattr(report, "wasxfail"):
        return "xpass" if report.passed else "xfail"
    if report.failed:
        return "failed"
    if report.skipped:
        return "skipped"
    return "passed"


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp_path, target)


def _item_marker_names(item: Any) -> list[str]:
    return sorted({str(marker.name) for marker in item.iter_markers()})


def _redact_diagnostic(text: str, repo_root: Path) -> str:
    cleaned = str(text or "")[:_MAX_ERROR_TEXT_CHARS]
    root_str = str(repo_root)
    if root_str in cleaned:
        cleaned = cleaned.replace(root_str, "<repo>")
    return cleaned


def _is_pytest_or_import_frame(fn: str, fn_norm: str) -> bool:
    if fn_norm == _PLUGIN_FILE_NORM or "importlib" in fn or fn.startswith("<frozen importlib"):
        return True
    return (
        "\\_pytest\\" in fn_norm
        or "/_pytest/" in fn_norm
        or "\\pluggy\\" in fn_norm
        or "/pluggy/" in fn_norm
    )


def _is_stdlib_wrapper_frame(fn: str, fn_norm: str) -> bool:
    if fn.startswith("<"):
        return True
    in_stdlib = fn_norm == _STDLIB_DIR_NORM or fn_norm.startswith(_STDLIB_DIR_PREFIX)
    return "site-packages" not in fn_norm and in_stdlib


def _classify_caller_frame(
    fn: str,
    phase: str | None,
    harness_files_norm: frozenset[str],
) -> str:
    fn_norm = os.path.normcase(os.path.abspath(fn)) if not fn.startswith("<") else fn
    if _is_pytest_or_import_frame(fn, fn_norm):
        return "framework"
    if phase in ("setup", "teardown") and fn_norm in harness_files_norm:
        return "framework"
    if _is_stdlib_wrapper_frame(fn, fn_norm):
        return "stdlib"
    return "user"


def _frame_in_framework_or_import(
    phase: str | None,
    harness_files_norm: frozenset[str],
) -> bool:
    """Return True when the immediate non-stdlib caller is import machinery or pytest/conftest bookkeeping."""
    frame = sys._getframe(2)
    for _ in range(32):
        if frame is None:
            return False
        kind = _classify_caller_frame(frame.f_code.co_filename, phase, harness_files_norm)
        if kind != "stdlib":
            return kind == "framework"
        frame = frame.f_back
    return False


def _is_user_autouse_fixture(defs: Any, conftest_norm: str) -> bool:
    if not defs or not getattr(defs[-1], "autouse", False):
        return False
    code = getattr(getattr(defs[-1], "func", None), "__code__", None)
    fn_norm = os.path.normcase(os.path.abspath(code.co_filename)) if code else ""
    return fn_norm != conftest_norm and not _is_pytest_or_import_frame(fn_norm, fn_norm)


def _seed_user_fixture_roots(item: Any, fi: Any, conftest_norm: str) -> set[str]:
    roots: set[str] = set(getattr(fi, "argnames", ()))
    for marker in item.iter_markers(name="usefixtures"):
        roots.update(str(a) for a in marker.args)
    name2defs = getattr(fi, "name2fixturedefs", None) or {}
    for fname, defs in name2defs.items():
        if _is_user_autouse_fixture(defs, conftest_norm):
            roots.add(fname)
    return roots


def _expand_fixture_dependencies(roots: set[str], name2defs: dict[str, Any]) -> set[str]:
    visited: set[str] = set()
    queue = list(roots)
    while queue:
        fname = queue.pop()
        if fname in visited:
            continue
        visited.add(fname)
        defs = name2defs.get(fname) or ()
        if defs:
            queue.extend(dep for dep in getattr(defs[-1], "argnames", ()) if dep not in visited)
    return visited


def _collect_user_requested_fixtures(item: Any, conftest_norm: str) -> set[str]:
    """Return fixtures directly requested by the test or non-conftest fixtures, excluding conftest autouse setup."""
    fi = getattr(item, "_fixtureinfo", None)
    if fi is None:
        return set(getattr(item, "fixturenames", ()))
    name2defs = getattr(fi, "name2fixturedefs", None) or {}
    return _expand_fixture_dependencies(_seed_user_fixture_roots(item, fi, conftest_norm), name2defs)


_WRITE_OPEN_MODE_CHARS = frozenset({"w", "a", "x", "+"})
_WRITE_OPEN_FLAGS = (
    getattr(os, "O_WRONLY", 1)
    | getattr(os, "O_RDWR", 2)
    | getattr(os, "O_CREAT", 0)
    | getattr(os, "O_APPEND", 0)
    | getattr(os, "O_TRUNC", 0)
)


def _path_in_stdlib_prefixes(norm_path: str) -> bool:
    return any(norm_path == exact or norm_path.startswith(pref) for exact, pref in _STDLIB_PREFIXES)


def _mode_is_write(mode: Any) -> bool:
    return isinstance(mode, str) and bool(set(mode) & _WRITE_OPEN_MODE_CHARS)


def _flags_are_write(flags: Any) -> bool:
    return type(flags) is int and bool(flags & _WRITE_OPEN_FLAGS)


def _is_write_open(args: tuple[Any, ...]) -> bool:
    if len(args) > 1 and _mode_is_write(args[1]):
        return True
    return len(args) > 2 and _flags_are_write(args[2])


def _is_ignored_open_target(args: tuple[Any, ...]) -> bool:
    if not args or _is_write_open(args):
        return False
    if not isinstance(args[0], (str, bytes, os.PathLike)):
        return False
    raw = os.fspath(args[0])
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    norm = os.path.normcase(os.path.abspath(text))
    return norm.endswith((".pyc", ".pyd", ".dll", ".so")) or _path_in_stdlib_prefixes(norm)


def _describe_open_operation(args: tuple[Any, ...]) -> str:
    mode = str(args[1]) if len(args) > 1 and args[1] is not None else "r"
    if args and type(args[0]) is int:
        return f"file_io:open(fd,mode={mode})"
    return f"file_io:open(mode={mode})"


class _E1PuritySentinel:
    """Runtime boundary sentinel rejecting direct, helper, and fixture I/O, subprocess, socket, DB, or mocks in E1."""

    _hook_installed = False
    _active_instance: "_E1PuritySentinel | None" = None

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root.resolve()
        self.harness_files_norm = frozenset(
            os.path.normcase(str((self.repo_root / rel).resolve())) for rel in _HARNESS_REL_PATHS
        )
        self.conftest_norm = os.path.normcase(str((self.repo_root / "tests" / "conftest.py").resolve()))
        self.active_nodeid: str | None = None
        self.active_phase: str | None = None
        self.violations: list[dict[str, str]] = []
        self._seen_keys: set[tuple[str, str, str]] = set()
        self._orig_mock_new: Any = None
        self._orig_patch_start: Any = None
        self._orig_patch_dict: Any = None
        self._armed = False

    def arm(self) -> None:
        if self._armed:
            return
        self._armed = True
        _E1PuritySentinel._active_instance = self
        if not _E1PuritySentinel._hook_installed:
            sys.addaudithook(_E1PuritySentinel._dispatch_audit)
            _E1PuritySentinel._hook_installed = True
        self._install_mock_guards()

    def disarm(self) -> None:
        self.active_nodeid = None
        self.active_phase = None
        if not self._armed:
            return
        self._armed = False
        if _E1PuritySentinel._active_instance is self:
            _E1PuritySentinel._active_instance = None
        self._restore_mock_guards()

    def _install_mock_guards(self) -> None:
        sentinel = self
        self._orig_mock_new = _unittest_mock.NonCallableMock.__new__
        self._orig_patch_start = _unittest_mock._patch.start
        self._orig_patch_dict = _unittest_mock._patch_dict._patch_dict

        def _guarded_mock_new(cls: Any, *args: Any, **kwargs: Any) -> Any:
            if not _frame_in_framework_or_import(sentinel.active_phase, sentinel.harness_files_norm):
                sentinel.record("mock:unittest.mock.Mock")
            return sentinel._orig_mock_new(cls, *args, **kwargs)

        def _guarded_patch_start(patch_self: Any) -> Any:
            if not _frame_in_framework_or_import(sentinel.active_phase, sentinel.harness_files_norm):
                sentinel.record("mock:unittest.mock.patch")
            return sentinel._orig_patch_start(patch_self)

        def _guarded_patch_dict(patch_self: Any) -> Any:
            if not _frame_in_framework_or_import(sentinel.active_phase, sentinel.harness_files_norm):
                sentinel.record("mock:unittest.mock.patch.dict")
            return sentinel._orig_patch_dict(patch_self)

        _unittest_mock.NonCallableMock.__new__ = _guarded_mock_new  # type: ignore[method-assign]
        _unittest_mock._patch.start = _guarded_patch_start  # type: ignore[method-assign]
        _unittest_mock._patch_dict._patch_dict = _guarded_patch_dict  # type: ignore[method-assign]

    def _restore_mock_guards(self) -> None:
        if self._orig_mock_new is not None:
            _unittest_mock.NonCallableMock.__new__ = self._orig_mock_new  # type: ignore[method-assign]
            self._orig_mock_new = None
        if self._orig_patch_start is not None:
            _unittest_mock._patch.start = self._orig_patch_start  # type: ignore[method-assign]
            self._orig_patch_start = None
        if self._orig_patch_dict is not None:
            _unittest_mock._patch_dict._patch_dict = self._orig_patch_dict  # type: ignore[method-assign]
            self._orig_patch_dict = None

    def record(self, operation: str, *, nodeid: str | None = None, phase: str | None = None) -> None:
        nid = nodeid or self.active_nodeid
        ph = phase or self.active_phase or "call"
        if not nid:
            return
        key = (nid, ph, operation)
        if key in self._seen_keys or len(self.violations) >= _MAX_RECORDED_PURITY_VIOLATIONS:
            return
        self._seen_keys.add(key)
        self.violations.append({"nodeid": nid, "phase": ph, "operation": operation})

    def node_violations(self, nodeid: str) -> list[dict[str, str]]:
        return [v for v in self.violations if v["nodeid"] == nodeid]

    @staticmethod
    def _audit_operation_label(event: str, args: tuple[Any, ...]) -> str | None:
        if event in _E1_FORBIDDEN_AUDIT_EVENTS:
            return f"boundary:{event}"
        if event == "open" and not _is_ignored_open_target(args):
            return _describe_open_operation(args)
        return None

    @classmethod
    def _dispatch_audit(cls, event: str, args: tuple[Any, ...]) -> None:
        inst = cls._active_instance
        if inst is None or not inst.active_nodeid:
            return
        op_label = cls._audit_operation_label(event, args)
        if op_label is not None and not _frame_in_framework_or_import(inst.active_phase, inst.harness_files_norm):
            inst.record(op_label)


def _classify_node_terminal_bucket(node_phases: dict[str, list[str]]) -> str | None:
    setup = node_phases.get("setup") or []
    call = node_phases.get("call") or []
    teardown = node_phases.get("teardown") or []
    if "failed" in setup or "failed" in teardown:
        return "errors"
    if "failed" in call:
        return "failed"
    return _classify_non_failure_bucket(setup, call, teardown)


def _classify_non_failure_bucket(setup: list[str], call: list[str], teardown: list[str]) -> str | None:
    all_o = (*setup, *call, *teardown)
    if "xpass" in all_o:
        return "xpassed"
    if "xfail" in all_o:
        return "xfailed"
    if "skipped" in (*setup, *call):
        return "skipped"
    return "passed" if (setup, call, teardown) == (["passed"], ["passed"], ["passed"]) else None


def _summarize_phase_outcomes(phases: dict[str, dict[str, list[str]]]) -> dict[str, int]:
    counts = {"passed": 0, "skipped": 0, "failed": 0, "errors": 0, "xfailed": 0, "xpassed": 0}
    for node_phases in phases.values():
        bucket = _classify_node_terminal_bucket(node_phases)
        if bucket is not None:
            counts[bucket] += 1
    return counts


class _GateReportRecorder:
    def __init__(
        self,
        report_path: Path,
        run_id: str,
        mode: str,
        *,
        enforce_e1_purity: bool = False,
        repo_root: Path | None = None,
    ) -> None:
        self.report_path = report_path
        self.run_id = run_id
        self.mode = mode
        self.enforce_e1_purity = enforce_e1_purity
        self.repo_root = (repo_root or Path.cwd()).resolve()
        self.started_at = datetime.now(timezone.utc).isoformat()
        self._start_mono = time.monotonic()
        self.collection_errors: list[str] = []
        self.internal_errors: list[str] = []
        self.deselected: list[str] = []
        self.selected: list[str] = []
        self.item_markers: dict[str, list[str]] = {}
        self.collected_files: set[str] = set()
        self.phases: dict[str, dict[str, list[str]]] = {}
        self._purity = _E1PuritySentinel(self.repo_root) if enforce_e1_purity else None

    def pytest_sessionstart(self, session: Any) -> None:
        self.started_at = datetime.now(timezone.utc).isoformat()
        self._start_mono = time.monotonic()
        if self._purity is not None and self.mode == "execute":
            self._purity.arm()

    def pytest_collectreport(self, report: Any) -> None:
        if report.failed:
            msg = _redact_diagnostic(f"{report.nodeid}: {report.longreprtext}", self.repo_root)
            self.collection_errors.append(msg)

    def pytest_deselected(self, items: list[Any]) -> None:
        self.deselected.extend(str(item.nodeid) for item in items)

    def pytest_collection_finish(self, session: Any) -> None:
        for item in session.items:
            nid = str(item.nodeid)
            self.selected.append(nid)
            self.item_markers[nid] = _item_marker_names(item)
            self.collected_files.add(str(Path(str(item.path)).resolve()))

    def pytest_runtest_setup(self, item: Any) -> None:
        if self._purity is None:
            return
        nid = str(item.nodeid)
        requested = _collect_user_requested_fixtures(item, self._purity.conftest_norm)
        for fixture_name in sorted(requested & FORBIDDEN_E1_FIXTURES):
            self._purity.record(f"fixture:{fixture_name}", nodeid=nid, phase="setup")
        self._purity.active_nodeid = nid
        self._purity.active_phase = "setup"

    def pytest_runtest_call(self, item: Any) -> None:
        if self._purity is None:
            return
        self._purity.active_nodeid = str(item.nodeid)
        self._purity.active_phase = "call"

    def pytest_runtest_teardown(self, item: Any) -> None:
        if self._purity is None:
            return
        self._purity.active_nodeid = str(item.nodeid)
        self._purity.active_phase = "teardown"

    def pytest_runtest_makereport(self, item: Any, call: Any) -> None:
        if self._purity is not None and call.when == "teardown":
            self._purity.active_nodeid = None
            self._purity.active_phase = None

    def pytest_runtest_logreport(self, report: Any) -> None:
        outcome = _classify_report_outcome(report)
        node_phases = self.phases.setdefault(str(report.nodeid), {})
        node_phases.setdefault(str(report.when), []).append(outcome)

    def pytest_internalerror(self, excrepr: Any, excinfo: Any) -> None:
        self.internal_errors.append(_redact_diagnostic(str(excrepr), self.repo_root))

    def pytest_sessionfinish(self, session: Any, exitstatus: int) -> None:
        purity_violations: list[dict[str, str]] = []
        if self._purity is not None:
            purity_violations = list(self._purity.violations)
            self._purity.disarm()
        duration_s = round(max(0.0, time.monotonic() - self._start_mono), 4)
        phase_summary = _summarize_phase_outcomes(self.phases)
        summary_block = {
            "selected": len(self.selected),
            "deselected": len(self.deselected),
            **phase_summary,
        }
        effective_exit = int(exitstatus)
        if purity_violations and effective_exit == 0:
            effective_exit = 1
            session.exitstatus = 1
        payload = {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.run_id,
            "mode": self.mode,
            "finalized": True,
            "started_at": self.started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "session_duration_s": duration_s,
            "exitstatus": effective_exit,
            "runtime_origin": {
                "python_executable": str(Path(sys.executable).resolve()),
                "python_version": platform.python_version(),
                "cwd": str(Path.cwd().resolve()),
                "repo_root": str(self.repo_root),
            },
            "collection_errors": list(self.collection_errors),
            "internal_errors": list(self.internal_errors),
            "collected_files": sorted(self.collected_files),
            "selected": list(self.selected),
            "deselected": list(self.deselected),
            "item_markers": dict(self.item_markers),
            "phases": dict(self.phases),
            "summary": summary_block,
            "e1_purity_enforced": bool(self.enforce_e1_purity),
            "e1_purity_violations": purity_violations,
        }
        _atomic_write_json(self.report_path, payload)


def pytest_addoption(parser: Any) -> None:
    group = parser.getgroup("kardenwort-quality-gate")
    group.addoption("--kw-gate-report", action="store", default=None)
    group.addoption("--kw-gate-run-id", action="store", default="")
    group.addoption("--kw-gate-mode", action="store", default="execute")
    group.addoption("--kw-gate-enforce-e1-purity", action="store_true", default=False)
    group.addoption("--kw-gate-repo-root", action="store", default=None)


def pytest_configure(config: Any) -> None:
    report_raw = config.getoption("--kw-gate-report")
    if not report_raw:
        return
    run_id = str(config.getoption("--kw-gate-run-id") or "")
    mode = str(config.getoption("--kw-gate-mode") or "execute")
    enforce_e1 = bool(config.getoption("--kw-gate-enforce-e1-purity"))
    repo_raw = config.getoption("--kw-gate-repo-root")
    repo_root = Path(str(repo_raw)).resolve() if repo_raw else Path.cwd().resolve()
    recorder = _GateReportRecorder(
        Path(str(report_raw)).resolve(),
        run_id,
        mode,
        enforce_e1_purity=enforce_e1,
        repo_root=repo_root,
    )
    config._kw_gate_recorder = recorder
    config.pluginmanager.register(recorder, name="kardenwort_gate_report_recorder")


def pytest_unconfigure(config: Any) -> None:
    recorder = getattr(config, "_kw_gate_recorder", None)
    if recorder is not None:
        if recorder._purity is not None:
            recorder._purity.disarm()
        config.pluginmanager.unregister(recorder)
        config._kw_gate_recorder = None
