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
JOURNAL_SCHEMA_VERSION = 1
DEFAULT_LOCK_TIMEOUT_SECONDS = 15.0
MAX_PRIVATE_META_BYTES = 1 * 1024 * 1024
MAX_EXISTING_DEST_READ_BYTES = 20 * 1024 * 1024
_STREAM_CHUNK_BYTES = 65536
_TRANSFER_HEAD_BYTES = 4096
_WIN_DELETE_ACCESS = 0x00010000
_WIN_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_WIN_OPEN_EXISTING = 3
_WIN_FILE_ATTRIBUTE_NORMAL = 0x00000080
_WIN_ERROR_SHARING_VIOLATION = 32
_WIN_ERROR_LOCK_VIOLATION = 33
_VALID_JOURNAL_STATES = frozenset({"prepared", "replacing", "rolling_back", "uncertain", "complete"})
_CLEAN_ROLLBACK_STATES = frozenset({"unchanged", "restored", "removed", "absent"})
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


class _JournalAckError(RuntimeError):
    """Internal signal raised when recording a post-write journal acknowledgement fails."""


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


def _is_valid_real_dir(st: Optional[os.stat_result]) -> bool:
    return st is not None and not _is_reparse_or_symlink(st) and stat.S_ISDIR(st.st_mode)


def _is_valid_real_reg(st: Optional[os.stat_result]) -> bool:
    return st is not None and not _is_reparse_or_symlink(st) and stat.S_ISREG(st.st_mode)


def _ensure_non_symlink_lock_dir(lock_dir: Path) -> None:
    pre_st = _lstat_or_missing(lock_dir, label="canonical lock directory")
    if pre_st is not None and not _is_valid_real_dir(pre_st):
        raise ExportPublicationError("INVALID_STATE", "Refusing canonical lock inside invalid directory.")
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExportPublicationError("INVALID_STATE", "Cannot prepare canonical lock directory.") from exc
    post_st = _lstat_or_missing(lock_dir, label="canonical lock directory")
    if not _is_valid_real_dir(post_st):
        raise ExportPublicationError("INVALID_STATE", "Refusing canonical lock inside redirected directory.")


def _verify_opened_lock_identity(lock_path: Path, fd: int) -> None:
    fst = os.fstat(fd)
    if not stat.S_ISREG(fst.st_mode):
        raise ExportPublicationError("INVALID_STATE", f"Refusing non-regular lock '{lock_path.name}'.")
    post_st = _lstat_or_missing(lock_path, label="canonical lock file")
    if not _is_valid_real_reg(post_st) or not _stat_identities_match(fst, post_st):
        raise ExportPublicationError("INVALID_STATE", f"Refusing redirected or mismatched lock '{lock_path.name}'.")


def _open_non_symlink_lock_file(lock_path: Path):
    st = _lstat_or_missing(lock_path, label="canonical lock file")
    if st is not None and not _is_valid_real_reg(st):
        raise ExportPublicationError("INVALID_STATE", f"Refusing symlink or non-regular lock '{lock_path.name}'.")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        raise ExportPublicationError("INVALID_STATE", f"Cannot open canonical lock '{lock_path.name}'.") from exc
    try:
        _verify_opened_lock_identity(lock_path, fd)
        return os.fdopen(fd, "r+b")
    except Exception:
        os.close(fd)
        raise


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
        _ensure_non_symlink_lock_dir(lock_path.parent)
        lock_fh = _open_non_symlink_lock_file(lock_path)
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
    raw = str(path)
    if "\x00" in raw:
        raise ExportPublicationError("INVALID_STATE", f"Invalid {label} path containing NUL byte.")
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ExportPublicationError("INVALID_STATE", f"Invalid {label} path.") from exc
    except OSError as exc:
        raise ExportPublicationError("INVALID_STATE", f"Inaccessible {label} path '{path.name}'.") from exc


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
    raw_str = str(source_path)
    if "\x00" in raw_str:
        raise ExportPublicationError("INVALID_PAYLOAD", f"Invalid {label} path containing NUL byte.")
    raw = Path(os.path.abspath(raw_str))
    st = _lstat_or_missing(raw, label=label)
    if st is None:
        raise ExportPublicationError("DESK_FAILED", f"{label} file not found: {raw.name}")
    if not _is_valid_real_reg(st):
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Refusing {label} through symlink, reparse point, or non-regular file '{raw.name}'.",
        )
    parent_st = _lstat_or_missing(raw.parent, label=f"{label} parent")
    if parent_st is not None and not _is_valid_real_dir(parent_st):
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
        raise ExportPublicationError("INVALID_STATE", f"Failed alias check for {label}.") from exc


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


def _is_strict_pos_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _valid_dev_ino_pair(dev: Any, ino: Any) -> Optional[Tuple[int, int]]:
    if _is_strict_pos_int(dev) and _is_strict_pos_int(ino):
        return (int(dev), int(ino))
    return None


def _stat_identities_match(st_a: os.stat_result, st_b: os.stat_result) -> bool:
    pair_a = _valid_dev_ino_pair(getattr(st_a, "st_dev", None), getattr(st_a, "st_ino", None))
    pair_b = _valid_dev_ino_pair(getattr(st_b, "st_dev", None), getattr(st_b, "st_ino", None))
    return pair_a is not None and pair_b is not None and pair_a == pair_b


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


def _check_unfinished_journals_for_dest(
    root_dir: Path,
    canonical_dest: str,
    owner: Optional[Mapping[str, Any]] = None,
) -> None:
    root_abs = Path(os.path.abspath(str(root_dir)))
    journal_dir = root_abs / tsv_contracts.EXPORT_SUBDIR_NAME / tsv_contracts.EXPORT_META_SUBDIR_NAME / "j"
    dir_st = _lstat_or_missing(journal_dir, label="journal directory")
    if dir_st is None:
        return
    if _is_reparse_or_symlink(dir_st) or not stat.S_ISDIR(dir_st.st_mode):
        raise ExportPublicationError("INVALID_STATE", "Invalid private journal directory boundary.")
    owner_json = tsv_contracts.canonical_export_owner_json(owner) if owner is not None else None
    for entry in sorted(journal_dir.iterdir(), key=lambda p: p.name):
        if entry.suffix != ".kwjournal":
            continue
        _inspect_single_journal(entry, canonical_dest, owner_json)


def _is_valid_regular_unshared_file(st: os.stat_result) -> bool:
    return not _is_reparse_or_symlink(st) and stat.S_ISREG(st.st_mode) and getattr(st, "st_nlink", 1) <= 1


def _is_valid_journal_header(doc: Any) -> bool:
    if not isinstance(doc, dict):
        return False
    ver = doc.get("schema_version")
    op_id = doc.get("operation_id")
    if ver != JOURNAL_SCHEMA_VERSION or isinstance(ver, bool):
        return False
    return isinstance(op_id, str) and bool(op_id) and doc.get("state") in _VALID_JOURNAL_STATES


def _all_nonempty_strs(seq: Any) -> bool:
    if not isinstance(seq, list):
        return False
    return all(isinstance(item, str) and bool(item) for item in seq)


def _all_strs(seq: Any) -> bool:
    return isinstance(seq, list) and all(isinstance(item, str) for item in seq)


def _all_dicts(seq: Any) -> bool:
    return isinstance(seq, list) and all(isinstance(item, dict) for item in seq)


def _is_valid_journal_lists(doc: Mapping[str, Any]) -> bool:
    return (
        _all_nonempty_strs(doc.get("destinations"))
        and _all_strs(doc.get("owners", []))
        and _all_dicts(doc.get("components", []))
    )


