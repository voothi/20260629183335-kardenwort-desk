"""Process-wide sys.addaudithook Live-Asset and Port Firewall for Dual-Track DB isolation."""
from __future__ import annotations

import configparser
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any, Callable, Iterator, Mapping, NoReturn, Optional, Sequence
import urllib.parse

from kardenwort_isolation import derive_protected_ports
from kardenwort_secrets import resolve_secrets_path


MAX_VIOLATION_SAMPLES = 25
STANDIN_PROTECTED_ROOT_ENV = "KARDENWORT_PROTECTED_STANDIN_ROOT"
_STORAGE_ENV_KEYS = ("TEMP", "TMP", "TMPDIR", "CHROME_LOG_FILE")
_WRITE_OPEN_FLAGS = (
    getattr(os, "O_WRONLY", 1)
    | getattr(os, "O_RDWR", 2)
    | getattr(os, "O_CREAT", 0)
    | getattr(os, "O_TRUNC", 0)
    | getattr(os, "O_APPEND", 0)
)
_LOOPBACK_OR_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::", "127.0.0.1", "localhost", "::1"})


def _norm_path(raw: Any) -> str:
    text = os.fsdecode(os.fspath(raw))
    return os.path.normcase(os.path.abspath(text))


def _real_norm_path(raw: Any) -> str:
    text = os.fsdecode(os.fspath(raw))
    return os.path.normcase(os.path.realpath(os.path.abspath(text)))


def _norm_dir_prefix(path: Path) -> str:
    norm = _norm_path(path)
    return norm if norm.endswith(os.sep) else norm + os.sep


def _real_dir_prefix(path: Path) -> str:
    norm = _real_norm_path(path)
    return norm if norm.endswith(os.sep) else norm + os.sep


def _resolve_repo_path(repo_root: Path, raw_value: str, default_rel: str) -> Path:
    text = (raw_value or "").strip() or default_rel
    candidate = Path(text)
    if candidate.is_absolute():
        return candidate.resolve()
    return (repo_root / candidate).resolve()


def load_live_config(repo_root: Path) -> configparser.ConfigParser:
    """Read live config.ini (falling back to config.ini.template) without mutating disk."""
    cfg = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    cfg_path = repo_root / "config.ini"
    if not cfg_path.is_file():
        cfg_path = repo_root / "config.ini.template"
    if cfg_path.is_file():
        cfg.read(cfg_path, encoding="utf-8-sig")
    return cfg


def resolve_live_db_path(
    repo_root: Path,
    cfg: Optional[configparser.ConfigParser] = None,
) -> Path:
    """Derive live sqlite_db_path dynamically from config.ini without hardcoding."""
    active_cfg = load_live_config(repo_root) if cfg is None else cfg
    raw = active_cfg.get("storage", "sqlite_db_path", fallback="data/kardenwort.db")
    return _resolve_repo_path(repo_root, raw, "data/kardenwort.db")


