"""
kardenwort_db.py - Foundational SQLite Connection Manager and Migrations for Kardenwort-Desk

Provides zero-dependency database access, WAL mode management, structured logging to results/db.log,
deterministic SQL migrations (_migrations), integrity diagnostics, safe sandboxed read-only querying,
normalized relational CRUD helpers (sessions, sentences, words), and test teardown facilities.
"""

import os
import sys
import re
import json
import hashlib
import time
import sqlite3
import logging
import threading
import weakref
from contextlib import closing, contextmanager, nullcontext
from operator import itemgetter
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, Any, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, Union, Generator
from kardenwort_admin_contracts import (
    AdminContractError,
    AdminMembershipPrecondition,
    BatchFilter,
    MAX_PROJECT_HIERARCHY_DEPTH,
    OutOfOrderMembershipStreamError,
    build_validated_project_tree,
    compute_admin_membership_fingerprint,
    compute_admin_membership_fingerprint_from_ordered_stream,
    diagnose_project_graph,
    normalize_session_filter,
    parse_positive_project_id,
    parse_session_id_list,
    plan_and_validate_project_restore,
    plan_and_validate_project_soft_delete,
    resolve_project_ancestor_path,
    validate_project_parent_assignment,
    verify_admin_membership_digest_result,
    verify_admin_membership_match,
)
from kardenwort_bundle_contracts import (
    BundleContractError,
    MAX_PATH_COMPONENT_CHARS,
    SAVE_MODE_REPLACE,
    SAVE_MODE_SPARSE,
    SentenceObservation,
    classify_direct_sentence,
    is_safe_path_component,
    normalize_lemma_key,
    normalize_sentence_text,
    parse_strict_coord_int,
    parse_strict_leitner_box,
    parse_strict_selected,
    plan_session_bundle_persistence,
    reconcile_direct_sentences,
    validate_parent_session_zid,
    validate_safe_path_component,
)
from kardenwort_tsv_contracts import format_import_conflict_message
import kardenwort_overview_membership as overview_membership
from kardenwort_translation_validation import is_stored_translation_failure
from kardenwort_grammar import normalize_gender_code

logger = logging.getLogger("kardenwort.desk.db")
_SQL_NON_CODE_RE = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*|/\*[\s\S]*?\*/")


def _strip_sql_literals_and_comments(sql: str) -> str:
    return _SQL_NON_CODE_RE.sub(" ", sql)


def _wal_size(path: Path) -> int:
    """A checkpoint may remove the transient WAL before its metadata is read."""
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _kw_contains_ci(haystack: Optional[str], needle: Optional[str]) -> int:
    if haystack is None or needle is None:
        return 0
    return 1 if str(needle).casefold() in str(haystack).casefold() else 0


def _resolve_create_project_slug(slug: Any, clean_title: str) -> str:
    if slug is None or slug == "":
        raw_auto = re.sub(r"[^a-zA-Z0-9_\-]+", "-", clean_title.lower()).strip("-")
        capped = raw_auto[:MAX_PATH_COMPONENT_CHARS].strip("-.")
        return capped if capped and is_safe_path_component(capped) else "project"
    try:
        validated = validate_safe_path_component(slug, field_name="slug", allow_empty=False)
    except BundleContractError as err:
        raise QuerySecurityError("INVALID_PAYLOAD", err.message) from err
    assert validated is not None
    return validated


def _validate_project_update_slug(raw_slug: Any) -> str:
    try:
        validated = validate_safe_path_component(raw_slug, field_name="slug", allow_empty=False)
    except BundleContractError as err:
        raise QuerySecurityError("INVALID_PAYLOAD", err.message) from err
    if validated is None:
        raise QuerySecurityError("INVALID_PAYLOAD", "Field 'slug' cannot be empty.")
    return validated


def _normalize_sentence_text(text: str) -> str:
    """
    Normalizes sentence text for flexible matching across markdown headers,
    whitespace variances, and quotes/apostrophes.
    """
    return normalize_sentence_text(text)



# ---------------------------------------------------------------------------
# Structured Database Logger (results/db.log)
# ---------------------------------------------------------------------------
class _DestinationLock:
    """Weak-referenceable lock wrapper shared per resolved physical log destination."""

    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


_DESTINATION_LOCKS: "weakref.WeakValueDictionary[str, _DestinationLock]" = weakref.WeakValueDictionary()
_DESTINATION_LOCKS_GUARD = threading.Lock()


def _log_destination_key(log_path: Path) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(str(log_path))))


def _get_destination_lock(log_path: Path) -> _DestinationLock:
    key = _log_destination_key(log_path)
    with _DESTINATION_LOCKS_GUARD:
        holder = _DESTINATION_LOCKS.get(key)
        if holder is None:
            holder = _DestinationLock()
            _DESTINATION_LOCKS[key] = holder
        return holder


def _is_firewall_permission_error(exc: BaseException) -> bool:
    return isinstance(exc, PermissionError) and "Live-Asset Firewall" in str(exc)


def _config_results_dir(config: Optional[Any], workspace_dir: Path) -> Optional[Path]:
    if not (config and hasattr(config, "get")):
        return None
    raw = config.get("project_structure", "generated_results_dir", fallback=None) or config.get(
        "settings", "results_dir", fallback=None
    )
    if not raw:
        return None
    cfg_path = Path(raw)
    return cfg_path.resolve() if cfg_path.is_absolute() else (workspace_dir / cfg_path).resolve()


def _resolve_db_results_dir(
    resolved_db_path: Path,
    workspace_dir: Path,
    config: Optional[Any],
    resolved_paths: Optional[Dict[str, Any]],
) -> Path:
    explicit = resolved_paths and (
        resolved_paths.get("results_dir") or resolved_paths.get("generated_results_dir")
    )
    if explicit:
        return Path(explicit).resolve()
    configured = _config_results_dir(config, workspace_dir)
    if configured is not None:
        return configured
    default_live_db = (workspace_dir / "data" / "kardenwort.db").resolve()
    if _log_destination_key(resolved_db_path) == _log_destination_key(default_live_db):
        return (workspace_dir / "results").resolve()
    return (resolved_db_path.parent / "results").resolve()


