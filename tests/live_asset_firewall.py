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
import sys
import tempfile
import threading
from typing import Any, Callable, Iterator, Mapping, NoReturn, Optional, Sequence
import urllib.parse

from kardenwort_isolation import derive_protected_ports
from kardenwort_secrets import resolve_secrets_path


MAX_VIOLATION_SAMPLES = 25
STANDIN_PROTECTED_ROOT_ENV = "KARDENWORT_PROTECTED_STANDIN_ROOT"
OFFLINE_FIREWALL_ACTIVE_ENV = "KARDENWORT_OFFLINE_FIREWALL_ACTIVE"
OFFLINE_FIREWALL_ROOT_ENV = "KARDENWORT_OFFLINE_FIREWALL_ROOT"
OFFLINE_FIREWALL_LOG_ENV = "KARDENWORT_OFFLINE_FIREWALL_LOG"
OFFLINE_FIREWALL_SECRETS_ENV = "KARDENWORT_OFFLINE_FIREWALL_SECRETS"
_STORAGE_ENV_KEYS = ("TEMP", "TMP", "TMPDIR", "CHROME_LOG_FILE", "SSLKEYLOGFILE")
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


def _resolve_provider_containment(
    root: Path,
    live_cfg: configparser.ConfigParser,
) -> tuple[frozenset[str], tuple[str, ...], frozenset[str]]:
    """Derive blocked external provider script/binary paths, roots, and kardenwort_python paths."""
    real_root = _real_norm_path(root)
    root_prefix = _real_dir_prefix(root)
    real_temp = _real_norm_path(tempfile.gettempdir())
    real_sys_exe = _real_norm_path(sys.executable)
    sys_exe_dir = _real_norm_path(Path(sys.executable).parent)
    blocked_paths: set[str] = set()
    kardenwort_py_paths: set[str] = set()
    candidate_roots: list[Path] = []

    def _add_path(raw: str) -> Optional[Path]:
        if not raw or not raw.strip():
            return None
        resolved = _resolve_repo_path(root, raw, "")
        for cand in _candidate_norms(resolved):
            if not _is_under_dir(cand, root_prefix):
                blocked_paths.add(cand)
        return resolved

    for key in _PROVIDER_SCRIPT_KEYS:
        target = _add_path(live_cfg.get("environment", key, fallback=""))
        if target is not None:
            candidate_roots.append(target.parent)

    ws_raw = live_cfg.get("environment", "kardenwort_workspace", fallback="")
    if ws_raw and ws_raw.strip():
        ws_path = _resolve_repo_path(root, ws_raw, "")
        for entry_name in ("kardenwort_runner.py", "kardenwort.py"):
            entry_path = ws_path / "src" / "kardenwort" / "core" / entry_name
            for cand in _candidate_norms(entry_path):
                if not _is_under_dir(cand, root_prefix):
                    blocked_paths.add(cand)

    for key in _PROVIDER_PYTHON_KEYS:
        raw_py = live_cfg.get("environment", key, fallback="")
        if not raw_py or not raw_py.strip():
            continue
        py_path = _resolve_repo_path(root, raw_py, "")
        py_real = _real_norm_path(py_path)
        if py_real != real_sys_exe and not _is_under_dir(py_real, root_prefix):
            cands = _candidate_norms(py_path)
            blocked_paths.update(cands)
            if key == "kardenwort_python":
                kardenwort_py_paths.update(cands)

    safe_roots: list[str] = []
    for cand_dir in candidate_roots:
        if len(cand_dir.parts) <= 2:
            continue
        norm_dir = _real_norm_path(cand_dir)
        prefix = _real_dir_prefix(cand_dir)
        if norm_dir == real_root or _is_under_dir(real_root, prefix) or _is_under_dir(norm_dir, root_prefix):
            continue
        if norm_dir == real_temp or _is_under_dir(real_temp, prefix):
            continue
        if norm_dir == sys_exe_dir or _is_under_dir(sys_exe_dir, prefix):
            continue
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
        self.violations: list[str] = []
        self.violation_total: int = 0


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


