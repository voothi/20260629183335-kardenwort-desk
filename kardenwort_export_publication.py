"""Unified export destination ownership, boundary checks, exclusive publication, and canonical OS locks."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union
import uuid

import kardenwort_bundle_contracts as bundle_contracts
import kardenwort_tsv_contracts as tsv_contracts


logger = logging.getLogger("kardenwort_export_publication")

PROOF_SCHEMA_VERSION = 1
DEFAULT_LOCK_TIMEOUT_SECONDS = 15.0
_LOCK_RETRY_STEP_SECONDS = 0.01
_LOCK_TIMEOUT_ENV = "KARDENWORT_FILE_LOCK_TIMEOUT_SECONDS"
_LOCK_DIR_ENV = "KARDENWORT_LOCK_DIR"
_SENTINEL_LOCK_SUFFIXES: Tuple[str, ...] = (".worker.lock", ".intellifiller.lock")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_REPARSE_LINK_TAGS = frozenset(
    tag
    for tag in (
        getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0),
        getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0),
    )
    if tag
)
_PROOF_REQUIRED_KEYS = frozenset({
    "schema_version",
    "owner",
    "canonical_dest",
    "operation_id",
    "st_dev",
    "st_ino",
    "size",
    "mtime_ns",
    "sha256",
})
_PENDING_REQUIRED_KEYS = frozenset({
    "schema_version",
    "owner",
    "canonical_dest",
    "operation_id",
    "staged_path",
    "expected_size",
    "expected_sha256",
})


class ExportPublicationError(RuntimeError):
    """Structured fail-closed error raised by the unified export publication module."""

    def __init__(
        self,
        error_code: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.details: Dict[str, Any] = dict(details) if details else {}


class RestartAdmissionSignal(Exception):
    """Internal signal telling an orchestrator to release locks and restart admission cleanly."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class _RefCountedLockEntry:
    lock: threading.Lock
    waiters: int = 0


_CANONICAL_LOCK_GUARD = threading.Lock()
_CANONICAL_LOCK_ENTRIES: Dict[str, _RefCountedLockEntry] = {}


def active_canonical_lock_count() -> int:
    """Return the count of currently referenced in-memory canonical lock entries."""
    with _CANONICAL_LOCK_GUARD:
        return len(_CANONICAL_LOCK_ENTRIES)


def resolve_canonical_lock_root() -> Path:
    """Return the process-independent canonical lock root directory."""
    raw = os.environ.get(_LOCK_DIR_ENV) or tempfile.gettempdir()
    return Path(raw) / "kardenwort_desk_locks"


def canonical_path_str(file_path: Union[str, Path]) -> str:
    """Return normalized case-folded realpath string for a filesystem path."""
    return os.path.normcase(os.path.realpath(str(Path(file_path))))


def canonical_file_lock_target(file_path: Union[str, Path]) -> Tuple[str, Path]:
    """Map any target path to its canonical key and lock file path (preserving worker sentinels)."""
    raw = str(file_path)
    if raw.endswith(_SENTINEL_LOCK_SUFFIXES):
        real_sentinel = Path(os.path.realpath(raw))
        return os.path.normcase(str(real_sentinel)), real_sentinel
    base_raw = raw[:-5] if raw.endswith(".lock") else raw
    norm_target = os.path.normcase(os.path.realpath(base_raw))
    digest = hashlib.sha256(norm_target.encode("utf-8")).hexdigest()[:32]
    lock_path = resolve_canonical_lock_root() / f"{digest}.kwlock"
    return os.path.normcase(str(lock_path)), lock_path


def _resolve_lock_timeout(timeout_seconds: Optional[float]) -> float:
    if timeout_seconds is not None:
        return max(0.01, float(timeout_seconds))
    raw_env = os.environ.get(_LOCK_TIMEOUT_ENV, "").strip()
    if raw_env:
        try:
            return max(0.01, float(raw_env))
        except ValueError:
            logger.warning("Invalid %s=%r; using default lock timeout", _LOCK_TIMEOUT_ENV, raw_env)
    return DEFAULT_LOCK_TIMEOUT_SECONDS


def _acquire_thread_lock_entry(canonical_key: str) -> _RefCountedLockEntry:
    with _CANONICAL_LOCK_GUARD:
        entry = _CANONICAL_LOCK_ENTRIES.get(canonical_key)
        if entry is None:
            entry = _RefCountedLockEntry(lock=threading.Lock(), waiters=0)
            _CANONICAL_LOCK_ENTRIES[canonical_key] = entry
        entry.waiters += 1
    entry.lock.acquire()
    return entry


def _release_thread_lock_entry(canonical_key: str, entry: _RefCountedLockEntry) -> None:
    try:
        entry.lock.release()
    finally:
        with _CANONICAL_LOCK_GUARD:
            entry.waiters -= 1
            if entry.waiters <= 0 and _CANONICAL_LOCK_ENTRIES.get(canonical_key) is entry:
                _CANONICAL_LOCK_ENTRIES.pop(canonical_key, None)