@dataclass(frozen=True)
class LiveAssetPolicy:
    """Normalized live filesystem assets and loopback ports protected by the audit firewall."""

    repo_root: str
    live_config_path: str
    live_db_path: str
    live_db_paths: frozenset[str]
    live_secrets_path: str
    live_results_dir: str
    live_favorites_dir: str
    live_dir_prefixes: tuple[str, ...]
    protected_ports: frozenset[int]
    live_mapping_path: str = ""
    live_debug_log_path: str = ""
    live_db_dir: str = ""
    live_secrets_dir: str = ""
    real_repo_root: str = ""
    real_dir_prefixes: tuple[str, ...] = ()
    real_admission_prefixes: tuple[str, ...] = ()
    real_db_paths: frozenset[str] = frozenset()
    real_protected_files: frozenset[str] = frozenset()

    @classmethod
    def from_repo(cls, repo_root: Path) -> "LiveAssetPolicy":
        root = Path(repo_root).resolve()
        live_cfg = load_live_config(root)
        live_db = resolve_live_db_path(root, live_cfg)
        db_norm = _norm_path(live_db)
        db_file_objs = (
            live_db,
            Path(str(live_db) + "-wal"),
            Path(str(live_db) + "-shm"),
        )
        db_paths = frozenset(_norm_path(p) for p in db_file_objs)
        real_db_paths = frozenset(_real_norm_path(p) for p in db_file_objs)
        results_dir = _resolve_repo_path(
            root,
            live_cfg.get("project_structure", "generated_results_dir", fallback="./results"),
            "./results",
        )
        favorites_dir = _resolve_repo_path(
            root,
            live_cfg.get("settings", "favorites_output_dir", fallback="./favorites"),
            "./favorites",
        )
        mapping_path = _resolve_repo_path(
            root,
            live_cfg.get("settings", "anki_mapping_file", fallback="anki-mapping.ini"),
            "anki-mapping.ini",
        )
        secrets_path = resolve_secrets_path(live_cfg, base_dir=root)
        config_path = root / "config.ini"
        debug_log_path = root / "debug.log"
        real_files = frozenset(
            _real_norm_path(p)
            for p in (config_path, mapping_path, debug_log_path, secrets_path, *db_file_objs)
        )
        admission_dirs = (results_dir, favorites_dir, live_db.parent, secrets_path.parent)
        real_admission = tuple(dict.fromkeys(_real_dir_prefix(d) for d in admission_dirs))
        real_hook_dirs = tuple(dict.fromkeys((_real_dir_prefix(results_dir), _real_dir_prefix(favorites_dir))))
        return cls(
            repo_root=_norm_path(root),
            live_config_path=_norm_path(config_path),
            live_db_path=db_norm,
            live_db_paths=db_paths,
            live_secrets_path=_norm_path(secrets_path),
            live_results_dir=_norm_path(results_dir),
            live_favorites_dir=_norm_path(favorites_dir),
            live_dir_prefixes=(_norm_dir_prefix(results_dir), _norm_dir_prefix(favorites_dir)),
            protected_ports=derive_protected_ports(live_cfg),
            live_mapping_path=_norm_path(mapping_path),
            live_debug_log_path=_norm_path(debug_log_path),
            live_db_dir=_real_norm_path(live_db.parent),
            live_secrets_dir=_real_norm_path(secrets_path.parent),
            real_repo_root=_real_norm_path(root),
            real_dir_prefixes=real_hook_dirs,
            real_admission_prefixes=real_admission,
            real_db_paths=real_db_paths,
            real_protected_files=real_files,
        )


@dataclass(frozen=True)
class ViolationSummary:
    """Bounded firewall violation sample snapshot preserving the exact total event count."""

    total: int
    samples: tuple[str, ...]
    omitted: int


class UnsafeTestStorageError(RuntimeError):
    """Raised when test temporary/diagnostic paths resolve inside a protected asset location."""


class _FirewallState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.enabled: bool = False
        self.policy: Optional[LiveAssetPolicy] = None
        self.extra_policies: tuple[LiveAssetPolicy, ...] = ()
        self.hook_installed: bool = False
        self.ro_backup_depth: int = 0
        self.violations: list[str] = []
        self.violation_total: int = 0


_STATE = _FirewallState()
_THREAD_LOCAL = threading.local()


def _get_expect_violation_depth() -> int:
    return int(getattr(_THREAD_LOCAL, "expect_violation_depth", 0))


def _set_expect_violation_depth(value: int) -> None:
    _THREAD_LOCAL.expect_violation_depth = max(0, int(value))


class FirewallViolationError(RuntimeError):
    """Raised when checked_firewall_lifetime observes unexpected recorded firewall violations."""

    def __init__(
        self,
        violations: tuple[str, ...] | list[str],
        *,
        total_count: Optional[int] = None,
        workload_error: Optional[BaseException] = None,
        teardown_error: Optional[BaseException] = None,
    ) -> None:
        bounded = tuple(violations)[:MAX_VIOLATION_SAMPLES]
        exact_total = len(violations) if total_count is None else max(int(total_count), len(bounded))
        self.violations: tuple[str, ...] = bounded
        self.total_count: int = exact_total
        self.omitted_count: int = max(0, exact_total - len(bounded))
        self.workload_error = workload_error
        self.teardown_error = teardown_error
        lines = [f"Live-Asset Firewall recorded {self.total_count} violation(s):"]
        for item in self.violations[:10]:
            lines.append(f"  - {item}")
        if self.total_count > min(10, len(self.violations)):
            lines.append(f"  - ... ({self.total_count - min(10, len(self.violations))} more)")
        if workload_error is not None:
            lines.append(f"Coexisting workload error: {type(workload_error).__name__}: {workload_error}")
        if teardown_error is not None:
            lines.append(f"Coexisting teardown error: {type(teardown_error).__name__}: {teardown_error}")
        super().__init__("\n".join(lines))


