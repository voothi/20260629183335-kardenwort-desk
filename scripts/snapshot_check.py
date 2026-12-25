"""Read-only candidate verifier, detached evidence binder, and snapshot-check orchestrator."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


@dataclass(frozen=True)
class RepoCatalogEntry:
    name: str
    role: str
    in_recovery_15: bool
    in_import_13: bool
    destination: str | None
    license_name: str
    owner: str
    privacy_boundary: str
    exclusion_note: str
    prior_exceptions: tuple[str, ...] = ()


REPO_CATALOG_20: tuple[RepoCatalogEntry, ...] = (
    RepoCatalogEntry(
        name="kardenwort-desk",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="apps/desk/",
        license_name="Project/Owner",
        owner="owner",
        privacy_boundary="public_code_excluding_.codex_skills",
        exclusion_note="Exclude 5 tracked .codex/skills/*/SKILL.md files and untracked openspec/ junction.",
        prior_exceptions=("M1 clean HEAD baseline (20261220214155)", "M2 exclude .codex/skills/ (5 files)"),
    ),
    RepoCatalogEntry(
        name="autohotkey",
        role="proposed_public_subtree",
        in_recovery_15=True,
        in_import_13=True,
        destination="apps/ahk-host/",
        license_name="Project/Owner",
        owner="owner",
        privacy_boundary="public_subtree_only",
        exclusion_note=(
            "Include kardenwort-window/, 5 lib/{WatchFolder,JsonParser,DeskStartup,ClipboardUtil,B64Util}.ahk, "
            "assets/numbers/; exclude root openspec/** and unrelated personal AHK scripts."
        ),
        prior_exceptions=("M2 subtree allowlist only (112 files)",),
    ),
    RepoCatalogEntry(
        name="kardenwort-core",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="packages/core-nlp/",
        license_name="Project/Owner",
        owner="owner",
        privacy_boundary="public_code",
        exclusion_note="Active core repository only; retired 20261011131135-kardenwort excluded.",
        prior_exceptions=("M3 active f359bbe only", "M5 Core EOF whitespace waiver (20261220214802)"),
    ),
    RepoCatalogEntry(
        name="deep-translator-11",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="vendor/deep-translator/server/",
        license_name="MIT",
        owner="vendor_fork",
        privacy_boundary="public_vendor",
        exclusion_note="Layer 2 wrapper/server; exclude untracked junctions and legacy editable venv.",
        prior_exceptions=("M4 vendor/deep-translator/server/ fork='../lib' (20261220214802)",),
    ),
    RepoCatalogEntry(
        name="deep-translator-44",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="vendor/deep-translator/lib/",
        license_name="Apache-2.0",
        owner="vendor_fork",
        privacy_boundary="public_vendor",
        exclusion_note="Layer 1 library fork; exclude untracked openspec/ junction.",
        prior_exceptions=("M4 vendor/deep-translator/lib/ non-overlapping Apache-2.0 (20261220214802)",),
    ),
    RepoCatalogEntry(
        name="anki-templates",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="apps/anki-templates/",
        license_name="Project/Owner",
        owner="owner",
        privacy_boundary="public_code_clean_head",
        exclusion_note="Clean HEAD import; exclude untracked openspec/ junction.",
        prior_exceptions=("M1 clean HEAD baseline excludes historical private paths",),
    ),
    RepoCatalogEntry(
        name="ankiconnect",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="vendor/ankiconnect/",
        license_name="GPL-3.0",
        owner="vendor_fork",
        privacy_boundary="public_vendor",
        exclusion_note="Full tracked tree.",
    ),
    RepoCatalogEntry(
        name="anki-importer",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="apps/anki-importer/",
        license_name="Project/Owner",
        owner="owner",
        privacy_boundary="public_code",
        exclusion_note="Full tracked tree.",
    ),
    RepoCatalogEntry(
        name="intellifiller",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="apps/intellifiller/",
        license_name="GPL-3.0/Vendor",
        owner="vendor_fork",
        privacy_boundary="public_code_clean_head",
        exclusion_note="Clean HEAD baseline (historical config.json secret excluded).",
        prior_exceptions=("M1 clean HEAD baseline (20261220214155)",),
    ),
    RepoCatalogEntry(
        name="argo",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="vendor/argotranslate/",
        license_name="MIT",
        owner="vendor_fork",
        privacy_boundary="public_vendor",
        exclusion_note="Exclude untracked ref/ junction.",
    ),
    RepoCatalogEntry(
        name="piper-tts",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="vendor/piper-tts/",
        license_name="MIT",
        owner="vendor_fork",
        privacy_boundary="public_vendor",
        exclusion_note="Full tracked tree.",
    ),
    RepoCatalogEntry(
        name="anki-gtts-player",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="apps/anki-gtts-player/",
        license_name="Project/Owner",
        owner="owner",
        privacy_boundary="public_code",
        exclusion_note="Full tracked tree.",
    ),
    RepoCatalogEntry(
        name="anki-tts-cli",
        role="proposed_public",
        in_recovery_15=True,
        in_import_13=True,
        destination="apps/tts-cli/",
        license_name="Project/Owner",
        owner="owner",
        privacy_boundary="public_code",
        exclusion_note="Exclude 6 untracked local sibling junctions.",
    ),
    RepoCatalogEntry(
        name="vault",
        role="private_brain",
        in_recovery_15=True,
        in_import_13=False,
        destination=None,
        license_name="Private",
        owner="owner",
        privacy_boundary="strictly_private_never_imported",
        exclusion_note="Included in 15-member recovery; strictly excluded from public monorepo import.",
    ),
    RepoCatalogEntry(
        name="multi-repo-sync",
        role="external_sync_utility",
        in_recovery_15=True,
        in_import_13=False,
        destination=None,
        license_name="MIT/Owner",
        owner="owner",
        privacy_boundary="external_utility_recovery_only",
        exclusion_note="Included in 15-member recovery; excluded from 13-source public monorepo import.",
    ),
    RepoCatalogEntry(
        name="zid",
        role="excluded_personal_utility",
        in_recovery_15=False,
        in_import_13=False,
        destination=None,
        license_name="Owner",
        owner="owner",
        privacy_boundary="excluded_personal_utility",
        exclusion_note="Strictly excluded from both 13-source import and 15-member recovery/snapshot.",
    ),
    RepoCatalogEntry(
        name="zid-name",
        role="excluded_personal_utility",
        in_recovery_15=False,
        in_import_13=False,
        destination=None,
        license_name="Owner",
        owner="owner",
        privacy_boundary="excluded_personal_utility",
        exclusion_note="Strictly excluded from both 13-source import and 15-member recovery/snapshot.",
    ),
    RepoCatalogEntry(
        name="note-creator",
        role="excluded_personal_utility",
        in_recovery_15=False,
        in_import_13=False,
        destination=None,
        license_name="Owner",
        owner="owner",
        privacy_boundary="excluded_personal_utility",
        exclusion_note="Strictly excluded from both 13-source import and 15-member recovery/snapshot.",
    ),
    RepoCatalogEntry(
        name="paste-image",
        role="excluded_personal_utility",
        in_recovery_15=False,
        in_import_13=False,
        destination=None,
        license_name="Owner",
        owner="owner",
        privacy_boundary="excluded_personal_utility",
        exclusion_note="Strictly excluded from both 13-source import and 15-member recovery/snapshot.",
    ),
    RepoCatalogEntry(
        name="remove-newline",
        role="excluded_personal_utility",
        in_recovery_15=False,
        in_import_13=False,
        destination=None,
        license_name="Owner",
        owner="owner",
        privacy_boundary="excluded_personal_utility",
        exclusion_note="Strictly excluded from both 13-source import and 15-member recovery/snapshot.",
    ),
)

CATALOG_BY_NAME: dict[str, RepoCatalogEntry] = {entry.name: entry for entry in REPO_CATALOG_20}
EXPECTED_REGISTRY_20_NAMES: frozenset[str] = frozenset(CATALOG_BY_NAME.keys())
EXPECTED_RECOVERY_15_NAMES: frozenset[str] = frozenset(e.name for e in REPO_CATALOG_20 if e.in_recovery_15)
EXPECTED_IMPORT_13_NAMES: frozenset[str] = frozenset(e.name for e in REPO_CATALOG_20 if e.in_import_13)
EXCLUDED_5_UTILITY_NAMES: frozenset[str] = frozenset(
    e.name for e in REPO_CATALOG_20 if not e.in_recovery_15 and not e.in_import_13
)

REQUIRED_CERTIFYING_STAGES: tuple[str, ...] = (
    "entropy",
    "E0",
    "E1",
    "E2",
    "E5",
    "combined",
    "clone",
    "holdout",
    "E7",
)
_FORBIDDEN_PUBLIC_PATH_PARTS = frozenset({
    ".codex",
    ".agent",
    ".claude",
    ".gemini",
    "openspec",
    "wiki",
    "acceptance",
    "skills",
    ".venvs",
})
_FORBIDDEN_PUBLIC_FILENAMES = frozenset({"agents.md", "claude.md", ".gitmodules"})
_AHK_ALLOWED_LIB = frozenset({
    "lib/WatchFolder.ahk",
    "lib/JsonParser.ahk",
    "lib/DeskStartup.ahk",
    "lib/ClipboardUtil.ahk",
    "lib/B64Util.ahk",
})
_RELEASE_HEADER_RE = re.compile(r"^##\s+Release\s+([0-9A-Za-z_-]+)\s+\(([^)]+)\)\s*$")
_PENDING_SENTINELS = frozenset({"", "pending", "tbd", "todo", "none", "null", "unknown"})
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA_PREFIX_RE = re.compile(r"^[0-9a-f]{7,40}$")


_MAX_JSON_BYTES = 32 * 1024 * 1024
_ALLOWED_GIT_SUBCOMMANDS = frozenset({
    "status",
    "rev-parse",
    "ls-files",
    "ls-remote",
    "merge-base",
    "bundle",
    "clone",
    "fsck",
})
_ALLOWED_GIT_CONFIG_FLAGS = frozenset({"core.quotepath=false", "core.longpaths=true"})
_ALLOWED_DIRTY_VAULT_LOG_LINES = frozenset({
    " M multi-repo-sync.md",
    "M  multi-repo-sync.md",
    "MM multi-repo-sync.md",
})
_VALID_INDEPENDENT_VERDICTS = frozenset({"GREEN", "YELLOW", "RED"})


def _strict_json_loads(raw_text: str, *, label: str, max_bytes: int = _MAX_JSON_BYTES) -> Any:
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


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp_path, target)


def _sha256_file(path: Path) -> tuple[str, int]:
    raw = path.read_bytes()
    return hashlib.sha256(raw).hexdigest(), len(raw)


def _is_inside_dir(candidate: Path, root: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _extract_git_config_value(args: Sequence[str], idx: int) -> tuple[str | None, int]:
    tok = args[idx]
    if tok in ("-c", "--config"):
        return (args[idx + 1] if idx + 1 < len(args) else ""), 2
    if tok.startswith("--config="):
        return tok[len("--config="):], 1
    if tok.startswith("-c") and len(tok) > 2:
        return tok[2:], 1
    return None, 0


def _validate_all_git_config_flags(args: Sequence[str]) -> None:
    idx = 0
    while idx < len(args):
        cfg_val, step = _extract_git_config_value(args, idx)
        if step > 0 and cfg_val not in _ALLOWED_GIT_CONFIG_FLAGS:
            raise ValueError(f"Refused unsupported git config flag: {cfg_val!r}")
        idx += step if step > 0 else 1


def _consume_readonly_git_config_flags(args: Sequence[str]) -> int:
    idx = 0
    while idx < len(args):
        _cfg_val, step = _extract_git_config_value(args, idx)
        if step == 0:
            break
        idx += step
    return idx


def _validate_readonly_git_args(args: Sequence[str]) -> None:
    _validate_all_git_config_flags(args)
    idx = _consume_readonly_git_config_flags(args)
    sub = args[idx] if idx < len(args) else ""
    if sub not in _ALLOWED_GIT_SUBCOMMANDS:
        raise ValueError(f"Refused non-read-only git subcommand: {args!r}")
    if sub == "bundle" and (idx + 1 >= len(args) or args[idx + 1] not in ("create", "verify")):
        raise ValueError(f"Refused unsupported git bundle action: {args!r}")


def _run_readonly_git(repo_path: Path, args: Sequence[str], *, timeout: int = 120) -> tuple[int, str, str]:
    """Execute strictly read-only git inspection commands; mutating subcommands are rejected fail-fast."""
    _validate_readonly_git_args(args)
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _parse_json_sync_registry(raw: str, label: str) -> dict[str, Path]:
    parsed = _strict_json_loads(raw, label=label)
    if not isinstance(parsed, dict):
        raise ValueError("JSON sync registry must be an object mapping repo names to paths")
    return {str(k): Path(str(v)) for k, v in parsed.items()}


def _assign_targets_repos(node: ast.stmt) -> bool:
    if not isinstance(node, ast.Assign):
        return False
    return any(isinstance(tgt, ast.Name) and tgt.id == "REPOS" for tgt in node.targets)


def _parse_python_sync_registry(raw: str, registry_path: Path) -> dict[str, Path]:
    tree = ast.parse(raw, filename=str(registry_path))
    for node in tree.body:
        if _assign_targets_repos(node):
            assert isinstance(node, ast.Assign)
            val = ast.literal_eval(node.value)
            if not isinstance(val, dict):
                raise ValueError("REPOS assignment in sync registry is not a dict")
            return {str(k): Path(str(v)) for k, v in val.items()}
    raise ValueError(f"REPOS dictionary not found in {registry_path}")


def load_sync_registry_readonly(registry_path: Path) -> dict[str, Path]:
    """Parse REPOS mapping from multi-repo-sync.py via AST (never imports or executes it) or JSON."""
    if not registry_path.is_file():
        raise ValueError(f"sync registry file not found: {registry_path}")
    raw = registry_path.read_text(encoding="utf-8")
    if registry_path.suffix.lower() == ".json":
        return _parse_json_sync_registry(raw, registry_path.name)
    return _parse_python_sync_registry(raw, registry_path)


def validate_external_attempt_dir(
    attempt_dir: Path,
    source_roots: Sequence[Path],
) -> tuple[bool, str | None]:
    """Ensure attempt_dir is strictly external to all participating source trees and not reused."""
    resolved = attempt_dir.resolve()
    for src in source_roots:
        src_res = src.resolve()
        if _is_inside_dir(resolved, src_res) or _is_inside_dir(src_res, resolved):
            return False, "snapshot attempt directory overlaps a participating source repository tree"
    if resolved.exists():
        if not resolved.is_dir():
            return False, "snapshot attempt path already exists as a non-directory"
        if any(resolved.iterdir()):
            return False, "snapshot attempt directory already exists and is non-empty (reused directory forbidden)"
    return True, None


def validate_interpreter_identity(
    actual_executable: Path,
    expected_executable: Path | None,
) -> tuple[bool, str | None]:
    if expected_executable is None:
        return True, None
    act = os.path.normcase(str(actual_executable.resolve()))
    exp = os.path.normcase(str(expected_executable.resolve()))
    if act != exp:
        return False, f"wrong Python interpreter: actual={actual_executable.name}, expected={expected_executable.name}"
    return True, None


def _find_last_release_header(lines: Sequence[str]) -> tuple[int | None, str, str]:
    last_idx: int | None = None
    last_id = ""
    last_ts = ""
    for idx, line in enumerate(lines):
        m = _RELEASE_HEADER_RE.match(line.strip())
        if m:
            last_idx, last_id, last_ts = idx, m.group(1), m.group(2)
    return last_idx, last_id, last_ts


def _parse_release_table_row(s: str) -> tuple[str, dict[str, str]] | None:
    if not s or s.startswith("REPOSITORY"):
        return None
    parts = s.split()
    if len(parts) < 4:
        return None
    return parts[0], {"status": parts[1], "branch": parts[2], "commit_prefix": parts[3]}


def _parse_release_fence_rows(lines: Sequence[str]) -> dict[str, dict[str, str]]:
    repos: dict[str, dict[str, str]] = {}
    in_fence = False
    for line in lines:
        s = line.strip()
        if s.startswith("```"):
            if in_fence:
                break
            in_fence = True
            continue
        parsed = _parse_release_table_row(s) if in_fence else None
        if parsed is not None:
            repos[parsed[0]] = parsed[1]
    return repos


def parse_latest_release_log_entry(log_text: str) -> dict[str, Any] | None:
    """Parse the final Release section from multi-repo-sync.md into structured repo rows."""
    lines = log_text.splitlines()
    last_idx, last_id, last_ts = _find_last_release_header(lines)
    if last_idx is None:
        return None
    return {"release_id": last_id, "timestamp": last_ts, "repos": _parse_release_fence_rows(lines[last_idx + 1:])}


def _reconcile_registry_membership(registry: Mapping[str, Path]) -> list[str]:
    obs = set(registry.keys())
    if obs == EXPECTED_REGISTRY_20_NAMES:
        return []
    missing = sorted(EXPECTED_REGISTRY_20_NAMES - obs)
    extra = sorted(obs - EXPECTED_REGISTRY_20_NAMES)
    return [
        f"registry 20-name reconciliation mismatch (missing={missing}, extra={extra}, "
        f"observed={len(obs)}, expected={len(EXPECTED_REGISTRY_20_NAMES)})"
    ]


def _base_repo_record(name: str, repo_path: Path) -> dict[str, Any]:
    entry = CATALOG_BY_NAME[name]
    return {
        "name": name,
        "role": entry.role,
        "in_recovery_15": entry.in_recovery_15,
        "in_import_13": entry.in_import_13,
        "destination": entry.destination,
        "license": entry.license_name,
        "owner": entry.owner,
        "privacy_boundary": entry.privacy_boundary,
        "exclusion_note": entry.exclusion_note,
        "prior_exceptions": list(entry.prior_exceptions),
        "exists": repo_path.is_dir(),
        "status_readable": False,
        "branch": None,
        "commit_sha": None,
        "tree_sha": None,
        "dirty_files": [],
        "tracked_count": 0,
    }


def _check_repo_git_root(name: str, repo_path: Path) -> str | None:
    if not repo_path.is_dir():
        return f"{name}: missing repository path"
    if not (repo_path / ".git").exists():
        return f"{name}: unreadable git status (missing .git at repository root)"
    rc_top, out_top, err_top = _run_readonly_git(repo_path, ["rev-parse", "--show-toplevel"])
    if rc_top != 0:
        return f"{name}: unreadable git status ({err_top.strip() or 'toplevel mismatch'})"
    if os.path.normcase(str(Path(out_top.strip()).resolve())) != os.path.normcase(str(repo_path.resolve())):
        return f"{name}: unreadable git status (toplevel mismatch)"
    return None


def _is_allowed_dirty_vault_log(name: str, dirty: Sequence[str], allow_dirty_vault_log_only: bool) -> bool:
    return (
        allow_dirty_vault_log_only
        and name == "vault"
        and bool(dirty)
        and all(d in _ALLOWED_DIRTY_VAULT_LOG_LINES for d in dirty)
    )


def _check_branch_policy(name: str, branch: str, expected_branch: str | None) -> list[str]:
    issues: list[str] = []
    if branch == "HEAD":
        issues.append(f"{name}: detached HEAD not allowed for coordinated candidate")
    if expected_branch is not None and branch != expected_branch:
        issues.append(f"{name}: wrong branch (observed={branch!r}, expected={expected_branch!r})")
    return issues


def _populate_repo_head_identity(
    name: str,
    repo_path: Path,
    record: dict[str, Any],
    expected_branch: str | None,
) -> list[str]:
    rc_h, out_h, err_h = _run_readonly_git(repo_path, ["rev-parse", "HEAD"])
    rc_t, out_t, err_t = _run_readonly_git(repo_path, ["rev-parse", "HEAD^{tree}"])
    rc_b, out_b, err_b = _run_readonly_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
    if (rc_h, rc_t, rc_b) != (0, 0, 0):
        return [f"{name}: failed rev-parse ({err_h or err_t or err_b})"]
    record["commit_sha"] = out_h.strip()
    record["tree_sha"] = out_t.strip()
    record["branch"] = out_b.strip()
    return _check_branch_policy(name, record["branch"], expected_branch)


def _populate_repo_status_readonly(
    name: str,
    repo_path: Path,
    record: dict[str, Any],
    allow_dirty_vault_log_only: bool,
) -> tuple[bool, list[str]]:
    rc_st, out_st, err_st = _run_readonly_git(repo_path, ["status", "--porcelain=v1"])
    if rc_st != 0:
        reason = err_st.strip() or f"rc={rc_st}"
        return False, [f"{name}: unreadable git status ({reason})"]
    record["status_readable"] = True
    dirty = [ln for ln in out_st.splitlines() if ln.strip()]
    record["dirty_files"] = dirty
    if dirty and not _is_allowed_dirty_vault_log(name, dirty, allow_dirty_vault_log_only):
        return True, [f"{name}: dirty working tree ({len(dirty)} entry/entries)"]
    return True, []


def _inspect_single_repo_readonly(
    name: str,
    repo_path: Path,
    *,
    expected_branch: str | None = None,
    allow_dirty_vault_log_only: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    record = _base_repo_record(name, repo_path)
    root_err = _check_repo_git_root(name, repo_path)
    if root_err is not None:
        return record, [root_err]
    ok_status, issues = _populate_repo_status_readonly(name, repo_path, record, allow_dirty_vault_log_only)
    if not ok_status:
        return record, issues
    issues.extend(_populate_repo_head_identity(name, repo_path, record, expected_branch))
    return record, issues


def _is_excluded_by_repo_subtree(name: str, rel_posix: str) -> bool:
    if name == "kardenwort-desk" and rel_posix.startswith(".codex/skills/"):
        return True
    if name != "autohotkey":
        return False
    allowed = (
        rel_posix.startswith("kardenwort-window/")
        or rel_posix in _AHK_ALLOWED_LIB
        or rel_posix.startswith("assets/numbers/")
    )
    return not allowed


def _is_forbidden_public_rel_path(rel_posix: str) -> bool:
    parts_low = [p.lower() for p in rel_posix.split("/")]
    return any(p in _FORBIDDEN_PUBLIC_PATH_PARTS for p in parts_low) or parts_low[-1] in _FORBIDDEN_PUBLIC_FILENAMES


def _classify_ls_files_line(name: str, destination: str, line: str) -> tuple[str | None, str | None]:
    if "\t" not in line:
        return None, None
    meta, rel = line.split("\t", 1)
    rel_posix = rel.strip().strip('"').replace("\\", "/")
    if meta.split()[0] in ("120000", "160000"):
        return None, f"{name}: tracked symlink/submodule forbidden ({rel_posix})"
    if _is_excluded_by_repo_subtree(name, rel_posix):
        return None, None
    if _is_forbidden_public_rel_path(rel_posix):
        return None, f"{name}: forbidden private/brain path in projected import ({rel_posix})"
    return f"{destination}{rel_posix}", None


def _project_import_paths(name: str, repo_path: Path) -> tuple[list[str], list[str]]:
    """Return projected relative destination paths and any symlink/submodule/privacy violations."""
    entry = CATALOG_BY_NAME[name]
    assert entry.destination is not None
    rc, out, err = _run_readonly_git(repo_path, ["-c", "core.quotepath=false", "ls-files", "-s"])
    if rc != 0:
        return [], [f"{name}: git ls-files -s failed ({err.strip()})"]
    projected: list[str] = []
    violations: list[str] = []
    for line in out.splitlines():
        proj, viol = _classify_ls_files_line(name, entry.destination, line)
        if proj is not None:
            projected.append(proj)
        if viol is not None:
            violations.append(viol)
    return projected, violations


def check_projected_destination_collisions(
    projected_by_repo: Mapping[str, Sequence[str]],
) -> list[str]:
    """Detect exact or case-folded path collisions across the 13 projected monorepo destinations."""
    seen: dict[str, tuple[str, str]] = {}
    collisions: list[str] = []
    for repo_name, paths in sorted(projected_by_repo.items()):
        for rel in paths:
            folded = rel.lower()
            if folded in seen:
                prev_repo, prev_rel = seen[folded]
                collisions.append(f"case-collision: {prev_repo}:{prev_rel} <-> {repo_name}:{rel}")
            else:
                seen[folded] = (repo_name, rel)
    return collisions


def _is_vault_predecessor_ancestor(vault_repo_path: Path | None, pref: str) -> bool:
    if vault_repo_path is None or not vault_repo_path.is_dir():
        return False
    rc_anc, _, _ = _run_readonly_git(
        vault_repo_path, ["merge-base", "--is-ancestor", f"{pref}^{{commit}}", "HEAD"]
    )
    return rc_anc == 0


def _str_field(mapping: Mapping[str, Any], key: str) -> str:
    val = mapping.get(key)
    return "" if val is None else str(val)


def _is_matching_release_sha(
    name: str,
    obs_sha: str,
    pref: str,
    vault_repo_path: Path | None,
) -> bool:
    if obs_sha.startswith(pref):
        return True
    return name == "vault" and _is_vault_predecessor_ancestor(vault_repo_path, pref)


def _check_release_log_member_status_and_branch(
    name: str,
    obs: Mapping[str, Any],
    logged: Mapping[str, Any],
) -> str | None:
    status = _str_field(logged, "status").lower()
    if status != "clean":
        return f"release log non-clean status for {name}: {status!r}"
    log_branch = _str_field(logged, "branch")
    if not log_branch:
        return f"release log missing branch for {name}"
    obs_branch = _str_field(obs, "branch")
    if obs_branch and log_branch != obs_branch:
        return f"release log branch drift for {name}: log={log_branch!r} vs HEAD={obs_branch!r}"
    return None


def _check_single_release_log_member(
    name: str,
    obs: Mapping[str, Any] | None,
    logged: Mapping[str, Any] | None,
    vault_repo_path: Path | None,
) -> str | None:
    if not obs or not logged:
        return f"release log missing recovery member {name}"
    sb_err = _check_release_log_member_status_and_branch(name, obs, logged)
    if sb_err is not None:
        return sb_err
    obs_sha = _str_field(obs, "commit_sha")
    pref = _str_field(logged, "commit_prefix")
    if not _SHA_PREFIX_RE.match(pref):
        return f"release log invalid commit prefix for {name}: {pref!r}"
    if _is_matching_release_sha(name, obs_sha, pref, vault_repo_path):
        return None
    return f"history-log predecessor drift for {name}: log={pref} vs HEAD={obs_sha[:9]}"


def check_release_log_predecessor(
    log_entry: Mapping[str, Any] | None,
    observed_records: Mapping[str, Mapping[str, Any]],
    *,
    vault_repo_path: Path | None = None,
) -> list[str]:
    """Reconcile the committed release-log predecessor without requiring a self-referential Vault commit."""
    if log_entry is None:
        return ["release history log contains no parseable Release section"]
    log_repos = log_entry.get("repos") or {}
    if set(log_repos.keys()) != EXPECTED_REGISTRY_20_NAMES:
        return [f"release log repo set mismatch (found {len(log_repos)} vs 20)"]
    errors: list[str] = []
    for name in sorted(EXPECTED_RECOVERY_15_NAMES):
        err = _check_single_release_log_member(name, observed_records.get(name), log_repos.get(name), vault_repo_path)
        if err is not None:
            errors.append(err)
    return errors


def _validate_recovery_member_selection(recovery_members: Sequence[str] | None) -> list[str]:
    if recovery_members is None:
        return []
    errors: list[str] = []
    rec_set = set(recovery_members)
    leaked_excluded = sorted(rec_set & EXCLUDED_5_UTILITY_NAMES)
    if leaked_excluded:
        errors.append(f"excluded personal utility leaked into recovery set: {leaked_excluded}")
    if rec_set != EXPECTED_RECOVERY_15_NAMES:
        errors.append(
            f"recovery member set mismatch (missing={sorted(EXPECTED_RECOVERY_15_NAMES - rec_set)}, "
            f"extra={sorted(rec_set - EXPECTED_RECOVERY_15_NAMES)})"
        )
    return errors


def _inspect_and_project_registry_member(
    name: str,
    repo_path: Path,
    *,
    expected_branch: str | None,
    allow_dirty_vault_log_only: bool,
) -> tuple[dict[str, Any], list[str] | None, list[str]]:
    rec, repo_errs = _inspect_single_repo_readonly(
        name,
        repo_path,
        expected_branch=expected_branch,
        allow_dirty_vault_log_only=allow_dirty_vault_log_only,
    )
    errors = list(repo_errs) if CATALOG_BY_NAME[name].in_recovery_15 else []
    projected: list[str] | None = None
    if CATALOG_BY_NAME[name].in_import_13 and rec["exists"] and rec["status_readable"]:
        projected, p_errs = _project_import_paths(name, repo_path)
        rec["tracked_count"] = len(projected)
        errors.extend(p_errs)
    return rec, projected, errors


def verify_candidate_repositories(
    registry: Mapping[str, Path],
    *,
    recovery_members: Sequence[str] | None = None,
    expected_branches: Mapping[str, str] | None = None,
    release_log_text: str | None = None,
    allow_dirty_vault_log_only: bool = False,
) -> dict[str, Any]:
    """Run strictly read-only verification across the 20-name registry, 15 recovery set, and 13 import plans."""
    errors = _reconcile_registry_membership(registry) + _validate_recovery_member_selection(recovery_members)
    records: dict[str, dict[str, Any]] = {}
    projected_by_repo: dict[str, list[str]] = {}
    exp_br = expected_branches or {}
    for name in sorted(EXPECTED_REGISTRY_20_NAMES & set(registry.keys())):
        rec, proj, m_errs = _inspect_and_project_registry_member(
            name,
            registry[name],
            expected_branch=exp_br.get(name),
            allow_dirty_vault_log_only=allow_dirty_vault_log_only,
        )
        records[name] = rec
        errors.extend(m_errs)
        if proj is not None:
            projected_by_repo[name] = proj

    errors.extend(check_projected_destination_collisions(projected_by_repo))
    parsed_log = parse_latest_release_log_entry(release_log_text) if release_log_text is not None else None
    if release_log_text is not None:
        errors.extend(check_release_log_predecessor(parsed_log, records, vault_repo_path=registry.get("vault")))

    return {
        "ok": len(errors) == 0,
        "registry_count": len(registry),
        "recovery_15_count": len(EXPECTED_RECOVERY_15_NAMES),
        "import_13_count": len(EXPECTED_IMPORT_13_NAMES),
        "excluded_5_utilities": sorted(EXCLUDED_5_UTILITY_NAMES),
        "projected_import_file_total": sum(len(v) for v in projected_by_repo.values()),
        "release_log_predecessor": parsed_log,
        "repositories": records,
        "errors": errors,
    }


def _win_extended_path(path: Path) -> str:
    raw = str(path.resolve())
    if os.name != "nt" or raw.startswith("\\\\?\\"):
        return raw
    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw.lstrip("\\")
    return "\\\\?\\" + raw


def _make_writable_best_effort(path_str: str) -> None:
    try:
        os.chmod(path_str, stat.S_IWRITE)
    except OSError:
        pass


def _rmtree_longpath_safe(path: Path) -> None:
    if not path.exists():
        return
    if os.name != "nt":
        shutil.rmtree(path)
        return
    root_str = _win_extended_path(path)
    for dirpath, dirnames, filenames in os.walk(root_str, topdown=False):
        for fname in filenames:
            fp = os.path.join(dirpath, fname)
            _make_writable_best_effort(fp)
            os.unlink(fp)
        for dname in dirnames:
            dp = os.path.join(dirpath, dname)
            _make_writable_best_effort(dp)
            os.rmdir(dp)
    _make_writable_best_effort(root_str)
    os.rmdir(root_str)


def _build_bundle_clone_args(
    bundle_file: Path,
    clone_dir: Path,
    exp_branch: str | None,
) -> list[str]:
    cmd = ["clone", "-c", "core.longpaths=true"]
    if exp_branch:
        cmd.extend(["-b", exp_branch])
    cmd.extend([str(bundle_file), str(clone_dir)])
    return cmd


def _restore_single_bundle_member(
    name: str,
    src: Path,
    exp_commit: str,
    exp_tree: str,
    tmp_dir: Path,
    *,
    exp_branch: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    bundle_file = tmp_dir / f"{name}.bundle"
    clone_dir = tmp_dir / f"clone-{name}"
    try:
        rc_b, _, err_b = _run_readonly_git(src, ["bundle", "create", str(bundle_file), "--all"], timeout=300)
        if rc_b != 0 or not bundle_file.is_file():
            return {"ok": False, "stage": "bundle_create"}, f"{name}: bundle create failed ({err_b.strip()})"
        b_sha, b_bytes = _sha256_file(bundle_file)
        rc_c, _, err_c = _run_readonly_git(
            tmp_dir, _build_bundle_clone_args(bundle_file, clone_dir, exp_branch), timeout=300
        )
        if rc_c != 0:
            return (
                {"ok": False, "stage": "clone", "bundle_sha256": b_sha, "bundle_bytes": b_bytes},
                f"{name}: offline bundle clone failed ({err_c.strip()})",
            )
        return _verify_cloned_bundle_integrity(
            name, clone_dir, exp_commit, exp_tree, b_sha, b_bytes, exp_branch=exp_branch
        )
    finally:
        _rmtree_longpath_safe(clone_dir)
        if bundle_file.exists():
            bundle_file.unlink()


def _verify_cloned_bundle_integrity(
    name: str,
    clone_dir: Path,
    exp_commit: str,
    exp_tree: str,
    b_sha: str,
    b_bytes: int,
    *,
    exp_branch: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    rc_f, _, _ = _run_readonly_git(clone_dir, ["fsck", "--full"], timeout=300)
    rc_ch, out_ch, _ = _run_readonly_git(clone_dir, ["rev-parse", "HEAD"])
    rc_ct, out_ct, _ = _run_readonly_git(clone_dir, ["rev-parse", "HEAD^{tree}"])
    rc_cb, out_cb, _ = _run_readonly_git(clone_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    obs_c, obs_t, obs_b = out_ch.strip(), out_ct.strip(), out_cb.strip()
    branch_ok = True if exp_branch is None else (rc_cb == 0 and obs_b == exp_branch)
    ok_repo = (rc_f, rc_ch, rc_ct) == (0, 0, 0) and obs_c == exp_commit and obs_t == exp_tree and branch_ok
    err = None
    if not ok_repo:
        err = (
            f"{name}: bundle restore mismatch (fsck={rc_f}, commit_match={obs_c == exp_commit}, "
            f"tree_match={obs_t == exp_tree}, branch_match={branch_ok})"
        )
    return {
        "ok": ok_repo,
        "bundle_sha256": b_sha,
        "bundle_bytes": b_bytes,
        "fsck_rc": rc_f,
        "verified_commit_sha": obs_c,
        "verified_tree_sha": obs_t,
        "verified_branch": obs_b,
        "commit_sha_match": obs_c == exp_commit,
        "tree_sha_match": obs_t == exp_tree,
        "branch_match": branch_ok,
    }, err


def _validate_bundle_scratch_root(scratch_root: Path | None, recovery_paths: Mapping[str, Path]) -> str | None:
    if scratch_root is None:
        return None
    resolved = scratch_root.resolve()
    for src in recovery_paths.values():
        if _is_inside_dir(resolved, src) or _is_inside_dir(src, resolved):
            return "bundle scratch_root overlaps a participating source repository tree"
    return None


def run_disconnected_bundle_restore_drill(
    recovery_paths: Mapping[str, Path],
    expected_commits: Mapping[str, tuple[str, str]],
    *,
    scratch_root: Path | None = None,
    expected_branches: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Create temporary offline git bundles, clone with core.longpaths=true, fsck --full, and compare commit/tree."""
    if set(recovery_paths.keys()) != EXPECTED_RECOVERY_15_NAMES:
        return {
            "ok": False,
            "repos_tested": len(recovery_paths),
            "results": {},
            "errors": ["bundle drill requires exact 15 recovery members"],
        }
    scratch_err = _validate_bundle_scratch_root(scratch_root, recovery_paths)
    if scratch_err is not None:
        return {"ok": False, "repos_tested": 0, "results": {}, "errors": [scratch_err]}
    parent_dir = str(scratch_root.resolve()) if scratch_root is not None else None
    tmp_dir = Path(tempfile.mkdtemp(prefix="kw-bd-", dir=parent_dir))
    results: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    exp_br = expected_branches or {}
    try:
        for name in sorted(EXPECTED_RECOVERY_15_NAMES):
            exp_c, exp_t = expected_commits[name]
            rec, err = _restore_single_bundle_member(
                name, recovery_paths[name], exp_c, exp_t, tmp_dir, exp_branch=exp_br.get(name)
            )
            results[name] = rec
            if err is not None:
                errors.append(err)
    finally:
        _rmtree_longpath_safe(tmp_dir)
    return {"ok": len(errors) == 0, "repos_tested": len(results), "results": results, "errors": errors}