def _try_nonblocking_os_lock(fileno: int) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fileno, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fileno, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _acquire_os_file_lock(lock_fh: Any, lock_path: Path, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    wait_event = threading.Event()
    while True:
        lock_fh.seek(0)
        if _try_nonblocking_os_lock(lock_fh.fileno()):
            return
        if time.monotonic() >= deadline:
            raise ExportPublicationError(
                "ROW_BUSY",
                f"Timed out waiting for canonical file lock '{lock_path.name}'.",
            )
        wait_event.wait(_LOCK_RETRY_STEP_SECONDS)


def _release_os_file_lock(lock_fh: Any, lock_path: Path) -> None:
    try:
        lock_fh.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        logger.debug("Canonical lock unlock skipped for %s: %s", lock_path, exc)


@contextlib.contextmanager
def canonical_file_lock(
    file_path: Union[str, Path],
    *,
    timeout_seconds: Optional[float] = None,
):
    """Acquire ref-counted thread lock and non-unlinking OS lock with bounded LK_NBLCK retry."""
    canonical_key, lock_path = canonical_file_lock_target(file_path)
    eff_timeout = _resolve_lock_timeout(timeout_seconds)
    entry = _acquire_thread_lock_entry(canonical_key)
    lock_fh = None
    locked_os = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = open(lock_path, "a+b")
        _acquire_os_file_lock(lock_fh, lock_path, eff_timeout)
        locked_os = True
        yield lock_path
    finally:
        if locked_os and lock_fh is not None:
            _release_os_file_lock(lock_fh, lock_path)
        if lock_fh is not None:
            lock_fh.close()
        _release_thread_lock_entry(canonical_key, entry)


@contextlib.contextmanager
def canonical_multi_file_lock(
    paths: Sequence[Optional[Union[str, Path]]],
    *,
    timeout_seconds: Optional[float] = None,
):
    """Acquire canonical locks for all non-None paths in deterministic ascending canonical order."""
    unique: Dict[str, Path] = {}
    for raw_path in paths:
        if raw_path is None:
            continue
        key, _ = canonical_file_lock_target(raw_path)
        unique.setdefault(key, Path(raw_path))
    with contextlib.ExitStack() as stack:
        for _key, target in sorted(unique.items(), key=lambda item: item[0]):
            stack.enter_context(canonical_file_lock(target, timeout_seconds=timeout_seconds))
        yield


# ---------------------------------------------------------------------------
# Fail-Closed Boundary, Symlink/Junction, Hardlink & Alias Validation
# ---------------------------------------------------------------------------
def _is_reparse_or_symlink(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    if tag and tag in _REPARSE_LINK_TAGS:
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)


def _lstat_or_missing(path: Path, *, label: str) -> Optional[os.stat_result]:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Inaccessible {label} path '{path.name}': {exc}",
        ) from exc


def _check_utf16_budget_if_win32(path_str: str, *, label: str) -> None:
    if sys.platform != "win32":
        return
    try:
        tsv_contracts.validate_windows_utf16_path_budget(path_str, label=label)
    except tsv_contracts.TsvContractError as exc:
        raise ExportPublicationError(
            "INVALID_PAYLOAD",
            exc.message,
            details={"utf16_budget_exceeded": True},
        ) from exc


def validate_source_file_boundary(
    source_path: Union[str, Path],
    *,
    label: str = "source TSV",
) -> Path:
    """Validate an existing source file BEFORE calling .resolve(), rejecting symlinks/reparse points."""
    raw = Path(os.path.abspath(str(source_path)))
    st = _lstat_or_missing(raw, label=label)
    if st is None:
        raise ExportPublicationError("DESK_FAILED", f"{label} file not found: {raw.name}")
    if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Refusing {label} through symlink, reparse point, or non-regular file '{raw.name}'.",
        )
    parent_st = _lstat_or_missing(raw.parent, label=f"{label} parent")
    if parent_st is not None and (_is_reparse_or_symlink(parent_st) or not stat.S_ISDIR(parent_st.st_mode)):
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Refusing {label} inside redirected parent directory '{raw.parent.name}'.",
        )
    return raw


def paths_alias_same_file(
    path_a: Path,
    path_b: Path,
    *,
    label: str = "export path",
) -> bool:
    """Fail-closed physical alias check between two paths."""
    if canonical_path_str(path_a) == canonical_path_str(path_b):
        return True
    st_a = _lstat_or_missing(path_a, label=label)
    st_b = _lstat_or_missing(path_b, label=label)
    if st_a is None or st_b is None:
        return False
    try:
        return os.path.samefile(path_a, path_b)
    except OSError as exc:
        raise ExportPublicationError("INVALID_STATE", f"Failed alias check for {label}: {exc}") from exc


def _is_allowed_rel_segment(rel_parts: Sequence[str], idx: int, seg: Any, allow_meta: bool) -> bool:
    if not isinstance(seg, str):
        return False
    if (
        allow_meta
        and idx == 1
        and seg == tsv_contracts.EXPORT_META_SUBDIR_NAME
        and rel_parts[0] == tsv_contracts.EXPORT_SUBDIR_NAME
    ):
        return True
    return bundle_contracts.is_safe_path_component(seg, max_len=255)


def _validate_rel_segments(
    rel_parts: Sequence[str],
    *,
    label: str,
    allow_meta_segment: bool = False,
) -> None:
    if not rel_parts:
        raise ExportPublicationError("INVALID_PAYLOAD", f"Empty {label} destination.")
    for idx, seg in enumerate(rel_parts):
        if not _is_allowed_rel_segment(rel_parts, idx, seg, allow_meta_segment):
            raise ExportPublicationError(
                "INVALID_PAYLOAD",
                f"Refusing unsafe {label} path component {tsv_contracts.bounded_diag(seg)}.",
            )


def _validate_root_dir_boundary(root_dir: Path, *, label: str) -> Path:
    root_abs = Path(os.path.abspath(str(root_dir)))
    root_st = _lstat_or_missing(root_abs, label=f"{label} root")
    if root_st is not None:
        if _is_reparse_or_symlink(root_st) or not stat.S_ISDIR(root_st.st_mode):
            raise ExportPublicationError(
                "INVALID_STATE",
                f"Refusing {label} root through symlink, junction, or non-directory '{root_abs.name}'.",
            )
    return Path(os.path.realpath(str(root_abs)))


def _walk_checked_ancestors(
    root_abs: Path,
    root_real: Path,
    parent_segs: Sequence[str],
    *,
    label: str,
) -> Path:
    cur = root_abs
    for seg in parent_segs:
        cur = cur / seg
        st = _lstat_or_missing(cur, label=label)
        if st is None:
            continue
        if _is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
            raise ExportPublicationError(
                "INVALID_STATE",
                f"Refusing {label} through redirected or non-directory parent '{seg}'.",
            )
        cur_real = Path(os.path.realpath(str(cur)))
        if cur_real != root_real and not cur_real.is_relative_to(root_real):
            raise ExportPublicationError(
                "INVALID_STATE",
                f"Refusing {label} through redirected parent directory '{seg}'.",
            )
    return cur