def record_firewall_violation(message: str) -> None:
    """Record a blocked firewall event out-of-band with bounded samples and exact count."""
    if _get_expect_violation_depth() > 0:
        return
    with _STATE.lock:
        _STATE.violation_total += 1
        if len(_STATE.violations) < MAX_VIOLATION_SAMPLES:
            _STATE.violations.append(message)


def consume_firewall_violation_summary() -> ViolationSummary:
    """Return bounded samples and exact count of recorded violations, then reset state."""
    with _STATE.lock:
        total = _STATE.violation_total
        samples = tuple(_STATE.violations)
        _STATE.violation_total = 0
        _STATE.violations.clear()
    return ViolationSummary(total=total, samples=samples, omitted=max(0, total - len(samples)))


def consume_firewall_violations() -> list[str]:
    """Return and clear bounded out-of-band firewall violation samples since the last reset."""
    return list(consume_firewall_violation_summary().samples)


def _raise_blocked(message: str) -> NoReturn:
    record_firewall_violation(message)
    raise PermissionError(message)


def _is_write_open(mode: Any, flags: Any) -> bool:
    if isinstance(mode, str) and any(ch in mode for ch in ("w", "a", "x", "+")):
        return True
    if isinstance(flags, int) and (flags & _WRITE_OPEN_FLAGS) != 0:
        return True
    return False