def _journal_blocks_target(doc: Any, canonical_dest: str, owner_json: Optional[str] = None) -> bool:
    if not _is_valid_journal_header(doc) or not _is_valid_journal_lists(doc):
        return True
    if doc["state"] == "complete":
        return False
    if canonical_dest in doc["destinations"]:
        return True
    return owner_json is not None and owner_json in doc.get("owners", ())


def _journal_block_details(doc: Any, dest_name: str) -> Dict[str, Any]:
    op_id = doc.get("operation_id") if isinstance(doc, dict) and isinstance(doc.get("operation_id"), str) else ""
    hint = (
        f"Reconcile unfinished export operation {op_id} before retrying."
        if op_id
        else f"Reconcile corrupt export journal blocking '{dest_name}' before retrying."
    )
    out: Dict[str, Any] = {"reconciliation": hint}
    if op_id:
        out["operation_id"] = op_id
    return out


def _read_bounded_bytes(path: Path, *, max_bytes: int, label: str) -> bytes:
    if "\x00" in str(path):
        raise ExportPublicationError("INVALID_STATE", f"Invalid {label} path containing NUL byte.")
    try:
        with open(path, "rb") as fh:
            raw = fh.read(max_bytes + 1)
    except (OSError, ValueError) as exc:
        raise ExportPublicationError("INVALID_STATE", f"Unreadable {label} '{path.name}'.") from exc
    if len(raw) > max_bytes:
        raise ExportPublicationError("INVALID_STATE", f"Oversized {label} '{path.name}' exceeds size limit.")
    return raw


def _read_private_json_bounded(path: Path, st: os.stat_result, *, label: str) -> Any:
    if int(st.st_size) > MAX_PRIVATE_META_BYTES:
        raise ExportPublicationError("INVALID_STATE", f"Oversized {label} '{path.name}' exceeds size limit.")
    raw = _read_bounded_bytes(path, max_bytes=MAX_PRIVATE_META_BYTES, label=label)
    return json.loads(raw.decode("utf-8"))


def _read_existing_head_or_fail(dest_real: Path, *, max_bytes: int = _TRANSFER_HEAD_BYTES, label: str) -> bytes:
    if "\x00" in str(dest_real):
        raise ExportPublicationError("INVALID_STATE", f"Invalid {label} path containing NUL byte.")
    try:
        with open(dest_real, "rb") as fh:
            return fh.read(max_bytes)
    except (OSError, ValueError) as exc:
        raise ExportPublicationError("INVALID_STATE", f"Unreadable {label} destination '{dest_real.name}'.") from exc


def _stream_file_sha256_and_size(path: Path, *, label: str) -> Tuple[str, int]:
    if "\x00" in str(path):
        raise ExportPublicationError("INVALID_STATE", f"Invalid {label} path containing NUL byte.")
    digest = hashlib.sha256()
    total = 0
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                total += len(chunk)
    except (OSError, ValueError) as exc:
        raise ExportPublicationError("INVALID_STATE", f"Unreadable {label} '{path.name}'.") from exc
    return digest.hexdigest(), total


def _inspect_single_journal(
    journal_path: Path,
    canonical_dest: str,
    owner_json: Optional[str] = None,
) -> None:
    st = _lstat_or_missing(journal_path, label="journal file")
    if st is None:
        return
    dest_name = Path(canonical_dest).name
    if not _is_valid_regular_unshared_file(st):
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Corrupt export journal boundary blocks reuse of '{dest_name}'.",
            details=_journal_block_details(None, dest_name),
        )
    try:
        doc = _read_private_json_bounded(journal_path, st, label="export journal")
    except Exception as exc:
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Unreadable or corrupt export journal blocks reuse of '{dest_name}'.",
            details=_journal_block_details(None, dest_name),
        ) from exc
    if _journal_blocks_target(doc, canonical_dest, owner_json):
        details = _journal_block_details(doc, dest_name)
        op_tag = f" ({details['operation_id']})" if details.get("operation_id") else ""
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Unfinished or invalid export journal{op_tag} blocks reuse of '{dest_name}'.",
            details=details,
        )


def _identity_matches(st: os.stat_result, expected_id: Optional[Tuple[int, int]]) -> bool:
    if expected_id is None:
        return True
    if not isinstance(expected_id, tuple) or len(expected_id) != 2:
        return False
    exp_pair = _valid_dev_ino_pair(expected_id[0], expected_id[1])
    cur_pair = _valid_dev_ino_pair(getattr(st, "st_dev", None), getattr(st, "st_ino", None))
    return exp_pair is not None and cur_pair is not None and cur_pair == exp_pair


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


def _has_valid_proof_stats(raw_obj: Mapping[str, Any]) -> bool:
    if not _is_strict_pos_int(raw_obj.get("st_dev")) or not _is_strict_pos_int(raw_obj.get("st_ino")):
        return False
    return _is_strict_nonneg_int(raw_obj.get("size")) and _is_strict_nonneg_int(raw_obj.get("mtime_ns"))


def _validate_proof_dict(raw_obj: Any) -> Optional[Dict[str, Any]]:
    if not _has_valid_meta_envelope_header(raw_obj, _PROOF_REQUIRED_KEYS):
        return None
    op_id = raw_obj.get("operation_id")
    if not isinstance(op_id, str) or not op_id or not _has_valid_proof_stats(raw_obj):
        return None
    return raw_obj if _is_valid_sha256_hex(raw_obj.get("sha256")) else None


def _has_nul_in_meta_fields(raw_obj: Mapping[str, Any], keys: Sequence[str]) -> bool:
    for key in keys:
        val = raw_obj.get(key)
        if isinstance(val, str) and "\x00" in val:
            return True
    return False


def _has_valid_pending_strings(raw_obj: Mapping[str, Any]) -> bool:
    op_id = raw_obj.get("operation_id")
    staged = raw_obj.get("staged_path")
    if not isinstance(op_id, str) or not op_id or not isinstance(staged, str):
        return False
    return not _has_nul_in_meta_fields(raw_obj, ("operation_id", "staged_path", "canonical_dest"))


def _validate_pending_dict(raw_obj: Any) -> Optional[Dict[str, Any]]:
    if not _has_valid_meta_envelope_header(raw_obj, _PENDING_REQUIRED_KEYS):
        return None
    if not _has_valid_pending_strings(raw_obj):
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
        raw = _read_private_json_bounded(proof_path, st, label="ownership proof")
    except Exception as exc:
        return {"status": "corrupt", "path": proof_path, "data": None, "error": type(exc).__name__}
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
        raw = _read_private_json_bounded(pend_path, st, label="pending proof")
    except Exception as exc:
        return {"status": "corrupt", "path": pend_path, "data": None, "error": type(exc).__name__}
    validated = _validate_pending_dict(raw)
    if validated is None:
        return {"status": "corrupt", "path": pend_path, "data": None, "error": "schema mismatch"}
    return {"status": "valid", "path": pend_path, "data": validated}


def _file_identity_matches_proof(proof: Mapping[str, Any], target_st: os.stat_result) -> bool:
    proof_pair = _valid_dev_ino_pair(proof.get("st_dev"), proof.get("st_ino"))
    cur_pair = _valid_dev_ino_pair(getattr(target_st, "st_dev", None), getattr(target_st, "st_ino", None))
    return proof_pair is not None and cur_pair is not None and proof_pair == cur_pair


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


def _safe_abs_path_or_none(raw_path: Optional[str]) -> Optional[Path]:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
        return None
    try:
        return Path(os.path.abspath(raw_path))
    except ValueError:
        return None