def _inspect_target_boundary(
    root_dir: Path,
    rel_parts: Sequence[str],
    *,
    label: str,
    allow_meta_segment: bool = False,
) -> Tuple[Path, Path, Optional[os.stat_result]]:
    _validate_rel_segments(rel_parts, label=label, allow_meta_segment=allow_meta_segment)
    root_abs = Path(os.path.abspath(str(root_dir)))
    root_real = _validate_root_dir_boundary(root_abs, label=label)
    parent_cur = _walk_checked_ancestors(root_abs, root_real, rel_parts[:-1], label=label)
    candidate = parent_cur / rel_parts[-1]
    target_st = _lstat_or_missing(candidate, label=label)
    if target_st is not None and (_is_reparse_or_symlink(target_st) or not stat.S_ISREG(target_st.st_mode)):
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Refusing {label} at symlink, reparse point, or non-regular target '{candidate.name}'.",
        )
    dest_real = Path(os.path.realpath(str(candidate)))
    if dest_real == root_real or not dest_real.is_relative_to(root_real):
        raise ExportPublicationError("INVALID_PAYLOAD", f"Refusing {label} path escaping authorized directory.")
    _check_utf16_budget_if_win32(str(dest_real), label=label)
    return root_real, dest_real, target_st


def resolve_checked_export_destination(
    root_dir: Path,
    rel_parts: Sequence[str],
    *,
    label: str,
    forbid_alias_paths: Sequence[Path] = (),
    refuse_hardlink_adoption: bool = True,
) -> Path:
    """Validate destination containment, reparse points, hardlinks, aliases, and UTF-16 budget."""
    _root_real, dest_real, target_st = _inspect_target_boundary(root_dir, rel_parts, label=label)
    for forbidden in forbid_alias_paths:
        if paths_alias_same_file(dest_real, Path(forbidden), label=label):
            raise ExportPublicationError("INVALID_STATE", f"Refusing {label} aliasing protected source file.")
    if refuse_hardlink_adoption and target_st is not None and getattr(target_st, "st_nlink", 1) > 1:
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Refusing {label} over hardlinked pre-existing file '{dest_real.name}'.",
        )
    return dest_real


# ---------------------------------------------------------------------------
# Private Metadata, Staging, Proofs, Pending Records & Journals
# ---------------------------------------------------------------------------
def _dest_token(canonical_dest: str) -> str:
    return hashlib.sha256(canonical_dest.encode("utf-8")).hexdigest()[:32]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_strict_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_valid_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


def _private_meta_path(
    root_dir: Path,
    kind: str,
    token: str,
    *,
    label: str,
) -> Tuple[Path, Optional[os.stat_result]]:
    try:
        rel_parts = tsv_contracts.plan_private_metadata_rel_parts(kind, token)
    except tsv_contracts.TsvContractError as exc:
        raise ExportPublicationError("INVALID_PAYLOAD", exc.message) from exc
    _root_real, meta_real, meta_st = _inspect_target_boundary(
        root_dir, rel_parts, label=label, allow_meta_segment=True
    )
    if meta_st is not None and getattr(meta_st, "st_nlink", 1) > 1:
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Refusing hardlinked private metadata file '{meta_real.name}'.",
        )
    return meta_real, meta_st


def _check_private_meta_budgets(root_dir: Path, canonical_dest: str, *, label: str) -> str:
    token = _dest_token(canonical_dest)
    _private_meta_path(root_dir, "proof", token, label=f"{label} proof")
    _private_meta_path(root_dir, "pending", token, label=f"{label} pending proof")
    sample_stage_token = f"st_{os.getpid()}_{'0' * 16}"
    _private_meta_path(root_dir, "staging", sample_stage_token, label=f"{label} staging")
    return token


def _check_unfinished_journals_for_dest(root_dir: Path, canonical_dest: str) -> None:
    root_abs = Path(os.path.abspath(str(root_dir)))
    journal_dir = root_abs / tsv_contracts.EXPORT_SUBDIR_NAME / tsv_contracts.EXPORT_META_SUBDIR_NAME / "j"
    dir_st = _lstat_or_missing(journal_dir, label="journal directory")
    if dir_st is None:
        return
    if _is_reparse_or_symlink(dir_st) or not stat.S_ISDIR(dir_st.st_mode):
        raise ExportPublicationError("INVALID_STATE", "Invalid private journal directory boundary.")
    for entry in sorted(journal_dir.iterdir(), key=lambda p: p.name):
        if entry.suffix != ".kwjournal":
            continue
        _inspect_single_journal(entry, canonical_dest)


def _is_valid_regular_unshared_file(st: os.stat_result) -> bool:
    return not _is_reparse_or_symlink(st) and stat.S_ISREG(st.st_mode) and getattr(st, "st_nlink", 1) <= 1


def _journal_blocks_target(doc: Any, canonical_dest: str) -> bool:
    if not isinstance(doc, dict) or doc.get("state") == "complete":
        return not isinstance(doc, dict)
    targets = doc.get("destinations")
    return not isinstance(targets, list) or canonical_dest in targets


def _inspect_single_journal(journal_path: Path, canonical_dest: str) -> None:
    st = _lstat_or_missing(journal_path, label="journal file")
    if st is None:
        return
    if not _is_valid_regular_unshared_file(st):
        raise ExportPublicationError("INVALID_STATE", f"Corrupt journal boundary '{journal_path.name}'.")
    try:
        doc = json.loads(journal_path.read_bytes().decode("utf-8"))
    except Exception as exc:
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Unreadable or corrupt export journal '{journal_path.name}' blocks destination reuse.",
        ) from exc
    if _journal_blocks_target(doc, canonical_dest):
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Unfinished export journal '{journal_path.name}' blocks reuse of destination.",
        )


def _identity_matches(st: os.stat_result, expected_id: Optional[Tuple[int, int]]) -> bool:
    if expected_id is None or not (expected_id[0] and expected_id[1]):
        return True
    return (int(st.st_dev), int(st.st_ino)) == expected_id


def _cleanup_owned_path(path: Optional[Path], expected_id: Optional[Tuple[int, int]] = None) -> None:
    if path is None:
        return
    try:
        st = os.lstat(path)
    except OSError as exc:
        logger.debug("Cleanup lstat skipped for %s: %s", path, exc)
        return
    if not _identity_matches(st, expected_id):
        return
    try:
        os.unlink(path)
    except OSError as exc:
        logger.debug("Cleanup unlink skipped for %s: %s", path, exc)


