"""Unified echeloned quality gate CLI (E0..E7, holdout, entropy, canonical, legacy)."""
from __future__ import annotations

import argparse
import compileall
import concurrent.futures
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping


REPO_ROOT = Path(__file__).resolve().parents[1]
WIKI_ENV_VAR = "KARDENWORT_WIKI_ROOT"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.live_asset_firewall import (  # noqa: E402
    STANDIN_PROTECTED_ROOT_ENV,
    UnsafeTestStorageError,
    _CORE_PROTECTED_ASSET_KEYS,
    _REQUIRED_PROTECTED_ASSET_KEYS,
    _UNHEALTHY_ASSET_STATUSES,
    collect_active_policies,
    diff_protected_assets,
    format_protected_asset_deltas,
    resolve_live_db_path,
    snapshot_protected_assets,
    validate_test_storage_paths,
)
from tests.static import CANONICAL_TEST_MANIFEST, FROZEN_LEGACY_TEST_FILES  # noqa: E402


TIER_CHOICES = (
    "E0",
    "E1",
    "E2",
    "E3",
    "E4",
    "E5",
    "E6",
    "E7",
    "clone",
    "holdout",
    "entropy",
    "canonical",
    "combined",
    "snapshot-check",
    "legacy",
)
CANONICAL_TARGETS = (
    "b64util.py",
    "text_tokenizer.py",
    "tests/static",
    "tests/unit",
    "tests/integration",
    "tests/e2e",
    "tests/ahk",
    "tests/fixtures",
    "tests/browser_test_server.py",
    "tests/live_asset_firewall.py",
    "tests/conftest.py",
    "tests/owned_config_support.py",
    "tests/schema_validator.py",
    "scripts/run_quality_gate.py",
    "scripts/quality_gate_report_plugin.py",
    "scripts/benchmark_release_interactions.py",
    "scripts/snapshot_check.py",
    "profiling/run_goldens.py",
)
_LEGACY_MONOLITHS = frozenset({"kardenwort_desk.py", "kardenwort_controller.py", "kardenwort_db.py"})
EXTRA_TOPLEVEL_MODULES = ("text_tokenizer.py", "b64util.py", "http_server.py")
HOLDOUT_ENV_VAR = "KARDENWORT_HOLDOUT_ROOT"
COMPACT_FAIL_MARKERS = (
    "FAILED ",
    "ERROR ",
    "RULE:",
    "BECAUSE:",
    "FIX:",
    "E   ",
    "AssertionError",
    "SyntaxError",
    ": E",
    ": F",
    "UNEXPECTED:",
    "STALE:",
    "INVALID:",
    "SCAN_ERROR:",
)

_JS_FUNC_RE = re.compile(r"^\s*(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(", re.M)
_JS_WIN_EXPORT_RE = re.compile(r"\bwindow\.([A-Za-z_$][A-Za-z0-9_$]*)\s*=(?!=)")
_JS_CATCH_DEBUG_RE = re.compile(r"catch\s*(?:\([^)]*\))?\s*\{[^{}]{0,260}console\.debug\s*\(", re.S)
_JS_DEBUG_TAG_RE = re.compile(r"console\.debug\s*\(\s*(['\"])([^'\"]+)\1")
_JS_ENCLOSING_FUNC_RE = re.compile(
    r"(?:window\.([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*function\b|(?:async\s+)?function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\()"
)
_JS_IDENT_RE = re.compile(r"\b[A-Za-z_$][A-Za-z0-9_$]*\b")
_PYTEST_SUMMARY_LINE_RE = re.compile(
    r"\b(?:\d+\s+(?:passed|skipped|failed|error|errors|deselected|xfailed|xpassed)|no tests ran)\b"
)
_PYTEST_PASSED_RE = re.compile(r"\b(\d+)\s+passed\b")
_PYTEST_SKIPPED_RE = re.compile(r"\b(\d+)\s+skipped\b")
_PYTEST_FAILED_RE = re.compile(r"\b(\d+)\s+failed\b")
_PYTEST_ERRORS_RE = re.compile(r"\b(\d+)\s+errors?\b")
_PYTEST_DESELECTED_RE = re.compile(r"\b(\d+)\s+deselected\b")
_PYTEST_XFAILED_RE = re.compile(r"\b(\d+)\s+xfailed\b")
_PYTEST_XPASSED_RE = re.compile(r"\b(\d+)\s+xpassed\b")
_ENTROPY_DISPOSITIONS_PATH = REPO_ROOT / "scripts" / "entropy_dispositions.json"
_GATE_INVENTORY_PATH = REPO_ROOT / "scripts" / "quality_gate_inventory.json"
_GATE_PLUGIN_MODULE = "scripts.quality_gate_report_plugin"
_WILDCARD_CHARS = frozenset({"*", "?"})
_CERTIFYING_FULL_TIERS = frozenset({"canonical", "combined", "clone", "E7"})
_PROTECTED_STATE_MODES = ("auto", "core", "full")
_CLONE_SIDECAR_KEYS = frozenset({"db_wal", "db_shm"})
_MAX_GATE_JSON_BYTES = 32 * 1024 * 1024
E1_MAX_SESSION_SECONDS = 15.0
E2_MAX_WALL_SECONDS = 45.0
REQUIRED_SMOKE_UC_PREFIXES: tuple[str, ...] = tuple(
    f"tests/e2e/test_e2e_{idx:02d}_" for idx in range(1, 13)
)
_INVENTORY_TOP_KEYS = frozenset({
    "schema_version",
    "reviewed_revision",
    "total_collected",
    "item_markers",
    "populations",
    "deselected_by_tier",
})
_INVENTORY_POPULATION_KEYS = frozenset({
    "ahk",
    "canonical",
    "clone",
    "combined",
    "e2",
    "e2e",
    "integration",
    "pytest:static",
    "static",
    "unit",
})
_INVENTORY_DESELECTED_KEYS = frozenset({
    "E1",
    "E2",
    "E3",
    "E4",
    "E5",
    "canonical:pytest",
    "clone",
    "combined",
    "pytest:static",
})
_REPORT_REQUIRED_KEYS = frozenset({
    "schema_version",
    "run_id",
    "mode",
    "finalized",
    "started_at",
    "finished_at",
    "session_duration_s",
    "exitstatus",
    "runtime_origin",
    "collection_errors",
    "internal_errors",
    "collected_files",
    "selected",
    "deselected",
    "item_markers",
    "phases",
    "summary",
})
_REPORT_ALLOWED_KEYS = _REPORT_REQUIRED_KEYS | frozenset({
    "e1_purity_enforced",
    "e1_purity_violations",
})
_REPORT_SUMMARY_KEYS = frozenset({
    "selected",
    "deselected",
    "passed",
    "skipped",
    "failed",
    "errors",
    "xfailed",
    "xpassed",
})
_REPORT_ORIGIN_KEYS = frozenset({"python_executable", "python_version", "cwd", "repo_root"})
_ALLOWED_PHASE_KEYS = frozenset({"setup", "call", "teardown"})
_HOLDOUT_INVENTORY_NAME = "holdout_inventory.json"
_HOLDOUT_INV_TOP_KEYS = frozenset({
    "schema_version",
    "reviewed_revision",
    "test_files",
    "support_files",
    "total_collected",
    "node_ids",
    "item_markers",
})


def _strict_json_loads(raw_text: str, *, label: str, max_bytes: int = _MAX_GATE_JSON_BYTES) -> Any:
    raw_bytes = raw_text.encode("utf-8")
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"{label} exceeds maximum JSON size ({len(raw_bytes)} > {max_bytes} bytes)")

    def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, val in pairs:
            if key in obj:
                raise ValueError(f"{label} contains duplicate JSON key {key!r}")
            obj[key] = val
        return obj

    return json.loads(raw_text, object_pairs_hook=_no_dup_pairs)


def _is_exact_int(val: Any) -> bool:
    return type(val) is int


def _is_zero_exact_int(val: Any) -> bool:
    return type(val) is int and val == 0


def _is_valid_iso_timestamp(val: Any) -> bool:
    if not isinstance(val, str) or not val.strip():
        return False
    try:
        datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class PytestOutcomeCounts:
    """Parsed pytest summary counters for mandatory execution verification."""

    passed: int
    skipped: int
    failed: int
    errors: int
    deselected: int
    xfailed: int = 0
    xpassed: int = 0


@dataclass(frozen=True)
class StepOutcome:
    """Result record for one quality-gate step."""

    name: str
    ok: bool
    elapsed: float
    summary: str
    details: str = ""
    skipped: bool = False
    certifying: bool = True
    returncode: int | None = None


@dataclass(frozen=True)
class TierSpec:
    """Declarative specification for an independently verified pytest quality-gate tier."""

    name: str
    inventory_key: str | None
    pytest_args: tuple[str, ...]
    hint: str
    selector: Callable[[str, frozenset[str]], bool]
    config_file: str | None = "pytest-canonical.ini"
    use_static_env: bool = False
    allow_all_skipped_opt_in: bool = False
    mandatory_accounting: bool = True
    enforce_e1_purity: bool = False
    max_session_seconds: float | None = None
    max_wall_seconds: float | None = None
    require_smoke_ucs: bool = False