def _is_under_protected_dir(norm_path: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        if norm_path.startswith(prefix) or norm_path + os.sep == prefix:
            return True
    return False


def _candidate_norms(raw_path: Any) -> tuple[str, ...]:
    logical = _norm_path(raw_path)
    resolved = _real_norm_path(raw_path)
    return (logical,) if logical == resolved else (logical, resolved)


def _matches_any(candidates: tuple[str, ...], exact: frozenset[str]) -> bool:
    return any(cand in exact for cand in candidates)


def _matches_dir_prefix(candidates: tuple[str, ...], policy: LiveAssetPolicy) -> bool:
    return any(
        _is_under_protected_dir(cand, policy.live_dir_prefixes)
        or _is_under_protected_dir(cand, policy.real_dir_prefixes)
        for cand in candidates
    )


def _check_mutation_target(raw_path: Any, policy: LiveAssetPolicy, event: str) -> None:
    if raw_path is None or isinstance(raw_path, int):
        return
    cands = _candidate_norms(raw_path)
    real_secrets = _real_norm_path(policy.live_secrets_path)
    if _matches_any(cands, frozenset({policy.live_secrets_path, real_secrets})):
        _raise_blocked(f"Live-Asset Firewall blocked {event} on live secrets store: {raw_path}")
    real_cfg = _real_norm_path(policy.live_config_path)
    if _matches_any(cands, frozenset({policy.live_config_path, real_cfg})):
        _raise_blocked(f"Live-Asset Firewall blocked {event} on live config.ini: {raw_path}")
    if policy.live_mapping_path and _matches_any(
        cands, frozenset({policy.live_mapping_path, _real_norm_path(policy.live_mapping_path)})
    ):
        _raise_blocked(f"Live-Asset Firewall blocked {event} on live anki-mapping.ini: {raw_path}")
    if policy.live_debug_log_path and _matches_any(
        cands, frozenset({policy.live_debug_log_path, _real_norm_path(policy.live_debug_log_path)})
    ):
        _raise_blocked(f"Live-Asset Firewall blocked {event} on live debug.log: {raw_path}")
    if _matches_any(cands, policy.live_db_paths) or _matches_any(cands, policy.real_protected_files):
        _raise_blocked(f"Live-Asset Firewall blocked {event} on live SQLite asset: {raw_path}")
    if _matches_dir_prefix(cands, policy):
        _raise_blocked(f"Live-Asset Firewall blocked {event} inside live directory: {raw_path}")


def _parse_sqlite_target(raw: str) -> tuple[str, bool, bool]:
    if not raw.startswith("file:"):
        return raw, False, False
    parts = urllib.parse.urlsplit(raw)
    qs = urllib.parse.parse_qs(parts.query)
    modes = qs.get("mode", [])
    is_ro = bool(modes) and all(m == "ro" for m in modes)
    netloc = urllib.parse.unquote(parts.netloc)
    path_text = urllib.parse.unquote(parts.path)
    if len(netloc) == 2 and netloc[0].isalpha() and netloc[1] == ":":
        path_text = netloc + path_text
    elif len(path_text) >= 3 and path_text[0] == "/" and path_text[1].isalpha() and path_text[2] == ":":
        path_text = path_text[1:]
    is_memory = path_text == ":memory:" or (bool(modes) and all(m == "memory" for m in modes))
    return path_text, is_ro, is_memory


def _is_loopback_or_wildcard(host: Any) -> bool:
    if not isinstance(host, str):
        return False
    norm = host.strip().lower().strip("[]")
    return norm in _LOOPBACK_OR_WILDCARD_HOSTS or norm.startswith("127.")


def _handle_open_event(args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if not args or isinstance(args[0], int):
        return
    raw_path = args[0]
    mode = args[1] if len(args) > 1 else None
    flags = args[2] if len(args) > 2 else None
    cands = _candidate_norms(raw_path)
    if _matches_any(cands, frozenset({policy.live_secrets_path, _real_norm_path(policy.live_secrets_path)})):
        _raise_blocked(f"Live-Asset Firewall blocked open on live secrets store: {raw_path}")
    if not _is_write_open(mode, flags):
        return
    _check_mutation_target(raw_path, policy, "open(write)")


def _decode_sqlite_target(raw_arg: Any) -> str:
    if isinstance(raw_arg, (str, bytes, os.PathLike)):
        return os.fsdecode(os.fspath(raw_arg))
    return str(raw_arg)


def _handle_sqlite_event(args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if not args:
        return
    raw = _decode_sqlite_target(args[0])
    if raw == ":memory:":
        return
    fs_path, is_ro_uri, is_memory = _parse_sqlite_target(raw)
    if not fs_path or fs_path == ":memory:":
        return
    cands = _candidate_norms(fs_path)
    if _matches_any(cands, policy.live_db_paths) or _matches_any(cands, policy.real_db_paths):
        if _STATE.ro_backup_depth > 0 and is_ro_uri and not is_memory:
            return
        _raise_blocked(f"Live-Asset Firewall blocked sqlite3.connect to live database: {raw}")
    if _matches_dir_prefix(cands, policy):
        _raise_blocked(f"Live-Asset Firewall blocked sqlite3.connect inside live directory: {raw}")
    cfg_sec = frozenset({
        policy.live_config_path,
        policy.live_secrets_path,
        _real_norm_path(policy.live_config_path),
        _real_norm_path(policy.live_secrets_path),
    })
    if _matches_any(cands, cfg_sec):
        _raise_blocked(f"Live-Asset Firewall blocked sqlite3.connect on live config/secrets: {raw}")
    if is_memory:
        return


def _handle_socket_event(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if len(args) < 2 or not isinstance(args[1], tuple) or len(args[1]) < 2:
        return
    host, port = args[1][0], args[1][1]
    if isinstance(port, int) and port in policy.protected_ports and _is_loopback_or_wildcard(host):
        _raise_blocked(
            f"Live-Asset Firewall blocked {event} targeting live protected port {port} ({host!r})"
        )


_SINGLE_TARGET_EVENTS = frozenset({"os.remove", "os.unlink", "os.mkdir", "os.rmdir", "os.truncate", "os.chmod"})
_DUAL_TARGET_EVENTS = frozenset({"os.rename", "os.replace", "os.link", "os.symlink"})


def _check_mutation_event(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if event in _SINGLE_TARGET_EVENTS and args:
        _check_mutation_target(args[0], policy, event)
    elif event in _DUAL_TARGET_EVENTS:
        for target in args[:2]:
            _check_mutation_target(target, policy, event)


def _check_event_against_policy(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if event == "open":
        _handle_open_event(args, policy)
    elif event in _SINGLE_TARGET_EVENTS or event in _DUAL_TARGET_EVENTS:
        _check_mutation_event(event, args, policy)
    elif event == "sqlite3.connect":
        _handle_sqlite_event(args, policy)
    elif event in ("socket.connect", "socket.bind"):
        _handle_socket_event(event, args, policy)


def _audit_hook(event: str, args: tuple[Any, ...]) -> None:
    if not _STATE.enabled or getattr(_THREAD_LOCAL, "in_audit_hook", False):
        return
    primary = _STATE.policy
    if primary is None:
        return
    extras = _STATE.extra_policies
    _THREAD_LOCAL.in_audit_hook = True
    try:
        _check_event_against_policy(event, args, primary)
        for extra in extras:
            _check_event_against_policy(event, args, extra)
    finally:
        _THREAD_LOCAL.in_audit_hook = False


def collect_active_policies(
    repo_root: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> tuple[LiveAssetPolicy, ...]:
    """Return primary repo policy plus optional additive stand-in policy from env."""
    policies = [LiveAssetPolicy.from_repo(repo_root)]
    source_env = os.environ if env is None else env
    standin_raw = str(source_env.get(STANDIN_PROTECTED_ROOT_ENV, "") or "").strip()
    if standin_raw:
        standin_path = Path(standin_raw)
        if _real_norm_path(standin_path) != _real_norm_path(repo_root):
            policies.append(LiveAssetPolicy.from_repo(standin_path))
    return tuple(policies)


def _env_storage_candidates(env: Mapping[str, str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for key in _STORAGE_ENV_KEYS:
        raw = str(env.get(key, "") or "").strip()
        if raw:
            out.append((key, raw))
    return out


def _tempdir_storage_candidates() -> list[tuple[str, str]]:
    try:
        td = tempfile.gettempdir()
        return [("tempfile.gettempdir", td)] if td else []
    except OSError:
        return []


def _extra_storage_candidates(extra_paths: Optional[Mapping[str, Any]]) -> list[tuple[str, str]]:
    if not extra_paths:
        return []
    return [
        (label, str(val).strip())
        for label, val in extra_paths.items()
        if val is not None and str(val).strip()
    ]


def _collect_storage_candidates(
    env: Mapping[str, str],
    extra_paths: Optional[Mapping[str, Any]],
) -> list[tuple[str, str]]:
    return (
        _env_storage_candidates(env)
        + _tempdir_storage_candidates()
        + _extra_storage_candidates(extra_paths)
    )


def _check_single_storage_candidate(label: str, raw_path: str, policy: LiveAssetPolicy) -> None:
    resolved = _real_norm_path(raw_path)
    if resolved == policy.real_repo_root or resolved == policy.repo_root:
        raise UnsafeTestStorageError(
            f"Refusing unsafe test storage path {label}={raw_path!r}: resolves to protected repository root "
            f"{policy.real_repo_root!r}. Use an external directory or <checkout>/tmp/."
        )
    if resolved in policy.real_protected_files or resolved in policy.live_db_paths:
        raise UnsafeTestStorageError(
            f"Refusing unsafe test storage path {label}={raw_path!r}: resolves to protected asset file."
        )
    if _is_under_protected_dir(resolved, policy.real_admission_prefixes):
        raise UnsafeTestStorageError(
            f"Refusing unsafe test storage path {label}={raw_path!r}: resolves inside protected directory "
            f"under {policy.real_repo_root!r}. Use an external directory or <checkout>/tmp/."
        )


def validate_test_storage_paths(
    policies: Sequence[LiveAssetPolicy] | LiveAssetPolicy,
    *,
    env: Optional[Mapping[str, str]] = None,
    extra_paths: Optional[Mapping[str, Any]] = None,
) -> None:
    """Validate resolved temporary and diagnostic destinations before fixture allocation."""
    policy_tuple = (policies,) if isinstance(policies, LiveAssetPolicy) else tuple(policies)
    source_env = os.environ if env is None else env
    candidates = _collect_storage_candidates(source_env, extra_paths)
    for label, raw_path in candidates:
        for policy in policy_tuple:
            _check_single_storage_candidate(label, raw_path, policy)


def install_live_asset_firewall(
    repo_root: Path,
    *,
    extra_policies: Sequence[LiveAssetPolicy] = (),
) -> LiveAssetPolicy:
    """Compute live-asset policy from repo config and enable the process-wide audit firewall."""
    with _STATE.lock:
        was_enabled = _STATE.enabled
        _STATE.enabled = False
        try:
            policy = LiveAssetPolicy.from_repo(repo_root)
            _STATE.policy = policy
            _STATE.extra_policies = tuple(extra_policies)
            if not _STATE.hook_installed:
                sys.addaudithook(_audit_hook)
                _STATE.hook_installed = True
            _STATE.enabled = True
            return policy
        except Exception:
            _STATE.enabled = was_enabled
            raise


def disable_live_asset_firewall() -> None:
    """Disable firewall enforcement cleanly (used at process teardown or explicit E6 live runs)."""
    with _STATE.lock:
        _STATE.enabled = False
        _STATE.ro_backup_depth = 0
    _set_expect_violation_depth(0)


def get_active_firewall_policy() -> Optional[LiveAssetPolicy]:
    """Return the active LiveAssetPolicy when firewall enforcement is enabled, else None."""
    if not _STATE.enabled:
        return None
    return _STATE.policy


@contextmanager
def checked_firewall_lifetime(
    repo_root: Path,
    *,
    policy: Optional[LiveAssetPolicy] = None,
    on_teardown: Optional[Callable[[], None]] = None,
) -> Iterator[LiveAssetPolicy]:
    """Single-owner checked firewall lifetime: runs teardown under enforcement and checks violations before exit."""
    with _STATE.lock:
        prev_policy = _STATE.policy
        prev_extras = _STATE.extra_policies
        prev_enabled = _STATE.enabled
        prev_depth = _STATE.ro_backup_depth
        _STATE.enabled = False
    try:
        active_policy = LiveAssetPolicy.from_repo(repo_root) if policy is None else policy
    except Exception:
        with _STATE.lock:
            _STATE.policy = prev_policy
            _STATE.extra_policies = prev_extras
            _STATE.enabled = prev_enabled
            _STATE.ro_backup_depth = prev_depth
        raise

    with _STATE.lock:
        _STATE.policy = active_policy
        _STATE.extra_policies = ()
        if not _STATE.hook_installed:
            sys.addaudithook(_audit_hook)
            _STATE.hook_installed = True
        _STATE.ro_backup_depth = 0
        _STATE.violations.clear()
        _STATE.violation_total = 0
        _STATE.enabled = True

    workload_error: Optional[BaseException] = None
    teardown_error: Optional[BaseException] = None
    summary = ViolationSummary(total=0, samples=(), omitted=0)
    try:
        try:
            yield active_policy
        except BaseException as exc:
            workload_error = exc
        if on_teardown is not None:
            try:
                on_teardown()
            except BaseException as exc:
                teardown_error = exc
        summary = consume_firewall_violation_summary()
    finally:
        with _STATE.lock:
            _STATE.policy = prev_policy
            _STATE.extra_policies = prev_extras
            _STATE.enabled = prev_enabled
            _STATE.ro_backup_depth = prev_depth

    if summary.total > 0:
        cause = workload_error if workload_error is not None else teardown_error
        raise FirewallViolationError(
            summary.samples,
            total_count=summary.total,
            workload_error=workload_error,
            teardown_error=teardown_error,
        ) from cause
    if workload_error is not None and teardown_error is not None:
        raise RuntimeError(
            f"Workload failed ({type(workload_error).__name__}: {workload_error}) "
            f"and teardown failed ({type(teardown_error).__name__}: {teardown_error})"
        ) from workload_error
    if workload_error is not None:
        raise workload_error
    if teardown_error is not None:
        raise teardown_error


def isolate_logging_env(
    log_dir: Path,
    base_env: Optional[Mapping[str, str]] = None,
) -> tuple[dict[str, str], Path]:
    """Build an isolated subprocess/browser env with SSLKEYLOGFILE cleared and Chrome logs redirected."""
    log_dir.mkdir(parents=True, exist_ok=True)
    chrome_log = (log_dir / "chromium-debug.log").resolve()
    env = dict(os.environ if base_env is None else base_env)
    env.pop("SSLKEYLOGFILE", None)
    env["CHROME_LOG_FILE"] = str(chrome_log)
    return env, chrome_log


def _hash_non_secret_file(path: Path, asset_class: str) -> dict[str, Any]:
    record: dict[str, Any] = {"class": asset_class, "path": str(path)}
    try:
        if not path.exists():
            record["status"] = "missing"
            return record
        digest = hashlib.sha256()
        total = 0
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
        record.update(status="present", size=total, sha256=digest.hexdigest().upper())
        return record
    except OSError as exc:
        record.update(status="unreadable", error=f"{type(exc).__name__}: {exc}")
        return record


def _snapshot_live_dir(path: Path, asset_class: str) -> dict[str, Any]:
    record: dict[str, Any] = {"class": asset_class, "path": str(path)}
    try:
        if not path.exists():
            record["status"] = "missing"
            return record
        entries = sorted(p.name for p in path.iterdir())
        listing_digest = hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()
        record.update(status="present", count=len(entries), digest=listing_digest)
        return record
    except OSError as exc:
        record.update(status="unreadable", error=f"{type(exc).__name__}: {exc}")
        return record


def snapshot_protected_assets(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Capture hashes/inventories of non-secret protected assets and SQLite sidecars without touching secrets."""
    root = Path(repo_root).resolve()
    cfg = load_live_config(root)
    live_db = resolve_live_db_path(root, cfg)
    mapping_path = _resolve_repo_path(
        root,
        cfg.get("settings", "anki_mapping_file", fallback="anki-mapping.ini"),
        "anki-mapping.ini",
    )
    results_dir = _resolve_repo_path(
        root,
        cfg.get("project_structure", "generated_results_dir", fallback="./results"),
        "./results",
    )
    favorites_dir = _resolve_repo_path(
        root,
        cfg.get("settings", "favorites_output_dir", fallback="./favorites"),
        "./favorites",
    )
    return {
        "config.ini": _hash_non_secret_file(root / "config.ini", "config"),
        "anki-mapping.ini": _hash_non_secret_file(mapping_path, "mapping"),
        "debug.log": _hash_non_secret_file(root / "debug.log", "log"),
        "db_main": _hash_non_secret_file(live_db, "db_main"),
        "db_wal": _hash_non_secret_file(Path(str(live_db) + "-wal"), "db_sidecar"),
        "db_shm": _hash_non_secret_file(Path(str(live_db) + "-shm"), "db_sidecar"),
        "results_dir": _snapshot_live_dir(results_dir, "live_dir"),
        "favorites_dir": _snapshot_live_dir(favorites_dir, "live_dir"),
    }


def diff_protected_assets(
    before: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return structured deltas for any changed or unreadable protected asset or sidecar."""
    deltas: list[dict[str, Any]] = []
    for key in sorted(set(before) | set(after)):
        b_val = dict(before.get(key, {}))
        a_val = dict(after.get(key, {}))
        if b_val.get("status") == "unreadable" or a_val.get("status") == "unreadable" or b_val != a_val:
            deltas.append(
                {
                    "key": key,
                    "class": a_val.get("class") or b_val.get("class") or "unknown",
                    "before": b_val,
                    "after": a_val,
                }
            )
    return deltas


@contextmanager
def temporary_firewall_policy(policy: LiveAssetPolicy) -> Iterator[LiveAssetPolicy]:
    """Temporarily activate an isolated LiveAssetPolicy (e.g. tmp_path fake repo) and restore prior state."""
    with _STATE.lock:
        prev_policy = _STATE.policy
        prev_extras = _STATE.extra_policies
        prev_enabled = _STATE.enabled
        prev_depth = _STATE.ro_backup_depth
        if not _STATE.hook_installed:
            sys.addaudithook(_audit_hook)
            _STATE.hook_installed = True
        _STATE.policy = policy
        _STATE.extra_policies = ()
        _STATE.enabled = True
        _STATE.ro_backup_depth = 0
    try:
        yield policy
    finally:
        with _STATE.lock:
            _STATE.policy = prev_policy
            _STATE.extra_policies = prev_extras
            _STATE.enabled = prev_enabled
            _STATE.ro_backup_depth = prev_depth


@contextmanager
def allow_live_db_ro_backup() -> Iterator[None]:
    """Permit strictly URI mode=ro sqlite3.connect to live DB for Track B online clone backup."""
    with _STATE.lock:
        _STATE.ro_backup_depth += 1
    try:
        yield
    finally:
        with _STATE.lock:
            _STATE.ro_backup_depth = max(0, _STATE.ro_backup_depth - 1)


@contextmanager
def expect_firewall_violation() -> Iterator[None]:
    """Suppress out-of-band violation recording strictly on the current thread during negative probes."""
    depth = _get_expect_violation_depth()
    _set_expect_violation_depth(depth + 1)
    try:
        yield
    finally:
        _set_expect_violation_depth(depth)
