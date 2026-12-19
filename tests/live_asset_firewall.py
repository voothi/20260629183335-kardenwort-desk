"""Process-wide sys.addaudithook Live-Asset and Port Firewall for Dual-Track DB isolation."""
from __future__ import annotations

import configparser
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import threading
from typing import Any, Iterator, NoReturn, Optional
import urllib.parse

from kardenwort_isolation import derive_protected_ports
from kardenwort_secrets import resolve_secrets_path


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


def _norm_dir_prefix(path: Path) -> str:
    norm = _norm_path(path)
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

    @classmethod
    def from_repo(cls, repo_root: Path) -> "LiveAssetPolicy":
        root = Path(repo_root).resolve()
        live_cfg = load_live_config(root)
        live_db = resolve_live_db_path(root, live_cfg)
        db_norm = _norm_path(live_db)
        db_paths = frozenset({
            db_norm,
            _norm_path(str(live_db) + "-wal"),
            _norm_path(str(live_db) + "-shm"),
        })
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
        secrets_path = resolve_secrets_path(live_cfg, base_dir=root)
        return cls(
            repo_root=_norm_path(root),
            live_config_path=_norm_path(root / "config.ini"),
            live_db_path=db_norm,
            live_db_paths=db_paths,
            live_secrets_path=_norm_path(secrets_path),
            live_results_dir=_norm_path(results_dir),
            live_favorites_dir=_norm_path(favorites_dir),
            live_dir_prefixes=(_norm_dir_prefix(results_dir), _norm_dir_prefix(favorites_dir)),
            protected_ports=derive_protected_ports(live_cfg),
        )


class _FirewallState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.enabled: bool = False
        self.policy: Optional[LiveAssetPolicy] = None
        self.hook_installed: bool = False
        self.ro_backup_depth: int = 0
        self.expect_violation_depth: int = 0
        self.violations: list[str] = []


_STATE = _FirewallState()


def record_firewall_violation(message: str) -> None:
    """Record a blocked firewall event out-of-band unless suppressed by expect_firewall_violation()."""
    with _STATE.lock:
        if _STATE.expect_violation_depth <= 0:
            _STATE.violations.append(message)


def consume_firewall_violations() -> list[str]:
    """Return and clear all out-of-band firewall violations recorded since the last reset."""
    with _STATE.lock:
        recorded = list(_STATE.violations)
        _STATE.violations.clear()
        return recorded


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


def _check_mutation_target(raw_path: Any, policy: LiveAssetPolicy, event: str) -> None:
    if raw_path is None or isinstance(raw_path, int):
        return
    norm = _norm_path(raw_path)
    if norm == policy.live_secrets_path:
        _raise_blocked(f"Live-Asset Firewall blocked {event} on live secrets store: {raw_path}")
    if norm == policy.live_config_path:
        _raise_blocked(f"Live-Asset Firewall blocked {event} on live config.ini: {raw_path}")
    if norm in policy.live_db_paths:
        _raise_blocked(f"Live-Asset Firewall blocked {event} on live SQLite asset: {raw_path}")
    if _is_under_protected_dir(norm, policy.live_dir_prefixes):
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
    norm = _norm_path(raw_path)
    if norm == policy.live_secrets_path:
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
    norm = _norm_path(fs_path)
    if norm in policy.live_db_paths:
        if _STATE.ro_backup_depth > 0 and is_ro_uri and not is_memory:
            return
        _raise_blocked(f"Live-Asset Firewall blocked sqlite3.connect to live database: {raw}")
    if _is_under_protected_dir(norm, policy.live_dir_prefixes):
        _raise_blocked(f"Live-Asset Firewall blocked sqlite3.connect inside live directory: {raw}")
    if norm in (policy.live_config_path, policy.live_secrets_path):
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


def _audit_hook(event: str, args: tuple[Any, ...]) -> None:
    if not _STATE.enabled:
        return
    policy = _STATE.policy
    if policy is None:
        return
    if event == "open":
        _handle_open_event(args, policy)
    elif event in ("os.remove", "os.unlink", "os.mkdir", "os.rmdir", "os.truncate", "os.chmod"):
        if args:
            _check_mutation_target(args[0], policy, event)
    elif event in ("os.rename", "os.replace", "os.link", "os.symlink"):
        for idx in (0, 1):
            if len(args) > idx:
                _check_mutation_target(args[idx], policy, event)
    elif event == "sqlite3.connect":
        _handle_sqlite_event(args, policy)
    elif event in ("socket.connect", "socket.bind"):
        _handle_socket_event(event, args, policy)


def install_live_asset_firewall(repo_root: Path) -> LiveAssetPolicy:
    """Compute live-asset policy from repo config and enable the process-wide audit firewall."""
    with _STATE.lock:
        was_enabled = _STATE.enabled
        _STATE.enabled = False
        try:
            policy = LiveAssetPolicy.from_repo(repo_root)
            _STATE.policy = policy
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
        _STATE.expect_violation_depth = 0


def get_active_firewall_policy() -> Optional[LiveAssetPolicy]:
    """Return the active LiveAssetPolicy when firewall enforcement is enabled, else None."""
    if not _STATE.enabled:
        return None
    return _STATE.policy


@contextmanager
def temporary_firewall_policy(policy: LiveAssetPolicy) -> Iterator[LiveAssetPolicy]:
    """Temporarily activate an isolated LiveAssetPolicy (e.g. tmp_path fake repo) and restore prior state."""
    with _STATE.lock:
        prev_policy = _STATE.policy
        prev_enabled = _STATE.enabled
        prev_depth = _STATE.ro_backup_depth
        if not _STATE.hook_installed:
            sys.addaudithook(_audit_hook)
            _STATE.hook_installed = True
        _STATE.policy = policy
        _STATE.enabled = True
        _STATE.ro_backup_depth = 0
    try:
        yield policy
    finally:
        with _STATE.lock:
            _STATE.policy = prev_policy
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
    """Suppress out-of-band violation recording strictly inside intentional negative firewall probes."""
    with _STATE.lock:
        _STATE.expect_violation_depth += 1
    try:
        yield
    finally:
        with _STATE.lock:
            _STATE.expect_violation_depth = max(0, _STATE.expect_violation_depth - 1)