def _validated_pending_staged_path(root_dir: Path, raw_staged: str) -> Optional[Path]:
    cand = _safe_abs_path_or_none(raw_staged)
    if cand is None:
        return None
    staging_root = Path(os.path.realpath(str(
        Path(os.path.abspath(str(root_dir)))
        / tsv_contracts.EXPORT_SUBDIR_NAME
        / tsv_contracts.EXPORT_META_SUBDIR_NAME
        / "s"
    )))
    try:
        st = _lstat_or_missing(cand, label="pending staged file")
    except ExportPublicationError:
        return None
    if not _is_valid_real_reg(st):
        return None
    cand_real = Path(os.path.realpath(str(cand)))
    if not cand_real.is_relative_to(staging_root) or cand_real.suffix != ".kwstage":
        return None
    return cand_real


def _has_positive_reg_stat(st: Optional[os.stat_result]) -> bool:
    return (
        _is_valid_real_reg(st)
        and _valid_dev_ino_pair(getattr(st, "st_dev", None), getattr(st, "st_ino", None)) is not None
    )


def _finalize_pending_recovery(
    *,
    root_dir: Path,
    dest_real: Path,
    canonical_dest: str,
    pending: Mapping[str, Any],
    staged_to_unlink: Optional[Path],
    expected_bytes: bytes,
    label: str,
    staged_expected_id: Optional[Tuple[int, int]] = None,
) -> os.stat_result:
    if staged_to_unlink is not None:
        _cleanup_owned_path(staged_to_unlink, staged_expected_id)
    new_st = _lstat_or_missing(dest_real, label=label)
    if not _has_positive_reg_stat(new_st) or getattr(new_st, "st_nlink", 1) != 1:
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Refusing {label}: destination '{dest_real.name}' lacks valid unshared identity after staged cleanup.",
        )
    assert new_st is not None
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


def _match_pending_staged_hardlink(
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    raw_staged_path: str,
) -> Tuple[bool, Optional[Path], Optional[Tuple[int, int]]]:
    staged_p = _validated_pending_staged_path(root_dir, raw_staged_path)
    if staged_p is None:
        return False, None, None
    staged_st = _lstat_or_missing(staged_p, label="pending staged file")
    if not _has_positive_reg_stat(staged_st) or not _stat_identities_match(staged_st, target_st):
        return False, None, None
    if not os.path.samefile(staged_p, dest_real):
        return False, None, None
    assert staged_st is not None
    return True, staged_p, (int(staged_st.st_dev), int(staged_st.st_ino))


def _resolve_pending_hardlink_stage(
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    pending: Mapping[str, Any],
) -> Tuple[bool, Optional[Path], Optional[Tuple[int, int]]]:
    if not _has_positive_reg_stat(target_st):
        return False, None, None
    nlink = getattr(target_st, "st_nlink", 1)
    if nlink == 1:
        return True, None, None
    if nlink != 2:
        return False, None, None
    return _match_pending_staged_hardlink(root_dir, dest_real, target_st, pending["staged_path"])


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
    existing_bytes: Optional[bytes] = None,
) -> Optional[Dict[str, Any]]:
    pending = _matching_pending_for_owner(root_dir, canonical_dest, owner)
    if pending is None:
        return None
    ok_link, staged_to_unlink, staged_id = _resolve_pending_hardlink_stage(root_dir, dest_real, target_st, pending)
    if not ok_link:
        return None
    actual_bytes = existing_bytes if existing_bytes is not None else _read_existing_or_fail(dest_real, label=label)
    if len(actual_bytes) != pending["expected_size"] or _sha256_bytes(actual_bytes) != pending["expected_sha256"]:
        return None
    if not mutate:
        return {
            "status": "owned_repeat",
            "st": target_st,
            "bytes": actual_bytes,
            "sha256": pending["expected_sha256"],
            "operation_id": pending["operation_id"],
            "reason": "recovered_pending_proof",
        }
    final_st = _finalize_pending_recovery(
        root_dir=root_dir,
        dest_real=dest_real,
        canonical_dest=canonical_dest,
        pending=pending,
        staged_to_unlink=staged_to_unlink,
        staged_expected_id=staged_id,
        expected_bytes=actual_bytes,
        label=label,
    )
    return {
        "status": "owned_repeat",
        "st": final_st,
        "bytes": actual_bytes,
        "sha256": pending["expected_sha256"],
        "operation_id": pending["operation_id"],
        "reason": "recovered_pending_proof",
    }


def _divert_or_refuse(allow_divert: bool, reason: str, message: str) -> Dict[str, Any]:
    if allow_divert:
        return {"status": "divert", "reason": reason}
    raise ExportPublicationError("INVALID_STATE", message)


def _read_existing_or_fail(dest_real: Path, *, label: str) -> bytes:
    st = _lstat_or_missing(dest_real, label=label)
    if not _is_valid_real_reg(st):
        raise ExportPublicationError("INVALID_STATE", f"Unreadable {label} destination '{dest_real.name}'.")
    if int(st.st_size) > MAX_EXISTING_DEST_READ_BYTES:
        raise ExportPublicationError(
            "INVALID_STATE", f"Existing {label} destination '{dest_real.name}' exceeds size cap."
        )
    return _read_bounded_bytes(dest_real, max_bytes=MAX_EXISTING_DEST_READ_BYTES, label=f"{label} destination")


def _classify_hardlinked_existing(
    *,
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    owner: Mapping[str, Any],
    canonical_dest: str,
    mutate_recover: bool,
    label: str,
    existing_bytes: bytes,
) -> Dict[str, Any]:
    rec = _try_recover_pending_for_owner(
        root_dir=root_dir, dest_real=dest_real, target_st=target_st,
        owner=owner, canonical_dest=canonical_dest, mutate=mutate_recover,
        label=label, existing_bytes=existing_bytes,
    )
    if rec is not None:
        return {**rec, "dest": dest_real, "canonical_dest": canonical_dest}
    raise ExportPublicationError(
        "INVALID_STATE",
        f"Refusing {label} over hardlinked pre-existing file '{dest_real.name}'.",
    )


def _proof_header_matches_stat(
    proof: Mapping[str, Any],
    *,
    owner: Mapping[str, Any],
    canonical_dest: str,
    target_st: os.stat_result,
) -> bool:
    if proof["owner"] != dict(owner) or proof["canonical_dest"] != canonical_dest:
        return False
    return proof["size"] == int(target_st.st_size) and _file_identity_matches_proof(proof, target_st)


def _try_stream_match_proof(
    *,
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    owner: Mapping[str, Any],
    canonical_dest: str,
    label: str,
) -> Optional[Dict[str, Any]]:
    proof_info = read_ownership_proof(root_dir, canonical_dest)
    if proof_info["status"] != "valid":
        return None
    proof_data = proof_info["data"]
    if not _proof_header_matches_stat(
        proof_data, owner=owner, canonical_dest=canonical_dest, target_st=target_st
    ):
        return None
    sha_hex, total = _stream_file_sha256_and_size(dest_real, label=f"{label} destination")
    if total != proof_data["size"] or sha_hex != proof_data["sha256"]:
        return None
    return {
        "status": "owned_repeat",
        "dest": dest_real,
        "canonical_dest": canonical_dest,
        "st": target_st,
        "sha256": proof_data["sha256"],
        "operation_id": proof_data["operation_id"],
        "proof": proof_data,
        "reason": "verified_same_owner_repeat",
    }