def stage_bytes_exclusive_at(temp_path: Path, payload_bytes: bytes) -> Tuple[Path, Tuple[int, int]]:
    """Create parent dir and stage complete bytes exclusively; never unlink on FileExistsError."""
    temp_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd = -1
    created_by_us = False
    identity: Optional[Tuple[int, int]] = None
    try:
        fd = os.open(str(temp_path), flags, 0o644)
        created_by_us = True
        st = os.fstat(fd)
        identity = (int(st.st_dev), int(st.st_ino))
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        return temp_path, identity
    except Exception:
        if fd != -1:
            try:
                os.close(fd)
            except OSError as close_err:
                logger.debug("Close skipped after staging error: %s", close_err)
        if created_by_us:
            _cleanup_owned_path(temp_path, identity)
        raise


def stage_bytes_exclusive_private(
    root_dir: Path,
    op_token: str,
    payload_bytes: bytes,
    *,
    label: str = "export staging",
) -> Tuple[Path, Tuple[int, int]]:
    """Stage complete payload bytes inside private _kardenwort_exports/.m/s/ on the destination volume."""
    stage_path, _ = _private_meta_path(root_dir, "staging", op_token, label=label)
    return stage_bytes_exclusive_at(stage_path, payload_bytes)


def _write_private_json_atomic(
    root_dir: Path,
    kind: str,
    token: str,
    payload: Mapping[str, Any],
    *,
    label: str,
) -> Path:
    target_path, _ = _private_meta_path(root_dir, kind, token, label=label)
    raw = json.dumps(dict(payload), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stage_tok = f"m_{os.getpid()}_{uuid.uuid4().hex[:12]}"
    staged_path, staged_id = stage_bytes_exclusive_private(root_dir, stage_tok, raw, label=f"{label} stage")
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged_path, target_path)
        return target_path
    except Exception:
        _cleanup_owned_path(staged_path, staged_id)
        raise


def _has_valid_meta_envelope_header(raw_obj: Any, required_keys: frozenset[str]) -> bool:
    if not isinstance(raw_obj, dict) or set(raw_obj.keys()) != required_keys:
        return False
    ver = raw_obj.get("schema_version")
    if ver != PROOF_SCHEMA_VERSION or isinstance(ver, bool):
        return False
    return isinstance(raw_obj.get("owner"), dict) and isinstance(raw_obj.get("canonical_dest"), str)


def _validate_proof_dict(raw_obj: Any) -> Optional[Dict[str, Any]]:
    if not _has_valid_meta_envelope_header(raw_obj, _PROOF_REQUIRED_KEYS):
        return None
    op_id = raw_obj.get("operation_id")
    if not isinstance(op_id, str) or not op_id:
        return None
    if not all(_is_strict_nonneg_int(raw_obj.get(k)) for k in ("st_dev", "st_ino", "size", "mtime_ns")):
        return None
    return raw_obj if _is_valid_sha256_hex(raw_obj.get("sha256")) else None


def _validate_pending_dict(raw_obj: Any) -> Optional[Dict[str, Any]]:
    if not _has_valid_meta_envelope_header(raw_obj, _PENDING_REQUIRED_KEYS):
        return None
    if not isinstance(raw_obj.get("operation_id"), str) or not isinstance(raw_obj.get("staged_path"), str):
        return None
    if not _is_strict_nonneg_int(raw_obj.get("expected_size")):
        return None
    return raw_obj if _is_valid_sha256_hex(raw_obj.get("expected_sha256")) else None


def read_ownership_proof(root_dir: Path, canonical_dest: str) -> Dict[str, Any]:
    """Read and strictly validate a private .kwmeta proof file for canonical_dest."""
    token = _dest_token(canonical_dest)
    proof_path, st = _private_meta_path(root_dir, "proof", token, label="ownership proof")
    if st is None:
        return {"status": "missing", "path": proof_path, "data": None}
    try:
        raw = json.loads(proof_path.read_bytes().decode("utf-8"))
    except Exception as exc:
        return {"status": "corrupt", "path": proof_path, "data": None, "error": str(exc)}
    validated = _validate_proof_dict(raw)
    if validated is None:
        return {"status": "corrupt", "path": proof_path, "data": None, "error": "schema mismatch"}
    return {"status": "valid", "path": proof_path, "data": validated}


def read_pending_proof(root_dir: Path, canonical_dest: str) -> Dict[str, Any]:
    """Read and strictly validate a private .kwpend crash-window record for canonical_dest."""
    token = _dest_token(canonical_dest)
    pend_path, st = _private_meta_path(root_dir, "pending", token, label="pending proof")
    if st is None:
        return {"status": "missing", "path": pend_path, "data": None}
    try:
        raw = json.loads(pend_path.read_bytes().decode("utf-8"))
    except Exception as exc:
        return {"status": "corrupt", "path": pend_path, "data": None, "error": str(exc)}
    validated = _validate_pending_dict(raw)
    if validated is None:
        return {"status": "corrupt", "path": pend_path, "data": None, "error": "schema mismatch"}
    return {"status": "valid", "path": pend_path, "data": validated}


def _file_identity_matches_proof(proof: Mapping[str, Any], target_st: os.stat_result) -> bool:
    dev, ino = int(target_st.st_dev), int(target_st.st_ino)
    if dev == 0 or ino == 0:
        return True
    return proof["st_dev"] == dev and proof["st_ino"] == ino


def _proof_matches_file(
    proof: Mapping[str, Any],
    *,
    owner: Mapping[str, Any],
    canonical_dest: str,
    target_st: os.stat_result,
    actual_bytes: bytes,
) -> bool:
    if proof["owner"] != dict(owner) or proof["canonical_dest"] != canonical_dest:
        return False
    if proof["size"] != len(actual_bytes) or proof["size"] != int(target_st.st_size):
        return False
    return proof["sha256"] == _sha256_bytes(actual_bytes) and _file_identity_matches_proof(proof, target_st)


def _build_proof_payload(
    *,
    owner: Mapping[str, Any],
    canonical_dest: str,
    operation_id: str,
    target_st: os.stat_result,
    payload_sha: str,
    payload_size: int,
) -> Dict[str, Any]:
    return {
        "schema_version": PROOF_SCHEMA_VERSION,
        "owner": dict(owner),
        "canonical_dest": canonical_dest,
        "operation_id": operation_id,
        "st_dev": int(target_st.st_dev),
        "st_ino": int(target_st.st_ino),
        "size": int(payload_size),
        "mtime_ns": int(target_st.st_mtime_ns),
        "sha256": payload_sha,
    }