_TRANSIENT_REMOTE_ERROR_MARKERS: tuple[str, ...] = (
    "connection was reset",
    "connection reset",
    "recv failure",
    "send failure",
    "timed out",
    "ssl_read",
    "early eof",
    "could not resolve",
    "failed to connect",
    "empty reply",
    "remote end hung up",
)


def _is_transient_remote_error(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(marker in low for marker in _TRANSIENT_REMOTE_ERROR_MARKERS)


def _ls_remote_with_retry(
    src: Path,
    ref: str,
    *,
    max_attempts: int = 3,
    backoff_s: float = 1.0,
) -> tuple[int, str, str]:
    rc, out, err = 1, "", ""
    for attempt in range(max_attempts):
        rc, out, err = _run_readonly_git(src, ["ls-remote", "origin", ref], timeout=60)
        if rc == 0 or not _is_transient_remote_error(err) or attempt + 1 >= max_attempts:
            return rc, out, err
        time.sleep(backoff_s * (attempt + 1))
    return rc, out, err


def _check_single_remote_head(name: str, src: Path, branch: str, exp_sha: str) -> tuple[dict[str, Any], str | None]:
    ref = f"refs/heads/{branch}"
    rc, out, err = _ls_remote_with_retry(src, ref)
    remote_sha = out.split()[0] if (rc == 0 and out.strip()) else None
    matched = rc == 0 and remote_sha == exp_sha
    err_msg = (
        None
        if matched
        else f"{name}: remote head mismatch for {ref} (remote={remote_sha!r}, expected={exp_sha!r})"
    )
    return {
        "ok": matched,
        "ref": ref,
        "remote_sha": remote_sha,
        "expected_sha": exp_sha,
        "rc": rc,
        "error": err.strip() if rc != 0 else None,
    }, err_msg


def run_readonly_remote_head_proof(
    recovery_paths: Mapping[str, Path],
    expected_heads: Mapping[str, tuple[str, str]],
) -> dict[str, Any]:
    """Verify remote origin branch heads via read-only git ls-remote across all 15 recovery members."""
    if set(recovery_paths.keys()) != EXPECTED_RECOVERY_15_NAMES:
        return {"ok": False, "repos_tested": len(recovery_paths), "results": {}, "errors": ["requires 15 members"]}
    results: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for name in sorted(EXPECTED_RECOVERY_15_NAMES):
        branch, exp_sha = expected_heads[name]
        rec, err = _check_single_remote_head(name, recovery_paths[name], branch, exp_sha)
        results[name] = rec
        if err is not None:
            errors.append(err)
    return {"ok": len(errors) == 0, "repos_tested": len(results), "results": results, "errors": errors}


def _has_pending_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _PENDING_SENTINELS
    return False


_FULL_SCOPE_CERTIFYING_STAGES: frozenset[str] = frozenset({"combined", "clone", "E7"})


def _is_exact_int(val: Any) -> bool:
    return type(val) is int


def _is_zero_int(val: Any) -> bool:
    return type(val) is int and val == 0


def _both_exact_bool(a: Any, b: Any, expected: bool) -> bool:
    return a is expected and b is expected


def _check_full_scope_stage_attestation(name: str, st: Mapping[str, Any]) -> str | None:
    if name not in _FULL_SCOPE_CERTIFYING_STAGES:
        return None
    if st.get("measured_scope") != "full" or st.get("certifying") is not True:
        return f"full-scope stage {name!r} must record measured_scope='full' and certifying=True"
    return None


def _verify_single_detached_stage(st: Any) -> tuple[str | None, list[str]]:
    if not isinstance(st, dict) or not isinstance(st.get("name"), str):
        return None, ["malformed stage record in detached receipt"]
    name = st["name"]
    checks = (
        (st.get("ok") is not True, f"stage {name!r} did not pass in detached receipt"),
        (
            not (_is_zero_int(st.get("parent_exit")) and _is_zero_int(st.get("child_exit"))),
            f"stage {name!r} recorded non-zero or non-int exit code",
        ),
        (
            not _is_zero_int(st.get("protected_deltas")),
            f"stage {name!r} recorded non-zero or missing protected_deltas",
        ),
    )
    errors = [msg for failed, msg in checks if failed]
    scope_err = _check_full_scope_stage_attestation(name, st)
    if scope_err is not None:
        errors.append(scope_err)
    return name, errors


def _verify_detached_stages(receipt: Mapping[str, Any]) -> list[str]:
    stages = receipt.get("stages")
    if not isinstance(stages, list) or not stages:
        return ["missing or empty stages list in detached receipt"]
    seen: list[str] = []
    errors: list[str] = []
    for st in stages:
        name, st_errs = _verify_single_detached_stage(st)
        errors.extend(st_errs)
        if name is not None:
            seen.append(name)
    if len(seen) != len(set(seen)) or set(seen) != set(REQUIRED_CERTIFYING_STAGES):
        errors.append("stages list does not match exact REQUIRED_CERTIFYING_STAGES set")
    return errors


def _verify_detached_mode_and_finalization(
    manifest: Mapping[str, Any],
    receipt: Mapping[str, Any],
    expected_mode: str,
) -> list[str]:
    mode_mismatch = (receipt.get("mode"), manifest.get("mode")) != (expected_mode, expected_mode)
    provisional_in_final = expected_mode == "final" and not _both_exact_bool(
        receipt.get("provisional"), manifest.get("provisional"), False
    )
    checks = (
        (
            not _both_exact_bool(receipt.get("finalized"), manifest.get("finalized"), True),
            "interrupted or unfinalized detached release evidence",
        ),
        (
            mode_mismatch,
            f"evidence mode mismatch (receipt={receipt.get('mode')!r}, "
            f"manifest={manifest.get('mode')!r}, expected={expected_mode!r})",
        ),
        (provisional_in_final, "provisional evidence cannot satisfy final certification"),
        (manifest.get("run_id") != receipt.get("run_id"), "manifest run_id mismatches receipt run_id"),
    )
    return [msg for failed, msg in checks if failed]


def _verify_detached_boolean_gates(manifest: Mapping[str, Any], receipt: Mapping[str, Any]) -> list[str]:
    cand = manifest.get("candidate") or {}
    checks = (
        (receipt.get("ok") is not True, "detached receipt recorded ok != True"),
        (bool(receipt.get("blocking_errors")), "detached receipt contains non-empty blocking_errors"),
        (receipt.get("complete_ladder") is not True, "detached receipt did not execute complete certifying ladder"),
        (receipt.get("after_candidate_unchanged") is not True, "post-run candidate verification failed or missing"),
        (manifest.get("after_candidate_ok") is not True, "manifest after_candidate_ok is not True"),
        (cand.get("ok") is not True or bool(cand.get("errors")), "manifest candidate verification failed or dirty"),
        (receipt.get("retry_unexplained") is True, "unexplained retry recorded in receipt"),
        (receipt.get("interpreter_matches") is not True, "interpreter verification failed or missing"),
    )
    return [msg for failed, msg in checks if failed]


def _verify_detached_top_level_shas(
    receipt: Mapping[str, Any],
    current_candidate_heads: Mapping[str, tuple[str, str]],
) -> list[str]:
    desk_c, desk_t = current_candidate_heads.get("kardenwort-desk", ("", ""))
    vault_c, vault_t = current_candidate_heads.get("vault", ("", ""))
    checks = (
        (receipt.get("desk_commit_sha") != desk_c, "receipt desk_commit_sha mismatches current candidate"),
        (receipt.get("desk_tree_sha") != desk_t, "receipt desk_tree_sha mismatches current candidate"),
        (receipt.get("vault_commit_sha") != vault_c, "receipt vault_commit_sha mismatches current candidate"),
        (receipt.get("vault_tree_sha") != vault_t, "receipt vault_tree_sha mismatches current candidate"),
    )
    return [msg for failed, msg in checks if failed]


def _verify_final_release_log_present(manifest: Mapping[str, Any], expected_mode: str) -> list[str]:
    if expected_mode != "final":
        return []
    cand = manifest.get("candidate") or {}
    predecessor = cand.get("release_log_predecessor")
    if not isinstance(predecessor, dict) or _has_pending_value(predecessor.get("release_id")):
        return ["final mode manifest missing verified release_log_predecessor"]
    return []


def build_independent_verdict_payload(
    *,
    manifest_path: Path,
    receipt_path: Path,
    verdict: str,
    auditor_evidence_zid: str,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Build an immutable external independent_verdict.json payload bound to manifest and receipt SHAs."""
    if verdict not in _VALID_INDEPENDENT_VERDICTS:
        allowed = sorted(_VALID_INDEPENDENT_VERDICTS)
        raise ValueError(f"invalid independent verdict {verdict!r}; expected one of {allowed}")
    if _has_pending_value(auditor_evidence_zid):
        raise ValueError("auditor_evidence_zid must be a non-empty concrete ZID")
    receipt = _strict_json_loads(receipt_path.read_text(encoding="utf-8"), label=receipt_path.name)
    if not isinstance(receipt, dict):
        raise ValueError("receipt must be a JSON object")
    manifest_sha, _ = _sha256_file(manifest_path)
    receipt_sha, _ = _sha256_file(receipt_path)
    return {
        "schema_version": 1,
        "run_id": receipt.get("run_id"),
        "manifest_sha256": manifest_sha,
        "receipt_sha256": receipt_sha,
        "desk_commit_sha": receipt.get("desk_commit_sha"),
        "vault_commit_sha": receipt.get("vault_commit_sha"),
        "verdict": verdict,
        "auditor_evidence_zid": str(auditor_evidence_zid).strip(),
        "recorded_at": recorded_at or datetime.now(timezone.utc).isoformat(),
    }


def write_independent_verdict_artifact(
    verdict_path: Path,
    *,
    manifest_path: Path,
    receipt_path: Path,
    verdict: str,
    auditor_evidence_zid: str,
    source_roots: Sequence[Path] = (),
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Write an immutable external independent_verdict.json without mutating snapshot_receipt.json."""
    if any(_is_inside_dir(verdict_path, src) for src in source_roots):
        raise ValueError("independent verdict artifact resides inside participating source repository tree")
    if verdict_path.exists():
        raise ValueError("independent verdict artifact already exists (overwriting immutable verdict forbidden)")
    payload = build_independent_verdict_payload(
        manifest_path=manifest_path,
        receipt_path=receipt_path,
        verdict=verdict,
        auditor_evidence_zid=auditor_evidence_zid,
        recorded_at=recorded_at,
    )
    _atomic_write_json(verdict_path, payload)
    return payload


def _check_verdict_artifact_fields(
    verdict_obj: Mapping[str, Any],
    *,
    manifest_sha: str,
    receipt_sha: str,
    receipt: Mapping[str, Any],
    current_candidate_heads: Mapping[str, tuple[str, str]],
) -> list[str]:
    desk_c = current_candidate_heads.get("kardenwort-desk", ("", ""))[0]
    vault_c = current_candidate_heads.get("vault", ("", ""))[0]
    verdict_val = verdict_obj.get("verdict")
    schema_ver = verdict_obj.get("schema_version")
    checks = (
        (not (_is_exact_int(schema_ver) and schema_ver == 1), "independent verdict schema_version must be 1"),
        (verdict_val != "GREEN", f"independent verdict must be 'GREEN', got {verdict_val!r}"),
        (
            _has_pending_value(verdict_obj.get("auditor_evidence_zid")),
            "independent verdict missing auditor_evidence_zid",
        ),
        (_has_pending_value(verdict_obj.get("recorded_at")), "independent verdict missing recorded_at"),
        (verdict_obj.get("run_id") != receipt.get("run_id"), "independent verdict run_id mismatches receipt"),
        (verdict_obj.get("manifest_sha256") != manifest_sha, "independent verdict manifest_sha256 mismatch"),
        (verdict_obj.get("receipt_sha256") != receipt_sha, "independent verdict receipt_sha256 mismatch"),
        (verdict_obj.get("desk_commit_sha") != desk_c, "independent verdict desk_commit_sha mismatch"),
        (verdict_obj.get("vault_commit_sha") != vault_c, "independent verdict vault_commit_sha mismatch"),
    )
    return [msg for failed, msg in checks if failed]


def _verify_independent_verdict_artifact(
    verdict_path: Path,
    *,
    manifest_sha: str,
    receipt_sha: str,
    receipt: Mapping[str, Any],
    current_candidate_heads: Mapping[str, tuple[str, str]],
    source_roots: Sequence[Path],
) -> list[str]:
    if not verdict_path.is_file():
        return ["missing detached independent verdict file"]
    if any(_is_inside_dir(verdict_path, src) for src in source_roots):
        return ["detached independent verdict resides inside participating source repository tree"]
    try:
        verdict_obj = _strict_json_loads(verdict_path.read_text(encoding="utf-8"), label=verdict_path.name)
    except (OSError, ValueError) as exc:
        return [f"malformed detached verdict JSON: {type(exc).__name__}: {exc}"]
    if not isinstance(verdict_obj, dict):
        return ["malformed detached verdict JSON: verdict must be a JSON object"]
    return _check_verdict_artifact_fields(
        verdict_obj,
        manifest_sha=manifest_sha,
        receipt_sha=receipt_sha,
        receipt=receipt,
        current_candidate_heads=current_candidate_heads,
    )


def _verify_detached_verdict_binding(
    receipt: Mapping[str, Any],
    *,
    verdict_path: Path | None,
    manifest_sha: str,
    receipt_sha: str,
    current_candidate_heads: Mapping[str, tuple[str, str]],
    source_roots: Sequence[Path],
) -> list[str]:
    if verdict_path is not None:
        return _verify_independent_verdict_artifact(
            verdict_path,
            manifest_sha=manifest_sha,
            receipt_sha=receipt_sha,
            receipt=receipt,
            current_candidate_heads=current_candidate_heads,
            source_roots=source_roots,
        )
    errors: list[str] = []
    if _has_pending_value(receipt.get("independent_verdict")) or receipt.get("independent_verdict") != "GREEN":
        errors.append(f"independent_verdict must be 'GREEN', got {receipt.get('independent_verdict')!r}")
    if receipt.get("eligible_for_final_snapshot") is not True:
        errors.append("receipt eligible_for_final_snapshot must be True without bound independent_verdict.json")
    return errors


def _verify_detached_identities(
    manifest: Mapping[str, Any],
    receipt: Mapping[str, Any],
    *,
    expected_mode: str,
    current_candidate_heads: Mapping[str, tuple[str, str]],
    verdict_path: Path | None,
    manifest_sha: str,
    receipt_sha: str,
    source_roots: Sequence[Path],
) -> list[str]:
    errors = _verify_detached_mode_and_finalization(manifest, receipt, expected_mode)
    for req_field in ("run_id", "desk_commit_sha", "desk_tree_sha", "vault_commit_sha", "vault_tree_sha"):
        if _has_pending_value(receipt.get(req_field)):
            errors.append(f"pending or missing required receipt slot: {req_field}")
    errors.extend(_verify_detached_top_level_shas(receipt, current_candidate_heads))
    errors.extend(_verify_final_release_log_present(manifest, expected_mode))
    errors.extend(
        _verify_detached_verdict_binding(
            receipt,
            verdict_path=verdict_path,
            manifest_sha=manifest_sha,
            receipt_sha=receipt_sha,
            current_candidate_heads=current_candidate_heads,
            source_roots=source_roots,
        )
    )
    errors.extend(_verify_detached_boolean_gates(manifest, receipt))
    return errors


def _check_detached_file_locations(
    manifest_path: Path,
    receipt_path: Path,
    source_roots: Sequence[Path],
) -> tuple[bool, list[str]]:
    errors: list[str] = []
    for label, path in (("manifest", manifest_path), ("receipt", receipt_path)):
        if not path.is_file():
            return False, [f"missing detached {label} file"]
        if any(_is_inside_dir(path, src) for src in source_roots):
            errors.append(f"detached {label} resides inside participating source repository tree")
    return True, errors


def _verify_detached_manifest_revisions(
    manifest: Mapping[str, Any],
    current_candidate_heads: Mapping[str, tuple[str, str]],
) -> list[str]:
    errors: list[str] = []
    m_repos = manifest.get("repositories") or {}
    if set(current_candidate_heads.keys()) != EXPECTED_RECOVERY_15_NAMES:
        errors.append("current_candidate_heads must supply exact 15 recovery members")
    for name in sorted(EXPECTED_RECOVERY_15_NAMES):
        cur_c, cur_t = current_candidate_heads.get(name, ("", ""))
        rec_r = m_repos.get(name) or {}
        if rec_r.get("commit_sha") != cur_c or rec_r.get("tree_sha") != cur_t:
            errors.append(f"stale revision/tree for {name}: manifest != current candidate")
    return errors


def _bundle_entry_matches(br: Mapping[str, Any], cur_c: str, cur_t: str) -> bool:
    return (
        isinstance(br, Mapping)
        and br.get("ok") is True
        and _is_zero_int(br.get("fsck_rc"))
        and br.get("verified_commit_sha") == cur_c
        and br.get("verified_tree_sha") == cur_t
    )


def _verify_detached_bundle_proof(
    receipt: Mapping[str, Any],
    current_candidate_heads: Mapping[str, tuple[str, str]],
) -> list[str]:
    bundle = receipt.get("bundle_restore_proof") or {}
    b_res = bundle.get("results") or {}
    if bundle.get("ok") is not True or set(b_res.keys()) != EXPECTED_RECOVERY_15_NAMES:
        return ["incomplete or failed 15-member bundle restoration proof"]
    return [
        f"bundle restore verification failed for {name}"
        for name in sorted(EXPECTED_RECOVERY_15_NAMES)
        if not _bundle_entry_matches(b_res[name], *current_candidate_heads.get(name, ("", "")))
    ]


def _remote_entry_matches(rr: Mapping[str, Any], cur_c: str) -> bool:
    return isinstance(rr, Mapping) and rr.get("ok") is True and rr.get("remote_sha") == cur_c


def _verify_detached_remote_proof(
    receipt: Mapping[str, Any],
    current_candidate_heads: Mapping[str, tuple[str, str]],
) -> list[str]:
    remote = receipt.get("remote_head_proof") or {}
    r_res = remote.get("results") or {}
    if remote.get("ok") is not True or set(r_res.keys()) != EXPECTED_RECOVERY_15_NAMES:
        return ["incomplete or failed 15-member read-only remote head proof"]
    return [
        f"remote head proof mismatch for {name}"
        for name in sorted(EXPECTED_RECOVERY_15_NAMES)
        if not _remote_entry_matches(r_res[name], current_candidate_heads.get(name, ("", ""))[0])
    ]


def verify_detached_release_evidence(
    manifest_path: Path,
    receipt_path: Path,
    *,
    current_candidate_heads: Mapping[str, tuple[str, str]],
    source_roots: Sequence[Path],
    expected_mode: str = "final",
    verdict_path: Path | None = None,
) -> tuple[bool, list[str]]:
    """Verify detached manifest + receipt binding, 15/15 recovery, remote proof, and zero stale/pending state."""
    files_present, errors = _check_detached_file_locations(manifest_path, receipt_path, source_roots)
    if not files_present:
        return False, errors
    try:
        manifest = _strict_json_loads(manifest_path.read_text(encoding="utf-8"), label=manifest_path.name)
        receipt = _strict_json_loads(receipt_path.read_text(encoding="utf-8"), label=receipt_path.name)
    except (OSError, ValueError) as exc:
        return False, [f"malformed detached JSON: {type(exc).__name__}: {exc}"]

    if not isinstance(manifest, dict) or not isinstance(receipt, dict):
        return False, ["malformed detached JSON: manifest and receipt must be JSON objects"]
    m_sha, _ = _sha256_file(manifest_path)
    r_sha, _ = _sha256_file(receipt_path)
    if receipt.get("manifest_sha256") != m_sha:
        errors.append("receipt manifest_sha256 mismatch (manifest altered after receipt binding)")
    errors.extend(
        _verify_detached_identities(
            manifest,
            receipt,
            expected_mode=expected_mode,
            current_candidate_heads=current_candidate_heads,
            verdict_path=verdict_path,
            manifest_sha=m_sha,
            receipt_sha=r_sha,
            source_roots=source_roots,
        )
    )
    errors.extend(_verify_detached_stages(receipt))
    errors.extend(_verify_detached_manifest_revisions(manifest, current_candidate_heads))
    errors.extend(_verify_detached_bundle_proof(receipt, current_candidate_heads))
    errors.extend(_verify_detached_remote_proof(receipt, current_candidate_heads))
    return len(errors) == 0, errors


def _query_remote_peeled_tag(src: Path, tag_name: str) -> str | None:
    rc_r, out_r, _ = _run_readonly_git(
        src, ["ls-remote", "--tags", "origin", f"refs/tags/{tag_name}", f"refs/tags/{tag_name}^{{}}"]
    )
    if rc_r != 0 or not out_r.strip():
        return None
    by_ref = {parts[1]: parts[0] for ln in out_r.splitlines() if len(parts := ln.split()) >= 2}
    return by_ref.get(f"refs/tags/{tag_name}^{{}}") or by_ref.get(f"refs/tags/{tag_name}")


def _verify_single_tag_member(
    name: str,
    src: Path,
    tag_name: str,
    exp_sha: str,
    check_remote_publication: bool,
) -> tuple[dict[str, Any], str | None]:
    rc_l, out_l, _ = _run_readonly_git(src, ["rev-parse", f"refs/tags/{tag_name}^{{commit}}"])
    local_peeled = out_l.strip() if (rc_l == 0 and _SHA40_RE.match(out_l.strip())) else None
    local_ok = local_peeled == exp_sha
    remote_peeled = _query_remote_peeled_tag(src, tag_name) if check_remote_publication else None
    remote_ok = (remote_peeled == exp_sha) if check_remote_publication else True
    ok_m = local_ok and remote_ok
    rec_line = None
    if not ok_m:
        rec_line = (
            f"{name}: expected={exp_sha[:12]}, local_peeled={str(local_peeled)[:12]}, "
            f"remote_peeled={str(remote_peeled)[:12]}"
        )
    return {
        "ok": ok_m,
        "expected_commit_sha": exp_sha,
        "local_peeled_sha": local_peeled,
        "local_ok": local_ok,
        "remote_peeled_sha": remote_peeled,
        "remote_ok": remote_ok,
    }, rec_line


def _tag_verify_input_error(
    tag_name: str,
    recovery_paths: Mapping[str, Path],
    approved_commits: Mapping[str, str],
) -> str | None:
    if not tag_name or not tag_name.strip():
        return "blank tag name"
    if (set(recovery_paths.keys()), set(approved_commits.keys())) != (
        EXPECTED_RECOVERY_15_NAMES,
        EXPECTED_RECOVERY_15_NAMES,
    ):
        return "tag verification requires exact 15 recovery members"
    return None


def verify_coordinated_snapshot_tag(
    tag_name: str,
    recovery_paths: Mapping[str, Path],
    approved_commits: Mapping[str, str],
    *,
    check_remote_publication: bool = True,
) -> dict[str, Any]:
    """Read-only verification of peeled local and remote tag targets across all 15 approved members."""
    in_err = _tag_verify_input_error(tag_name, recovery_paths, approved_commits)
    if in_err is not None:
        return {"ok": False, "tag_name": tag_name, "step8_unlocked": False, "errors": [in_err], "members": {}}
    members: dict[str, dict[str, Any]] = {}
    reconciliation: list[str] = []
    for name in sorted(EXPECTED_RECOVERY_15_NAMES):
        entry, rec_line = _verify_single_tag_member(
            name, recovery_paths[name], tag_name, approved_commits[name], check_remote_publication
        )
        members[name] = entry
        if rec_line is not None:
            reconciliation.append(rec_line)
    all_ok = not reconciliation
    note = (
        "All 15 peeled targets verified; separate explicit owner authorization is still required to enter Step 8."
        if all_ok
        else "BLOCKED: partial, stale, or unpublished tag targets; do not auto-retag or retry blindly."
    )
    return {
        "ok": all_ok,
        "tag_name": tag_name,
        "members_verified": len(members),
        "members_matched": sum(1 for m in members.values() if m["ok"]),
        "step8_unlocked": False,
        "note": note,
        "members": members,
        "reconciliation_list": reconciliation,
    }


def format_owner_15_target_handoff(
    tag_name: str,
    approved_commits: Mapping[str, Mapping[str, Any]],
) -> str:
    """Format an exact owner-only 15-target handoff with separate creation, publication, and reconciliation steps."""
    lines = [
        f"# Owner-Only 15-Target Coordinated Snapshot Handoff ({tag_name})",
        "",
        "Do NOT substitute generic all-repo multi-repo-sync tag/sync commands.",
        "Excluded personal utilities (zid, zid-name, note-creator, paste-image, remove-newline) stay untagged.",
        "",
        "| # | Repository | Role | Branch | Exact Commit SHA | Exact Tree SHA |",
        "| ---: | --- | --- | --- | --- | --- |",
    ]
    for idx, name in enumerate(sorted(EXPECTED_RECOVERY_15_NAMES), start=1):
        meta = approved_commits[name]
        lines.append(
            f"| {idx} | `{name}` | `{meta['role']}` | `{meta['branch']}` | "
            f"`{meta['commit_sha']}` | `{meta['tree_sha']}` |"
        )
    lines.extend([
        "",
        "## Separate Owner Procedure",
        "1. Create annotated tags locally on each exact commit SHA above "
        "(never on mutable HEAD without verifying SHA).",
        "2. Verify local peeled targets (`git rev-parse refs/tags/<tag>^{commit}`) across all 15 repos.",
        "3. Push tags to `origin` separately only after all 15 local peeled targets match.",
        "4. Verify published remote peeled targets via read-only `git ls-remote --tags origin` across all 15 repos.",
        "5. Stop-and-Reconciliation on partial failure: halt immediately, do NOT force-retag or delete remotely "
        "without owner review, record the reconciliation table from `verify_coordinated_snapshot_tag`, and resolve "
        "each mismatched member explicitly before granting separate Step 8 authorization.",
    ])
    return "\n".join(lines) + "\n"


def _collect_imported_module_origins() -> dict[str, str]:
    origins: dict[str, str] = {}
    for mod_name in (
        "kardenwort_desk",
        "kardenwort_controller",
        "kardenwort_db",
        "kardenwort_tsv_contracts",
        "scripts.run_quality_gate",
        "scripts.snapshot_check",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and getattr(mod, "__file__", None):
            origins[mod_name] = str(Path(str(mod.__file__)).resolve())
    return origins


def _collect_config_and_baseline_digests(repo_root: Path, holdout_inv_path: Path | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for rel in (
        "scripts/quality_gate_inventory.json",
        "scripts/frozen_legacy_baseline.json",
        "scripts/entropy_dispositions.json",
        "config.ini.template",
        "anki-mapping.ini",
    ):
        p = repo_root / rel
        if p.is_file():
            sha, size = _sha256_file(p)
            out[rel] = {"sha256": sha, "bytes": size}
    if holdout_inv_path is not None and holdout_inv_path.is_file():
        sha, size = _sha256_file(holdout_inv_path)
        out["private_holdout_inventory"] = {"sha256": sha, "bytes": size}
    return out


def _list_prior_attempts(output_dir: Path) -> list[str]:
    if not output_dir.parent.is_dir():
        return []
    return sorted(p.name for p in output_dir.parent.iterdir() if p.is_dir() and p.name != output_dir.name)


def _stage_record_passed(st_name: str, st_res: Mapping[str, Any]) -> bool:
    if not st_res.get("ok"):
        return False
    if st_name in _FULL_SCOPE_CERTIFYING_STAGES:
        return st_res.get("measured_scope") == "full" and st_res.get("certifying") is True
    return True


def _run_orchestrated_stages(
    stages: Sequence[str],
    stage_runner: Callable[[str, Path], dict[str, Any]],
    log_dir: Path,
) -> tuple[list[dict[str, Any]], bool]:
    records: list[dict[str, Any]] = []
    for st_name in stages:
        st_res = stage_runner(st_name, log_dir)
        records.append(st_res)
        if not _stage_record_passed(st_name, st_res):
            return records, False
    return records, True


def _recovery_members_ready(registry: Mapping[str, Path], repos: Mapping[str, Any]) -> bool:
    if not EXPECTED_RECOVERY_15_NAMES.issubset(registry.keys()):
        return False
    return all(bool(repos.get(n, {}).get("commit_sha")) for n in EXPECTED_RECOVERY_15_NAMES)


def _run_recovery_proofs(
    registry: Mapping[str, Path],
    cand: Mapping[str, Any],
    output_dir: Path,
    *,
    run_bundle_drill: bool,
    run_remote_proof: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    default_skip = {"ok": False, "skipped": True, "results": {}, "errors": ["not executed"]}
    repos = cand["repositories"]
    if not _recovery_members_ready(registry, repos):
        return dict(default_skip), dict(default_skip)
    rec_paths: dict[str, Path] = {}
    exp_ct: dict[str, tuple[str, str]] = {}
    exp_br: dict[str, str] = {}
    exp_bh: dict[str, tuple[str, str]] = {}
    for name in EXPECTED_RECOVERY_15_NAMES:
        rec = repos[name]
        rec_paths[name] = registry[name]
        exp_ct[name] = (rec["commit_sha"], rec["tree_sha"])
        exp_br[name] = rec["branch"]
        exp_bh[name] = (rec["branch"], rec["commit_sha"])
    bundle_proof = (
        run_disconnected_bundle_restore_drill(rec_paths, exp_ct, scratch_root=output_dir, expected_branches=exp_br)
        if run_bundle_drill
        else dict(default_skip)
    )
    remote_proof = run_readonly_remote_head_proof(rec_paths, exp_bh) if run_remote_proof else dict(default_skip)
    return bundle_proof, remote_proof


def _detect_post_run_candidate_drift(before_cand: Mapping[str, Any], after_cand: Mapping[str, Any]) -> list[str]:
    drift: list[str] = []
    for name in sorted(EXPECTED_RECOVERY_15_NAMES):
        b_rec = before_cand["repositories"].get(name) or {}
        a_rec = after_cand["repositories"].get(name) or {}
        if b_rec.get("commit_sha") != a_rec.get("commit_sha") or b_rec.get("tree_sha") != a_rec.get("tree_sha"):
            drift.append(f"{name}: commit/tree drifted during snapshot-check execution")
    return drift


def _collect_final_mode_policy_errors(
    mode: str,
    *,
    run_bundle_drill: bool,
    run_remote_proof: bool,
    has_release_log: bool,
    complete_ladder: bool,
    allow_dirty_vault_log_only: bool = False,
) -> list[str]:
    if mode != "final":
        return []
    checks = (
        (not run_bundle_drill, "final mode forbids skipping 15-member offline bundle restore drill"),
        (not run_remote_proof, "final mode forbids skipping 15-member read-only remote head proof"),
        (not has_release_log, "final mode requires a readable --release-log for predecessor reconciliation"),
        (not complete_ladder, "final mode requires the complete REQUIRED_CERTIFYING_STAGES ladder"),
        (bool(allow_dirty_vault_log_only), "final mode forbids allow_dirty_vault_log_only=True"),
    )
    return [msg for failed, msg in checks if failed]


def _read_release_log_input(
    release_log_path: Path | None,
    release_log_text: str | None,
) -> tuple[str | None, str | None]:
    if release_log_path is None:
        return release_log_text, None
    try:
        if not release_log_path.is_file():
            return None, f"release log file not found: {release_log_path.name}"
        return release_log_path.read_text(encoding="utf-8"), None
    except OSError as exc:
        return None, f"unreadable release log file {release_log_path.name}: {exc}"


def _collect_proof_errors(
    mode: str,
    run_bundle_drill: bool,
    bundle_proof: Mapping[str, Any],
    run_remote_proof: bool,
    remote_proof: Mapping[str, Any],
) -> list[str]:
    errors: list[str] = []
    for requested, proof, fallback in (
        (run_bundle_drill, bundle_proof, "bundle drill failed"),
        (run_remote_proof, remote_proof, "remote proof failed"),
    ):
        if (requested or mode == "final") and not proof.get("ok"):
            errors.extend(proof.get("errors") or [fallback])
    return errors


def _collect_orchestration_blocking_errors(
    *,
    mode: str,
    interp_ok: bool,
    interp_err: str | None,
    retry_unexplained: bool,
    final_policy_errors: Sequence[str],
    release_log_errors: Sequence[str],
    cand: Mapping[str, Any],
    after_cand: Mapping[str, Any],
    after_drift_errors: Sequence[str],
    all_stages_ok: bool,
    complete_ladder: bool,
    run_bundle_drill: bool,
    bundle_proof: Mapping[str, Any],
    run_remote_proof: bool,
    remote_proof: Mapping[str, Any],
) -> list[str]:
    flag_checks = (
        (not interp_ok and bool(interp_err), str(interp_err or "")),
        (retry_unexplained, "unexplained retry: prior attempt exists without --retry-reason"),
        (not all_stages_ok, "one or more orchestrated stages failed"),
        (not complete_ladder, "incomplete certifying stage ladder"),
    )
    errors = list(final_policy_errors)
    errors.extend(release_log_errors)
    errors.extend(msg for failed, msg in flag_checks if failed)
    errors.extend(cand["errors"])
    existing = set(errors)
    errors.extend(f"post-run: {err}" for err in after_cand["errors"] if err not in existing)
    errors.extend(after_drift_errors)
    errors.extend(_collect_proof_errors(mode, run_bundle_drill, bundle_proof, run_remote_proof, remote_proof))
    return errors


def _build_snapshot_receipt_payload(
    *,
    run_id: str,
    mode: str,
    started_at: str,
    duration_s: float,
    manifest_path: Path,
    manifest_sha: str,
    manifest_bytes: int,
    cand: Mapping[str, Any],
    actual_py: Path,
    expected_python: Path | None,
    interp_ok: bool,
    prior_attempts: Sequence[str],
    retry_reason: str | None,
    retry_unexplained: bool,
    complete_ladder: bool,
    after_unchanged: bool,
    stage_records: Sequence[Mapping[str, Any]],
    bundle_proof: Mapping[str, Any],
    remote_proof: Mapping[str, Any],
    blocking_errors: Sequence[str],
) -> dict[str, Any]:
    desk_rec = cand["repositories"].get("kardenwort-desk") or {}
    vault_rec = cand["repositories"].get("vault") or {}
    return {
        "schema_version": 1,
        "run_id": run_id,
        "mode": mode,
        "provisional": mode != "final",
        "finalized": True,
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "duration_s": round(max(0.0, duration_s), 4),
        "manifest_file": manifest_path.name,
        "manifest_sha256": manifest_sha,
        "manifest_bytes": manifest_bytes,
        "desk_commit_sha": desk_rec.get("commit_sha"),
        "desk_tree_sha": desk_rec.get("tree_sha"),
        "vault_commit_sha": vault_rec.get("commit_sha"),
        "vault_tree_sha": vault_rec.get("tree_sha"),
        "runtime": {
            "python_executable": str(actual_py),
            "expected_python": str(expected_python.resolve()) if expected_python else None,
            "python_version": platform.python_version(),
            "imported_module_origins": _collect_imported_module_origins(),
        },
        "interpreter_matches": interp_ok,
        "retry_accounting": {
            "attempt_index": len(prior_attempts) + 1,
            "prior_attempts": list(prior_attempts),
            "retry_reason": retry_reason,
            "retry_unexplained": retry_unexplained,
        },
        "retry_unexplained": retry_unexplained,
        "complete_ladder": complete_ladder,
        "after_candidate_unchanged": after_unchanged,
        "stages": list(stage_records),
        "bundle_restore_proof": dict(bundle_proof),
        "remote_head_proof": dict(remote_proof),
        "independent_verdict": "PENDING_FRESH_CONTEXT_REVIEW",
        "eligible_for_final_snapshot": False,
        "blocking_errors": list(blocking_errors),
        "ok": len(blocking_errors) == 0,
    }


def _write_handoff_if_clean(output_dir: Path, blocking_errors: Sequence[str], cand: Mapping[str, Any]) -> None:
    if not blocking_errors and cand["ok"]:
        handoff_text = format_owner_15_target_handoff("<OWNER_SNAPSHOT_TAG>", cand["repositories"])
        (output_dir / "owner_15_target_handoff.md").write_text(handoff_text, encoding="utf-8", newline="\n")


def _build_snapshot_manifest_payload(
    *,
    run_id: str,
    mode: str,
    started_at: str,
    cand: Mapping[str, Any],
    after_cand: Mapping[str, Any],
    repo_root: Path,
    holdout_inventory_path: Path | None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "run_id": run_id,
        "mode": mode,
        "provisional": mode != "final",
        "finalized": True,
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "candidate": cand,
        "after_candidate_ok": after_cand["ok"],
        "repositories": cand["repositories"],
        "config_and_baselines": _collect_config_and_baseline_digests(repo_root, holdout_inventory_path),
    }


def _pre_stage_proofs_failed(
    cand: Mapping[str, Any],
    bundle_proof: Mapping[str, Any],
    remote_proof: Mapping[str, Any],
    *,
    run_bundle_drill: bool,
    run_remote_proof: bool,
) -> bool:
    if not cand["ok"]:
        return True
    if run_bundle_drill and not bundle_proof["ok"]:
        return True
    return bool(run_remote_proof and not remote_proof["ok"])


def _execute_orchestration_body(
    *,
    registry: Mapping[str, Path],
    output_dir: Path,
    stages: Sequence[str],
    stage_runner: Callable[[str, Path], dict[str, Any]],
    release_log_path: Path | None,
    release_log_text: str | None,
    allow_dirty_vault_log_only: bool,
    run_bundle_drill: bool,
    run_remote_proof: bool,
    final_policy_errors: Sequence[str],
    before_log_text: str | None,
    before_log_err: str | None,
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    list[str],
    list[str],
    list[dict[str, Any]],
    bool,
    dict[str, Any],
    dict[str, Any],
]:
    default_skip = {"ok": False, "skipped": True, "results": {}, "errors": ["not executed"]}
    if final_policy_errors:
        empty_cand: dict[str, Any] = {"ok": False, "repositories": {}, "errors": []}
        rel_errs = list(filter(None, (before_log_err,)))
        return empty_cand, dict(empty_cand), [], rel_errs, [], False, dict(default_skip), dict(default_skip)
    cand = verify_candidate_repositories(
        registry,
        recovery_members=list(EXPECTED_RECOVERY_15_NAMES),
        release_log_text=before_log_text,
        allow_dirty_vault_log_only=allow_dirty_vault_log_only,
    )
    bundle_proof, remote_proof = _run_recovery_proofs(
        registry, cand, output_dir, run_bundle_drill=run_bundle_drill, run_remote_proof=run_remote_proof
    )
    if _pre_stage_proofs_failed(
        cand, bundle_proof, remote_proof, run_bundle_drill=run_bundle_drill, run_remote_proof=run_remote_proof
    ):
        rel_errs = list(filter(None, (before_log_err,)))
        return cand, dict(cand), [], rel_errs, [], False, bundle_proof, remote_proof
    stage_records, all_stages_ok = _run_orchestrated_stages(stages, stage_runner, output_dir / "stage_logs")
    after_log_text, after_log_err = _read_release_log_input(release_log_path, release_log_text)
    after_cand = verify_candidate_repositories(
        registry,
        recovery_members=list(EXPECTED_RECOVERY_15_NAMES),
        release_log_text=after_log_text,
        allow_dirty_vault_log_only=allow_dirty_vault_log_only,
    )
    after_drift_errors = _detect_post_run_candidate_drift(cand, after_cand)
    rel_errs = list(filter(None, (before_log_err, after_log_err)))
    return cand, after_cand, after_drift_errors, rel_errs, stage_records, all_stages_ok, bundle_proof, remote_proof


def run_snapshot_check_orchestration(
    *,
    repo_root: Path,
    mode: str,
    output_dir: Path,
    registry: Mapping[str, Path],
    stage_runner: Callable[[str, Path], dict[str, Any]],
    stages: Sequence[str] = REQUIRED_CERTIFYING_STAGES,
    expected_python: Path | None = None,
    release_log_text: str | None = None,
    release_log_path: Path | None = None,
    retry_reason: str | None = None,
    allow_dirty_vault_log_only: bool = False,
    run_bundle_drill: bool = True,
    run_remote_proof: bool = True,
    holdout_inventory_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Orchestrate read-only snapshot-check into a fresh append-only external attempt directory."""
    if mode not in ("rehearsal", "final"):
        raise ValueError(f"invalid snapshot-check mode: {mode!r}")
    t0 = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    run_id = f"snap-{mode}-{uuid.uuid4().hex[:12]}"

    ok_dir, dir_err = validate_external_attempt_dir(output_dir, list(registry.values()))
    if not ok_dir:
        return 1, {"ok": False, "error": dir_err, "finalized": False, "mode": mode}

    prior_attempts = _list_prior_attempts(output_dir)
    retry_unexplained = bool(prior_attempts) and not (retry_reason or "").strip()
    actual_py = Path(sys.executable).resolve()
    interp_ok, interp_err = validate_interpreter_identity(actual_py, expected_python)

    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / "snapshot_manifest.json"
    receipt_path = output_dir / "snapshot_receipt.json"
    _atomic_write_json(receipt_path, {"schema_version": 1, "run_id": run_id, "mode": mode, "finalized": False})

    complete_ladder = tuple(stages) == REQUIRED_CERTIFYING_STAGES
    before_log_text, before_log_err = _read_release_log_input(release_log_path, release_log_text)
    final_policy_errors = _collect_final_mode_policy_errors(
        mode,
        run_bundle_drill=run_bundle_drill,
        run_remote_proof=run_remote_proof,
        has_release_log=before_log_text is not None,
        complete_ladder=complete_ladder,
        allow_dirty_vault_log_only=allow_dirty_vault_log_only,
    )
    (
        cand,
        after_cand,
        after_drift_errors,
        release_log_errors,
        stage_records,
        all_stages_ok,
        bundle_proof,
        remote_proof,
    ) = _execute_orchestration_body(
        registry=registry,
        output_dir=output_dir,
        stages=stages,
        stage_runner=stage_runner,
        release_log_path=release_log_path,
        release_log_text=release_log_text,
        allow_dirty_vault_log_only=allow_dirty_vault_log_only,
        run_bundle_drill=run_bundle_drill,
        run_remote_proof=run_remote_proof,
        final_policy_errors=final_policy_errors,
        before_log_text=before_log_text,
        before_log_err=before_log_err,
    )

    manifest_payload = _build_snapshot_manifest_payload(
        run_id=run_id,
        mode=mode,
        started_at=started_at,
        cand=cand,
        after_cand=after_cand,
        repo_root=repo_root,
        holdout_inventory_path=holdout_inventory_path,
    )
    _atomic_write_json(manifest_path, manifest_payload)
    manifest_sha, manifest_bytes = _sha256_file(manifest_path)

    blocking_errors = _collect_orchestration_blocking_errors(
        mode=mode,
        interp_ok=interp_ok,
        interp_err=interp_err,
        retry_unexplained=retry_unexplained,
        final_policy_errors=final_policy_errors,
        release_log_errors=release_log_errors,
        cand=cand,
        after_cand=after_cand,
        after_drift_errors=after_drift_errors,
        all_stages_ok=all_stages_ok,
        complete_ladder=complete_ladder,
        run_bundle_drill=run_bundle_drill,
        bundle_proof=bundle_proof,
        run_remote_proof=run_remote_proof,
        remote_proof=remote_proof,
    )
    receipt_payload = _build_snapshot_receipt_payload(
        run_id=run_id,
        mode=mode,
        started_at=started_at,
        duration_s=time.monotonic() - t0,
        manifest_path=manifest_path,
        manifest_sha=manifest_sha,
        manifest_bytes=manifest_bytes,
        cand=cand,
        actual_py=actual_py,
        expected_python=expected_python,
        interp_ok=interp_ok,
        prior_attempts=prior_attempts,
        retry_reason=retry_reason,
        retry_unexplained=retry_unexplained,
        complete_ladder=complete_ladder,
        after_unchanged=all((bool(after_cand["ok"]), not after_drift_errors, not release_log_errors)),
        stage_records=stage_records,
        bundle_proof=bundle_proof,
        remote_proof=remote_proof,
        blocking_errors=blocking_errors,
    )
    _atomic_write_json(receipt_path, receipt_payload)
    _write_handoff_if_clean(output_dir, blocking_errors, cand)
    return int(bool(blocking_errors)), receipt_payload