def _classify_oversized_existing_file(
    *,
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    owner: Mapping[str, Any],
    canonical_dest: str,
    label: str,
    allow_divert: bool,
) -> Dict[str, Any]:
    head = _read_existing_head_or_fail(dest_real, label=label)
    is_hardlinked = getattr(target_st, "st_nlink", 1) > 1
    if _bytes_have_raw_transfer_marker(head):
        if is_hardlinked:
            raise ExportPublicationError(
                "INVALID_STATE", f"Refusing {label} over hardlinked protected transfer '{dest_real.name}'."
            )
        return _divert_or_refuse(
            allow_divert,
            "protected_transfer_at_flat_destination",
            f"Refusing {label}: protected versioned Desk transfer occupies '{dest_real.name}'.",
        )
    if is_hardlinked:
        raise ExportPublicationError(
            "INVALID_STATE", f"Refusing {label} over hardlinked pre-existing file '{dest_real.name}'."
        )
    matched = _try_stream_match_proof(
        root_dir=root_dir, dest_real=dest_real, target_st=target_st,
        owner=owner, canonical_dest=canonical_dest, label=label,
    )
    if matched is not None:
        return matched
    return _divert_or_refuse(
        allow_divert,
        "unproven_or_foreign_flat_destination",
        f"Refusing {label}: existing file '{dest_real.name}' lacks matching ownership proof.",
    )