class DBLogger:
    """
    Per-handle database logger writing structured lines to a resolved db.log path
    with size-based rotation coordinated per physical destination.
    """

    def __init__(self, log_path: Optional[Path] = None, max_mb: float = 5.0):
        self.log_path: Optional[Path] = None
        self.max_mb: float = max_mb
        self._lock = threading.Lock()
        self._dest_lock_holder: Optional[_DestinationLock] = None
        if log_path is not None:
            self.set_log_path(log_path, max_mb=max_mb)

    def set_log_path(self, log_path: Optional[Path], max_mb: float = 5.0):
        resolved = Path(log_path).resolve() if log_path is not None else None
        holder = _get_destination_lock(resolved) if resolved is not None else None
        with self._lock:
            self.log_path = resolved
            self.max_mb = max_mb
            self._dest_lock_holder = holder

    @staticmethod
    def _truncate_log_file_half(dest: Path, limit_mb: float) -> None:
        if not dest.exists() or dest.stat().st_size <= limit_mb * 1024 * 1024:
            return
        with open(dest, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        with open(dest, "w", encoding="utf-8") as f:
            f.writelines(lines[len(lines) // 2:])

    @staticmethod
    def _format_db_log_line(
        level: str,
        message: str,
        zid: Optional[str],
        duration_ms: Optional[float],
        details: Optional[Dict[str, Any]],
    ) -> str:
        now_iso = datetime.now(timezone.utc).isoformat()
        zid_str = f" [ZID:{zid}]" if zid else ""
        dur_str = f" ({duration_ms:.2f}ms)" if duration_ms is not None else ""
        detail_str = f" | {json.dumps(details, ensure_ascii=False)}" if details else ""
        return f"{now_iso} [{level.upper()}] [KardenwortDB]{zid_str} {message}{dur_str}{detail_str}\n"

    def _rotate_if_needed(self, target_path: Optional[Path] = None, max_mb: Optional[float] = None):
        dest = self.log_path if target_path is None else target_path
        limit_mb = self.max_mb if max_mb is None else max_mb
        if not dest:
            return
        try:
            self._truncate_log_file_half(dest, limit_mb)
        except OSError as exc:
            if _is_firewall_permission_error(exc):
                raise
            logger.debug("DB log rotation failed for %s: %s", dest, exc)

    def log(
        self,
        level: str,
        message: str,
        zid: Optional[str] = None,
        duration_ms: Optional[float] = None,
        details: Optional[Dict[str, Any]] = None,
    ):
        with self._lock:
            dest = self.log_path
            limit_mb = self.max_mb
            holder = self._dest_lock_holder
        if dest is None or holder is None:
            return
        line = self._format_db_log_line(level, message, zid, duration_ms, details)

        with holder.lock:
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                self._rotate_if_needed(dest, limit_mb)
                with open(dest, "a", encoding="utf-8") as f:
                    f.write(line)
            except OSError as exc:
                if _is_firewall_permission_error(exc):
                    raise
                logger.debug("DB log write failed for %s: %s", dest, exc)


# Journal-mode changes precede transactions. Serialize cold connection setup
# across adapter instances; migration ownership is enforced separately by SQLite.
_WAL_INITIALIZATION_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Kardenwort SQLite Connection
# ---------------------------------------------------------------------------
class KardenwortConnection(sqlite3.Connection):
    """
    Custom SQLite connection supporting contextual transaction blocks with
    immediate locking, automatic commit/rollback, and clean resource cleanup.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.read_only: bool = False
        self._in_context_block: bool = False

    def _close_preserving_primary(self, has_primary: bool) -> None:
        try:
            self.close()
        except Exception as close_err:
            if not has_primary:
                raise
            logger.warning("SQLite connection close failed while preserving primary error: %s", close_err)

    def __enter__(self) -> "KardenwortConnection":
        self._in_context_block = True
        if not self.in_transaction:
            sql = "BEGIN;" if self.read_only else "BEGIN IMMEDIATE;"
            try:
                self.execute(sql)
            except Exception:
                self._in_context_block = False
                self._close_preserving_primary(has_primary=True)
                raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        primary_failed = exc_type is not None
        try:
            if exc_type is not None:
                try:
                    if self.in_transaction:
                        self.rollback()
                except Exception as rb_err:
                    logger.warning("SQLite rollback failed while preserving primary error: %s", rb_err)
                return False
            try:
                if self.in_transaction:
                    self.commit()
            except Exception:
                primary_failed = True
                try:
                    self.rollback()
                except Exception as rb_err:
                    logger.warning("SQLite rollback after failed commit failed: %s", rb_err)
                raise
            return False
        finally:
            self._in_context_block = False
            self._close_preserving_primary(has_primary=primary_failed)


_MAX_EXTRA_FIELDS_DEPTH = 32


def _extra_fields_error(record_label: str, detail: str):
    scope = f" for {record_label}" if record_label else ""
    return QueryExecutionError("INVALID_STATE", f"Malformed extra_fields{scope}: {detail}")


def _parse_outer_extra_fields(data: Any, record_label: str) -> Optional[Dict[str, Any]]:
    if data is None:
        return {}
    if isinstance(data, dict):
        return dict(data)
    if isinstance(data, str):
        cleaned = data.strip()
        if not cleaned:
            return {}
        try:
            parsed = json.loads(cleaned)
        except (ValueError, TypeError) as exc:
            raise _extra_fields_error(record_label, f"invalid JSON ({type(exc).__name__})") from None
        if not isinstance(parsed, dict):
            raise _extra_fields_error(record_label, f"expected JSON object, got {type(parsed).__name__}")
        return parsed
    raise _extra_fields_error(record_label, f"expected object or JSON string, got {type(data).__name__}")


def _parse_nested_extra_value(value: Any, record_label: str) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            parsed = json.loads(cleaned)
        except (ValueError, TypeError) as exc:
            raise _extra_fields_error(record_label, f"invalid nested JSON ({type(exc).__name__})") from None
        if not isinstance(parsed, dict):
            raise _extra_fields_error(record_label, f"expected nested JSON object, got {type(parsed).__name__}")
        return parsed
    raise _extra_fields_error(record_label, f"expected nested object or JSON string, got {type(value).__name__}")


def _strip_occurrence_extra_keys(merged: Dict[str, Any]) -> None:
    occ = merged.get("occurrence_data")
    if isinstance(occ, dict):
        occ.pop("extra_fields", None)
        occ.pop("extrafields", None)
    merged.pop("extra_fields", None)
    merged.pop("extrafields", None)


def _merge_extra_entry(
    key: str,
    value: Any,
    merged: Dict[str, Any],
    queue: List[Tuple[Dict[str, Any], int]],
    depth: int,
    record_label: str,
) -> None:
    k_norm = key.strip().lower().replace("_", "")
    if k_norm == "extrafields":
        if depth >= _MAX_EXTRA_FIELDS_DEPTH:
            raise _extra_fields_error(record_label, "nesting depth exceeded")
        nested = _parse_nested_extra_value(value, record_label)
        if nested is not None:
            queue.append((nested, depth + 1))
        return
    if key not in merged or (merged[key] is None and value is not None):
        merged[key] = value


def parse_extra_fields_strict(data: Any, *, record_label: str = "") -> Dict[str, Any]:
    """Strictly parse and unwrap extra_fields JSON without leaking raw content or inventing defaults."""
    root = _parse_outer_extra_fields(data, record_label)
    merged: Dict[str, Any] = {}
    queue: List[Tuple[Dict[str, Any], int]] = [(root, 0)]
    while queue:
        curr, depth = queue.pop(0)
        for key, value in list(curr.items()):
            _merge_extra_entry(key, value, merged, queue, depth, record_label)
    _strip_occurrence_extra_keys(merged)
    return merged


def sanitize_extra_fields(data: Any) -> Dict[str, Any]:
    """Legacy compat wrapper; production paths MUST call parse_extra_fields_strict."""
    try:
        return parse_extra_fields_strict(data)
    except QueryExecutionError:
        return {}


# ---------------------------------------------------------------------------
# KardenwortDB Connection and Relational Engine
# ---------------------------------------------------------------------------
class KardenwortDB:
    """
    Foundational connection manager and relational engine for Kardenwort SQLite databases.
    Enforces WAL journal mode, busy timeouts, foreign key constraints,
    provides deterministic schema migrations (_migrations), normalized CRUD helpers,
    integrity checks, and sandboxed query evaluation.
    """

    _WORKSPACE_DIR = Path(__file__).resolve().parent
    _DEFAULT_MIGRATIONS_DIR = _WORKSPACE_DIR / "schemas" / "migrations"
    _LEGACY_MIGRATION_ALIASES: Dict[str, Tuple[str, ...]] = {
        "20260830224811_add_worker_status_columns.sql": ("20260830224810_add_worker_status_columns.sql",),
    }

    @classmethod
    def _is_migration_applied(cls, filename: str, applied_set: set) -> bool:
        return filename in applied_set or any(
            alias in applied_set for alias in cls._LEGACY_MIGRATION_ALIASES.get(filename, ())
        )

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        config: Optional[Any] = None,
        resolved_paths: Optional[Dict[str, Any]] = None,
        busy_timeout_ms: int = 5000,
        migrations_dir: Optional[Union[str, Path]] = None,
        read_only: bool = False,
    ):
        self.config = config
        self.resolved_paths = resolved_paths
        self.busy_timeout_ms = busy_timeout_ms
        self.read_only = read_only

        # Resolve workspace / data root
        workspace_dir = self._WORKSPACE_DIR

        if db_path:
            self.db_path = Path(db_path).resolve()
        elif resolved_paths and "sqlite_db_path" in resolved_paths and resolved_paths["sqlite_db_path"]:
            self.db_path = Path(resolved_paths["sqlite_db_path"]).resolve()
        elif resolved_paths and "db_path" in resolved_paths and resolved_paths["db_path"]:
            self.db_path = Path(resolved_paths["db_path"]).resolve()
        elif config and hasattr(config, "get") and config.has_option("storage", "sqlite_db_path"):
            raw_p = config.get("storage", "sqlite_db_path")
            self.db_path = (workspace_dir / raw_p).resolve() if not Path(raw_p).is_absolute() else Path(raw_p).resolve()
        elif config and hasattr(config, "get") and config.has_option("db", "path"):
            raw_p = config.get("db", "path")
            self.db_path = (workspace_dir / raw_p).resolve() if not Path(raw_p).is_absolute() else Path(raw_p).resolve()
        else:
            self.db_path = (workspace_dir / "data" / "kardenwort.db").resolve()

        # Ensure parent data directory exists
        if not read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Resolve migrations directory
        if migrations_dir:
            self.migrations_dir = Path(migrations_dir).resolve()
        elif resolved_paths and "migrations_dir" in resolved_paths:
            self.migrations_dir = Path(resolved_paths["migrations_dir"]).resolve()
        else:
            self.migrations_dir = self._DEFAULT_MIGRATIONS_DIR

        # Configure per-handle db logger destination; read-only handles stay inert.
        if read_only:
            self.logger = DBLogger(log_path=None)
        else:
            results_dir = _resolve_db_results_dir(self.db_path, workspace_dir, config, resolved_paths)
            max_mb = 5.0
            if config and hasattr(config, "getfloat"):
                max_mb = config.getfloat(
                    "profiling",
                    "trace_log_max_mb",
                    fallback=config.getfloat("settings", "trace_log_max_mb", fallback=5.0),
                )
            self.logger = DBLogger(log_path=results_dir / "db.log", max_mb=max_mb)
        self._wal_initialized: bool = False

    @property
    def wal_path(self) -> Path:
        return Path(f"{self.db_path}-wal")

    @property
    def shm_path(self) -> Path:
        return Path(f"{self.db_path}-shm")

    def _log_connection_event(
        self,
        read_only: bool,
        zid: Optional[str],
        duration_ms: float,
        error: Optional[Exception] = None,
    ) -> None:
        if read_only:
            if error is not None:
                logger.warning("Failed opening read-only connection to %s: %s", self.db_path.name, error)
            return
        if error is not None:
            self.logger.log(
                "ERROR",
                f"Failed opening connection to {self.db_path.name}: {error}",
                zid=zid,
                duration_ms=duration_ms,
                details={"db_path": str(self.db_path), "error": str(error)},
            )
            return
        self.logger.log(
            "INFO",
            f"Opened connection to {self.db_path.name} (read_only={read_only})",
            zid=zid,
            duration_ms=duration_ms,
            details={"db_path": str(self.db_path), "read_only": read_only},
        )

    def get_connection(
        self, read_only: bool = False, zid: Optional[str] = None
    ) -> KardenwortConnection:
        """
        Creates and configures an optimized SQLite connection with WAL mode,
        busy timeout, and foreign keys enabled. Can be used directly or as a context manager.
        """
        start_t = time.perf_counter()
        if self.read_only and not read_only:
            raise ValueError('Read-only database does not permit write connections')
        connect_mode = 'ro' if read_only else 'rwc'
        conn = None
        try:
            conn = sqlite3.connect(
                # Read-only connections use strict URI mode=ro + query_only=ON
                # without creating databases, escalating access, or writing db.log.
                self.db_path.as_uri() + '?mode=' + connect_mode,
                uri=True,
                timeout=self.busy_timeout_ms / 1000.0,
                check_same_thread=False,
                factory=KardenwortConnection,
            )
            conn.row_factory = sqlite3.Row
            conn.read_only = read_only

            self._configure_connection(conn, read_only)
            self._log_connection_event(read_only, zid, (time.perf_counter() - start_t) * 1000.0)
            return conn
        except Exception as e:
            if conn is not None:
                conn.close()
            self._log_connection_event(read_only, zid, (time.perf_counter() - start_t) * 1000.0, error=e)
            raise

    def _configure_connection(self, conn: KardenwortConnection, read_only: bool) -> None:
        conn.create_function("kw_contains_ci", 2, _kw_contains_ci, deterministic=True)
        conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)};")
        conn.execute("PRAGMA foreign_keys = ON;")
        if read_only:
            conn.execute("PRAGMA query_only = ON;")
        else:
            if not self._wal_initialized:
                with _WAL_INITIALIZATION_LOCK:
                    if not self._wal_initialized:
                        conn.execute("PRAGMA journal_mode = WAL;")
                        self._wal_initialized = True
            conn.execute("PRAGMA synchronous = NORMAL;")

    @contextmanager
    def transaction(
        self, read_only: bool = False, zid: Optional[str] = None
    ) -> Generator[KardenwortConnection, None, None]:
        """
        Context manager helper providing atomic transaction blocks (BEGIN IMMEDIATE / COMMIT / ROLLBACK).
        """
        conn = self.get_connection(read_only=read_only, zid=zid)
        with conn:
            yield conn

    # ---------------------------------------------------------------------------
    # Deterministic Schema Migration Runner (_migrations)
    # ---------------------------------------------------------------------------
    def run_migrations(self, zid: Optional[str] = None) -> Dict[str, Any]:
        """
        Scans schemas/migrations/*.sql and executes unapplied migrations in alphabetical
        order within individual atomic transactions, recording applied files into _migrations.
        """
        start_t = time.perf_counter()
        if not self.migrations_dir.exists():
            self.migrations_dir.mkdir(parents=True, exist_ok=True)

        def _migration_sort_key(p: Path):
            name = p.name
            m = re.match(r"^(\d+)", name)
            if m:
                return (0, int(m.group(1)), name)
            return (1, 0, name)

        migration_files = sorted(self.migrations_dir.glob("*.sql"), key=_migration_sort_key)
        applied_now: List[str] = []
        already_applied: List[str] = []

        try:
            # Fast read-only check: skip DDL write locks and sanitization when _migrations is already current.
            expected_names = {f.name for f in migration_files}
            if self.db_path.exists() and self.db_path.stat().st_size > 0:
                try:
                    with self.get_connection(read_only=True, zid=zid) as conn:
                        rows = conn.execute("SELECT filename FROM _migrations ORDER BY filename ASC;").fetchall()
                        already_applied = [row[0] for row in rows]
                except sqlite3.OperationalError:
                    already_applied = []
                already_applied_set = set(already_applied)
                if all(self._is_migration_applied(name, already_applied_set) for name in expected_names):
                    total_dur = (time.perf_counter() - start_t) * 1000.0
                    return {
                        "ok": True,
                        "applied": [],
                        "already_applied": already_applied,
                        "total_available": len(migration_files),
                        "total_applied": len(already_applied),
                    }

            # 1. Ensure _migrations table exists
            with self.get_connection(zid=zid) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS _migrations (
                        filename TEXT PRIMARY KEY,
                        applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )

            # 2. Fetch list of already applied migrations
            with self.get_connection(read_only=True, zid=zid) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT filename FROM _migrations ORDER BY filename ASC;")
                already_applied = [row[0] for row in cursor.fetchall()]

            applied_set = set(already_applied)

            # 3. Apply pending migrations sequentially
            for sql_file in migration_files:
                if self._is_migration_applied(sql_file.name, applied_set):
                    continue

                mig_start = time.perf_counter()
                if not self._apply_migration(sql_file, zid):
                    already_applied.append(sql_file.name)
                    continue

                mig_dur = (time.perf_counter() - mig_start) * 1000.0
                applied_now.append(sql_file.name)
                self.logger.log(
                    "INFO",
                    f"Applied migration {sql_file.name}",
                    zid=zid,
                    duration_ms=mig_dur,
                    details={"migration": sql_file.name},
                )

            # Automatically sanitize any legacy nested extra_fields in words table
            try:
                sanitized_rows = self.sanitize_all_words_extra_fields(zid=zid)
                if sanitized_rows > 0:
                    self.logger.log("INFO", f"Sanitized legacy extra_fields in {sanitized_rows} rows", zid=zid)
            except Exception as se:
                self.logger.log("WARNING", f"Auto-sanitization of extra_fields skipped ({type(se).__name__}): {se}", zid=zid)

            total_dur = (time.perf_counter() - start_t) * 1000.0
            result = {
                "ok": True,
                "applied": applied_now,
                "already_applied": already_applied,
                "total_available": len(migration_files),
                "total_applied": len(already_applied) + len(applied_now),
            }
            self.logger.log(
                "INFO",
                f"Migrations complete: {len(applied_now)} applied, {len(already_applied)} existing",
                zid=zid,
                duration_ms=total_dur,
                details=result,
            )
            return result

        except Exception as e:
            total_dur = (time.perf_counter() - start_t) * 1000.0
            self.logger.log(
                "ERROR",
                f"Migration failed: {e}",
                zid=zid,
                duration_ms=total_dur,
                details={"error": str(e)},
            )
            raise QueryExecutionError("MIGRATION_FAILED", f"Migration failed: {e}")

    @staticmethod
    def _exec_migration_statements(conn: KardenwortConnection, sql_content: str) -> None:
        for statement in sql_content.split(";"):
            if statement.strip():
                conn.execute(statement.strip())

    @classmethod
    def _apply_overview_selections_migration(cls, conn: KardenwortConnection, sql_content: str) -> None:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(overview_selections);").fetchall()]
        if not cols:
            conn.execute("DROP TABLE IF EXISTS overview_selections_new;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS overview_selections (
                    session_zid TEXT NOT NULL,
                    sentence_index INTEGER NOT NULL DEFAULT 1,
                    token_order INTEGER NOT NULL,
                    selected INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (session_zid, sentence_index, token_order),
                    FOREIGN KEY (session_zid) REFERENCES sessions(zid) ON DELETE CASCADE
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_overview_selections_session ON overview_selections(session_zid);")
            return
        if "sentence_index" in cols:
            conn.execute("DROP TABLE IF EXISTS overview_selections_new;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_overview_selections_session ON overview_selections(session_zid);")
            return
        cls._exec_migration_statements(conn, sql_content)

    @classmethod
    def _apply_orphan_cleanup_migration(cls, conn: KardenwortConnection, sql_content: str) -> None:
        has_projects = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='projects';"
        ).fetchone() is not None
        for statement in sql_content.split(";"):
            stmt = statement.strip()
            if not stmt or (not has_projects and "FROM projects" in stmt):
                continue
            conn.execute(stmt)

    @classmethod
    def _apply_overview_selection_members_migration(
        cls,
        conn: KardenwortConnection,
        sql_content: str,
    ) -> None:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(overview_selections);").fetchall()]
        if not cols:
            raise sqlite3.OperationalError("Required parent table overview_selections is missing.")
        for statement in sql_content.split(";"):
            stmt = statement.strip()
            if not stmt:
                continue
            if "member_count" in cols and stmt.upper().startswith("ALTER TABLE"):
                continue
            conn.execute(stmt)

    @classmethod
    def _exec_named_migration(
        cls,
        conn: KardenwortConnection,
        filename: str,
        sql_content: str,
    ) -> None:
        if filename == "20261128160500_overview_selections_sentence_index.sql":
            cls._apply_overview_selections_migration(conn, sql_content)
        elif filename == "20261209120000_cleanup_legacy_overview_and_orphan_synthesized.sql":
            cls._apply_orphan_cleanup_migration(conn, sql_content)
        elif filename == overview_membership.OVERVIEW_MEMBERS_MIGRATION:
            cls._apply_overview_selection_members_migration(conn, sql_content)
        else:
            cls._exec_migration_statements(conn, sql_content)

    def _apply_migration(self, sql_file: Path, zid: Optional[str]) -> bool:
        """Recheck ownership under SQLite's writer lock before any migration effect."""
        from kardenwort_state_backup import backup_preference_migration
        sql_content = sql_file.read_text(encoding="utf-8")
        with self.get_connection(zid=zid) as conn:
            candidates = (sql_file.name, *self._LEGACY_MIGRATION_ALIASES.get(sql_file.name, ()))
            placeholders = ",".join("?" for _ in candidates)
            if conn.execute(
                f"SELECT 1 FROM _migrations WHERE filename IN ({placeholders})",
                candidates,
            ).fetchone():
                return False
            backup_preference_migration(self, sql_file.name)
            self._exec_named_migration(conn, sql_file.name, sql_content)
            conn.execute("INSERT INTO _migrations (filename, applied_at) VALUES (?, ?)",
                         (sql_file.name, datetime.now(timezone.utc).isoformat()))
        return True

    # ---------------------------------------------------------------------------
    # Diagnostics & Status
    # ---------------------------------------------------------------------------
    def get_status(self, zid: Optional[str] = None) -> Dict[str, Any]:
        """
        Returns structured database metrics including file size, WAL size,
        table row counts, and migration status.
        """
        exists = self.db_path.exists()
        size_bytes = self.db_path.stat().st_size if exists else 0
        wal_size_bytes = _wal_size(self.wal_path)
        shm_size_bytes = _wal_size(self.shm_path)

        status: Dict[str, Any] = {
            "ok": True,
            "database_path": str(self.db_path),
            "exists": exists,
            "size_bytes": size_bytes,
            "wal_size_bytes": wal_size_bytes,
            "shm_size_bytes": shm_size_bytes,
            "schema_version": 0,
            "migrations_applied": [],
            "tables": {},
        }

        if not exists:
            return status

        try:
            with self.get_connection(read_only=True, zid=zid) as conn:
                cursor = conn.cursor()

                # Check applied migrations if migration table exists
                cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('_migrations', 'schema_migrations');"
                )
                mig_table = cursor.fetchone()
                if mig_table:
                    t_name = mig_table[0]
                    # Check column names
                    cursor.execute(f"PRAGMA table_info(\"{t_name}\");")
                    cols = [c[1] for c in cursor.fetchall()]
                    col_name = "filename" if "filename" in cols else "version"
                    cursor.execute(f"SELECT {col_name} FROM \"{t_name}\" ORDER BY {col_name} ASC;")
                    status["migrations_applied"] = [row[0] for row in cursor.fetchall()]
                    status["schema_version"] = len(status["migrations_applied"])

                # Count rows per user table
                cursor.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
                )
                tables = [r[0] for r in cursor.fetchall()]
                table_errors: List[str] = []
                for t in tables:
                    try:
                        cursor.execute(f"SELECT COUNT(*) FROM \"{t}\";")
                        status["tables"][t] = cursor.fetchone()[0]
                    except sqlite3.Error as table_err:
                        status["tables"][t] = -1
                        table_errors.append(f"{t}: {table_err}")
                if table_errors:
                    status["ok"] = False
                    status["error"] = "; ".join(table_errors)

            logger.debug("Retrieved database status (zid=%s, ok=%s)", zid, status.get("ok"))
        except Exception as e:
            status["ok"] = False
            status["error"] = str(e)
            logger.warning("Failed retrieving status (zid=%s): %s", zid, e)

        return status

    def check_integrity(self, zid: Optional[str] = None) -> Dict[str, Any]:
        """
        Executes PRAGMA integrity_check and PRAGMA foreign_key_check.
        """
        if not self.db_path.exists():
            return {
                "ok": True,
                "database_path": str(self.db_path),
                "integrity": ["ok (file does not exist yet)"],
                "foreign_key_violations": [],
            }

        start_t = time.perf_counter()
        try:
            with self.get_connection(read_only=True, zid=zid) as conn:
                cursor = conn.cursor()

                cursor.execute("PRAGMA integrity_check;")
                integrity_rows = [r[0] for r in cursor.fetchall()]

                cursor.execute("PRAGMA foreign_key_check;")
                fk_rows = [
                    {
                        "table": r[0],
                        "rowid": r[1],
                        "parent_table": r[2],
                        "fkid": r[3],
                    }
                    for r in cursor.fetchall()
                ]

            is_ok = integrity_rows == ["ok"] and len(fk_rows) == 0
            duration_ms = (time.perf_counter() - start_t) * 1000.0

            result = {
                "ok": is_ok,
                "database_path": str(self.db_path),
                "integrity": integrity_rows,
                "foreign_key_violations": fk_rows,
            }

            logger.debug("Integrity check completed (zid=%s, ok=%s, duration_ms=%.2f)", zid, is_ok, duration_ms)
            return result
        except Exception as e:
            duration_ms = (time.perf_counter() - start_t) * 1000.0
            err_result = {
                "ok": False,
                "database_path": str(self.db_path),
                "error": str(e),
                "integrity": [],
                "foreign_key_violations": [],
            }
            logger.warning("Integrity check failed (zid=%s, duration_ms=%.2f): %s", zid, duration_ms, e)
            return err_result

    def query_readonly(
        self,
        sql: str,
        params: Union[Tuple, List] = (),
        zid: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Executes a sandboxed read-only SQL statement.
        Enforces PRAGMA query_only = ON, sets a strict authorizer callback denying
        any mutating or schema-modifying operations, and returns results as JSON-ready dicts.
        """
        clean_sql = sql.strip()
        if not clean_sql:
            return []

        # Prevent semicolon-chained multiple statements (ignoring semicolons inside literals/comments)
        code_only = _strip_sql_literals_and_comments(clean_sql)
        sql_without_trailing = code_only.rstrip(";\t\r\n ")
        if ";" in sql_without_trailing:
            logger.warning("Multiple SQL statements rejected in query_readonly (zid=%s)", zid)
            raise QuerySecurityError("MUTATION_NOT_ALLOWED", "Chained multiple SQL statements are not permitted.")

        # Upfront rejection of non-read-only SQL statements
        code_trimmed = code_only.strip() or clean_sql
        first_token = code_trimmed.split(None, 1)[0].upper()
        disallowed_tokens = {
            "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE",
            "ATTACH", "DETACH", "REPLACE", "TRUNCATE", "VACUUM", "REINDEX",
            "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE",
        }
        if first_token in disallowed_tokens:
            logger.warning("Mutating SQL statement rejected in query_readonly (zid=%s, op=%s)", zid, first_token)
            raise QuerySecurityError("MUTATION_NOT_ALLOWED", f"Statement type '{first_token}' is not permitted in read-only runner.")

        def authorizer(action: int, arg1: Optional[str], arg2: Optional[str], db_name: Optional[str], trigger_name: Optional[str]) -> int:
            allowed_actions = {
                sqlite3.SQLITE_SELECT,
                sqlite3.SQLITE_READ,
                sqlite3.SQLITE_FUNCTION,
            }
            if action in allowed_actions:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_PRAGMA:
                pragma_name = (arg1 or "").lower()
                if pragma_name == "query_only":
                    return sqlite3.SQLITE_OK if arg2 is None else sqlite3.SQLITE_DENY
                if pragma_name in ("table_info", "table_list", "database_list"):
                    return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        start_t = time.perf_counter()
        conn = None
        try:
            conn = sqlite3.connect(
                self.db_path.as_uri() + "?mode=ro",
                uri=True,
                timeout=self.busy_timeout_ms / 1000.0,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row

            cursor = conn.cursor()
            cursor.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)};")
            cursor.execute("PRAGMA query_only = ON;")
            conn.set_authorizer(authorizer)

            cursor.execute(clean_sql, params)
            rows = cursor.fetchall()
            result = [dict(r) for r in rows]
            cursor.close()

            duration_ms = (time.perf_counter() - start_t) * 1000.0
            logger.debug("Executed read-only query (zid=%s, rows=%d, duration_ms=%.2f)", zid, len(result), duration_ms)
            return result

        except (sqlite3.DatabaseError, sqlite3.OperationalError) as e:
            duration_ms = (time.perf_counter() - start_t) * 1000.0
            err_msg = str(e)
            logger.warning("Read-only query failed/denied (zid=%s, duration_ms=%.2f): %s", zid, duration_ms, err_msg)
            if "not authorized" in err_msg.lower() or "attempt to write a readonly database" in err_msg.lower() or "readonly" in err_msg.lower():
                raise QuerySecurityError("MUTATION_NOT_ALLOWED", f"SQL operation not permitted in read-only runner: {err_msg}")
            raise QueryExecutionError("QUERY_FAILED", f"Query execution failed: {err_msg}")

        except Exception as e:
            duration_ms = (time.perf_counter() - start_t) * 1000.0
            logger.warning("Unexpected error during read-only query (zid=%s, duration_ms=%.2f): %s", zid, duration_ms, e)
            raise
        finally:
            if conn is not None:
                conn.close()

    def reset(self, force: bool = False, zid: Optional[str] = None) -> Dict[str, Any]:
        """
        Safely removes database and associated WAL/SHM sidecars for clean test teardown.
        Requires force=True.
        """
        if self.read_only:
            raise QuerySecurityError("MUTATION_NOT_ALLOWED", "Cannot reset a read-only database instance.")
        if not force:
            raise QuerySecurityError("INVALID_STATE", "Database reset requires --force flag.")

        start_t = time.perf_counter()
        unlinked = []
        for target in (self.db_path, self.wal_path, self.shm_path):
            if target.exists():
                try:
                    size = target.stat().st_size
                    target.unlink()
                    unlinked.append({"file": target.name, "size_bytes": size})
                except Exception as e:
                    self.logger.log("ERROR", f"Failed unlinking {target.name}: {e}", zid=zid)
                    raise

        duration_ms = (time.perf_counter() - start_t) * 1000.0
        self.logger.log(
            "WARN",
            f"Reset database at {self.db_path}",
            zid=zid,
            duration_ms=duration_ms,
            details={"unlinked": unlinked},
        )
        return {
            "ok": True,
            "message": f"Database at {self.db_path} has been reset.",
            "unlinked": unlinked,
        }

    # ---------------------------------------------------------------------------
    # Normalized CRUD Helpers: Sessions
    # ---------------------------------------------------------------------------
    @staticmethod
    def _assert_session_not_trashed(conn: KardenwortConnection, session_zid: str) -> None:
        row = conn.execute("SELECT deleted_at FROM sessions WHERE zid = ?;", (session_zid,)).fetchone()
        if row is not None and row[0] is not None:
            raise QuerySecurityError(
                "ROW_STALE",
                f"Session '{session_zid}' is in Trash and cannot be modified; restore it explicitly first.",
            )

    @staticmethod
    def _assert_word_owner_not_trashed(conn: KardenwortConnection, word_id: int) -> None:
        row = conn.execute(
            "SELECT s.zid, s.deleted_at FROM words w JOIN sessions s ON s.zid = w.session_zid WHERE w.id = ?;",
            (word_id,),
        ).fetchone()
        if row is not None and row[1] is not None:
            raise QuerySecurityError(
                "ROW_STALE",
                f"Session '{row[0]}' is in Trash and cannot be modified; restore it explicitly first.",
            )

    def insert_session(self, session: Dict[str, Any], zid: Optional[str] = None) -> str:
        """
        Inserts or updates an active session record without reviving soft-deleted sessions.
        """
        session_zid = session["zid"]
        slug = session.get("slug", "")
        source_lang = session.get("source_language", "")
        target_lang = session.get("target_language", "")
        text_mode = session.get("text_mode", "single")
        source_raw_text = session.get("source_raw_text", "")
        synthesized_project_id = session.get("synthesized_project_id")
        created_at = session.get("created_at") or datetime.now(timezone.utc).isoformat()
        updated_at = session.get("updated_at") or datetime.now(timezone.utc).isoformat()

        with self.get_connection(zid=zid) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self._assert_session_not_trashed(conn, session_zid)
            conn.execute(
                """
                INSERT INTO sessions (
                    zid, slug, source_language, target_language, text_mode,
                    source_raw_text, synthesized_project_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(zid) DO UPDATE SET
                    slug = excluded.slug,
                    source_language = excluded.source_language,
                    target_language = excluded.target_language,
                    text_mode = excluded.text_mode,
                    source_raw_text = excluded.source_raw_text,
                    synthesized_project_id = COALESCE(excluded.synthesized_project_id, sessions.synthesized_project_id),
                    updated_at = excluded.updated_at;
                """,
                (session_zid, slug, source_lang, target_lang, text_mode, source_raw_text, synthesized_project_id, created_at, updated_at),
            )
        return session_zid

    def get_session(
        self, session_zid: str, include_deleted: bool = False, zid: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Fetches a single session record by ZID. Excludes soft-deleted sessions unless include_deleted=True.
        """
        sql = "SELECT * FROM sessions WHERE zid = ?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        sql += ";"
        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (session_zid,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def list_sessions(
        self,
        limit: Optional[int] = None,
        offset: int = 0,
        include_deleted: bool = False,
        include_synthesized: bool = False,
        zid: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Returns a list of sessions ordered by created_at DESC.
        """
        conditions: List[str] = []
        if not include_deleted:
            conditions.append("deleted_at IS NULL")
        if not include_synthesized:
            conditions.append("synthesized_project_id IS NULL")
        where_clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"SELECT * FROM sessions{where_clause} ORDER BY created_at DESC"
        params: List[Any] = []
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return [dict(r) for r in cursor.fetchall()]

    def update_session(self, session_zid: str, updates: Dict[str, Any], zid: Optional[str] = None) -> bool:
        """
        Updates fields of an existing active session record. Never clears deleted_at.
        """
        if not updates:
            return False

        allowed_cols = {"slug", "source_language", "target_language", "text_mode", "source_raw_text", "updated_at"}
        valid_updates = {k: v for k, v in updates.items() if k in allowed_cols}
        if not valid_updates:
            return False
        if "updated_at" not in valid_updates:
            valid_updates["updated_at"] = datetime.now(timezone.utc).isoformat()

        set_clauses = [f"{col} = ?" for col in valid_updates.keys()]
        values = list(valid_updates.values())
        values.append(session_zid)

        sql = f"UPDATE sessions SET {', '.join(set_clauses)} WHERE zid = ? AND deleted_at IS NULL;"
        with self.get_connection(zid=zid) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self._assert_session_not_trashed(conn, session_zid)
            cursor = conn.cursor()
            cursor.execute(sql, values)
            return cursor.rowcount > 0

    def set_worker_status(
        self,
        session_zid: str,
        status: str,
        started_at: Optional[Union[str, datetime]] = None,
        finished_at: Optional[Union[str, datetime]] = None,
        zid: Optional[str] = None,
        connection=None,
    ) -> bool:
        """
        Updates worker lifecycle status and timestamps on an active session record.
        """
        target_zid = session_zid or zid
        if not target_zid:
            return False

        updates: Dict[str, Any] = {"worker_status": status}
        if started_at is not None:
            updates["worker_started_at"] = started_at.isoformat() if isinstance(started_at, datetime) else str(started_at)
        if finished_at is not None:
            updates["worker_finished_at"] = finished_at.isoformat() if isinstance(finished_at, datetime) else str(finished_at)

        now_iso = datetime.now(timezone.utc).isoformat()
        updates["updated_at"] = now_iso

        set_clauses = [f"{col} = ?" for col in updates.keys()]
        values = list(updates.values())
        values.append(target_zid)

        sql = f"UPDATE sessions SET {', '.join(set_clauses)} WHERE zid = ? AND deleted_at IS NULL;"
        with (nullcontext(connection) if connection is not None else self.get_connection(zid=zid or target_zid)) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, values)
            return cursor.rowcount > 0

    def update_worker_heartbeat(
        self,
        session_zid: str,
        heartbeat_at: Optional[Union[str, datetime]] = None,
        zid: Optional[str] = None,
    ) -> bool:
        """
        Updates worker_heartbeat_at timestamp for an active session without touching other columns.
        """
        target_zid = session_zid or zid
        if not target_zid:
            return False

        if heartbeat_at is None:
            now_iso = datetime.now(timezone.utc).isoformat()
        else:
            now_iso = heartbeat_at.isoformat() if isinstance(heartbeat_at, datetime) else str(heartbeat_at)

        sql = "UPDATE sessions SET worker_heartbeat_at = ? WHERE zid = ? AND deleted_at IS NULL;"
        with self.get_connection(zid=zid or target_zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (now_iso, target_zid))
            return cursor.rowcount > 0

    def get_worker_status(
        self,
        session_zid: str,
        zid: Optional[str] = None,
    ) -> Dict[str, Optional[str]]:
        """
        Fetches worker lifecycle status and timestamps for a session.
        Returns a dict with keys: worker_status, worker_started_at, worker_heartbeat_at, worker_finished_at.
        Returns all-None dict if session is not found or if worker columns do not exist.
        """
        target_zid = session_zid or zid
        default_res: Dict[str, Optional[str]] = {
            "worker_status": None,
            "worker_started_at": None,
            "worker_heartbeat_at": None,
            "worker_finished_at": None,
        }
        if not target_zid:
            return default_res

        sql = "SELECT worker_status, worker_started_at, worker_heartbeat_at, worker_finished_at FROM sessions WHERE zid = ?;"
        try:
            with self.get_connection(read_only=True, zid=zid or target_zid) as conn:
                cursor = conn.cursor()
                cursor.execute(sql, (target_zid,))
                row = cursor.fetchone()
                if row:
                    return {
                        "worker_status": row[0],
                        "worker_started_at": row[1],
                        "worker_heartbeat_at": row[2],
                        "worker_finished_at": row[3],
                    }
                return default_res
        except sqlite3.OperationalError:
            return default_res

    def list_sessions_with_counts(
        self,
        limit: Optional[int] = None,
        offset: int = 0,
        include_deleted: bool = False,
        include_synthesized: bool = False,
        zid: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Returns a list of sessions with token count and sentence count ordered by created_at DESC.
        """
        conditions: List[str] = []
        if not include_deleted:
            conditions.append("s.deleted_at IS NULL")
        if not include_synthesized:
            conditions.append("s.synthesized_project_id IS NULL")
        filter_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"""
            SELECT
                s.zid,
                s.slug,
                s.source_language,
                s.target_language,
                s.text_mode,
                s.source_raw_text,
                s.created_at,
                s.updated_at,
                s.deleted_at,
                (SELECT COUNT(*) FROM words w WHERE w.session_zid = s.zid) as token_count,
                (SELECT COUNT(*) FROM sentences sn WHERE sn.session_zid = s.zid) as sentence_count
            FROM sessions s
            {filter_clause}
            ORDER BY s.created_at DESC
        """
        params: List[Any] = []
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return [dict(r) for r in cursor.fetchall()]

    _ACTIVE_PROJECT_LINK_SQL = (
        "EXISTS (SELECT 1 FROM project_sessions ps "
        "JOIN projects p ON p.id = ps.project_id "
        "WHERE ps.session_zid = s.zid AND p.deleted_at IS NULL)"
    )
    _ACTIVE_SPECIFIC_PROJECT_LINK_SQL = (
        "EXISTS (SELECT 1 FROM project_sessions ps "
        "JOIN projects p ON p.id = ps.project_id "
        "WHERE ps.session_zid = s.zid AND ps.project_id = ? AND p.deleted_at IS NULL)"
    )

    @classmethod
    def _build_session_filter_where(
        cls,
        *,
        query: Any = None,
        language: Any = None,
        assigned: Any = None,
        project_id: Any = None,
        excluded_zids: Any = None,
        include_deleted: bool = False,
        include_synthesized: bool = False,
        strict_mutation: bool = False,
    ) -> Tuple[str, List[Any]]:
        try:
            filt = normalize_session_filter(
                query=query,
                language=language,
                assigned=assigned,
                project_id=project_id,
                strict_mutation=strict_mutation,
            )
            clean_excluded = (
                parse_session_id_list(excluded_zids, "excluded_zids", allow_empty=True, require_list=False)
                if excluded_zids is not None
                else ()
            )
        except AdminContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err

        conditions: List[str] = []
        params: List[Any] = []
        if not include_deleted:
            conditions.append("s.deleted_at IS NULL")
        if not include_synthesized:
            conditions.append("s.synthesized_project_id IS NULL")
        if filt.query is not None:
            conditions.append(
                "(kw_contains_ci(s.zid, ?) OR kw_contains_ci(s.slug, ?) OR kw_contains_ci(s.source_raw_text, ?))"
            )
            params.extend([filt.query, filt.query, filt.query])
        if filt.language is not None:
            conditions.append("s.source_language = ?")
            params.append(filt.language)
        if filt.project_id is not None:
            conditions.append(cls._ACTIVE_SPECIFIC_PROJECT_LINK_SQL)
            params.append(filt.project_id)
        if filt.assigned is True:
            conditions.append(cls._ACTIVE_PROJECT_LINK_SQL)
        elif filt.assigned is False:
            conditions.append(f"NOT {cls._ACTIVE_PROJECT_LINK_SQL}")
        if clean_excluded:
            placeholders = ",".join(["?"] * len(clean_excluded))
            conditions.append(f"s.zid NOT IN ({placeholders})")
            params.extend(clean_excluded)
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return where_clause, params

    @staticmethod
    def _validate_explicit_batch_targets(
        session_zids: Any,
        excluded_zids: Any,
        *,
        has_filters: bool,
    ) -> Tuple[str, ...]:
        if has_filters:
            raise QuerySecurityError(
                "INVALID_PAYLOAD",
                "Cannot combine explicit 'session_zids' with filter parameters",
            )
        try:
            dedup = parse_session_id_list(session_zids, "session_zids", allow_empty=True, require_list=False)
            ex_tuple = (
                parse_session_id_list(excluded_zids, "excluded_zids", allow_empty=True, require_list=False)
                if excluded_zids is not None
                else ()
            )
        except AdminContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err
        ex_set = frozenset(ex_tuple)
        return tuple(z for z in dedup if z not in ex_set)

    @staticmethod
    def _fetch_sessions_page_details(
        cursor: sqlite3.Cursor,
        where_clause: str,
        params: List[Any],
        limit: int,
        offset: int,
    ) -> List[Dict[str, Any]]:
        data_sql = f"""
            SELECT
                s.zid,
                s.slug,
                s.source_language,
                s.target_language,
                s.text_mode,
                s.source_raw_text,
                s.created_at,
                s.updated_at,
                s.deleted_at,
                (SELECT COUNT(*) FROM sentences sn WHERE sn.session_zid = s.zid) AS sentence_count,
                (SELECT COUNT(*) FROM words w WHERE w.session_zid = s.zid) AS word_count
            FROM sessions s
            {where_clause}
            ORDER BY s.created_at DESC
            LIMIT ? OFFSET ?;
        """
        cursor.execute(data_sql, list(params) + [limit, offset])
        sessions = [dict(r) for r in cursor.fetchall()]
        if not sessions:
            return sessions

        session_zids = [s["zid"] for s in sessions]
        placeholders = ",".join(["?"] * len(session_zids))
        proj_sql = f"""
            SELECT ps.session_zid, p.id, p.title, p.slug, p.parent_id
            FROM project_sessions ps
            JOIN projects p ON ps.project_id = p.id
            WHERE ps.session_zid IN ({placeholders}) AND p.deleted_at IS NULL
            ORDER BY p.order_index ASC, p.id ASC;
        """
        cursor.execute(proj_sql, session_zids)
        proj_map: Dict[str, List[Dict[str, Any]]] = {}
        for pr in cursor.fetchall():
            proj_map.setdefault(pr["session_zid"], []).append({
                "id": pr["id"],
                "title": pr["title"],
                "slug": pr["slug"],
                "parent_id": pr["parent_id"],
            })

        sel_sql = f"""
            SELECT session_zid, COUNT(*) AS selected_count FROM (
                SELECT session_zid, sentence_index, token_order
                FROM words
                WHERE session_zid IN ({placeholders}) AND selected = 1
                UNION
                SELECT session_zid, sentence_index, token_order
                FROM overview_selections
                WHERE session_zid IN ({placeholders}) AND selected = 1
            )
            GROUP BY session_zid;
        """
        cursor.execute(sel_sql, session_zids + session_zids)
        sel_map = {r["session_zid"]: r["selected_count"] for r in cursor.fetchall()}

        for s in sessions:
            s["projects"] = proj_map.get(s["zid"], [])
            s["token_count"] = s["word_count"]
            s["selected_count"] = sel_map.get(s["zid"], 0)
        return sessions

    @staticmethod
    def _open_ordered_session_zid_cursor(
        cursor: sqlite3.Cursor,
        where_clause: str,
        params: List[Any],
    ) -> sqlite3.Cursor:
        id_cursor = cursor.connection.cursor()
        id_cursor.row_factory = None
        id_cursor.execute(f"SELECT s.zid FROM sessions s {where_clause} ORDER BY s.zid ASC;", params)
        return id_cursor

    def _compute_snapshot_membership_fingerprint(
        self,
        cursor: sqlite3.Cursor,
        batch_filter: BatchFilter,
        where_clause: str,
        params: List[Any],
    ) -> Tuple[int, str]:
        id_cursor = self._open_ordered_session_zid_cursor(cursor, where_clause, params)
        try:
            return compute_admin_membership_fingerprint_from_ordered_stream(
                batch_filter,
                map(itemgetter(0), id_cursor),
            )
        except OutOfOrderMembershipStreamError:
            zids = self._fetch_ordered_session_zids_list(cursor, where_clause, params)
            return len(zids), compute_admin_membership_fingerprint(batch_filter, zids)
        finally:
            id_cursor.close()

    def _fetch_ordered_session_zids_list(
        self,
        cursor: sqlite3.Cursor,
        where_clause: str,
        params: List[Any],
    ) -> List[str]:
        id_cursor = self._open_ordered_session_zid_cursor(cursor, where_clause, params)
        try:
            return [str(row[0]) for row in id_cursor.fetchall()]
        finally:
            id_cursor.close()

    @staticmethod
    def _iter_ordered_session_zids(
        cursor: sqlite3.Cursor,
        where_clause: str,
        params: List[Any],
        *,
        collect_into: Optional[List[str]] = None,
        tracked_targets: Optional[Set[str]] = None,
    ) -> Generator[str, None, None]:
        id_cursor = cursor.connection.cursor()
        id_cursor.row_factory = None
        try:
            id_cursor.execute(f"SELECT s.zid FROM sessions s {where_clause} ORDER BY s.zid ASC;", params)
            while True:
                batch = id_cursor.fetchmany(2048)
                if not batch:
                    break
                for row in batch:
                    zid = str(row[0])
                    if collect_into is not None:
                        collect_into.append(zid)
                    if tracked_targets:
                        tracked_targets.discard(zid)
                    yield zid
        finally:
            id_cursor.close()

    def _build_session_filter_where_for_filter(
        self,
        batch_filter: BatchFilter,
    ) -> Tuple[str, List[Any]]:
        return self._build_session_filter_where(
            query=batch_filter.query,
            language=batch_filter.language,
            assigned=batch_filter.assigned,
            project_id=batch_filter.project_id,
            excluded_zids=None,
            include_deleted=False,
            include_synthesized=False,
            strict_mutation=False,
        )

    @staticmethod
    def _missing_explicit_targets(
        explicit_targets: Optional[Sequence[str]],
        tracked: Optional[Set[str]],
    ) -> List[str]:
        if not explicit_targets or not tracked:
            return []
        return [z for z in explicit_targets if z in tracked]

    def _verify_membership_stream_in_tx(
        self,
        cursor: sqlite3.Cursor,
        expected_membership: AdminMembershipPrecondition,
        effective_filter: BatchFilter,
        where_clause: str,
        params: List[Any],
        explicit_targets: Optional[Sequence[str]],
    ) -> List[str]:
        collected: Optional[List[str]] = [] if explicit_targets is None else None
        tracked = set(explicit_targets) if explicit_targets else None
        with closing(
            self._iter_ordered_session_zids(
                cursor, where_clause, params, collect_into=collected, tracked_targets=tracked
            )
        ) as stream:
            row_count, actual_fp = compute_admin_membership_fingerprint_from_ordered_stream(
                effective_filter, stream
            )
        ineligible = self._missing_explicit_targets(explicit_targets, tracked)
        verify_admin_membership_digest_result(
            expected_membership, effective_filter, actual_fp, row_count, ineligible_targets=ineligible
        )
        return [] if collected is None else collected

    def _verify_membership_fallback_in_tx(
        self,
        cursor: sqlite3.Cursor,
        expected_membership: AdminMembershipPrecondition,
        effective_filter: BatchFilter,
        where_clause: str,
        params: List[Any],
        explicit_targets: Optional[Sequence[str]],
    ) -> List[str]:
        eligible_zids = self._fetch_ordered_session_zids_list(cursor, where_clause, params)
        verify_admin_membership_match(
            expected_membership, effective_filter, eligible_zids, explicit_targets=explicit_targets
        )
        return [] if explicit_targets is not None else eligible_zids

    def _verify_batch_membership_precondition(
        self,
        cursor: sqlite3.Cursor,
        expected_membership: AdminMembershipPrecondition,
        *,
        target_filter: Optional[BatchFilter] = None,
        explicit_targets: Optional[Sequence[str]] = None,
    ) -> List[str]:
        if target_filter is not None and expected_membership.filter != target_filter:
            raise QueryExecutionError(
                "ROW_STALE",
                "Confirmed filter does not match the current request; refresh and confirm again.",
                details={"reason": "filter_mismatch"},
            )
        effective_filter = expected_membership.filter if target_filter is None else target_filter
        where_clause, params = self._build_session_filter_where_for_filter(effective_filter)
        try:
            return self._verify_membership_stream_in_tx(
                cursor, expected_membership, effective_filter, where_clause, params, explicit_targets
            )
        except OutOfOrderMembershipStreamError:
            try:
                return self._verify_membership_fallback_in_tx(
                    cursor, expected_membership, effective_filter, where_clause, params, explicit_targets
                )
            except AdminContractError as err:
                raise QueryExecutionError(err.error_code, err.message, details=err.details) from err
        except AdminContractError as err:
            raise QueryExecutionError(err.error_code, err.message, details=err.details) from err

    @staticmethod
    def _parse_mutation_filter_and_exclusions(
        query: Any,
        language: Any,
        assigned: Any,
        project_id: Any,
        excluded_zids: Any,
    ) -> Tuple[BatchFilter, Tuple[str, ...]]:
        try:
            batch_filter = normalize_session_filter(
                query=query,
                language=language,
                assigned=assigned,
                project_id=project_id,
                strict_mutation=True,
            )
            excluded = (
                parse_session_id_list(excluded_zids, "excluded_zids", allow_empty=True, require_list=False)
                if excluded_zids is not None
                else ()
            )
        except AdminContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err
        return batch_filter, excluded

    def search_sessions(
        self,
        query: Optional[str] = None,
        language: Optional[str] = None,
        assigned: Optional[Union[bool, str]] = None,
        project_id: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
        include_deleted: bool = False,
        include_synthesized: bool = False,
        zid: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        Retrieves paginated sessions matching search query, language, project_id, and assignment status,
        along with sentence_count, word_count, and linked projects.
        Returns (sessions_list, total_count).
        """
        where_clause, params = self._build_session_filter_where(
            query=query,
            language=language,
            assigned=assigned,
            project_id=project_id,
            include_deleted=include_deleted,
            include_synthesized=include_synthesized,
            strict_mutation=False,
        )

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            total_count = cursor.execute(f"SELECT COUNT(*) FROM sessions s {where_clause};", params).fetchone()[0]
            if total_count == 0:
                return [], 0
            sessions = self._fetch_sessions_page_details(cursor, where_clause, params, limit, offset)
            return sessions, total_count

    def search_sessions_with_membership(
        self,
        query: Optional[str] = None,
        language: Optional[str] = None,
        assigned: Optional[Union[bool, str]] = None,
        project_id: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
        include_deleted: bool = False,
        include_synthesized: bool = False,
        zid: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], int, str]:
        """
        Retrieves paginated sessions plus deterministic membership fingerprint computed from
        the exact same SQLite read snapshot as total_count.
        """
        try:
            batch_filter = normalize_session_filter(
                query=query,
                language=language,
                assigned=assigned,
                project_id=project_id,
                strict_mutation=False,
            )
        except AdminContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err
        where_clause, params = self._build_session_filter_where(
            query=query,
            language=language,
            assigned=assigned,
            project_id=project_id,
            include_deleted=include_deleted,
            include_synthesized=include_synthesized,
            strict_mutation=False,
        )

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            total_count, membership_fp = self._compute_snapshot_membership_fingerprint(
                cursor, batch_filter, where_clause, params
            )
            if total_count == 0:
                return [], 0, membership_fp
            sessions = self._fetch_sessions_page_details(cursor, where_clause, params, limit, offset)
            return sessions, total_count, membership_fp

    @staticmethod
    def _existing_tables(conn: KardenwortConnection, names: Tuple[str, ...]) -> set:
        placeholders = ",".join("?" for _ in names)
        rows = conn.execute(
            f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders});",
            names,
        ).fetchall()
        return {row[0] for row in rows}

    def _cleanup_session_runtime_state(
        self, conn: KardenwortConnection, target_zids: List[str]
    ) -> None:
        if not target_zids:
            return
        tables = self._existing_tables(
            conn,
            (
                "client_view_state",
                "session_provider_state",
                "save_receipts",
                "project_materialization_receipts",
            ),
        )
        params = [(z,) for z in target_zids]
        if "client_view_state" in tables:
            conn.executemany("DELETE FROM client_view_state WHERE session_zid = ?;", params)
        if "session_provider_state" in tables:
            conn.executemany("DELETE FROM session_provider_state WHERE session_zid = ?;", params)
        if "save_receipts" in tables:
            conn.executemany("DELETE FROM save_receipts WHERE session_zid = ?;", params)
        if "project_materialization_receipts" in tables:
            conn.executemany(
                "DELETE FROM project_materialization_receipts WHERE session_zid = ?;",
                params,
            )

    def _purge_orphan_runtime_state_in_conn(self, conn: KardenwortConnection) -> int:
        tables = self._existing_tables(
            conn,
            (
                "client_view_state",
                "session_provider_state",
                "save_receipts",
                "project_materialization_receipts",
            ),
        )
        removed = 0
        if "client_view_state" in tables:
            cur = conn.execute(
                "DELETE FROM client_view_state WHERE NOT EXISTS ("
                "SELECT 1 FROM sessions s WHERE s.zid = client_view_state.session_zid AND s.deleted_at IS NULL);"
            )
            removed += cur.rowcount or 0
        if "session_provider_state" in tables:
            cur = conn.execute(
                "DELETE FROM session_provider_state WHERE NOT EXISTS ("
                "SELECT 1 FROM sessions s WHERE s.zid = session_provider_state.session_zid AND s.deleted_at IS NULL);"
            )
            removed += cur.rowcount or 0
        if "save_receipts" in tables:
            cur = conn.execute(
                "DELETE FROM save_receipts WHERE NOT EXISTS ("
                "SELECT 1 FROM sessions s WHERE s.zid = save_receipts.session_zid AND s.deleted_at IS NULL);"
            )
            removed += cur.rowcount or 0
        if "project_materialization_receipts" in tables:
            cur = conn.execute(
                "DELETE FROM project_materialization_receipts WHERE NOT EXISTS ("
                "SELECT 1 FROM sessions s "
                "WHERE s.zid = project_materialization_receipts.session_zid AND s.deleted_at IS NULL);"
            )
            removed += cur.rowcount or 0
        return removed

    def purge_orphan_runtime_state(self, zid: Optional[str] = None) -> int:
        """Removes orphan client_view_state and session_provider_state rows without active sessions."""
        with self.get_connection(zid=zid) as conn:
            return self._purge_orphan_runtime_state_in_conn(conn)

    def soft_delete_session(self, session_zid: str, zid: Optional[str] = None) -> bool:
        """
        Soft-deletes a session by setting deleted_at to current timestamp.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            targets = [
                row[0]
                for row in conn.execute(
                    "SELECT zid FROM sessions WHERE zid = ? AND deleted_at IS NULL;",
                    (session_zid,),
                ).fetchall()
            ]
            cursor.execute(
                "UPDATE sessions SET deleted_at = ? WHERE zid = ? AND deleted_at IS NULL;",
                (now_iso, session_zid),
            )
            self._cleanup_session_runtime_state(conn, targets)
            return cursor.rowcount > 0

    def _prepare_batch_scope_plan(
        self,
        *,
        session_zids: Optional[List[str]],
        query: Optional[str],
        language: Optional[str],
        assigned: Optional[Union[bool, str]],
        project_id: Optional[int],
        excluded_zids: Optional[List[str]],
        has_precondition: bool,
    ) -> Tuple[Optional[Tuple[str, ...]], Optional[BatchFilter], Set[str], str, List[Any]]:
        if session_zids is not None:
            has_filters = any(v is not None for v in (query, language, assigned, project_id))
            explicit = self._validate_explicit_batch_targets(session_zids, excluded_zids, has_filters=has_filters)
            return explicit, None, set(), "", []
        batch_filter, ex_tuple = self._parse_mutation_filter_and_exclusions(
            query, language, assigned, project_id, excluded_zids
        )
        if has_precondition:
            return None, batch_filter, set(ex_tuple), "", []
        where_clause, query_params = self._build_session_filter_where(
            query=query,
            language=language,
            assigned=assigned,
            project_id=project_id,
            excluded_zids=excluded_zids,
            include_deleted=False,
            include_synthesized=False,
            strict_mutation=True,
        )
        return None, batch_filter, set(ex_tuple), where_clause, query_params

    def _resolve_preconditioned_targets_in_tx(
        self,
        cursor: sqlite3.Cursor,
        *,
        explicit_targets: Optional[Tuple[str, ...]],
        batch_filter: Optional[BatchFilter],
        excluded_set: Set[str],
        expected_membership: AdminMembershipPrecondition,
    ) -> List[str]:
        if explicit_targets is not None:
            self._verify_batch_membership_precondition(
                cursor, expected_membership, explicit_targets=explicit_targets
            )
            return list(explicit_targets)
        full_zids = self._verify_batch_membership_precondition(
            cursor, expected_membership, target_filter=batch_filter
        )
        return [z for z in full_zids if z not in excluded_set]

    def _resolve_delete_targets_in_tx(
        self,
        cursor: sqlite3.Cursor,
        *,
        explicit_targets: Optional[Tuple[str, ...]],
        batch_filter: Optional[BatchFilter],
        excluded_set: Set[str],
        where_clause: str,
        query_params: List[Any],
        expected_membership: Optional[AdminMembershipPrecondition],
    ) -> List[str]:
        if expected_membership is not None:
            return self._resolve_preconditioned_targets_in_tx(
                cursor,
                explicit_targets=explicit_targets,
                batch_filter=batch_filter,
                excluded_set=excluded_set,
                expected_membership=expected_membership,
            )
        if explicit_targets is None:
            rows = cursor.execute(f"SELECT s.zid FROM sessions s {where_clause};", query_params).fetchall()
            return [row[0] for row in rows]
        placeholders = ",".join(["?"] * len(explicit_targets))
        active_set = {
            row[0]
            for row in cursor.execute(
                f"SELECT zid FROM sessions WHERE zid IN ({placeholders}) AND deleted_at IS NULL;",
                list(explicit_targets),
            ).fetchall()
        }
        return [z for z in explicit_targets if z in active_set]

    def soft_delete_sessions_batch_returning(
        self,
        session_zids: Optional[List[str]] = None,
        query: Optional[str] = None,
        language: Optional[str] = None,
        assigned: Optional[Union[bool, str]] = None,
        project_id: Optional[int] = None,
        excluded_zids: Optional[List[str]] = None,
        zid: Optional[str] = None,
        expected_membership: Optional[AdminMembershipPrecondition] = None,
    ) -> List[str]:
        """
        Soft-deletes multiple sessions in a single transaction and returns the exact
        list of session ZIDs transitioned from active to soft-deleted.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        explicit_targets, batch_filter, excluded_set, where_clause, query_params = self._prepare_batch_scope_plan(
            session_zids=session_zids,
            query=query,
            language=language,
            assigned=assigned,
            project_id=project_id,
            excluded_zids=excluded_zids,
            has_precondition=(expected_membership is not None),
        )
        if explicit_targets == () and expected_membership is None:
            return []

        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            targets = self._resolve_delete_targets_in_tx(
                cursor,
                explicit_targets=explicit_targets,
                batch_filter=batch_filter,
                excluded_set=excluded_set,
                where_clause=where_clause,
                query_params=query_params,
                expected_membership=expected_membership,
            )
            if not targets:
                return []
            cursor.executemany(
                "UPDATE sessions SET deleted_at = ? WHERE zid = ? AND deleted_at IS NULL;",
                [(now_iso, z) for z in targets],
            )
            self._cleanup_session_runtime_state(conn, targets)
            return targets

    def soft_delete_sessions_batch(
        self,
        session_zids: Optional[List[str]] = None,
        query: Optional[str] = None,
        language: Optional[str] = None,
        assigned: Optional[Union[bool, str]] = None,
        project_id: Optional[int] = None,
        excluded_zids: Optional[List[str]] = None,
        zid: Optional[str] = None,
    ) -> int:
        """
        Soft-deletes multiple sessions in a single batch operation by setting deleted_at.
        Returns the number of affected sessions.
        """
        return len(self.soft_delete_sessions_batch_returning(
            session_zids=session_zids,
            query=query,
            language=language,
            assigned=assigned,
            project_id=project_id,
            excluded_zids=excluded_zids,
            zid=zid,
        ))

    def restore_session(self, session_zid: str, zid: Optional[str] = None) -> bool:
        """
        Restores a soft-deleted session by resetting deleted_at to NULL.
        """
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE sessions SET deleted_at = NULL WHERE zid = ? AND deleted_at IS NOT NULL;",
                (session_zid,),
            )
            return cursor.rowcount > 0

    def get_deleted_sessions(
        self, limit: Optional[int] = None, offset: int = 0, zid: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Retrieves all soft-deleted user sessions (excluding internal synthesized project snapshots).
        """
        sql = "SELECT * FROM sessions WHERE deleted_at IS NOT NULL AND synthesized_project_id IS NULL ORDER BY deleted_at DESC"
        params: List[Any] = []
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return [dict(r) for r in cursor.fetchall()]

    def purge_deleted_sessions_returning(
        self, older_than_days: Optional[float] = None, zid: Optional[str] = None
    ) -> List[str]:
        """
        Permanently hard-deletes soft-deleted sessions and returns the exact purged ZIDs.
        """
        where_clause = "WHERE deleted_at IS NOT NULL"
        params: List[Any] = []
        if older_than_days is not None:
            where_clause += " AND (julianday('now') - julianday(deleted_at)) > ?"
            params.append(older_than_days)
        sql = f"DELETE FROM sessions {where_clause} RETURNING zid;"

        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            targets = [row[0] for row in cursor.execute(sql, params).fetchall()]
            self._cleanup_session_runtime_state(conn, targets)
            self._purge_orphan_runtime_state_in_conn(conn)
            return targets

    def purge_deleted_sessions(
        self, older_than_days: Optional[float] = None, zid: Optional[str] = None
    ) -> int:
        """
        Permanently hard-deletes soft-deleted sessions (and cascades to sentences/words).
        """
        return len(self.purge_deleted_sessions_returning(older_than_days=older_than_days, zid=zid))

    def delete_session(self, session_zid: str, zid: Optional[str] = None) -> bool:
        """
        Deletes a session by ZID. Associated sentences and words are cascade deleted.
        """
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            targets = [row[0] for row in conn.execute("SELECT zid FROM sessions WHERE zid = ?;", (session_zid,)).fetchall()]
            cursor.execute("DELETE FROM sessions WHERE zid = ?;", (session_zid,))
            self._cleanup_session_runtime_state(conn, targets)
            return cursor.rowcount > 0

    def cleanup_db(self, older_than_days: float, zid: Optional[str] = None) -> int:
        """
        Deletes sessions older than specified number of days (cascades to sentences and words).
        """
        where_clause = "WHERE (julianday('now') - julianday(created_at)) > ?"
        sql = f"DELETE FROM sessions {where_clause} RETURNING zid;"
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            targets = [row[0] for row in cursor.execute(sql, (older_than_days,)).fetchall()]
            self._cleanup_session_runtime_state(conn, targets)
            self._purge_orphan_runtime_state_in_conn(conn)
            return len(targets)

    def vacuum(self, zid: Optional[str] = None) -> bool:
        """
        Executes VACUUM and PRAGMA optimize on the database to defragment,
        reclaim free pages, and optimize SQLite query planner statistics.
        """
        t0 = time.perf_counter()
        conn = self.get_connection(read_only=False, zid=zid)
        try:
            conn.isolation_level = None
            conn.execute("VACUUM;")
            conn.execute("PRAGMA optimize;")
            dur_ms = (time.perf_counter() - t0) * 1000.0
            self.logger.log("INFO", "Database VACUUM and PRAGMA optimize completed", zid=zid, duration_ms=dur_ms)
            return True
        finally:
            conn.close()

    @staticmethod
    def _normalize_snapshot_zid(zid: Optional[str]) -> str:
        if zid is not None:
            m = re.match(r"^(\d{14})(?:-\d+)?$", str(zid).strip())
            if m:
                return m.group(1)
        return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")

    def backup_snapshot(
        self, backup_dir: Optional[Path] = None, zid: Optional[str] = None
    ) -> Path:
        """
        Creates a consistent, non-blocking physical binary snapshot of the database
        into backup_dir/YYYYMMDDHHMMSS-kardenwort.db using SQLite's native backup API.
        """
        if not backup_dir:
            backup_dir = self.db_path.parent / "backup"
        backup_dir.mkdir(parents=True, exist_ok=True)

        snapshot_zid = self._normalize_snapshot_zid(zid)
        target_path = backup_dir / f"{snapshot_zid}-kardenwort.db"

        t0 = time.perf_counter()
        source_conn = self.get_connection(read_only=True, zid=zid)
        try:
            target_conn = sqlite3.connect(str(target_path))
            try:
                source_conn.backup(target_conn)
            finally:
                target_conn.close()
        finally:
            source_conn.close()

        dur_ms = (time.perf_counter() - t0) * 1000.0
        size_bytes = target_path.stat().st_size if target_path.exists() else 0
        self.logger.log(
            "INFO",
            f"Physical backup snapshot created at {target_path.name}",
            zid=zid,
            duration_ms=dur_ms,
            details={"path": str(target_path), "bytes": size_bytes}
        )
        return target_path

    def get_sql_dump(self, zid: Optional[str] = None) -> str:
        """
        Generates a logical SQL dump (DDL + INSERT statements) of the database.
        """
        source_conn = self.get_connection(read_only=True, zid=zid)
        try:
            return "\n".join(source_conn.iterdump()) + "\n"
        finally:
            source_conn.close()

    def get_telemetry(self, zid: Optional[str] = None) -> Dict[str, Any]:
        """
        Collects comprehensive health and storage telemetry metrics.
        """
        db_stat = self.get_status(zid=zid)
        integrity = self.check_integrity(zid=zid)

        if not db_stat.get("exists", False):
            return {
                "size_bytes": 0,
                "wal_size_bytes": db_stat.get("wal_size_bytes", 0),
                "shm_size_bytes": db_stat.get("shm_size_bytes", 0),
                "schema_version": 0,
                "integrity_ok": integrity.get("ok", True),
                "active_sessions": 0,
                "deleted_sessions": 0,
                "total_projects": 0,
                "root_projects": 0,
                "deleted_projects": 0,
                "total_sentences": 0,
                "total_words": 0,
            }

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM sessions WHERE deleted_at IS NULL AND synthesized_project_id IS NULL;")
            active_sessions = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM sessions WHERE deleted_at IS NOT NULL AND synthesized_project_id IS NULL;")
            deleted_sessions = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM projects WHERE deleted_at IS NULL;")
            total_projects = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM projects WHERE parent_id IS NULL AND deleted_at IS NULL;")
            root_projects = cursor.fetchone()[0]

            cursor.execute("SELECT COUNT(*) FROM projects WHERE deleted_at IS NOT NULL;")
            deleted_projects = cursor.fetchone()[0]

            cursor.execute(
                "SELECT COUNT(*) FROM sentences snt JOIN sessions s ON snt.session_zid = s.zid "
                "WHERE s.synthesized_project_id IS NULL;"
            )
            total_sentences = cursor.fetchone()[0]

            cursor.execute(
                "SELECT COUNT(*) FROM words w JOIN sessions s ON w.session_zid = s.zid "
                "WHERE s.synthesized_project_id IS NULL;"
            )
            total_words = cursor.fetchone()[0]

        return {
            "size_bytes": db_stat.get("size_bytes", 0),
            "wal_size_bytes": db_stat.get("wal_size_bytes", 0),
            "shm_size_bytes": db_stat.get("shm_size_bytes", 0),
            "schema_version": db_stat.get("schema_version", 0),
            "integrity_ok": integrity.get("ok", False),
            "active_sessions": active_sessions,
            "deleted_sessions": deleted_sessions,
            "total_projects": total_projects,
            "root_projects": root_projects,
            "deleted_projects": deleted_projects,
            "total_sentences": total_sentences,
            "total_words": total_words,
        }

    # ---------------------------------------------------------------------------
    # Normalized CRUD & Tree Primitives: Projects & Hierarchies
    # ---------------------------------------------------------------------------
    @staticmethod
    def _load_active_project_parents(cursor: sqlite3.Cursor) -> Dict[int, Optional[int]]:
        rows = cursor.execute("SELECT id, parent_id FROM projects WHERE deleted_at IS NULL;").fetchall()
        return {int(r["id"]): r["parent_id"] for r in rows}

    @staticmethod
    def _require_active_project(cursor: sqlite3.Cursor, project_id: int) -> None:
        row = cursor.execute(
            "SELECT id, deleted_at FROM projects WHERE id = ?;",
            (project_id,),
        ).fetchone()
        if row is None or row["deleted_at"] is not None:
            raise QuerySecurityError(
                "INVALID_PAYLOAD",
                f"Target project {project_id} does not exist or is in Trash.",
            )

    @staticmethod
    def _validate_link_target_sessions(cursor: sqlite3.Cursor, targets: Sequence[str]) -> None:
        placeholders = ",".join(["?"] * len(targets))
        rows = cursor.execute(
            f"SELECT zid, deleted_at, synthesized_project_id FROM sessions WHERE zid IN ({placeholders});",
            list(targets),
        ).fetchall()
        by_zid = {str(r["zid"]): r for r in rows}
        missing = [z for z in targets if z not in by_zid]
        if missing:
            raise QuerySecurityError(
                "INVALID_PAYLOAD",
                f"Cannot link missing session(s): {', '.join(missing)}.",
            )
        trashed = [z for z in targets if by_zid[z]["deleted_at"] is not None]
        if trashed:
            raise QuerySecurityError(
                "INVALID_PAYLOAD",
                f"Cannot link trashed session(s): {', '.join(trashed)}.",
            )
        synth = [z for z in targets if by_zid[z]["synthesized_project_id"] is not None]
        if synth:
            raise QuerySecurityError(
                "INVALID_STATE",
                f"Cannot link synthesized project session(s) ({', '.join(synth)}) into a project tree.",
            )

    def create_project(
        self,
        title: str,
        slug: Optional[str] = None,
        parent_id: Optional[int] = None,
        description: str = "",
        order_index: Optional[int] = None,
        zid: Optional[str] = None,
    ) -> int:
        """
        Creates a new project node in the hierarchy.
        """
        clean_title = (title or "").strip() if isinstance(title, str) else ""
        if not clean_title:
            raise QuerySecurityError("INVALID_STATE", "Project title cannot be empty.")

        clean_slug = _resolve_create_project_slug(slug, clean_title)

        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            if parent_id is not None:
                active_parents = self._load_active_project_parents(cursor)
                try:
                    validate_project_parent_assignment(active_parents, None, parent_id)
                except AdminContractError as err:
                    raise QuerySecurityError(err.error_code, err.message) from err
            if order_index is None:
                if parent_id is None:
                    cursor.execute("SELECT COALESCE(MAX(order_index) + 1, 0) FROM projects WHERE parent_id IS NULL AND deleted_at IS NULL;")
                else:
                    cursor.execute("SELECT COALESCE(MAX(order_index) + 1, 0) FROM projects WHERE parent_id = ? AND deleted_at IS NULL;", (parent_id,))
                calc_order = cursor.fetchone()[0]
            else:
                calc_order = int(order_index)

            now_iso = datetime.now(timezone.utc).isoformat()
            cursor.execute(
                """
                INSERT INTO projects (parent_id, title, slug, description, order_index, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (parent_id, clean_title, clean_slug, description or "", calc_order, now_iso, now_iso),
            )
            return cursor.lastrowid

    def get_project(
        self,
        project_id: int,
        include_deleted: bool = False,
        zid: Optional[str] = None,
        *,
        connection=None,
    ) -> Optional[Dict[str, Any]]:
        """
        Fetches a project record by ID.
        """
        sql = "SELECT * FROM projects WHERE id = ?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        sql += ";"
        with (nullcontext(connection) if connection is not None else self.get_connection(read_only=True, zid=zid)) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (project_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def list_projects(
        self,
        parent_id: Optional[Union[int, str]] = "all",
        include_deleted: bool = False,
        zid: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Lists projects filtered by parent_id and soft-deletion status.
        parent_id="all" returns all projects.
        parent_id=None returns only root projects.
        parent_id=int returns children of specified project.
        """
        conditions = []
        params: List[Any] = []

        if not include_deleted:
            conditions.append("deleted_at IS NULL")

        if parent_id != "all":
            if parent_id is None:
                conditions.append("parent_id IS NULL")
            else:
                conditions.append("parent_id = ?")
                params.append(parent_id)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        sql = f"SELECT * FROM projects {where_clause} ORDER BY order_index ASC, id ASC;"

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return [dict(r) for r in cursor.fetchall()]

    def update_project(
        self, project_id: int, updates: Dict[str, Any], zid: Optional[str] = None
    ) -> bool:
        """
        Updates fields of an existing project record, atomically validating parent hierarchy under write lock.
        """
        if not updates:
            return False

        allowed_cols = {"parent_id", "title", "slug", "description", "order_index", "updated_at", "deleted_at"}
        valid_updates = {k: v for k, v in updates.items() if k in allowed_cols}
        if not valid_updates:
            return False
        if "title" in valid_updates:
            raw_title = valid_updates["title"]
            if not isinstance(raw_title, str) or not raw_title.strip():
                raise QuerySecurityError("INVALID_PAYLOAD", "Project title cannot be empty.")
        if "slug" in valid_updates:
            valid_updates["slug"] = _validate_project_update_slug(valid_updates["slug"])
        if "updated_at" not in valid_updates:
            valid_updates["updated_at"] = datetime.now(timezone.utc).isoformat()

        set_clauses = [f"{col} = ?" for col in valid_updates.keys()]
        values = list(valid_updates.values())
        values.append(project_id)

        sql = f"UPDATE projects SET {', '.join(set_clauses)} WHERE id = ?;"
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            if "parent_id" in valid_updates:
                self._require_active_project(cursor, project_id)
                active_parents = self._load_active_project_parents(cursor)
                try:
                    validate_project_parent_assignment(active_parents, project_id, valid_updates["parent_id"])
                except AdminContractError as err:
                    raise QuerySecurityError(err.error_code, err.message) from err
            cursor.execute(sql, values)
            return cursor.rowcount > 0

    def soft_delete_project(self, project_id: int, zid: Optional[str] = None) -> bool:
        """
        Soft-deletes a project and its validated active descendant subtree (depth <= 100),
        along with any synthesized snapshot sessions belonging to that subtree.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            active_parents = self._load_active_project_parents(cursor)
            try:
                target_ids = plan_and_validate_project_soft_delete(active_parents, project_id)
            except AdminContractError as err:
                raise QueryExecutionError(err.error_code, err.message, details=err.details) from err
            if not target_ids:
                return False

            placeholders = ",".join(["?"] * len(target_ids))
            synth_zids = [
                row[0]
                for row in cursor.execute(
                    f"SELECT zid FROM sessions WHERE synthesized_project_id IN ({placeholders});",
                    target_ids,
                ).fetchall()
            ]
            cursor.execute(
                f"UPDATE sessions SET deleted_at = ? "
                f"WHERE synthesized_project_id IN ({placeholders}) AND deleted_at IS NULL;",
                (now_iso, *target_ids),
            )
            self._cleanup_session_runtime_state(conn, synth_zids)
            cursor.execute(
                f"UPDATE projects SET deleted_at = ? WHERE id IN ({placeholders}) AND deleted_at IS NULL;",
                (now_iso, *target_ids),
            )
            return cursor.rowcount > 0

    def restore_project(
        self, project_id: int, restore_parents: bool = True, zid: Optional[str] = None
    ) -> bool:
        """
        Restores a soft-deleted project and its descendants, and optionally restores parent chain,
        after validating the effective active hierarchy inside the write transaction.
        Hard-deletes stale soft-deleted synthesized snapshots for restored projects so no
        stranded snapshots remain in Trash.
        """
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            rows = cursor.execute("SELECT id, parent_id, deleted_at FROM projects;").fetchall()
            all_projects = {int(r["id"]): (r["parent_id"], r["deleted_at"]) for r in rows}
            try:
                subtree, ancestors = plan_and_validate_project_restore(
                    all_projects, project_id, restore_parents=restore_parents
                )
            except AdminContractError as err:
                raise QuerySecurityError(err.error_code, err.message) from err
            if not subtree:
                return False

            restored_ids = list(dict.fromkeys((*subtree, *ancestors)))
            cursor.executemany(
                "UPDATE projects SET deleted_at = NULL WHERE id = ? AND deleted_at IS NOT NULL;",
                [(pid,) for pid in restored_ids],
            )
            placeholders = ",".join(["?"] * len(restored_ids))
            stale_zids = [
                row[0]
                for row in cursor.execute(
                    f"DELETE FROM sessions WHERE synthesized_project_id IN ({placeholders}) AND deleted_at IS NOT NULL RETURNING zid;",
                    restored_ids,
                ).fetchall()
            ]
            self._cleanup_session_runtime_state(conn, stale_zids)
            return True

    def delete_project(self, project_id: int, zid: Optional[str] = None) -> bool:
        """
        Hard-deletes a project by ID (cascading to children, project_sessions, and synthesized sessions).
        """
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM projects WHERE id = ?;", (project_id,))
            deleted = cursor.rowcount > 0
            synth_zids = [
                row[0]
                for row in cursor.execute(
                    """
                    DELETE FROM sessions
                    WHERE synthesized_project_id IS NOT NULL
                      AND synthesized_project_id NOT IN (SELECT id FROM projects)
                    RETURNING zid;
                    """
                ).fetchall()
            ]
            self._cleanup_session_runtime_state(conn, synth_zids)
            return deleted

    def get_deleted_projects(
        self, limit: Optional[int] = None, offset: int = 0, zid: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Retrieves all soft-deleted projects.
        """
        sql = "SELECT * FROM projects WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC"
        params: List[Any] = []
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return [dict(r) for r in cursor.fetchall()]

    def purge_deleted_projects(
        self, older_than_days: Optional[float] = None, zid: Optional[str] = None
    ) -> int:
        """
        Permanently hard-deletes soft-deleted projects and their synthesized snapshot sessions
        (including cascaded descendant projects and associated runtime state).
        """
        where_clause = "deleted_at IS NOT NULL"
        params: List[Any] = []
        if older_than_days is not None:
            where_clause += " AND (julianday('now') - julianday(deleted_at)) > ?"
            params.append(older_than_days)

        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            before_count = int(cursor.execute("SELECT COUNT(*) FROM projects;").fetchone()[0])
            cursor.execute(f"DELETE FROM projects WHERE {where_clause};", params)
            after_count = int(cursor.execute("SELECT COUNT(*) FROM projects;").fetchone()[0])
            purged_count = before_count - after_count
            orphan_zids = [
                row[0]
                for row in cursor.execute(
                    """
                    DELETE FROM sessions
                    WHERE synthesized_project_id IS NOT NULL
                      AND synthesized_project_id NOT IN (SELECT id FROM projects)
                    RETURNING zid;
                    """
                ).fetchall()
            ]
            self._cleanup_session_runtime_state(conn, orphan_zids)
            return purged_count

    def diagnose_project_hierarchy(
        self,
        include_deleted: bool = False,
        max_depth: int = MAX_PROJECT_HIERARCHY_DEPTH,
        zid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Read-only bounded diagnostic inspection of the project hierarchy.
        Detects cycles, dangling parents, unreachable active components, and excessive depth
        without modifying any records.
        """
        del_clause = "" if include_deleted else "WHERE deleted_at IS NULL"
        sql = f"SELECT * FROM projects {del_clause} ORDER BY order_index ASC, id ASC;"
        with self.get_connection(read_only=True, zid=zid) as conn:
            all_projects = [dict(r) for r in conn.execute(sql).fetchall()]
        return diagnose_project_graph(all_projects, max_depth=max_depth)

    def get_project_path(
        self,
        project_id: int,
        include_deleted: bool = False,
        zid: Optional[str] = None,
        *,
        connection=None,
    ) -> List[Dict[str, Any]]:
        """
        Resolves ancestral path from root to current project node with bounded cycle and
        dangling-parent detection.
        """
        del_clause = "" if include_deleted else "WHERE deleted_at IS NULL"
        sql = f"SELECT id, parent_id, title, slug, description, order_index, created_at, updated_at, deleted_at FROM projects {del_clause};"
        with (nullcontext(connection) if connection is not None else self.get_connection(read_only=True, zid=zid)) as conn:
            rows = conn.execute(sql).fetchall()
            projects_by_id = {int(r["id"]): dict(r) for r in rows}
        try:
            return resolve_project_ancestor_path(
                projects_by_id, project_id, max_depth=MAX_PROJECT_HIERARCHY_DEPTH
            )
        except AdminContractError as err:
            raise QueryExecutionError(err.error_code, err.message, details=err.details) from err

    def get_project_tree(
        self,
        project_id: Optional[int] = None,
        include_deleted: bool = False,
        max_depth: int = MAX_PROJECT_HIERARCHY_DEPTH,
        zid: Optional[str] = None,
        *,
        connection=None,
    ) -> List[Dict[str, Any]]:
        """
        Returns a hierarchical project tree with nested 'children' and linked 'sessions'.
        If project_id is None, validates the full active graph and returns all root projects.
        """
        del_clause = "" if include_deleted else "WHERE deleted_at IS NULL"
        sql = f"SELECT * FROM projects {del_clause} ORDER BY order_index ASC, id ASC;"
        with (nullcontext(connection) if connection is not None else self.get_connection(read_only=True, zid=zid)) as conn:
            cursor = conn.cursor()
            cursor.execute(sql)
            all_projects = [dict(r) for r in cursor.fetchall()]

            sess_del_join = "" if include_deleted else "AND s.deleted_at IS NULL"
            has_overview = "overview_selections" in self._existing_tables(conn, ("overview_selections",))
            ov_union = (
                "UNION SELECT sentence_index, token_order FROM overview_selections "
                "WHERE session_zid = ps.session_zid AND selected = 1"
                if has_overview
                else ""
            )
            ps_sql = f"""
                SELECT ps.project_id, ps.session_zid, ps.order_index, ps.added_at,
                       s.slug, s.source_language, s.target_language, s.text_mode, s.created_at,
                       (
                           SELECT COUNT(*)
                           FROM (
                               SELECT sentence_index, token_order FROM words WHERE session_zid = ps.session_zid AND selected = 1
                               {ov_union}
                           ) w
                       ) AS selected_count
                FROM project_sessions ps
                JOIN sessions s ON ps.session_zid = s.zid {sess_del_join}
                ORDER BY ps.order_index ASC, ps.added_at ASC;
            """
            cursor.execute(ps_sql)
            all_links = [dict(r) for r in cursor.fetchall()]

        project_sessions_map: Dict[int, List[Dict[str, Any]]] = {}
        for link in all_links:
            p_id = link["project_id"]
            project_sessions_map.setdefault(p_id, []).append(link)

        try:
            return build_validated_project_tree(
                all_projects,
                project_sessions_map,
                project_id=project_id,
                max_depth=max_depth,
                supported_depth=MAX_PROJECT_HIERARCHY_DEPTH,
            )
        except AdminContractError as err:
            if err.error_code == "INVALID_PAYLOAD":
                raise QuerySecurityError(err.error_code, err.message) from err
            raise QueryExecutionError(err.error_code, err.message, details=err.details) from err

    # ---------------------------------------------------------------------------
    # Session Linking & Reordering Methods
    # ---------------------------------------------------------------------------
    def link_session_to_project(
        self,
        project_id: int,
        session_zid: str,
        order_index: Optional[int] = None,
        zid: Optional[str] = None,
    ) -> bool:
        """
        Links an active non-synthesized session to an active project node with ordered sequencing.
        """
        try:
            clean_pid = parse_positive_project_id(project_id, "project_id")
            clean_zids = parse_session_id_list([session_zid], "session_zid", allow_empty=False, require_list=False)
        except AdminContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err
        clean_zid = clean_zids[0]

        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            self._require_active_project(cursor, clean_pid)
            self._validate_link_target_sessions(cursor, (clean_zid,))

            if order_index is None:
                existing = cursor.execute(
                    "SELECT 1 FROM project_sessions WHERE project_id = ? AND session_zid = ?;",
                    (clean_pid, clean_zid),
                ).fetchone()
                if existing is not None:
                    return True
                cursor.execute(
                    "SELECT COALESCE(MAX(order_index) + 1, 0) FROM project_sessions WHERE project_id = ?;",
                    (clean_pid,),
                )
                calc_order = cursor.fetchone()[0]
            else:
                calc_order = int(order_index)

            now_iso = datetime.now(timezone.utc).isoformat()
            cursor.execute(
                """
                INSERT INTO project_sessions (project_id, session_zid, order_index, added_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(project_id, session_zid) DO UPDATE SET
                    order_index = excluded.order_index;
                """,
                (clean_pid, clean_zid, calc_order, now_iso),
            )
            return cursor.rowcount > 0

    @classmethod
    def _require_active_project_for_batch(
        cls,
        cursor: sqlite3.Cursor,
        project_id: int,
        *,
        stale_on_missing: bool,
    ) -> None:
        if not stale_on_missing:
            cls._require_active_project(cursor, project_id)
            return
        row = cursor.execute(
            "SELECT id, deleted_at FROM projects WHERE id = ?;",
            (project_id,),
        ).fetchone()
        if row is None or row["deleted_at"] is not None:
            raise QueryExecutionError(
                "ROW_STALE",
                f"Target project {project_id} is no longer active; refresh and confirm again.",
                details={"reason": "stale_project", "project_id": project_id},
            )

    def _resolve_link_targets_in_tx(
        self,
        cursor: sqlite3.Cursor,
        *,
        explicit_targets: Optional[Tuple[str, ...]],
        batch_filter: Optional[BatchFilter],
        excluded_set: Set[str],
        where_clause: str,
        query_params: List[Any],
        expected_membership: Optional[AdminMembershipPrecondition],
    ) -> List[str]:
        if expected_membership is not None:
            return self._resolve_preconditioned_targets_in_tx(
                cursor,
                explicit_targets=explicit_targets,
                batch_filter=batch_filter,
                excluded_set=excluded_set,
                expected_membership=expected_membership,
            )
        if explicit_targets is None:
            cursor.execute(f"SELECT s.zid FROM sessions s {where_clause} ORDER BY s.zid ASC;", query_params)
            return [row[0] for row in cursor.fetchall()]
        if not explicit_targets:
            return []
        self._validate_link_target_sessions(cursor, explicit_targets)
        return list(explicit_targets)

    @staticmethod
    def _insert_new_project_links(
        cursor: sqlite3.Cursor,
        project_id: int,
        targets: Sequence[str],
    ) -> int:
        existing_links = {
            row[0]
            for row in cursor.execute(
                "SELECT session_zid FROM project_sessions WHERE project_id = ?;",
                (project_id,),
            ).fetchall()
        }
        new_targets = [z for z in targets if z not in existing_links]
        if not new_targets:
            return 0
        base_order = cursor.execute(
            "SELECT COALESCE(MAX(order_index) + 1, 0) FROM project_sessions WHERE project_id = ?;",
            (project_id,),
        ).fetchone()[0]
        now_iso = datetime.now(timezone.utc).isoformat()
        cursor.executemany(
            """
            INSERT INTO project_sessions (project_id, session_zid, order_index, added_at)
            VALUES (?, ?, ?, ?);
            """,
            [(project_id, sess_zid, base_order + idx, now_iso) for idx, sess_zid in enumerate(new_targets)],
        )
        return len(new_targets)

    def link_sessions_batch(
        self,
        project_id: int,
        session_zids: Optional[List[str]] = None,
        query: Optional[str] = None,
        language: Optional[str] = None,
        assigned: Optional[Union[bool, str]] = None,
        filter_project_id: Optional[int] = None,
        excluded_zids: Optional[List[str]] = None,
        zid: Optional[str] = None,
        expected_membership: Optional[AdminMembershipPrecondition] = None,
    ) -> int:
        """
        Links multiple active non-synthesized sessions to an active project node in a single atomic transaction.
        Preserves explicit selection order and existing idempotent order on re-link.
        Returns the number of newly linked sessions committed.
        """
        try:
            clean_pid = parse_positive_project_id(project_id, "project_id")
        except AdminContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err

        explicit_targets, batch_filter, excluded_set, where_clause, query_params = self._prepare_batch_scope_plan(
            session_zids=session_zids,
            query=query,
            language=language,
            assigned=assigned,
            project_id=filter_project_id,
            excluded_zids=excluded_zids,
            has_precondition=(expected_membership is not None),
        )

        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            self._require_active_project_for_batch(
                cursor, clean_pid, stale_on_missing=(expected_membership is not None)
            )
            targets = self._resolve_link_targets_in_tx(
                cursor,
                explicit_targets=explicit_targets,
                batch_filter=batch_filter,
                excluded_set=excluded_set,
                where_clause=where_clause,
                query_params=query_params,
                expected_membership=expected_membership,
            )
            if not targets:
                return 0
            return self._insert_new_project_links(cursor, clean_pid, targets)


    def unlink_session_from_project(
        self, project_id: int, session_zid: str, zid: Optional[str] = None
    ) -> bool:
        """
        Unlinks a session from a project node.
        """
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM project_sessions WHERE project_id = ? AND session_zid = ?;",
                (project_id, session_zid),
            )
            return cursor.rowcount > 0

    def reorder_project_sessions(
        self, project_id: int, session_zids: List[str], zid: Optional[str] = None
    ) -> bool:
        """
        Atomically updates the order_index of sessions linked to a project.
        """
        if not session_zids:
            return False
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            for idx, szid in enumerate(session_zids):
                cursor.execute(
                    "UPDATE project_sessions SET order_index = ? WHERE project_id = ? AND session_zid = ?;",
                    (idx, project_id, szid),
                )
            return True

    def get_project_sessions(
        self,
        project_id: int,
        include_deleted_sessions: bool = False,
        zid: Optional[str] = None,
        *,
        connection=None,
    ) -> List[Dict[str, Any]]:
        """
        Returns all sessions linked to a project ordered by order_index ASC, added_at ASC.
        """
        del_join = "" if include_deleted_sessions else "AND s.deleted_at IS NULL"
        sql = f"""
            SELECT ps.project_id, ps.session_zid, ps.order_index, ps.added_at,
                   s.slug, s.source_language, s.target_language, s.text_mode, s.source_raw_text,
                   s.created_at, s.updated_at, s.deleted_at
            FROM project_sessions ps
            JOIN sessions s ON ps.session_zid = s.zid {del_join}
            WHERE ps.project_id = ?
            ORDER BY ps.order_index ASC, ps.added_at ASC;
        """
        with (nullcontext(connection) if connection is not None else self.get_connection(read_only=True, zid=zid)) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (project_id,))
            return [dict(r) for r in cursor.fetchall()]

    def get_project_materialization_receipt(
        self,
        session_zid: str,
        *,
        connection=None,
        zid: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Fetch durable project materialization command proof for session_zid, if present."""
        with (nullcontext(connection) if connection is not None else self.get_connection(read_only=True, zid=zid)) as conn:
            if "project_materialization_receipts" not in self._existing_tables(
                conn, ("project_materialization_receipts",)
            ):
                return None
            row = conn.execute(
                "SELECT session_zid, schema_version, project_id, normalized_language, "
                "enrich_headings, command_digest, created_at "
                "FROM project_materialization_receipts WHERE session_zid = ?;",
                (session_zid,),
            ).fetchone()
            return dict(row) if row is not None else None

    def insert_project_materialization_receipt(
        self,
        *,
        session_zid: str,
        project_id: int,
        normalized_language: str,
        enrich_headings: bool,
        command_digest: str,
        connection,
    ) -> None:
        """Insert durable versioned project materialization receipt inside the caller's transaction."""
        if not isinstance(enrich_headings, bool):
            raise QuerySecurityError("INVALID_PAYLOAD", "enrich_headings must be a boolean.")
        if "project_materialization_receipts" not in self._existing_tables(
            connection, ("project_materialization_receipts",)
        ):
            raise QuerySecurityError(
                "INVALID_STATE",
                "project_materialization_receipts table is missing during project materialization.",
            )
        connection.execute(
            "INSERT INTO project_materialization_receipts "
            "(session_zid, schema_version, project_id, normalized_language, enrich_headings, command_digest) "
            "VALUES (?, 1, ?, ?, ?, ?);",
            (
                session_zid,
                int(project_id),
                str(normalized_language),
                1 if enrich_headings else 0,
                str(command_digest),
            ),
        )

    def insert_overview_selections_in_tx(
        self,
        conn: KardenwortConnection,
        session_zid: str,
        coords: Sequence[Any],
        *,
        require_table: bool = False,
    ) -> None:
        """Insert whole-slot and exact partial Overview selections inside the caller's transaction."""
        try:
            overview_membership.insert_overview_selections(
                conn, session_zid, coords, require_table=require_table
            )
        except overview_membership.OverviewMembershipError as err:
            raise QuerySecurityError(err.error_code, err.message) from err

    def _collect_project_synthesis_session_snapshot(
        self,
        conn: KardenwortConnection,
        session_zid: str,
        has_overview_table: bool = True,
    ) -> Optional[Dict[str, Any]]:
        s_row = conn.execute(
            "SELECT zid, slug, source_language, target_language, text_mode, source_raw_text "
            "FROM sessions WHERE zid = ? AND deleted_at IS NULL;",
            (session_zid,),
        ).fetchone()
        if s_row is None:
            return None
        sents = [
            [
                r["sentence_index"],
                r["sentence_source"],
                r["sentence_destination"],
                r["sentence_destination2"],
                r["sentence_source_ipa"],
                r["sentence_source_audio"],
                r["text_provenance"],
            ]
            for r in conn.execute(
                "SELECT sentence_index, sentence_source, sentence_destination, sentence_destination2, "
                "sentence_source_ipa, sentence_source_audio, text_provenance "
                "FROM sentences WHERE session_zid = ? ORDER BY sentence_index ASC;",
                (session_zid,),
            ).fetchall()
        ]
        words = [
            [
                r["sentence_index"],
                r["token_order"],
                r["quotation"],
                r["inflected_form"],
                r["lemma"],
                r["pos"],
                r["gender"],
                r["morphology"],
                r["ipa"],
                r["word_destination"],
                r["word_destination_inflected"],
                r["selected"],
                r["leitner_box"],
                r["leitner_due"],
                r["deck"],
                r["classification_oxford"],
                r["classification_goethe"],
                r["word_provenance"],
                r["extra_fields"],
            ]
            for r in conn.execute(
                "SELECT sentence_index, token_order, quotation, inflected_form, lemma, pos, gender, "
                "morphology, ipa, word_destination, word_destination_inflected, selected, leitner_box, "
                "leitner_due, deck, classification_oxford, classification_goethe, word_provenance, "
                "extra_fields FROM words WHERE session_zid = ? "
                "ORDER BY sentence_index ASC, token_order ASC, id ASC;",
                (session_zid,),
            ).fetchall()
        ]
        try:
            ov_rows, ov_member_rows = overview_membership.collect_overview_fingerprint_rows(conn, session_zid)
        except overview_membership.OverviewMembershipError as err:
            raise QueryExecutionError(err.error_code, err.message) from err
        return {
            "session": [
                s_row["zid"],
                s_row["slug"],
                s_row["source_language"],
                s_row["target_language"],
                s_row["text_mode"],
                s_row["source_raw_text"],
            ],
            "sentences": sents,
            "words": words,
            "overview_selections": ov_rows,
            "overview_selection_members": ov_member_rows,
        }

    def _load_active_project_subtree(
        self,
        connection,
        project_id: int,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        rows = connection.execute(
            "SELECT id, parent_id, title, slug, description, order_index, created_at, updated_at, deleted_at "
            "FROM projects WHERE deleted_at IS NULL ORDER BY order_index ASC, id ASC;"
        ).fetchall()
        all_projects = [dict(r) for r in rows]
        by_id = {int(p["id"]): p for p in all_projects}
        if int(project_id) not in by_id:
            return [], []
        try:
            ancestors = resolve_project_ancestor_path(by_id, project_id, max_depth=MAX_PROJECT_HIERARCHY_DEPTH)
            trees = build_validated_project_tree(
                all_projects,
                {},
                project_id=project_id,
                max_depth=MAX_PROJECT_HIERARCHY_DEPTH,
                supported_depth=MAX_PROJECT_HIERARCHY_DEPTH,
            )
        except AdminContractError as err:
            raise QueryExecutionError(err.error_code, err.message, details=err.details) from err
        return ancestors, trees

    def _collect_project_node_snapshot(
        self,
        connection,
        node: Dict[str, Any],
        has_overview: bool,
        nodes_payload: List[Dict[str, Any]],
        sessions_payload: Dict[str, Dict[str, Any]],
    ) -> None:
        nid = int(node["id"])
        links = self.get_project_sessions(nid, include_deleted_sessions=False, connection=connection)
        link_items: List[List[Any]] = []
        for lk in links:
            sz = str(lk["session_zid"])
            link_items.append([sz, int(lk["order_index"])])
            if sz not in sessions_payload:
                snap = self._collect_project_synthesis_session_snapshot(connection, sz, has_overview)
                if snap is not None:
                    sessions_payload[sz] = snap
        nodes_payload.append(
            {
                "id": nid,
                "parent_id": node.get("parent_id"),
                "title": node.get("title"),
                "slug": node.get("slug"),
                "order_index": node.get("order_index"),
                "links": link_items,
            }
        )
        for child in node.get("children", []):
            self._collect_project_node_snapshot(connection, child, has_overview, nodes_payload, sessions_payload)

    def compute_project_synthesis_inputs_fingerprint(
        self,
        project_id: int,
        *,
        connection,
    ) -> Optional[str]:
        """Compute canonical SHA-256 fingerprint of active project hierarchy, links, and member content."""
        ancestors, trees = self._load_active_project_subtree(connection, project_id)
        if not trees:
            return None
        has_overview = "overview_selections" in self._existing_tables(connection, ("overview_selections",))
        nodes_payload: List[Dict[str, Any]] = []
        sessions_payload: Dict[str, Dict[str, Any]] = {}
        for root in trees:
            self._collect_project_node_snapshot(connection, root, has_overview, nodes_payload, sessions_payload)
        payload = {
            "v": 1,
            "project_id": int(project_id),
            "ancestors": [[int(a["id"]), a.get("title"), a.get("slug")] for a in ancestors],
            "nodes": nodes_payload,
            "sessions": sessions_payload,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def get_session_projects(
        self,
        session_zid: str,
        include_deleted_projects: bool = False,
        zid: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Returns all projects linked to a session ordered by p.order_index ASC, p.id ASC.
        """
        del_join = "" if include_deleted_projects else "AND p.deleted_at IS NULL"
        sql = f"""
            SELECT p.*, ps.order_index as session_order_index, ps.added_at as linked_at
            FROM project_sessions ps
            JOIN projects p ON ps.project_id = p.id {del_join}
            WHERE ps.session_zid = ?
            ORDER BY p.order_index ASC, p.id ASC;
        """
        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (session_zid,))
            return [dict(r) for r in cursor.fetchall()]

    # ---------------------------------------------------------------------------
    # Normalized CRUD Helpers: Sentences
    # ---------------------------------------------------------------------------
    def insert_sentence(self, sentence: Dict[str, Any], zid: Optional[str] = None):
        """
        Inserts or updates a single sentence record.
        """
        self.insert_sentences([sentence], zid=zid)

    def insert_sentences(self, sentences: List[Dict[str, Any]], zid: Optional[str] = None):
        """
        Batch inserts or updates sentences for a session via the unified sentence reducer.
        """
        if not sentences:
            return

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        try:
            for idx, rec in enumerate(sentences):
                if not isinstance(rec, dict):
                    raise BundleContractError("INVALID_STATE", f"Sentence record at index {idx} must be a dict.")
                s_zid = validate_parent_session_zid(rec.get("session_zid"))
                s_idx = parse_strict_coord_int(
                    rec.get("sentence_index"), minimum=0, label="sentence_index", session_zid=s_zid
                )
                classify_direct_sentence(
                    rec,
                    scrub_stored_failures=False,
                    require_source=True,
                    sentence_index=s_idx,
                    session_zid=s_zid,
                )
                grouped.setdefault(s_zid, []).append(rec)
        except BundleContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err

        sql = """
            INSERT INTO sentences (
                session_zid, sentence_index, sentence_source, sentence_destination,
                sentence_destination2, sentence_source_ipa, sentence_source_audio,
                text_provenance
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_zid, sentence_index) DO UPDATE SET
                sentence_source = excluded.sentence_source,
                sentence_destination = excluded.sentence_destination,
                sentence_destination2 = excluded.sentence_destination2,
                sentence_source_ipa = excluded.sentence_source_ipa,
                sentence_source_audio = excluded.sentence_source_audio,
                text_provenance = excluded.text_provenance;
        """
        with self.get_connection(zid=zid) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            records = []
            try:
                for s_zid, group in grouped.items():
                    self._assert_session_not_trashed(conn, s_zid)
                    existing_rows = cursor.execute(
                        "SELECT sentence_index, sentence_source, sentence_destination, "
                        "sentence_destination2, sentence_source_ipa, sentence_source_audio, "
                        "text_provenance FROM sentences WHERE session_zid = ?;",
                        (s_zid,),
                    ).fetchall()
                    existing_by_idx = {int(row["sentence_index"]): dict(row) for row in existing_rows}
                    reconciled = reconcile_direct_sentences(
                        group,
                        session_zid=s_zid,
                        existing_by_idx=existing_by_idx,
                        scrub_stored_failures=False,
                        require_source=True,
                    )
                    for s in reconciled:
                        records.append((
                            s_zid,
                            s["sentence_index"],
                            s["sentence_source"],
                            s.get("sentence_destination"),
                            s.get("sentence_destination2"),
                            s.get("sentence_source_ipa"),
                            s.get("sentence_source_audio"),
                            s.get("text_provenance"),
                        ))
            except BundleContractError as err:
                raise QuerySecurityError(err.error_code, err.message) from err
            cursor.executemany(sql, records)

    def get_sentences_by_session(self, session_zid: str, zid: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Returns all sentences for a session ordered by sentence_index ASC.
        """
        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM sentences WHERE session_zid = ? ORDER BY sentence_index ASC;",
                (session_zid,),
            )
            return [dict(r) for r in cursor.fetchall()]

    def get_sentence(self, session_zid: str, sentence_index: int, zid: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Fetches a single sentence record by session_zid and sentence_index.
        """
        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM sentences WHERE session_zid = ? AND sentence_index = ?;",
                (session_zid, sentence_index),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def delete_sentence(self, session_zid: str, sentence_index: int, zid: Optional[str] = None) -> bool:
        """
        Deletes a specific sentence. Associated words and orphaned overview selections are removed.
        """
        with self.get_connection(zid=zid) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self._assert_session_not_trashed(conn, session_zid)
            try:
                overview_membership.delete_sentence_overview_selections(conn, session_zid, sentence_index)
            except overview_membership.OverviewMembershipError as err:
                raise QuerySecurityError(err.error_code, err.message) from err
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM sentences WHERE session_zid = ? AND sentence_index = ?;",
                (session_zid, sentence_index),
            )
            return cursor.rowcount > 0

    @staticmethod
    def _is_valid_lookup_sentence_row(row_dict: Dict[str, Any]) -> bool:
        dest = str(row_dict.get("sentence_destination") or "").strip()
        return bool(dest) and not is_stored_translation_failure(dest)

    def _row_matches_lookup(self, row_dict: Dict[str, Any], seen: set, predicate) -> bool:
        key = (row_dict.get("session_zid"), row_dict.get("sentence_index"))
        if key in seen or not self._is_valid_lookup_sentence_row(row_dict):
            return False
        if predicate is not None and not predicate(row_dict):
            return False
        seen.add(key)
        return True

    def _collect_valid_lookup_rows(
        self,
        cursor,
        limit: int,
        predicate=None,
        seen_keys: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        matched: List[Dict[str, Any]] = []
        seen = seen_keys if seen_keys is not None else set()
        for r in cursor:
            row_dict = dict(r)
            if not self._row_matches_lookup(row_dict, seen, predicate):
                continue
            matched.append(row_dict)
            if len(matched) >= limit:
                break
        return matched

    def _collect_exact_lookup_rows(
        self,
        cursor,
        base_sql: str,
        params: List[Any],
        sentence_text: str,
        eff_limit: int,
        page_size: int,
        seen_keys: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        seen = seen_keys if seen_keys is not None else set()
        matched: List[Dict[str, Any]] = []
        offset = 0
        exact_sql = (
            base_sql
            + " AND snt.sentence_source = ? ORDER BY s.created_at DESC, s.zid DESC LIMIT ? OFFSET ?;"
        )
        while len(matched) < eff_limit:
            cursor.execute(exact_sql, list(params) + [sentence_text, page_size, offset])
            batch = cursor.fetchall()
            if not batch:
                break
            matched.extend(
                self._collect_valid_lookup_rows(batch, eff_limit - len(matched), seen_keys=seen)
            )
            if len(batch) < page_size:
                break
            offset += len(batch)
        return matched

    def find_sentence_by_strategy(
        self,
        sentence_text: str,
        language: Optional[str] = None,
        target_language: Optional[str] = None,
        strategy: str = "normalized",
        allow_fallback: bool = True,
        exclude_zid: Optional[str] = None,
        limit: int = 10,
        zid: Optional[str] = None,
        max_scan: int = 5000,
    ) -> List[Dict[str, Any]]:
        """
        Searches sentences table according to the chosen strategy:
        - 'none': Returns empty list.
        - 'checksum': Exact indexed match on sentence_source. Falls back to normalized if allow_fallback=True.
        - 'normalized': Indexed exact fast-path followed by bounded normalized scan.
        - 'contextual': Bounded substring/window search matching sentence within broader text context.
        """
        if not sentence_text or not sentence_text.strip():
            return []

        strat = (strategy or "normalized").strip().lower()
        if strat == "none":
            return []

        norm_query = _normalize_sentence_text(sentence_text)
        if not norm_query:
            return []

        base_sql = """
            SELECT snt.*, s.source_language, s.target_language, s.created_at as session_created_at
            FROM sentences snt
            JOIN sessions s ON snt.session_zid = s.zid
            WHERE s.deleted_at IS NULL
              AND s.synthesized_project_id IS NULL
              AND s.target_language IS NOT NULL
              AND trim(s.target_language) != ''
              AND snt.sentence_destination IS NOT NULL
              AND trim(snt.sentence_destination) != ''
        """
        params: List[Any] = []

        if language:
            base_sql += " AND s.source_language = ?"
            params.append(language)

        if target_language is not None:
            clean_target = str(target_language).strip()
            if not clean_target:
                return []
            base_sql += " AND s.target_language = ?"
            params.append(clean_target)

        if exclude_zid:
            base_sql += " AND s.zid != ?"
            params.append(exclude_zid)

        eff_limit = max(1, int(limit))
        scan_cap = max(eff_limit * 50, max(1, int(max_scan)))
        exact_cap = max(eff_limit * 5, 50)

        if strat == "checksum":
            with self.get_connection(read_only=True, zid=zid) as conn:
                cursor = conn.cursor()
                results = self._collect_exact_lookup_rows(
                    cursor, base_sql, params, sentence_text, eff_limit, exact_cap
                )

            if results:
                return results
            if not allow_fallback:
                return []
            strat = "normalized"

        if strat == "normalized":
            seen: set = set()
            matched: List[Dict[str, Any]] = []
            with self.get_connection(read_only=True, zid=zid) as conn:
                cursor = conn.cursor()
                matched.extend(
                    self._collect_exact_lookup_rows(
                        cursor, base_sql, params, sentence_text, eff_limit, exact_cap, seen_keys=seen
                    )
                )
                if len(matched) < eff_limit:
                    norm_sql = base_sql + " ORDER BY s.created_at DESC LIMIT ?;"
                    cursor.execute(norm_sql, list(params) + [scan_cap])
                    matched.extend(
                        self._collect_valid_lookup_rows(
                            cursor,
                            eff_limit - len(matched),
                            predicate=lambda rd: _normalize_sentence_text(rd.get("sentence_source", "")) == norm_query,
                            seen_keys=seen,
                        )
                    )
            return matched

        if strat == "contextual":
            ctx_sql = base_sql + " ORDER BY s.created_at DESC LIMIT ?;"
            norm_lower = norm_query.lower()

            def _ctx_match(rd: Dict[str, Any]) -> bool:
                row_norm_lower = _normalize_sentence_text(rd.get("sentence_source", "")).lower()
                if not row_norm_lower:
                    return False
                return norm_lower == row_norm_lower or norm_lower in row_norm_lower or row_norm_lower in norm_lower

            with self.get_connection(read_only=True, zid=zid) as conn:
                cursor = conn.cursor()
                cursor.execute(ctx_sql, list(params) + [scan_cap])
                return self._collect_valid_lookup_rows(cursor, eff_limit, predicate=_ctx_match)

        return []

    # ---------------------------------------------------------------------------
    # Normalized CRUD Helpers: Words
    # ---------------------------------------------------------------------------
    sanitize_extra_fields = staticmethod(sanitize_extra_fields)

    def _serialize_extra_fields(self, extra_fields: Any) -> Optional[str]:
        if extra_fields is None:
            return None
        if isinstance(extra_fields, str) and not extra_fields.strip():
            return None
        cleaned = parse_extra_fields_strict(extra_fields, record_label="serialize")
        return json.dumps(cleaned, ensure_ascii=False)

    def _deserialize_extra_fields(self, record: Dict[str, Any]) -> Dict[str, Any]:
        raw = record.get("extra_fields")
        if raw:
            label = f"word_id={record.get('id', '?')}"
            try:
                record["extra_fields"] = parse_extra_fields_strict(raw, record_label=label)
            except QueryExecutionError as exc:
                logger.warning("Failed deserializing extra_fields (%s): %s", label, exc)
                raise
        return record

    def insert_word(self, word: Dict[str, Any], zid: Optional[str] = None) -> int:
        """
        Inserts a single word token record and returns its autoincrement ID.
        """
        ids = self.insert_words([word], zid=zid)
        return ids[0] if ids else -1

    def insert_words(self, words: List[Dict[str, Any]], zid: Optional[str] = None) -> List[int]:
        """
        Batch inserts word token records and returns their autoincrement IDs.
        """
        if not words:
            return []

        sql = """
            INSERT INTO words (
                session_zid, sentence_index, token_order, quotation, inflected_form,
                lemma, pos, gender, morphology, ipa, word_destination, word_destination_inflected,
                selected, leitner_box, leitner_due, deck, classification_oxford,
                classification_goethe, word_provenance, extra_fields
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """
        inserted_ids: List[int] = []

        with self.get_connection(zid=zid) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            checked_zids: Set[str] = set()
            by_session_slot: Dict[str, Dict[Tuple[int, int], List[Any]]] = {}
            for w in words:
                w_zid = w["session_zid"]
                if w_zid not in checked_zids:
                    self._assert_session_not_trashed(conn, w_zid)
                    checked_zids.add(w_zid)
                coord = (int(w["sentence_index"]), int(w.get("token_order", 0)))
                by_session_slot.setdefault(w_zid, {}).setdefault(coord, []).append(w["lemma"])
            pre_by_session: Dict[str, Dict[Tuple[int, int], Tuple[bool, Set[str]]]] = {}
            try:
                for w_zid, slot_lemmas in by_session_slot.items():
                    for coord, lemmas in slot_lemmas.items():
                        overview_membership.check_slot_no_collision(conn, w_zid, coord[0], coord[1], lemmas)
                    pre_by_session[w_zid] = overview_membership.capture_slots_before_word_mutation(
                        conn, w_zid, slot_lemmas.keys()
                    )
            except overview_membership.OverviewMembershipError as err:
                raise QuerySecurityError(err.error_code, err.message) from err
            cursor = conn.cursor()
            for w in words:
                cursor.execute(
                    sql,
                    (
                        w["session_zid"],
                        w["sentence_index"],
                        w.get("token_order", 0),
                        w["quotation"],
                        w.get("inflected_form"),
                        w["lemma"],
                        w.get("pos"),
                        self._cast_gender(w.get("gender")),
                        w.get("morphology"),
                        w.get("ipa"),
                        w.get("word_destination"),
                        w.get("word_destination_inflected"),
                        w.get("selected", 0),
                        w.get("leitner_box", 1),
                        w.get("leitner_due"),
                        w.get("deck"),
                        w.get("classification_oxford"),
                        w.get("classification_goethe"),
                        w.get("word_provenance") or w.get("provenance"),
                        self._serialize_extra_fields(w.get("extra_fields")),
                    ),
                )
                inserted_ids.append(cursor.lastrowid)
            try:
                for w_zid, slot_lemmas in by_session_slot.items():
                    overview_membership.reconcile_after_word_inserts(
                        conn, w_zid, slot_lemmas.keys(), pre_by_session.get(w_zid, {})
                    )
            except overview_membership.OverviewMembershipError as err:
                raise QuerySecurityError(err.error_code, err.message) from err

        return inserted_ids

    def get_words_by_session(
        self,
        session_zid: str,
        sentence_index: Optional[int] = None,
        parse_json: bool = True,
        zid: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Returns words for a session (optionally filtered by sentence_index)
        ordered by token_order ASC, id ASC.
        """
        sql = "SELECT * FROM words WHERE session_zid = ?"
        params: List[Any] = [session_zid]
        if sentence_index is not None:
            sql += " AND sentence_index = ?"
            params.append(sentence_index)
        sql += " ORDER BY sentence_index ASC, token_order ASC, id ASC;"

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            rows = [dict(r) for r in cursor.fetchall()]
            if parse_json:
                rows = [self._deserialize_extra_fields(r) for r in rows]
            return rows

    def get_word(
        self, word_id: int, parse_json: bool = True, zid: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Fetches a word token record by primary key ID.
        """
        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM words WHERE id = ?;", (word_id,))
            row = cursor.fetchone()
            if not row:
                return None
            res = dict(row)
            return self._deserialize_extra_fields(res) if parse_json else res

    def find_words_by_lemma(
        self,
        lemma: str,
        session_zid: Optional[str] = None,
        parse_json: bool = True,
        zid: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Index-backed case-insensitive search on words by lemma (COLLATE NOCASE).
        """
        sql = "SELECT * FROM words WHERE lemma = ?"
        params: List[Any] = [lemma]
        if session_zid:
            sql += " AND session_zid = ?"
            params.append(session_zid)
        sql += " ORDER BY id ASC;"

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            rows = [dict(r) for r in cursor.fetchall()]
            if parse_json:
                rows = [self._deserialize_extra_fields(r) for r in rows]
            return rows

    def find_words_by_quotation(
        self,
        quotation: str,
        session_zid: Optional[str] = None,
        parse_json: bool = True,
        zid: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Index-backed case-insensitive search on words by quotation token (COLLATE NOCASE).
        """
        sql = "SELECT * FROM words WHERE quotation = ?"
        params: List[Any] = [quotation]
        if session_zid:
            sql += " AND session_zid = ?"
            params.append(session_zid)
        sql += " ORDER BY id ASC;"

        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            rows = [dict(r) for r in cursor.fetchall()]
            if parse_json:
                rows = [self._deserialize_extra_fields(r) for r in rows]
            return rows

    def find_wordfill_candidates(
        self,
        word: str,
        language: Optional[str] = None,
        exclude_zid: Optional[str] = None,
        limit: int = 10,
        zid: Optional[str] = None,
        conn: Optional[Any] = None,
        target_language: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Fast indexed search for wordfill candidates querying words and sessions.
        Matches lemma, quotation, or inflected_form (case-insensitively).
        """
        if not word or not word.strip():
            return []

        from kardenwort_translation_validation import is_stored_translation_failure, is_unfinished_translation

        clean_word = word.strip()
        valid_dest_sql = (
            "w.word_destination IS NOT NULL AND trim(w.word_destination) != '' "
            "AND w.word_destination NOT LIKE '%skeleton-loader%' "
            "AND trim(w.word_destination) != '[FAILED]' "
            "AND trim(w.word_destination) NOT LIKE '[Error%' "
            "AND trim(w.word_destination) NOT LIKE '[Translation Error%' "
            "AND lower(trim(w.word_destination)) != 'http 429 too many requests' "
            "AND lower(trim(w.word_destination)) NOT LIKE 'error calling %http 429%'"
        )
        sql = f"""
            SELECT 
                w.lemma, w.quotation, w.inflected_form, w.word_destination,
                w.pos, w.gender, w.morphology, w.ipa, w.extra_fields,
                s.created_at, s.zid as session_zid, s.source_language, s.target_language
            FROM words w
            JOIN sessions s ON w.session_zid = s.zid
            WHERE (w.lemma = ? OR w.quotation = ? OR w.inflected_form = ?)
              AND s.deleted_at IS NULL
              AND s.synthesized_project_id IS NULL
              AND (
                  ({valid_dest_sql})
                  OR (w.ipa IS NOT NULL AND trim(w.ipa) != '' AND w.ipa NOT LIKE '%skeleton-loader%')
                  OR (w.morphology IS NOT NULL AND trim(w.morphology) != '' AND w.morphology NOT LIKE '%skeleton-loader%')
              )
        """
        params: List[Any] = [clean_word, clean_word, clean_word]

        if language:
            sql += " AND s.source_language = ?"
            params.append(language)

        if target_language:
            sql += " AND s.target_language = ?"
            params.append(target_language)

        if exclude_zid:
            sql += " AND s.zid != ?"
            params.append(exclude_zid)

        sql += f""" ORDER BY
            (CASE WHEN {valid_dest_sql} THEN 1 ELSE 0 END) DESC,
            s.created_at DESC;"""

        def _filter_candidates(raw_rows):
            filtered = []
            for r in raw_rows:
                item = self._deserialize_extra_fields(dict(r))
                if is_stored_translation_failure(item.get("word_destination")):
                    item["word_destination"] = None
                if is_stored_translation_failure(item.get("ipa")):
                    item["ipa"] = None
                if is_stored_translation_failure(item.get("morphology")):
                    item["morphology"] = None
                has_usable = any(
                    not is_unfinished_translation(item.get(k))
                    for k in ("word_destination", "ipa", "morphology")
                )
                if not has_usable:
                    continue
                filtered.append(item)
                if len(filtered) >= limit:
                    break
            return filtered

        if conn is not None:
            cursor = conn.cursor()
            try:
                cursor.execute(sql, params)
                return _filter_candidates(cursor)
            finally:
                cursor.close()

        with self.get_connection(read_only=True, zid=zid) as c:
            cursor = c.cursor()
            try:
                cursor.execute(sql, params)
                return _filter_candidates(cursor)
            finally:
                cursor.close()

    def update_word(
        self, word_id: int, updates: Dict[str, Any], zid: Optional[str] = None
    ) -> bool:
        """
        Updates fields of a word token record.
        """
        if not updates:
            return False

        allowed_cols = {
            "sentence_index", "token_order", "quotation", "inflected_form",
            "lemma", "pos", "gender", "morphology", "ipa", "word_destination",
            "word_destination_inflected", "selected", "leitner_box", "leitner_due",
            "deck", "classification_oxford", "classification_goethe", "word_provenance",
            "extra_fields",
        }
        valid_updates: Dict[str, Any] = {}
        for k, v in updates.items():
            if k in allowed_cols:
                if k == "extra_fields":
                    valid_updates[k] = self._serialize_extra_fields(v)
                elif k == "gender":
                    valid_updates[k] = self._cast_gender(v)
                elif k == "leitner_box":
                    valid_updates[k] = self._cast_leitner_box(v)
                elif k == "selected":
                    valid_updates[k] = self._cast_selected(v)
                else:
                    valid_updates[k] = v

        if not valid_updates:
            return False

        set_clauses = [f"{col} = ?" for col in valid_updates.keys()]
        values = list(valid_updates.values())
        values.append(word_id)

        sql = f"UPDATE words SET {', '.join(set_clauses)} WHERE id = ?;"
        has_identity_change = any(k in valid_updates for k in ("sentence_index", "token_order", "lemma"))
        with self.get_connection(zid=zid) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self._assert_word_owner_not_trashed(conn, word_id)
            move_ctx = None
            if has_identity_change:
                try:
                    move_ctx = overview_membership.prepare_word_identity_change(
                        conn,
                        word_id,
                        new_sentence_index=valid_updates.get("sentence_index"),
                        new_token_order=valid_updates.get("token_order"),
                        new_lemma=valid_updates.get("lemma"),
                    )
                except overview_membership.OverviewMembershipError as err:
                    raise QuerySecurityError(err.error_code, err.message) from err
            cursor = conn.cursor()
            cursor.execute(sql, values)
            updated = cursor.rowcount > 0
            if updated and move_ctx is not None:
                try:
                    overview_membership.finalize_word_identity_change(conn, move_ctx)
                except overview_membership.OverviewMembershipError as err:
                    raise QuerySecurityError(err.error_code, err.message) from err
            return updated

    def delete_word(self, word_id: int, zid: Optional[str] = None) -> bool:
        """
        Deletes a word token record by primary key ID and reconciles Overview membership.
        """
        with self.get_connection(zid=zid) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self._assert_word_owner_not_trashed(conn, word_id)
            cursor = conn.cursor()
            existing = cursor.execute(
                "SELECT session_zid, sentence_index, token_order, lemma FROM words WHERE id = ?;",
                (word_id,),
            ).fetchone()
            if existing is None:
                return False
            rec = dict(existing)
            s_zid = str(rec["session_zid"])
            coord = (int(rec["sentence_index"]), int(rec["token_order"]))
            try:
                pre_states = overview_membership.capture_slots_before_word_mutation(conn, s_zid, (coord,))
            except overview_membership.OverviewMembershipError as err:
                raise QuerySecurityError(err.error_code, err.message) from err
            cursor.execute("DELETE FROM words WHERE id = ?;", (word_id,))
            deleted = cursor.rowcount > 0
            if deleted:
                try:
                    overview_membership.reconcile_after_word_deletions(conn, s_zid, [rec], pre_states)
                except overview_membership.OverviewMembershipError as err:
                    raise QuerySecurityError(err.error_code, err.message) from err
            return deleted

    def _sanitize_extra_fields_where(self, predicate, zid: Optional[str] = None) -> int:
        """
        Private scanner that queries words with non-empty extra_fields,
        evaluates `predicate(raw_ef)`, sanitizes matching records, and updates them.
        """
        to_update = []
        with self.get_connection(read_only=True, zid=zid) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, extra_fields FROM words WHERE extra_fields IS NOT NULL AND extra_fields != '';")
            for r in cursor.fetchall():
                raw_ef = r["extra_fields"]
                if not raw_ef or not predicate(raw_ef):
                    continue
                label = f"word_id={r['id']}"
                try:
                    cleaned = parse_extra_fields_strict(raw_ef, record_label=label)
                except QueryExecutionError as exc:
                    logger.warning("Failed parsing extra_fields during sanitize scan (%s): %s", label, exc)
                    raise
                new_serialized = self._serialize_extra_fields(cleaned)
                if new_serialized != raw_ef:
                    to_update.append((new_serialized, r["id"]))
        if not to_update:
            return 0
        with self.get_connection(zid=zid) as conn:
            cursor = conn.cursor()
            cursor.executemany("UPDATE words SET extra_fields = ? WHERE id = ?;", to_update)
            return len(to_update)

    def sanitize_all_words_extra_fields(self, zid: Optional[str] = None) -> int:
        """
        Scans all records in words table and sanitizes extra_fields,
        unnesting any recursive extra_fields payloads and reducing bloat.
        Returns the number of rows updated.
        """
        return self._sanitize_extra_fields_where(
            lambda raw: '"extra_fields"' in raw or '"extrafields"' in raw,
            zid=zid,
        )

    @staticmethod
    def _normalize_target_lemma(item: Dict[str, Any]) -> Optional[str]:
        raw = item.get("target_lemma") if item.get("target_lemma") is not None else item.get("lemma")
        if raw is None:
            return None
        clean = normalize_lemma_key(raw)
        return clean or None

    @staticmethod
    def _row_norm_lemma(row: Any) -> str:
        return normalize_lemma_key(row["lemma"])

    @classmethod
    def _narrow_rows_by_lemma(cls, rows: List[Any], norm_target: str) -> List[Any]:
        return [r for r in rows if cls._row_norm_lemma(r) == norm_target]

    @classmethod
    def _select_single_coord_target_ids(
        cls,
        rows: List[Any],
        norm_target: Optional[str],
        session_zid: str,
        sentence_idx: Any,
        token_order: Any,
    ) -> List[int]:
        if not rows:
            return []
        if len(rows) == 1:
            if norm_target and cls._row_norm_lemma(rows[0]) != norm_target:
                return []
            return [int(rows[0]["id"])]
        if norm_target:
            narrowed = cls._narrow_rows_by_lemma(rows, norm_target)
            if not narrowed:
                return []
            if len(narrowed) == 1:
                return [int(narrowed[0]["id"])]
        raise QueryExecutionError(
            "AMBIGUOUS_OCCURRENCE",
            f"Ambiguous word occurrence for session '{session_zid}' at ({sentence_idx}, {token_order}); "
            "word_id or target_lemma is required",
        )

    @staticmethod
    def _assert_unique_coords(rows: List[Any], session_zid: str, token_order: Any) -> None:
        seen: Set[Tuple[Any, Any]] = set()
        for row in rows:
            coord = (row["sentence_index"], row["token_order"])
            if coord in seen:
                raise QueryExecutionError(
                    "AMBIGUOUS_OCCURRENCE",
                    f"Ambiguous shared-coordinate occurrence for session '{session_zid}' at token_order={token_order}; "
                    "word_id or target_lemma is required",
                )
            seen.add(coord)

    @classmethod
    def _select_token_only_target_ids(
        cls,
        rows: List[Any],
        norm_target: Optional[str],
        session_zid: str,
        token_order: Any,
    ) -> List[int]:
        if norm_target:
            rows = cls._narrow_rows_by_lemma(rows, norm_target)
        cls._assert_unique_coords(rows, session_zid, token_order)
        return [int(row["id"]) for row in rows]

    @staticmethod
    def _resolve_batch_word_id(cursor: sqlite3.Cursor, session_zid: str, word_id: Any) -> List[int]:
        row = cursor.execute(
            "SELECT id FROM words WHERE session_zid = ? AND id = ?;",
            (session_zid, int(word_id)),
        ).fetchone()
        return [int(row["id"])] if row else []

    @classmethod
    def _resolve_batch_update_target_ids(
        cls,
        cursor: sqlite3.Cursor,
        session_zid: str,
        item: Dict[str, Any],
    ) -> List[int]:
        word_id = item.get("id") if item.get("id") is not None else item.get("word_id")
        if word_id is not None:
            return cls._resolve_batch_word_id(cursor, session_zid, word_id)
        token_order = item.get("token_order")
        if token_order is None:
            return []
        sentence_idx = item.get("sentence_index")
        norm_target = cls._normalize_target_lemma(item)
        if sentence_idx is not None:
            cursor.execute(
                "SELECT id, lemma FROM words WHERE session_zid = ? AND sentence_index = ? AND token_order = ? ORDER BY id ASC;",
                (session_zid, sentence_idx, token_order),
            )
            return cls._select_single_coord_target_ids(
                cursor.fetchall(), norm_target, session_zid, sentence_idx, token_order
            )
        cursor.execute(
            "SELECT id, sentence_index, token_order, lemma FROM words WHERE session_zid = ? AND token_order = ? ORDER BY sentence_index ASC, id ASC;",
            (session_zid, token_order),
        )
        return cls._select_token_only_target_ids(
            cursor.fetchall(), norm_target, session_zid, token_order
        )

    @staticmethod
    def _cast_selected(f_v: Any) -> int:
        return 1 if str(f_v).strip().lower() in ("1", "true") else 0

    @staticmethod
    def _cast_leitner_box(f_v: Any) -> int:
        try:
            return int(f_v)
        except (ValueError, TypeError):
            return 1

    @staticmethod
    def _cast_gender(f_v: Any) -> Optional[str]:
        return normalize_gender_code(f_v)

    @classmethod
    def _cast_direct_batch_field(cls, col_name: str, f_v: Any, serialize_fn) -> Any:
        if col_name == "selected":
            return cls._cast_selected(f_v)
        if col_name == "leitner_box":
            return cls._cast_leitner_box(f_v)
        if col_name == "gender":
            return cls._cast_gender(f_v)
        if col_name == "extra_fields":
            return serialize_fn(parse_extra_fields_strict(f_v, record_label="batch_update"))
        return f_v

    @staticmethod
    def _should_assign_direct_col(direct_cols: Dict[str, Any], col_name: str, cast_val: Any) -> bool:
        if col_name in ("selected", "leitner_box", "gender", "extra_fields") or col_name not in direct_cols:
            return True
        return bool(cast_val and not direct_cols[col_name])

    @staticmethod
    def _merge_batch_extra_fields(
        direct_cols: Dict[str, Any],
        custom_fields: Dict[str, Any],
        serialize_fn,
    ) -> Dict[str, Any]:
        custom_fields.pop("extra_fields", None)
        custom_fields.pop("extrafields", None)
        if "extra_fields" in direct_cols and custom_fields:
            base_ef = parse_extra_fields_strict(direct_cols["extra_fields"], record_label="batch_merge")
            base_ef.update(custom_fields)
            direct_cols["extra_fields"] = serialize_fn(parse_extra_fields_strict(base_ef, record_label="batch_merge"))
            return {}
        return custom_fields

    @classmethod
    def _extract_batch_item_columns(
        cls,
        field_updates: Dict[str, Any],
        field_mapping: Dict[str, str],
        serialize_fn,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        direct_cols: Dict[str, Any] = {}
        custom_fields: Dict[str, Any] = {}
        for f_k, f_v in field_updates.items():
            f_norm = f_k.strip().lower().replace("_", "")
            if f_norm in field_mapping and f_norm not in ("wordsource2", "wordsourceinflectedform2"):
                col_name = field_mapping[f_norm]
                cast_val = cls._cast_direct_batch_field(col_name, f_v, serialize_fn)
                if cls._should_assign_direct_col(direct_cols, col_name, cast_val):
                    direct_cols[col_name] = cast_val
            else:
                custom_fields[f_k] = f_v
        remaining_custom = cls._merge_batch_extra_fields(direct_cols, custom_fields, serialize_fn)
        return direct_cols, remaining_custom

    @staticmethod
    def _apply_direct_batch_sql(
        cursor: sqlite3.Cursor,
        target_ids: List[int],
        placeholders: str,
        direct_cols: Dict[str, Any],
    ) -> int:
        if not direct_cols:
            return 0
        set_clauses = [f"{c} = ?" for c in direct_cols.keys()]
        params = list(direct_cols.values()) + target_ids
        cursor.execute(f"UPDATE words SET {', '.join(set_clauses)} WHERE id IN ({placeholders});", params)
        return cursor.rowcount if cursor.rowcount > 0 else 0

    @staticmethod
    def _apply_custom_batch_sql(
        cursor: sqlite3.Cursor,
        target_ids: List[int],
        placeholders: str,
        custom_fields: Dict[str, Any],
        serialize_fn,
        has_direct: bool,
    ) -> int:
        if not custom_fields:
            return 0
        updated = 0
        cursor.execute(f"SELECT id, extra_fields FROM words WHERE id IN ({placeholders});", target_ids)
        for row in cursor.fetchall():
            label = f"word_id={row['id']}"
            ef_dict = parse_extra_fields_strict(row["extra_fields"], record_label=label)
            ef_dict.update(custom_fields)
            cursor.execute(
                "UPDATE words SET extra_fields = ? WHERE id = ?;",
                (serialize_fn(parse_extra_fields_strict(ef_dict, record_label=label)), row["id"]),
            )
            if not has_direct and cursor.rowcount > 0:
                updated += cursor.rowcount
        return updated

    @classmethod
    def _apply_batch_target_updates(
        cls,
        cursor: sqlite3.Cursor,
        target_ids: List[int],
        direct_cols: Dict[str, Any],
        custom_fields: Dict[str, Any],
        serialize_fn,
    ) -> int:
        placeholders = ",".join("?" for _ in target_ids)
        updated = cls._apply_direct_batch_sql(cursor, target_ids, placeholders, direct_cols)
        updated += cls._apply_custom_batch_sql(
            cursor, target_ids, placeholders, custom_fields, serialize_fn, bool(direct_cols)
        )
        return updated

    BATCH_WORD_FIELD_MAPPING: Dict[str, str] = {
        "quotation": "quotation",
        "wordsource": "lemma",
        "lemma": "lemma",
        "wordsourceinflectedform": "inflected_form",
        "inflectedform": "inflected_form",
        "worddestination": "word_destination",
        "worddestinationinflectedform": "word_destination_inflected",
        "worddestinationinflected": "word_destination_inflected",
        "wordsourcemorphologyai": "morphology",
        "morphologyai": "morphology",
        "morphology": "morphology",
        "wordsourceipa": "ipa",
        "ipa": "ipa",
        "deskselected": "selected",
        "selected": "selected",
        "leitnerbox": "leitner_box",
        "leitnerdue": "leitner_due",
        "deck": "deck",
        "classificationoxford": "classification_oxford",
        "classificationgoethe": "classification_goethe",
        "wordsourcepos": "pos",
        "pos": "pos",
        "wordsourcegender": "gender",
        "gender": "gender",
        "wordprovenance": "word_provenance",
        "provenance": "word_provenance",
        "extrafields": "extra_fields",
    }

    def batch_update_words(
        self,
        session_zid: str,
        updates_list: List[Dict[str, Any]],
        zid: Optional[str] = None,
        *,
        connection: Optional[KardenwortConnection] = None,
    ) -> int:
        """
        Batch update word fields across multiple rows in a single atomic SQL transaction.
        Handles direct columns (lemma, word_destination, morphology, ipa, etc.) as well
        as dynamic custom fields stored in extra_fields JSON.
        A supplied connection belongs to the caller's transaction; this method neither
        commits nor closes it, allowing current-record merges inside the same boundary.
        """
        if not updates_list:
            return 0

        field_mapping = self.BATCH_WORD_FIELD_MAPPING

        updated_count = 0
        with (nullcontext(connection) if connection is not None else self.get_connection(zid=zid)) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self._assert_session_not_trashed(conn, session_zid)
            cursor = conn.cursor()
            for item in updates_list:
                field_updates = item.get("updates") if isinstance(item.get("updates"), dict) else (
                    {item["field"]: item["value"]} if ("field" in item and "value" in item) else {}
                )
                if not field_updates:
                    continue
                target_ids = self._resolve_batch_update_target_ids(cursor, session_zid, item)
                if not target_ids:
                    continue
                direct_cols, custom_fields = self._extract_batch_item_columns(
                    field_updates, field_mapping, self._serialize_extra_fields
                )
                move_contexts: List[Any] = []
                if any(k in direct_cols for k in ("lemma", "sentence_index", "token_order")):
                    try:
                        for tid in target_ids:
                            ctx = overview_membership.prepare_word_identity_change(
                                conn,
                                tid,
                                new_sentence_index=direct_cols.get("sentence_index"),
                                new_token_order=direct_cols.get("token_order"),
                                new_lemma=direct_cols.get("lemma"),
                            )
                            if ctx is not None:
                                move_contexts.append(ctx)
                    except overview_membership.OverviewMembershipError as err:
                        raise QuerySecurityError(err.error_code, err.message) from err
                updated_count += self._apply_batch_target_updates(
                    cursor, target_ids, direct_cols, custom_fields, self._serialize_extra_fields
                )
                if move_contexts:
                    try:
                        for ctx in move_contexts:
                            overview_membership.finalize_word_identity_change(conn, ctx)
                    except overview_membership.OverviewMembershipError as err:
                        raise QuerySecurityError(err.error_code, err.message) from err

        return updated_count

    @staticmethod
    def _is_malformed_extra_fields_raw(raw: str) -> bool:
        try:
            parse_extra_fields_strict(raw)
        except QueryExecutionError:
            return True
        return False

    def repair_corrupted_extra_fields(self, zid: Optional[str] = None) -> int:
        """
        Scans the words table for records with corrupted, bloated, or recursively nested extra_fields,
        unnests and cleans them using sanitize_extra_fields, and rewrites the record.
        Returns the number of rows repaired.
        """
        return self._sanitize_extra_fields_where(
            lambda raw: (
                '"extra_fields"' in raw
                or '"extrafields"' in raw
                or len(raw) > 2048
                or self._is_malformed_extra_fields_raw(raw)
            ),
            zid=zid,
        )

    # ---------------------------------------------------------------------------
    # Atomic Session Bundle Operations
    # ---------------------------------------------------------------------------
    @staticmethod
    def _strict_bundle_selected(w: Mapping[str, Any], session_zid: str) -> int:
        raw = w.get("selected")
        if raw is None:
            return 0
        try:
            return parse_strict_selected(raw, session_zid=session_zid)
        except BundleContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err

    @staticmethod
    def _strict_bundle_leitner_box(w: Mapping[str, Any], session_zid: str) -> int:
        raw = w.get("leitner_box")
        if raw is None:
            return 1
        try:
            return parse_strict_leitner_box(raw, session_zid=session_zid)
        except BundleContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err

    def _word_insert_tuple(self, session_zid: str, s_idx: int, t_ord: int, w: Dict[str, Any]) -> Tuple[Any, ...]:
        return (
            session_zid,
            s_idx,
            t_ord,
            w["quotation"],
            w.get("inflected_form"),
            w["lemma"],
            w.get("pos"),
            self._cast_gender(w.get("gender")),
            w.get("morphology"),
            w.get("ipa"),
            w.get("word_destination"),
            w.get("word_destination_inflected"),
            self._strict_bundle_selected(w, session_zid),
            self._strict_bundle_leitner_box(w, session_zid),
            w.get("leitner_due"),
            w.get("deck"),
            w.get("classification_oxford"),
            w.get("classification_goethe"),
            w.get("word_provenance") if "word_provenance" in w else w.get("provenance"),
            self._serialize_extra_fields(w.get("extra_fields")),
        )

    def _word_update_tuple(self, session_zid: str, w: Dict[str, Any]) -> Tuple[Any, ...]:
        return (
            int(w["sentence_index"]),
            int(w["token_order"]),
            w["quotation"],
            w.get("inflected_form"),
            w["lemma"],
            w.get("pos"),
            self._cast_gender(w.get("gender")),
            w.get("morphology"),
            w.get("ipa"),
            w.get("word_destination"),
            w.get("word_destination_inflected"),
            self._strict_bundle_selected(w, session_zid),
            self._strict_bundle_leitner_box(w, session_zid),
            w.get("leitner_due"),
            w.get("deck"),
            w.get("classification_oxford"),
            w.get("classification_goethe"),
            w.get("word_provenance"),
            self._serialize_extra_fields(w.get("extra_fields")),
            w["id"],
            session_zid,
        )

    _WORD_INSERT_SQL = """
        INSERT INTO words (
            session_zid, sentence_index, token_order, quotation, inflected_form,
            lemma, pos, gender, morphology, ipa, word_destination, word_destination_inflected,
            selected, leitner_box, leitner_due, deck, classification_oxford,
            classification_goethe, word_provenance, extra_fields
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
    """

    @staticmethod
    def _sentence_upsert_tuples(session_zid: str, sentences: Sequence[Mapping[str, Any]]) -> List[Tuple[Any, ...]]:
        return [
            (
                session_zid,
                s["sentence_index"],
                s["sentence_source"],
                s.get("sentence_destination"),
                s.get("sentence_destination2"),
                s.get("sentence_source_ipa"),
                s.get("sentence_source_audio"),
                s.get("text_provenance"),
            )
            for s in sentences
        ]

    @staticmethod
    def _apply_plan_session_sql(
        conn: KardenwortConnection,
        session_zid: str,
        rec: Mapping[str, Any],
        insert_only: bool,
    ) -> None:
        params = (
            session_zid, rec["slug"], rec["source_language"], rec["target_language"], rec["text_mode"],
            rec["source_raw_text"], rec["synthesized_project_id"], rec["created_at"], rec["updated_at"],
        )
        if insert_only:
            try:
                conn.execute(
                    "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, "
                    "source_raw_text, synthesized_project_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);",
                    params,
                )
            except sqlite3.IntegrityError as err:
                if "sessions.zid" in str(err):
                    raise QuerySecurityError("ROW_STALE", format_import_conflict_message(session_zid)) from err
                raise
            return
        conn.execute(
            "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, "
            "source_raw_text, synthesized_project_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(zid) DO UPDATE SET slug = excluded.slug, source_language = excluded.source_language, "
            "target_language = excluded.target_language, text_mode = excluded.text_mode, "
            "source_raw_text = excluded.source_raw_text, "
            "synthesized_project_id = COALESCE(excluded.synthesized_project_id, sessions.synthesized_project_id), "
            "updated_at = excluded.updated_at;",
            params,
        )

    def _apply_plan_sparse_children_sql(
        self,
        conn: KardenwortConnection,
        plan,
        sent_records: List[Tuple[Any, ...]],
    ) -> None:
        session_zid = plan.session_zid
        for s_idx in plan.changed_sentence_word_clears:
            conn.execute("DELETE FROM words WHERE session_zid = ? AND sentence_index = ?;", (session_zid, s_idx))
        if sent_records:
            conn.executemany(
                "INSERT INTO sentences (session_zid, sentence_index, sentence_source, sentence_destination, "
                "sentence_destination2, sentence_source_ipa, sentence_source_audio, text_provenance) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_zid, sentence_index) DO UPDATE SET "
                "sentence_source = excluded.sentence_source, sentence_destination = excluded.sentence_destination, "
                "sentence_destination2 = excluded.sentence_destination2, "
                "sentence_source_ipa = excluded.sentence_source_ipa, "
                "sentence_source_audio = excluded.sentence_source_audio, "
                "text_provenance = excluded.text_provenance;",
                sent_records,
            )
        if plan.words_to_update:
            conn.executemany(
                "UPDATE words SET sentence_index = ?, token_order = ?, quotation = ?, inflected_form = ?, "
                "lemma = ?, pos = ?, gender = ?, morphology = ?, ipa = ?, word_destination = ?, "
                "word_destination_inflected = ?, selected = ?, leitner_box = ?, leitner_due = ?, deck = ?, "
                "classification_oxford = ?, classification_goethe = ?, word_provenance = ?, extra_fields = ? "
                "WHERE id = ? AND session_zid = ?;",
                [self._word_update_tuple(session_zid, w) for w in plan.words_to_update],
            )
        if plan.words_to_insert:
            conn.executemany(
                self._WORD_INSERT_SQL,
                [self._word_insert_tuple(session_zid, int(w["sentence_index"]), int(w["token_order"]), w) for w in plan.words_to_insert],
            )

    def _apply_plan_replace_children_sql(
        self,
        conn: KardenwortConnection,
        plan,
        sent_records: List[Tuple[Any, ...]],
        insert_only: bool,
    ) -> None:
        session_zid = plan.session_zid
        if not insert_only:
            if plan.clear_all_words:
                conn.execute("DELETE FROM words WHERE session_zid = ?;", (session_zid,))
            if plan.clear_all_sentences:
                conn.execute("DELETE FROM sentences WHERE session_zid = ?;", (session_zid,))
        if sent_records:
            conn.executemany(
                "INSERT INTO sentences (session_zid, sentence_index, sentence_source, sentence_destination, "
                "sentence_destination2, sentence_source_ipa, sentence_source_audio, text_provenance) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?);",
                sent_records,
            )
        if plan.words_to_insert:
            conn.executemany(
                self._WORD_INSERT_SQL,
                [self._word_insert_tuple(session_zid, int(w["sentence_index"]), int(w["token_order"]), w) for w in plan.words_to_insert],
            )

    def _apply_plan_overview_sql(self, conn: KardenwortConnection, plan) -> None:
        try:
            overview_membership.apply_persistence_plan_overview(conn, plan)
        except overview_membership.OverviewMembershipError as err:
            raise QuerySecurityError(err.error_code, err.message) from err

    def _apply_persistence_plan_sql(self, conn: KardenwortConnection, plan, insert_only: bool) -> None:
        self._apply_plan_session_sql(conn, plan.session_zid, plan.session_record, insert_only)
        sent_records = self._sentence_upsert_tuples(plan.session_zid, plan.sentences_to_upsert)
        if plan.intent.mode == SAVE_MODE_SPARSE:
            self._apply_plan_sparse_children_sql(conn, plan, sent_records)
        else:
            self._apply_plan_replace_children_sql(conn, plan, sent_records, insert_only)
        self._apply_plan_overview_sql(conn, plan)

    def save_session_bundle(
        self,
        session: Dict[str, Any],
        sentences: Optional[List[Dict[str, Any]]] = None,
        words: Optional[List[Dict[str, Any]]] = None,
        zid: Optional[str] = None,
        connection=None,
        insert_only: bool = False,
        save_mode: Optional[str] = None,
        *,
        tabular_sentence_groups: Optional[Dict[int, List[SentenceObservation]]] = None,
        tabular_word_rows: Optional[List[Dict[str, Any]]] = None,
        has_tabular: bool = False,
        default_text_provenance: Optional[str] = None,
        allow_companion_source_text: bool = False,
    ) -> str:
        """
        Saves a session bundle through one validated persistence plan computed against the locked baseline.
        Never revives soft-deleted sessions; only restore_session / restore_project may clear deleted_at.
        When insert_only=True, rejects any existing active, trashed, or synthesized session with ROW_STALE.
        """
        try:
            if not isinstance(session, dict):
                raise BundleContractError("INVALID_STATE", "Session bundle metadata must be a dictionary.")
            session_zid = validate_parent_session_zid(session.get("zid"))
        except BundleContractError as err:
            raise QuerySecurityError(err.error_code, err.message) from err

        now_iso = datetime.now(timezone.utc).isoformat()
        with (nullcontext(connection) if connection is not None else self.get_connection(zid=zid)) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            existing_sess_row = conn.execute(
                "SELECT * FROM sessions WHERE zid = ?;",
                (session_zid,),
            ).fetchone()
            existing_sess = dict(existing_sess_row) if existing_sess_row is not None else None
            if insert_only and existing_sess is not None:
                raise QuerySecurityError(
                    "ROW_STALE",
                    format_import_conflict_message(
                        session_zid,
                        deleted_at=existing_sess["deleted_at"],
                        synthesized_project_id=existing_sess["synthesized_project_id"],
                    ),
                )
            if not insert_only and existing_sess is not None and existing_sess["deleted_at"] is not None:
                raise QuerySecurityError(
                    "ROW_STALE",
                    f"Session '{session_zid}' is in Trash and cannot be modified; restore it explicitly first.",
                )

            existing_by_idx: Dict[int, Dict[str, Any]] = {}
            existing_words: List[Dict[str, Any]] = []
            existing_ov_map: Dict[Tuple[int, int], Optional[FrozenSet[str]]] = {}
            existing_ov_coords: Set[Tuple[int, int]] = set()
            if existing_sess is not None:
                existing_rows = conn.execute(
                    "SELECT sentence_index, sentence_source, sentence_destination, sentence_destination2, "
                    "sentence_source_ipa, sentence_source_audio, text_provenance "
                    "FROM sentences WHERE session_zid = ?;",
                    (session_zid,),
                ).fetchall()
                existing_by_idx = {int(row["sentence_index"]): dict(row) for row in existing_rows}
                existing_words = [
                    self._deserialize_extra_fields(dict(r))
                    for r in conn.execute(
                        "SELECT * FROM words WHERE session_zid = ? ORDER BY id ASC;",
                        (session_zid,),
                    ).fetchall()
                ]
                try:
                    existing_ov_map = overview_membership.read_session_overview_membership(conn, session_zid)
                except overview_membership.OverviewMembershipError as err:
                    raise QuerySecurityError(err.error_code, err.message) from err
                existing_ov_coords = set(existing_ov_map.keys())

            try:
                plan = plan_session_bundle_persistence(
                    session=session,
                    sentences=sentences,
                    words=words,
                    save_mode=save_mode,
                    insert_only=insert_only,
                    existing_session=existing_sess,
                    existing_sentences_by_idx=existing_by_idx,
                    existing_words=existing_words,
                    existing_overview_coords=existing_ov_coords,
                    existing_overview_membership=existing_ov_map,
                    now_iso=now_iso,
                    tabular_sentence_groups=tabular_sentence_groups,
                    tabular_word_rows=tabular_word_rows,
                    has_tabular=has_tabular,
                    default_text_provenance=default_text_provenance,
                    allow_companion_source_text=allow_companion_source_text,
                )
            except BundleContractError as err:
                raise QuerySecurityError(err.error_code, err.message) from err

            if plan.is_projection:
                return session_zid
            self._apply_persistence_plan_sql(conn, plan, insert_only=insert_only)

        return session_zid

    def get_session_bundle(
        self, session_zid: str, parse_json: bool = True, zid: Optional[str] = None, connection=None
    ) -> Optional[Dict[str, Any]]:
        """
        Retrieves the complete bundle for a session: session record, sentences, and words
        within a single atomic read connection/transaction.
        """
        with (nullcontext(connection) if connection is not None else self.get_connection(read_only=True, zid=zid)) as conn:
            cursor = conn.cursor()

            # 1. Fetch session record (includes source_raw_text used by restore_session)
            cursor.execute("SELECT * FROM sessions WHERE zid = ? AND deleted_at IS NULL;", (session_zid,))
            session_row = cursor.fetchone()
            if not session_row:
                return None
            session = dict(session_row)

            # 2. Fetch sentences
            cursor.execute(
                "SELECT * FROM sentences WHERE session_zid = ? ORDER BY sentence_index ASC;",
                (session_zid,),
            )
            sentences = [dict(r) for r in cursor.fetchall()]

            # 3. Fetch words
            cursor.execute(
                "SELECT * FROM words WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC, id ASC;",
                (session_zid,),
            )
            word_rows = [dict(r) for r in cursor.fetchall()]
            if parse_json:
                words = [self._deserialize_extra_fields(r) for r in word_rows]
            else:
                words = word_rows

            return {
                "session": session,
                "sentences": sentences,
                "words": words,
            }


# ---------------------------------------------------------------------------
# Custom Database Exceptions
# ---------------------------------------------------------------------------
class QuerySecurityError(Exception):
    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code
        self.message = message


class QueryExecutionError(Exception):
    def __init__(self, error_code: str, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.details = dict(details) if details else {}


def repair_corrupted_extra_fields(db_path_or_db: Union[str, Path, KardenwortDB], zid: Optional[str] = None) -> int:
    """Convenience module function to repair bloated or corrupted extra_fields in words table."""
    if isinstance(db_path_or_db, KardenwortDB):
        return db_path_or_db.repair_corrupted_extra_fields(zid=zid)
    db = KardenwortDB(db_path=db_path_or_db)
    return db.repair_corrupted_extra_fields(zid=zid)