def _remove_pending_if_op(root_dir: Path, canonical_dest: str, operation_id: Optional[str] = None) -> None:
    pend = read_pending_proof(root_dir, canonical_dest)
    if pend["status"] == "missing":
        return
    if operation_id is not None and pend["status"] == "valid":
        if pend["data"]["operation_id"] != operation_id:
            return
    _cleanup_owned_path(pend["path"])


# ---------------------------------------------------------------------------
# Transfer-Before-Proof Content Guard & Pending Crash-Window Recovery
# ---------------------------------------------------------------------------
def _bytes_have_raw_transfer_marker(raw_bytes: bytes) -> bool:
    head = raw_bytes[:4096]
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    for line in head.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"#"):
            if b"kardenwort-desk-tsv-meta" in stripped:
                return True
            continue
        break
    return False


def _is_protected_transfer_or_invalid_tsv(
    raw_bytes: bytes,
    *,
    is_tsv: bool,
    mapping: Any = None,
) -> bool:
    if _bytes_have_raw_transfer_marker(raw_bytes):
        return True
    if not is_tsv:
        return False
    try:
        info = tsv_contracts.classify_tsv_bytes(raw_bytes, mapping=mapping, label="existing destination TSV")
    except tsv_contracts.TsvContractError:
        return True
    return info["kind"] == "versioned_transfer"


def _validated_pending_staged_path(root_dir: Path, raw_staged: str) -> Optional[Path]:
    if not raw_staged:
        return None
    staging_root = Path(os.path.realpath(str(
        Path(os.path.abspath(str(root_dir)))
        / tsv_contracts.EXPORT_SUBDIR_NAME
        / tsv_contracts.EXPORT_META_SUBDIR_NAME
        / "s"
    )))
    cand = Path(os.path.abspath(raw_staged))
    st = _lstat_or_missing(cand, label="pending staged file")
    if st is None or _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
        return None
    cand_real = Path(os.path.realpath(str(cand)))
    if not cand_real.is_relative_to(staging_root) or cand_real.suffix != ".kwstage":
        return None
    return cand_real


def _finalize_pending_recovery(
    *,
    root_dir: Path,
    dest_real: Path,
    canonical_dest: str,
    pending: Mapping[str, Any],
    staged_to_unlink: Optional[Path],
    expected_bytes: bytes,
    label: str,
) -> os.stat_result:
    if staged_to_unlink is not None:
        _cleanup_owned_path(staged_to_unlink)
    new_st = _lstat_or_missing(dest_real, label=label)
    if new_st is None or getattr(new_st, "st_nlink", 1) != 1:
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Refusing {label}: destination '{dest_real.name}' remains hardlinked after staged cleanup.",
        )
    proof_doc = _build_proof_payload(
        owner=pending["owner"],
        canonical_dest=canonical_dest,
        operation_id=pending["operation_id"],
        target_st=new_st,
        payload_sha=pending["expected_sha256"],
        payload_size=len(expected_bytes),
    )
    _write_private_json_atomic(root_dir, "proof", _dest_token(canonical_dest), proof_doc, label=f"{label} proof")
    _remove_pending_if_op(root_dir, canonical_dest, pending["operation_id"])
    return new_st


def _resolve_pending_hardlink_stage(
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    pending: Mapping[str, Any],
) -> Tuple[bool, Optional[Path]]:
    nlink = getattr(target_st, "st_nlink", 1)
    if nlink == 1:
        return True, None
    if nlink != 2:
        return False, None
    staged_p = _validated_pending_staged_path(root_dir, pending["staged_path"])
    if staged_p is None or not os.path.samefile(staged_p, dest_real):
        return False, None
    return True, staged_p


def _matching_pending_for_owner(
    root_dir: Path,
    canonical_dest: str,
    owner: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    pend_info = read_pending_proof(root_dir, canonical_dest)
    if pend_info["status"] != "valid":
        return None
    pending = pend_info["data"]
    if pending["owner"] != dict(owner) or pending["canonical_dest"] != canonical_dest:
        return None
    return pending


def _try_recover_pending_for_owner(
    *,
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    owner: Mapping[str, Any],
    canonical_dest: str,
    mutate: bool,
    label: str,
) -> Optional[Dict[str, Any]]:
    pending = _matching_pending_for_owner(root_dir, canonical_dest, owner)
    if pending is None:
        return None
    ok_link, staged_to_unlink = _resolve_pending_hardlink_stage(root_dir, dest_real, target_st, pending)
    if not ok_link:
        return None
    actual_bytes = dest_real.read_bytes()
    if len(actual_bytes) != pending["expected_size"] or _sha256_bytes(actual_bytes) != pending["expected_sha256"]:
        return None
    if not mutate:
        return {"status": "owned_repeat", "st": target_st, "bytes": actual_bytes, "reason": "recovered_pending_proof"}
    final_st = _finalize_pending_recovery(
        root_dir=root_dir,
        dest_real=dest_real,
        canonical_dest=canonical_dest,
        pending=pending,
        staged_to_unlink=staged_to_unlink,
        expected_bytes=actual_bytes,
        label=label,
    )
    return {"status": "owned_repeat", "st": final_st, "bytes": actual_bytes, "reason": "recovered_pending_proof"}


def _divert_or_refuse(allow_divert: bool, reason: str, message: str) -> Dict[str, Any]:
    if allow_divert:
        return {"status": "divert", "reason": reason}
    raise ExportPublicationError("INVALID_STATE", message)


def _read_existing_or_fail(dest_real: Path, *, label: str) -> bytes:
    try:
        return dest_real.read_bytes()
    except OSError as exc:
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Unreadable {label} destination '{dest_real.name}': {exc}",
        ) from exc


def _classify_hardlinked_existing(
    *,
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    owner: Mapping[str, Any],
    canonical_dest: str,
    mutate_recover: bool,
    label: str,
) -> Dict[str, Any]:
    rec = _try_recover_pending_for_owner(
        root_dir=root_dir, dest_real=dest_real, target_st=target_st,
        owner=owner, canonical_dest=canonical_dest, mutate=mutate_recover, label=label,
    )
    if rec is not None:
        return {**rec, "dest": dest_real, "canonical_dest": canonical_dest}
    raise ExportPublicationError(
        "INVALID_STATE",
        f"Refusing {label} over hardlinked pre-existing file '{dest_real.name}'.",
    )