def _drain_child_violation_log_locked() -> None:
    log_path = _STATE.violation_log_path
    if log_path is None or not log_path.is_file():
        return
    prev_hook = getattr(_THREAD_LOCAL, "in_audit_hook", False)
    _THREAD_LOCAL.in_audit_hook = True
    try:
        with log_path.open("rb") as handle:
            handle.seek(_STATE.violation_log_offset)
            chunk = handle.read()
            _STATE.violation_log_offset = handle.tell()
    except OSError:
        return
    finally:
        _THREAD_LOCAL.in_audit_hook = prev_hook
    if not chunk:
        return
    for raw_line in chunk.decode("utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
            msg = str(payload.get("message") or line)
            pid = payload.get("pid")
            formatted = f"[child pid={pid}] {msg}" if pid is not None else msg
        except ValueError:
            formatted = f"[child] {line}"
        _STATE.violation_total += 1
        if len(_STATE.violations) < MAX_VIOLATION_SAMPLES:
            _STATE.violations.append(formatted)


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
    if _is_violation_expected_on_thread(message):
        return
    log_to_write: Optional[Path] = None
    with _STATE.lock:
        if _STATE.violation_log_path is not None and not _STATE.in_isolated_scope:
            if os.environ.get(OFFLINE_FIREWALL_ACTIVE_ENV) == "1" and os.environ.get(OFFLINE_FIREWALL_LOG_ENV):
                log_to_write = _STATE.violation_log_path
        _STATE.violation_total += 1
        if len(_STATE.violations) < MAX_VIOLATION_SAMPLES:
            _STATE.violations.append(message)
    if log_to_write is not None and os.environ.get(OFFLINE_FIREWALL_ROOT_ENV):
        # Only cross-process child bootstrap logs directly to parent JSONL; parent tracks in-memory.
        if getattr(_STATE, "_is_child_bootstrap", False):
            _append_violation_log(log_to_write, message)


def consume_firewall_violation_summary() -> ViolationSummary:
    """Return bounded samples and exact count of recorded violations, then reset state."""
    with _STATE.lock:
        _drain_child_violation_log_locked()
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
        _raise_blocked(f"Live-Asset Firewall blocked {event} inside protected live directory: {raw_path}")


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
    if isinstance(host, bytes):
        host = host.decode("ascii", errors="ignore")
    if not isinstance(host, str):
        return False
    norm = host.strip().lower().strip("[]")
    if norm in _LOOPBACK_OR_WILDCARD_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(norm)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(addr.is_loopback or addr.is_unspecified or (mapped is not None and mapped.is_loopback))


def _to_cmd_text(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    if isinstance(raw, (str, os.PathLike)):
        return os.fsdecode(os.fspath(raw))
    return str(raw)


def _cmd_basename(tok: str) -> str:
    return os.path.basename(tok.strip().replace("/", os.sep)).lower()


def _is_same_executable_token(exec_tok: str, arg0_tok: str) -> bool:
    if exec_tok == arg0_tok:
        return True
    b1 = _cmd_basename(exec_tok)
    b2 = _cmd_basename(arg0_tok)
    s1 = b1[:-4] if b1.endswith(".exe") else b1
    s2 = b2[:-4] if b2.endswith(".exe") else b2
    if s1 != s2:
        return False
    if os.sep in arg0_tok or "/" in arg0_tok:
        try:
            return _norm_path(exec_tok) == _norm_path(arg0_tok)
        except (OSError, ValueError):
            return False
    return True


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


def _cmd_seg_is_powershell(seg: list[str]) -> bool:
    if not seg:
        return False
    head = seg[0].lstrip("@;,=()")
    if _cmd_basename(head) in _POWERSHELL_BINARIES:
        return True
    glued = _split_glued_shell_switch([head])
    return len(glued) == 2 and _cmd_basename(glued[0]) in _POWERSHELL_BINARIES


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
    if "://" in part or " -" in part or " /" in part:
        return False
    stripped = part.strip()
    if len(stripped) >= 3 and stripped[0].isalpha() and stripped[1] == ":" and stripped[2] in ("\\", "/"):
        return True
    return stripped.startswith("\\\\")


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
    op_tokens = _CMD_OP_TOKENS if is_cmd else _SHELL_OP_TOKENS
    op_chars = _CMD_OP_CHARS if is_cmd else _POSIX_OP_CHARS
    segments: list[list[str]] = []
    cur: list[str] = []
    for part in parts:
        if part in op_tokens:
            if cur:
                segments.append(cur)
                cur = []
            continue
        has_op = any(ch in op_chars for ch in part)
        has_quote = '"' in part or "'" in part
        has_cmd_meta = is_cmd and any(ch in part for ch in ("^", "@", ",", "=", ";", "(", ")"))
        has_shell_meta = (
            has_op
            or has_quote
            or has_cmd_meta
            or (" " in part and not _looks_like_single_spaced_path(part))
        )
        if has_shell_meta:
            sub_segs = _split_shell_segments_aware(part, is_cmd=is_cmd, is_powershell=False)
            if sub_segs:
                cur.extend(sub_segs[0])
                for extra_seg in sub_segs[1:]:
                    if cur:
                        segments.append(cur)
                    cur = list(extra_seg)
        else:
            cur.append(part)
    if cur:
        segments.append(cur)
    return segments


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


def _expand_posix_segment(seg: list[str], *, depth: int, ps_context: bool) -> list[list[str]]:
    for idx, tok in enumerate(seg[1:], start=1):
        stripped = tok.strip()
        if stripped.startswith("-") and not stripped.startswith("--") and "c" in stripped[1:]:
            c_pos = stripped.find("c", 1)
            attached = stripped[c_pos + 1 :]
            tail = seg[idx + 1 :]
            body_parts = [attached] if attached else (tail[:1] if tail else [])
            extra_args = tail if attached else tail[1:]
            sub_segs = _parse_shell_body_parts(body_parts, is_cmd=False, is_powershell=False)
            expanded: list[list[str]] = [seg[: idx + 1]]
            if extra_args:
                expanded.append(extra_args)
            for sub in sub_segs:
                expanded.extend(_expand_segment_recursive(sub, depth=depth + 1, ps_context=ps_context, strip_at=False))
            return expanded
    return [[_PS_SEG_MARKER, *seg]] if ps_context else [seg]


def _expand_ps_segment(seg: list[str], *, depth: int) -> list[list[str]]:
    expect_val = False
    for idx, tok in enumerate(seg[1:], start=1):
        if expect_val:
            expect_val = False
            continue
        stripped = tok.strip()
        low = stripped.lower()
        if low.startswith(("-", "/")) and len(low) > 1:
            flag_name, has_colon, attached_val = low[1:].partition(":")
            if _is_ps_encoded_flag_name(flag_name):
                return [[_PS_ENCODED_SENTINEL]]
            if flag_name in ("file", "f"):
                return [seg]
            if _is_ps_command_flag_name(flag_name):
                raw_attached = stripped[1:].partition(":")[2] if has_colon else ""
                body_parts = ([raw_attached] if raw_attached else []) + seg[idx + 1 :]
                sub_segs = _parse_shell_body_parts(body_parts, is_cmd=False, is_powershell=True)
                expanded: list[list[str]] = [seg[: idx + 1]]
                for sub in sub_segs:
                    expanded.extend(_expand_segment_recursive(sub, depth=depth + 1, ps_context=True, strip_at=False))
                return expanded
            if not has_colon and _is_ps_value_option_name(flag_name):
                expect_val = True
            continue
        sub_segs = _parse_shell_body_parts(seg[idx:], is_cmd=False, is_powershell=True)
        expanded = [seg[:idx]]
        for sub in sub_segs:
            expanded.extend(_expand_segment_recursive(sub, depth=depth + 1, ps_context=True, strip_at=False))
        return expanded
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


def _expand_segment_recursive(
    seg: list[str],
    *,
    depth: int,
    ps_context: bool,
    strip_at: bool,
) -> list[list[str]]:
    if not seg:
        return []
    work = _strip_cmd_leading_prefixes(seg) if strip_at else list(seg)
    if not work:
        return []
    first_base = _cmd_basename(work[0])
    if first_base not in _SHELL_BINARIES:
        return [[_PS_SEG_MARKER, *work]] if ps_context else [work]
    if depth >= _MAX_SHELL_EXPAND_DEPTH:
        return [[_DEPTH_EXCEEDED_SENTINEL]]
    if first_base in _CMD_BINARIES:
        return _expand_cmd_segment(work, depth=depth, ps_context=ps_context)
    if first_base in _POWERSHELL_BINARIES:
        return _expand_ps_segment(work, depth=depth)
    return _expand_posix_segment(work, depth=depth, ps_context=ps_context)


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
        if tok in ("-", "--"):
            trimmed.extend(seg[len(trimmed) :])
            return trimmed
        if tok.startswith("--"):
            trimmed.append(tok)
            if tok == "--check-hash-based-pycs":
                expect_opt_value = True
            continue
        if tok.startswith("-") and len(tok) > 1:
            if tok[1].isdigit():
                trimmed.append(tok)
                continue
            trimmed.append(tok)
            chars = tok[1:]
            for idx, ch in enumerate(chars):
                if ch == "c":
                    return trimmed
                if ch == "m":
                    trimmed.extend(seg[len(trimmed) :])
                    return trimmed
                if ch in _PYTHON_VALUE_FLAGS:
                    if idx + 1 >= len(chars):
                        expect_opt_value = True
                    break
            continue
        trimmed.extend(seg[len(trimmed) :])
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


def _build_initial_command_segments(raw_exec: Any, raw_args: Any) -> list[list[str]]:
    exec_text = _to_cmd_text(raw_exec) if (raw_exec is not None and raw_exec != "") else ""
    if isinstance(raw_args, (list, tuple)):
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
    if isinstance(raw_args, (str, bytes)):
        return _build_str_command_segments(exec_text, _to_cmd_text(raw_args))
    return [[exec_text]] if exec_text else []


def _extract_command_tokens(raw_exec: Any, raw_args: Any, *, stop_at_dash_c: bool) -> list[str]:
    initial_segments = _build_initial_command_segments(raw_exec, raw_args)
    strip_top_at = raw_exec is None and isinstance(raw_args, (str, bytes))
    expanded: list[list[str]] = []
    for seg in initial_segments:
        expanded.extend(_expand_segment_recursive(seg, depth=0, ps_context=False, strip_at=strip_top_at))
    final_segments: list[list[str]] = []
    for seg in expanded:
        if not seg:
            continue
        if stop_at_dash_c:
            if seg[0] == _PS_SEG_MARKER and len(seg) > 1:
                final_segments.append([_PS_SEG_MARKER, *_trim_python_segment_at_dash_c(seg[1:])])
            else:
                final_segments.append(_trim_python_segment_at_dash_c(seg))
        else:
            final_segments.append(seg)
    flattened: list[str] = []
    for idx, seg in enumerate(final_segments):
        if idx > 0:
            flattened.append(_CMD_SEG_SEP)
        flattened.extend(seg)
    return flattened


def _token_matches_blocked_provider(tok: str, policy: LiveAssetPolicy) -> Optional[str]:
    if not tok:
        return None
    stripped = tok.strip()
    if not stripped or (stripped.startswith("-") and not stripped.startswith("--")):
        return None
    base = _cmd_basename(stripped)
    if base in _BLOCKED_PROVIDER_BASENAMES:
        return f"blocked provider executable/script {base!r}"
    if base in _BLOCKED_EGRESS_TOOLS:
        return f"blocked external egress tool {base!r}"
    looks_like_path = os.sep in stripped or "/" in stripped or ":" in stripped or stripped.startswith(".")
    if looks_like_path and "\n" not in stripped:
        try:
            cands = _candidate_norms(stripped)
        except (OSError, ValueError):
            return None
        for cand in cands:
            if cand in policy.blocked_provider_paths:
                return f"blocked provider path {stripped!r}"
            for root_prefix in policy.blocked_provider_roots:
                if _is_under_dir(cand, root_prefix):
                    return f"blocked external provider root {stripped!r}"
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
                if _is_blocked_module_name(attached_mod):
                    _raise_blocked(
                        f"Live-Asset Firewall blocked {event} invoking offline-disallowed module {attached_mod!r}"
                    )
                return False, False, False, False
            return True, True, False, False
        if ch == "c":
            return False, False, False, True
        if ch in _PYTHON_VALUE_FLAGS:
            return True, False, (idx + 1 >= len(cluster)), False
    return True, False, False, False


def _check_python_segment(event: str, seg: list[str], policy: LiveAssetPolicy) -> None:
    head_reason = _token_matches_blocked_provider(seg[0], policy)
    if head_reason is not None:
        _raise_blocked(f"Live-Asset Firewall blocked {event}: {head_reason}")
    in_opts = True
    expect_module = False
    expect_value = False
    for tok in seg[1:]:
        if expect_module:
            if _is_blocked_module_name(tok):
                _raise_blocked(
                    f"Live-Asset Firewall blocked {event} invoking offline-disallowed module {tok!r}"
                )
            expect_module = False
            in_opts = False
            continue
        if expect_value:
            expect_value = False
            reason = _token_matches_blocked_provider(tok, policy)
            if reason is not None:
                _raise_blocked(f"Live-Asset Firewall blocked {event}: {reason}")
            continue
        if in_opts:
            if tok in ("-", "--"):
                in_opts = False
                continue
            if tok.startswith("--"):
                if tok == "--check-hash-based-pycs":
                    expect_value = True
                continue
            if tok.startswith("-") and len(tok) > 1:
                if tok[1].isdigit():
                    continue
                in_opts, expect_module, expect_value, stop_seg = _check_python_short_cluster(event, tok[1:])
                if stop_seg:
                    return
                continue
            in_opts = False
        reason = _token_matches_blocked_provider(tok, policy)
        if reason is not None:
            _raise_blocked(f"Live-Asset Firewall blocked {event}: {reason}")


def _check_single_segment(event: str, seg: list[str], policy: LiveAssetPolicy) -> None:
    if not seg:
        return
    if _is_python_executable(seg[0]):
        _check_python_segment(event, seg, policy)
        return
    for tok in seg:
        reason = _token_matches_blocked_provider(tok, policy)
        if reason is not None:
            _raise_blocked(f"Live-Asset Firewall blocked {event}: {reason}")


def _is_isolated_loopback_spacy_url(raw_url: str, policy: LiveAssetPolicy) -> bool:
    try:
        parts = urllib.parse.urlsplit(raw_url.strip())
    except ValueError:
        return False
    if parts.scheme.lower() != "http":
        return False
    host = (parts.hostname or "").strip().lower()
    if not host or host in ("0.0.0.0", "::") or not _is_loopback_or_wildcard(host):
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if port is None or port < 1 or port > 65535:
        return False
    return port not in policy.protected_ports


def _is_allowed_isolated_core_extraction(
    event: str,
    segments: list[list[str]],
    policy: LiveAssetPolicy,
) -> bool:
    """Permit direct local kardenwort.core.kardenwort strictly with --structured-output and isolated loopback twin."""
    if event != "subprocess.Popen" or len(segments) != 1:
        return False
    seg = segments[0]
    if len(seg) < 4 or seg[0] == _PS_SEG_MARKER or not _is_python_executable(seg[0]):
        return False
    head_reason = _token_matches_blocked_provider(seg[0], policy)
    if head_reason is not None:
        try:
            head_cands = _candidate_norms(seg[0].strip())
        except (OSError, ValueError):
            return False
        if not any(c in policy.kardenwort_python_paths for c in head_cands):
            return False

    # Parse Python options before -m: reject any isolation flag (-I/-E/-S) and require exact kardenwort.core.kardenwort.
    mod_idx: Optional[int] = None
    mod_name: Optional[str] = None
    expect_value = False
    idx = 1
    while idx < len(seg):
        tok = seg[idx]
        if expect_value:
            expect_value = False
            idx += 1
            continue
        if tok in ("-", "--"):
            return False
        if tok.startswith("--"):
            if tok == "--check-hash-based-pycs":
                expect_value = True
            idx += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            if tok[1].isdigit():
                idx += 1
                continue
            chars = tok[1:]
            for c_pos, ch in enumerate(chars):
                if ch in _PYTHON_ISOLATION_FLAGS or ch == "c":
                    return False
                if ch == "m":
                    attached = chars[c_pos + 1 :]
                    if attached:
                        mod_name = attached
                        mod_idx = idx + 1
                    elif idx + 1 < len(seg):
                        mod_name = seg[idx + 1]
                        mod_idx = idx + 2
                    else:
                        return False
                    break
                if ch in _PYTHON_VALUE_FLAGS:
                    if c_pos + 1 >= len(chars):
                        expect_value = True
                    break
            if mod_idx is not None:
                break
            idx += 1
            continue
        return False

    if mod_idx is None or (mod_name or "").strip().lower() != "kardenwort.core.kardenwort":
        return False

    mod_args = seg[mod_idx:]
    has_structured = False
    spacy_urls: list[str] = []
    arg_i = 0
    while arg_i < len(mod_args):
        tok = mod_args[arg_i]
        if _token_matches_blocked_provider(tok, policy) is not None:
            return False
        flag_head = tok.split("=", 1)[0].lower()
        if flag_head.startswith("--ser") or flag_head.startswith("--o"):
            return False
        if tok in ("--structured-output", "--json-ipc"):
            has_structured = True
        elif flag_head == "--spacy-server-url":
            if "=" in tok:
                spacy_urls.append(tok.split("=", 1)[1])
            else:
                if arg_i + 1 >= len(mod_args):
                    return False
                spacy_urls.append(mod_args[arg_i + 1])
                arg_i += 1
        elif flag_head.startswith("--sp"):
            return False
        arg_i += 1

    if not has_structured or len(spacy_urls) != 1:
        return False
    return _is_isolated_loopback_spacy_url(spacy_urls[0], policy)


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
    addr = args[1] if len(args) >= 2 and isinstance(args[1], tuple) else None
    if event == "socket.sendto" and len(args) >= 3:
        cand = args[-1]
        addr = cand if isinstance(cand, tuple) else None
    if addr is None or len(addr) < 2:
        return
    host, port = addr[0], addr[1]
    if isinstance(port, int) and port in policy.protected_ports and _is_loopback_or_wildcard(host):
        _raise_blocked(
            f"Live-Asset Firewall blocked {event} targeting live protected port {port} ({host!r})"
        )
    if (
        event in ("socket.connect", "socket.sendto")
        and policy.block_external_network
        and not _is_loopback_or_wildcard(host)
    ):
        _raise_blocked(
            f"Live-Asset Firewall blocked external {event} egress targeting ({host!r}, {port!r})"
        )


def _handle_host_lookup_event(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if not policy.block_external_network or not args:
        return
    raw_host = args[0][0] if (event == "socket.getnameinfo" and isinstance(args[0], tuple) and args[0]) else args[0]
    if raw_host is None or raw_host == "":
        return
    host = raw_host.decode("ascii", errors="ignore") if isinstance(raw_host, bytes) else str(raw_host)
    norm = host.strip().lower().strip("[]")
    if not norm or _is_loopback_or_wildcard(norm) or norm == _LOCAL_HOSTNAME:
        return
    _raise_blocked(f"Live-Asset Firewall blocked external DNS lookup via {event}({host!r})")


def _handle_urllib_event(args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if not args:
        return
    req_url = str(args[0] or "")
    if not req_url:
        return
    parts = urllib.parse.urlsplit(req_url)
    if parts.scheme.lower() not in _NETWORK_URL_SCHEMES:
        return
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme.lower() in ("https", "wss") else 80)
    if _is_loopback_or_wildcard(host) and port in policy.protected_ports:
        _raise_blocked(
            f"Live-Asset Firewall blocked urllib.Request targeting live protected port {port} ({req_url!r})"
        )
    if policy.block_external_network and host and not _is_loopback_or_wildcard(host):
        _raise_blocked(f"Live-Asset Firewall blocked external urllib.Request egress ({req_url!r})")


def _handle_subprocess_event(event: str, args: tuple[Any, ...], policy: LiveAssetPolicy) -> None:
    if event in ("subprocess.Popen", "os.exec"):
        raw_exec = args[0] if len(args) > 0 else None
        raw_args = args[1] if len(args) > 1 else None
        tokens = _extract_command_tokens(raw_exec, raw_args, stop_at_dash_c=True)
        _check_command_for_provider_block(event, tokens, policy)
    elif event == "os.spawn":
        raw_exec = args[1] if len(args) > 1 else None
        raw_args = args[2] if len(args) > 2 else None
        tokens = _extract_command_tokens(raw_exec, raw_args, stop_at_dash_c=True)
        _check_command_for_provider_block(event, tokens, policy)
    elif event == "os.system" and args:
        if os.name == "nt":
            tokens = _extract_command_tokens("cmd.exe", ["cmd.exe", "/c", _to_cmd_text(args[0])], stop_at_dash_c=False)
        else:
            tokens = _extract_command_tokens("sh", ["sh", "-c", _to_cmd_text(args[0])], stop_at_dash_c=False)
        _check_command_for_provider_block(event, tokens, policy)
    elif event == "os.startfile" and args:
        tokens = _extract_command_tokens(args[0], None, stop_at_dash_c=False)
        _check_command_for_provider_block(event, tokens, policy)


_SINGLE_TARGET_EVENTS = frozenset({"os.remove", "os.unlink", "os.mkdir", "os.rmdir", "os.truncate", "os.chmod"})
_DUAL_TARGET_EVENTS = frozenset({"os.rename", "os.replace", "os.link", "os.symlink"})
_HOST_LOOKUP_EVENTS = frozenset({
    "socket.getaddrinfo",
    "socket.gethostbyname",
    "socket.gethostbyaddr",
    "socket.getnameinfo",
})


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
    elif event in ("socket.connect", "socket.bind", "socket.sendto"):
        _handle_socket_event(event, args, policy)
    elif event in _HOST_LOOKUP_EVENTS:
        _handle_host_lookup_event(event, args, policy)
    elif event == "urllib.Request":
        _handle_urllib_event(args, policy)
    elif event in ("subprocess.Popen", "os.spawn", "os.exec", "os.system", "os.startfile"):
        _handle_subprocess_event(event, args, policy)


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
    violation_log_path: Optional[Path] = None,
    is_child_bootstrap: bool = False,
    live_secrets_override: Optional[Path] = None,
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
                _STATE.violation_log_path = Path(violation_log_path).resolve()
                if not is_child_bootstrap:
                    _STATE.violation_log_offset = (
                        _STATE.violation_log_path.stat().st_size if _STATE.violation_log_path.is_file() else 0
                    )
            _STATE._is_child_bootstrap = is_child_bootstrap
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
        _STATE.in_isolated_scope = False
        _STATE._is_child_bootstrap = False
    _get_expect_violation_filters().clear()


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
    extra_policies: Sequence[LiveAssetPolicy] = (),
    on_teardown: Optional[Callable[[], None]] = None,
    violation_log_path: Optional[Path] = None,
) -> Iterator[LiveAssetPolicy]:
    """Single-owner checked firewall lifetime: runs teardown under enforcement and checks violations before exit."""
    with _STATE.lock:
        prev_policy = _STATE.policy
        prev_extras = _STATE.extra_policies
        prev_enabled = _STATE.enabled
        prev_depth = _STATE.ro_backup_depth
        prev_isolated = _STATE.in_isolated_scope
        prev_log_path = _STATE.violation_log_path
        prev_log_offset = _STATE.violation_log_offset
        prev_child_boot = _STATE._is_child_bootstrap
        _STATE.enabled = False
    try:
        active_policy = LiveAssetPolicy.from_repo(repo_root) if policy is None else policy
    except Exception:
        with _STATE.lock:
            _STATE.policy = prev_policy
            _STATE.extra_policies = prev_extras
            _STATE.enabled = prev_enabled
            _STATE.ro_backup_depth = prev_depth
            _STATE.in_isolated_scope = prev_isolated
            _STATE.violation_log_path = prev_log_path
            _STATE.violation_log_offset = prev_log_offset
            _STATE._is_child_bootstrap = prev_child_boot
        raise

    resolved_log = Path(violation_log_path).resolve() if violation_log_path is not None else None
    with _STATE.lock:
        _STATE.policy = active_policy
        _STATE.extra_policies = tuple(extra_policies)
        if not _STATE.hook_installed:
            sys.addaudithook(_audit_hook)
            _STATE.hook_installed = True
        _STATE.ro_backup_depth = 0
        _STATE.in_isolated_scope = resolved_log is None
        _STATE.violation_log_path = resolved_log
        _STATE.violation_log_offset = (
            resolved_log.stat().st_size if (resolved_log is not None and resolved_log.is_file()) else 0
        )
        _STATE._is_child_bootstrap = False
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
            _STATE.in_isolated_scope = prev_isolated
            _STATE.violation_log_path = prev_log_path
            _STATE.violation_log_offset = prev_log_offset
            _STATE._is_child_bootstrap = prev_child_boot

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
    for key in [k for k in env if k.upper() == "SSLKEYLOGFILE"]:
        env.pop(key, None)
    env["CHROME_LOG_FILE"] = str(chrome_log)
    return env, chrome_log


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
        text = arg_list[idx]
        low = text.lower()
        matched_flag = False
        for flag in _BROWSER_PATH_FLAGS:
            prefix = f"{flag}="
            if low.startswith(prefix):
                val = text[len(prefix) :].strip()
                if val:
                    extra[f"browser_arg[{idx}]:{flag}"] = val
                matched_flag = True
                break
            if low == flag and idx + 1 < len(arg_list):
                val = arg_list[idx + 1].strip()
                if val:
                    extra[f"browser_arg[{idx + 1}]:{flag}"] = val
                idx += 1
                matched_flag = True
                break
        idx += 1
        if matched_flag:
            continue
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
        for key, value in env_updates.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if cwd is not None:
            Path(cwd).mkdir(parents=True, exist_ok=True)
            os.chdir(str(cwd))
        yield
    finally:
        if prev_cwd is not None:
            os.chdir(prev_cwd)
        for key, old_val in prev_env.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val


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
    from tests.live_asset_firewall import collect_active_policies, install_live_asset_firewall
    _child_extras = collect_active_policies(_root)[1:]
    install_live_asset_firewall(
        _root,
        extra_policies=_child_extras,
        violation_log_path=Path(_log_raw) if _log_raw else None,
        is_child_bootstrap=True,
        live_secrets_override=Path(_sec_raw) if _sec_raw else None,
    )
"""
    (resolved_boot / "sitecustomize.py").write_text(code, encoding="utf-8")
    return resolved_boot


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
