"""Unified echeloned quality gate CLI (E0..E7, holdout, entropy, canonical, legacy)."""
from __future__ import annotations

import argparse
import compileall
import concurrent.futures
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping


REPO_ROOT = Path(__file__).resolve().parents[1]
WIKI_ENV_VAR = "KARDENWORT_WIKI_ROOT"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.live_asset_firewall import resolve_live_db_path  # noqa: E402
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
    "scripts/benchmark_release_interactions.py",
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
_ENTROPY_DISPOSITIONS_PATH = REPO_ROOT / "scripts" / "entropy_dispositions.json"
_WILDCARD_CHARS = frozenset({"*", "?"})


@dataclass(frozen=True)
class PytestOutcomeCounts:
    """Parsed pytest summary counters for mandatory execution verification."""

    passed: int
    skipped: int
    failed: int
    errors: int
    deselected: int


@dataclass(frozen=True)
class StepOutcome:
    """Result record for one quality-gate step."""

    name: str
    ok: bool
    elapsed: float
    summary: str
    details: str = ""
    skipped: bool = False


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
    print(f"[{_outcome_tag(outcome)}] {outcome.name} ({outcome.elapsed:.2f}s): {outcome.summary}")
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


def _build_subprocess_env(env: Mapping[str, str] | None) -> dict[str, str]:
    merged = dict(os.environ if env is None else env)
    merged.pop("SSLKEYLOGFILE", None)
    if not merged.get("CHROME_LOG_FILE"):
        log_dir = Path(tempfile.gettempdir()) / "kardenwort-quality-gate-logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        merged["CHROME_LOG_FILE"] = str((log_dir / f"chromium-gate-{os.getpid()}.log").resolve())
    return merged