def _classify_existing_file(
    *,
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    owner: Mapping[str, Any],
    canonical_dest: str,
    is_tsv: bool,
    label: str,
    mapping: Any,
    allow_divert: bool,
    mutate_recover: bool,
) -> Dict[str, Any]:
    if getattr(target_st, "st_nlink", 1) > 1:
        return _classify_hardlinked_existing(
            root_dir=root_dir, dest_real=dest_real, target_st=target_st,
            owner=owner, canonical_dest=canonical_dest, mutate_recover=mutate_recover, label=label,
        )
    existing_bytes = _read_existing_or_fail(dest_real, label=label)
    if _is_protected_transfer_or_invalid_tsv(existing_bytes, is_tsv=is_tsv, mapping=mapping):
        return _divert_or_refuse(
            allow_divert,
            "protected_transfer_at_flat_destination",
            f"Refusing {label}: protected versioned Desk transfer occupies '{dest_real.name}'.",
        )
    rec1 = _try_recover_pending_for_owner(
        root_dir=root_dir, dest_real=dest_real, target_st=target_st,
        owner=owner, canonical_dest=canonical_dest, mutate=mutate_recover, label=label,
    )
    if rec1 is not None:
        return {**rec1, "dest": dest_real, "canonical_dest": canonical_dest}
    proof_info = read_ownership_proof(root_dir, canonical_dest)
    if proof_info["status"] == "valid" and _proof_matches_file(
        proof_info["data"], owner=owner, canonical_dest=canonical_dest,
        target_st=target_st, actual_bytes=existing_bytes,
    ):
        return {
            "status": "owned_repeat",
            "dest": dest_real,
            "canonical_dest": canonical_dest,
            "st": target_st,
            "sha256": proof_info["data"]["sha256"],
            "reason": "verified_same_owner_repeat",
        }
    return _divert_or_refuse(
        allow_divert,
        "unproven_or_foreign_flat_destination",
        f"Refusing {label}: existing file '{dest_real.name}' lacks matching ownership proof.",
    )


def _inspect_candidate_boundary_or_divert(
    root_dir: Path,
    rel_parts: Sequence[str],
    *,
    label: str,
    allow_divert: bool,
) -> Tuple[Optional[Path], Optional[os.stat_result], Optional[str]]:
    try:
        _root_real, dest_real, target_st = _inspect_target_boundary(root_dir, rel_parts, label=label)
        _check_private_meta_budgets(root_dir, os.path.normcase(str(dest_real)), label=label)
        return dest_real, target_st, None
    except ExportPublicationError as exc:
        if allow_divert and exc.details.get("utf16_budget_exceeded"):
            return None, None, "flat_path_exceeds_windows_budget"
        raise


def _classify_candidate_destination(
    *,
    root_dir: Path,
    rel_parts: Sequence[str],
    owner: Mapping[str, Any],
    is_tsv: bool,
    label: str,
    forbid_alias_paths: Sequence[Path],
    mapping: Any,
    allow_divert: bool,
    mutate_recover: bool,
) -> Dict[str, Any]:
    dest_real, target_st, budget_divert = _inspect_candidate_boundary_or_divert(
        root_dir, rel_parts, label=label, allow_divert=allow_divert
    )
    if budget_divert is not None:
        return {"status": "divert", "reason": budget_divert}
    assert dest_real is not None
    canonical_dest = os.path.normcase(str(dest_real))
    _check_unfinished_journals_for_dest(root_dir, canonical_dest)
    for forbidden in forbid_alias_paths:
        if paths_alias_same_file(dest_real, Path(forbidden), label=label):
            return _divert_or_refuse(
                allow_divert,
                "source_alias_at_flat_destination",
                f"Refusing {label} aliasing protected source file.",
            )
    if target_st is None:
        reason = "unused_flat_destination" if allow_divert else "unused_owner_destination"
        return {"status": "fresh", "dest": dest_real, "canonical_dest": canonical_dest, "reason": reason}
    return _classify_existing_file(
        root_dir=root_dir,
        dest_real=dest_real,
        target_st=target_st,
        owner=owner,
        canonical_dest=canonical_dest,
        is_tsv=is_tsv,
        label=label,
        mapping=mapping,
        allow_divert=allow_divert,
        mutate_recover=mutate_recover,
    )


def _assert_no_member_aliases(classified: Sequence[Mapping[str, Any]], *, label: str) -> None:
    seen: List[Path] = []
    for item in classified:
        dest = item["dest"]
        for prior in seen:
            if paths_alias_same_file(dest, prior, label=label):
                raise ExportPublicationError("INVALID_STATE", f"Refusing {label}: paired outputs alias one another.")
        seen.append(dest)