def _classify_unshared_existing_file(
    *,
    root_dir: Path,
    dest_real: Path,
    target_st: os.stat_result,
    owner: Mapping[str, Any],
    canonical_dest: str,
    existing_bytes: bytes,
    label: str,
    allow_divert: bool,
    mutate_recover: bool,
) -> Dict[str, Any]:
    rec1 = _try_recover_pending_for_owner(
        root_dir=root_dir, dest_real=dest_real, target_st=target_st,
        owner=owner, canonical_dest=canonical_dest, mutate=mutate_recover,
        label=label, existing_bytes=existing_bytes,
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
            "operation_id": proof_info["data"]["operation_id"],
            "proof": proof_info["data"],
            "reason": "verified_same_owner_repeat",
        }
    return _divert_or_refuse(
        allow_divert,
        "unproven_or_foreign_flat_destination",
        f"Refusing {label}: existing file '{dest_real.name}' lacks matching ownership proof.",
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
    if int(target_st.st_size) > MAX_EXISTING_DEST_READ_BYTES:
        return _classify_oversized_existing_file(
            root_dir=root_dir, dest_real=dest_real, target_st=target_st,
            owner=owner, canonical_dest=canonical_dest, label=label, allow_divert=allow_divert,
        )
    existing_bytes = _read_existing_or_fail(dest_real, label=label)
    is_protected = _is_protected_transfer_or_invalid_tsv(existing_bytes, is_tsv=is_tsv, mapping=mapping)
    if getattr(target_st, "st_nlink", 1) > 1:
        if is_protected:
            raise ExportPublicationError(
                "INVALID_STATE",
                f"Refusing {label}: protected transfer or invalid TSV occupies hardlinked '{dest_real.name}'.",
            )
        return _classify_hardlinked_existing(
            root_dir=root_dir, dest_real=dest_real, target_st=target_st,
            owner=owner, canonical_dest=canonical_dest, mutate_recover=mutate_recover,
            label=label, existing_bytes=existing_bytes,
        )
    if is_protected:
        return _divert_or_refuse(
            allow_divert,
            "protected_transfer_at_flat_destination",
            f"Refusing {label}: protected versioned Desk transfer occupies '{dest_real.name}'.",
        )
    return _classify_unshared_existing_file(
        root_dir=root_dir, dest_real=dest_real, target_st=target_st,
        owner=owner, canonical_dest=canonical_dest, existing_bytes=existing_bytes,
        label=label, allow_divert=allow_divert, mutate_recover=mutate_recover,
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
    _check_unfinished_journals_for_dest(root_dir, canonical_dest, owner=owner)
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


def _assert_repeat_ancestry_intact(
    root_dir: Optional[Path],
    rel_parts: Optional[Sequence[str]],
    dest_path: Path,
    *,
    label: str,
) -> None:
    if root_dir is None or not rel_parts:
        return
    _root_real, checked_dest, _st = _inspect_target_boundary(root_dir, rel_parts, label=label)
    if os.path.normcase(str(checked_dest)) != os.path.normcase(str(dest_path)):
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Destination '{dest_path.name}' ancestry changed before replacement.",
        )


def _stat_size_mtime_tuple(st: os.stat_result) -> Tuple[int, int]:
    return (int(st.st_size), int(st.st_mtime_ns))


def _assert_repeat_identity_unchanged(
    dest_path: Path,
    prior_st: os.stat_result,
    *,
    label: str,
    root_dir: Optional[Path] = None,
    rel_parts: Optional[Sequence[str]] = None,
) -> None:
    _assert_repeat_ancestry_intact(root_dir, rel_parts, dest_path, label=label)
    cur_st = _lstat_or_missing(dest_path, label=label)
    if not _is_valid_real_reg(cur_st) or getattr(cur_st, "st_nlink", 1) > 1:
        raise ExportPublicationError("INVALID_STATE", f"Destination '{dest_path.name}' changed before replacement.")
    assert cur_st is not None
    if (
        not _stat_identities_match(cur_st, prior_st)
        or _stat_size_mtime_tuple(cur_st) != _stat_size_mtime_tuple(prior_st)
    ):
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
    source_selection_state: str = "skipped",
) -> None:
    try:
        final_st = _lstat_or_missing(dest_path, label=label)
        if not _has_positive_reg_stat(final_st) or getattr(final_st, "st_nlink", 1) != 1:
            raise ExportPublicationError("INVALID_STATE", f"Published '{dest_path.name}' has unexpected link state.")
        assert final_st is not None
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
        hint = (
            f"Published '{dest_path.name}' could not record ownership proof; "
            f"inspect the file before retrying."
        )
        raise ExportPublicationError(
            "DESK_FAILED",
            f"Export published to '{dest_path.name}', but recording ownership proof failed.",
            details={
                "export_effects": {
                    "prepared": True,
                    "favorites_saved": bool(save_to_favorites),
                    "published_artifact": str(dest_path),
                    "source_selection_state": source_selection_state,
                    "import_state": "not_requested",
                    "proof_failed": True,
                    "operation_id": operation_id,
                    "reconciliation": hint,
                },
                "published_artifact": str(dest_path),
                "operation_id": operation_id,
                "reconciliation": hint,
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
    proof_failure_selection_state: str = "skipped",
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
            _assert_repeat_identity_unchanged(
                dest_path,
                rechecked["st"],
                label=label,
                root_dir=root_dir,
                rel_parts=rechecked.get("rel_parts"),
            )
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
        source_selection_state=proof_failure_selection_state,
    )
    return {"role": rechecked["role"], "dest": dest_path, "canonical_dest": canonical_dest, "sha256": payload_sha}


def _win32_kernel32():
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    return k32, ctypes.c_void_p(-1).value, ctypes.get_last_error


def preflight_windows_replaceability(dest_path: Path, *, label: str = "export") -> None:
    """Fail-fast Windows preflight checking DELETE access with full sharing flags (never open('r+b'))."""
    if sys.platform != "win32":
        return
    k32, invalid_handle, get_last_error = _win32_kernel32()
    handle = k32.CreateFileW(
        str(dest_path),
        _WIN_DELETE_ACCESS,
        _WIN_SHARE_ALL,
        None,
        _WIN_OPEN_EXISTING,
        _WIN_FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle is None or handle == invalid_handle:
        err = int(get_last_error())
        if err in (_WIN_ERROR_SHARING_VIOLATION, _WIN_ERROR_LOCK_VIOLATION):
            raise ExportPublicationError(
                "ROW_BUSY",
                f"Destination '{dest_path.name}' is currently open without delete sharing (winerror={err}).",
                details={
                    "components": [{"role": label, "label": dest_path.name, "state": "unchanged"}],
                    "reconciliation": f"Close applications holding '{dest_path.name}' open and retry export.",
                },
            )
        raise ExportPublicationError(
            "INVALID_STATE",
            f"Destination '{dest_path.name}' cannot be opened for replacement (winerror={err}).",
            details={
                "components": [{"role": label, "label": dest_path.name, "state": "unchanged"}],
                "reconciliation": f"Verify permissions for '{dest_path.name}' and retry export.",
            },
        )
    k32.CloseHandle(handle)


def capture_admission_generations(admission: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Capture prior destination identity/generation before opening a read-only SQLite snapshot."""
    generations: Dict[str, Dict[str, Any]] = {}
    for target in admission["targets"]:
        st = target.get("st")
        generations[target["role"]] = {
            "status": target["status"],
            "canonical_dest": target["canonical_dest"],
            "st_dev": int(st.st_dev) if st is not None else None,
            "st_ino": int(st.st_ino) if st is not None else None,
            "sha256": target.get("sha256"),
            "operation_id": target.get("operation_id"),
        }
    return generations


def _repeat_identity_and_proof_match(rechecked: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    st = rechecked.get("st")
    if st is None or rechecked.get("sha256") != expected.get("sha256"):
        return False
    if rechecked.get("operation_id") != expected.get("operation_id"):
        return False
    exp_pair = _valid_dev_ino_pair(expected.get("st_dev"), expected.get("st_ino"))
    cur_pair = _valid_dev_ino_pair(getattr(st, "st_dev", None), getattr(st, "st_ino", None))
    return exp_pair is not None and cur_pair is not None and cur_pair == exp_pair


def _single_generation_matches(rechecked: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    if rechecked["canonical_dest"] != expected["canonical_dest"]:
        return False
    if rechecked["status"] != expected["status"]:
        return False
    if expected["status"] != "owned_repeat":
        return True
    return _repeat_identity_and_proof_match(rechecked, expected)


def _assert_expected_generations_match(
    rechecked_targets: Sequence[Mapping[str, Any]],
    expected_generations: Optional[Mapping[str, Mapping[str, Any]]],
    *,
    label: str,
) -> None:
    if expected_generations is None:
        return
    for target in rechecked_targets:
        exp = expected_generations.get(target["role"])
        if exp is None or not _single_generation_matches(target, exp):
            raise ExportPublicationError(
                "ROW_STALE",
                f"Destination generation for {label} ('{target['dest'].name}') advanced while snapshot was open.",
            )


def _safe_component_entry(role: str, dest: Path, state: str) -> Dict[str, str]:
    return {"role": role, "label": dest.name, "state": state}


def _collect_pair_blocked_destinations(
    root_dir: Path,
    rechecked_targets: Sequence[Mapping[str, Any]],
) -> List[str]:
    root_abs = Path(os.path.abspath(str(root_dir)))
    blocked: set[str] = set()
    for target in rechecked_targets:
        blocked.add(target["canonical_dest"])
        spec = target["spec"]
        for key in ("flat_rel_parts", "owner_rel_parts"):
            parts = spec.get(key)
            if parts:
                blocked.add(os.path.normcase(os.path.realpath(str(root_abs.joinpath(*parts)))))
    return sorted(blocked)


def _check_pair_private_budgets(
    root_dir: Path,
    rechecked_targets: Sequence[Mapping[str, Any]],
    op_id: str,
    *,
    label: str,
) -> None:
    _private_meta_path(root_dir, "journal", op_id, label=f"{label} journal")
    for idx, _target in enumerate(rechecked_targets):
        _private_meta_path(root_dir, "backup", f"{op_id}_{idx}", label=f"{label} backup")


def _preflight_pair_replaceability(
    rechecked_targets: Sequence[Mapping[str, Any]],
    *,
    label: str,
) -> None:
    for target in rechecked_targets:
        if target["status"] == "owned_repeat":
            preflight_windows_replaceability(target["dest"], label=target["role"])


def _cleanup_staged_items(items: Sequence[Mapping[str, Any]]) -> None:
    for item in items:
        if not item.get("staged_consumed"):
            _cleanup_owned_path(item.get("staged_path"), item.get("staged_id"))


def _stage_pair_payloads(
    root_dir: Path,
    rechecked_targets: Sequence[Mapping[str, Any]],
    payloads_by_role: Mapping[str, bytes],
    *,
    label: str,
) -> List[Dict[str, Any]]:
    staged_items: List[Dict[str, Any]] = []
    try:
        for idx, target in enumerate(rechecked_targets):
            role = target["role"]
            raw = payloads_by_role[role]
            stage_tok = f"s_{os.getpid()}_{idx}_{uuid.uuid4().hex[:10]}"
            staged_path, staged_id = stage_bytes_exclusive_private(root_dir, stage_tok, raw, label=f"{label} stage")
            staged_items.append({
                "idx": idx,
                "role": role,
                "rechecked": target,
                "dest": target["dest"],
                "canonical_dest": target["canonical_dest"],
                "payload_bytes": raw,
                "payload_sha": _sha256_bytes(raw),
                "staged_path": staged_path,
                "staged_id": staged_id,
                "staged_consumed": False,
                "public_written": False,
            })
        return staged_items
    except Exception:
        _cleanup_staged_items(staged_items)
        raise


def _backup_one_prior_member(
    root_dir: Path,
    item: Mapping[str, Any],
    op_id: str,
    *,
    label: str,
) -> Dict[str, Any]:
    rechecked = item["rechecked"]
    if rechecked["status"] != "owned_repeat":
        return {"prior_present": False, "backup_path": None, "backup_id": None, "prior_proof": None}
    dest_path: Path = item["dest"]
    prior_bytes = _read_existing_or_fail(dest_path, label=label)
    prior_sha = _sha256_bytes(prior_bytes)
    proof_info = read_ownership_proof(root_dir, item["canonical_dest"])
    if proof_info["status"] != "valid" or prior_sha != proof_info["data"]["sha256"]:
        raise ExportPublicationError("INVALID_STATE", f"Prior proof mismatch before backing up '{dest_path.name}'.")
    bak_path, _ = _private_meta_path(root_dir, "backup", f"{op_id}_{item['idx']}", label=f"{label} backup")
    bak_path, bak_id = stage_bytes_exclusive_at(bak_path, prior_bytes)
    bak_sha, bak_size = _stream_file_sha256_and_size(bak_path, label=f"{label} backup")
    if bak_sha != prior_sha or bak_size != len(prior_bytes):
        _cleanup_owned_path(bak_path, bak_id)
        raise ExportPublicationError("DESK_FAILED", f"Backup integrity verification failed for '{dest_path.name}'.")
    st = rechecked["st"]
    return {
        "prior_present": True,
        "prior_st_dev": int(st.st_dev),
        "prior_st_ino": int(st.st_ino),
        "prior_sha256": prior_sha,
        "prior_proof": dict(proof_info["data"]),
        "backup_path": bak_path,
        "backup_id": bak_id,
    }


def _cleanup_backup_items(backups: Sequence[Mapping[str, Any]]) -> None:
    for bak in backups:
        if bak.get("backup_path") is not None:
            _cleanup_owned_path(bak["backup_path"], bak.get("backup_id"))


def _create_pair_backups(
    root_dir: Path,
    staged_items: Sequence[Dict[str, Any]],
    op_id: str,
    *,
    label: str,
) -> List[Dict[str, Any]]:
    backups: List[Dict[str, Any]] = []
    try:
        for item in staged_items:
            bak = _backup_one_prior_member(root_dir, item, op_id, label=label)
            item["backup"] = bak
            backups.append(bak)
        return backups
    except Exception:
        _cleanup_backup_items(backups)
        raise


def _build_pair_journal_doc(
    root_dir: Path,
    staged_items: Sequence[Dict[str, Any]],
    op_id: str,
) -> Dict[str, Any]:
    rechecked_list = [item["rechecked"] for item in staged_items]
    owners = sorted({
        tsv_contracts.canonical_export_owner_json(item["rechecked"]["spec"]["owner"])
        for item in staged_items
    })
    comps: List[Dict[str, Any]] = []
    for item in staged_items:
        bak = item["backup"]
        comp = {
            "role": item["role"],
            "label": item["dest"].name,
            "canonical_dest": item["canonical_dest"],
            "owner": dict(item["rechecked"]["spec"]["owner"]),
            "prior_present": bool(bak["prior_present"]),
            "prior_st_dev": bak.get("prior_st_dev"),
            "prior_st_ino": bak.get("prior_st_ino"),
            "prior_sha256": bak.get("prior_sha256"),
            "prior_proof": bak.get("prior_proof"),
            "backup_path": str(bak["backup_path"]) if bak.get("backup_path") else None,
            "intended_sha256": item["payload_sha"],
            "intended_size": len(item["payload_bytes"]),
            "phase": "pending",
            "published_st_dev": None,
            "published_st_ino": None,
        }
        item["comp"] = comp
        comps.append(comp)
    return {
        "schema_version": JOURNAL_SCHEMA_VERSION,
        "operation_id": op_id,
        "state": "prepared",
        "destinations": _collect_pair_blocked_destinations(root_dir, rechecked_list),
        "owners": owners,
        "components": comps,
    }


def _write_pair_journal(
    root_dir: Path,
    op_id: str,
    journal_doc: Mapping[str, Any],
    *,
    label: str,
) -> Path:
    return _write_private_json_atomic(root_dir, "journal", op_id, journal_doc, label=f"{label} journal")


def _write_pair_member_proof(
    root_dir: Path,
    item: Mapping[str, Any],
    op_id: str,
    *,
    label: str,
) -> None:
    dest_path: Path = item["dest"]
    canonical_dest: str = item["canonical_dest"]
    final_st = _lstat_or_missing(dest_path, label=label)
    if not _has_positive_reg_stat(final_st) or getattr(final_st, "st_nlink", 1) != 1:
        raise ExportPublicationError(
            "INVALID_STATE", f"Published '{dest_path.name}' has unexpected file identity or link state."
        )
    assert final_st is not None
    proof_doc = _build_proof_payload(
        owner=item["rechecked"]["spec"]["owner"],
        canonical_dest=canonical_dest,
        operation_id=op_id,
        target_st=final_st,
        payload_sha=item["payload_sha"],
        payload_size=len(item["payload_bytes"]),
    )
    _write_private_json_atomic(root_dir, "proof", _dest_token(canonical_dest), proof_doc, label=f"{label} proof")
    _remove_pending_if_op(root_dir, canonical_dest, op_id)


def _replace_pair_member_public(root_dir: Path, item: Dict[str, Any], *, label: str) -> os.stat_result:
    dest_path: Path = item["dest"]
    staged_path: Path = item["staged_path"]
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if item["rechecked"]["status"] == "fresh":
        _publish_fresh_exclusive(staged_path, dest_path, item["staged_id"])
    else:
        _assert_repeat_identity_unchanged(
            dest_path,
            item["rechecked"]["st"],
            label=label,
            root_dir=root_dir,
            rel_parts=item["rechecked"].get("rel_parts"),
        )
        os.replace(staged_path, dest_path)
    item["staged_consumed"] = True
    item["public_written"] = True
    new_st = _lstat_or_missing(dest_path, label=label)
    if not _has_positive_reg_stat(new_st) or getattr(new_st, "st_nlink", 1) != 1:
        raise ExportPublicationError(
            "INVALID_STATE", f"Published '{dest_path.name}' has unexpected file identity or link state."
        )
    assert new_st is not None
    return new_st


def _publish_pair_member_step(
    root_dir: Path,
    item: Dict[str, Any],
    op_id: str,
    journal_doc: Dict[str, Any],
    *,
    label: str,
) -> None:
    comp = item["comp"]
    journal_doc["state"] = "replacing"
    comp["phase"] = "replacing"
    _write_pair_journal(root_dir, op_id, journal_doc, label=label)
    pending_doc = {
        "schema_version": PROOF_SCHEMA_VERSION,
        "owner": dict(item["rechecked"]["spec"]["owner"]),
        "canonical_dest": item["canonical_dest"],
        "operation_id": op_id,
        "staged_path": str(item["staged_path"]),
        "expected_size": len(item["payload_bytes"]),
        "expected_sha256": item["payload_sha"],
    }
    _write_private_json_atomic(
        root_dir, "pending", _dest_token(item["canonical_dest"]), pending_doc, label=f"{label} pending"
    )
    new_st = _replace_pair_member_public(root_dir, item, label=label)
    comp["published_st_dev"] = int(new_st.st_dev)
    comp["published_st_ino"] = int(new_st.st_ino)
    comp["phase"] = "replaced"
    try:
        _write_pair_journal(root_dir, op_id, journal_doc, label=label)
    except Exception as ack_err:
        raise _JournalAckError(f"Failed to record journal outcome for '{item['dest'].name}'.") from ack_err
    _write_pair_member_proof(root_dir, item, op_id, label=label)
    comp["phase"] = "proof_written"
    try:
        _write_pair_journal(root_dir, op_id, journal_doc, label=label)
    except Exception as ack_err:
        raise _JournalAckError(f"Failed to record proof journal ack for '{item['dest'].name}'.") from ack_err


def _published_identity_matches(cur_st: os.stat_result, comp: Mapping[str, Any]) -> bool:
    pub_pair = _valid_dev_ino_pair(comp.get("published_st_dev"), comp.get("published_st_ino"))
    cur_pair = _valid_dev_ino_pair(getattr(cur_st, "st_dev", None), getattr(cur_st, "st_ino", None))
    return pub_pair is not None and cur_pair is not None and cur_pair == pub_pair


def _verify_our_published_provenance(dest_path: Path, comp: Mapping[str, Any]) -> bool:
    cur_st = _lstat_or_missing(dest_path, label="rollback target")
    if cur_st is None or not _is_valid_regular_unshared_file(cur_st):
        return False
    if not _published_identity_matches(cur_st, comp):
        return False
    sha_hex, _ = _stream_file_sha256_and_size(dest_path, label="rollback target")
    return sha_hex == comp["intended_sha256"]


def _validated_backup_path(root_dir: Path, raw_backup: Optional[str]) -> Optional[Path]:
    cand = _safe_abs_path_or_none(raw_backup)
    if cand is None:
        return None
    bak_root = Path(os.path.realpath(str(
        Path(os.path.abspath(str(root_dir)))
        / tsv_contracts.EXPORT_SUBDIR_NAME
        / tsv_contracts.EXPORT_META_SUBDIR_NAME
        / "b"
    )))
    try:
        st = _lstat_or_missing(cand, label="backup file")
    except ExportPublicationError:
        return None
    if st is None or not _is_valid_regular_unshared_file(st):
        return None
    cand_real = Path(os.path.realpath(str(cand)))
    return cand_real if cand_real.is_relative_to(bak_root) and cand_real.suffix == ".kwbak" else None


def _verify_restored_member_stat(
    dest_path: Path,
    expected_sha: str,
    expected_size: int,
) -> Optional[os.stat_result]:
    restored_st = _lstat_or_missing(dest_path, label="restored destination")
    if not _has_positive_reg_stat(restored_st) or getattr(restored_st, "st_nlink", 1) != 1:
        return None
    restored_sha, restored_size = _stream_file_sha256_and_size(dest_path, label="restored destination")
    if restored_sha != expected_sha or restored_size != expected_size:
        return None
    return restored_st


def _restore_prior_member_from_backup(
    root_dir: Path,
    dest_path: Path,
    comp: Mapping[str, Any],
    *,
    label: str,
) -> str:
    bak_path = _validated_backup_path(root_dir, comp.get("backup_path"))
    if bak_path is None:
        return "uncertain"
    bak_bytes = _read_existing_or_fail(bak_path, label=f"{label} backup")
    if _sha256_bytes(bak_bytes) != comp["prior_sha256"]:
        return "uncertain"
    stage_tok = f"rb_{os.getpid()}_{uuid.uuid4().hex[:10]}"
    staged_bak, staged_id = stage_bytes_exclusive_private(root_dir, stage_tok, bak_bytes, label=f"{label} rollback")
    try:
        os.replace(staged_bak, dest_path)
    except Exception:
        _cleanup_owned_path(staged_bak, staged_id)
        raise
    restored_st = _verify_restored_member_stat(dest_path, comp["prior_sha256"], len(bak_bytes))
    if restored_st is None:
        return "uncertain"
    prior_proof = comp["prior_proof"]
    regen_proof = _build_proof_payload(
        owner=prior_proof["owner"],
        canonical_dest=comp["canonical_dest"],
        operation_id=prior_proof["operation_id"],
        target_st=restored_st,
        payload_sha=comp["prior_sha256"],
        payload_size=len(bak_bytes),
    )
    _write_private_json_atomic(
        root_dir, "proof", _dest_token(comp["canonical_dest"]), regen_proof, label=f"{label} restored proof"
    )
    return "restored"


def _remove_fresh_member_on_rollback(
    root_dir: Path,
    dest_path: Path,
    comp: Mapping[str, Any],
    op_id: str,
) -> str:
    os.unlink(dest_path)
    proof_info = read_ownership_proof(root_dir, comp["canonical_dest"])
    if proof_info["status"] == "valid" and proof_info["data"]["operation_id"] == op_id:
        _cleanup_owned_path(proof_info["path"])
    return "removed" if _lstat_or_missing(dest_path, label="removed rollback target") is None else "uncertain"


def _prior_identity_matches(cur_st: os.stat_result, comp: Mapping[str, Any]) -> bool:
    prior_pair = _valid_dev_ino_pair(comp.get("prior_st_dev"), comp.get("prior_st_ino"))
    cur_pair = _valid_dev_ino_pair(getattr(cur_st, "st_dev", None), getattr(cur_st, "st_ino", None))
    return prior_pair is not None and cur_pair is not None and cur_pair == prior_pair


def _untouched_existing_stat_valid(cur_st: Optional[os.stat_result], comp: Mapping[str, Any]) -> bool:
    if cur_st is None or not _is_valid_regular_unshared_file(cur_st):
        return False
    return _prior_identity_matches(cur_st, comp)


def _stream_proof_matches_file(
    dest_path: Path,
    proof_data: Mapping[str, Any],
    *,
    owner: Mapping[str, Any],
    canonical_dest: str,
    target_st: os.stat_result,
) -> bool:
    if not _proof_header_matches_stat(proof_data, owner=owner, canonical_dest=canonical_dest, target_st=target_st):
        return False
    sha_hex, total = _stream_file_sha256_and_size(dest_path, label="untouched rollback check")
    return total == proof_data["size"] and sha_hex == proof_data["sha256"]


def _verify_untouched_member_on_rollback(
    root_dir: Path,
    dest_path: Path,
    comp: Mapping[str, Any],
) -> str:
    cur_st = _lstat_or_missing(dest_path, label="untouched rollback check")
    if not comp["prior_present"]:
        return "absent" if cur_st is None else "uncertain"
    if not _untouched_existing_stat_valid(cur_st, comp):
        return "uncertain"
    proof_info = read_ownership_proof(root_dir, comp["canonical_dest"])
    if proof_info["status"] != "valid":
        return "uncertain"
    matched = _stream_proof_matches_file(
        dest_path,
        proof_info["data"],
        owner=comp["owner"],
        canonical_dest=comp["canonical_dest"],
        target_st=cur_st,
    )
    return "unchanged" if matched else "uncertain"


def _rollback_single_pair_component(
    root_dir: Path,
    item: Mapping[str, Any],
    op_id: str,
    *,
    label: str,
) -> str:
    dest_path: Path = item["dest"]
    comp = item["comp"]
    try:
        if not item["public_written"]:
            return _verify_untouched_member_on_rollback(root_dir, dest_path, comp)
        if not _verify_our_published_provenance(dest_path, comp):
            return "preserved_external"
        if comp["prior_present"]:
            return _restore_prior_member_from_backup(root_dir, dest_path, comp, label=label)
        return _remove_fresh_member_on_rollback(root_dir, dest_path, comp, op_id)
    except Exception as rb_err:
        logger.warning("Rollback check/restore failed for %s: %s", dest_path.name, rb_err)
        return "uncertain"


def _clean_pair_terminal_artifacts(
    root_dir: Path,
    op_id: str,
    backups: Sequence[Mapping[str, Any]],
) -> None:
    _cleanup_backup_items(backups)
    j_path, _ = _private_meta_path(root_dir, "journal", op_id, label="journal cleanup")
    _cleanup_owned_path(j_path)


def _build_clean_rollback_error(
    orig_exc: Exception,
    op_id: str,
    component_reports: List[Dict[str, str]],
) -> ExportPublicationError:
    err_code = orig_exc.error_code if isinstance(orig_exc, ExportPublicationError) else "DESK_FAILED"
    reason_tail = orig_exc.message if isinstance(orig_exc, ExportPublicationError) else type(orig_exc).__name__
    hint = "Prior files were preserved or restored cleanly; resolve the conflict and retry export."
    effects = {
        "prepared": False,
        "favorites_saved": False,
        "import_state": "not_requested",
        "source_selection_state": "not_run",
        "operation_id": op_id,
        "components": component_reports,
        "reconciliation": hint,
    }
    return ExportPublicationError(
        err_code,
        f"Paired export failed and rolled back cleanly ({op_id}): {reason_tail}",
        details={
            "operation_id": op_id,
            "rollback_state": "restored",
            "components": component_reports,
            "reconciliation": hint,
            "export_effects": effects,
        },
    )


def _build_uncertain_rollback_error(
    op_id: str,
    component_reports: List[Dict[str, str]],
    *,
    save_to_favorites: bool,
) -> ExportPublicationError:
    hint = f"Inspect and reconcile affected files for operation {op_id} before retrying export."
    effects = {
        "prepared": True,
        "favorites_saved": bool(save_to_favorites),
        "import_state": "not_requested",
        "source_selection_state": "not_run",
        "operation_id": op_id,
        "components": component_reports,
        "reconciliation": hint,
    }
    return ExportPublicationError(
        "DESK_FAILED",
        f"Paired export interrupted ({op_id}); rollback could not confirm all outputs.",
        details={
            "operation_id": op_id,
            "rollback_state": "uncertain",
            "components": component_reports,
            "reconciliation": hint,
            "export_effects": effects,
        },
    )


def _record_uncertain_journal_best_effort(
    root_dir: Path,
    op_id: str,
    journal_doc: Dict[str, Any],
    *,
    label: str,
) -> None:
    journal_doc["state"] = "uncertain"
    try:
        _write_pair_journal(root_dir, op_id, journal_doc, label=label)
    except Exception as j_err:
        logger.warning("Could not update uncertain journal %s: %s", op_id, j_err)


def _clear_pair_pending_records(
    root_dir: Path,
    staged_items: Sequence[Dict[str, Any]],
    op_id: str,
) -> None:
    _cleanup_staged_items(staged_items)
    for item in staged_items:
        _remove_pending_if_op(root_dir, item["canonical_dest"], op_id)


def _execute_pair_component_rollbacks(
    root_dir: Path,
    staged_items: Sequence[Dict[str, Any]],
    op_id: str,
    *,
    label: str,
) -> List[Dict[str, str]]:
    states_by_idx: Dict[int, str] = {}
    for item in reversed(staged_items):
        st_name = _rollback_single_pair_component(root_dir, item, op_id, label=label)
        states_by_idx[item["idx"]] = st_name
        item["comp"]["phase"] = st_name
    return [_safe_component_entry(it["role"], it["dest"], states_by_idx[it["idx"]]) for it in staged_items]


def _mark_rolling_back_journal(
    root_dir: Path,
    op_id: str,
    journal_doc: Dict[str, Any],
    *,
    label: str,
) -> bool:
    journal_doc["state"] = "rolling_back"
    try:
        _write_pair_journal(root_dir, op_id, journal_doc, label=label)
        return True
    except Exception as j_err:
        logger.warning("Could not write rolling_back journal %s: %s", op_id, j_err)
        return False


def _build_journal_ack_lost_error(
    root_dir: Path,
    staged_items: Sequence[Dict[str, Any]],
    journal_doc: Dict[str, Any],
    op_id: str,
    *,
    save_to_favorites: bool,
    label: str,
) -> ExportPublicationError:
    reports = [
        _safe_component_entry(it["role"], it["dest"], "uncertain" if it["public_written"] else "unchanged")
        for it in staged_items
    ]
    _record_uncertain_journal_best_effort(root_dir, op_id, journal_doc, label=label)
    return _build_uncertain_rollback_error(op_id, reports, save_to_favorites=save_to_favorites)


def _rollback_pair_and_build_error(
    *,
    root_dir: Path,
    staged_items: Sequence[Dict[str, Any]],
    backups: Sequence[Mapping[str, Any]],
    journal_doc: Dict[str, Any],
    op_id: str,
    orig_exc: Exception,
    save_to_favorites: bool,
    label: str,
) -> ExportPublicationError:
    _clear_pair_pending_records(root_dir, staged_items, op_id)
    if isinstance(orig_exc, _JournalAckError):
        return _build_journal_ack_lost_error(
            root_dir, staged_items, journal_doc, op_id, save_to_favorites=save_to_favorites, label=label
        )
    if not _mark_rolling_back_journal(root_dir, op_id, journal_doc, label=label):
        reports = [_safe_component_entry(it["role"], it["dest"], "uncertain") for it in staged_items]
        return _build_uncertain_rollback_error(op_id, reports, save_to_favorites=save_to_favorites)
    reports = _execute_pair_component_rollbacks(root_dir, staged_items, op_id, label=label)
    if all(r["state"] in _CLEAN_ROLLBACK_STATES for r in reports):
        _clean_pair_terminal_artifacts(root_dir, op_id, backups)
        return _build_clean_rollback_error(orig_exc, op_id, reports)
    _record_uncertain_journal_best_effort(root_dir, op_id, journal_doc, label=label)
    return _build_uncertain_rollback_error(op_id, reports, save_to_favorites=save_to_favorites)


def _publish_pair_locked(
    *,
    root_dir: Path,
    rechecked_targets: Sequence[Mapping[str, Any]],
    payloads_by_role: Mapping[str, bytes],
    op_id: str,
    label: str,
    save_to_favorites: bool,
) -> Dict[str, Dict[str, Any]]:
    _check_pair_private_budgets(root_dir, rechecked_targets, op_id, label=label)
    _preflight_pair_replaceability(rechecked_targets, label=label)
    staged_items = _stage_pair_payloads(root_dir, rechecked_targets, payloads_by_role, label=label)
    backups: List[Dict[str, Any]] = []
    try:
        backups = _create_pair_backups(root_dir, staged_items, op_id, label=label)
        journal_doc = _build_pair_journal_doc(root_dir, staged_items, op_id)
        _write_pair_journal(root_dir, op_id, journal_doc, label=label)
    except Exception:
        _cleanup_staged_items(staged_items)
        _cleanup_backup_items(backups)
        raise
    try:
        for item in staged_items:
            _publish_pair_member_step(root_dir, item, op_id, journal_doc, label=label)
    except Exception as exc:
        raise _rollback_pair_and_build_error(
            root_dir=root_dir,
            staged_items=staged_items,
            backups=backups,
            journal_doc=journal_doc,
            op_id=op_id,
            orig_exc=exc,
            save_to_favorites=save_to_favorites,
            label=label,
        ) from exc
    _clean_pair_terminal_artifacts(root_dir, op_id, backups)
    return {
        item["role"]: {
            "role": item["role"],
            "dest": item["dest"],
            "canonical_dest": item["canonical_dest"],
            "sha256": item["payload_sha"],
        }
        for item in staged_items
    }


def _recheck_all_members_locked(
    *,
    root_dir: Path,
    admission: Mapping[str, Any],
    forbid_alias_paths: Sequence[Path],
    label: str,
    mapping: Any,
    forbid_divert: bool = False,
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
            allow_divert=(is_flat and not forbid_divert),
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
    expected_generations: Optional[Mapping[str, Mapping[str, Any]]] = None,
    proof_failure_selection_state: str = "skipped",
) -> Dict[str, Any]:
    """Revalidate and publish all admitted members while caller holds sorted destination locks."""
    op_id = operation_id or f"pub_{os.getpid()}_{uuid.uuid4().hex[:12]}"
    rechecked_targets = _recheck_all_members_locked(
        root_dir=root_dir,
        admission=admission,
        forbid_alias_paths=forbid_alias_paths,
        label=label,
        mapping=mapping,
        forbid_divert=(expected_generations is not None),
    )
    _assert_expected_generations_match(rechecked_targets, expected_generations, label=label)
    if len(rechecked_targets) > 1:
        published_by_role = _publish_pair_locked(
            root_dir=root_dir,
            rechecked_targets=rechecked_targets,
            payloads_by_role=payloads_by_role,
            op_id=op_id,
            label=label,
            save_to_favorites=save_to_favorites,
        )
    else:
        target_info = rechecked_targets[0]
        if target_info["status"] == "owned_repeat":
            preflight_windows_replaceability(target_info["dest"], label=target_info["role"])
        published_by_role = {
            target_info["role"]: _publish_one_member_locked(
                root_dir=root_dir,
                rechecked=target_info,
                payload_bytes=payloads_by_role[target_info["role"]],
                operation_id=op_id,
                label=label,
                save_to_favorites=save_to_favorites,
                proof_failure_selection_state=proof_failure_selection_state,
            )
        }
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