def _last_non_empty_line(text: str, fallback: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else fallback


def _compact_failure_lines(details: str, *, unbounded: bool = False) -> str:
    lines = [line for line in details.splitlines() if line.strip()]
    filtered = [line for line in lines if any(marker in line for marker in COMPACT_FAIL_MARKERS)]
    chosen = filtered if filtered else lines[-20:]
    return "\n".join(chosen if unbounded else chosen[:60])


def _outcome_tag(outcome: StepOutcome) -> str:
    if outcome.skipped:
        return "SKIP"
    return "PASS" if outcome.ok else "FAIL"


def _print_outcome(outcome: StepOutcome, compact: bool) -> None:
    suffix = (
        " [non-certifying]"
        if (outcome.ok and not outcome.certifying and "non-certifying" not in outcome.summary.lower())
        else ""
    )
    print(f"[{_outcome_tag(outcome)}] {outcome.name} ({outcome.elapsed:.2f}s): {outcome.summary}{suffix}")
    if not outcome.details:
        return
    if outcome.ok:
        if not compact or outcome.details.startswith("[INFO]"):
            print(outcome.details)
        return
    unbounded = outcome.name.startswith("entropy:")
    body = _compact_failure_lines(outcome.details, unbounded=unbounded) if compact else outcome.details
    if body:
        print(body)


def _select_subprocess_summary(stdout: str, stderr: str, ok: bool, returncode: int) -> str:
    fallback = f"exit {returncode}"
    if ok and stdout.strip():
        return _last_non_empty_line(stdout, fallback)
    combined = "\n".join(part.strip() for part in (stdout, stderr) if part.strip())
    return _last_non_empty_line(combined, fallback)


def _validate_caller_pytest_env(env: Mapping[str, str] | None = None) -> str | None:
    source_env = os.environ if env is None else env
    for key, val in source_env.items():
        if key.upper() == "PYTEST_ADDOPTS" and str(val or "").strip():
            return f"unauthorized PYTEST_ADDOPTS environment override detected: {str(val).strip()!r}"
    return None


def _validate_gate_admission(name: str, env: Mapping[str, str] | None = None) -> StepOutcome | None:
    try:
        validate_test_storage_paths(collect_active_policies(REPO_ROOT, env=env), env=env, verify_accessible=True)
    except UnsafeTestStorageError as exc:
        return StepOutcome(name, False, 0.0, str(exc), details=str(exc), certifying=False)
    env_err = _validate_caller_pytest_env(env)
    if env_err:
        return StepOutcome(name, False, 0.0, env_err, details=env_err, certifying=False)
    return None


def _prepend_pythonpath(merged: dict[str, str], repo_str: str) -> None:
    existing_pp = merged.get("PYTHONPATH", "")
    parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
    if repo_str not in parts:
        merged["PYTHONPATH"] = os.pathsep.join([repo_str, *parts])


def _ensure_chrome_log_file(merged: dict[str, str], log_dir: Path | None) -> None:
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        merged["CHROME_LOG_FILE"] = str((log_dir / f"chromium-gate-{os.getpid()}.log").resolve())
        return
    if merged.get("CHROME_LOG_FILE"):
        return
    target_dir = Path(tempfile.gettempdir()) / "kardenwort-quality-gate-logs"
    target_dir.mkdir(parents=True, exist_ok=True)
    merged["CHROME_LOG_FILE"] = str((target_dir / f"chromium-gate-{os.getpid()}.log").resolve())


def _pop_env_ci(env_map: dict[str, str], target_name: str) -> None:
    upper = target_name.upper()
    for key in [k for k in env_map if k.upper() == upper]:
        env_map.pop(key, None)


def _build_subprocess_env(
    env: Mapping[str, str] | None,
    *,
    log_dir: Path | None = None,
    strip_pytest_addopts: bool = False,
    clear_live_e6: bool = True,
) -> dict[str, str]:
    merged = dict(os.environ if env is None else env)
    _pop_env_ci(merged, "SSLKEYLOGFILE")
    if clear_live_e6:
        _pop_env_ci(merged, "KARDENWORT_ALLOW_LIVE_E6")
        _pop_env_ci(merged, "KARDENWORT_RUN_LIVE_E6")
    if strip_pytest_addopts:
        _pop_env_ci(merged, "PYTEST_ADDOPTS")
    _prepend_pythonpath(merged, str(REPO_ROOT))
    _ensure_chrome_log_file(merged, log_dir)
    return merged


def _format_timeout_partial(exc: subprocess.TimeoutExpired) -> str:
    parts: list[str] = []
    for stream in (exc.stdout, exc.stderr):
        if isinstance(stream, bytes):
            parts.append(stream.decode("utf-8", errors="replace").strip())
        elif isinstance(stream, str):
            parts.append(stream.strip())
    return "\n".join(p for p in parts if p)


def _run_subprocess(
    name: str,
    command: list[str],
    *,
    timeout: int = 1800,
    ok_codes: tuple[int, ...] = (0,),
    env: Mapping[str, str] | None = None,
    log_dir: Path | None = None,
    strip_pytest_addopts: bool = False,
    clear_live_e6: bool = True,
) -> StepOutcome:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            command,
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_build_subprocess_env(
                env,
                log_dir=log_dir,
                strip_pytest_addopts=strip_pytest_addopts,
                clear_live_e6=clear_live_e6,
            ),
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = time.perf_counter() - t0
        partial = _format_timeout_partial(exc)
        msg = f"{name} timed out after {timeout}s"
        return StepOutcome(
            name=name, ok=False, elapsed=elapsed, summary=msg, details=partial or msg, certifying=False, returncode=124
        )
    except OSError as exc:
        elapsed = time.perf_counter() - t0
        msg = f"{name} failed to start: {type(exc).__name__}: {exc}"
        return StepOutcome(
            name=name, ok=False, elapsed=elapsed, summary=msg, details=msg, certifying=False, returncode=1
        )
    elapsed = time.perf_counter() - t0
    combined = "\n".join(part.strip() for part in (proc.stdout, proc.stderr) if part.strip())
    ok = proc.returncode in ok_codes
    summary = _select_subprocess_summary(proc.stdout, proc.stderr, ok, proc.returncode)
    return StepOutcome(
        name=name, ok=ok, elapsed=elapsed, summary=summary, details=combined, returncode=proc.returncode
    )


def _desk_python_files() -> list[Path]:
    top = sorted(REPO_ROOT.glob("kardenwort_*.py"))
    extras = [REPO_ROOT / name for name in EXTRA_TOPLEVEL_MODULES if (REPO_ROOT / name).is_file()]
    return top + extras


def _extracted_kardenwort_modules() -> list[Path]:
    return [p for p in sorted(REPO_ROOT.glob("kardenwort_*.py")) if p.name not in _LEGACY_MONOLITHS]


def _flake8_canonical_targets() -> list[str]:
    extracted = [p.relative_to(REPO_ROOT).as_posix() for p in _extracted_kardenwort_modules()]
    return [*CANONICAL_TARGETS, *extracted]


def _canonical_python_files() -> list[Path]:
    found = [
        REPO_ROOT / "scripts" / "run_quality_gate.py",
        REPO_ROOT / "scripts" / "quality_gate_report_plugin.py",
        REPO_ROOT / "scripts" / "benchmark_release_interactions.py",
        REPO_ROOT / "profiling" / "run_goldens.py",
        REPO_ROOT / "tests" / "live_asset_firewall.py",
    ]
    fixtures_dir = REPO_ROOT / "tests" / "fixtures"
    if fixtures_dir.is_dir():
        found.extend(sorted(fixtures_dir.glob("*.py")))
    for tier in CANONICAL_TEST_MANIFEST:
        tier_dir = REPO_ROOT / "tests" / tier
        if tier_dir.is_dir():
            found.extend(sorted(tier_dir.glob("*.py")))
    return found


def _compile_error_for_file(path: Path) -> str | None:
    if compileall.compile_file(str(path), force=False, quiet=2):
        return None
    try:
        py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as exc:
        return str(exc)
    return f"compile failed: {path}"


def _step_py_compile() -> StepOutcome:
    t0 = time.perf_counter()
    targets = _desk_python_files() + _canonical_python_files()
    errors = [err for path in targets for err in (_compile_error_for_file(path),) if err is not None]
    elapsed = time.perf_counter() - t0
    if errors:
        return StepOutcome("py_compile", False, elapsed, f"{len(errors)} syntax error(s)", "\n".join(errors))
    return StepOutcome("py_compile", True, elapsed, f"{len(targets)} Python files compiled cleanly")


def _resolve_flake8_cmd() -> list[str] | None:
    binary = shutil.which("flake8")
    if binary:
        return [binary]
    probe = subprocess.run(
        [sys.executable, "-m", "flake8", "--version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    return [sys.executable, "-m", "flake8"] if probe.returncode == 0 else None


def _step_flake8_canonical() -> StepOutcome:
    t0 = time.perf_counter()
    cmd = _resolve_flake8_cmd()
    if cmd is None:
        return StepOutcome("flake8:canonical", False, time.perf_counter() - t0, "flake8 not found on PATH")
    targets = _flake8_canonical_targets()
    outcome = _run_subprocess("flake8:canonical", [*cmd, "--jobs=1", *targets], timeout=120)
    if outcome.ok:
        msg = f"0 lint issues across {len(targets)} canonical targets"
        return StepOutcome(outcome.name, True, outcome.elapsed, msg)
    return outcome


def _fatal_lint_targets() -> list[str]:
    script_files = sorted((REPO_ROOT / "scripts").glob("*.py"))
    return [str(p.relative_to(REPO_ROOT)) for p in _desk_python_files() + script_files]


def _step_flake8_fatal() -> StepOutcome:
    t0 = time.perf_counter()
    cmd = _resolve_flake8_cmd()
    if cmd is None:
        return StepOutcome("flake8:fatal", False, time.perf_counter() - t0, "flake8 not found on PATH")
    targets = _fatal_lint_targets()
    proc = subprocess.run(
        [*cmd, "--select=E9,F63,F7,F82,F811,E722", *targets],
        cwd=REPO_ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    elapsed = time.perf_counter() - t0
    errors = [line.strip() for line in (proc.stdout + "\n" + proc.stderr).splitlines() if line.strip()]
    if errors or proc.returncode != 0:
        return StepOutcome(
            "flake8:fatal",
            False,
            elapsed,
            f"{len(errors)} fatal lint error(s)",
            "\n".join(errors) or f"exit {proc.returncode}",
        )
    summary = f"0 fatal errors across {len(targets)} files"
    return StepOutcome("flake8:fatal", True, elapsed, summary)


def _check_single_js(path: Path) -> tuple[Path, int, str]:
    try:
        proc = subprocess.run(
            ["node", "--check", str(path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return path, proc.returncode, proc.stderr.strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        return path, 1, f"{type(exc).__name__}: {exc}"


def _step_node_check() -> StepOutcome:
    t0 = time.perf_counter()
    js_files = sorted(list((REPO_ROOT / "web").rglob("*.js")) + list((REPO_ROOT / "assets").rglob("*.js")))
    if not shutil.which("node"):
        return StepOutcome("node --check", False, time.perf_counter() - t0, "node not found on PATH")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_check_single_js, js_files))
    failures = [f"{p.relative_to(REPO_ROOT).as_posix()}: {err}" for p, rc, err in results if rc != 0]
    elapsed = time.perf_counter() - t0
    if failures:
        return StepOutcome("node --check", False, elapsed, f"{len(failures)} JS syntax error(s)", "\n".join(failures))
    return StepOutcome("node --check", True, elapsed, f"{len(js_files)} JS files passed syntax check")


def _resolve_openspec_cmd() -> list[str] | None:
    openspec_bin = shutil.which("openspec")
    if not openspec_bin:
        return None
    bin_path = Path(openspec_bin)
    if sys.platform == "win32" and bin_path.suffix.lower() in {".cmd", ".bat"}:
        ps1_path = bin_path.with_suffix(".ps1")
        if ps1_path.is_file():
            return [
                "powershell",
                "-NoProfile",
                "-InputFormat",
                "None",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ps1_path),
            ]
    return [openspec_bin]


_UNSET: Any = object()


def _resolve_openspec_validate_inputs(
    openspec_dir_exists: Any,
    openspec_cmd: Any,
    resolve_cmd: Callable[[], list[str] | None] = _resolve_openspec_cmd,
) -> tuple[bool, list[str] | None]:
    dir_exists = (REPO_ROOT / "openspec").exists() if openspec_dir_exists is _UNSET else bool(openspec_dir_exists)
    cmd = resolve_cmd() if openspec_cmd is _UNSET else openspec_cmd
    return dir_exists, cmd


def _step_openspec_validate(
    allow_skip: bool = False,
    *,
    openspec_dir_exists: Any = _UNSET,
    openspec_cmd: Any = _UNSET,
) -> StepOutcome:
    t0 = time.perf_counter()
    dir_exists, cmd = _resolve_openspec_validate_inputs(openspec_dir_exists, openspec_cmd)
    if not dir_exists or cmd is None:
        reason = "openspec directory not present" if not dir_exists else "openspec CLI not found on PATH"
        if allow_skip:
            return StepOutcome(
                "openspec:validate",
                True,
                time.perf_counter() - t0,
                f"{reason}; skipped (--allow-skip)",
                skipped=True,
                certifying=False,
            )
        return StepOutcome(
            "openspec:validate",
            False,
            time.perf_counter() - t0,
            f"{reason} (install/expose openspec CLI or pass --allow-skip)",
        )
    return _run_subprocess("openspec:validate", [*cmd, "validate", "--all", "--strict"], timeout=120)


def _run_optional_ruff() -> list[StepOutcome]:
    ruff_bin = shutil.which("ruff")
    if not ruff_bin:
        return []
    return [
        _run_subprocess("ruff:check", [ruff_bin, "check", *CANONICAL_TARGETS], timeout=120),
        _run_subprocess("ruff:format", [ruff_bin, "format", "--check", *CANONICAL_TARGETS], timeout=120),
    ]


def _run_optional_mypy() -> list[StepOutcome]:
    mypy_bin = shutil.which("mypy")
    if not mypy_bin:
        return []
    return [_run_subprocess("mypy", [mypy_bin, "tests/static", "scripts/run_quality_gate.py"], timeout=180)]


def _run_optional_js_linter() -> list[StepOutcome]:
    biome_bin = shutil.which("biome")
    if biome_bin:
        return [_run_subprocess("biome:check", [biome_bin, "check", "web", "assets"], timeout=120)]
    eslint_bin = shutil.which("eslint")
    prettier_bin = shutil.which("prettier")
    outcomes: list[StepOutcome] = []
    if eslint_bin:
        outcomes.append(_run_subprocess("eslint", [eslint_bin, "web", "assets"], timeout=120))
    if prettier_bin:
        outcomes.append(_run_subprocess("prettier", [prettier_bin, "--check", "web", "assets"], timeout=120))
    return outcomes


def _step_optional_modern_linters() -> list[StepOutcome]:
    t0 = time.perf_counter()
    outcomes = _run_optional_ruff() + _run_optional_mypy() + _run_optional_js_linter()
    missing = [tool for tool in ("ruff", "mypy", "biome") if not shutil.which(tool)]
    if missing:
        outcomes.append(
            StepOutcome(
                "optional:linters",
                True,
                time.perf_counter() - t0,
                f"not installed (permission-gated): {', '.join(missing)}",
                skipped=True,
            )
        )
    return outcomes


def _discover_wiki_root(
    repo_root: Path = REPO_ROOT,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    source_env = os.environ if env is None else env
    raw = source_env.get(WIKI_ENV_VAR, "").strip()
    if raw:
        return Path(raw).resolve()
    openspec_dir = repo_root / "openspec"
    if not openspec_dir.exists():
        return None
    candidate = openspec_dir.resolve().parent / "wiki"
    if candidate.is_dir() and (candidate / "index.md").is_file():
        return candidate
    return None


def _static_step_env() -> dict[str, str] | None:
    if os.environ.get(WIKI_ENV_VAR, "").strip():
        return None
    discovered = _discover_wiki_root(REPO_ROOT)
    if discovered is None:
        return None
    env = dict(os.environ)
    env[WIKI_ENV_VAR] = str(discovered)
    return env


def _step_pytest_static(allow_skip: bool = False) -> StepOutcome:
    return _run_verified_pytest_tier(
        _TIER_SPECS["pytest:static"],
        allow_skip=allow_skip,
    )


def _run_e0_parallel_checks(
    allow_skip: bool = False,
    *,
    steps: tuple[tuple[str, Callable[[], StepOutcome]], ...] | None = None,
) -> list[StepOutcome]:
    named_steps: tuple[tuple[str, Callable[[], StepOutcome]], ...] = (
        steps
        if steps is not None
        else (
            ("flake8:canonical", _step_flake8_canonical),
            ("flake8:fatal", _step_flake8_fatal),
            ("node --check", _step_node_check),
            ("pytest:static", lambda: _step_pytest_static(allow_skip=allow_skip)),
            ("openspec:validate", lambda: _step_openspec_validate(allow_skip=allow_skip)),
        )
    )
    outcomes: list[StepOutcome] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(named_steps))) as pool:
        futures = [(name, pool.submit(fn)) for name, fn in named_steps]
        for name, fut in futures:
            try:
                outcomes.append(fut.result())
            except Exception as exc:
                msg = f"{name} worker failed: {type(exc).__name__}: {exc}"
                outcomes.append(StepOutcome(name, False, 0.0, msg, details=msg, certifying=False))
    return outcomes


def _run_e0(
    compact: bool,
    allow_skip: bool = False,
    *,
    compile_fn: Callable[[], StepOutcome] | None = None,
    parallel_fn: Callable[[bool], list[StepOutcome]] | None = None,
    optional_fn: Callable[[], list[StepOutcome]] | None = None,
) -> int:
    admission_err = _validate_gate_admission("admission:E0")
    if admission_err is not None:
        _print_outcome(admission_err, compact)
        return 1
    compile_outcome = _step_py_compile() if compile_fn is None else compile_fn()
    _print_outcome(compile_outcome, compact)
    if not compile_outcome.ok:
        return 1
    par_outcomes = (
        _run_e0_parallel_checks(allow_skip=allow_skip) if parallel_fn is None else parallel_fn(allow_skip)
    )
    opt_outcomes = _step_optional_modern_linters() if optional_fn is None else optional_fn()
    all_outcomes = par_outcomes + opt_outcomes
    first_failure: StepOutcome | None = None
    for outcome in all_outcomes:
        _print_outcome(outcome, compact)
        if not outcome.ok and first_failure is None:
            first_failure = outcome
    return 1 if first_failure is not None else 0


_STATIC_JS_SYNTAX_NODEID = (
    "tests/static/test_architecture_and_contracts.py::test_all_javascript_files_pass_node_syntax_check"
)
_PRIVATE_PATH_MARKERS = (
    "voothi.vault",
    "acceptance/",
    "acceptance\\",
    "tests/holdout",
    "tests\\holdout",
    "kardenwort_holdout_root",
    "file://",
    "../",
    "..\\",
)
_ABS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_EMBEDDED_DRIVE_RE = re.compile(r"(?:^|[^A-Za-z0-9])[A-Za-z]:[/\\]")
_EMBEDDED_UNC_RE = re.compile(r"(?:^|[^A-Za-z0-9\\])\\\\[A-Za-z0-9._-]+\\")
_EMBEDDED_POSIX_ABS_RE = re.compile(r"(?:[\s\[\(\"'=,;:])/(?:[^/\s\]\)\"'=,;])")
_TRAVERSAL_RE = re.compile(r"(?:^|[/\\\[\(\s\"'=,;])\.\.(?:$|[/\\\]\)\s\"'=,;])")


def _is_forbidden_inventory_string(value: str) -> bool:
    stripped = value.strip()
    low = stripped.lower()
    if any(marker in low for marker in _PRIVATE_PATH_MARKERS):
        return True
    if stripped == ".." or stripped.startswith("/") or stripped.startswith("\\"):
        return True
    if _ABS_DRIVE_RE.match(stripped) or _EMBEDDED_DRIVE_RE.search(stripped):
        return True
    if (
        _EMBEDDED_UNC_RE.search(stripped)
        or _EMBEDDED_POSIX_ABS_RE.search(stripped)
        or _TRAVERSAL_RE.search(stripped)
    ):
        return True
    return False


def _validate_inventory_tier_list(section: str, tier_key: Any, items: Any) -> None:
    if str(tier_key).lower() == "holdout" or _is_forbidden_inventory_string(str(tier_key)):
        raise ValueError(f"quality-gate inventory contains forbidden private key {tier_key!r}")
    if not isinstance(items, list):
        raise ValueError(f"quality-gate inventory section '{section}.{tier_key}' must be a list")
    for nid in items:
        if _is_forbidden_inventory_string(str(nid)):
            raise ValueError(f"quality-gate inventory contains forbidden private path/holdout ID: {nid!r}")


def _validate_inventory_section_entries(section: str, mapping: Any, allowed_keys: frozenset[str]) -> None:
    if not isinstance(mapping, dict):
        raise ValueError(f"quality-gate inventory missing object section '{section}'")
    unknown_keys = sorted(set(mapping.keys()) - allowed_keys)
    if unknown_keys:
        raise ValueError(f"quality-gate inventory section '{section}' has undeclared key(s): {unknown_keys}")
    for tier_key, items in mapping.items():
        _validate_inventory_tier_list(section, tier_key, items)


def _validate_inventory_node_markers(nid: Any, markers: Any) -> None:
    if not isinstance(nid, str) or not nid.strip() or _is_forbidden_inventory_string(nid):
        raise ValueError(f"quality-gate inventory item_markers contains invalid/forbidden path: {nid!r}")
    if not isinstance(markers, list):
        raise ValueError(f"quality-gate inventory markers for {nid!r} must be a list")
    for marker in markers:
        if not isinstance(marker, str) or not marker.strip():
            raise ValueError(f"quality-gate inventory marker must be a non-empty string on {nid!r}: {marker!r}")
        if marker.lower() == "holdout" or _is_forbidden_inventory_string(marker):
            raise ValueError(f"quality-gate inventory marker forbidden on {nid!r}: {marker!r}")


def _validate_inventory_no_private_paths(raw: Mapping[str, Any]) -> None:
    extra_top = sorted(set(raw.keys()) - _INVENTORY_TOP_KEYS)
    missing_top = sorted(_INVENTORY_TOP_KEYS - set(raw.keys()))
    if extra_top or missing_top:
        raise ValueError(f"quality-gate inventory key mismatch (extra={extra_top}, missing={missing_top})")
    reviewed_rev = raw.get("reviewed_revision")
    if (
        not isinstance(reviewed_rev, str)
        or not reviewed_rev.strip()
        or "holdout" in reviewed_rev.lower()
        or _is_forbidden_inventory_string(reviewed_rev)
    ):
        raise ValueError(f"quality-gate inventory has invalid or forbidden reviewed_revision: {reviewed_rev!r}")
    for top_key, top_val in raw.items():
        if str(top_key).strip().lower() == "holdout" or _is_forbidden_inventory_string(str(top_key)):
            raise ValueError(f"quality-gate inventory contains forbidden top-level key: {top_key!r}")
        if isinstance(top_val, str) and (
            "holdout" in top_val.lower() or _is_forbidden_inventory_string(top_val)
        ):
            raise ValueError(
                f"quality-gate inventory contains forbidden top-level value for {top_key!r}: {top_val!r}"
            )
    _validate_inventory_section_entries("populations", raw.get("populations"), _INVENTORY_POPULATION_KEYS)
    _validate_inventory_section_entries("deselected_by_tier", raw.get("deselected_by_tier"), _INVENTORY_DESELECTED_KEYS)
    item_markers = raw.get("item_markers")
    if not isinstance(item_markers, dict):
        raise ValueError("quality-gate inventory missing object section 'item_markers'")
    for nid, markers in item_markers.items():
        _validate_inventory_node_markers(nid, markers)


def _load_reviewed_inventory_bytes(
    raw_bytes: bytes, *, source_label: str = "quality_gate_inventory.json"
) -> dict[str, Any]:
    raw = _strict_json_loads(raw_bytes.decode("utf-8"), label=source_label)
    if not isinstance(raw, dict) or not _is_exact_int(raw.get("schema_version")) or raw.get("schema_version") != 1:
        raise ValueError(f"Invalid quality-gate inventory schema_version at {source_label}")
    _validate_inventory_no_private_paths(raw)
    if not _is_exact_int(raw.get("total_collected")) or raw["total_collected"] < 0:
        raise ValueError(f"Invalid quality-gate inventory total_collected at {source_label}")
    return raw


def _load_reviewed_inventory(path: Path = _GATE_INVENTORY_PATH) -> dict[str, Any]:
    return _load_reviewed_inventory_bytes(path.read_bytes(), source_label=str(path))


def _bounded_diff_lines(label: str, items: list[str], limit: int = 15) -> list[str]:
    if not items:
        return []
    lines = [f"{label} ({len(items)}):"]
    lines.extend(f"  - {item}" for item in items[:limit])
    if len(items) > limit:
        lines.append(f"  - ... ({len(items) - limit} more)")
    return lines


def _verify_discovered_against_inventory(
    tier_name: str,
    discovered: list[str],
    baseline: list[str],
) -> tuple[bool, str]:
    disc_dups = _find_duplicates(discovered)
    base_dups = _find_duplicates(baseline)
    disc_set = set(discovered)
    base_set = set(baseline)
    missing = sorted(base_set - disc_set)
    added = sorted(disc_set - base_set)
    if disc_dups or base_dups or missing or added:
        lines = [
            f"{tier_name} inventory identity mismatch "
            "(update scripts/quality_gate_inventory.json in a separately reviewed change):"
        ]
        lines.extend(_bounded_diff_lines("DUPLICATE discovered", disc_dups))
        lines.extend(_bounded_diff_lines("DUPLICATE baseline", base_dups))
        lines.extend(_bounded_diff_lines("MISSING", missing))
        lines.extend(_bounded_diff_lines("EXTRA", added))
        return False, "\n".join(lines)
    return True, ""


def _check_static_exclusion_partition(inventory: Mapping[str, Any], sel_set: set[str]) -> list[str]:
    base_static_full = list(inventory["populations"].get("static", ()))
    errors = _bounded_diff_lines("pytest:static inventory DUPLICATE static", _find_duplicates(base_static_full))
    expected_full = sel_set | {_STATIC_JS_SYNTAX_NODEID}
    if set(base_static_full) != expected_full:
        miss_st = sorted(expected_full - set(base_static_full))
        extra_st = sorted(set(base_static_full) - expected_full)
        errors.extend(_bounded_diff_lines("pytest:static static-exclusion MISSING", miss_st))
        errors.extend(_bounded_diff_lines("pytest:static static-exclusion EXTRA", extra_st))
    return errors


def _validate_inventory_partitions(spec: TierSpec, inventory: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    inv_all_set = set(inventory["item_markers"].keys())
    if len(inv_all_set) != int(inventory["total_collected"]):
        errors.append(
            f"{spec.name} inventory total_collected mismatch "
            f"(item_markers={len(inv_all_set)}, total_collected={inventory['total_collected']})"
        )
    if spec.inventory_key is None:
        return errors
    base_sel = list(inventory["populations"].get(spec.inventory_key, ()))
    base_des = list(inventory["deselected_by_tier"].get(spec.name, ()))
    errors.extend(_bounded_diff_lines(f"{spec.name} inventory DUPLICATE selected", _find_duplicates(base_sel)))
    errors.extend(_bounded_diff_lines(f"{spec.name} inventory DUPLICATE deselected", _find_duplicates(base_des)))
    sel_set, des_set = set(base_sel), set(base_des)
    errors.extend(_bounded_diff_lines(f"{spec.name} inventory OVERLAP", sorted(sel_set & des_set)))
    if (sel_set | des_set) != inv_all_set:
        miss_p = sorted(inv_all_set - (sel_set | des_set))
        extra_p = sorted((sel_set | des_set) - inv_all_set)
        errors.extend(_bounded_diff_lines(f"{spec.name} inventory MISSING from partition", miss_p))
        errors.extend(_bounded_diff_lines(f"{spec.name} inventory EXTRA in partition", extra_p))
    if spec.name == "pytest:static":
        errors.extend(_check_static_exclusion_partition(inventory, sel_set))
    return errors


def _find_remarked_nodes(
    collected: list[str],
    item_markers: Mapping[str, Any],
    inv_markers: Mapping[str, Any],
) -> list[str]:
    remarked: list[str] = []
    for nid in sorted(set(collected) & set(inv_markers.keys())):
        obs_m = sorted(set(item_markers.get(nid) or ()))
        rev_m = sorted(set(inv_markers.get(nid) or ()))
        if obs_m != rev_m:
            remarked.append(f"{nid} (observed={obs_m}, reviewed={rev_m})")
    return remarked


def _verify_full_inventory_contract(
    spec: TierSpec,
    collected: list[str],
    item_markers: Mapping[str, Any],
    expected_selected: list[str],
    expected_deselected: list[str],
    inventory: Mapping[str, Any],
) -> tuple[bool, str]:
    errors = _validate_inventory_partitions(spec, inventory)
    if spec.inventory_key is None:
        return (not errors), "\n".join(errors)
    inv_markers = inventory["item_markers"]
    checks = (
        (f"{spec.name}:collected", collected, list(inv_markers.keys())),
        (f"{spec.name}:selected", expected_selected, list(inventory["populations"].get(spec.inventory_key, ()))),
        (f"{spec.name}:deselected", expected_deselected, list(inventory["deselected_by_tier"].get(spec.name, ()))),
    )
    for label, observed_list, baseline_list in checks:
        ok_part, err_part = _verify_discovered_against_inventory(label, observed_list, baseline_list)
        if not ok_part:
            errors.append(err_part)
    remarked = _find_remarked_nodes(collected, item_markers, inv_markers)
    errors.extend(_bounded_diff_lines(f"{spec.name} REMARKED", remarked))
    return (not errors), "\n".join(errors)


def _is_str_list(val: Any) -> bool:
    return isinstance(val, list) and all(isinstance(item, str) for item in val)


def _validate_report_runtime_origin(origin: Any, expected_repo_root: Path | None) -> str | None:
    if not isinstance(origin, dict) or set(origin.keys()) != _REPORT_ORIGIN_KEYS:
        return "gate report runtime_origin missing required keys or has undeclared keys"
    for key in _REPORT_ORIGIN_KEYS:
        if not isinstance(origin.get(key), str) or not origin[key].strip():
            return f"gate report runtime_origin.{key} must be a non-empty string"
    if expected_repo_root is not None:
        if _norm_file_key(origin["repo_root"]) != _norm_file_key(expected_repo_root):
            return "gate report runtime_origin.repo_root mismatches expected checkout root"
        if _norm_file_key(origin["python_executable"]) != _norm_file_key(sys.executable):
            return "gate report runtime_origin.python_executable mismatches parent interpreter"
    return None


def _validate_report_summary_block(summary: Any) -> str | None:
    if not isinstance(summary, dict) or set(summary.keys()) != _REPORT_SUMMARY_KEYS:
        return "gate report summary missing required keys or has undeclared keys"
    for key in _REPORT_SUMMARY_KEYS:
        val = summary.get(key)
        if not _is_exact_int(val) or val < 0:
            return f"gate report summary.{key} must be a non-negative integer, got {val!r}"
    return None


def _validate_report_item_markers_map(item_markers: Any, selected: list[str]) -> str | None:
    if not isinstance(item_markers, dict):
        return "gate report item_markers must be an object"
    sel_set = set(selected)
    marker_keys = set(item_markers.keys())
    if marker_keys != sel_set:
        extra = sorted(marker_keys - sel_set)[:5]
        missing = sorted(sel_set - marker_keys)[:5]
        return f"gate report item_markers key mismatch (extra={extra}, missing={missing})"
    for nid, markers in item_markers.items():
        if not isinstance(nid, str) or not _is_str_list(markers):
            return f"gate report item_markers[{nid!r}] must be a list of strings"
        if any(not m.strip() for m in markers):
            return f"gate report item_markers[{nid!r}] contains empty marker string"
    return None


def _validate_report_purity_fields(data: Mapping[str, Any]) -> str | None:
    enforced = data.get("e1_purity_enforced")
    if enforced is not None and type(enforced) is not bool:
        return f"gate report e1_purity_enforced must be bool, got {enforced!r}"
    violations = data.get("e1_purity_violations")
    if violations is None:
        return None
    if not isinstance(violations, list):
        return "gate report e1_purity_violations must be a list"
    for item in violations:
        if not isinstance(item, dict):
            return "gate report e1_purity_violations entry must be an object"
        for field in ("nodeid", "phase", "operation"):
            if not isinstance(item.get(field), str) or not item[field].strip():
                return f"gate report e1_purity_violations entry missing string field {field!r}"
    return None


def _validate_report_keys_and_version(data: Any) -> str | None:
    if not isinstance(data, dict):
        return "gate report root must be a JSON object"
    extra_keys = sorted(set(data.keys()) - _REPORT_ALLOWED_KEYS)
    missing_keys = sorted(_REPORT_REQUIRED_KEYS - set(data.keys()))
    if extra_keys or missing_keys:
        return f"gate report schema key mismatch (extra={extra_keys}, missing={missing_keys})"
    if not _is_exact_int(data.get("schema_version")) or data.get("schema_version") != 1:
        return "invalid gate report schema_version"
    return None


def _validate_report_identity_and_status(
    data: Mapping[str, Any],
    expected_run_id: str,
    expected_mode: str,
) -> str | None:
    if not isinstance(data.get("run_id"), str) or data.get("run_id") != expected_run_id:
        return f"stale/mismatched run_id (expected {expected_run_id!r}, got {data.get('run_id')!r})"
    if data.get("mode") not in ("collect", "execute") or data.get("mode") != expected_mode:
        return f"unexpected report mode (expected {expected_mode!r}, got {data.get('mode')!r})"
    if data.get("finalized") is not True:
        return "gate report was not finalized (abnormal termination)"
    if not _is_exact_int(data.get("exitstatus")):
        return f"gate report non-integer exitstatus: {data.get('exitstatus')!r}"
    return None


def _is_valid_nonneg_duration(dur: Any) -> bool:
    return not isinstance(dur, bool) and isinstance(dur, (int, float)) and math.isfinite(dur) and dur >= 0.0


def _validate_report_timing_and_lists(data: Mapping[str, Any]) -> str | None:
    if not _is_valid_iso_timestamp(data.get("started_at")) or not _is_valid_iso_timestamp(data.get("finished_at")):
        return "gate report missing valid ISO started_at/finished_at timestamps"
    if not _is_valid_nonneg_duration(data.get("session_duration_s")):
        return f"gate report invalid session_duration_s: {data.get('session_duration_s')!r}"
    for list_field in ("collection_errors", "internal_errors", "collected_files", "selected", "deselected"):
        if not _is_str_list(data.get(list_field)):
            return f"gate report field {list_field!r} must be a list of strings"
    return None


def _validate_report_collected_files(data: Mapping[str, Any]) -> str | None:
    if data["selected"] and not data["collected_files"]:
        return "gate report has selected nodes with empty collected_files"
    if _find_duplicates(data["collected_files"]):
        return "gate report collected_files contains duplicate paths"
    return None


def _validate_gate_report_payload(
    data: Any,
    expected_run_id: str,
    expected_mode: str,
    *,
    expected_repo_root: Path | None = None,
) -> str | None:
    key_err = _validate_report_keys_and_version(data)
    if key_err is not None:
        return key_err
    checks = (
        lambda: _validate_report_identity_and_status(data, expected_run_id, expected_mode),
        lambda: _validate_report_timing_and_lists(data),
        lambda: _validate_report_collected_files(data),
        lambda: _validate_report_runtime_origin(data.get("runtime_origin"), expected_repo_root),
        lambda: _validate_report_summary_block(data.get("summary")),
        lambda: _validate_report_item_markers_map(data.get("item_markers"), data["selected"]),
        lambda: _validate_report_purity_fields(data),
        lambda: _check_report_errors(data),
    )
    for check in checks:
        check_err = check()
        if check_err is not None:
            return check_err
    return None


def _check_report_errors(data: Mapping[str, Any]) -> str | None:
    if data.get("collection_errors"):
        return f"collection error(s): {data['collection_errors'][0]}"
    if data.get("internal_errors"):
        return f"pytest internal error(s): {data['internal_errors'][0]}"
    return None


def _load_valid_gate_report(
    report_path: Path,
    expected_run_id: str,
    expected_mode: str,
    *,
    expected_repo_root: Path | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not report_path.is_file():
        return None, f"missing finalized gate report: {report_path}"
    try:
        data = _strict_json_loads(report_path.read_text(encoding="utf-8"), label=str(report_path.name))
    except (OSError, ValueError) as exc:
        return None, f"malformed gate report {report_path}: {type(exc).__name__}: {exc}"
    err = _validate_gate_report_payload(
        data, expected_run_id, expected_mode, expected_repo_root=expected_repo_root
    )
    return (None, err) if err else (data, None)


def _find_duplicates(items: list[str]) -> list[str]:
    counts = Counter(items)
    return sorted(key for key, count in counts.items() if count > 1)


def _check_node_selection_sets(
    report: Mapping[str, Any],
    expected_selected: list[str],
    expected_deselected: list[str],
) -> list[str]:
    obs_sel = report.get("selected")
    obs_des = report.get("deselected")
    if not isinstance(obs_sel, list) or not isinstance(obs_des, list):
        return ["gate report missing selected/deselected lists"]
    errors: list[str] = []
    for label, vals in (("selected", obs_sel), ("deselected", obs_des)):
        dups = _find_duplicates(vals)
        if dups:
            errors.extend(_bounded_diff_lines(f"DUPLICATE {label}", dups))
    exp_sel_set, obs_sel_set = set(expected_selected), set(obs_sel)
    exp_des_set, obs_des_set = set(expected_deselected), set(obs_des)
    errors.extend(_bounded_diff_lines("OVERLAP selected/deselected", sorted(obs_sel_set & obs_des_set)))
    errors.extend(_bounded_diff_lines("MISSING selected", sorted(exp_sel_set - obs_sel_set)))
    errors.extend(_bounded_diff_lines("UNEXPECTED selected", sorted(obs_sel_set - exp_sel_set)))
    errors.extend(_bounded_diff_lines("MISSING deselected", sorted(exp_des_set - obs_des_set)))
    errors.extend(_bounded_diff_lines("UNEXPECTED deselected", sorted(obs_des_set - exp_des_set)))
    return errors


def _phase_lists(node_phases: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    return (
        list(node_phases.get("setup") or ()),
        list(node_phases.get("call") or ()),
        list(node_phases.get("teardown") or ()),
    )


_ALLOWED_PHASE_OUTCOMES = frozenset({"passed", "skipped"})


def _first_disallowed_outcome(all_outcomes: tuple[str, ...]) -> str | None:
    for outcome in all_outcomes:
        if outcome not in _ALLOWED_PHASE_OUTCOMES:
            return str(outcome)
    return None


def _find_phase_record_error(
    nodeid: str,
    setup: list[str],
    call: list[str],
    teardown: list[str],
) -> str | None:
    if not setup or not teardown:
        return f"{nodeid}: incomplete setup/teardown phases (setup={setup}, call={call}, teardown={teardown})"
    if any(len(ph) > 1 for ph in (setup, call, teardown)):
        return f"{nodeid}: duplicate phase execution (setup={setup}, call={call}, teardown={teardown})"
    disallowed = _first_disallowed_outcome((*setup, *call, *teardown))
    return f"{nodeid}: disallowed outcome '{disallowed}'" if disallowed is not None else None


def _is_valid_skip_phase(setup: list[str], call: list[str], teardown: list[str]) -> bool:
    if teardown != ["passed"]:
        return False
    return (setup == ["skipped"] and not call) or (setup == ["passed"] and call == ["skipped"])


def _check_skipped_or_passed_phase(
    nodeid: str,
    setup: list[str],
    call: list[str],
    teardown: list[str],
) -> tuple[str | None, bool]:
    if setup == ["passed"] and call == ["passed"] and teardown == ["passed"]:
        return None, False
    if _is_valid_skip_phase(setup, call, teardown):
        return None, True
    return f"{nodeid}: invalid phase record (setup={setup}, call={call}, teardown={teardown})", False


def _classify_node_phase_record(nodeid: str, node_phases: Any) -> tuple[str | None, bool]:
    if not isinstance(node_phases, dict):
        return f"{nodeid}: missing phase record", False
    unknown_phases = sorted(set(node_phases.keys()) - _ALLOWED_PHASE_KEYS)
    if unknown_phases:
        return f"{nodeid}: unexpected extra phase key(s) {unknown_phases}", False
    for ph_key, ph_vals in node_phases.items():
        if not _is_str_list(ph_vals):
            return f"{nodeid}: phase {ph_key!r} must be a list of strings", False
    setup, call, teardown = _phase_lists(node_phases)
    err = _find_phase_record_error(nodeid, setup, call, teardown)
    if err is not None:
        return err, False
    return _check_skipped_or_passed_phase(nodeid, setup, call, teardown)


def _audit_report_phases(
    phases: Any,
    expected_selected: list[str],
) -> tuple[list[str], int, int]:
    if not isinstance(phases, dict):
        return ["gate report missing phases mapping"], 0, 0
    errors: list[str] = []
    unexpected_nodes = sorted(set(phases.keys()) - set(expected_selected))
    errors.extend(_bounded_diff_lines("UNEXPECTED phase node", unexpected_nodes))
    skipped_count = 0
    passed_count = 0
    for nodeid in expected_selected:
        err, is_skip = _classify_node_phase_record(nodeid, phases.get(nodeid))
        if err is not None:
            errors.append(err)
        elif is_skip:
            skipped_count += 1
        else:
            passed_count += 1
    return errors, passed_count, skipped_count


def _format_verification_failures(
    tier_name: str,
    elapsed: float,
    all_errors: list[str],
) -> StepOutcome:
    detail_lines = all_errors[:40]
    if len(all_errors) > 40:
        detail_lines.append(f"... ({len(all_errors) - 40} more)")
    return StepOutcome(
        tier_name,
        False,
        elapsed,
        f"{tier_name} population/terminal verification failed ({len(all_errors)} issue(s))",
        details="\n".join(detail_lines),
        certifying=False,
    )


def _build_skip_report_outcome(
    tier_name: str,
    elapsed: float,
    passed_count: int,
    skipped_count: int,
    *,
    allow_skip: bool,
    allow_all_skipped_opt_in: bool,
    hint: str,
    details: str,
) -> StepOutcome:
    if allow_skip and (passed_count > 0 or allow_all_skipped_opt_in):
        return StepOutcome(
            tier_name,
            True,
            elapsed,
            f"{passed_count} passed, {skipped_count} skipped (--allow-skip; non-certifying)",
            details=details,
            skipped=True,
            certifying=False,
        )
    return StepOutcome(
        tier_name,
        False,
        elapsed,
        f"{tier_name} reported skipped tests ({passed_count} passed, {skipped_count} skipped) -- {hint}",
        details=details,
        certifying=False,
    )


def _check_report_exitstatus_and_markers(
    report: Mapping[str, Any],
    expected_selected: list[str],
    expected_item_markers: Mapping[str, list[str]] | None,
) -> list[str]:
    errors: list[str] = []
    exitstatus = report.get("exitstatus")
    if type(exitstatus) is not int or exitstatus != 0:
        errors.append(f"unexpected nonzero or non-integer report exitstatus: {exitstatus!r}")
    if expected_item_markers is None:
        return errors
    obs_markers = report.get("item_markers")
    if not isinstance(obs_markers, dict):
        errors.append("gate report missing item_markers mapping")
        return errors
    remarked = _find_remarked_nodes(expected_selected, obs_markers, expected_item_markers)
    errors.extend(_bounded_diff_lines("REMARKED execute", remarked))
    return errors


def _reconcile_report_summary_totals(
    report: Mapping[str, Any],
    passed_count: int,
    skipped_count: int,
    expected_selected: list[str],
    expected_deselected: list[str],
    proc_outcome: StepOutcome,
) -> list[str]:
    errors: list[str] = []
    summary = report.get("summary") or {}
    expected_summary = {
        "selected": len(expected_selected),
        "deselected": len(expected_deselected),
        "passed": passed_count,
        "skipped": skipped_count,
        "failed": 0,
        "errors": 0,
        "xfailed": 0,
        "xpassed": 0,
    }
    for key, exp_val in expected_summary.items():
        obs_val = summary.get(key)
        if obs_val != exp_val:
            errors.append(f"summary.{key} mismatch (report={obs_val!r}, computed={exp_val!r})")
    parsed_stdout = _parse_pytest_summary(proc_outcome)
    if parsed_stdout is None:
        errors.append("missing or malformed pytest stdout summary line")
    else:
        if parsed_stdout.passed != passed_count:
            errors.append(f"stdout passed mismatch (stdout={parsed_stdout.passed}, report={passed_count})")
        if parsed_stdout.skipped != skipped_count:
            errors.append(f"stdout skipped mismatch (stdout={parsed_stdout.skipped}, report={skipped_count})")
        if parsed_stdout.deselected != len(expected_deselected):
            errors.append(
                f"stdout deselected mismatch (stdout={parsed_stdout.deselected}, expected={len(expected_deselected)})"
            )
        if parsed_stdout.failed or parsed_stdout.errors or parsed_stdout.xfailed or parsed_stdout.xpassed:
            errors.append("stdout summary reported failed/error/xfail/xpass outcomes")
    return errors


def _check_e1_purity_and_session_budget(
    tier_name: str,
    report: Mapping[str, Any],
    *,
    enforce_e1_purity: bool,
    max_session_seconds: float | None,
    parent_elapsed: float,
) -> tuple[list[str], str]:
    errors: list[str] = []
    if enforce_e1_purity:
        if report.get("e1_purity_enforced") is not True:
            errors.append(f"{tier_name} missing required e1_purity_enforced=True attestation")
        violations = list(report.get("e1_purity_violations") or ())
        if violations:
            errors.append(f"{tier_name} purity sentinel detected {len(violations)} boundary violation(s):")
            for item in violations[:20]:
                errors.append(f"  - {item['nodeid']} [{item['phase']}]: {item['operation']}")
    session_s = float(report["session_duration_s"])
    overhead_s = max(0.0, parent_elapsed - session_s)
    timing_note = f"session={session_s:.2f}s, parent_overhead={overhead_s:.2f}s"
    if max_session_seconds is not None and session_s >= max_session_seconds:
        errors.append(
            f"{tier_name} session budget exceeded: {session_s:.2f}s >= {max_session_seconds:.2f}s "
            f"(parent_overhead={overhead_s:.2f}s)"
        )
    return errors, timing_note


def _check_e2_wall_budget_and_smoke_ucs(
    tier_name: str,
    selected: list[str],
    *,
    wall_elapsed: float,
    max_wall_seconds: float | None,
    require_smoke_ucs: bool,
) -> list[str]:
    errors: list[str] = []
    if require_smoke_ucs:
        missing_ucs = [
            prefix for prefix in REQUIRED_SMOKE_UC_PREFIXES
            if not any(nid.startswith(prefix) for nid in selected)
        ]
        if missing_ucs:
            errors.append(f"{tier_name} missing required smoke UC coverage: {', '.join(missing_ucs)}")
    if max_wall_seconds is not None and wall_elapsed >= max_wall_seconds:
        errors.append(
            f"{tier_name} wall-time budget exceeded: {wall_elapsed:.2f}s >= {max_wall_seconds:.2f}s"
        )
    return errors


def _verify_tier_execution_report(
    tier_name: str,
    report_path: Path,
    expected_run_id: str,
    expected_selected: list[str],
    expected_deselected: list[str],
    *,
    allow_skip: bool,
    hint: str,
    elapsed: float,
    proc_outcome: StepOutcome,
    allow_all_skipped_opt_in: bool = False,
    expected_item_markers: Mapping[str, list[str]] | None = None,
    expected_repo_root: Path | None = None,
    enforce_e1_purity: bool = False,
    max_session_seconds: float | None = None,
    max_wall_seconds: float | None = None,
    require_smoke_ucs: bool = False,
) -> StepOutcome:
    report, load_err = _load_valid_gate_report(
        report_path, expected_run_id, "execute", expected_repo_root=expected_repo_root
    )
    if not proc_outcome.ok:
        extra = ""
        if report is not None and report.get("e1_purity_violations"):
            p_errs, _ = _check_e1_purity_and_session_budget(
                tier_name, report, enforce_e1_purity=True, max_session_seconds=None, parent_elapsed=elapsed
            )
            extra = "\n" + "\n".join(p_errs)
        return StepOutcome(
            tier_name,
            False,
            elapsed,
            proc_outcome.summary,
            details=(proc_outcome.details or proc_outcome.summary) + extra,
            certifying=False,
        )
    if load_err or report is None:
        msg = f"{tier_name} report verification failed: {load_err}"
        return StepOutcome(tier_name, False, elapsed, msg, details=proc_outcome.details or msg, certifying=False)
    sel_errors = _check_node_selection_sets(report, expected_selected, expected_deselected)
    sel_errors.extend(_check_report_exitstatus_and_markers(report, expected_selected, expected_item_markers))
    phase_errors, passed_count, skipped_count = _audit_report_phases(report.get("phases"), expected_selected)
    sum_errors = _reconcile_report_summary_totals(
        report, passed_count, skipped_count, expected_selected, expected_deselected, proc_outcome
    )
    e1_errors, timing_note = _check_e1_purity_and_session_budget(
        tier_name,
        report,
        enforce_e1_purity=enforce_e1_purity,
        max_session_seconds=max_session_seconds,
        parent_elapsed=elapsed,
    )
    e2_errors = _check_e2_wall_budget_and_smoke_ucs(
        tier_name,
        expected_selected,
        wall_elapsed=elapsed,
        max_wall_seconds=max_wall_seconds,
        require_smoke_ucs=require_smoke_ucs,
    )
    all_errors = sel_errors + phase_errors + sum_errors + e1_errors + e2_errors
    if all_errors:
        return _format_verification_failures(tier_name, elapsed, all_errors)
    if skipped_count > 0:
        return _build_skip_report_outcome(
            tier_name,
            elapsed,
            passed_count,
            skipped_count,
            allow_skip=allow_skip,
            allow_all_skipped_opt_in=allow_all_skipped_opt_in,
            hint=hint,
            details=proc_outcome.details,
        )
    evaluated = _evaluate_mandatory_pytest_outcome(
        proc_outcome,
        allow_skip=allow_skip,
        hint=hint,
        expected_deselected=len(expected_deselected),
        allow_all_skipped_opt_in=allow_all_skipped_opt_in,
    )
    if evaluated.ok and (max_session_seconds is not None or max_wall_seconds is not None):
        return StepOutcome(
            evaluated.name,
            evaluated.ok,
            elapsed,
            f"{evaluated.summary} ({timing_note})",
            details=evaluated.details,
            skipped=evaluated.skipped,
            certifying=evaluated.certifying,
        )
    return evaluated


def _build_discovery_command(
    spec: TierSpec,
    extra_targets: tuple[str, ...],
    disc_path: Path,
    disc_id: str,
    basetemp: Path | None = None,
) -> list[str]:
    cmd = [sys.executable, "-m", "pytest"]
    if spec.config_file:
        cmd.extend(["-c", spec.config_file])
    if basetemp is not None:
        cmd.append(f"--basetemp={basetemp}")
    cmd.extend([
        *extra_targets,
        "--collect-only",
        "-o",
        "addopts=",
        "-p",
        _GATE_PLUGIN_MODULE,
        "--kw-gate-report",
        str(disc_path),
        "--kw-gate-run-id",
        disc_id,
        "--kw-gate-mode",
        "collect",
        "--kw-gate-repo-root",
        str(REPO_ROOT),
        "-q",
    ])
    return cmd


def _norm_file_key(raw_path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(str(raw_path))))


def _missing_manifest_test_files(tests_dir: Path) -> list[str]:
    missing: list[str] = []
    for tier, allowed in CANONICAL_TEST_MANIFEST.items():
        tier_dir = tests_dir / tier
        missing.extend(
            f"tests/{tier}/{name}"
            for name in sorted(allowed)
            if name.startswith("test_") and not (tier_dir / name).is_file()
        )
    return missing


def _check_canonical_file_integrity(tier_name: str) -> str | None:
    tests_dir = REPO_ROOT / "tests"
    missing = _missing_manifest_test_files(tests_dir)
    if missing:
        return "\n".join(_bounded_diff_lines(f"{tier_name} missing manifest file(s)", missing))
    unlisted = _unlisted_canonical_files(tests_dir)
    if unlisted:
        return "\n".join(_bounded_diff_lines(f"{tier_name} unlisted canonical test file(s)", unlisted))
    return None


def _check_discovered_files(
    spec: TierSpec,
    extra_targets: tuple[str, ...],
    report: Mapping[str, Any],
) -> str | None:
    del extra_targets, report
    if spec.inventory_key is not None:
        return _check_canonical_file_integrity(spec.name)
    return None


def _split_by_selector(
    spec: TierSpec,
    collected: list[str],
    item_markers: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    selected: list[str] = []
    deselected: list[str] = []
    for nid in collected:
        target = selected if spec.selector(nid, frozenset(item_markers.get(nid) or ())) else deselected
        target.append(nid)
    return selected, deselected


def _load_inventory_for_partition(
    spec: TierSpec,
    inventory: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any] | None, str | None]:
    if inventory is not None:
        return inventory, None
    try:
        return _load_reviewed_inventory(), None
    except (OSError, ValueError) as exc:
        return None, f"{spec.name} invalid reviewed inventory: {exc}"


def _partition_discovered_nodes(
    spec: TierSpec,
    report: Mapping[str, Any],
    *,
    inventory: Mapping[str, Any] | None = None,
) -> tuple[list[str], list[str], str, str | None]:
    collected = list(report.get("selected") or ())
    dups = _find_duplicates(collected)
    if dups:
        return [], [], "", "\n".join(_bounded_diff_lines(f"{spec.name} duplicate collected IDs", dups))
    item_markers = report.get("item_markers") or {}
    expected_selected, expected_deselected = _split_by_selector(spec, collected, item_markers)
    if not expected_selected:
        return [], [], "", f"{spec.name} discovery selected 0 tests"
    if spec.inventory_key is None:
        return expected_selected, expected_deselected, "", None
    active_inv, inv_load_err = _load_inventory_for_partition(spec, inventory)
    if inv_load_err is not None or active_inv is None:
        return [], [], "", inv_load_err
    ok_inv, inv_err = _verify_full_inventory_contract(
        spec, collected, item_markers, expected_selected, expected_deselected, active_inv
    )
    return ([], [], "", inv_err) if not ok_inv else (expected_selected, expected_deselected, "", None)


def _safe_report_stem(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name)


def _discover_tier_population(
    spec: TierSpec,
    *,
    temp_dir: Path,
    extra_targets: tuple[str, ...] = (),
    env: Mapping[str, str] | None = None,
    inventory: Mapping[str, Any] | None = None,
) -> tuple[list[str], list[str], str, str | None]:
    safe_name = _safe_report_stem(spec.name)
    disc_id = f"collect-{safe_name}-{uuid.uuid4().hex}"
    disc_path = temp_dir / f"{disc_id}.json"
    cmd = _build_discovery_command(spec, extra_targets, disc_path, disc_id, basetemp=temp_dir / "bt_collect")
    outcome = _run_subprocess(
        f"{spec.name}:discover",
        cmd,
        timeout=300,
        env=env,
        log_dir=temp_dir / "logs",
        strip_pytest_addopts=True,
    )
    if not outcome.ok:
        return [], [], "", f"{spec.name} discovery failed: {outcome.summary}\n{outcome.details}"
    report, load_err = _load_valid_gate_report(disc_path, disc_id, "collect", expected_repo_root=REPO_ROOT)
    if load_err or report is None:
        return [], [], "", f"{spec.name} discovery report invalid: {load_err}"
    file_err = _check_discovered_files(spec, extra_targets, report)
    if file_err is not None:
        return [], [], "", file_err
    return _partition_discovered_nodes(spec, report, inventory=inventory)


def _build_execute_command(
    spec: TierSpec,
    extra_targets: tuple[str, ...],
    extra_exec_args: tuple[str, ...],
    exec_path: Path,
    exec_id: str,
    basetemp: Path | None = None,
) -> list[str]:
    cmd = [sys.executable, "-m", "pytest"]
    if spec.config_file:
        cmd.extend(["-c", spec.config_file])
    if basetemp is not None:
        cmd.append(f"--basetemp={basetemp}")
    cmd.extend([
        *extra_targets,
        *spec.pytest_args,
        *extra_exec_args,
        "-p",
        _GATE_PLUGIN_MODULE,
        "--kw-gate-report",
        str(exec_path),
        "--kw-gate-run-id",
        exec_id,
        "--kw-gate-mode",
        "execute",
        "--kw-gate-repo-root",
        str(REPO_ROOT),
    ])
    if spec.enforce_e1_purity:
        cmd.append("--kw-gate-enforce-e1-purity")
    return cmd


def _attach_info_note(verified: StepOutcome, info_note: str) -> StepOutcome:
    if verified.ok and info_note and not verified.details:
        return StepOutcome(
            verified.name,
            verified.ok,
            verified.elapsed,
            verified.summary,
            details=info_note,
            skipped=verified.skipped,
            certifying=verified.certifying,
        )
    return verified


def _run_verified_pytest_tier(
    spec: TierSpec,
    *,
    allow_skip: bool = False,
    extra_targets: tuple[str, ...] = (),
    extra_exec_args: tuple[str, ...] = (),
    env: Mapping[str, str] | None = None,
    inventory: Mapping[str, Any] | None = None,
) -> StepOutcome:
    admission_err = _validate_gate_admission(spec.name, env=env)
    if admission_err is not None:
        return admission_err
    step_env = _static_step_env() if (env is None and spec.use_static_env) else env
    t0 = time.monotonic()
    immutable_inv: Mapping[str, Any] | None = inventory
    if spec.inventory_key is not None and immutable_inv is None:
        immutable_inv, inv_err = _load_inventory_for_partition(spec, None)
        if inv_err is not None or immutable_inv is None:
            return StepOutcome(
                spec.name, False, time.monotonic() - t0, inv_err or "invalid inventory",
                details=inv_err or "invalid inventory", certifying=False,
            )
    with tempfile.TemporaryDirectory(prefix="kw-gate-") as tmp_str:
        tmp_dir = Path(tmp_str)
        expected_selected, expected_deselected, info_note, disc_err = _discover_tier_population(
            spec, temp_dir=tmp_dir, extra_targets=extra_targets, env=step_env, inventory=immutable_inv
        )
        if disc_err is not None:
            return StepOutcome(
                spec.name, False, time.monotonic() - t0, disc_err.splitlines()[0], details=disc_err, certifying=False
            )
        exec_id = f"exec-{_safe_report_stem(spec.name)}-{uuid.uuid4().hex}"
        exec_path = tmp_dir / f"{exec_id}.json"
        expected_item_markers = immutable_inv.get("item_markers") if immutable_inv is not None else None
        cmd = _build_execute_command(
            spec, extra_targets, extra_exec_args, exec_path, exec_id, basetemp=tmp_dir / "bt_exec"
        )
        proc_outcome = _run_subprocess(
            spec.name, cmd, timeout=3600, env=step_env, log_dir=tmp_dir / "logs", strip_pytest_addopts=True
        )
        verified = _verify_tier_execution_report(
            spec.name,
            exec_path,
            exec_id,
            expected_selected,
            expected_deselected,
            allow_skip=allow_skip,
            hint=spec.hint,
            elapsed=time.monotonic() - t0,
            proc_outcome=proc_outcome,
            allow_all_skipped_opt_in=spec.allow_all_skipped_opt_in,
            expected_item_markers=expected_item_markers,
            expected_repo_root=REPO_ROOT,
            enforce_e1_purity=spec.enforce_e1_purity,
            max_session_seconds=spec.max_session_seconds,
            max_wall_seconds=spec.max_wall_seconds,
            require_smoke_ucs=spec.require_smoke_ucs,
        )
    return _attach_info_note(verified, info_note)


_TIER_SPECS: dict[str, TierSpec] = {
    "pytest:static": TierSpec(
        name="pytest:static",
        inventory_key="pytest:static",
        pytest_args=("-m", "static", "-k", "not test_all_javascript_files_pass_node_syntax_check", "-q", "--tb=short"),
        hint=f"set {WIKI_ENV_VAR} (or link openspec/ + wiki/) or pass --allow-skip",
        selector=lambda nid, m: "static" in m and "test_all_javascript_files_pass_node_syntax_check" not in nid.lower(),
        use_static_env=True,
    ),
    "E1": TierSpec(
        name="E1",
        inventory_key="unit",
        pytest_args=("-m", "unit", "-q", "--tb=short"),
        hint="resolve skipped or unexecuted tests in E1 or pass --allow-skip",
        selector=lambda _nid, m: "unit" in m,
        enforce_e1_purity=True,
        max_session_seconds=E1_MAX_SESSION_SECONDS,
    ),
    "E2": TierSpec(
        name="E2",
        inventory_key="e2",
        pytest_args=("-m", "static or smoke", "-q", "--tb=short"),
        hint="resolve skipped or unexecuted tests in E2 or pass --allow-skip",
        selector=lambda _nid, m: "static" in m or "smoke" in m,
        use_static_env=True,
        max_wall_seconds=E2_MAX_WALL_SECONDS,
        require_smoke_ucs=True,
    ),
    "E3": TierSpec(
        name="E3",
        inventory_key="integration",
        pytest_args=("-m", "integration and not clone", "-q", "--tb=short"),
        hint="resolve skipped or unexecuted tests in E3 or pass --allow-skip",
        selector=lambda _nid, m: "integration" in m and "clone" not in m,
    ),
    "E4": TierSpec(
        name="E4",
        inventory_key="e2e",
        pytest_args=("-m", "e2e", "-q", "--tb=short"),
        hint="resolve skipped or unexecuted tests in E4 or pass --allow-skip",
        selector=lambda _nid, m: "e2e" in m,
    ),
    "E5": TierSpec(
        name="E5",
        inventory_key="ahk",
        pytest_args=("-m", "ahk", "-q", "--tb=short"),
        hint="expose AHK host or pass --allow-skip",
        selector=lambda _nid, m: "ahk" in m,
        allow_all_skipped_opt_in=True,
    ),
    "E6": TierSpec(
        name="E6",
        inventory_key=None,
        pytest_args=(
            "verification/test_live_reliability.py",
            "verification/test_live_translation_provider.py",
            "-q",
            "--tb=short",
        ),
        hint="enable live E6 provider verification explicitly",
        selector=lambda _nid, _m: True,
        config_file=None,
        mandatory_accounting=False,
    ),
    "clone": TierSpec(
        name="clone",
        inventory_key="clone",
        pytest_args=("-m", "clone", "-q", "--tb=short"),
        hint="initialize live DB clone prerequisites or pass --allow-skip",
        selector=lambda _nid, m: "clone" in m,
        allow_all_skipped_opt_in=True,
    ),
    "holdout": TierSpec(
        name="holdout",
        inventory_key=None,
        pytest_args=("-q", "--tb=short"),
        hint="fix skipped holdout acceptance tests or pass --allow-skip",
        selector=lambda _nid, _m: True,
        config_file=None,
        allow_all_skipped_opt_in=True,
    ),
    "canonical:pytest": TierSpec(
        name="canonical:pytest",
        inventory_key="canonical",
        pytest_args=("-m", "not static and not ahk and not clone", "-q", "--tb=short"),
        hint="resolve skipped or unexecuted tests in canonical:pytest or pass --allow-skip",
        selector=lambda _nid, m: "static" not in m and "ahk" not in m and "clone" not in m,
    ),
    "combined": TierSpec(
        name="combined",
        inventory_key="combined",
        pytest_args=("-m", "not ahk and not clone", "-q", "--tb=short"),
        hint="resolve skipped or unexecuted tests in combined or pass --allow-skip",
        selector=lambda _nid, m: "ahk" not in m and "clone" not in m,
        use_static_env=True,
    ),
    "legacy": TierSpec(
        name="legacy",
        inventory_key=None,
        pytest_args=("-m", "legacy", "-q", "--tb=short"),
        hint="legacy frozen baseline execution",
        selector=lambda _nid, _m: True,
        config_file=None,
        mandatory_accounting=False,
    ),
}


def _run_pytest_tier(
    name: str,
    args: list[str],
    compact: bool,
    *,
    allow_skip: bool = False,
    mandatory_accounting: bool = True,
) -> int:
    if mandatory_accounting and name in _TIER_SPECS:
        final = _run_verified_pytest_tier(_TIER_SPECS[name], allow_skip=allow_skip)
        _print_outcome(final, compact)
        return 0 if final.ok else 1
    admission_err = _validate_gate_admission(name)
    if admission_err is not None:
        _print_outcome(admission_err, compact)
        return 1
    outcome = _run_subprocess(
        name,
        [sys.executable, "-m", "pytest", *args],
        timeout=3600,
        clear_live_e6=(name != "E6"),
    )
    final = (
        _evaluate_mandatory_pytest_outcome(
            outcome,
            allow_skip=allow_skip,
            hint=f"resolve skipped or unexecuted tests in {name} or pass --allow-skip",
        )
        if mandatory_accounting
        else outcome
    )
    _print_outcome(final, compact)
    return 0 if final.ok else 1


def _parse_pytest_summary(outcome: StepOutcome) -> PytestOutcomeCounts | None:
    lines = [line.strip() for line in outcome.details.splitlines() if line.strip()]
    if not lines and outcome.summary:
        lines = [outcome.summary.strip()]
    for line in reversed(lines):
        if _PYTEST_SUMMARY_LINE_RE.search(line):
            passed_m = _PYTEST_PASSED_RE.search(line)
            skipped_m = _PYTEST_SKIPPED_RE.search(line)
            failed_m = _PYTEST_FAILED_RE.search(line)
            errors_m = _PYTEST_ERRORS_RE.search(line)
            deselected_m = _PYTEST_DESELECTED_RE.search(line)
            xfailed_m = _PYTEST_XFAILED_RE.search(line)
            xpassed_m = _PYTEST_XPASSED_RE.search(line)
            return PytestOutcomeCounts(
                passed=int(passed_m.group(1)) if passed_m else 0,
                skipped=int(skipped_m.group(1)) if skipped_m else 0,
                failed=int(failed_m.group(1)) if failed_m else 0,
                errors=int(errors_m.group(1)) if errors_m else 0,
                deselected=int(deselected_m.group(1)) if deselected_m else 0,
                xfailed=int(xfailed_m.group(1)) if xfailed_m else 0,
                xpassed=int(xpassed_m.group(1)) if xpassed_m else 0,
            )
    return None


def _check_mandatory_summary_errors(
    outcome: StepOutcome,
    parsed: PytestOutcomeCounts,
    expected_deselected: int,
) -> str | None:
    if parsed.failed > 0 or parsed.errors > 0:
        return f"{outcome.name} reported failing/erroring tests ({outcome.summary})"
    if parsed.xfailed > 0 or parsed.xpassed > 0:
        return f"{outcome.name} reported disallowed xfail/xpass ({outcome.summary})"
    if parsed.deselected != expected_deselected:
        return (
            f"{outcome.name} deselection mismatch "
            f"(observed={parsed.deselected}, expected={expected_deselected}; {outcome.summary})"
        )
    return None


def _handle_mandatory_skips(
    outcome: StepOutcome,
    parsed: PytestOutcomeCounts,
    *,
    allow_skip: bool,
    allow_all_skipped_opt_in: bool,
    hint: str,
) -> StepOutcome:
    if allow_skip and (parsed.passed > 0 or allow_all_skipped_opt_in):
        return StepOutcome(
            outcome.name,
            True,
            outcome.elapsed,
            f"{outcome.summary} (--allow-skip; non-certifying)",
            details=outcome.details,
            skipped=True,
            certifying=False,
        )
    return StepOutcome(
        outcome.name,
        False,
        outcome.elapsed,
        f"{outcome.name} reported skipped tests ({outcome.summary}) -- {hint}",
        details=outcome.details,
        certifying=False,
    )


def _evaluate_mandatory_pytest_outcome(
    outcome: StepOutcome,
    *,
    allow_skip: bool,
    hint: str,
    expected_deselected: int = 0,
    allow_all_skipped_opt_in: bool = False,
) -> StepOutcome:
    if not outcome.ok:
        return outcome
    parsed = _parse_pytest_summary(outcome)
    if parsed is None:
        return StepOutcome(
            outcome.name,
            False,
            outcome.elapsed,
            f"{outcome.name} missing or malformed pytest summary ({outcome.summary})",
            details=outcome.details,
            certifying=False,
        )
    summary_err = _check_mandatory_summary_errors(outcome, parsed, expected_deselected)
    if summary_err is not None:
        return StepOutcome(outcome.name, False, outcome.elapsed, summary_err, details=outcome.details, certifying=False)
    if parsed.skipped > 0:
        return _handle_mandatory_skips(
            outcome, parsed, allow_skip=allow_skip, allow_all_skipped_opt_in=allow_all_skipped_opt_in, hint=hint
        )
    if parsed.passed <= 0:
        return StepOutcome(
            outcome.name,
            False,
            outcome.elapsed,
            f"{outcome.name} executed 0 tests ({outcome.summary})",
            details=outcome.details,
            certifying=False,
        )
    return outcome


def _evaluate_skip_sensitive_outcome(
    outcome: StepOutcome,
    allow_skip: bool,
    hint: str,
    *,
    expected_deselected: int = 0,
    allow_all_skipped_opt_in: bool = False,
) -> StepOutcome:
    return _evaluate_mandatory_pytest_outcome(
        outcome,
        allow_skip=allow_skip,
        hint=hint,
        expected_deselected=expected_deselected,
        allow_all_skipped_opt_in=allow_all_skipped_opt_in,
    )


def _evaluate_e5_outcome(outcome: StepOutcome, allow_skip: bool) -> StepOutcome:
    return _evaluate_mandatory_pytest_outcome(
        outcome,
        allow_skip=allow_skip,
        hint="expose AHK host or pass --allow-skip",
        allow_all_skipped_opt_in=True,
    )


def _run_e5(compact: bool, allow_skip: bool = False) -> int:
    final = _run_verified_pytest_tier(_TIER_SPECS["E5"], allow_skip=allow_skip)
    _print_outcome(final, compact)
    return 0 if final.ok else 1


def _is_inside_repo_root(target: Path, repo_root: Path = REPO_ROOT) -> bool:
    try:
        target.resolve().relative_to(repo_root.resolve())
        return True
    except ValueError:
        return False


def _sha256_file(path: Path) -> tuple[str, int]:
    raw = path.read_bytes()
    return hashlib.sha256(raw).hexdigest(), len(raw)


def _validate_holdout_file_digest_section(
    holdout_dir: Path,
    section: Mapping[str, Any],
    label: str,
) -> list[str]:
    errors: list[str] = []
    for rel_name, meta in section.items():
        if (
            not isinstance(rel_name, str)
            or not rel_name.strip()
            or rel_name.startswith(("/", "\\"))
            or ".." in rel_name
        ):
            errors.append(f"invalid relative path in holdout {label}")
            continue
        if not isinstance(meta, dict):
            errors.append(f"malformed digest metadata in holdout {label}")
            continue
        exp_sha = meta.get("sha256")
        exp_bytes = meta.get("bytes")
        if not isinstance(exp_sha, str) or len(exp_sha) != 64 or not _is_exact_int(exp_bytes) or exp_bytes <= 0:
            errors.append(f"invalid sha256/byte spec in holdout {label}")
            continue
        file_path = (holdout_dir / rel_name).resolve()
        if not _is_inside_repo_root(file_path, holdout_dir) or not file_path.is_file():
            errors.append(f"missing holdout file listed in {label}")
            continue
        actual_sha, actual_bytes = _sha256_file(file_path)
        if actual_bytes <= 0 or actual_bytes != exp_bytes or actual_sha != exp_sha:
            errors.append(f"holdout file content digest mismatch in {label}")
    return errors


def _check_holdout_root_location(holdout_dir: Path, synthetic_fixture_mode: bool) -> str | None:
    if synthetic_fixture_mode:
        return None
    temp_root = Path(tempfile.gettempdir()).resolve()
    if _is_inside_repo_root(holdout_dir, REPO_ROOT) or _is_inside_repo_root(holdout_dir, temp_root):
        return "certifying holdout root must reside outside public repository and temporary directories"
    return None


def _load_holdout_baseline_json(inv_file: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not inv_file.is_file():
        return None, "missing separately reviewed private holdout baseline inventory"
    try:
        raw = _strict_json_loads(inv_file.read_text(encoding="utf-8"), label=_HOLDOUT_INVENTORY_NAME)
    except (OSError, ValueError) as exc:
        return None, f"malformed private holdout baseline: {type(exc).__name__}"
    if not isinstance(raw, dict) or set(raw.keys()) != _HOLDOUT_INV_TOP_KEYS:
        return None, "invalid private holdout baseline schema keys"
    if not _is_exact_int(raw.get("schema_version")) or raw["schema_version"] != 1:
        return None, "invalid private holdout baseline schema_version"
    return raw, None


def _validate_holdout_baseline_sections(raw: Mapping[str, Any]) -> str | None:
    test_files = raw.get("test_files")
    support_files = raw.get("support_files")
    if not isinstance(test_files, dict) or not test_files or not isinstance(support_files, dict):
        return "private holdout baseline must declare non-empty test_files and object support_files"
    node_ids = raw.get("node_ids")
    if not _is_str_list(node_ids) or not node_ids or not _is_exact_int(raw.get("total_collected")):
        return "private holdout baseline missing valid node_ids/total_collected"
    return None


def _has_valid_marker_lists(item_markers: Mapping[str, Any]) -> bool:
    for markers in item_markers.values():
        if not _is_str_list(markers):
            return False
    return True


def _validate_holdout_baseline_nodes(raw: Mapping[str, Any]) -> str | None:
    node_ids = raw["node_ids"]
    if len(set(node_ids)) != len(node_ids) or len(node_ids) != raw["total_collected"]:
        return "private holdout baseline node_ids/total_collected mismatch"
    item_markers = raw.get("item_markers")
    if not isinstance(item_markers, dict) or set(item_markers.keys()) != set(node_ids):
        return "private holdout baseline item_markers key mismatch"
    if not _has_valid_marker_lists(item_markers):
        return "private holdout baseline item_markers values must be lists of strings"
    return None


def _discover_holdout_disk_files(holdout_dir: Path) -> tuple[set[str], set[str]]:
    disk_tests = {
        p.relative_to(holdout_dir).as_posix()
        for p in holdout_dir.rglob("test_*.py")
        if "__pycache__" not in p.parts
    }
    disk_support = {
        p.relative_to(holdout_dir).as_posix()
        for p in holdout_dir.rglob("*.py")
        if "__pycache__" not in p.parts and not p.name.startswith("test_")
    }
    return disk_tests, disk_support


def _verify_holdout_disk_and_digests(
    holdout_dir: Path,
    test_files: Mapping[str, Any],
    support_files: Mapping[str, Any],
) -> str | None:
    disk_tests, disk_support = _discover_holdout_disk_files(holdout_dir)
    if disk_tests != set(test_files.keys()):
        return f"private holdout test file population drift (disk={len(disk_tests)}, baseline={len(test_files)})"
    if disk_support != set(support_files.keys()):
        return (
            f"private holdout support file population drift "
            f"(disk={len(disk_support)}, baseline={len(support_files)})"
        )
    errors = _validate_holdout_file_digest_section(holdout_dir, test_files, "test_files")
    errors.extend(_validate_holdout_file_digest_section(holdout_dir, support_files, "support_files"))
    return "; ".join(errors[:5]) if errors else None


def _validate_loaded_holdout_baseline(holdout_dir: Path, raw: Mapping[str, Any]) -> str | None:
    err = _validate_holdout_baseline_sections(raw)
    if err is not None:
        return err
    err = _validate_holdout_baseline_nodes(raw)
    if err is not None:
        return err
    return _verify_holdout_disk_and_digests(holdout_dir, raw["test_files"], raw["support_files"])


def _load_and_verify_holdout_baseline(
    holdout_dir: Path,
    *,
    inventory_path: Path | None = None,
    synthetic_fixture_mode: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    loc_err = _check_holdout_root_location(holdout_dir, synthetic_fixture_mode)
    if loc_err is not None:
        return None, loc_err
    inv_file = inventory_path if inventory_path is not None else (holdout_dir / _HOLDOUT_INVENTORY_NAME)
    raw, load_err = _load_holdout_baseline_json(inv_file)
    if raw is None:
        return None, load_err
    val_err = _validate_loaded_holdout_baseline(holdout_dir, raw)
    if val_err is not None:
        return None, val_err
    return raw, None


def _normalize_holdout_nodeid(nodeid: str, holdout_dir: Path) -> str:
    file_part, sep, suffix = nodeid.partition("::")
    cand = Path(file_part)
    if cand.is_absolute():
        abs_f = cand.resolve()
    else:
        under_holdout = (holdout_dir / file_part).resolve()
        under_repo = (REPO_ROOT / file_part).resolve()
        if under_holdout.is_file():
            abs_f = under_holdout
        elif under_repo.is_file() and _is_inside_repo_root(under_repo, holdout_dir):
            abs_f = under_repo
        else:
            abs_f = under_holdout
    rel_f = abs_f.relative_to(holdout_dir).as_posix()
    return f"{rel_f}{sep}{suffix}"


def _verify_holdout_discovery_against_baseline(
    holdout_dir: Path,
    selected: list[str],
    obs_markers: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> str | None:
    try:
        rel_selected = [_normalize_holdout_nodeid(nid, holdout_dir) for nid in selected]
    except ValueError:
        return "private holdout discovery returned node outside holdout root"
    if _find_duplicates(rel_selected):
        return "private holdout discovery returned duplicate node identities"
    exp_set = set(baseline["node_ids"])
    obs_set = set(rel_selected)
    if obs_set != exp_set:
        return (
            f"private holdout node identity mismatch "
            f"(missing={len(exp_set - obs_set)}, extra={len(obs_set - exp_set)}, "
            f"observed={len(obs_set)}, baseline={len(exp_set)})"
        )
    exp_markers = baseline["item_markers"]
    remarked_count = 0
    for raw_nid, rel_nid in zip(selected, rel_selected):
        if sorted(set(obs_markers.get(raw_nid) or ())) != sorted(set(exp_markers.get(rel_nid) or ())):
            remarked_count += 1
    if remarked_count:
        return f"private holdout marker drift detected on {remarked_count} node(s)"
    return None


def _resolve_holdout_dir_or_outcome(
    source_env: Mapping[str, str],
    allow_skip: bool,
    t0: float,
) -> tuple[Path | None, StepOutcome | None]:
    raw = source_env.get(HOLDOUT_ENV_VAR, "").strip()
    if not raw:
        if allow_skip:
            msg = f"{HOLDOUT_ENV_VAR} not set; skipping external black-box acceptance (--allow-skip)"
            return None, StepOutcome("holdout", True, time.monotonic() - t0, msg, skipped=True, certifying=False)
        msg = f"{HOLDOUT_ENV_VAR} not set (set {HOLDOUT_ENV_VAR} or pass --allow-skip)"
        return None, StepOutcome("holdout", False, time.monotonic() - t0, msg, certifying=False)
    holdout_dir = Path(raw).resolve()
    if not holdout_dir.is_dir():
        return None, StepOutcome(
            "holdout", False, time.monotonic() - t0, "private holdout directory not found", certifying=False
        )
    return holdout_dir, None


def _discover_holdout_in_tempdir(
    spec: TierSpec,
    holdout_dir: Path,
    baseline: Mapping[str, Any],
    source_env: Mapping[str, str],
    tmp_dir: Path,
    t0: float,
) -> tuple[dict[str, Any] | None, StepOutcome | None]:
    disc_id = f"collect-holdout-{uuid.uuid4().hex}"
    disc_path = tmp_dir / f"{disc_id}.json"
    disc_cmd = _build_discovery_command(spec, (str(holdout_dir),), disc_path, disc_id, basetemp=tmp_dir / "bt_c")
    disc_proc = _run_subprocess(
        "holdout:discover", disc_cmd, timeout=300, env=source_env, log_dir=tmp_dir / "logs",
        strip_pytest_addopts=True,
    )
    if not disc_proc.ok:
        return None, StepOutcome(
            "holdout", False, time.monotonic() - t0, "private holdout discovery failed", certifying=False
        )
    disc_report, disc_load_err = _load_valid_gate_report(
        disc_path, disc_id, "collect", expected_repo_root=REPO_ROOT
    )
    if disc_load_err or disc_report is None:
        return None, StepOutcome(
            "holdout", False, time.monotonic() - t0, "private holdout discovery report invalid", certifying=False
        )
    drift_err = _verify_holdout_discovery_against_baseline(
        holdout_dir, disc_report["selected"], disc_report["item_markers"], baseline
    )
    if drift_err is not None:
        return None, StepOutcome("holdout", False, time.monotonic() - t0, drift_err, certifying=False)
    return disc_report, None


def _execute_holdout_with_discovery(
    spec: TierSpec,
    holdout_dir: Path,
    disc_report: Mapping[str, Any],
    source_env: Mapping[str, str],
    tmp_dir: Path,
    allow_skip: bool,
    t0: float,
) -> StepOutcome:
    exec_id = f"exec-holdout-{uuid.uuid4().hex}"
    exec_path = tmp_dir / f"{exec_id}.json"
    exec_cmd = _build_execute_command(
        spec,
        (str(holdout_dir),),
        ("-W", "error::pytest.PytestUnhandledThreadExceptionWarning"),
        exec_path,
        exec_id,
        basetemp=tmp_dir / "bt_e",
    )
    exec_proc = _run_subprocess(
        "holdout", exec_cmd, timeout=3600, env=source_env, log_dir=tmp_dir / "logs", strip_pytest_addopts=True
    )
    return _verify_tier_execution_report(
        "holdout",
        exec_path,
        exec_id,
        disc_report["selected"],
        disc_report["deselected"],
        allow_skip=allow_skip,
        hint=spec.hint,
        elapsed=time.monotonic() - t0,
        proc_outcome=exec_proc,
        allow_all_skipped_opt_in=spec.allow_all_skipped_opt_in,
        expected_item_markers=disc_report["item_markers"],
        expected_repo_root=REPO_ROOT,
    )


def _format_redacted_holdout_outcome(
    verified: StepOutcome,
    n_total: int,
    synthetic_fixture_mode: bool,
) -> StepOutcome:
    is_cert = verified.ok and verified.certifying and (not synthetic_fixture_mode)
    if verified.ok:
        mode_note = "synthetic fixture mode (non-certifying)" if synthetic_fixture_mode else "baseline digest verified"
        summary = (
            f"private holdout passed with skips (--allow-skip; {mode_note})"
            if verified.skipped
            else f"{n_total}/{n_total} private holdout test(s) passed ({mode_note})"
        )
        return StepOutcome("holdout", True, verified.elapsed, summary, skipped=verified.skipped, certifying=is_cert)
    reason_tag = "skipped tests disallowed" if "skipped" in verified.summary.lower() else "verification failed"
    return StepOutcome(
        "holdout",
        False,
        verified.elapsed,
        f"private holdout {reason_tag} (baseline_nodes={n_total}; private details redacted)",
        certifying=False,
    )


def _prepare_holdout_context(
    source_env: Mapping[str, str],
    allow_skip: bool,
    inventory_path: Path | None,
    synthetic_fixture_mode: bool,
    t0: float,
) -> tuple[Path | None, dict[str, Any] | None, StepOutcome | None]:
    admission_err = _validate_gate_admission("holdout", env=source_env)
    if admission_err is not None:
        return None, None, admission_err
    holdout_dir, early = _resolve_holdout_dir_or_outcome(source_env, allow_skip, t0)
    if holdout_dir is None:
        return None, None, early
    baseline, base_err = _load_and_verify_holdout_baseline(
        holdout_dir, inventory_path=inventory_path, synthetic_fixture_mode=synthetic_fixture_mode
    )
    if baseline is None:
        msg = base_err if base_err is not None else "holdout baseline error"
        return None, None, StepOutcome("holdout", False, time.monotonic() - t0, msg, certifying=False)
    return holdout_dir, baseline, None


def _run_holdout_temp_session(
    holdout_dir: Path,
    baseline: Mapping[str, Any],
    source_env: Mapping[str, str],
    allow_skip: bool,
    t0: float,
) -> StepOutcome:
    spec = _TIER_SPECS["holdout"]
    with tempfile.TemporaryDirectory(prefix="kw-holdout-") as tmp_str:
        tmp_dir = Path(tmp_str)
        disc_report, disc_fail = _discover_holdout_in_tempdir(spec, holdout_dir, baseline, source_env, tmp_dir, t0)
        if disc_report is None:
            return (
                disc_fail
                if disc_fail is not None
                else StepOutcome("holdout", False, 0.0, "discovery error", certifying=False)
            )
        return _execute_holdout_with_discovery(spec, holdout_dir, disc_report, source_env, tmp_dir, allow_skip, t0)


def _run_holdout(
    compact: bool,
    allow_skip: bool = False,
    *,
    env: Mapping[str, str] | None = None,
    inventory_path: Path | None = None,
    synthetic_fixture_mode: bool = False,
) -> int:
    t0 = time.monotonic()
    source_env = os.environ if env is None else env
    holdout_dir, baseline, early = _prepare_holdout_context(
        source_env, allow_skip, inventory_path, synthetic_fixture_mode, t0
    )
    if holdout_dir is None or baseline is None:
        outcome = early if early is not None else StepOutcome("holdout", False, 0.0, "holdout error", certifying=False)
        _print_outcome(outcome, compact)
        return 0 if outcome.ok else 1
    verified = _run_holdout_temp_session(holdout_dir, baseline, source_env, allow_skip, t0)
    redacted = _format_redacted_holdout_outcome(verified, len(baseline["node_ids"]), synthetic_fixture_mode)
    _print_outcome(redacted, compact)
    return 0 if redacted.ok else 1


def _load_e7_json_artifact(
    artifact_path: Path,
    label: str,
    missing_label: str,
) -> tuple[dict[str, Any] | None, str | None]:
    if not artifact_path.is_file():
        return None, f"missing {missing_label}: {artifact_path.name}"
    try:
        data = _strict_json_loads(artifact_path.read_text(encoding="utf-8"), label=label)
    except (OSError, ValueError) as exc:
        return None, f"malformed {label}: {exc}"
    if not isinstance(data, dict) or data.get("finalized") is not True:
        return None, f"{missing_label} was not finalized"
    return data, None


def _check_e7_artifact_identity(
    data: Mapping[str, Any],
    *,
    expected_run_id: str | None,
    expected_head: str | None,
    kind: str,
) -> str | None:
    if expected_run_id is not None and data.get("run_id") != expected_run_id:
        return f"stale {kind} run_id (expected {expected_run_id!r}, got {data.get('run_id')!r})"
    if expected_head is not None and data.get("head") != expected_head:
        return f"{kind} head mismatches current repository revision"
    return None


def _check_e7_benchmark_status(data: Mapping[str, Any]) -> str | None:
    if not _is_zero_exact_int(data.get("exit_code")) or data.get("error") is not None:
        return f"benchmark recorded failure (exit_code={data.get('exit_code')!r}, error={data.get('error')!r})"
    if data.get("enforce_budgets") is not True or data.get("release_certifying") is not True:
        return "benchmark artifact is not release-certifying"
    if data.get("firewall_violations") or not _is_zero_exact_int(data.get("firewall_violation_total", 0)):
        return "benchmark recorded firewall violation(s)"
    return None


def _is_matching_budget_scale(scale: Any, expected_scale: float) -> bool:
    return not isinstance(scale, bool) and isinstance(scale, (int, float)) and float(scale) == expected_scale


def _check_e7_benchmark_profile(
    data: Mapping[str, Any],
    *,
    release_sizes: tuple[int, ...],
    release_samples: int,
    release_scale: float,
) -> str | None:
    if tuple(data.get("sizes") or ()) != release_sizes:
        return f"benchmark sizes {data.get('sizes')!r} != release profile {list(release_sizes)}"
    samples = data.get("samples")
    if not _is_exact_int(samples) or samples < release_samples:
        return f"benchmark samples {samples!r} < release minimum {release_samples}"
    scale = data.get("budget_scale")
    if not _is_matching_budget_scale(scale, release_scale):
        return f"benchmark budget_scale {scale!r} != {release_scale}"
    if data.get("budget_violations"):
        return f"benchmark recorded {len(data['budget_violations'])} budget violation(s)"
    return None


def _check_e7_benchmark_preconditions(
    data: Mapping[str, Any],
    *,
    expected_run_id: str | None,
    expected_head: str | None,
    release_sizes: tuple[int, ...],
    release_samples: int,
    release_scale: float,
) -> str | None:
    err = _check_e7_artifact_identity(
        data, expected_run_id=expected_run_id, expected_head=expected_head, kind="benchmark"
    )
    if err is not None:
        return err
    err = _check_e7_benchmark_status(data)
    if err is not None:
        return err
    return _check_e7_benchmark_profile(
        data, release_sizes=release_sizes, release_samples=release_samples, release_scale=release_scale
    )


def _verify_e7_benchmark_artifact(
    measurements_path: Path,
    *,
    expected_run_id: str | None = None,
    expected_head: str | None = None,
) -> tuple[bool, str]:
    from scripts.benchmark_release_interactions import (
        RELEASE_BENCH_SAMPLES,
        RELEASE_BENCH_SIZES,
        RELEASE_BUDGET_SCALE,
        evaluate_latency_budgets,
    )

    data, load_err = _load_e7_json_artifact(measurements_path, "measurements.json", "benchmark measurements.json")
    if data is None:
        return False, load_err or "malformed measurements.json"
    pre_err = _check_e7_benchmark_preconditions(
        data,
        expected_run_id=expected_run_id,
        expected_head=expected_head,
        release_sizes=RELEASE_BENCH_SIZES,
        release_samples=RELEASE_BENCH_SAMPLES,
        release_scale=RELEASE_BUDGET_SCALE,
    )
    if pre_err is not None:
        return False, pre_err
    indep_violations = evaluate_latency_budgets(
        data,
        budget_scale=RELEASE_BUDGET_SCALE,
        require_complete=True,
        expected_sizes=RELEASE_BENCH_SIZES,
        expected_samples=RELEASE_BENCH_SAMPLES,
    )
    if indep_violations:
        return False, (
            f"independent benchmark audit failed ({len(indep_violations)} violation(s)): {indep_violations[0]}"
        )
    return True, (
        f"verified release benchmark artifact (sizes={list(RELEASE_BENCH_SIZES)}, "
        f"samples={data['samples']}, scale={RELEASE_BUDGET_SCALE}, 0 violations)"
    )


def _check_e7_golden_status(data: Mapping[str, Any]) -> str | None:
    if data.get("status") != "pass" or data.get("checks_passed") is not True:
        return f"golden summary status={data.get('status')!r}, checks_passed={data.get('checks_passed')!r}"
    if data.get("dry_run") is not False or data.get("release_certifying") is not True:
        return "golden summary is dry-run or not release-certifying"
    return None


def _check_e7_golden_errors(data: Mapping[str, Any]) -> str | None:
    if data.get("firewall_violations") or not _is_zero_exact_int(data.get("firewall_violation_total", 0)):
        return "golden summary recorded firewall violation(s)"
    if data.get("completeness_errors") or data.get("error") is not None:
        return f"golden summary recorded error: {data.get('error') or data.get('completeness_errors')}"
    return None


def _check_e7_golden_preconditions(
    data: Mapping[str, Any],
    *,
    expected_run_id: str | None,
    expected_head: str | None,
) -> str | None:
    err = _check_e7_artifact_identity(
        data, expected_run_id=expected_run_id, expected_head=expected_head, kind="golden"
    )
    if err is not None:
        return err
    err = _check_e7_golden_status(data)
    if err is not None:
        return err
    return _check_e7_golden_errors(data)


def _check_e7_golden_runs(data: Mapping[str, Any]) -> tuple[int, str | None]:
    from profiling.run_goldens import GOLDEN_FIXTURE_BOUNDS, _validate_golden_summary_entries

    runs = data.get("runs")
    if not isinstance(runs, list) or len(runs) != len(GOLDEN_FIXTURE_BOUNDS):
        got = len(runs) if isinstance(runs, list) else 0
        return 0, f"expected {len(GOLDEN_FIXTURE_BOUNDS)} golden runs, found {got}"
    dummy_runs = [{"dir": Path(name)} for name in GOLDEN_FIXTURE_BOUNDS]
    entry_errors = _validate_golden_summary_entries(dummy_runs, runs, require_all_fixtures=True, dry_run=False)
    if entry_errors:
        return 0, f"independent golden audit failed: {entry_errors[0]}"
    return len(runs), None


def _verify_e7_golden_artifact(
    summary_path: Path,
    *,
    expected_run_id: str | None = None,
    expected_head: str | None = None,
) -> tuple[bool, str]:
    from profiling.run_goldens import GOLDEN_FIXTURE_BOUNDS

    data, load_err = _load_e7_json_artifact(summary_path, "isolated_golden_summary.json", "golden summary")
    if data is None:
        return False, load_err or "malformed isolated_golden_summary.json"
    pre_err = _check_e7_golden_preconditions(
        data, expected_run_id=expected_run_id, expected_head=expected_head
    )
    if pre_err is not None:
        return False, pre_err
    run_count, run_err = _check_e7_golden_runs(data)
    if run_err is not None:
        return False, run_err
    return True, f"verified {run_count}/{len(GOLDEN_FIXTURE_BOUNDS)} isolated non-dry golden fixtures"


def _evaluate_e7_step_outcome(
    outcome: StepOutcome,
    *,
    artifact_path: Path | None = None,
    expected_run_id: str | None = None,
    expected_head: str | None = None,
) -> StepOutcome:
    if not outcome.ok:
        return StepOutcome(
            outcome.name, False, outcome.elapsed, outcome.summary, details=outcome.details, certifying=False
        )
    if artifact_path is None:
        return StepOutcome(
            outcome.name,
            False,
            outcome.elapsed,
            f"{outcome.name} missing required structured artifact (stdout text alone is insufficient)",
            details=outcome.details,
            certifying=False,
        )
    if outcome.name == "E7:benchmarks":
        ok_art, msg_art = _verify_e7_benchmark_artifact(
            artifact_path, expected_run_id=expected_run_id, expected_head=expected_head
        )
    else:
        ok_art, msg_art = _verify_e7_golden_artifact(
            artifact_path, expected_run_id=expected_run_id, expected_head=expected_head
        )
    if not ok_art:
        return StepOutcome(
            outcome.name,
            False,
            outcome.elapsed,
            f"{outcome.name} artifact reconciliation failed: {msg_art}",
            details=outcome.details or msg_art,
            certifying=False,
        )
    return StepOutcome(outcome.name, True, outcome.elapsed, msg_art, details=outcome.details, certifying=True)


def _current_repo_head() -> str | None:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True
    )
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _cleanup_e7_temp_dir(base_dir: Path, compact: bool) -> bool:
    try:
        shutil.rmtree(base_dir)
        return True
    except OSError as exc:
        _print_outcome(
            StepOutcome("E7:cleanup", False, 0.0, f"failed to clean E7 temp dir: {exc}", certifying=False),
            compact,
        )
        return False


def _resolve_e7_base_dir(output_root: Path | None, run_stamp: str) -> Path:
    if output_root is not None:
        return output_root.resolve()
    return (Path(tempfile.gettempdir()) / "kardenwort-e7-gate" / f"attempt-{run_stamp}").resolve()


def _build_e7_steps(base_dir: Path, run_stamp: str) -> tuple[tuple[str, list[str], Path, str], ...]:
    bench_dir = base_dir / "benchmarks"
    goldens_dir = base_dir / "goldens"
    bench_dir.mkdir(parents=True, exist_ok=True)
    goldens_dir.mkdir(parents=True, exist_ok=True)
    bench_run_id = f"e7-bench-{run_stamp}"
    golden_run_id = f"e7-goldens-{run_stamp}"
    return (
        (
            "E7:benchmarks",
            [
                sys.executable,
                "scripts/benchmark_release_interactions.py",
                "--output",
                str(bench_dir),
                "--run-id",
                bench_run_id,
            ],
            bench_dir / "measurements.json",
            bench_run_id,
        ),
        (
            "E7:goldens",
            [
                sys.executable,
                "profiling/run_goldens.py",
                "--isolated",
                "--isolated-dir",
                str(goldens_dir),
                "--run-id",
                golden_run_id,
            ],
            goldens_dir / "isolated_golden_summary.json",
            golden_run_id,
        ),
    )


def _execute_e7_steps(
    steps: tuple[tuple[str, list[str], Path, str], ...],
    *,
    head: str,
    compact: bool,
) -> bool:
    for name, cmd, artifact_path, run_id in steps:
        raw_outcome = _run_subprocess(name, cmd, timeout=1800)
        outcome = _evaluate_e7_step_outcome(
            raw_outcome,
            artifact_path=artifact_path,
            expected_run_id=run_id,
            expected_head=head,
        )
        _print_outcome(outcome, compact)
        if not outcome.ok:
            return False
    return True


def _run_e7(compact: bool, *, output_root: Path | None = None) -> int:
    head = _current_repo_head()
    if head is None:
        _print_outcome(
            StepOutcome("E7", False, 0.0, "failed to resolve current git HEAD for E7 verification", certifying=False),
            compact,
        )
        return 1
    run_stamp = uuid.uuid4().hex[:12]
    base_dir = _resolve_e7_base_dir(output_root, run_stamp)
    steps = _build_e7_steps(base_dir, run_stamp)
    if not _execute_e7_steps(steps, head=head, compact=compact):
        return 1
    if output_root is None and not _cleanup_e7_temp_dir(base_dir, compact):
        return 1
    return 0


def _entropy_untracked_clutter(repo_root: Path = REPO_ROOT) -> tuple[int, list[str], str | None]:
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--", "scratch", "tmp", "debug.log"],
        cwd=repo_root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or f"git status exited {proc.returncode}"
        return 0, [], f"SCAN_ERROR: git status failed ({err})"
    items = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return len(items), items, None


def _unlisted_canonical_files(tests_dir: Path) -> list[str]:
    extra: list[str] = []
    for tier, allowed in CANONICAL_TEST_MANIFEST.items():
        tier_dir = tests_dir / tier
        if tier_dir.is_dir():
            extra.extend(f"tests/{tier}/{p.name}" for p in sorted(tier_dir.glob("*.py")) if p.name not in allowed)
    return extra


def _entropy_unlisted_tests(repo_root: Path = REPO_ROOT) -> tuple[int, list[str]]:
    tests_dir = repo_root / "tests"
    legacy_paths = sorted(tests_dir.glob("test_*.py"))
    unlisted = [f"tests/{p.name}" for p in legacy_paths if p.name not in FROZEN_LEGACY_TEST_FILES]
    unlisted.extend(_unlisted_canonical_files(tests_dir))
    if (tests_dir / "holdout").exists():
        unlisted.append("tests/holdout/")
    return len(unlisted), unlisted


def _extract_debug_catch_identities(rel: str, text: str) -> list[str]:
    seen_counts: Counter[str] = Counter()
    identities: list[str] = []
    for match in _JS_CATCH_DEBUG_RE.finditer(text):
        prefix = text[: match.start()]
        enclosing = "<module>"
        for func_m in _JS_ENCLOSING_FUNC_RE.finditer(prefix):
            enclosing = func_m.group(1) or func_m.group(2)
        window = text[match.start() : match.end() + 180]
        tag_m = _JS_DEBUG_TAG_RE.search(window)
        tag = tag_m.group(2) if tag_m else "<dynamic>"
        base = f"{rel}::{enclosing}::{tag}"
        seen_counts[base] += 1
        ident = base if seen_counts[base] == 1 else f"{base}#{seen_counts[base]}"
        identities.append(ident)
    return identities


def _collect_js_entropy_data(
    repo_root: Path = REPO_ROOT,
) -> tuple[dict[str, set[str]], dict[str, set[str]], list[str], list[str], list[str]]:
    web_dir = repo_root / "web"
    assets_dir = repo_root / "assets"
    scan_errors: list[str] = []
    if not web_dir.is_dir() or not assets_dir.is_dir():
        scan_errors.append(
            f"SCAN_ERROR: missing JS roots under {repo_root} "
            f"(web={web_dir.is_dir()}, assets={assets_dir.is_dir()})"
        )
        return {}, {}, [], [], scan_errors
    js_files = sorted(list(web_dir.rglob("*.js")) + list(assets_dir.rglob("*.js")))
    if not js_files:
        scan_errors.append(f"SCAN_ERROR: discovered 0 JS files under {web_dir} and {assets_dir}")
        return {}, {}, [], [], scan_errors
    func_defs: dict[str, set[str]] = {}
    win_exports: dict[str, set[str]] = {}
    debug_catches: list[str] = []
    chunks: list[str] = []
    for path in js_files:
        rel = path.relative_to(repo_root).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            scan_errors.append(f"SCAN_ERROR: failed reading {rel}: {type(exc).__name__}: {exc}")
            continue
        chunks.append(text)
        for name in _JS_FUNC_RE.findall(text):
            func_defs.setdefault(name, set()).add(rel)
        for name in _JS_WIN_EXPORT_RE.findall(text):
            win_exports.setdefault(name, set()).add(rel)
        debug_catches.extend(_extract_debug_catch_identities(rel, text))
    return func_defs, win_exports, debug_catches, chunks, scan_errors


def _dead_window_exports(
    win_exports: dict[str, set[str]],
    chunks: list[str],
    repo_root: Path = REPO_ROOT,
) -> tuple[list[str], list[str]]:
    extras = [repo_root / "web" / "index.html", repo_root / "kardenwort_desk.py"]
    extra_texts: list[str] = []
    scan_errors: list[str] = []
    for p in extras:
        if p.is_file():
            try:
                extra_texts.append(p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as exc:
                scan_errors.append(f"SCAN_ERROR: failed reading {p.name}: {type(exc).__name__}: {exc}")
    corpus = "\n".join(chunks + extra_texts)
    ident_counts = Counter(_JS_IDENT_RE.findall(corpus))
    assign_counts = Counter(_JS_WIN_EXPORT_RE.findall(corpus))
    dead = [
        f"window.{name} ({', '.join(sorted(files))})"
        for name, files in sorted(win_exports.items())
        if ident_counts[name] <= assign_counts[name]
    ]
    return dead, scan_errors


def _load_entropy_dispositions(
    path: Path = _ENTROPY_DISPOSITIONS_PATH,
) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    try:
        raw = _strict_json_loads(path.read_text(encoding="utf-8"), label=str(path.name))
    except (OSError, ValueError) as exc:
        return None, f"SCAN_ERROR: cannot load entropy dispositions {path}: {type(exc).__name__}: {exc}"
    if not isinstance(raw, dict):
        return None, f"SCAN_ERROR: entropy dispositions {path} must be a JSON object"
    required = ("js_duplicates", "dead_window", "console_debug")
    out: dict[str, dict[str, Any]] = {}
    for key in required:
        val = raw.get(key)
        if not isinstance(val, dict):
            return None, f"SCAN_ERROR: entropy dispositions missing object section '{key}'"
        out[key] = val
    return out, None


def _evaluate_entropy_category(
    step_name: str,
    observed_items: list[str],
    reviewed_map: Mapping[str, Any],
    *,
    elapsed: float,
    evidence_ref: str,
    scan_errors: list[str] | None = None,
) -> StepOutcome:
    errors = list(scan_errors or [])
    invalid_lines: list[str] = []
    for key, meta in sorted(reviewed_map.items()):
        if any(ch in key for ch in _WILDCARD_CHARS):
            invalid_lines.append(f"INVALID: wildcard forbidden in disposition '{key}'")
            continue
        if not isinstance(meta, dict):
            invalid_lines.append(f"INVALID: disposition '{key}' must be an object with evidence and reason")
            continue
        ev = str(meta.get("evidence") or "").strip()
        rs = str(meta.get("reason") or "").strip()
        if not ev or not rs:
            invalid_lines.append(f"INVALID: disposition '{key}' missing non-empty evidence or reason")

    observed_set = set(observed_items)
    reviewed_set = set(reviewed_map.keys())
    unexpected = sorted(observed_set - reviewed_set)
    stale = sorted(reviewed_set - observed_set)

    failure_lines: list[str] = []
    failure_lines.extend(errors)
    failure_lines.extend(invalid_lines)
    failure_lines.extend(f"UNEXPECTED: {item}" for item in unexpected)
    failure_lines.extend(f"STALE: {item}" for item in stale)
    if failure_lines:
        summary = (
            f"{len(unexpected)} unexpected, {len(stale)} stale, "
            f"{len(invalid_lines)} invalid, {len(errors)} scan error(s) "
            f"(observed={len(observed_set)}, reviewed={len(reviewed_set)})"
        )
        return StepOutcome(step_name, False, elapsed, summary, details="\n".join(failure_lines))

    summary = (
        f"{len(observed_set)} reviewed intentional identities "
        f"(0 unexpected, 0 stale; evidence={evidence_ref})"
    )
    details = "\n".join(f"  - {item}" for item in sorted(observed_set))
    return StepOutcome(step_name, True, elapsed, summary, details=details)


def _run_entropy(
    compact: bool,
    *,
    repo_root: Path = REPO_ROOT,
    dispositions_path: Path = _ENTROPY_DISPOSITIONS_PATH,
) -> int:
    t0 = time.perf_counter()
    clutter_n, clutter, clutter_err = _entropy_untracked_clutter(repo_root)
    unlisted_n, unlisted = _entropy_unlisted_tests(repo_root)
    func_defs, win_exports, debug_catches, chunks, js_scan_errors = _collect_js_entropy_data(repo_root)
    dup_helpers = [f"{name}: {', '.join(sorted(files))}" for name, files in sorted(func_defs.items()) if len(files) > 1]
    dead_wins, dead_scan_errors = _dead_window_exports(win_exports, chunks, repo_root)
    dispositions, disp_err = _load_entropy_dispositions(dispositions_path)
    elapsed = time.perf_counter() - t0
    evidence_ref = (
        dispositions_path.relative_to(repo_root).as_posix()
        if dispositions_path.is_relative_to(repo_root)
        else str(dispositions_path)
    )

    outcomes: list[StepOutcome] = []
    if clutter_err:
        outcomes.append(StepOutcome("entropy:clutter", False, elapsed, clutter_err, details=clutter_err))
    else:
        outcomes.append(
            StepOutcome(
                "entropy:clutter",
                clutter_n == 0,
                elapsed,
                f"{clutter_n} untracked scratch/tmp/debug.log entries",
                details="\n".join(f"UNEXPECTED: {item}" for item in clutter),
            )
        )
    outcomes.append(
        StepOutcome(
            "entropy:test_manifest",
            unlisted_n == 0,
            elapsed,
            f"{unlisted_n} unlisted test files outside manifests",
            details="\n".join(f"UNEXPECTED: {item}" for item in unlisted),
        )
    )
    if dispositions is None:
        err_msg = disp_err or "SCAN_ERROR: entropy dispositions unavailable"
        for name in ("entropy:js_duplicates", "entropy:dead_window", "entropy:console_debug"):
            outcomes.append(StepOutcome(name, False, elapsed, err_msg, details=err_msg))
    else:
        outcomes.append(
            _evaluate_entropy_category(
                "entropy:js_duplicates",
                dup_helpers,
                dispositions["js_duplicates"],
                elapsed=elapsed,
                evidence_ref=evidence_ref,
                scan_errors=js_scan_errors,
            )
        )
        outcomes.append(
            _evaluate_entropy_category(
                "entropy:dead_window",
                dead_wins,
                dispositions["dead_window"],
                elapsed=elapsed,
                evidence_ref=evidence_ref,
                scan_errors=js_scan_errors + dead_scan_errors,
            )
        )
        outcomes.append(
            _evaluate_entropy_category(
                "entropy:console_debug",
                debug_catches,
                dispositions["console_debug"],
                elapsed=elapsed,
                evidence_ref=evidence_ref,
                scan_errors=js_scan_errors,
            )
        )

    all_ok = True
    for outcome in outcomes:
        _print_outcome(outcome, compact)
        if not outcome.ok:
            all_ok = False
    return 0 if all_ok else 1


def _run_clone(
    compact: bool,
    allow_skip: bool = False,
    *,
    live_db_path: Path | None = None,
) -> int:
    t0 = time.perf_counter()
    admission_err = _validate_gate_admission("clone")
    if admission_err is not None:
        _print_outcome(admission_err, compact)
        return 1
    db_path = resolve_live_db_path(REPO_ROOT) if live_db_path is None else live_db_path
    if not db_path.is_file():
        if allow_skip:
            _print_outcome(
                StepOutcome(
                    "clone",
                    True,
                    time.perf_counter() - t0,
                    f"live SQLite DB not found at {db_path}; skipping Track B clone smoke (--allow-skip)",
                    skipped=True,
                    certifying=False,
                ),
                compact,
            )
            return 0
        _print_outcome(
            StepOutcome(
                "clone",
                False,
                time.perf_counter() - t0,
                f"live SQLite DB not found at {db_path} (initialize live DB or pass --allow-skip)",
                certifying=False,
            ),
            compact,
        )
        return 1
    final = _run_verified_pytest_tier(_TIER_SPECS["clone"], allow_skip=allow_skip)
    _print_outcome(final, compact)
    return 0 if final.ok else 1


def _dispatch_tier(tier: str, compact: bool, allow_skip: bool = False) -> int:
    admission_err = _validate_gate_admission(f"admission:{tier}")
    if admission_err is not None:
        _print_outcome(admission_err, compact)
        return 1
    special_handlers: dict[str, Callable[[bool], int]] = {
        "E0": lambda c: _run_e0(c, allow_skip=allow_skip),
        "E5": lambda c: _run_e5(c, allow_skip=allow_skip),
        "E7": _run_e7,
        "clone": lambda c: _run_clone(c, allow_skip=allow_skip),
        "holdout": lambda c: _run_holdout(c, allow_skip=allow_skip),
        "entropy": _run_entropy,
        "canonical": lambda c: _run_e0(c, allow_skip=allow_skip) or _run_pytest_tier(
            "canonical:pytest",
            list(_TIER_SPECS["canonical:pytest"].pytest_args),
            c,
            allow_skip=allow_skip,
            mandatory_accounting=True,
        ),
    }
    if tier in special_handlers:
        return special_handlers[tier](compact)
    spec = _TIER_SPECS[tier]
    return _run_pytest_tier(
        spec.name,
        list(spec.pytest_args),
        compact,
        allow_skip=allow_skip,
        mandatory_accounting=spec.mandatory_accounting,
    )


def _resolve_protected_state_include_results(tier: str, mode: str) -> bool:
    if mode == "full":
        return True
    if mode == "core":
        return False
    return tier in _CERTIFYING_FULL_TIERS


def _resolve_standin_root(repo_root: Path, env: Mapping[str, str] | None) -> Path | None:
    source_env = os.environ if env is None else env
    raw = str(source_env.get(STANDIN_PROTECTED_ROOT_ENV, "") or "").strip()
    if not raw:
        return None
    candidate = Path(raw).resolve()
    if candidate == repo_root.resolve():
        return None
    return candidate


def _capture_protected_window_snapshot(
    repo_root: Path,
    *,
    include_results_tree: bool,
    standin_root: Path | None = None,
) -> tuple[dict[str, dict[str, dict[str, Any]]], float]:
    t0 = time.perf_counter()
    snaps: dict[str, dict[str, dict[str, Any]]] = {
        "primary": snapshot_protected_assets(repo_root, include_results_tree=include_results_tree)
    }
    if standin_root is not None:
        snaps["standin"] = snapshot_protected_assets(standin_root, include_results_tree=True)
    return snaps, time.perf_counter() - t0


def _is_healthy_clone_sidecar_delta(delta: Mapping[str, Any]) -> bool:
    if delta.get("key") not in _CLONE_SIDECAR_KEYS:
        return False
    b_st = (delta.get("before") or {}).get("status")
    a_st = (delta.get("after") or {}).get("status")
    return b_st not in _UNHEALTHY_ASSET_STATUSES and a_st not in _UNHEALTHY_ASSET_STATUSES


def _evaluate_clone_protected_accounting(
    before: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
    *,
    required_keys: frozenset[str],
    uses_owned_replica: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    all_deltas = diff_protected_assets(before, after, required_keys=required_keys)
    blocking = [d for d in all_deltas if not _is_healthy_clone_sidecar_delta(d)]
    sidecar_deltas = [d for d in all_deltas if _is_healthy_clone_sidecar_delta(d)]
    db_main_unchanged = not any(d.get("key") == "db_main" for d in all_deltas)
    accounting = {
        "track": "B_clone",
        "db_main_unchanged": db_main_unchanged,
        "db_wal_before": (before.get("db_wal") or {}).get("status"),
        "db_wal_after": (after.get("db_wal") or {}).get("status"),
        "db_shm_before": (before.get("db_shm") or {}).get("status"),
        "db_shm_after": (after.get("db_shm") or {}).get("status"),
        "sidecar_delta_keys": [d.get("key") for d in sidecar_deltas],
        "uses_owned_replica": uses_owned_replica,
        "certifies_live_invariance": (not uses_owned_replica) and (len(blocking) == 0),
    }
    return blocking, accounting


def _evaluate_window_deltas(
    before_maps: Mapping[str, Mapping[str, Mapping[str, Any]]],
    after_maps: Mapping[str, Mapping[str, Mapping[str, Any]]],
    *,
    include_results: bool,
    is_clone: bool,
    clone_uses_owned_replica: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    primary_req = _REQUIRED_PROTECTED_ASSET_KEYS if include_results else _CORE_PROTECTED_ASSET_KEYS
    clone_report: dict[str, Any] | None = None
    if is_clone:
        blocking, clone_report = _evaluate_clone_protected_accounting(
            before_maps.get("primary", {}),
            after_maps.get("primary", {}),
            required_keys=primary_req,
            uses_owned_replica=clone_uses_owned_replica,
        )
    else:
        blocking = diff_protected_assets(
            before_maps.get("primary", {}),
            after_maps.get("primary", {}),
            required_keys=primary_req,
        )
    if "standin" in before_maps or "standin" in after_maps:
        standin_deltas = diff_protected_assets(
            before_maps.get("standin", {}),
            after_maps.get("standin", {}),
            required_keys=_REQUIRED_PROTECTED_ASSET_KEYS,
        )
        for item in standin_deltas:
            tagged = dict(item)
            tagged["key"] = f"standin:{tagged.get('key', 'unknown')}"
            blocking.append(tagged)
    return blocking, clone_report


def _write_private_protected_manifest(manifest_path: Path | None, payload: Mapping[str, Any]) -> None:
    if manifest_path is None:
        return
    if manifest_path.is_symlink():
        raise UnsafeTestStorageError(f"Refusing to write protected manifest through symlink: {manifest_path}")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = manifest_path.with_name(f".{manifest_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp_path, manifest_path)


def _execute_with_protected_state_guard(
    tier: str,
    workload_fn: Callable[[], int],
    *,
    compact: bool,
    repo_root: Path = REPO_ROOT,
    env: Mapping[str, str] | None = None,
    protected_mode: str = "auto",
    manifest_path: Path | None = None,
    is_clone: bool = False,
    clone_uses_owned_replica: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run workload_fn inside a before/after protected-asset boundary covering success, failure, timeout, interrupt."""
    run_id = f"gate-{_safe_report_stem(tier)}-{uuid.uuid4().hex[:12]}"
    include_results = _resolve_protected_state_include_results(tier, protected_mode)
    standin_root = _resolve_standin_root(repo_root, env)
    before_maps, pre_s = _capture_protected_window_snapshot(
        repo_root, include_results_tree=include_results, standin_root=standin_root
    )
    workload_rc = 1
    outcome_kind = "failure"
    t_work = time.perf_counter()
    try:
        workload_rc = int(workload_fn())
        outcome_kind = "success" if workload_rc == 0 else "failure"
    except subprocess.TimeoutExpired:
        workload_rc = 124
        outcome_kind = "timeout"
    except KeyboardInterrupt:
        workload_rc = 130
        outcome_kind = "interrupted"
    finally:
        workload_s = time.perf_counter() - t_work
        after_maps, post_s = _capture_protected_window_snapshot(
            repo_root, include_results_tree=include_results, standin_root=standin_root
        )
        blocking_deltas, clone_report = _evaluate_window_deltas(
            before_maps,
            after_maps,
            include_results=include_results,
            is_clone=is_clone,
            clone_uses_owned_replica=clone_uses_owned_replica,
        )
        scope_label = "full" if include_results else "core"
        certifying = include_results and len(blocking_deltas) == 0 and not clone_uses_owned_replica
        if clone_report is not None:
            certifying = certifying and bool(clone_report.get("certifies_live_invariance"))
        report: dict[str, Any] = {
            "run_id": run_id,
            "tier": tier,
            "outcome_kind": outcome_kind,
            "workload_exit": workload_rc,
            "protected_state_scope": scope_label,
            "pre_snapshot_s": round(pre_s, 4),
            "workload_s": round(workload_s, 4),
            "post_snapshot_s": round(post_s, 4),
            "deltas_count": len(blocking_deltas),
            "certifying": certifying,
            "clone_accounting": clone_report,
            "deltas": blocking_deltas,
        }
        _write_private_protected_manifest(manifest_path, report)
        if blocking_deltas:
            details = format_protected_asset_deltas(blocking_deltas)
            summary = (
                f"{len(blocking_deltas)} blocking delta(s) on {outcome_kind} "
                f"(scope={scope_label}, pre={pre_s:.2f}s, post={post_s:.2f}s)"
            )
            _print_outcome(
                StepOutcome(
                    f"protected-state:{tier}",
                    False,
                    pre_s + post_s,
                    summary,
                    details=details,
                    certifying=False,
                ),
                compact,
            )
        else:
            note = "full recursive tree" if include_results else "core classes (full results_dir deferred)"
            if clone_uses_owned_replica:
                note = "owned replica only (does not prove live invariance)"
            summary = f"0 deltas on {outcome_kind} (scope={scope_label}: {note}, pre={pre_s:.2f}s, post={post_s:.2f}s)"
            _print_outcome(
                StepOutcome(
                    f"protected-state:{tier}",
                    True,
                    pre_s + post_s,
                    summary,
                    certifying=certifying,
                ),
                compact,
            )

    final_rc = workload_rc if workload_rc != 0 else (1 if blocking_deltas else 0)
    report["final_exit"] = final_rc
    _write_private_protected_manifest(manifest_path, report)
    return final_rc, report


def _load_stage_protected_manifest(pm_path: Path) -> dict[str, Any]:
    if not pm_path.is_file():
        return {}
    try:
        loaded_pm = _strict_json_loads(pm_path.read_text(encoding="utf-8"), label=pm_path.name)
    except (OSError, ValueError):
        return {}
    return loaded_pm if isinstance(loaded_pm, dict) else {}


def _resolve_stage_parent_exit(outcome: StepOutcome) -> int:
    if outcome.returncode is not None:
        return int(outcome.returncode)
    return 0 if outcome.ok else 1


def _build_snapshot_stage_record(
    tier_name: str,
    cmd: list[str],
    started: str,
    elapsed: float,
    outcome: StepOutcome,
    pm_path: Path,
    stage_log: Path,
    pm_data: Mapping[str, Any],
) -> dict[str, Any]:
    deltas_raw = pm_data.get("deltas_count")
    deltas_int = deltas_raw if type(deltas_raw) is int else None
    pm_ok = bool(pm_data) and deltas_int == 0
    parent_exit = _resolve_stage_parent_exit(outcome)
    return {
        "name": tier_name,
        "command": cmd,
        "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "elapsed_s": elapsed,
        "parent_exit": parent_exit,
        "child_exit": pm_data.get("workload_exit", parent_exit),
        "attempt": 1,
        "measured_scope": pm_data.get("protected_state_scope", "unknown"),
        "protected_deltas": deltas_int,
        "protected_state_manifest": pm_path.name if pm_path.is_file() else None,
        "stage_log": stage_log.name,
        "summary": outcome.summary,
        "ok": bool(outcome.ok and pm_ok),
        "certifying": bool(outcome.ok and pm_ok and pm_data.get("certifying") is True),
    }


def _run_snapshot_check_stage(tier_name: str, log_dir: Path, *, compact: bool = True) -> dict[str, Any]:
    log_dir.mkdir(parents=True, exist_ok=True)
    pm_path = log_dir / f"pm_{_safe_report_stem(tier_name)}.json"
    cmd = [
        sys.executable,
        str(REPO_ROOT / "scripts" / "run_quality_gate.py"),
        "--tier",
        tier_name,
        "--protected-manifest",
        str(pm_path),
    ]
    if compact:
        cmd.append("--compact")
    started = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    outcome = _run_subprocess(f"snapshot:{tier_name}", cmd, timeout=3600, log_dir=log_dir, strip_pytest_addopts=True)
    elapsed = round(max(0.0, time.monotonic() - t0), 4)
    stage_log = log_dir / f"{_safe_report_stem(tier_name)}.log"
    stage_log.write_text(outcome.details or outcome.summary or "", encoding="utf-8", errors="replace")
    pm_data = _load_stage_protected_manifest(pm_path)
    return _build_snapshot_stage_record(tier_name, cmd, started, elapsed, outcome, pm_path, stage_log, pm_data)


def _resolve_snapshot_expected_python(args: argparse.Namespace) -> Path:
    if args.expected_python:
        return Path(args.expected_python).resolve()
    default_venv_py = REPO_ROOT / "venv" / "Scripts" / "python.exe"
    return default_venv_py if default_venv_py.is_file() else Path(sys.executable).resolve()


def _resolve_snapshot_release_log_path(args: argparse.Namespace) -> Path | None:
    if not args.release_log:
        return None
    return Path(args.release_log).resolve()


def _resolve_snapshot_stages(args: argparse.Namespace, default_stages: tuple[str, ...]) -> tuple[str, ...]:
    if not args.snapshot_stages:
        return default_stages
    return tuple(s.strip() for s in args.snapshot_stages.split(",") if s.strip())


def _format_snapshot_check_summary(mode: str, rc: int, receipt: Mapping[str, Any]) -> str:
    if rc == 0:
        return f"snapshot-check ({mode}) passed (run_id={receipt.get('run_id')})"
    err_detail = "; ".join(receipt.get("blocking_errors") or [str(receipt.get("error") or "error")])[:240]
    return f"snapshot-check ({mode}) failed: {err_detail}"


def _run_snapshot_check(args: argparse.Namespace) -> int:
    from scripts import snapshot_check as sc

    t0 = time.monotonic()
    if not args.snapshot_output_dir or not args.sync_registry:
        msg = "snapshot-check requires --snapshot-output-dir (external) and --sync-registry"
        _print_outcome(StepOutcome("snapshot-check", False, time.monotonic() - t0, msg, certifying=False), args.compact)
        return 1
    try:
        registry = sc.load_sync_registry_readonly(Path(args.sync_registry).resolve())
    except (OSError, ValueError) as exc:
        _print_outcome(
            StepOutcome("snapshot-check", False, time.monotonic() - t0, str(exc), certifying=False), args.compact
        )
        return 1
    holdout_raw = os.environ.get(HOLDOUT_ENV_VAR, "").strip()
    holdout_inv = (Path(holdout_raw).resolve() / _HOLDOUT_INVENTORY_NAME) if holdout_raw else None
    rc, receipt = sc.run_snapshot_check_orchestration(
        repo_root=REPO_ROOT,
        mode=args.snapshot_mode,
        output_dir=Path(args.snapshot_output_dir).resolve(),
        registry=registry,
        stage_runner=lambda name, ldir: _run_snapshot_check_stage(name, ldir, compact=args.compact),
        stages=_resolve_snapshot_stages(args, sc.REQUIRED_CERTIFYING_STAGES),
        expected_python=_resolve_snapshot_expected_python(args),
        release_log_path=_resolve_snapshot_release_log_path(args),
        retry_reason=args.retry_reason,
        allow_dirty_vault_log_only=(args.snapshot_mode == "rehearsal"),
        run_bundle_drill=not args.skip_bundle_drill,
        run_remote_proof=not args.skip_remote,
        holdout_inventory_path=holdout_inv,
    )
    summary = _format_snapshot_check_summary(args.snapshot_mode, rc, receipt)
    outcome = StepOutcome("snapshot-check", rc == 0, time.monotonic() - t0, summary, certifying=False)
    _print_outcome(outcome, args.compact)
    return rc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Echeloned quality gate runner for Kardenwort Desk.")
    parser.add_argument("--tier", required=True, choices=TIER_CHOICES, help="Quality gate echelon to run.")
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Compress passing checks to 1 line and emit only failing node IDs and diffs on failure.",
    )
    parser.add_argument(
        "--allow-skip",
        action="store_true",
        default=False,
        help=(
            "Allow skipped mandatory prerequisites "
            "(missing KARDENWORT_HOLDOUT_ROOT, all-skipped E5, missing openspec, missing live DB for clone)."
        ),
    )
    parser.add_argument(
        "--protected-state-mode",
        choices=_PROTECTED_STATE_MODES,
        default="auto",
        help="Outer parent before/after protected-asset inventory scope (auto, core, or full).",
    )
    parser.add_argument(
        "--protected-manifest",
        default=None,
        help="Optional owned file path for writing private before/after protected-state manifest JSON.",
    )
    parser.add_argument(
        "--snapshot-mode",
        choices=("rehearsal", "final"),
        default="rehearsal",
        help="Explicit provisional rehearsal vs final certification state for --tier snapshot-check.",
    )
    parser.add_argument(
        "--snapshot-output-dir",
        default=None,
        help="Fresh append-only private attempt directory strictly external to all participating source trees.",
    )
    parser.add_argument(
        "--sync-registry",
        default=None,
        help="Path to multi-repo-sync.py (parsed read-only via AST) or JSON 20-repo registry.",
    )
    parser.add_argument(
        "--release-log",
        default=None,
        help="Optional path to multi-repo-sync.md for read-only predecessor history-log reconciliation.",
    )
    parser.add_argument(
        "--expected-python",
        default=None,
        help="Expected Python interpreter path for --tier snapshot-check.",
    )
    parser.add_argument(
        "--snapshot-stages",
        default=None,
        help="Optional comma-separated stage subset (marks run incomplete/non-certifying).",
    )
    parser.add_argument(
        "--retry-reason",
        default=None,
        help="Explicit explanation when creating a subsequent attempt directory.",
    )
    parser.add_argument("--skip-bundle-drill", action="store_true", default=False)
    parser.add_argument("--skip-remote", action="store_true", default=False)
    return parser.parse_args(argv)


def _handle_snapshot_check_cli(args: argparse.Namespace) -> int:
    if args.allow_skip:
        _print_outcome(
            StepOutcome(
                "snapshot-check", False, 0.0, "--allow-skip is prohibited for snapshot-check", certifying=False
            ),
            args.compact,
        )
        return 1
    admission_err = _validate_gate_admission("admission:snapshot-check")
    if admission_err is not None:
        _print_outcome(admission_err, args.compact)
        return 1
    return _run_snapshot_check(args)


def _validate_protected_manifest_path(raw_manifest: str, repo_root: Path = REPO_ROOT) -> Path:
    raw_path = Path(raw_manifest)
    resolved_target = raw_path.resolve()
    policies = collect_active_policies(repo_root)
    validate_test_storage_paths(
        policies,
        extra_paths={
            "protected_manifest": str(raw_path),
            "protected_manifest_resolved": str(resolved_target),
            "protected_manifest_dir": str(resolved_target.parent),
        },
        verify_accessible=False,
    )
    validate_test_storage_paths(
        policies,
        extra_paths={"protected_manifest_dir": str(resolved_target.parent)},
        verify_accessible=True,
    )
    if raw_path.is_symlink():
        raise UnsafeTestStorageError(f"Refusing symlink --protected-manifest target {raw_manifest!r}.")
    return resolved_target


def _resolve_protected_manifest_or_error(args: argparse.Namespace) -> tuple[Path | None, StepOutcome | None]:
    if not args.protected_manifest:
        return None, None
    try:
        return _validate_protected_manifest_path(args.protected_manifest, REPO_ROOT), None
    except UnsafeTestStorageError as exc:
        return None, StepOutcome(f"admission:{args.tier}", False, 0.0, str(exc), details=str(exc), certifying=False)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.tier == "snapshot-check":
        return _handle_snapshot_check_cli(args)
    admission_err = _validate_gate_admission(f"admission:{args.tier}")
    if admission_err is not None:
        _print_outcome(admission_err, args.compact)
        return 1
    manifest_path, manifest_err = _resolve_protected_manifest_or_error(args)
    if manifest_err is not None:
        _print_outcome(manifest_err, args.compact)
        return 1
    final_rc, _ = _execute_with_protected_state_guard(
        args.tier,
        lambda: _dispatch_tier(args.tier, args.compact, allow_skip=args.allow_skip),
        compact=args.compact,
        protected_mode=args.protected_state_mode,
        manifest_path=manifest_path,
        is_clone=(args.tier == "clone"),
    )
    return final_rc


if __name__ == "__main__":
    raise SystemExit(main())