def _preflight_member_set_at(
    *,
    root_dir: Path,
    member_specs: Sequence[Mapping[str, Any]],
    use_flat: bool,
    forbid_alias_paths: Sequence[Path],
    label: str,
    mapping: Any,
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    classified: List[Dict[str, Any]] = []
    divert_reason: Optional[str] = None
    for spec in member_specs:
        rel_parts = spec["flat_rel_parts"] if use_flat else spec["owner_rel_parts"]
        res = _classify_candidate_destination(
            root_dir=root_dir,
            rel_parts=rel_parts,
            owner=spec["owner"],
            is_tsv=bool(spec.get("is_tsv", True)),
            label=label,
            forbid_alias_paths=forbid_alias_paths,
            mapping=mapping,
            allow_divert=use_flat,
            mutate_recover=False,
        )
        if res["status"] == "divert":
            divert_reason = divert_reason or res["reason"]
        else:
            classified.append({**res, "role": spec["role"], "rel_parts": tuple(rel_parts), "spec": spec})
    if divert_reason is not None:
        return None, divert_reason
    _assert_no_member_aliases(classified, label=label)
    return classified, None


def _summarize_admission_reason(classified: Sequence[Mapping[str, Any]], *, default_reason: str) -> str:
    if any(item["status"] == "owned_repeat" for item in classified):
        return "verified_same_owner_repeat"
    return default_reason


def preflight_publication_set(
    root_dir: Path,
    member_specs: Sequence[Mapping[str, Any]],
    *,
    forbid_alias_paths: Sequence[Path] = (),
    label: str = "export",
    mapping: Any = None,
) -> Dict[str, Any]:
    """Read-only preflight choosing legacy_flat or owner_contained for all members as one unit."""
    all_have_flat = all(spec.get("flat_rel_parts") is not None for spec in member_specs)
    relocated = False
    reason = "owner_policy_required"
    if all_have_flat:
        flat_res, divert_reason = _preflight_member_set_at(
            root_dir=root_dir, member_specs=member_specs, use_flat=True,
            forbid_alias_paths=forbid_alias_paths, label=label, mapping=mapping,
        )
        if flat_res is not None:
            return {
                "mode": tsv_contracts.EXPORT_DEST_MODE_LEGACY_FLAT,
                "relocated": False,
                "reason": _summarize_admission_reason(flat_res, default_reason="unused_flat_destination"),
                "targets": flat_res,
            }
        relocated = True
        reason = divert_reason or "unproven_or_foreign_flat_destination"
    owner_res, _ = _preflight_member_set_at(
        root_dir=root_dir, member_specs=member_specs, use_flat=False,
        forbid_alias_paths=forbid_alias_paths, label=label, mapping=mapping,
    )
    assert owner_res is not None
    final_reason = reason if relocated else _summarize_admission_reason(owner_res, default_reason=reason)
    return {
        "mode": tsv_contracts.EXPORT_DEST_MODE_OWNER_CONTAINED,
        "relocated": relocated,
        "reason": final_reason,
        "targets": owner_res,
    }


# ---------------------------------------------------------------------------
# Atomic Exclusive Fresh Publication & Verified Repeat Replacement
# ---------------------------------------------------------------------------
def _hardlink_unsupported(error: OSError) -> bool:
    if getattr(error, "winerror", None) in (1, 17, 50):
        return True
    unsupported = {
        errno.EXDEV,
        errno.EPERM,
        errno.EACCES,
        getattr(errno, "ENOTSUP", -1),
        getattr(errno, "EOPNOTSUPP", -1),
    }
    return error.errno in unsupported


def _publish_fresh_exclusive(staged_path: Path, dest_path: Path, staged_id: Tuple[int, int]) -> None:
    try:
        os.link(staged_path, dest_path)
    except FileExistsError as exc:
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Competing writer created '{dest_path.name}' before exclusive publication.",
        ) from exc
    except OSError as exc:
        if not _hardlink_unsupported(exc):
            raise
        if os.name != "nt":
            raise ExportPublicationError(
                "INVALID_STATE",
                f"Exclusive fresh publication is unsupported on filesystem for '{dest_path.name}'.",
            ) from exc
        try:
            os.rename(staged_path, dest_path)
            return
        except FileExistsError as ren_exc:
            raise ExportPublicationError(
                "INVALID_STATE",
                f"Competing writer created '{dest_path.name}' before exclusive publication.",
            ) from ren_exc
    _cleanup_owned_path(staged_path, staged_id)


def _assert_repeat_identity_unchanged(
    dest_path: Path,
    prior_st: os.stat_result,
    *,
    label: str,
) -> None:
    cur_st = _lstat_or_missing(dest_path, label=label)
    if cur_st is None or _is_reparse_or_symlink(cur_st) or getattr(cur_st, "st_nlink", 1) > 1:
        raise ExportPublicationError("INVALID_STATE", f"Destination '{dest_path.name}' changed before replacement.")
    if int(prior_st.st_dev) != 0 and int(prior_st.st_ino) != 0:
        if (int(cur_st.st_dev), int(cur_st.st_ino)) != (int(prior_st.st_dev), int(prior_st.st_ino)):
            raise ExportPublicationError(
                "INVALID_STATE",
                f"Destination '{dest_path.name}' file identity changed before replacement.",
            )


def _write_final_proof_or_report_partial(
    *,
    root_dir: Path,
    dest_path: Path,
    canonical_dest: str,
    owner: Mapping[str, Any],
    operation_id: str,
    payload_bytes: bytes,
    payload_sha: str,
    save_to_favorites: bool,
    label: str,
) -> None:
    try:
        final_st = _lstat_or_missing(dest_path, label=label)
        if final_st is None or getattr(final_st, "st_nlink", 1) != 1:
            raise ExportPublicationError("INVALID_STATE", f"Published '{dest_path.name}' has unexpected link state.")
        proof_doc = _build_proof_payload(
            owner=owner,
            canonical_dest=canonical_dest,
            operation_id=operation_id,
            target_st=final_st,
            payload_sha=payload_sha,
            payload_size=len(payload_bytes),
        )
        _write_private_json_atomic(root_dir, "proof", _dest_token(canonical_dest), proof_doc, label=f"{label} proof")
        _remove_pending_if_op(root_dir, canonical_dest, operation_id)
    except Exception as exc:
        _remove_pending_if_op(root_dir, canonical_dest, operation_id)
        raise ExportPublicationError(
            "DESK_FAILED",
            f"Export published to '{dest_path.name}', but recording ownership proof failed: {exc}",
            details={
                "export_effects": {
                    "prepared": True,
                    "favorites_saved": bool(save_to_favorites),
                    "published_artifact": str(dest_path),
                    "source_selection_state": "skipped",
                    "import_state": "not_requested",
                },
                "published_artifact": str(dest_path),
                "proof_failed": True,
            },
        ) from exc


