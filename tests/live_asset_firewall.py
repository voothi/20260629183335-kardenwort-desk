"""Process-wide sys.addaudithook Live-Asset and Port Firewall for Dual-Track DB isolation."""
from __future__ import annotations

import configparser
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import stat
import sys
import tempfile
import threading
from typing import Any, Callable, Iterator, Mapping, NoReturn, Optional, Sequence
import urllib.parse

from kardenwort_isolation import derive_protected_ports
from kardenwort_secrets import resolve_secrets_path


MAX_VIOLATION_SAMPLES = 25
MAX_CHILD_LOG_READ_BYTES = 4 * 1024 * 1024
MAX_ASSET_DIFF_SAMPLES = 25
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_UNHEALTHY_ASSET_STATUSES = frozenset({"unreadable", "incomplete", "unstable"})
_MANDATORY_PRESENT_KEYS = frozenset({"config.ini", "anki-mapping.ini", "db_main"})
_CORE_PROTECTED_ASSET_KEYS = frozenset({
    "config.ini",
    "anki-mapping.ini",
    "debug.log",
    "db_main",
    "db_wal",
    "db_shm",
    "db_backups",
    "db_log",
    "donor_assets",
    "favorites_dir",
    "credential_boundary",
})
_REQUIRED_PROTECTED_ASSET_KEYS = _CORE_PROTECTED_ASSET_KEYS | frozenset({"results_dir"})
_DONOR_CONFIG_OPTIONS = (
    ("settings", "oxford_3000_5000_path"),
    ("settings", "german_5000_path"),
    ("donor", "path"),
    ("donor", "db_path"),
)
STANDIN_PROTECTED_ROOT_ENV = "KARDENWORT_PROTECTED_STANDIN_ROOT"
OFFLINE_FIREWALL_ACTIVE_ENV = "KARDENWORT_OFFLINE_FIREWALL_ACTIVE"
OFFLINE_FIREWALL_ROOT_ENV = "KARDENWORT_OFFLINE_FIREWALL_ROOT"
OFFLINE_FIREWALL_LOG_ENV = "KARDENWORT_OFFLINE_FIREWALL_LOG"
OFFLINE_FIREWALL_SECRETS_ENV = "KARDENWORT_OFFLINE_FIREWALL_SECRETS"
OFFLINE_FIREWALL_CHILD_TOKEN_ENV = "KARDENWORT_OFFLINE_FIREWALL_CHILD_TOKEN"
_STORAGE_ENV_KEYS = ("TEMP", "TMP", "TMPDIR", "CHROME_LOG_FILE", "SSLKEYLOGFILE")
_ACCESSIBILITY_DIR_ENV_KEYS = ("TEMP", "TMP", "TMPDIR")
_ACCESSIBILITY_FILE_ENV_KEYS = ("CHROME_LOG_FILE",)
_WRITE_OPEN_FLAGS = (
    getattr(os, "O_WRONLY", 1)
    | getattr(os, "O_RDWR", 2)
    | getattr(os, "O_CREAT", 0)
    | getattr(os, "O_TRUNC", 0)
    | getattr(os, "O_APPEND", 0)
)
_LOOPBACK_OR_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::", "127.0.0.1", "localhost", "localhost.", "::1"})
_LOCAL_HOSTNAME = socket.gethostname().strip().lower()
_PROVIDER_SCRIPT_KEYS = (
    "translate_google_script",
    "translate_deepl_script",
    "argotranslate_script",
    "intellifiller_headless",
    "anki_tts_cli",
)
_PROVIDER_PYTHON_KEYS = ("argotranslate_python", "deep_translator_python", "kardenwort_python")
_BLOCKED_PROVIDER_BASENAMES = frozenset({
    "translate_google.py",
    "translate_deepl.py",
    "argos-translate",
    "argos-translate.exe",
    "headless_entrypoint.py",
    "anki-tts-cli.py",
    "kardenwort.py",
    "kardenwort_runner.py",
    "spacy_server.py",
    "translate_server.py",
})
_BLOCKED_PROVIDER_MODULES = frozenset({
    "deep_translator",
    "argostranslate",
    "kardenwort.core.kardenwort",
    "kardenwort.core.kardenwort_runner",
    "kardenwort.server.spacy_server",
})
_BLOCKED_EGRESS_TOOLS = frozenset({"curl", "curl.exe", "wget", "wget.exe"})
_CMD_BINARIES = frozenset({"cmd", "cmd.exe"})
_POWERSHELL_BINARIES = frozenset({"powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_POSIX_SHELL_BINARIES = frozenset({"sh", "bash", "bash.exe", "zsh", "dash"})
_SHELL_BINARIES = _CMD_BINARIES | _POWERSHELL_BINARIES | _POSIX_SHELL_BINARIES
_BLOCKED_PS_HTTP_CMDLETS = frozenset({
    "invoke-webrequest",
    "iwr",
    "invoke-restmethod",
    "irm",
    "start-bitstransfer",
})
_BLOCKED_PS_HTTP_TYPES = (
    "net.webclient",
    "net.http.httpclient",
    "net.webrequest",
    "net.httpwebrequest",
)
_PS_VALUE_OPTION_PREFIXES = (
    ("executionpolicy", 2),
    ("windowstyle", 1),
    ("inputformat", 2),
    ("outputformat", 1),
    ("workingdirectory", 2),
    ("configurationname", 3),
    ("custompipename", 3),
    ("settingsfile", 3),
    ("verbosity", 2),
    ("version", 1),
)
_PS_VALUE_OPTION_ALIASES = frozenset({"ep", "if", "of", "wd"})
_PYTHON_ISOLATION_FLAGS = frozenset({"I", "E", "S"})
_PYTHON_VALUE_FLAGS = frozenset({"W", "X"})
_CMD_OP_CHARS = frozenset({"|", "&", ">", "<", "\n", "\r"})
_SHELL_OP_CHARS = _CMD_OP_CHARS | frozenset({";", "(", ")", "{", "}"})
_POSIX_OP_CHARS = _SHELL_OP_CHARS | frozenset({"`"})
_CMD_OP_TOKENS = frozenset({"&&", "||", "|", "&", ">", "<"})
_SHELL_OP_TOKENS = _CMD_OP_TOKENS | frozenset({";", "(", ")", "{", "}"})
_CMD_META_CHARS = frozenset({"^", "@", ",", "=", ";", "(", ")"})
_QUOTE_CHARS = frozenset({'"', "'"})
_CMD_WRAPPER_HEADS = frozenset({"call", "start", "if", "else", "do", "for"})
_POSIX_WRAPPER_HEADS = frozenset({"exec", "env", "command", "nohup", "time", "then", "do", "else", "elif"})
_CMD_EXEC_FLAG_RE = re.compile(r"^/(?:[a-z](?::[^/\s]*)?/)*?([ckr])(.*)", re.IGNORECASE | re.DOTALL)
_MAX_SHELL_EXPAND_DEPTH = 6
_CMD_SEG_SEP = "\x00"
_PS_SEG_MARKER = "\x01__FIREWALL_PS_SEG__"
_DEPTH_EXCEEDED_SENTINEL = "\x01__FIREWALL_SHELL_DEPTH_EXCEEDED__"
_PS_ENCODED_SENTINEL = "\x01__FIREWALL_PS_ENCODED_COMMAND__"
_BROWSER_PATH_FLAGS = (
    "--log-file",
    "--user-data-dir",
    "--ssl-key-log-file",
    "--log-net-log",
    "--disk-cache-dir",
    "--crash-dumps-dir",
)
_NETWORK_URL_SCHEMES = frozenset({"http", "https", "ftp", "ws", "wss"})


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


def _is_under_dir(norm_path: str, prefix: str) -> bool:
    return norm_path.startswith(prefix) or norm_path + os.sep == prefix


def _add_external_blocked_path(
    raw: str,
    root: Path,
    root_prefix: str,
    blocked_paths: set[str],
) -> Optional[Path]:
    if not raw or not raw.strip():
        return None
    resolved = _resolve_repo_path(root, raw, "")
    for cand in _candidate_norms(resolved):
        if not _is_under_dir(cand, root_prefix):
            blocked_paths.add(cand)
    return resolved


def _collect_script_paths_and_roots(
    root: Path,
    live_cfg: configparser.ConfigParser,
    root_prefix: str,
    blocked_paths: set[str],
) -> list[Path]:
    candidate_roots: list[Path] = []
    for key in _PROVIDER_SCRIPT_KEYS:
        target = _add_external_blocked_path(
            live_cfg.get("environment", key, fallback=""), root, root_prefix, blocked_paths
        )
        if target is not None:
            candidate_roots.append(target.parent)
    return candidate_roots


def _collect_core_workspace_paths(
    root: Path,
    live_cfg: configparser.ConfigParser,
    root_prefix: str,
    blocked_paths: set[str],
) -> None:
    ws_raw = live_cfg.get("environment", "kardenwort_workspace", fallback="")
    if not ws_raw or not ws_raw.strip():
        return
    ws_path = _resolve_repo_path(root, ws_raw, "")
    for entry_name in ("kardenwort_runner.py", "kardenwort.py"):
        entry_path = ws_path / "src" / "kardenwort" / "core" / entry_name
        _add_external_blocked_path(str(entry_path), root, root_prefix, blocked_paths)


def _collect_provider_python_paths(
    root: Path,
    live_cfg: configparser.ConfigParser,
    root_prefix: str,
    real_sys_exe: str,
    blocked_paths: set[str],
) -> set[str]:
    kardenwort_py_paths: set[str] = set()
    for key in _PROVIDER_PYTHON_KEYS:
        raw_py = live_cfg.get("environment", key, fallback="")
        if not raw_py or not raw_py.strip():
            continue
        py_path = _resolve_repo_path(root, raw_py, "")
        py_real = _real_norm_path(py_path)
        if py_real == real_sys_exe or _is_under_dir(py_real, root_prefix):
            continue
        cands = _candidate_norms(py_path)
        blocked_paths.update(cands)
        if key == "kardenwort_python":
            kardenwort_py_paths.update(cands)
    return kardenwort_py_paths


def _safe_provider_root_prefix(
    cand_dir: Path,
    root_prefix: str,
    guard_dirs: tuple[str, ...],
) -> Optional[str]:
    if len(cand_dir.parts) <= 2:
        return None
    norm_dir = _real_norm_path(cand_dir)
    prefix = _real_dir_prefix(cand_dir)
    if _is_under_dir(norm_dir, root_prefix):
        return None
    if any(norm_dir == g or _is_under_dir(g, prefix) for g in guard_dirs):
        return None
    return prefix


def _resolve_provider_containment(
    root: Path,
    live_cfg: configparser.ConfigParser,
) -> tuple[frozenset[str], tuple[str, ...], frozenset[str]]:
    """Derive blocked external provider script/binary paths, roots, and kardenwort_python paths."""
    root_prefix = _real_dir_prefix(root)
    guard_dirs = (
        _real_norm_path(root),
        _real_norm_path(tempfile.gettempdir()),
        _real_norm_path(Path(sys.executable).parent),
    )
    blocked_paths: set[str] = set()
    candidate_roots = _collect_script_paths_and_roots(root, live_cfg, root_prefix, blocked_paths)
    _collect_core_workspace_paths(root, live_cfg, root_prefix, blocked_paths)
    kardenwort_py_paths = _collect_provider_python_paths(
        root, live_cfg, root_prefix, _real_norm_path(sys.executable), blocked_paths
    )
    safe_roots: list[str] = []
    for cand_dir in candidate_roots:
        prefix = _safe_provider_root_prefix(cand_dir, root_prefix, guard_dirs)
        if prefix is not None:
            safe_roots.append(prefix)
    return frozenset(blocked_paths), tuple(dict.fromkeys(safe_roots)), frozenset(kardenwort_py_paths)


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
    blocked_provider_paths: frozenset[str] = frozenset()
    blocked_provider_roots: tuple[str, ...] = ()
    kardenwort_python_paths: frozenset[str] = frozenset()
    block_external_network: bool = True
    block_provider_subprocesses: bool = True

    @classmethod
    def from_repo(
        cls,
        repo_root: Path,
        *,
        live_secrets_override: Optional[Path] = None,
    ) -> "LiveAssetPolicy":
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
        secrets_path = (
            Path(live_secrets_override).resolve()
            if live_secrets_override is not None
            else resolve_secrets_path(live_cfg, base_dir=root)
        )
        config_path = root / "config.ini"
        debug_log_path = root / "debug.log"
        real_files = frozenset(
            _real_norm_path(p)
            for p in (config_path, mapping_path, debug_log_path, secrets_path, *db_file_objs)
        )
        admission_dirs = (results_dir, favorites_dir, live_db.parent, secrets_path.parent)
        real_admission = tuple(dict.fromkeys(_real_dir_prefix(d) for d in admission_dirs))
        real_hook_dirs = tuple(dict.fromkeys((_real_dir_prefix(results_dir), _real_dir_prefix(favorites_dir))))
        blocked_paths, blocked_roots, kw_py_paths = _resolve_provider_containment(root, live_cfg)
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
            blocked_provider_paths=blocked_paths,
            blocked_provider_roots=blocked_roots,
            kardenwort_python_paths=kw_py_paths,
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
        self.in_isolated_scope: bool = False
        self._is_child_bootstrap: bool = False
        self.violation_log_path: Optional[Path] = None
        self.violation_log_offset: int = 0
        self.violation_log_initialized: bool = False
        self.max_log_read_bytes: int = MAX_CHILD_LOG_READ_BYTES
        self.current_scope: str = "session"
        self.violations: list[str] = []
        self.violation_total: int = 0
        self.session_samples: list[str] = []
        self.session_total: int = 0
        self.channel_errors: list[str] = []
        self.channel_error_total: int = 0
        self.expected_child_acks: set[str] = set()
        self.received_child_acks: set[str] = set()


_STATE = _FirewallState()
_THREAD_LOCAL = threading.local()


def _get_expect_violation_filters() -> list[Optional[str]]:
    filters = getattr(_THREAD_LOCAL, "expect_violation_filters", None)
    if filters is None:
        filters = []
        _THREAD_LOCAL.expect_violation_filters = filters
    return filters


def _is_violation_expected_on_thread(message: str) -> bool:
    filters = _get_expect_violation_filters()
    if not filters:
        return False
    lower_msg = message.lower()
    return any(pattern is None or pattern in lower_msg for pattern in filters)


def _append_violation_log(log_path: Path, message: str) -> None:
    prev_hook = getattr(_THREAD_LOCAL, "in_audit_hook", False)
    _THREAD_LOCAL.in_audit_hook = True
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = json.dumps({"pid": os.getpid(), "message": message}, ensure_ascii=False) + "\n"
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(entry)
    except OSError:
        return
    finally:
        _THREAD_LOCAL.in_audit_hook = prev_hook


def emit_child_firewall_ack(log_path: Path, token: str) -> None:
    """Write a structured child completion acknowledgement line to the firewall log channel."""
    prev_hook = getattr(_THREAD_LOCAL, "in_audit_hook", False)
    _THREAD_LOCAL.in_audit_hook = True
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = json.dumps({"kind": "ack", "pid": os.getpid(), "token": str(token)}, ensure_ascii=False) + "\n"
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(entry)
    except OSError:
        return
    finally:
        _THREAD_LOCAL.in_audit_hook = prev_hook


def set_firewall_scope(scope: str) -> None:
    """Tag subsequent recorded firewall events with the active lifecycle scope."""
    with _STATE.lock:
        _STATE.current_scope = str(scope or "session")


def register_expected_child_ack(token: str) -> None:
    """Register an expected child-process completion token verified at channel close."""
    cleaned = str(token or "").strip()
    if not cleaned:
        raise ValueError("Expected child ack token must be non-empty.")
    with _STATE.lock:
        _STATE.expected_child_acks.add(cleaned)


def _record_event_locked(formatted: str) -> None:
    _STATE.violation_total += 1
    _STATE.session_total += 1
    if len(_STATE.violations) < MAX_VIOLATION_SAMPLES:
        _STATE.violations.append(formatted)
    if len(_STATE.session_samples) < MAX_VIOLATION_SAMPLES:
        _STATE.session_samples.append(formatted)


def _record_channel_error_locked(message: str) -> None:
    _STATE.channel_error_total += 1
    if len(_STATE.channel_errors) < MAX_VIOLATION_SAMPLES:
        _STATE.channel_errors.append(message)
    _record_event_locked(f"[channel] {message}")


def _initialize_violation_log_locked(
    log_path: Optional[Path],
    *,
    is_child_bootstrap: bool,
    max_log_read_bytes: int = MAX_CHILD_LOG_READ_BYTES,
) -> None:
    if log_path is None:
        _STATE.violation_log_path = None
        _STATE.violation_log_offset = 0
        _STATE.violation_log_initialized = False
        _STATE.max_log_read_bytes = max_log_read_bytes
        return
    resolved = Path(log_path).resolve()
    _STATE.violation_log_path = resolved
    _STATE.max_log_read_bytes = max(1, int(max_log_read_bytes))
    if is_child_bootstrap:
        _STATE.violation_log_initialized = False
        return
    prev_hook = getattr(_THREAD_LOCAL, "in_audit_hook", False)
    _THREAD_LOCAL.in_audit_hook = True
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        if not resolved.exists():
            resolved.write_text("", encoding="utf-8")
        _STATE.violation_log_offset = resolved.stat().st_size
        _STATE.violation_log_initialized = True
    finally:
        _THREAD_LOCAL.in_audit_hook = prev_hook


def _stat_violation_log_locked(log_path: Path) -> tuple[Optional[os.stat_result], Optional[str]]:
    prev_hook = getattr(_THREAD_LOCAL, "in_audit_hook", False)
    _THREAD_LOCAL.in_audit_hook = True
    try:
        return os.stat(log_path), None
    except FileNotFoundError:
        return None, "Firewall violation channel missing after initialization"
    except OSError as exc:
        return None, f"Firewall violation channel unreadable: {type(exc).__name__}"
    finally:
        _THREAD_LOCAL.in_audit_hook = prev_hook


def _open_read_log_bytes_locked(log_path: Path, offset: int, to_read: int) -> tuple[bytes, Optional[str]]:
    prev_hook = getattr(_THREAD_LOCAL, "in_audit_hook", False)
    _THREAD_LOCAL.in_audit_hook = True
    try:
        with log_path.open("rb") as handle:
            if to_read <= 0:
                return b"", None
            handle.seek(offset)
            return handle.read(to_read), None
    except OSError as exc:
        return b"", f"Firewall violation channel unreadable: {type(exc).__name__}"
    finally:
        _THREAD_LOCAL.in_audit_hook = prev_hook


def _prepare_unread_window_locked(st_size: int, max_bytes: int) -> tuple[int, bool]:
    if st_size < _STATE.violation_log_offset:
        _record_channel_error_locked("Firewall violation channel truncated below last offset")
        _STATE.violation_log_offset = 0
    unread = st_size - _STATE.violation_log_offset
    return unread, unread > max_bytes


def _read_bounded_log_chunk_locked(
    log_path: Path,
    max_bytes: int,
    *,
    verify_readable: bool = False,
) -> tuple[bytes, bool, Optional[str]]:
    st, stat_err = _stat_violation_log_locked(log_path)
    if st is None:
        return b"", False, stat_err
    unread, overflowed = _prepare_unread_window_locked(st.st_size, max_bytes)
    if unread <= 0 and not verify_readable:
        return b"", False, None
    chunk, read_err = _open_read_log_bytes_locked(log_path, _STATE.violation_log_offset, min(unread, max_bytes))
    if read_err is not None:
        return b"", False, read_err
    if overflowed:
        _record_channel_error_locked(
            f"Firewall violation channel exceeded safe processing budget ({unread} > {max_bytes} bytes)"
        )
        _STATE.violation_log_offset = st.st_size
    return chunk, overflowed, None


def _handle_child_ack_payload_locked(payload: Mapping[str, Any]) -> None:
    token = payload.get("token")
    if isinstance(token, str) and token.strip():
        _STATE.received_child_acks.add(token.strip())
    else:
        _record_channel_error_locked("Firewall violation channel malformed ack record")


def _parse_child_violation_line_locked(line: str) -> None:
    try:
        payload = json.loads(line)
    except ValueError:
        _record_channel_error_locked("Firewall violation channel malformed JSON record")
        return
    if not isinstance(payload, dict):
        _record_channel_error_locked("Firewall violation channel malformed non-object record")
        return
    if payload.get("kind") == "ack":
        _handle_child_ack_payload_locked(payload)
        return
    msg = payload.get("message")
    if not isinstance(msg, str) or not msg.strip():
        _record_channel_error_locked("Firewall violation channel malformed violation record")
        return
    pid = payload.get("pid")
    _record_event_locked(f"[child pid={pid}] {msg}" if pid is not None else msg)


def _advance_chunk_offset_locked(
    chunk_len: int,
    complete_len: int,
    *,
    has_trailing: bool,
    finalize: bool,
    overflowed: bool,
) -> None:
    if overflowed:
        return
    step = complete_len if (has_trailing and not finalize) else chunk_len
    _STATE.violation_log_offset += step
    if has_trailing and finalize:
        _record_channel_error_locked("Firewall violation channel truncated/incomplete trailing record")


def _decode_and_parse_lines_locked(complete_bytes: bytes) -> None:
    if not complete_bytes:
        return
    try:
        text = complete_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        _record_channel_error_locked("Firewall violation channel malformed UTF-8 record")
        return
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line:
            _parse_child_violation_line_locked(line)


def _process_chunk_lines_locked(chunk: bytes, *, finalize: bool, overflowed: bool) -> None:
    if not chunk:
        return
    last_nl = chunk.rfind(b"\n")
    has_trailing = last_nl < len(chunk) - 1
    complete_bytes = chunk[: last_nl + 1] if last_nl >= 0 else b""
    _advance_chunk_offset_locked(
        len(chunk),
        len(complete_bytes),
        has_trailing=has_trailing,
        finalize=finalize,
        overflowed=overflowed,
    )
    _decode_and_parse_lines_locked(complete_bytes)


def _drain_child_violation_log_locked(*, finalize: bool = False) -> None:
    log_path = _STATE.violation_log_path
    if log_path is None or not _STATE.violation_log_initialized:
        return
    chunk, overflowed, read_err = _read_bounded_log_chunk_locked(
        log_path, _STATE.max_log_read_bytes, verify_readable=finalize
    )
    if read_err is not None:
        _record_channel_error_locked(read_err)
    else:
        _process_chunk_lines_locked(chunk, finalize=finalize, overflowed=overflowed)
    if finalize and _STATE.expected_child_acks:
        missing = sorted(_STATE.expected_child_acks - _STATE.received_child_acks)
        if missing:
            _record_channel_error_locked(
                f"Firewall violation channel missing child completion acknowledgement(s): {missing[:5]}"
            )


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


def _active_child_violation_log_locked() -> Optional[Path]:
    if _STATE.violation_log_path is None or _STATE.in_isolated_scope:
        return None
    if os.environ.get(OFFLINE_FIREWALL_ACTIVE_ENV) == "1" and os.environ.get(OFFLINE_FIREWALL_LOG_ENV):
        return _STATE.violation_log_path
    return None


def _should_emit_child_violation_log(log_to_write: Optional[Path]) -> bool:
    return (
        log_to_write is not None
        and bool(os.environ.get(OFFLINE_FIREWALL_ROOT_ENV))
        and bool(getattr(_STATE, "_is_child_bootstrap", False))
    )


def record_firewall_violation(message: str) -> None:
    """Record a blocked firewall event out-of-band with monotonic session totals and scope attribution."""
    if _is_violation_expected_on_thread(message):
        return
    with _STATE.lock:
        log_to_write = _active_child_violation_log_locked()
        scope = _STATE.current_scope
        attributed = f"[scope={scope}] {message}" if scope and scope != "session" else message
        _record_event_locked(attributed)
    if _should_emit_child_violation_log(log_to_write):
        assert log_to_write is not None
        _append_violation_log(log_to_write, attributed)


def get_firewall_session_total() -> int:
    """Return the monotonic count of unhandled firewall events recorded during this session."""
    with _STATE.lock:
        _drain_child_violation_log_locked(finalize=False)
        return _STATE.session_total


def consume_firewall_violation_summary(*, finalize: bool = False) -> ViolationSummary:
    """Return bounded samples and exact count of unclaimed violations, preserving monotonic session totals."""
    with _STATE.lock:
        _drain_child_violation_log_locked(finalize=finalize)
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


def _named_live_file_targets(policy: LiveAssetPolicy) -> tuple[tuple[str, str], ...]:
    return (
        (policy.live_secrets_path, "live secrets store"),
        (policy.live_config_path, "live config.ini"),
        (policy.live_mapping_path, "live anki-mapping.ini"),
        (policy.live_debug_log_path, "live debug.log"),
    )


def _check_named_live_files(
    cands: tuple[str, ...],
    policy: LiveAssetPolicy,
    event: str,
    raw_path: Any,
) -> None:
    for target_path, label in _named_live_file_targets(policy):
        if target_path and _matches_any(cands, frozenset({target_path, _real_norm_path(target_path)})):
            _raise_blocked(f"Live-Asset Firewall blocked {event} on {label}: {raw_path}")


def _check_mutation_target(raw_path: Any, policy: LiveAssetPolicy, event: str) -> None:
    if raw_path is None or isinstance(raw_path, int):
        return
    cands = _candidate_norms(raw_path)
    _check_named_live_files(cands, policy, event, raw_path)
    if _matches_any(cands, policy.live_db_paths) or _matches_any(cands, policy.real_protected_files):
        _raise_blocked(f"Live-Asset Firewall blocked {event} on live SQLite asset: {raw_path}")
    if _matches_dir_prefix(cands, policy):
        _raise_blocked(f"Live-Asset Firewall blocked {event} inside protected live directory: {raw_path}")


def _is_drive_prefix(text: str) -> bool:
    return len(text) == 2 and text[0].isalpha() and text[1] == ":"


def _normalize_sqlite_uri_path(netloc: str, path_text: str) -> str:
    if _is_drive_prefix(netloc):
        return netloc + path_text
    if path_text.startswith("/") and _is_drive_prefix(path_text[1:3]):
        return path_text[1:]
    return path_text


def _is_all_mode(modes: list[str], expected: str) -> bool:
    return bool(modes) and all(m == expected for m in modes)


def _parse_sqlite_target(raw: str) -> tuple[str, bool, bool]:
    if not raw.startswith("file:"):
        return raw, False, False
    parts = urllib.parse.urlsplit(raw)
    modes = urllib.parse.parse_qs(parts.query).get("mode", [])
    path_text = _normalize_sqlite_uri_path(
        urllib.parse.unquote(parts.netloc),
        urllib.parse.unquote(parts.path),
    )
    is_ro = _is_all_mode(modes, "ro")
    is_memory = path_text == ":memory:" or _is_all_mode(modes, "memory")
    return path_text, is_ro, is_memory


def _is_loopback_ip(norm: str) -> bool:
    try:
        addr = ipaddress.ip_address(norm)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(addr.is_loopback or addr.is_unspecified or (mapped is not None and mapped.is_loopback))


def _is_loopback_or_wildcard(host: Any) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="ignore")
    if not isinstance(host, str):
        return False
    norm = host.strip().lower().strip("[]")
    return norm in _LOOPBACK_OR_WILDCARD_HOSTS or _is_loopback_ip(norm)


def _to_cmd_text(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    if isinstance(raw, (str, os.PathLike)):
        return os.fsdecode(os.fspath(raw))
    return str(raw)


def _cmd_basename(tok: str) -> str:
    return os.path.basename(tok.strip().replace("/", os.sep)).lower()


def _exec_stem(tok: str) -> str:
    base = _cmd_basename(tok)
    return base[:-4] if base.endswith(".exe") else base


def _is_same_executable_token(exec_tok: str, arg0_tok: str) -> bool:
    if exec_tok == arg0_tok:
        return True
    if _exec_stem(exec_tok) != _exec_stem(arg0_tok):
        return False
    if os.sep not in arg0_tok and "/" not in arg0_tok:
        return True
    try:
        return _norm_path(exec_tok) == _norm_path(arg0_tok)
    except (OSError, ValueError):
        return False


def _split_cmd_exec_flag(tok: str) -> Optional[tuple[str, str]]:
    """Locate /c or /k inside a cmd.exe option token, including glued switches like /d/c."""
    match = _CMD_EXEC_FLAG_RE.match(tok.strip())
    if match is None:
        return None
    return f"/{match.group(1).lower()}", match.group(2)


class _ShellScanState:
    __slots__ = ("segments", "cur_seg", "buf", "in_double", "in_single")

    def __init__(self) -> None:
        self.segments: list[list[str]] = []
        self.cur_seg: list[str] = []
        self.buf: list[str] = []
        self.in_double: bool = False
        self.in_single: bool = False

    def flush_token(self) -> None:
        if self.buf:
            self.cur_seg.append("".join(self.buf))
            self.buf.clear()

    def flush_seg(self) -> None:
        self.flush_token()
        if self.cur_seg:
            self.segments.append(list(self.cur_seg))
            self.cur_seg.clear()


def _is_paren_escape(ch: str, quote: str, is_powershell: bool) -> bool:
    if quote == "'":
        return False
    return ch == "`" if is_powershell else ch == "\\"


def _update_paren_state(ch: str, quote: str, depth: int) -> tuple[str, int]:
    if quote:
        return ("", depth) if ch == quote else (quote, depth)
    if ch in ('"', "'"):
        return ch, depth
    if ch == "(":
        return "", depth + 1
    if ch == ")":
        return "", depth - 1
    return "", depth


def _find_matching_paren(src: str, start: int, *, is_powershell: bool) -> int:
    depth = 1
    quote = ""
    pos = start
    n = len(src)
    while pos < n:
        ch = src[pos]
        if _is_paren_escape(ch, quote, is_powershell) and pos + 1 < n:
            pos += 2
            continue
        quote, depth = _update_paren_state(ch, quote, depth)
        if depth == 0:
            return pos
        pos += 1
    return n


def _scan_double_subexpr(src: str, i: int, st: _ShellScanState, *, is_powershell: bool) -> int:
    end = _find_matching_paren(src, i + 2, is_powershell=is_powershell)
    inner = src[i + 2 : end]
    if inner.strip():
        st.segments.extend(_scan_shell_segments_single(inner, is_cmd=False, is_powershell=is_powershell))
    return end + 1 if end < len(src) else end


def _scan_double_escape(src: str, i: int, st: _ShellScanState, *, is_cmd: bool, is_powershell: bool) -> Optional[int]:
    if is_cmd or i + 1 >= len(src):
        return None
    if is_powershell:
        if src[i] == "`":
            st.buf.append(src[i + 1])
            return i + 2
        return None
    if src[i] == "\\" and src[i + 1] in ("\\", '"', "$", "`"):
        st.buf.append(src[i + 1])
        return i + 2
    return None


def _scan_double_backtick(src: str, i: int, st: _ShellScanState) -> int:
    pos = i + 1
    n = len(src)
    while pos < n:
        if src[pos] == "\\" and pos + 1 < n:
            pos += 2
            continue
        if src[pos] == "`":
            break
        pos += 1
    inner = src[i + 1 : pos]
    if inner.strip():
        st.segments.extend(_scan_shell_segments_single(inner, is_cmd=False, is_powershell=False))
    return pos + 1 if pos < n else pos


def _scan_double_subst(src: str, i: int, st: _ShellScanState, *, is_cmd: bool, is_powershell: bool) -> Optional[int]:
    if is_cmd:
        return None
    if src[i : i + 2] == "$(":
        return _scan_double_subexpr(src, i, st, is_powershell=is_powershell)
    if not is_powershell and src[i] == "`":
        return _scan_double_backtick(src, i, st)
    return None


def _scan_step_double_quoted(src: str, i: int, st: _ShellScanState, *, is_cmd: bool, is_powershell: bool) -> int:
    esc_nxt = _scan_double_escape(src, i, st, is_cmd=is_cmd, is_powershell=is_powershell)
    if esc_nxt is not None:
        return esc_nxt
    sub_nxt = _scan_double_subst(src, i, st, is_cmd=is_cmd, is_powershell=is_powershell)
    if sub_nxt is not None:
        return sub_nxt
    if src[i] == '"':
        st.in_double = False
    else:
        st.buf.append(src[i])
    return i + 1


def _scan_step_escape(src: str, i: int, st: _ShellScanState, *, is_cmd: bool, is_powershell: bool) -> Optional[int]:
    if i + 1 >= len(src):
        return None
    ch = src[i]
    esc_char = "^" if is_cmd else ("`" if is_powershell else "\\")
    if ch == esc_char:
        st.buf.append(src[i + 1])
        return i + 2
    return None


def _scan_step_quote(src: str, i: int, st: _ShellScanState, *, is_cmd: bool) -> Optional[int]:
    ch = src[i]
    if ch == '"':
        st.in_double = True
        return i + 1
    if not is_cmd and ch == "'":
        st.in_single = True
        return i + 1
    return None


def _tok_is_powershell(tok: str) -> bool:
    clean = tok.lstrip("@;,=()")
    if _cmd_basename(clean) in _POWERSHELL_BINARIES:
        return True
    glued = _split_glued_shell_switch([clean])
    return len(glued) == 2 and _cmd_basename(glued[0]) in _POWERSHELL_BINARIES


def _cmd_seg_is_powershell(seg: list[str]) -> bool:
    if not seg:
        return False
    if _tok_is_powershell(seg[0]):
        return True
    head = seg[0].lstrip("@;,=()").lower()
    return head in _CMD_WRAPPER_HEADS and any(_tok_is_powershell(tok) for tok in seg[1:])


def _scan_step_op(src: str, i: int, st: _ShellScanState, *, is_cmd: bool, is_powershell: bool) -> Optional[int]:
    if i + 1 < len(src) and src[i : i + 2] in ("&&", "||"):
        st.flush_seg()
        return i + 2
    ops = _CMD_OP_CHARS if is_cmd else (_SHELL_OP_CHARS if is_powershell else _POSIX_OP_CHARS)
    if src[i] in ops:
        st.flush_seg()
        return i + 1
    return None


def _scan_step_cmd_delim(ch: str, i: int, st: _ShellScanState) -> Optional[int]:
    if ch == ";":
        st.flush_token()
        if st.cur_seg:
            st.cur_seg.append(";")
        return i + 1
    if ch in ("(", ")"):
        st.flush_token()
        if _cmd_seg_is_powershell(st.cur_seg):
            st.cur_seg.append(ch)
        else:
            st.flush_seg()
        return i + 1
    if ch in (",", "="):
        st.flush_token()
        return i + 1
    return None


def _scan_step_delim(src: str, i: int, st: _ShellScanState, *, is_cmd: bool) -> Optional[int]:
    ch = src[i]
    if is_cmd:
        cmd_nxt = _scan_step_cmd_delim(ch, i, st)
        if cmd_nxt is not None:
            return cmd_nxt
    if ch.isspace():
        st.flush_token()
        return i + 1
    return None


def _scan_step_unquoted(src: str, i: int, st: _ShellScanState, *, is_cmd: bool, is_powershell: bool) -> int:
    for nxt in (
        _scan_step_escape(src, i, st, is_cmd=is_cmd, is_powershell=is_powershell),
        _scan_step_quote(src, i, st, is_cmd=is_cmd),
        _scan_step_op(src, i, st, is_cmd=is_cmd, is_powershell=is_powershell),
        _scan_step_delim(src, i, st, is_cmd=is_cmd),
    ):
        if nxt is not None:
            return nxt
    st.buf.append(src[i])
    return i + 1


def _scan_shell_segments_single(src: str, *, is_cmd: bool, is_powershell: bool = False) -> list[list[str]]:
    st = _ShellScanState()
    i = 0
    n = len(src)
    while i < n:
        if st.in_single:
            if src[i] == "'":
                st.in_single = False
            else:
                st.buf.append(src[i])
            i += 1
        elif st.in_double:
            i = _scan_step_double_quoted(src, i, st, is_cmd=is_cmd, is_powershell=is_powershell)
        else:
            i = _scan_step_unquoted(src, i, st, is_cmd=is_cmd, is_powershell=is_powershell)
    st.flush_seg()
    return st.segments


def _is_dquoted(text: str) -> bool:
    return len(text) >= 2 and text[0] == '"' and text[-1] == '"'


def _split_cmd_segments_aware(text: str) -> list[list[str]]:
    stripped = text.strip()
    if not _is_dquoted(stripped):
        return _scan_shell_segments_single(stripped, is_cmd=True)
    inner = stripped[1:-1]
    if '"' not in inner:
        return _scan_shell_segments_single(inner, is_cmd=True)
    # cmd.exe /c strips outer quotes when inner quotes exist; evaluate both interpretations.
    combined = _scan_shell_segments_single(stripped, is_cmd=True)
    inner_s = inner.strip()
    combined.extend(_scan_shell_segments_single(inner_s, is_cmd=True))
    if _is_dquoted(inner_s):
        combined.extend(_scan_shell_segments_single(inner_s[1:-1], is_cmd=True))
    return combined


def _split_shell_segments_aware(
    text: str,
    *,
    is_cmd: bool = False,
    is_powershell: bool = False,
) -> list[list[str]]:
    """Quote-aware shell splitter yielding per-command segments across operators and grouping."""
    if is_cmd:
        return _split_cmd_segments_aware(text)
    segments = _scan_shell_segments_single(text, is_cmd=False, is_powershell=is_powershell)
    if is_powershell:
        stripped_ps = text.strip()
        if len(stripped_ps) >= 2 and stripped_ps[0] in ('"', "'") and stripped_ps[-1] == stripped_ps[0]:
            segments.extend(_scan_shell_segments_single(stripped_ps[1:-1], is_cmd=False, is_powershell=True))
    return segments


def _looks_like_single_spaced_path(part: str) -> bool:
    """Return True when a spaced token is a single filesystem path rather than a command with args."""
    if any(marker in part for marker in ("://", " -", " /")):
        return False
    stripped = part.strip()
    if len(stripped) >= 3 and _is_drive_prefix(stripped[:2]) and stripped[2] in ("\\", "/"):
        return True
    return stripped.startswith("\\\\")


def _has_any_char(text: str, chars: frozenset[str]) -> bool:
    return any(ch in chars for ch in text)


def _shell_op_sets(is_cmd: bool) -> tuple[frozenset[str], frozenset[str]]:
    if is_cmd:
        return _CMD_OP_TOKENS, _CMD_OP_CHARS
    return _SHELL_OP_TOKENS, _POSIX_OP_CHARS


def _part_has_shell_meta(part: str, *, is_cmd: bool, op_chars: frozenset[str]) -> bool:
    if _has_any_char(part, op_chars) or _has_any_char(part, _QUOTE_CHARS):
        return True
    if is_cmd and _has_any_char(part, _CMD_META_CHARS):
        return True
    return " " in part and not _looks_like_single_spaced_path(part)


def _extend_from_split_part(
    segments: list[list[str]],
    cur: list[str],
    part: str,
    *,
    is_cmd: bool,
) -> list[str]:
    sub_segs = _split_shell_segments_aware(part, is_cmd=is_cmd, is_powershell=False)
    if not sub_segs:
        return cur
    cur.extend(sub_segs[0])
    for extra_seg in sub_segs[1:]:
        if cur:
            segments.append(cur)
        cur = list(extra_seg)
    return cur


def _parse_multi_shell_parts(parts: list[str], *, is_cmd: bool) -> list[list[str]]:
    op_tokens, op_chars = _shell_op_sets(is_cmd)
    segments: list[list[str]] = []
    cur: list[str] = []
    for part in parts:
        if part in op_tokens:
            if cur:
                segments.append(cur)
                cur = []
        elif _part_has_shell_meta(part, is_cmd=is_cmd, op_chars=op_chars):
            cur = _extend_from_split_part(segments, cur, part, is_cmd=is_cmd)
        else:
            cur.append(part)
    if cur:
        segments.append(cur)
    return segments


def _parse_shell_body_parts(
    parts: list[str],
    *,
    is_cmd: bool,
    is_powershell: bool,
) -> list[list[str]]:
    if not parts:
        return []
    if is_powershell:
        return _split_shell_segments_aware(" ".join(parts), is_cmd=False, is_powershell=True)
    if len(parts) == 1:
        return _split_shell_segments_aware(parts[0], is_cmd=is_cmd, is_powershell=False)
    return _parse_multi_shell_parts(parts, is_cmd=is_cmd)


def _is_python_executable(tok: str) -> bool:
    base = _cmd_basename(tok)
    return base.startswith("python") or base in ("py", "py.exe")


def _is_ps_encoded_flag_name(flag_name: str) -> bool:
    return flag_name == "ec" or (bool(flag_name) and "encodedcommand".startswith(flag_name))


def _is_ps_command_flag_name(flag_name: str) -> bool:
    return flag_name == "c" or (len(flag_name) >= 3 and "command".startswith(flag_name))


def _is_ps_value_option_name(flag_name: str) -> bool:
    if flag_name in _PS_VALUE_OPTION_ALIASES:
        return True
    return any(len(flag_name) >= min_len and full.startswith(flag_name) for full, min_len in _PS_VALUE_OPTION_PREFIXES)


def _expand_cmd_segment(seg: list[str], *, depth: int, ps_context: bool) -> list[list[str]]:
    for idx, tok in enumerate(seg[1:], start=1):
        flag_hit = _split_cmd_exec_flag(tok)
        if flag_hit is not None:
            _flag, attached = flag_hit
            body_parts = ([attached] if attached else []) + seg[idx + 1 :]
            sub_segs = _parse_shell_body_parts(body_parts, is_cmd=True, is_powershell=False)
            expanded: list[list[str]] = [seg[: idx + 1]]
            for sub in sub_segs:
                expanded.extend(_expand_segment_recursive(sub, depth=depth + 1, ps_context=ps_context, strip_at=True))
            return expanded
    return [[_PS_SEG_MARKER, *seg]] if ps_context else [seg]


def _extract_posix_dash_c(tok: str, tail: list[str]) -> Optional[tuple[list[str], list[str]]]:
    stripped = tok.strip()
    if not stripped.startswith("-") or stripped.startswith("--") or "c" not in stripped[1:]:
        return None
    attached = stripped[stripped.find("c", 1) + 1 :]
    if attached:
        return [attached], tail
    return (tail[:1] if tail else []), tail[1:]


def _expand_posix_segment(seg: list[str], *, depth: int, ps_context: bool) -> list[list[str]]:
    for idx, tok in enumerate(seg[1:], start=1):
        hit = _extract_posix_dash_c(tok, seg[idx + 1 :])
        if hit is None:
            continue
        body_parts, extra_args = hit
        sub_segs = _parse_shell_body_parts(body_parts, is_cmd=False, is_powershell=False)
        expanded: list[list[str]] = [seg[: idx + 1]]
        if extra_args:
            expanded.append(extra_args)
        for sub in sub_segs:
            expanded.extend(_expand_segment_recursive(sub, depth=depth + 1, ps_context=ps_context, strip_at=False))
        return expanded
    return [[_PS_SEG_MARKER, *seg]] if ps_context else [seg]


def _expand_ps_body(prefix: list[str], body_parts: list[str], *, depth: int) -> list[list[str]]:
    sub_segs = _parse_shell_body_parts(body_parts, is_cmd=False, is_powershell=True)
    expanded: list[list[str]] = [prefix]
    for sub in sub_segs:
        expanded.extend(_expand_segment_recursive(sub, depth=depth + 1, ps_context=True, strip_at=False))
    return expanded


def _handle_ps_flag(
    seg: list[str],
    idx: int,
    stripped: str,
    *,
    depth: int,
) -> tuple[Optional[list[list[str]]], bool]:
    flag_name, has_colon, _ = stripped.lower()[1:].partition(":")
    if _is_ps_encoded_flag_name(flag_name):
        return [[_PS_ENCODED_SENTINEL]], False
    if flag_name in ("file", "f"):
        return [seg], False
    if _is_ps_command_flag_name(flag_name):
        raw_attached = stripped[1:].partition(":")[2] if has_colon else ""
        body_parts = ([raw_attached] if raw_attached else []) + seg[idx + 1 :]
        return _expand_ps_body(seg[: idx + 1], body_parts, depth=depth), False
    return None, (not has_colon and _is_ps_value_option_name(flag_name))


def _expand_ps_segment(seg: list[str], *, depth: int) -> list[list[str]]:
    expect_val = False
    for idx, tok in enumerate(seg[1:], start=1):
        if expect_val:
            expect_val = False
            continue
        stripped = tok.strip()
        if stripped.startswith(("-", "/")) and len(stripped) > 1:
            result, expect_val = _handle_ps_flag(seg, idx, stripped, depth=depth)
            if result is not None:
                return result
            continue
        return _expand_ps_body(seg[:idx], seg[idx:], depth=depth)
    return [seg]


def _split_glued_shell_switch(seg: list[str]) -> list[str]:
    """Split Windows no-space shell+switch tokens like 'cmd/c', 'cmd.exe/c', or 'powershell/c'."""
    if not seg or "/" not in seg[0]:
        return seg
    head = seg[0]
    slash_idx = head.find("/")
    while slash_idx > 0:
        prefix = head[:slash_idx]
        if _cmd_basename(prefix) in (_CMD_BINARIES | _POWERSHELL_BINARIES):
            return [prefix, head[slash_idx:], *seg[1:]]
        slash_idx = head.find("/", slash_idx + 1)
    return seg


def _strip_cmd_leading_prefixes(seg: list[str]) -> list[str]:
    work = list(seg)
    while work:
        cleaned = work[0].lstrip("@;,=()")
        if cleaned:
            work[0] = cleaned
            return _split_glued_shell_switch(work)
        work = work[1:]
    return []


def _is_wrapper_head(head: str, *, strip_at: bool, ps_context: bool) -> bool:
    low = head.lower()
    if strip_at and low in _CMD_WRAPPER_HEADS:
        return True
    return not ps_context and low in _POSIX_WRAPPER_HEADS


def _is_embedded_exec_token(tok: str, *, strip_at: bool) -> bool:
    clean = tok.lstrip("@;,=()") if strip_at else tok
    if not clean:
        return False
    base = _cmd_basename(clean)
    if base in _SHELL_BINARIES or _is_python_executable(clean):
        return True
    glued = _split_glued_shell_switch([clean])
    return len(glued) == 2 and _cmd_basename(glued[0]) in _SHELL_BINARIES


def _expand_wrapper_segment(
    work: list[str],
    *,
    depth: int,
    ps_context: bool,
    strip_at: bool,
) -> Optional[list[list[str]]]:
    if not _is_wrapper_head(work[0], strip_at=strip_at, ps_context=ps_context):
        return None
    for idx in range(1, len(work)):
        if _is_embedded_exec_token(work[idx], strip_at=strip_at):
            prefix_seg = [_PS_SEG_MARKER, *work[:idx]] if ps_context else work[:idx]
            tail_expanded = _expand_segment_recursive(
                work[idx:], depth=depth + 1, ps_context=ps_context, strip_at=strip_at
            )
            return [prefix_seg, *tail_expanded]
    return None


def _dispatch_shell_expand(
    work: list[str],
    *,
    first_base: str,
    depth: int,
    ps_context: bool,
) -> list[list[str]]:
    if depth >= _MAX_SHELL_EXPAND_DEPTH:
        return [[_DEPTH_EXCEEDED_SENTINEL]]
    if first_base in _CMD_BINARIES:
        return _expand_cmd_segment(work, depth=depth, ps_context=ps_context)
    if first_base in _POWERSHELL_BINARIES:
        return _expand_ps_segment(work, depth=depth)
    return _expand_posix_segment(work, depth=depth, ps_context=ps_context)


def _expand_segment_recursive(
    seg: list[str],
    *,
    depth: int,
    ps_context: bool,
    strip_at: bool,
) -> list[list[str]]:
    work = _strip_cmd_leading_prefixes(seg) if strip_at else list(seg)
    if not work:
        return []
    first_base = _cmd_basename(work[0])
    if first_base in _SHELL_BINARIES:
        return _dispatch_shell_expand(work, first_base=first_base, depth=depth, ps_context=ps_context)
    wrapped = _expand_wrapper_segment(work, depth=depth, ps_context=ps_context, strip_at=strip_at)
    if wrapped is not None:
        return wrapped
    return [[_PS_SEG_MARKER, *work]] if ps_context else [work]


def _scan_python_short_trim(chars: str) -> tuple[bool, bool, bool]:
    for idx, ch in enumerate(chars):
        if ch == "c":
            return True, False, False
        if ch == "m":
            return False, True, False
        if ch in _PYTHON_VALUE_FLAGS:
            return False, False, (idx + 1 >= len(chars))
    return False, False, False


def _classify_trim_opt(tok: str) -> tuple[bool, bool, bool]:
    if tok in ("-", "--"):
        return False, True, False
    if tok.startswith("--"):
        return False, False, (tok == "--check-hash-based-pycs")
    if tok.startswith("-") and len(tok) > 1:
        return (False, False, False) if tok[1].isdigit() else _scan_python_short_trim(tok[1:])
    return False, True, False


def _trim_python_segment_at_dash_c(seg: list[str]) -> list[str]:
    if not seg or not _is_python_executable(seg[0]):
        return seg
    trimmed: list[str] = [seg[0]]
    expect_opt_value = False
    for tok in seg[1:]:
        if expect_opt_value:
            trimmed.append(tok)
            expect_opt_value = False
            continue
        stop_c, keep_rest, expect_opt_value = _classify_trim_opt(tok)
        if keep_rest:
            trimmed.extend(seg[len(trimmed) :])
            return trimmed
        trimmed.append(tok)
        if stop_c:
            return trimmed
    return trimmed


def _consume_win_backslashes(text: str, pos: int, buf: list[str]) -> int:
    """Apply Windows CommandLineToArgvW backslash-run rules before '\"'."""
    n = len(text)
    start = pos
    while pos < n and text[pos] == "\\":
        pos += 1
    count = pos - start
    if pos < n and text[pos] == '"':
        buf.append("\\" * (count // 2))
        if count % 2 == 1:
            buf.append('"')
            return pos + 1
        return pos
    buf.append("\\" * count)
    return pos


def _skip_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    return pos


def _consume_quoted_token_part(text: str, pos: int, quote: str, buf: list[str]) -> int:
    n = len(text)
    pos += 1
    while pos < n:
        ch = text[pos]
        if quote == '"' and ch == "\\":
            pos = _consume_win_backslashes(text, pos, buf)
            continue
        if ch == quote:
            return pos + 1
        buf.append(ch)
        pos += 1
    return pos


def _read_next_cmdline_token(text: str, pos: int, *, allow_single_quote: bool = False) -> tuple[str, int]:
    """Read one quote-aware whitespace-delimited command-line token without splitting shell operators."""
    pos = _skip_ws(text, pos)
    n = len(text)
    buf: list[str] = []
    while pos < n and not text[pos].isspace():
        ch = text[pos]
        if ch == '"':
            pos = _consume_quoted_token_part(text, pos, '"', buf)
        elif allow_single_quote and ch == "'":
            pos = _consume_quoted_token_part(text, pos, "'", buf)
        elif ch == "\\":
            pos = _consume_win_backslashes(text, pos, buf)
        else:
            buf.append(ch)
            pos += 1
    return "".join(buf), pos


def _split_leading_exec_and_tail(text: str) -> tuple[str, str]:
    lead_tok, next_pos = _read_next_cmdline_token(text, 0)
    return lead_tok, text[next_pos:]


def _tokenize_cmdline_no_ops(text: str, *, allow_single_quote: bool = False) -> list[str]:
    tokens: list[str] = []
    pos = _skip_ws(text, 0)
    n = len(text)
    while pos < n:
        tok, pos = _read_next_cmdline_token(text, pos, allow_single_quote=allow_single_quote)
        tokens.append(tok)
        pos = _skip_ws(text, pos)
    return tokens


def _cmd_body_from_flag(flag: str, attached: str, rest: str) -> list[str]:
    body = f"{attached} {rest}" if (attached and rest) else (attached or rest)
    return [flag, body] if body else [flag]


def _build_cmd_string_segment(shell_tok: str, tail: str) -> list[str]:
    opts: list[str] = []
    pos = _skip_ws(tail, 0)
    n = len(tail)
    while pos < n:
        tok, pos = _read_next_cmdline_token(tail, pos, allow_single_quote=False)
        flag_hit = _split_cmd_exec_flag(tok)
        if flag_hit is not None:
            flag, attached = flag_hit
            return [shell_tok, *opts, *_cmd_body_from_flag(flag, attached, tail[pos:].lstrip())]
        opts.append(tok)
        pos = _skip_ws(tail, pos)
    return [shell_tok, *opts]


def _build_shell_string_segment(shell_tok: str, tail: str) -> list[str]:
    base = _cmd_basename(shell_tok)
    if base in _CMD_BINARIES:
        return _build_cmd_string_segment(shell_tok, tail)
    return [shell_tok, *_tokenize_cmdline_no_ops(tail, allow_single_quote=(base in _POSIX_SHELL_BINARIES))]


def _resolve_lead_shell_and_tail(lead_tok: str, tail: str) -> Optional[tuple[str, str]]:
    lead_clean = lead_tok.lstrip("@;,=()")
    if _cmd_basename(lead_clean) in _SHELL_BINARIES:
        return lead_clean, tail
    glued = _split_glued_shell_switch([lead_clean])
    if len(glued) == 2:
        return glued[0], f"{glued[1]}{tail}"
    return None


def _try_shell_str_with_exec(exec_text: str, lead_tok: str, tail: str, full_text: str) -> Optional[list[list[str]]]:
    if _cmd_basename(exec_text) in _SHELL_BINARIES:
        if _is_same_executable_token(exec_text, lead_tok):
            return [_build_shell_string_segment(exec_text, tail)]
        if lead_tok.startswith(("-", "/")):
            return [_build_shell_string_segment(exec_text, full_text)]
        return [_build_shell_string_segment(exec_text, tail), [lead_tok]]
    lead_shell = _resolve_lead_shell_and_tail(lead_tok, tail)
    if not _is_same_executable_token(exec_text, lead_tok) and lead_shell is not None:
        exec_args = _tokenize_cmdline_no_ops(tail, allow_single_quote=False)
        return [[exec_text, *exec_args], _build_shell_string_segment(lead_shell[0], lead_shell[1])]
    return None


def _attach_exec_to_arg_segs(exec_text: str, arg_segs: list[list[str]]) -> list[list[str]]:
    if not arg_segs:
        return [[exec_text]]
    if _is_same_executable_token(exec_text, arg_segs[0][0]):
        arg_segs[0][0] = exec_text
        return arg_segs
    if arg_segs[0][0].startswith(("-", "/")):
        arg_segs[0] = [exec_text, *arg_segs[0]]
        return arg_segs
    return [[exec_text, *arg_segs[0][1:]], [arg_segs[0][0]], *arg_segs[1:]]


def _build_str_with_exec(exec_text: str, lead_tok: str, tail: str, full_text: str) -> list[list[str]]:
    shell_segs = _try_shell_str_with_exec(exec_text, lead_tok, tail, full_text)
    if shell_segs is not None:
        return shell_segs
    tokens = _tokenize_cmdline_no_ops(full_text, allow_single_quote=False)
    return _attach_exec_to_arg_segs(exec_text, [tokens] if tokens else [])


def _build_str_command_segments(exec_text: str, text: str) -> list[list[str]]:
    if not text.strip():
        return [[exec_text]] if exec_text else []
    lead_tok, tail = _split_leading_exec_and_tail(text)
    if exec_text:
        return _build_str_with_exec(exec_text, lead_tok, tail, text)
    lead_shell = _resolve_lead_shell_and_tail(lead_tok, tail)
    if lead_shell is not None:
        return [_build_shell_string_segment(lead_shell[0], lead_shell[1])]
    tokens = _tokenize_cmdline_no_ops(text, allow_single_quote=False)
    return [tokens] if tokens else []


def _build_list_command_segments(exec_text: str, raw_args: Sequence[Any]) -> list[list[str]]:
    arg_list = [_to_cmd_text(item) for item in raw_args]
    if not exec_text:
        return [arg_list] if arg_list else []
    if not arg_list:
        return [[exec_text]]
    if _is_same_executable_token(exec_text, arg_list[0]):
        return [[exec_text, *arg_list[1:]]]
    if arg_list[0].startswith(("-", "/")):
        return [[exec_text, *arg_list]]
    return [[exec_text, *arg_list[1:]], [arg_list[0]]]


def _build_initial_command_segments(raw_exec: Any, raw_args: Any) -> list[list[str]]:
    exec_text = _to_cmd_text(raw_exec) if (raw_exec is not None and raw_exec != "") else ""
    if isinstance(raw_args, (list, tuple)):
        return _build_list_command_segments(exec_text, raw_args)
    if isinstance(raw_args, (str, bytes)):
        return _build_str_command_segments(exec_text, _to_cmd_text(raw_args))
    return [[exec_text]] if exec_text else []


def _trim_expanded_segment(seg: list[str], *, stop_at_dash_c: bool) -> list[str]:
    if not stop_at_dash_c:
        return seg
    if seg[0] == _PS_SEG_MARKER and len(seg) > 1:
        return [_PS_SEG_MARKER, *_trim_python_segment_at_dash_c(seg[1:])]
    return _trim_python_segment_at_dash_c(seg)


def _flatten_segments(segments: list[list[str]]) -> list[str]:
    flattened: list[str] = []
    for idx, seg in enumerate(segments):
        if idx > 0:
            flattened.append(_CMD_SEG_SEP)
        flattened.extend(seg)
    return flattened


def _extract_command_tokens(raw_exec: Any, raw_args: Any, *, stop_at_dash_c: bool) -> list[str]:
    initial_segments = _build_initial_command_segments(raw_exec, raw_args)
    strip_top_at = raw_exec is None and isinstance(raw_args, (str, bytes))
    expanded: list[list[str]] = []
    for seg in initial_segments:
        expanded.extend(_expand_segment_recursive(seg, depth=0, ps_context=False, strip_at=strip_top_at))
    final_segments = [_trim_expanded_segment(seg, stop_at_dash_c=stop_at_dash_c) for seg in expanded if seg]
    return _flatten_segments(final_segments)


def _is_short_flag(stripped: str) -> bool:
    return stripped.startswith("-") and not stripped.startswith("--")


def _looks_like_path_token(stripped: str) -> bool:
    if "\n" in stripped:
        return False
    return stripped.startswith(".") or any(ch in stripped for ch in (os.sep, "/", ":"))


def _match_blocked_path_token(stripped: str, policy: LiveAssetPolicy) -> Optional[str]:
    try:
        cands = _candidate_norms(stripped)
    except (OSError, ValueError):
        return None
    for cand in cands:
        if cand in policy.blocked_provider_paths:
            return f"blocked provider path {stripped!r}"
        if any(_is_under_dir(cand, prefix) for prefix in policy.blocked_provider_roots):
            return f"blocked external provider root {stripped!r}"
    return None


def _token_matches_blocked_provider(tok: str, policy: LiveAssetPolicy) -> Optional[str]:
    if not tok:
        return None
    stripped = tok.strip()
    if not stripped or _is_short_flag(stripped):
        return None
    base = _cmd_basename(stripped)
    if base in _BLOCKED_PROVIDER_BASENAMES:
        return f"blocked provider executable/script {base!r}"
    if base in _BLOCKED_EGRESS_TOOLS:
        return f"blocked external egress tool {base!r}"
    if _looks_like_path_token(stripped):
        return _match_blocked_path_token(stripped, policy)
    return None


def _is_blocked_module_name(mod_name: str) -> bool:
    clean = mod_name.strip().lower()
    return clean in _BLOCKED_PROVIDER_MODULES or any(
        clean.startswith(f"{b}.") for b in _BLOCKED_PROVIDER_MODULES
    )


def _split_flattened_segments(tokens: list[str]) -> list[list[str]]:
    segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok == _CMD_SEG_SEP:
            if cur:
                segments.append(cur)
                cur = []
            continue
        cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _check_ps_segment_for_http(event: str, seg: list[str]) -> None:
    for tok in seg:
        clean = tok.strip().strip("\"'").lstrip("@&.").lower()
        if not clean:
            continue
        cmd_tail = clean.rsplit("\\", 1)[-1]
        if cmd_tail in _BLOCKED_PS_HTTP_CMDLETS:
            _raise_blocked(
                f"Live-Asset Firewall blocked {event}: blocked PowerShell HTTP cmdlet {tok!r}"
            )
        type_norm = clean.replace("[", "").replace("]", "")
        if any(http_type in type_norm for http_type in _BLOCKED_PS_HTTP_TYPES):
            _raise_blocked(
                f"Live-Asset Firewall blocked {event}: blocked PowerShell HTTP type {tok!r}"
            )


def _check_blocked_token(event: str, tok: str, policy: LiveAssetPolicy) -> None:
    reason = _token_matches_blocked_provider(tok, policy)
    if reason is not None:
        _raise_blocked(f"Live-Asset Firewall blocked {event}: {reason}")


def _check_blocked_module(event: str, mod_name: str) -> None:
    if _is_blocked_module_name(mod_name):
        _raise_blocked(
            f"Live-Asset Firewall blocked {event} invoking offline-disallowed module {mod_name!r}"
        )


def _check_python_short_cluster(event: str, cluster: str) -> tuple[bool, bool, bool, bool]:
    """Validate a Python short-flag cluster; return (in_opts, expect_module, expect_value, stop_seg)."""
    for idx, ch in enumerate(cluster):
        if ch in _PYTHON_ISOLATION_FLAGS:
            _raise_blocked(
                f"Live-Asset Firewall blocked {event}: Python isolation flag -{ch} bypasses offline firewall"
            )
        if ch == "m":
            attached_mod = cluster[idx + 1 :]
            if attached_mod:
                _check_blocked_module(event, attached_mod)
                return False, False, False, False
            return True, True, False, False
        if ch == "c":
            return False, False, False, True
        if ch in _PYTHON_VALUE_FLAGS:
            return True, False, (idx + 1 >= len(cluster)), False
    return True, False, False, False


def _step_python_opt(event: str, tok: str) -> Optional[tuple[bool, bool, bool, bool]]:
    if tok in ("-", "--"):
        return False, False, False, False
    if tok.startswith("--"):
        return True, False, (tok == "--check-hash-based-pycs"), False
    if tok.startswith("-") and len(tok) > 1:
        if tok[1].isdigit():
            return True, False, False, False
        return _check_python_short_cluster(event, tok[1:])
    return None


def _check_python_segment(event: str, seg: list[str], policy: LiveAssetPolicy) -> None:
    _check_blocked_token(event, seg[0], policy)
    in_opts, expect_module, expect_value = True, False, False
    for tok in seg[1:]:
        if expect_module:
            _check_blocked_module(event, tok)
            expect_module, in_opts = False, False
            continue
        if expect_value:
            expect_value = False
            _check_blocked_token(event, tok, policy)
            continue
        if in_opts:
            opt_res = _step_python_opt(event, tok)
            if opt_res is not None:
                in_opts, expect_module, expect_value, stop_seg = opt_res
                if stop_seg:
                    return
                continue
            in_opts = False
        _check_blocked_token(event, tok, policy)


def _check_single_segment(event: str, seg: list[str], policy: LiveAssetPolicy) -> None:
    if not seg:
        return
    if _is_python_executable(seg[0]):
        _check_python_segment(event, seg, policy)
        return
    for tok in seg:
        _check_blocked_token(event, tok, policy)


def _is_valid_loopback_host(host: str) -> bool:
    return bool(host) and host not in ("0.0.0.0", "::") and _is_loopback_or_wildcard(host)


def _is_isolated_loopback_spacy_url(raw_url: str, policy: LiveAssetPolicy) -> bool:
    try:
        parts = urllib.parse.urlsplit(raw_url.strip())
        port = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() != "http" or port is None:
        return False
    host = (parts.hostname or "").strip().lower()
    if not _is_valid_loopback_host(host):
        return False
    return 1 <= port <= 65535 and port not in policy.protected_ports


def _is_allowed_core_head(head_tok: str, policy: LiveAssetPolicy) -> bool:
    if _token_matches_blocked_provider(head_tok, policy) is None:
        return True
    try:
        head_cands = _candidate_norms(head_tok.strip())
    except (OSError, ValueError):
        return False
    return any(c in policy.kardenwort_python_paths for c in head_cands)


def _extract_short_m_module(chars: str, c_pos: int, seg: list[str], idx: int) -> Optional[tuple[str, int]]:
    attached = chars[c_pos + 1 :]
    if attached:
        return attached, idx + 1
    if idx + 1 < len(seg):
        return seg[idx + 1], idx + 2
    return None


def _scan_core_short_cluster(
    chars: str,
    seg: list[str],
    idx: int,
) -> tuple[Optional[str], Optional[int], bool, bool]:
    for c_pos, ch in enumerate(chars):
        if ch in _PYTHON_ISOLATION_FLAGS or ch == "c":
            return None, None, False, True
        if ch == "m":
            hit = _extract_short_m_module(chars, c_pos, seg, idx)
            return (hit[0], hit[1], False, False) if hit is not None else (None, None, False, True)
        if ch in _PYTHON_VALUE_FLAGS:
            return None, None, (c_pos + 1 >= len(chars)), False
    return None, None, False, False


def _step_core_opt(seg: list[str], idx: int) -> tuple[Optional[str], Optional[int], bool, bool]:
    tok = seg[idx]
    if tok in ("-", "--"):
        return None, None, False, True
    if tok.startswith("--"):
        return None, None, (tok == "--check-hash-based-pycs"), False
    if tok.startswith("-") and len(tok) > 1:
        return (None, None, False, False) if tok[1].isdigit() else _scan_core_short_cluster(tok[1:], seg, idx)
    return None, None, False, True


def _locate_core_module_args(seg: list[str]) -> Optional[list[str]]:
    expect_value = False
    for idx in range(1, len(seg)):
        if expect_value:
            expect_value = False
            continue
        mod_name, mod_idx, expect_value, rejected = _step_core_opt(seg, idx)
        if rejected:
            return None
        if mod_idx is not None:
            return seg[mod_idx:] if (mod_name or "").strip().lower() == "kardenwort.core.kardenwort" else None
    return None


def _extract_spacy_url_flag(mod_args: list[str], arg_i: int) -> Optional[tuple[str, int]]:
    tok = mod_args[arg_i]
    if "=" in tok:
        return tok.split("=", 1)[1], arg_i + 1
    if arg_i + 1 < len(mod_args):
        return mod_args[arg_i + 1], arg_i + 2
    return None


def _consume_core_mod_arg(
    mod_args: list[str],
    arg_i: int,
    spacy_urls: list[str],
) -> tuple[int, bool, bool]:
    tok = mod_args[arg_i]
    flag_head = tok.split("=", 1)[0].lower()
    if flag_head.startswith(("--ser", "--o")):
        return arg_i + 1, False, False
    if tok in ("--structured-output", "--json-ipc"):
        return arg_i + 1, True, True
    if flag_head == "--spacy-server-url":
        hit = _extract_spacy_url_flag(mod_args, arg_i)
        if hit is None:
            return arg_i + 1, False, False
        spacy_urls.append(hit[0])
        return hit[1], False, True
    return arg_i + 1, False, (not flag_head.startswith("--sp"))


def _validate_core_mod_args(mod_args: list[str], policy: LiveAssetPolicy) -> bool:
    has_structured = False
    spacy_urls: list[str] = []
    arg_i = 0
    while arg_i < len(mod_args):
        if _token_matches_blocked_provider(mod_args[arg_i], policy) is not None:
            return False
        arg_i, saw_structured, ok = _consume_core_mod_arg(mod_args, arg_i, spacy_urls)
        if not ok:
            return False
        has_structured = has_structured or saw_structured
    return has_structured and len(spacy_urls) == 1 and _is_isolated_loopback_spacy_url(spacy_urls[0], policy)


def _is_valid_core_seg_shape(seg: list[str]) -> bool:
    return len(seg) >= 4 and seg[0] != _PS_SEG_MARKER and _is_python_executable(seg[0])


def _is_allowed_isolated_core_extraction(
    event: str,
    segments: list[list[str]],
    policy: LiveAssetPolicy,
) -> bool:
    """Permit direct local kardenwort.core.kardenwort strictly with --structured-output and isolated loopback twin."""
    if event != "subprocess.Popen" or len(segments) != 1:
        return False
    seg = segments[0]
    if not _is_valid_core_seg_shape(seg) or not _is_allowed_core_head(seg[0], policy):
        return False
    mod_args = _locate_core_module_args(seg)
    return mod_args is not None and _validate_core_mod_args(mod_args, policy)


def _check_command_for_provider_block(event: str, tokens: list[str], policy: LiveAssetPolicy) -> None:
    if not policy.block_provider_subprocesses:
        return
    segments = _split_flattened_segments(tokens)
    if _is_allowed_isolated_core_extraction(event, segments, policy):
        return
    for seg in segments:
        if seg[0] == _DEPTH_EXCEEDED_SENTINEL:
            _raise_blocked(
                f"Live-Asset Firewall blocked {event}: nested shell expansion exceeded depth {_MAX_SHELL_EXPAND_DEPTH}"
            )
        if seg[0] == _PS_ENCODED_SENTINEL:
            _raise_blocked(
                f"Live-Asset Firewall blocked {event}: PowerShell -EncodedCommand is disallowed offline"
            )
        if seg[0] == _PS_SEG_MARKER:
            actual = seg[1:]
            _check_ps_segment_for_http(event, actual)
            _check_single_segment(event, actual, policy)
            continue
        _check_single_segment(event, seg, policy)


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


def _is_live_db_cands(cands: tuple[str, ...], policy: LiveAssetPolicy) -> bool:
    return _matches_any(cands, policy.live_db_paths) or _matches_any(cands, policy.real_db_paths)


def _live_cfg_secrets_set(policy: LiveAssetPolicy) -> frozenset[str]:
    return frozenset({
        policy.live_config_path,
        policy.live_secrets_path,
        _real_norm_path(policy.live_config_path),
        _real_norm_path(policy.live_secrets_path),
    })


def _is_ro_backup_allowed(is_ro_uri: bool, is_memory: bool) -> bool:
    return _STATE.ro_backup_depth > 0 and is_ro_uri and not is_memory


def _check_sqlite_cands(
    cands: tuple[str, ...],
    raw: str,
    *,
    is_ro_uri: bool,
    is_memory: bool,
    policy: LiveAssetPolicy,
) -> None:
    if _is_live_db_cands(cands, policy):
        if _is_ro_backup_allowed(is_ro_uri, is_memory):
            return
        _raise_blocked(f"Live-Asset Firewall blocked sqlite3.connect to live database: {raw}")
    if _matches_dir_prefix(cands, policy):
        _raise_blocked(f"Live-Asset Firewall blocked sqlite3.connect inside live directory: {raw}")
    if _matches_any(cands, _live_cfg_secrets_set(policy)):
        _raise_blocked(f"Live-Asset Firewall blocked sqlite3.connect on live config/secrets: {raw}")


def _handle_sqlite_event(args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if not args:
        return
    raw = _decode_sqlite_target(args[0])
    if raw == ":memory:":
        return
    fs_path, is_ro_uri, is_memory = _parse_sqlite_target(raw)
    if not fs_path or fs_path == ":memory:":
        return
    _check_sqlite_cands(_candidate_norms(fs_path), raw, is_ro_uri=is_ro_uri, is_memory=is_memory, policy=policy)


def _extract_socket_addr(event: str, args: tuple[Any, ...]) -> Optional[tuple[Any, Any]]:
    cand: Any = None
    if event == "socket.sendto" and len(args) >= 3:
        cand = args[-1]
    elif len(args) >= 2:
        cand = args[1]
    if isinstance(cand, tuple) and len(cand) >= 2:
        return cand[0], cand[1]
    return None


def _is_blocked_external_socket(event: str, host: Any, policy: LiveAssetPolicy) -> bool:
    return (
        event in ("socket.connect", "socket.sendto")
        and policy.block_external_network
        and not _is_loopback_or_wildcard(host)
    )


def _handle_socket_event(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    addr = _extract_socket_addr(event, args)
    if addr is None:
        return
    host, port = addr
    if isinstance(port, int) and port in policy.protected_ports and _is_loopback_or_wildcard(host):
        _raise_blocked(
            f"Live-Asset Firewall blocked {event} targeting live protected port {port} ({host!r})"
        )
    if _is_blocked_external_socket(event, host, policy):
        _raise_blocked(
            f"Live-Asset Firewall blocked external {event} egress targeting ({host!r}, {port!r})"
        )


def _extract_lookup_raw_host(event: str, args: tuple[Any, ...]) -> Any:
    if event == "socket.getnameinfo" and isinstance(args[0], tuple) and args[0]:
        return args[0][0]
    return args[0]


def _decode_lookup_host(raw_host: Any) -> str:
    return raw_host.decode("ascii", errors="ignore") if isinstance(raw_host, bytes) else str(raw_host)


def _handle_host_lookup_event(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if not policy.block_external_network or not args:
        return
    raw_host = _extract_lookup_raw_host(event, args)
    if not raw_host:
        return
    host = _decode_lookup_host(raw_host)
    norm = host.strip().lower().strip("[]")
    if not norm or _is_loopback_or_wildcard(norm) or norm == _LOCAL_HOSTNAME:
        return
    _raise_blocked(f"Live-Asset Firewall blocked external DNS lookup via {event}({host!r})")


def _parse_network_url_host_port(req_url: str) -> Optional[tuple[str, int]]:
    parts = urllib.parse.urlsplit(req_url)
    scheme = parts.scheme.lower()
    if scheme not in _NETWORK_URL_SCHEMES:
        return None
    port = parts.port or (443 if scheme in ("https", "wss") else 80)
    return parts.hostname or "", port


def _first_arg_text(args: tuple[Any, ...]) -> str:
    return str(args[0] or "") if args else ""


def _is_external_url_blocked(host: str, policy: LiveAssetPolicy) -> bool:
    return policy.block_external_network and bool(host) and not _is_loopback_or_wildcard(host)


def _handle_urllib_event(args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    req_url = _first_arg_text(args)
    parsed = _parse_network_url_host_port(req_url) if req_url else None
    if parsed is None:
        return
    host, port = parsed
    if _is_loopback_or_wildcard(host) and port in policy.protected_ports:
        _raise_blocked(
            f"Live-Asset Firewall blocked urllib.Request targeting live protected port {port} ({req_url!r})"
        )
    if _is_external_url_blocked(host, policy):
        _raise_blocked(f"Live-Asset Firewall blocked external urllib.Request egress ({req_url!r})")


def _arg_at(args: tuple[Any, ...], idx: int) -> Any:
    return args[idx] if len(args) > idx else None


def _extract_os_system_tokens(raw_cmd: Any) -> list[str]:
    shell_exec, shell_flag = ("cmd.exe", "/c") if os.name == "nt" else ("sh", "-c")
    return _extract_command_tokens(shell_exec, [shell_exec, shell_flag, _to_cmd_text(raw_cmd)], stop_at_dash_c=False)


def _extract_subprocess_event_tokens(event: str, args: tuple[Any, ...]) -> Optional[list[str]]:
    if event in ("subprocess.Popen", "os.exec"):
        return _extract_command_tokens(_arg_at(args, 0), _arg_at(args, 1), stop_at_dash_c=True)
    if event == "os.spawn":
        return _extract_command_tokens(_arg_at(args, 1), _arg_at(args, 2), stop_at_dash_c=True)
    if event == "os.system" and args:
        return _extract_os_system_tokens(args[0])
    if event == "os.startfile" and args:
        return _extract_command_tokens(args[0], None, stop_at_dash_c=False)
    return None


def _handle_subprocess_event(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    tokens = _extract_subprocess_event_tokens(event, args)
    if tokens is not None:
        _check_command_for_provider_block(event, tokens, policy)


_SINGLE_TARGET_EVENTS = frozenset({"os.remove", "os.unlink", "os.mkdir", "os.rmdir", "os.truncate", "os.chmod"})
_DUAL_TARGET_EVENTS = frozenset({"os.rename", "os.replace", "os.link", "os.symlink"})
_HOST_LOOKUP_EVENTS = frozenset({
    "socket.getaddrinfo",
    "socket.gethostbyname",
    "socket.gethostbyaddr",
    "socket.getnameinfo",
})
_SOCKET_EVENTS = frozenset({"socket.connect", "socket.bind", "socket.sendto"})
_SUBPROCESS_EVENTS = frozenset({"subprocess.Popen", "os.spawn", "os.exec", "os.system", "os.startfile"})


def _check_mutation_event(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if event in _SINGLE_TARGET_EVENTS and args:
        _check_mutation_target(args[0], policy, event)
    elif event in _DUAL_TARGET_EVENTS:
        for target in args[:2]:
            _check_mutation_target(target, policy, event)


def _check_net_or_proc_event(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if event in _SOCKET_EVENTS:
        _handle_socket_event(event, args, policy)
    elif event in _HOST_LOOKUP_EVENTS:
        _handle_host_lookup_event(event, args, policy)
    elif event == "urllib.Request":
        _handle_urllib_event(args, policy)
    elif event in _SUBPROCESS_EVENTS:
        _handle_subprocess_event(event, args, policy)


def _check_event_against_policy(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if event == "open":
        _handle_open_event(args, policy)
    elif event in _SINGLE_TARGET_EVENTS or event in _DUAL_TARGET_EVENTS:
        _check_mutation_event(event, args, policy)
    elif event == "sqlite3.connect":
        _handle_sqlite_event(args, policy)
    else:
        _check_net_or_proc_event(event, args, policy)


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


def _find_existing_ancestor(target: Path, label: str, raw_path: str) -> Path:
    cur = target
    while True:
        try:
            st = os.stat(cur)
        except FileNotFoundError:
            if cur.parent == cur:
                raise UnsafeTestStorageError(
                    f"Refusing inaccessible test storage path {label}={raw_path!r}: "
                    f"no existing ancestor directory found."
                )
            cur = cur.parent
            continue
        except OSError as exc:
            raise UnsafeTestStorageError(
                f"Refusing inaccessible test storage path {label}={raw_path!r}: "
                f"{type(exc).__name__} inspecting {cur!r}."
            ) from exc
        if not stat.S_ISDIR(st.st_mode):
            raise UnsafeTestStorageError(
                f"Refusing inaccessible test storage path {label}={raw_path!r}: "
                f"resolved path {cur!r} is not a directory."
            )
        return cur


def _probe_dir_accessible(directory: Path, label: str, raw_path: str) -> None:
    probe_dir: Optional[str] = None
    try:
        with os.scandir(directory) as entries:
            next(entries, None)
        probe_dir = tempfile.mkdtemp(prefix="kw-preflight-", dir=str(directory))
    except OSError as exc:
        raise UnsafeTestStorageError(
            f"Refusing inaccessible test storage path {label}={raw_path!r}: "
            f"{type(exc).__name__} probing {directory!r}."
        ) from exc
    finally:
        if probe_dir is not None:
            try:
                os.rmdir(probe_dir)
            except OSError as exc:
                raise UnsafeTestStorageError(
                    f"Refusing test storage path {label}={raw_path!r}: "
                    f"probe cleanup failed in {directory!r}: {type(exc).__name__}."
                ) from exc


def _env_accessibility_targets(
    env: Mapping[str, str],
    keys: Sequence[str],
    *,
    is_file_target: bool,
) -> list[tuple[str, str, bool]]:
    out: list[tuple[str, str, bool]] = []
    for key in keys:
        raw = str(env.get(key, "") or "").strip()
        if raw:
            out.append((key, raw, is_file_target))
    return out


def _iter_accessibility_targets(
    env: Mapping[str, str],
    extra_paths: Optional[Mapping[str, Any]],
    *,
    include_process_tempdir: bool,
) -> list[tuple[str, str, bool]]:
    targets = _env_accessibility_targets(env, _ACCESSIBILITY_DIR_ENV_KEYS, is_file_target=False)
    targets.extend(_env_accessibility_targets(env, _ACCESSIBILITY_FILE_ENV_KEYS, is_file_target=True))
    if include_process_tempdir:
        targets.extend((label, raw, False) for label, raw in _tempdir_storage_candidates())
    targets.extend((label, raw, False) for label, raw in _extra_storage_candidates(extra_paths))
    return targets


def _check_storage_accessibility(
    env: Mapping[str, str],
    extra_paths: Optional[Mapping[str, Any]],
    *,
    include_process_tempdir: bool,
) -> None:
    checked: set[str] = set()
    for label, raw_path, is_file_target in _iter_accessibility_targets(
        env, extra_paths, include_process_tempdir=include_process_tempdir
    ):
        target = Path(raw_path).parent if is_file_target else Path(raw_path)
        ancestor = _find_existing_ancestor(target, label, raw_path)
        norm_key = _real_norm_path(ancestor)
        if norm_key in checked:
            continue
        _probe_dir_accessible(ancestor, label, raw_path)
        checked.add(norm_key)


def validate_test_storage_paths(
    policies: Sequence[LiveAssetPolicy] | LiveAssetPolicy,
    *,
    env: Optional[Mapping[str, str]] = None,
    extra_paths: Optional[Mapping[str, Any]] = None,
    verify_accessible: bool = False,
) -> None:
    """Validate resolved temporary and diagnostic destinations before fixture allocation."""
    policy_tuple = (policies,) if isinstance(policies, LiveAssetPolicy) else tuple(policies)
    source_env = os.environ if env is None else env
    candidates = _collect_storage_candidates(source_env, extra_paths)
    for label, raw_path in candidates:
        for policy in policy_tuple:
            _check_single_storage_candidate(label, raw_path, policy)
    if verify_accessible:
        _check_storage_accessibility(source_env, extra_paths, include_process_tempdir=(env is None))


def install_live_asset_firewall(
    repo_root: Path,
    *,
    extra_policies: Sequence[LiveAssetPolicy] = (),
    violation_log_path: Optional[Path] = None,
    is_child_bootstrap: bool = False,
    live_secrets_override: Optional[Path] = None,
    max_log_read_bytes: int = MAX_CHILD_LOG_READ_BYTES,
) -> LiveAssetPolicy:
    """Compute live-asset policy from repo config and enable the process-wide audit firewall."""
    with _STATE.lock:
        was_enabled = _STATE.enabled
        _STATE.enabled = False
        try:
            policy = LiveAssetPolicy.from_repo(repo_root, live_secrets_override=live_secrets_override)
            _STATE.policy = policy
            _STATE.extra_policies = tuple(extra_policies)
            if violation_log_path is not None:
                _initialize_violation_log_locked(
                    violation_log_path,
                    is_child_bootstrap=is_child_bootstrap,
                    max_log_read_bytes=max_log_read_bytes,
                )
            _STATE._is_child_bootstrap = is_child_bootstrap
            if not is_child_bootstrap:
                _STATE.session_total = 0
                _STATE.session_samples.clear()
                _STATE.channel_errors.clear()
                _STATE.channel_error_total = 0
                _STATE.expected_child_acks.clear()
                _STATE.received_child_acks.clear()
                _STATE.current_scope = "session"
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
        _STATE.extra_policies = ()
        _STATE.ro_backup_depth = 0
        _STATE.violation_log_path = None
        _STATE.violation_log_offset = 0
        _STATE.violation_log_initialized = False
        _STATE.max_log_read_bytes = MAX_CHILD_LOG_READ_BYTES
        _STATE.in_isolated_scope = False
        _STATE._is_child_bootstrap = False
        _STATE.expected_child_acks.clear()
        _STATE.received_child_acks.clear()
        _STATE.current_scope = "session"
    _get_expect_violation_filters().clear()


def get_active_firewall_policy() -> Optional[LiveAssetPolicy]:
    """Return the active LiveAssetPolicy when firewall enforcement is enabled, else None."""
    if not _STATE.enabled:
        return None
    return _STATE.policy


def _snapshot_firewall_state_locked() -> tuple[Any, ...]:
    return (
        _STATE.policy,
        _STATE.extra_policies,
        _STATE.enabled,
        _STATE.ro_backup_depth,
        _STATE.in_isolated_scope,
        _STATE.violation_log_path,
        _STATE.violation_log_offset,
        _STATE.violation_log_initialized,
        _STATE.max_log_read_bytes,
        _STATE._is_child_bootstrap,
        _STATE.current_scope,
        list(_STATE.violations),
        _STATE.violation_total,
        list(_STATE.session_samples),
        _STATE.session_total,
        list(_STATE.channel_errors),
        _STATE.channel_error_total,
        set(_STATE.expected_child_acks),
        set(_STATE.received_child_acks),
    )


def _restore_firewall_state_locked(snap: tuple[Any, ...]) -> None:
    (
        _STATE.policy,
        _STATE.extra_policies,
        _STATE.enabled,
        _STATE.ro_backup_depth,
        _STATE.in_isolated_scope,
        _STATE.violation_log_path,
        _STATE.violation_log_offset,
        _STATE.violation_log_initialized,
        _STATE.max_log_read_bytes,
        _STATE._is_child_bootstrap,
        _STATE.current_scope,
        prev_violations,
        _STATE.violation_total,
        prev_session_samples,
        _STATE.session_total,
        prev_channel_errors,
        _STATE.channel_error_total,
        prev_exp_acks,
        prev_rec_acks,
    ) = snap
    _STATE.violations = list(prev_violations)
    _STATE.session_samples = list(prev_session_samples)
    _STATE.channel_errors = list(prev_channel_errors)
    _STATE.expected_child_acks = set(prev_exp_acks)
    _STATE.received_child_acks = set(prev_rec_acks)


def _activate_checked_policy_locked(
    active_policy: LiveAssetPolicy,
    extra_policies: Sequence[LiveAssetPolicy],
    resolved_log: Optional[Path],
    max_log_read_bytes: int = MAX_CHILD_LOG_READ_BYTES,
) -> None:
    _STATE.policy = active_policy
    _STATE.extra_policies = tuple(extra_policies)
    if not _STATE.hook_installed:
        sys.addaudithook(_audit_hook)
        _STATE.hook_installed = True
    _STATE.ro_backup_depth = 0
    _STATE.in_isolated_scope = resolved_log is None
    _initialize_violation_log_locked(
        resolved_log,
        is_child_bootstrap=False,
        max_log_read_bytes=max_log_read_bytes,
    )
    _STATE._is_child_bootstrap = False
    _STATE.current_scope = "checked_lifetime"
    _STATE.violations.clear()
    _STATE.violation_total = 0
    _STATE.session_samples.clear()
    _STATE.session_total = 0
    _STATE.channel_errors.clear()
    _STATE.channel_error_total = 0
    _STATE.expected_child_acks.clear()
    _STATE.received_child_acks.clear()
    _STATE.enabled = True


def _run_checked_teardown(on_teardown: Optional[Callable[[], None]]) -> Optional[BaseException]:
    if on_teardown is None:
        return None
    try:
        on_teardown()
    except BaseException as exc:
        return exc
    return None


def _raise_checked_lifetime_errors(
    summary: ViolationSummary,
    workload_error: Optional[BaseException],
    teardown_error: Optional[BaseException],
) -> None:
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


def _enter_checked_firewall(
    repo_root: Path,
    policy: Optional[LiveAssetPolicy],
    extra_policies: Sequence[LiveAssetPolicy],
    violation_log_path: Optional[Path],
    max_log_read_bytes: int = MAX_CHILD_LOG_READ_BYTES,
) -> tuple[tuple[Any, ...], LiveAssetPolicy]:
    with _STATE.lock:
        prev_snap = _snapshot_firewall_state_locked()
        _STATE.enabled = False
    try:
        active_policy = LiveAssetPolicy.from_repo(repo_root) if policy is None else policy
    except Exception:
        with _STATE.lock:
            _restore_firewall_state_locked(prev_snap)
        raise
    resolved_log = Path(violation_log_path).resolve() if violation_log_path is not None else None
    with _STATE.lock:
        _activate_checked_policy_locked(
            active_policy, extra_policies, resolved_log, max_log_read_bytes=max_log_read_bytes
        )
    return prev_snap, active_policy


@contextmanager
def checked_firewall_lifetime(
    repo_root: Path,
    *,
    policy: Optional[LiveAssetPolicy] = None,
    extra_policies: Sequence[LiveAssetPolicy] = (),
    on_teardown: Optional[Callable[[], None]] = None,
    violation_log_path: Optional[Path] = None,
    max_log_read_bytes: int = MAX_CHILD_LOG_READ_BYTES,
) -> Iterator[LiveAssetPolicy]:
    """Single-owner checked firewall lifetime: runs teardown under enforcement and checks violations before exit."""
    prev_snap, active_policy = _enter_checked_firewall(
        repo_root, policy, extra_policies, violation_log_path, max_log_read_bytes=max_log_read_bytes
    )
    workload_error: Optional[BaseException] = None
    teardown_error: Optional[BaseException] = None
    summary = ViolationSummary(total=0, samples=(), omitted=0)
    try:
        try:
            yield active_policy
        except BaseException as exc:
            workload_error = exc
        teardown_error = _run_checked_teardown(on_teardown)
        summary = consume_firewall_violation_summary(finalize=True)
    finally:
        with _STATE.lock:
            _restore_firewall_state_locked(prev_snap)

    _raise_checked_lifetime_errors(summary, workload_error, teardown_error)


def isolate_logging_env(
    log_dir: Path,
    base_env: Optional[Mapping[str, str]] = None,
) -> tuple[dict[str, str], Path]:
    """Build an isolated subprocess/browser env with SSLKEYLOGFILE cleared and Chrome logs redirected."""
    log_dir.mkdir(parents=True, exist_ok=True)
    chrome_log = (log_dir / "chromium-debug.log").resolve()
    env = dict(os.environ if base_env is None else base_env)
    for key in [k for k in env if k.upper() == "SSLKEYLOGFILE"]:
        env.pop(key, None)
    env["CHROME_LOG_FILE"] = str(chrome_log)
    return env, chrome_log


def _match_single_browser_flag(
    arg_list: list[str],
    idx: int,
    flag: str,
) -> Optional[tuple[Optional[tuple[str, str]], int]]:
    text = arg_list[idx]
    low = text.lower()
    prefix = f"{flag}="
    if low.startswith(prefix):
        val = text[len(prefix) :].strip()
        return ((f"browser_arg[{idx}]:{flag}", val) if val else None), idx + 1
    if low == flag and idx + 1 < len(arg_list):
        val = arg_list[idx + 1].strip()
        return ((f"browser_arg[{idx + 1}]:{flag}", val) if val else None), idx + 2
    return None


def _extract_browser_flag_value(arg_list: list[str], idx: int) -> tuple[Optional[tuple[str, str]], int]:
    for flag in _BROWSER_PATH_FLAGS:
        hit = _match_single_browser_flag(arg_list, idx, flag)
        if hit is not None:
            return hit
    return None, idx + 1


def validate_browser_launch_args(
    args: Sequence[str],
    policies: Sequence[LiveAssetPolicy] | LiveAssetPolicy,
) -> None:
    """Reject browser launch flags directing logs, keys, caches, or profiles into protected locations."""
    policy_tuple = (policies,) if isinstance(policies, LiveAssetPolicy) else tuple(policies)
    extra: dict[str, str] = {}
    arg_list = [str(raw or "") for raw in args]
    idx = 0
    while idx < len(arg_list):
        entry, idx = _extract_browser_flag_value(arg_list, idx)
        if entry is not None:
            extra[entry[0]] = entry[1]
    if extra:
        validate_test_storage_paths(policy_tuple, env={}, extra_paths=extra)


def _strip_browser_log_file_args(existing_args: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    arg_list = [str(a) for a in existing_args]
    idx = 0
    while idx < len(arg_list):
        low = arg_list[idx].lower()
        if low.startswith("--log-file="):
            idx += 1
            continue
        if low == "--log-file":
            idx += 2
            continue
        cleaned.append(arg_list[idx])
        idx += 1
    return cleaned


def prepare_isolated_browser_launch(
    log_dir: Path,
    cwd_dir: Path,
    *,
    policies: Sequence[LiveAssetPolicy] | LiveAssetPolicy,
    existing_args: Sequence[str] = (),
    base_env: Optional[Mapping[str, str]] = None,
) -> tuple[list[str], dict[str, str], Path, Path]:
    """Validate inherited env/flags and return isolated launch args, env, chrome_log, and cwd_dir."""
    policy_tuple = (policies,) if isinstance(policies, LiveAssetPolicy) else tuple(policies)
    source_env = os.environ if base_env is None else base_env
    validate_test_storage_paths(
        policy_tuple,
        env=source_env,
        extra_paths={"browser_log_dir": str(log_dir), "browser_cwd": str(cwd_dir)},
    )
    validate_browser_launch_args(existing_args, policy_tuple)
    iso_env, chrome_log = isolate_logging_env(log_dir, source_env)
    cwd_resolved = Path(cwd_dir).resolve()
    cwd_resolved.mkdir(parents=True, exist_ok=True)
    cleaned_args = _strip_browser_log_file_args(existing_args)
    cleaned_args.append(f"--log-file={chrome_log}")
    return cleaned_args, iso_env, chrome_log, cwd_resolved


def _apply_env_updates(env_updates: Mapping[str, Optional[str]]) -> None:
    for key, value in env_updates.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


@contextmanager
def scoped_env_and_cwd(
    env_updates: Mapping[str, Optional[str]],
    *,
    cwd: Optional[Path] = None,
) -> Iterator[None]:
    """Temporarily apply env updates (None removes key) and optional cwd, restoring both on exit."""
    prev_env: dict[str, Optional[str]] = {key: os.environ.get(key) for key in env_updates}
    prev_cwd = os.getcwd() if cwd is not None else None
    try:
        _apply_env_updates(env_updates)
        if cwd is not None:
            Path(cwd).mkdir(parents=True, exist_ok=True)
            os.chdir(str(cwd))
        yield
    finally:
        if prev_cwd is not None:
            os.chdir(prev_cwd)
        _apply_env_updates(prev_env)


def prepare_child_firewall_bootstrap(bootstrap_dir: Path, repo_root: Path, violation_log: Path) -> Path:
    """Write a sitecustomize.py bootstrap enabling offline firewall enforcement in child Python workers."""
    bootstrap_dir.mkdir(parents=True, exist_ok=True)
    violation_log.parent.mkdir(parents=True, exist_ok=True)
    if not violation_log.exists():
        violation_log.write_text("", encoding="utf-8")
    resolved_boot = bootstrap_dir.resolve()
    resolved_repo = repo_root.resolve()
    code = f"""import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys

_SELF_DIR = os.path.normcase(os.path.realpath({str(resolved_boot)!r}))
_OTHER_PATHS = [p for p in sys.path if os.path.normcase(os.path.realpath(p or ".")) != _SELF_DIR]
_spec = importlib.machinery.PathFinder.find_spec("sitecustomize", _OTHER_PATHS)
if _spec is not None and _spec.loader is not None:
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)

if (
    os.environ.get({OFFLINE_FIREWALL_ACTIVE_ENV!r}) == "1"
    and os.environ.get("KARDENWORT_ALLOW_LIVE_E6", "").strip() != "1"
):
    _root = Path(os.environ.get({OFFLINE_FIREWALL_ROOT_ENV!r}) or {str(resolved_repo)!r})
    _log_raw = os.environ.get({OFFLINE_FIREWALL_LOG_ENV!r}) or ""
    _sec_raw = os.environ.get({OFFLINE_FIREWALL_SECRETS_ENV!r}) or ""
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))
    from tests.live_asset_firewall import (
        collect_active_policies,
        emit_child_firewall_ack,
        install_live_asset_firewall,
    )
    _child_extras = collect_active_policies(_root)[1:]
    install_live_asset_firewall(
        _root,
        extra_policies=_child_extras,
        violation_log_path=Path(_log_raw) if _log_raw else None,
        is_child_bootstrap=True,
        live_secrets_override=Path(_sec_raw) if _sec_raw else None,
    )
    _child_tok = os.environ.get({OFFLINE_FIREWALL_CHILD_TOKEN_ENV!r}, "").strip()
    if _child_tok and _log_raw:
        import atexit
        atexit.register(emit_child_firewall_ack, Path(_log_raw), _child_tok)
"""
    (resolved_boot / "sitecustomize.py").write_text(code, encoding="utf-8")
    return resolved_boot


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)


def _reparse_target_digest(path: Path) -> str:
    return hashlib.sha256(_real_norm_path(path).encode("utf-8")).hexdigest().upper()


def _is_file_read_stable(total: int, st_before: os.stat_result, st_after: os.stat_result) -> bool:
    return (
        total == st_before.st_size
        and total == st_after.st_size
        and st_before.st_mtime_ns == st_after.st_mtime_ns
    )


def _stream_file_sha256(
    path: Path,
    st_before: os.stat_result,
    *,
    _on_first_chunk: Optional[Callable[[], None]] = None,
) -> tuple[str, int, str]:
    digest = hashlib.sha256()
    total = 0
    hook = _on_first_chunk
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
            total += len(chunk)
            if hook is not None:
                hook()
                hook = None
    if not _is_file_read_stable(total, st_before, os.lstat(path)):
        return "unstable", total, ""
    return "present", total, digest.hexdigest().upper()


def _hash_non_secret_file(
    path: Path,
    asset_class: str,
    *,
    role: str = "optional",
    _on_first_chunk: Optional[Callable[[], None]] = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {"class": asset_class, "role": role}
    try:
        st_before = os.lstat(path)
    except FileNotFoundError:
        record["status"] = "missing"
        return record
    except OSError as exc:
        record.update(status="unreadable", error=type(exc).__name__)
        return record
    if _is_reparse_or_symlink(st_before):
        record.update(status="reparse_point", target_digest=_reparse_target_digest(path))
        return record
    if not stat.S_ISREG(st_before.st_mode):
        record["status"] = "non_file"
        return record
    try:
        status, total, hex_digest = _stream_file_sha256(
            path, st_before, _on_first_chunk=_on_first_chunk
        )
    except OSError as exc:
        record.update(status="unreadable", error=type(exc).__name__)
        return record
    if status == "unstable":
        record.update(status="unstable", size=total)
        return record
    record.update(status="present", size=total, sha256=hex_digest)
    return record


def _append_bounded(samples: list[str], item: str, limit: int = MAX_ASSET_DIFF_SAMPLES) -> None:
    if len(samples) < limit:
        samples.append(item)


def _scan_dir_entry(
    ent: os.DirEntry[str],
    root: Path,
    stack: list[Path],
    entries: dict[str, dict[str, Any]],
    issues: dict[str, Any],
) -> None:
    ent_path = Path(ent.path)
    rel = ent_path.relative_to(root).as_posix()
    try:
        st = os.lstat(ent.path)
    except OSError as exc:
        issues["unreadable_count"] += 1
        _append_bounded(issues["unreadable_samples"], f"{rel}:{type(exc).__name__}")
        return
    if _is_reparse_or_symlink(st):
        entries[rel] = {"type": "reparse_point", "target_digest": _reparse_target_digest(ent_path)}
        return
    if stat.S_ISDIR(st.st_mode):
        entries[rel] = {"type": "dir"}
        stack.append(ent_path)
        return
    if not stat.S_ISREG(st.st_mode):
        entries[rel] = {"type": "other"}
        return
    try:
        status, total, hex_digest = _stream_file_sha256(ent_path, st)
    except OSError as exc:
        issues["unreadable_count"] += 1
        _append_bounded(issues["unreadable_samples"], f"{rel}:{type(exc).__name__}")
        return
    if status == "unstable":
        issues["unstable_count"] += 1
        _append_bounded(issues["unstable_samples"], rel)
        return
    entries[rel] = {"type": "file", "size": total, "sha256": hex_digest}


def _check_dir_root_stat(path: Path, asset_class: str, role: str) -> Optional[dict[str, Any]]:
    record: dict[str, Any] = {"class": asset_class, "role": role}
    try:
        root_st = os.lstat(path)
    except FileNotFoundError:
        record["status"] = "missing"
        return record
    except OSError as exc:
        record.update(status="unreadable", complete=False, error=type(exc).__name__)
        return record
    if _is_reparse_or_symlink(root_st):
        record.update(status="reparse_point", complete=True, target_digest=_reparse_target_digest(path))
        return record
    if not stat.S_ISDIR(root_st.st_mode):
        record.update(status="not_dir", complete=False)
        return record
    return None


def _walk_dir_contents(path: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    issues: dict[str, Any] = {
        "unreadable_count": 0,
        "unreadable_samples": [],
        "unstable_count": 0,
        "unstable_samples": [],
    }
    stack: list[Path] = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                dir_items = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            rel_dir = "." if cur == path else cur.relative_to(path).as_posix()
            issues["unreadable_count"] += 1
            _append_bounded(issues["unreadable_samples"], f"{rel_dir}:{type(exc).__name__}")
            continue
        for ent in dir_items:
            _scan_dir_entry(ent, path, stack, entries, issues)
    return entries, issues


def _compute_entries_digest(entries: Mapping[str, Any]) -> str:
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest().upper()


def _resolve_tree_status(issues: Mapping[str, Any]) -> str:
    if issues["unstable_count"] > 0:
        return "unstable"
    if issues["unreadable_count"] > 0:
        return "incomplete"
    return "present"


def _snapshot_live_dir(
    path: Path,
    asset_class: str,
    *,
    role: str = "optional",
) -> dict[str, Any]:
    early = _check_dir_root_stat(path, asset_class, role)
    if early is not None:
        return early
    entries, issues = _walk_dir_contents(path)
    status = _resolve_tree_status(issues)
    return {
        "class": asset_class,
        "role": role,
        "status": status,
        "complete": status == "present",
        "count": len(entries),
        "digest": _compute_entries_digest(entries),
        "entries": entries,
        "unreadable_count": issues["unreadable_count"],
        "unreadable_samples": issues["unreadable_samples"],
        "unstable_count": issues["unstable_count"],
        "unstable_samples": issues["unstable_samples"],
    }


def _merge_item_status(current: str, item_status: Any) -> str:
    if item_status in _UNHEALTHY_ASSET_STATUSES:
        return str(item_status)
    if current == "missing" and item_status != "missing":
        return "present"
    return current


def _list_db_log_matches(results_dir: Path) -> tuple[list[Path], Optional[dict[str, Any]]]:
    early = _check_dir_root_stat(results_dir, "db_log", "optional")
    if early is not None:
        return [], early
    try:
        with os.scandir(results_dir) as it:
            matches = sorted(
                (Path(e.path) for e in it if e.name.lower().startswith("db.log")),
                key=lambda p: p.name,
            )
    except OSError as exc:
        err_rec = {
            "class": "db_log",
            "role": "optional",
            "status": "unreadable",
            "complete": False,
            "error": type(exc).__name__,
        }
        return [], err_rec
    return matches, None


def _snapshot_db_log_family(results_dir: Path) -> dict[str, Any]:
    matches, early = _list_db_log_matches(results_dir)
    if early is not None:
        return early
    if not matches:
        return {"class": "db_log", "role": "optional", "status": "missing"}
    entries: dict[str, dict[str, Any]] = {}
    status = "present"
    for item in matches:
        rec = _hash_non_secret_file(item, "db_log", role="optional")
        entries[item.name] = rec
        status = _merge_item_status(status, rec.get("status"))
    return {
        "class": "db_log",
        "role": "optional",
        "status": status,
        "complete": status == "present",
        "count": len(entries),
        "digest": _compute_entries_digest(entries),
        "entries": entries,
    }


def _is_db_backup_sibling(name: str, live_db_name: str) -> bool:
    low = name.lower()
    if low == live_db_name.lower() or low in (f"{live_db_name.lower()}-wal", f"{live_db_name.lower()}-shm"):
        return False
    return low.endswith((".bak", ".backup")) or ".before-" in low


def _collect_backup_dir_entries(
    backup_dir: Path,
    entries: dict[str, dict[str, Any]],
    issues: dict[str, Any],
) -> str:
    dir_snap = _snapshot_live_dir(backup_dir, "db_backup", role="optional")
    if dir_snap.get("status") == "missing":
        return "missing"
    issues["unreadable_count"] += int(dir_snap.get("unreadable_count", 0))
    issues["unreadable_samples"].extend(dir_snap.get("unreadable_samples") or [])
    issues["unstable_count"] += int(dir_snap.get("unstable_count", 0))
    issues["unstable_samples"].extend(dir_snap.get("unstable_samples") or [])
    for rel, val in (dir_snap.get("entries") or {}).items():
        entries[f"backup/{rel}"] = val
    return str(dir_snap.get("status", "present"))


def _collect_backup_sibling_entries(
    live_db: Path,
    entries: dict[str, dict[str, Any]],
    issues: dict[str, Any],
    status: str,
) -> str:
    if not live_db.parent.is_dir():
        return status
    try:
        with os.scandir(live_db.parent) as it:
            siblings = sorted(
                (Path(e.path) for e in it if _is_db_backup_sibling(e.name, live_db.name)),
                key=lambda p: p.name,
            )
    except OSError as exc:
        issues["unreadable_count"] += 1
        _append_bounded(issues["unreadable_samples"], f"db_dir:{type(exc).__name__}")
        return "incomplete"
    for sib in siblings:
        rec = _hash_non_secret_file(sib, "db_backup", role="optional")
        entries[sib.name] = rec
        status = _merge_item_status(status, rec.get("status"))
    return status


def _snapshot_db_backups(live_db: Path) -> dict[str, Any]:
    entries: dict[str, dict[str, Any]] = {}
    issues: dict[str, Any] = {
        "unreadable_count": 0,
        "unreadable_samples": [],
        "unstable_count": 0,
        "unstable_samples": [],
    }
    status = _collect_backup_dir_entries(live_db.parent / "backup", entries, issues)
    status = _collect_backup_sibling_entries(live_db, entries, issues, status)
    if not entries and status == "missing":
        return {"class": "db_backup", "role": "optional", "status": "missing"}
    return {
        "class": "db_backup",
        "role": "optional",
        "status": status,
        "complete": status == "present",
        "count": len(entries),
        "digest": _compute_entries_digest(entries),
        "entries": entries,
        "unreadable_count": issues["unreadable_count"],
        "unreadable_samples": issues["unreadable_samples"][:MAX_ASSET_DIFF_SAMPLES],
        "unstable_count": issues["unstable_count"],
        "unstable_samples": issues["unstable_samples"][:MAX_ASSET_DIFF_SAMPLES],
    }


def _snapshot_donor_assets(root: Path, cfg: configparser.ConfigParser) -> dict[str, Any]:
    entries: dict[str, dict[str, Any]] = {}
    status = "missing"
    for section, option in _DONOR_CONFIG_OPTIONS:
        raw = cfg.get(section, option, fallback="").strip()
        if not raw:
            continue
        rec = _hash_non_secret_file(_resolve_repo_path(root, raw, raw), "donor", role="optional")
        entries[f"{section}.{option}"] = rec
        status = _merge_item_status(status, rec.get("status"))
    if not entries:
        return {"class": "donor", "role": "optional", "status": "missing"}
    final_status = "present" if status == "missing" else status
    return {
        "class": "donor",
        "role": "optional",
        "status": final_status,
        "complete": final_status not in _UNHEALTHY_ASSET_STATUSES,
        "count": len(entries),
        "digest": _compute_entries_digest(entries),
        "entries": entries,
    }


def snapshot_protected_assets(
    repo_root: Path,
    *,
    include_results_tree: bool = True,
) -> dict[str, dict[str, Any]]:
    """Capture bounded content inventories of non-secret protected assets without touching secrets."""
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
    snapshot: dict[str, dict[str, Any]] = {
        "config.ini": _hash_non_secret_file(root / "config.ini", "config", role="mandatory"),
        "anki-mapping.ini": _hash_non_secret_file(mapping_path, "mapping", role="mandatory"),
        "debug.log": _hash_non_secret_file(root / "debug.log", "log", role="optional"),
        "db_main": _hash_non_secret_file(live_db, "db_main", role="mandatory"),
        "db_wal": _hash_non_secret_file(Path(str(live_db) + "-wal"), "db_sidecar", role="optional"),
        "db_shm": _hash_non_secret_file(Path(str(live_db) + "-shm"), "db_sidecar", role="optional"),
        "db_backups": _snapshot_db_backups(live_db),
        "db_log": _snapshot_db_log_family(results_dir),
        "donor_assets": _snapshot_donor_assets(root, cfg),
        "favorites_dir": _snapshot_live_dir(favorites_dir, "live_dir", role="optional"),
        "credential_boundary": {
            "class": "credential_boundary",
            "role": "policy",
            "status": "excluded_from_test_access",
        },
    }
    if include_results_tree:
        snapshot["results_dir"] = _snapshot_live_dir(results_dir, "live_dir", role="optional")
    return snapshot


def _summarize_entry_diff(
    before_entries: Mapping[str, Any],
    after_entries: Mapping[str, Any],
) -> dict[str, Any]:
    before_keys = set(before_entries)
    after_keys = set(after_entries)
    added = sorted(after_keys - before_keys)
    removed = sorted(before_keys - after_keys)
    modified = sorted(k for k in (before_keys & after_keys) if before_entries[k] != after_entries[k])
    return {
        "added_count": len(added),
        "added_samples": added[:MAX_ASSET_DIFF_SAMPLES],
        "removed_count": len(removed),
        "removed_samples": removed[:MAX_ASSET_DIFF_SAMPLES],
        "modified_count": len(modified),
        "modified_samples": modified[:MAX_ASSET_DIFF_SAMPLES],
    }


def _strip_record_for_delta(rec: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in rec.items() if k not in ("path", "entries")}


def _is_asset_record_faulty(key: str, rec: Mapping[str, Any]) -> bool:
    status = rec.get("status")
    if status in _UNHEALTHY_ASSET_STATUSES:
        return True
    return key in _MANDATORY_PRESENT_KEYS and status == "missing"


def _has_asset_delta(key: str, b_val: Mapping[str, Any], a_val: Mapping[str, Any]) -> bool:
    return b_val != a_val or _is_asset_record_faulty(key, b_val) or _is_asset_record_faulty(key, a_val)


def _attach_entry_diff(delta: dict[str, Any], b_val: Mapping[str, Any], a_val: Mapping[str, Any]) -> None:
    b_entries = b_val.get("entries")
    a_entries = a_val.get("entries")
    if isinstance(b_entries, Mapping) or isinstance(a_entries, Mapping):
        delta["entry_diff"] = _summarize_entry_diff(
            b_entries if isinstance(b_entries, Mapping) else {},
            a_entries if isinstance(a_entries, Mapping) else {},
        )


def _build_asset_key_delta(
    key: str,
    b_val: Mapping[str, Any],
    a_val: Mapping[str, Any],
) -> Optional[dict[str, Any]]:
    if not _has_asset_delta(key, b_val, a_val):
        return None
    delta: dict[str, Any] = {
        "key": key,
        "class": a_val.get("class") or b_val.get("class") or "unknown",
        "before": _strip_record_for_delta(b_val),
        "after": _strip_record_for_delta(a_val),
    }
    _attach_entry_diff(delta, b_val, a_val)
    return delta


def diff_protected_assets(
    before: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
    *,
    required_keys: frozenset[str] = _REQUIRED_PROTECTED_ASSET_KEYS,
) -> list[dict[str, Any]]:
    """Return bounded structured deltas for changed, incomplete, unstable, or missing protected assets."""
    if not before or not after:
        return [
            {
                "key": "__inventory__",
                "class": "inventory",
                "reason": "empty_inventory",
                "before_count": len(before),
                "after_count": len(after),
            }
        ]
    deltas: list[dict[str, Any]] = []
    missing_req = sorted((set(required_keys) - set(before)) | (set(required_keys) - set(after)))
    if missing_req:
        deltas.append(
            {
                "key": "__inventory__",
                "class": "inventory",
                "reason": "missing_required_classes",
                "missing": missing_req[:MAX_ASSET_DIFF_SAMPLES],
            }
        )
    for key in sorted(set(before) | set(after)):
        item = _build_asset_key_delta(key, before.get(key, {}), after.get(key, {}))
        if item is not None:
            deltas.append(item)
    return deltas


def _opaque_entry_token(rel_name: str) -> str:
    digest = hashlib.sha256(str(rel_name).encode("utf-8", errors="replace")).hexdigest()[:10]
    return f"entry#{digest}"


def _format_entry_diff_parts(ed: Mapping[str, Any]) -> list[str]:
    added = int(ed.get("added_count", 0))
    removed = int(ed.get("removed_count", 0))
    modified = int(ed.get("modified_count", 0))
    parts = [f"added={added},removed={removed},modified={modified}"]
    samples = (
        list(ed.get("added_samples") or [])
        + list(ed.get("removed_samples") or [])
        + list(ed.get("modified_samples") or [])
    )
    if samples:
        shown = [_opaque_entry_token(item) for item in samples[:5]]
        omitted = max(0, (added + removed + modified) - len(shown))
        suffix = f" (+{omitted} omitted)" if omitted > 0 else ""
        parts.append(f"entries={shown}{suffix}")
    return parts


def _format_single_asset_delta(delta: Mapping[str, Any]) -> str:
    key = delta.get("key", "unknown")
    cls = delta.get("class", "unknown")
    if "reason" in delta:
        detail = delta.get("missing") or f"before={delta.get('before_count')},after={delta.get('after_count')}"
        return f"  - [{cls}] {key}: {delta['reason']} ({detail})"
    before_rec = delta.get("before") or {}
    after_rec = delta.get("after") or {}
    parts = [f"status {before_rec.get('status', 'absent')}->{after_rec.get('status', 'absent')}"]
    unreadable = max(int(before_rec.get("unreadable_count", 0)), int(after_rec.get("unreadable_count", 0)))
    if unreadable > 0:
        parts.append(f"unreadable={unreadable}")
    ed = delta.get("entry_diff")
    if isinstance(ed, Mapping):
        parts.extend(_format_entry_diff_parts(ed))
    return f"  - [{cls}] {key}: {'; '.join(parts)}"


def format_protected_asset_deltas(
    deltas: Sequence[Mapping[str, Any]],
    *,
    max_samples: int = MAX_ASSET_DIFF_SAMPLES,
) -> str:
    """Render bounded, host-path-redacted diagnostics for protected-asset inventory deltas."""
    if not deltas:
        return "0 protected-asset deltas"
    shown = list(deltas[:max_samples])
    lines = [f"Protected-asset inventory delta(s) detected (total={len(deltas)}):"]
    lines.extend(_format_single_asset_delta(d) for d in shown)
    if len(deltas) > len(shown):
        lines.append(f"  - ... ({len(deltas) - len(shown)} more omitted)")
    return "\n".join(lines)


@contextmanager
def temporary_firewall_policy(policy: LiveAssetPolicy) -> Iterator[LiveAssetPolicy]:
    """Temporarily activate an isolated LiveAssetPolicy (e.g. tmp_path fake repo) and restore prior state."""
    with _STATE.lock:
        prev_policy = _STATE.policy
        prev_extras = _STATE.extra_policies
        prev_enabled = _STATE.enabled
        prev_depth = _STATE.ro_backup_depth
        prev_isolated = _STATE.in_isolated_scope
        if not _STATE.hook_installed:
            sys.addaudithook(_audit_hook)
            _STATE.hook_installed = True
        _STATE.policy = policy
        _STATE.extra_policies = ()
        _STATE.enabled = True
        _STATE.ro_backup_depth = 0
        _STATE.in_isolated_scope = True
    try:
        yield policy
    finally:
        with _STATE.lock:
            _STATE.policy = prev_policy
            _STATE.extra_policies = prev_extras
            _STATE.enabled = prev_enabled
            _STATE.ro_backup_depth = prev_depth
            _STATE.in_isolated_scope = prev_isolated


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
def expect_firewall_violation(match: Optional[str] = None) -> Iterator[None]:
    """Suppress matching out-of-band violation recording strictly on the current thread during negative probes."""
    filters = _get_expect_violation_filters()
    token = None if match is None else str(match).lower()
    filters.append(token)
    try:
        yield
    finally:
        filters.pop()