def _run_subprocess(
    name: str,
    command: list[str],
    *,
    timeout: int = 1800,
    ok_codes: tuple[int, ...] = (0,),
    env: Mapping[str, str] | None = None,
) -> StepOutcome:
    t0 = time.perf_counter()
    proc = subprocess.run(
        command,
        cwd=REPO_ROOT,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_build_subprocess_env(env),
    )
    elapsed = time.perf_counter() - t0
    combined = "\n".join(part.strip() for part in (proc.stdout, proc.stderr) if part.strip())
    ok = proc.returncode in ok_codes
    summary = _select_subprocess_summary(proc.stdout, proc.stderr, ok, proc.returncode)
    return StepOutcome(name=name, ok=ok, elapsed=elapsed, summary=summary, details=combined)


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
    proc = subprocess.run(
        ["node", "--check", str(path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return path, proc.returncode, proc.stderr.strip()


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
    outcome = _run_subprocess(
        "pytest:static",
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            "pytest-canonical.ini",
            "-m",
            "static",
            "-k",
            "not test_all_javascript_files_pass_node_syntax_check",
            "-q",
            "--tb=short",
        ],
        timeout=120,
        env=_static_step_env(),
    )
    return _evaluate_skip_sensitive_outcome(
        outcome,
        allow_skip=allow_skip,
        hint=f"set {WIKI_ENV_VAR} (or link openspec/ + wiki/) or pass --allow-skip",
    )


def _run_e0_parallel_checks(allow_skip: bool = False) -> list[StepOutcome]:
    steps: tuple[Callable[[], StepOutcome], ...] = (
        _step_flake8_canonical,
        _step_flake8_fatal,
        _step_node_check,
        lambda: _step_pytest_static(allow_skip=allow_skip),
        lambda: _step_openspec_validate(allow_skip=allow_skip),
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(steps)) as pool:
        futures = [pool.submit(fn) for fn in steps]
        return [fut.result() for fut in futures]


def _run_e0(compact: bool, allow_skip: bool = False) -> int:
    compile_outcome = _step_py_compile()
    _print_outcome(compile_outcome, compact)
    if not compile_outcome.ok:
        return 1
    for outcome in _run_e0_parallel_checks(allow_skip=allow_skip) + _step_optional_modern_linters():
        _print_outcome(outcome, compact)
        if not outcome.ok:
            return 1
    return 0


def _run_pytest_tier(
    name: str,
    args: list[str],
    compact: bool,
    *,
    allow_skip: bool = False,
    mandatory_accounting: bool = True,
) -> int:
    outcome = _run_subprocess(name, [sys.executable, "-m", "pytest", *args], timeout=3600)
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
            return PytestOutcomeCounts(
                passed=int(passed_m.group(1)) if passed_m else 0,
                skipped=int(skipped_m.group(1)) if skipped_m else 0,
                failed=int(failed_m.group(1)) if failed_m else 0,
                errors=int(errors_m.group(1)) if errors_m else 0,
                deselected=int(deselected_m.group(1)) if deselected_m else 0,
            )
    return None


def _extract_pytest_counts(outcome: StepOutcome) -> tuple[int, int] | None:
    parsed = _parse_pytest_summary(outcome)
    if parsed is None:
        return None
    return parsed.passed, parsed.skipped


def _pytest_has_skips(outcome: StepOutcome) -> bool:
    if not outcome.ok:
        return False
    parsed = _parse_pytest_summary(outcome)
    return parsed is not None and parsed.skipped > 0


def _evaluate_mandatory_pytest_outcome(
    outcome: StepOutcome,
    *,
    allow_skip: bool,
    hint: str,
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
        )
    if parsed.failed > 0 or parsed.errors > 0:
        return StepOutcome(
            outcome.name,
            False,
            outcome.elapsed,
            f"{outcome.name} reported failing/erroring tests ({outcome.summary})",
            details=outcome.details,
        )
    if parsed.skipped > 0:
        if allow_skip:
            return StepOutcome(
                outcome.name,
                True,
                outcome.elapsed,
                f"{outcome.summary} (--allow-skip; non-certifying)",
                details=outcome.details,
                skipped=True,
            )
        return StepOutcome(
            outcome.name,
            False,
            outcome.elapsed,
            f"{outcome.name} reported skipped tests ({outcome.summary}) -- {hint}",
            details=outcome.details,
        )
    if parsed.passed <= 0:
        return StepOutcome(
            outcome.name,
            False,
            outcome.elapsed,
            f"{outcome.name} executed 0 tests ({outcome.summary})",
            details=outcome.details,
        )
    return outcome


def _evaluate_skip_sensitive_outcome(
    outcome: StepOutcome,
    allow_skip: bool,
    hint: str,
) -> StepOutcome:
    return _evaluate_mandatory_pytest_outcome(outcome, allow_skip=allow_skip, hint=hint)


def _evaluate_e5_outcome(outcome: StepOutcome, allow_skip: bool) -> StepOutcome:
    return _evaluate_mandatory_pytest_outcome(
        outcome,
        allow_skip=allow_skip,
        hint="expose AHK host or pass --allow-skip",
    )


def _run_e5(compact: bool, allow_skip: bool = False) -> int:
    outcome = _run_subprocess(
        "E5",
        [sys.executable, "-m", "pytest", "-c", "pytest-canonical.ini", "-m", "ahk", "-q", "--tb=short"],
        timeout=3600,
    )
    final = _evaluate_e5_outcome(outcome, allow_skip=allow_skip)
    _print_outcome(final, compact)
    return 0 if final.ok else 1


def _run_holdout(
    compact: bool,
    allow_skip: bool = False,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    t0 = time.perf_counter()
    source_env = os.environ if env is None else env
    raw = source_env.get(HOLDOUT_ENV_VAR, "").strip()
    if not raw:
        if allow_skip:
            _print_outcome(
                StepOutcome(
                    "holdout",
                    True,
                    time.perf_counter() - t0,
                    f"{HOLDOUT_ENV_VAR} not set; skipping external black-box acceptance (--allow-skip)",
                    skipped=True,
                ),
                compact,
            )
            return 0
        _print_outcome(
            StepOutcome(
                "holdout",
                False,
                time.perf_counter() - t0,
                f"{HOLDOUT_ENV_VAR} not set (set {HOLDOUT_ENV_VAR} or pass --allow-skip)",
            ),
            compact,
        )
        return 1
    holdout_dir = Path(raw).resolve()
    if not holdout_dir.is_dir():
        _print_outcome(
            StepOutcome("holdout", False, time.perf_counter() - t0, f"directory not found: {holdout_dir}"),
            compact,
        )
        return 1
    outcome = _run_subprocess(
        "holdout",
        [sys.executable, "-m", "pytest", str(holdout_dir), "-q", "--tb=short"],
        timeout=3600,
    )
    final = _evaluate_skip_sensitive_outcome(
        outcome,
        allow_skip=allow_skip,
        hint="fix skipped holdout acceptance tests or pass --allow-skip",
    )
    _print_outcome(final, compact)
    return 0 if final.ok else 1


def _evaluate_e7_step_outcome(outcome: StepOutcome) -> StepOutcome:
    if not outcome.ok:
        return outcome
    text = outcome.details or outcome.summary
    if "[FAIL]" in text or "non-certifying:" in text or "[PASS]" not in text:
        return StepOutcome(
            outcome.name,
            False,
            outcome.elapsed,
            f"{outcome.name} did not produce a certifying [PASS] outcome ({outcome.summary})",
            details=outcome.details,
        )
    return outcome


def _run_e7(compact: bool) -> int:
    commands = (
        ("E7:benchmarks", [sys.executable, "scripts/benchmark_release_interactions.py"]),
        ("E7:goldens", [sys.executable, "profiling/run_goldens.py", "--isolated"]),
    )
    for name, cmd in commands:
        outcome = _evaluate_e7_step_outcome(_run_subprocess(name, cmd, timeout=1800))
        _print_outcome(outcome, compact)
        if not outcome.ok:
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
        raw = json.loads(path.read_text(encoding="utf-8"))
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
            ),
            compact,
        )
        return 1
    outcome = _run_subprocess(
        "clone",
        [sys.executable, "-m", "pytest", "-c", "pytest-canonical.ini", "-m", "clone", "-q", "--tb=short"],
        timeout=3600,
    )
    final = _evaluate_skip_sensitive_outcome(
        outcome,
        allow_skip=allow_skip,
        hint="initialize live DB clone prerequisites or pass --allow-skip",
    )
    _print_outcome(final, compact)
    return 0 if final.ok else 1


def _dispatch_tier(tier: str, compact: bool, allow_skip: bool = False) -> int:
    pytest_tiers: dict[str, list[str]] = {
        "E1": ["-c", "pytest-canonical.ini", "-m", "unit", "-q", "--tb=short"],
        "E2": ["-c", "pytest-canonical.ini", "-m", "static or smoke", "-q", "--tb=short"],
        "E3": ["-c", "pytest-canonical.ini", "-m", "integration and not clone", "-q", "--tb=short"],
        "E4": ["-c", "pytest-canonical.ini", "-m", "e2e", "-q", "--tb=short"],
        "E6": [
            "verification/test_live_reliability.py",
            "verification/test_live_translation_provider.py",
            "-q",
            "--tb=short",
        ],
        "legacy": ["-m", "legacy", "-q", "--tb=short"],
    }
    if tier in pytest_tiers:
        mandatory = tier not in {"E6", "legacy"}
        return _run_pytest_tier(
            tier,
            pytest_tiers[tier],
            compact,
            allow_skip=allow_skip,
            mandatory_accounting=mandatory,
        )
    handlers: dict[str, Callable[[bool], int]] = {
        "E0": lambda c: _run_e0(c, allow_skip=allow_skip),
        "E5": lambda c: _run_e5(c, allow_skip=allow_skip),
        "E7": _run_e7,
        "clone": lambda c: _run_clone(c, allow_skip=allow_skip),
        "holdout": lambda c: _run_holdout(c, allow_skip=allow_skip),
        "entropy": _run_entropy,
        "canonical": lambda c: _run_e0(c, allow_skip=allow_skip) or _run_pytest_tier(
            "canonical:pytest",
            ["-c", "pytest-canonical.ini", "-m", "not static and not ahk and not clone", "-q", "--tb=short"],
            c,
            allow_skip=allow_skip,
            mandatory_accounting=True,
        ),
    }
    return handlers[tier](compact)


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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return _dispatch_tier(args.tier, args.compact, allow_skip=args.allow_skip)


if __name__ == "__main__":
    raise SystemExit(main())