def _publish_one_member_locked(
    *,
    root_dir: Path,
    rechecked: Mapping[str, Any],
    payload_bytes: bytes,
    operation_id: str,
    label: str,
    save_to_favorites: bool,
) -> Dict[str, Any]:
    spec = rechecked["spec"]
    dest_path: Path = rechecked["dest"]
    canonical_dest: str = rechecked["canonical_dest"]
    payload_sha = _sha256_bytes(payload_bytes)
    stage_tok = f"s_{os.getpid()}_{uuid.uuid4().hex[:12]}"
    staged_path, staged_id = stage_bytes_exclusive_private(root_dir, stage_tok, payload_bytes, label=f"{label} stage")
    pending_doc = {
        "schema_version": PROOF_SCHEMA_VERSION,
        "owner": dict(spec["owner"]),
        "canonical_dest": canonical_dest,
        "operation_id": operation_id,
        "staged_path": str(staged_path),
        "expected_size": len(payload_bytes),
        "expected_sha256": payload_sha,
    }
    published = False
    try:
        _write_private_json_atomic(
            root_dir, "pending", _dest_token(canonical_dest), pending_doc, label=f"{label} pending"
        )
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if rechecked["status"] == "fresh":
            _publish_fresh_exclusive(staged_path, dest_path, staged_id)
        else:
            _assert_repeat_identity_unchanged(dest_path, rechecked["st"], label=label)
            os.replace(staged_path, dest_path)
        published = True
    except Exception:
        if not published:
            _cleanup_owned_path(staged_path, staged_id)
            _remove_pending_if_op(root_dir, canonical_dest, operation_id)
        raise
    _write_final_proof_or_report_partial(
        root_dir=root_dir,
        dest_path=dest_path,
        canonical_dest=canonical_dest,
        owner=spec["owner"],
        operation_id=operation_id,
        payload_bytes=payload_bytes,
        payload_sha=payload_sha,
        save_to_favorites=save_to_favorites,
        label=label,
    )
    return {"role": rechecked["role"], "dest": dest_path, "canonical_dest": canonical_dest, "sha256": payload_sha}


def _recheck_all_members_locked(
    *,
    root_dir: Path,
    admission: Mapping[str, Any],
    forbid_alias_paths: Sequence[Path],
    label: str,
    mapping: Any,
) -> List[Dict[str, Any]]:
    is_flat = admission["mode"] == tsv_contracts.EXPORT_DEST_MODE_LEGACY_FLAT
    checked: List[Dict[str, Any]] = []
    for target_info in admission["targets"]:
        spec = target_info["spec"]
        rechecked = _classify_candidate_destination(
            root_dir=root_dir,
            rel_parts=target_info["rel_parts"],
            owner=spec["owner"],
            is_tsv=bool(spec.get("is_tsv", True)),
            label=label,
            forbid_alias_paths=forbid_alias_paths,
            mapping=mapping,
            allow_divert=is_flat,
            mutate_recover=True,
        )
        if rechecked["status"] == "divert":
            raise RestartAdmissionSignal(rechecked["reason"])
        checked.append({**target_info, **rechecked})
    _assert_no_member_aliases(checked, label=label)
    return checked


def publish_member_set_locked(
    *,
    root_dir: Path,
    admission: Mapping[str, Any],
    payloads_by_role: Mapping[str, bytes],
    operation_id: Optional[str] = None,
    label: str = "export",
    save_to_favorites: bool = True,
    forbid_alias_paths: Sequence[Path] = (),
    mapping: Any = None,
) -> Dict[str, Any]:
    """Revalidate and publish all admitted members while caller holds sorted destination locks."""
    op_id = operation_id or f"pub_{os.getpid()}_{uuid.uuid4().hex[:12]}"
    rechecked_targets = _recheck_all_members_locked(
        root_dir=root_dir, admission=admission,
        forbid_alias_paths=forbid_alias_paths, label=label, mapping=mapping,
    )
    published_by_role: Dict[str, Dict[str, Any]] = {}
    for target_info in rechecked_targets:
        role = target_info["role"]
        published_by_role[role] = _publish_one_member_locked(
            root_dir=root_dir,
            rechecked=target_info,
            payload_bytes=payloads_by_role[role],
            operation_id=op_id,
            label=label,
            save_to_favorites=save_to_favorites,
        )
    return {
        "operation_id": op_id,
        "destination_mode": admission["mode"],
        "destination_relocated": bool(admission["relocated"]),
        "destination_reason": admission["reason"],
        "published": published_by_role,
    }


def publish_export_set(
    *,
    root_dir: Path,
    member_specs: Sequence[Mapping[str, Any]],
    payloads_by_role: Mapping[str, bytes],
    extra_lock_paths: Sequence[Optional[Path]] = (),
    forbid_alias_paths: Sequence[Path] = (),
    label: str = "export",
    mapping: Any = None,
    save_to_favorites: bool = True,
    max_retries: int = 3,
) -> Dict[str, Any]:
    """Preflight, acquire sorted canonical locks, revalidate, and publish a single or paired export."""
    for _attempt in range(max_retries):
        admission = preflight_publication_set(
            root_dir, member_specs, forbid_alias_paths=forbid_alias_paths, label=label, mapping=mapping
        )
        lock_targets: List[Optional[Path]] = list(extra_lock_paths) + [t["dest"] for t in admission["targets"]]
        try:
            with canonical_multi_file_lock(lock_targets):
                return publish_member_set_locked(
                    root_dir=root_dir,
                    admission=admission,
                    payloads_by_role=payloads_by_role,
                    label=label,
                    save_to_favorites=save_to_favorites,
                    forbid_alias_paths=forbid_alias_paths,
                    mapping=mapping,
                )
        except RestartAdmissionSignal:
            continue
    raise ExportPublicationError(
        "ROW_STALE",
        f"Export admission for {label} exceeded retry bound due to concurrent destination changes.",
    )


def publish_direct_study_file(
    dest_path: Path,
    payload_bytes: bytes,
    *,
    mapping: Any = None,
    label: str = "direct study TSV",
) -> Dict[str, Any]:
    """Safely publish a standalone study TSV through unified boundary, transfer, and proof checks."""
    dest_abs = Path(os.path.abspath(str(dest_path)))
    root_dir = dest_abs.parent
    rel_parts = (dest_abs.name,)
    owner = {
        "kind": "direct_study_tsv",
        "canonical_dest": canonical_path_str(dest_abs),
        "component": "study_tsv",
    }
    member_spec = {
        "role": "study_tsv",
        "owner": owner,
        "flat_rel_parts": None,
        "owner_rel_parts": rel_parts,
        "is_tsv": True,
    }
    admission = preflight_publication_set(root_dir, (member_spec,), label=label, mapping=mapping)
    with canonical_file_lock(dest_abs):
        return publish_member_set_locked(
            root_dir=root_dir,
            admission=admission,
            payloads_by_role={"study_tsv": payload_bytes},
            label=label,
            save_to_favorites=True,
            mapping=mapping,
        )
