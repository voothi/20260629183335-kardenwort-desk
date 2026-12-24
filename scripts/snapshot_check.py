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
    "E3",
    "E4",
    "E5",
    "canonical",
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


def _run_readonly_git(repo_path: Path, args: Sequence[str], *, timeout: int = 120) -> tuple[int, str, str]:
    """Execute strictly read-only git inspection commands; mutating subcommands are rejected fail-fast."""
    allowed_subcommands = frozenset({
        "status",
        "rev-parse",
        "ls-files",
        "ls-remote",
        "merge-base",
        "bundle",
        "clone",
        "fsck",
        "diff",
        "log",
        "remote",
        "show",
    })
    if not args or args[0] not in allowed_subcommands:
        raise ValueError(f"Refused non-read-only git subcommand: {args!r}")
    if args[0] == "bundle" and (len(args) < 2 or args[1] not in ("create", "verify")):
        raise ValueError(f"Refused unsupported git bundle action: {args!r}")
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


def load_sync_registry_readonly(registry_path: Path) -> dict[str, Path]:
    """Parse REPOS mapping from multi-repo-sync.py via AST (never imports or executes it) or JSON."""
    if not registry_path.is_file():
        raise ValueError(f"sync registry file not found: {registry_path}")
    raw = registry_path.read_text(encoding="utf-8")
    if registry_path.suffix.lower() == ".json":
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("JSON sync registry must be an object mapping repo names to paths")
        return {str(k): Path(str(v)) for k, v in parsed.items()}
    tree = ast.parse(raw, filename=str(registry_path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "REPOS":
                    val = ast.literal_eval(node.value)
                    if not isinstance(val, dict):
                        raise ValueError("REPOS assignment in sync registry is not a dict")
                    return {str(k): Path(str(v)) for k, v in val.items()}
    raise ValueError(f"REPOS dictionary not found in {registry_path}")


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


def parse_latest_release_log_entry(log_text: str) -> dict[str, Any] | None:
    """Parse the final Release section from multi-repo-sync.md into structured repo rows."""
    lines = log_text.splitlines()
    last_idx: int | None = None
    last_id = ""
    last_ts = ""
    for idx, line in enumerate(lines):
        m = _RELEASE_HEADER_RE.match(line.strip())
        if m:
            last_idx = idx
            last_id = m.group(1)
            last_ts = m.group(2)
    if last_idx is None:
        return None
    repos: dict[str, dict[str, str]] = {}
    in_fence = False
    for line in lines[last_idx + 1:]:
        s = line.strip()
        if s.startswith("```"):
            if in_fence:
                break
            in_fence = True
            continue
        if not in_fence or not s or s.startswith("REPOSITORY"):
            continue
        parts = s.split()
        if len(parts) >= 4:
            repos[parts[0]] = {"status": parts[1], "branch": parts[2], "commit_prefix": parts[3]}
    return {"release_id": last_id, "timestamp": last_ts, "repos": repos}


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


def _inspect_single_repo_readonly(
    name: str,
    repo_path: Path,
    *,
    expected_branch: str | None = None,
    allow_dirty_vault_log_only: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    entry = CATALOG_BY_NAME[name]
    issues: list[str] = []
    record: dict[str, Any] = {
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
    if not repo_path.is_dir():
        return record, [f"{name}: missing repository path"]
    if not (repo_path / ".git").exists():
        return record, [f"{name}: unreadable git status (missing .git at repository root)"]
    rc_top, out_top, err_top = _run_readonly_git(repo_path, ["rev-parse", "--show-toplevel"])
    if rc_top != 0 or os.path.normcase(str(Path(out_top.strip()).resolve())) != os.path.normcase(
        str(repo_path.resolve())
    ):
        return record, [f"{name}: unreadable git status ({err_top.strip() or 'toplevel mismatch'})"]
    rc_st, out_st, err_st = _run_readonly_git(repo_path, ["status", "--porcelain=v1"])
    if rc_st != 0:
        return record, [f"{name}: unreadable git status ({err_st.strip() or f'rc={rc_st}'})"]
    record["status_readable"] = True
    dirty = [ln for ln in out_st.splitlines() if ln.strip()]
    record["dirty_files"] = dirty
    if dirty:
        vault_log_only = (
            allow_dirty_vault_log_only
            and name == "vault"
            and all(d.endswith("multi-repo-sync.md") for d in dirty)
        )
        if not vault_log_only:
            issues.append(f"{name}: dirty working tree ({len(dirty)} entry/entries)")

    rc_h, out_h, err_h = _run_readonly_git(repo_path, ["rev-parse", "HEAD"])
    rc_t, out_t, err_t = _run_readonly_git(repo_path, ["rev-parse", "HEAD^{tree}"])
    rc_b, out_b, err_b = _run_readonly_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
    if rc_h != 0 or rc_t != 0 or rc_b != 0:
        return record, [*issues, f"{name}: failed rev-parse ({err_h or err_t or err_b})"]
    record["commit_sha"] = out_h.strip()
    record["tree_sha"] = out_t.strip()
    record["branch"] = out_b.strip()
    if record["branch"] == "HEAD":
        issues.append(f"{name}: detached HEAD not allowed for coordinated candidate")
    if expected_branch is not None and record["branch"] != expected_branch:
        issues.append(f"{name}: wrong branch (observed={record['branch']!r}, expected={expected_branch!r})")
    return record, issues


def _project_import_paths(name: str, repo_path: Path) -> tuple[list[str], list[str]]:
    """Return projected relative destination paths and any symlink/submodule/privacy violations."""
    entry = CATALOG_BY_NAME[name]
    assert entry.destination is not None
    rc, out, err = _run_readonly_git(repo_path, ["ls-files", "-s"])
    if rc != 0:
        return [], [f"{name}: git ls-files -s failed ({err.strip()})"]
    projected: list[str] = []
    violations: list[str] = []
    for line in out.splitlines():
        if "\t" not in line:
            continue
        meta, rel = line.split("\t", 1)
        rel_posix = rel.strip().strip('"').replace("\\", "/")
        mode = meta.split()[0]
        if mode in ("120000", "160000"):
            violations.append(f"{name}: tracked symlink/submodule forbidden ({rel_posix})")
            continue
        if name == "kardenwort-desk" and rel_posix.startswith(".codex/skills/"):
            continue
        if name == "autohotkey":
            allowed = (
                rel_posix.startswith("kardenwort-window/")
                or rel_posix in _AHK_ALLOWED_LIB
                or rel_posix.startswith("assets/numbers/")
            )
            if not allowed:
                continue
        parts_low = [p.lower() for p in rel_posix.split("/")]
        if any(p in _FORBIDDEN_PUBLIC_PATH_PARTS for p in parts_low) or parts_low[-1] in _FORBIDDEN_PUBLIC_FILENAMES:
            violations.append(f"{name}: forbidden private/brain path in projected import ({rel_posix})")
            continue
        projected.append(f"{entry.destination}{rel_posix}")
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
        obs = observed_records.get(name)
        logged = log_repos.get(name)
        if not obs or not logged:
            errors.append(f"release log missing recovery member {name}")
            continue
        obs_sha = str(obs.get("commit_sha") or "")
        pref = str(logged.get("commit_prefix") or "")
        if not _SHA_PREFIX_RE.match(pref):
            errors.append(f"release log invalid commit prefix for {name}: {pref!r}")
            continue
        if obs_sha.startswith(pref):
            continue
        if name == "vault" and vault_repo_path is not None and vault_repo_path.is_dir():
            rc_anc, _, _ = _run_readonly_git(
                vault_repo_path, ["merge-base", "--is-ancestor", f"{pref}^{{commit}}", "HEAD"]
            )
            if rc_anc == 0:
                continue
        errors.append(f"history-log predecessor drift for {name}: log={pref} vs HEAD={obs_sha[:9]}")
    return errors


def verify_candidate_repositories(
    registry: Mapping[str, Path],
    *,
    recovery_members: Sequence[str] | None = None,
    expected_branches: Mapping[str, str] | None = None,
    release_log_text: str | None = None,
    allow_dirty_vault_log_only: bool = False,
) -> dict[str, Any]:
    """Run strictly read-only verification across the 20-name registry, 15 recovery set, and 13 import plans."""
    errors = _reconcile_registry_membership(registry)
    if recovery_members is not None:
        rec_set = set(recovery_members)
        leaked_excluded = sorted(rec_set & EXCLUDED_5_UTILITY_NAMES)
        if leaked_excluded:
            errors.append(f"excluded personal utility leaked into recovery set: {leaked_excluded}")
        if rec_set != EXPECTED_RECOVERY_15_NAMES:
            errors.append(
                f"recovery member set mismatch (missing={sorted(EXPECTED_RECOVERY_15_NAMES - rec_set)}, "
                f"extra={sorted(rec_set - EXPECTED_RECOVERY_15_NAMES)})"
            )

    records: dict[str, dict[str, Any]] = {}
    projected_by_repo: dict[str, list[str]] = {}
    exp_br = expected_branches or {}
    for name in sorted(EXPECTED_REGISTRY_20_NAMES & set(registry.keys())):
        rec, repo_errs = _inspect_single_repo_readonly(
            name,
            registry[name],
            expected_branch=exp_br.get(name),
            allow_dirty_vault_log_only=allow_dirty_vault_log_only,
        )
        records[name] = rec
        if CATALOG_BY_NAME[name].in_recovery_15:
            errors.extend(repo_errs)
        if CATALOG_BY_NAME[name].in_import_13 and rec["exists"] and rec["status_readable"]:
            proj, p_errs = _project_import_paths(name, registry[name])
            rec["tracked_count"] = len(proj)
            projected_by_repo[name] = proj
            errors.extend(p_errs)

    errors.extend(check_projected_destination_collisions(projected_by_repo))
    parsed_log = None
    if release_log_text is not None:
        parsed_log = parse_latest_release_log_entry(release_log_text)
        errors.extend(
            check_release_log_predecessor(parsed_log, records, vault_repo_path=registry.get("vault"))
        )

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
            try:
                os.chmod(fp, stat.S_IWRITE)
            except OSError:
                pass
            os.unlink(fp)
        for dname in dirnames:
            dp = os.path.join(dirpath, dname)
            try:
                os.chmod(dp, stat.S_IWRITE)
            except OSError:
                pass
            os.rmdir(dp)
    try:
        os.chmod(root_str, stat.S_IWRITE)
    except OSError:
        pass
    os.rmdir(root_str)


def run_disconnected_bundle_restore_drill(
    recovery_paths: Mapping[str, Path],
    expected_commits: Mapping[str, tuple[str, str]],
) -> dict[str, Any]:
    """Create temporary offline git bundles, clone with core.longpaths=true, fsck --full, and compare commit/tree."""
    results: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    if set(recovery_paths.keys()) != EXPECTED_RECOVERY_15_NAMES:
        return {
            "ok": False,
            "repos_tested": len(recovery_paths),
            "results": {},
            "errors": ["bundle drill requires exact 15 recovery members"],
        }
    tmp_dir = Path(tempfile.mkdtemp(prefix="kw-bd-"))
    try:
        for name in sorted(EXPECTED_RECOVERY_15_NAMES):
            src = recovery_paths[name]
            exp_commit, exp_tree = expected_commits[name]
            bundle_file = tmp_dir / f"{name}.bundle"
            clone_dir = tmp_dir / f"clone-{name}"
            try:
                rc_b, _, err_b = _run_readonly_git(src, ["bundle", "create", str(bundle_file), "--all"], timeout=300)
                if rc_b != 0 or not bundle_file.is_file():
                    errors.append(f"{name}: bundle create failed ({err_b.strip()})")
                    results[name] = {"ok": False, "stage": "bundle_create"}
                    continue
                b_sha, b_bytes = _sha256_file(bundle_file)
                rc_c, _, err_c = _run_readonly_git(
                    tmp_dir, ["clone", "-c", "core.longpaths=true", str(bundle_file), str(clone_dir)], timeout=300
                )
                if rc_c != 0:
                    errors.append(f"{name}: offline bundle clone failed ({err_c.strip()})")
                    results[name] = {"ok": False, "stage": "clone", "bundle_sha256": b_sha, "bundle_bytes": b_bytes}
                    continue
                rc_f, _, err_f = _run_readonly_git(clone_dir, ["fsck", "--full"], timeout=300)
                rc_ch, out_ch, _ = _run_readonly_git(clone_dir, ["rev-parse", "HEAD"])
                rc_ct, out_ct, _ = _run_readonly_git(clone_dir, ["rev-parse", "HEAD^{tree}"])
                obs_c = out_ch.strip()
                obs_t = out_ct.strip()
                ok_repo = rc_f == 0 and rc_ch == 0 and rc_ct == 0 and obs_c == exp_commit and obs_t == exp_tree
                if not ok_repo:
                    errors.append(
                        f"{name}: bundle restore mismatch (fsck={rc_f}, commit_match={obs_c == exp_commit}, "
                        f"tree_match={obs_t == exp_tree})"
                    )
                results[name] = {
                    "ok": ok_repo,
                    "bundle_sha256": b_sha,
                    "bundle_bytes": b_bytes,
                    "fsck_rc": rc_f,
                    "verified_commit_sha": obs_c,
                    "verified_tree_sha": obs_t,
                    "commit_sha_match": obs_c == exp_commit,
                    "tree_sha_match": obs_t == exp_tree,
                }
            finally:
                _rmtree_longpath_safe(clone_dir)
                if bundle_file.exists():
                    bundle_file.unlink()
    finally:
        _rmtree_longpath_safe(tmp_dir)
    return {"ok": len(errors) == 0, "repos_tested": len(results), "results": results, "errors": errors}


def run_readonly_remote_head_proof(
    recovery_paths: Mapping[str, Path],
    expected_heads: Mapping[str, tuple[str, str]],
) -> dict[str, Any]:
    """Verify remote origin branch heads via read-only git ls-remote across all 15 recovery members."""
    results: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    if set(recovery_paths.keys()) != EXPECTED_RECOVERY_15_NAMES:
        return {"ok": False, "repos_tested": len(recovery_paths), "results": {}, "errors": ["requires 15 members"]}
    for name in sorted(EXPECTED_RECOVERY_15_NAMES):
        src = recovery_paths[name]
        branch, exp_sha = expected_heads[name]
        ref = f"refs/heads/{branch}"
        rc, out, err = _run_readonly_git(src, ["ls-remote", "origin", ref], timeout=60)
        remote_sha = out.split()[0] if (rc == 0 and out.strip()) else None
        matched = rc == 0 and remote_sha == exp_sha
        if not matched:
            errors.append(f"{name}: remote head mismatch for {ref} (remote={remote_sha!r}, expected={exp_sha!r})")
        results[name] = {
            "ok": matched,
            "ref": ref,
            "remote_sha": remote_sha,
            "expected_sha": exp_sha,
            "rc": rc,
            "error": err.strip() if rc != 0 else None,
        }
    return {"ok": len(errors) == 0, "repos_tested": len(results), "results": results, "errors": errors}


def _has_pending_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _PENDING_SENTINELS
    return False


_FULL_SCOPE_CERTIFYING_STAGES: frozenset[str] = frozenset({"canonical", "combined", "clone", "E7"})


def _verify_detached_stages(receipt: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    stages = receipt.get("stages")
    if not isinstance(stages, list) or not stages:
        return ["missing or empty stages list in detached receipt"]
    seen: list[str] = []
    for st in stages:
        if not isinstance(st, dict) or not isinstance(st.get("name"), str):
            errors.append("malformed stage record in detached receipt")
            continue
        name = st["name"]
        seen.append(name)
        if st.get("ok") is not True:
            errors.append(f"stage {name!r} did not pass in detached receipt")
        p_rc = st.get("parent_exit")
        c_rc = st.get("child_exit")
        if type(p_rc) is not int or p_rc != 0 or type(c_rc) is not int or c_rc != 0:
            errors.append(f"stage {name!r} recorded non-zero or non-int exit code")
        if type(st.get("protected_deltas")) is not int or st.get("protected_deltas") != 0:
            errors.append(f"stage {name!r} recorded non-zero or missing protected_deltas")
        if name in _FULL_SCOPE_CERTIFYING_STAGES:
            if st.get("measured_scope") != "full" or st.get("certifying") is not True:
                errors.append(f"full-scope stage {name!r} must record measured_scope='full' and certifying=True")
    if len(seen) != len(set(seen)) or set(seen) != set(REQUIRED_CERTIFYING_STAGES):
        errors.append("stages list does not match exact REQUIRED_CERTIFYING_STAGES set")
    return errors


def _verify_detached_identities(
    manifest: Mapping[str, Any],
    receipt: Mapping[str, Any],
    *,
    expected_mode: str,
) -> list[str]:
    errors: list[str] = []
    if receipt.get("finalized") is not True or manifest.get("finalized") is not True:
        errors.append("interrupted or unfinalized detached release evidence")
    if receipt.get("mode") != expected_mode or manifest.get("mode") != expected_mode:
        errors.append(
            f"evidence mode mismatch (receipt={receipt.get('mode')!r}, "
            f"manifest={manifest.get('mode')!r}, expected={expected_mode!r})"
        )
    if expected_mode == "final" and (
        receipt.get("provisional") is not False or manifest.get("provisional") is not False
    ):
        errors.append("provisional evidence cannot satisfy final certification")
    if manifest.get("run_id") != receipt.get("run_id"):
        errors.append("manifest run_id mismatches receipt run_id")
    for req_field in ("run_id", "independent_verdict", "desk_commit_sha", "vault_commit_sha"):
        if _has_pending_value(receipt.get(req_field)):
            errors.append(f"pending or missing required receipt slot: {req_field}")
    if receipt.get("independent_verdict") != "GREEN":
        errors.append(f"independent_verdict must be 'GREEN', got {receipt.get('independent_verdict')!r}")
    if receipt.get("ok") is not True:
        errors.append("detached receipt recorded ok != True")
    if receipt.get("blocking_errors"):
        errors.append("detached receipt contains non-empty blocking_errors")
    if receipt.get("complete_ladder") is not True:
        errors.append("detached receipt did not execute complete certifying ladder")
    if receipt.get("after_candidate_unchanged") is not True:
        errors.append("post-run candidate verification failed or missing")
    cand = manifest.get("candidate") or {}
    if cand.get("ok") is not True or cand.get("errors"):
        errors.append("manifest candidate verification failed or dirty")
    if receipt.get("retry_unexplained") is True:
        errors.append("unexplained retry recorded in receipt")
    if receipt.get("interpreter_matches") is not True:
        errors.append("interpreter verification failed or missing")
    return errors


def verify_detached_release_evidence(
    manifest_path: Path,
    receipt_path: Path,
    *,
    current_candidate_heads: Mapping[str, tuple[str, str]],
    source_roots: Sequence[Path],
    expected_mode: str = "final",
) -> tuple[bool, list[str]]:
    """Verify detached manifest + receipt binding, 15/15 recovery, remote proof, and zero stale/pending state."""
    errors: list[str] = []
    for label, path in (("manifest", manifest_path), ("receipt", receipt_path)):
        if not path.is_file():
            return False, [f"missing detached {label} file"]
        for src in source_roots:
            if _is_inside_dir(path, src):
                errors.append(f"detached {label} resides inside participating source repository tree")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, [f"malformed detached JSON: {type(exc).__name__}"]

    m_sha, _ = _sha256_file(manifest_path)
    if receipt.get("manifest_sha256") != m_sha:
        errors.append("receipt manifest_sha256 mismatch (manifest altered after receipt binding)")
    errors.extend(_verify_detached_identities(manifest, receipt, expected_mode=expected_mode))
    errors.extend(_verify_detached_stages(receipt))

    m_repos = manifest.get("repositories") or {}
    if set(current_candidate_heads.keys()) != EXPECTED_RECOVERY_15_NAMES:
        errors.append("current_candidate_heads must supply exact 15 recovery members")
    for name in sorted(EXPECTED_RECOVERY_15_NAMES):
        cur_c, cur_t = current_candidate_heads.get(name, ("", ""))
        rec_r = m_repos.get(name) or {}
        if rec_r.get("commit_sha") != cur_c or rec_r.get("tree_sha") != cur_t:
            errors.append(f"stale revision/tree for {name}: manifest != current candidate")

    bundle = receipt.get("bundle_restore_proof") or {}
    b_res = bundle.get("results") or {}
    if bundle.get("ok") is not True or set(b_res.keys()) != EXPECTED_RECOVERY_15_NAMES:
        errors.append("incomplete or failed 15-member bundle restoration proof")
    else:
        for name in sorted(EXPECTED_RECOVERY_15_NAMES):
            cur_c, cur_t = current_candidate_heads.get(name, ("", ""))
            br = b_res[name]
            if (
                br.get("ok") is not True
                or br.get("fsck_rc") != 0
                or br.get("verified_commit_sha") != cur_c
                or br.get("verified_tree_sha") != cur_t
            ):
                errors.append(f"bundle restore verification failed for {name}")

    remote = receipt.get("remote_head_proof") or {}
    r_res = remote.get("results") or {}
    if remote.get("ok") is not True or set(r_res.keys()) != EXPECTED_RECOVERY_15_NAMES:
        errors.append("incomplete or failed 15-member read-only remote head proof")
    else:
        for name in sorted(EXPECTED_RECOVERY_15_NAMES):
            cur_c, _ = current_candidate_heads.get(name, ("", ""))
            rr = r_res[name]
            if rr.get("ok") is not True or rr.get("remote_sha") != cur_c:
                errors.append(f"remote head proof mismatch for {name}")

    return len(errors) == 0, errors


def verify_coordinated_snapshot_tag(
    tag_name: str,
    recovery_paths: Mapping[str, Path],
    approved_commits: Mapping[str, str],
    *,
    check_remote_publication: bool = True,
) -> dict[str, Any]:
    """Read-only verification of peeled local and remote tag targets across all 15 approved members."""
    if not tag_name or not tag_name.strip():
        return {"ok": False, "tag_name": tag_name, "step8_unlocked": False, "errors": ["blank tag name"], "members": {}}
    if (
        set(recovery_paths.keys()) != EXPECTED_RECOVERY_15_NAMES
        or set(approved_commits.keys()) != EXPECTED_RECOVERY_15_NAMES
    ):
        return {
            "ok": False,
            "tag_name": tag_name,
            "step8_unlocked": False,
            "errors": ["tag verification requires exact 15 recovery members"],
            "members": {},
        }
    members: dict[str, dict[str, Any]] = {}
    reconciliation: list[str] = []
    for name in sorted(EXPECTED_RECOVERY_15_NAMES):
        src = recovery_paths[name]
        exp_sha = approved_commits[name]
        rc_l, out_l, _ = _run_readonly_git(src, ["rev-parse", f"refs/tags/{tag_name}^{{commit}}"])
        local_peeled = out_l.strip() if (rc_l == 0 and _SHA40_RE.match(out_l.strip())) else None
        local_ok = local_peeled == exp_sha
        remote_peeled: str | None = None
        remote_ok = True
        if check_remote_publication:
            rc_r, out_r, _ = _run_readonly_git(
                src, ["ls-remote", "--tags", "origin", f"refs/tags/{tag_name}", f"refs/tags/{tag_name}^{{}}"]
            )
            if rc_r == 0 and out_r.strip():
                by_ref = {
                    parts[1]: parts[0]
                    for ln in out_r.splitlines()
                    if len(parts := ln.split()) >= 2
                }
                remote_peeled = by_ref.get(f"refs/tags/{tag_name}^{{}}") or by_ref.get(f"refs/tags/{tag_name}")
            remote_ok = remote_peeled == exp_sha
        ok_m = local_ok and remote_ok
        if not ok_m:
            reconciliation.append(
                f"{name}: expected={exp_sha[:12]}, local_peeled={str(local_peeled)[:12]}, "
                f"remote_peeled={str(remote_peeled)[:12]}"
            )
        members[name] = {
            "ok": ok_m,
            "expected_commit_sha": exp_sha,
            "local_peeled_sha": local_peeled,
            "local_ok": local_ok,
            "remote_peeled_sha": remote_peeled,
            "remote_ok": remote_ok,
        }
    all_ok = len(reconciliation) == 0
    return {
        "ok": all_ok,
        "tag_name": tag_name,
        "members_verified": len(members),
        "members_matched": sum(1 for m in members.values() if m["ok"]),
        "step8_unlocked": False,
        "note": (
            "All 15 peeled targets verified; separate explicit owner authorization is still required to enter Step 8."
            if all_ok
            else "BLOCKED: partial, stale, or unpublished tag targets; do not auto-retag or retry blindly."
        ),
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

    prior_attempts = (
        sorted(p.name for p in output_dir.parent.iterdir() if p.is_dir() and p.name != output_dir.name)
        if output_dir.parent.is_dir()
        else []
    )
    retry_unexplained = bool(prior_attempts) and not (retry_reason and retry_reason.strip())

    actual_py = Path(sys.executable).resolve()
    interp_ok, interp_err = validate_interpreter_identity(actual_py, expected_python)

    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / "snapshot_manifest.json"
    receipt_path = output_dir / "snapshot_receipt.json"

    # Write initial unfinalized marker so interrupted runs are explicitly detectable
    _atomic_write_json(receipt_path, {"schema_version": 1, "run_id": run_id, "mode": mode, "finalized": False})

    cand = verify_candidate_repositories(
        registry,
        recovery_members=list(EXPECTED_RECOVERY_15_NAMES),
        release_log_text=release_log_text,
        allow_dirty_vault_log_only=allow_dirty_vault_log_only,
    )
    stage_records: list[dict[str, Any]] = []
    all_stages_ok = True
    for st_name in stages:
        st_res = stage_runner(st_name, output_dir / "stage_logs")
        stage_records.append(st_res)
        if not st_res.get("ok"):
            all_stages_ok = False
        elif st_name in _FULL_SCOPE_CERTIFYING_STAGES and (
            st_res.get("measured_scope") != "full" or st_res.get("certifying") is not True
        ):
            all_stages_ok = False

    bundle_proof: dict[str, Any] = {"ok": False, "skipped": True, "results": {}, "errors": ["not executed"]}
    remote_proof: dict[str, Any] = {"ok": False, "skipped": True, "results": {}, "errors": ["not executed"]}
    rec_paths = {n: registry[n] for n in EXPECTED_RECOVERY_15_NAMES if n in registry}
    if len(rec_paths) == len(EXPECTED_RECOVERY_15_NAMES) and all(
        cand["repositories"].get(n, {}).get("commit_sha") for n in EXPECTED_RECOVERY_15_NAMES
    ):
        exp_ct = {
            n: (cand["repositories"][n]["commit_sha"], cand["repositories"][n]["tree_sha"])
            for n in EXPECTED_RECOVERY_15_NAMES
        }
        exp_bh = {
            n: (cand["repositories"][n]["branch"], cand["repositories"][n]["commit_sha"])
            for n in EXPECTED_RECOVERY_15_NAMES
        }
        if run_bundle_drill:
            bundle_proof = run_disconnected_bundle_restore_drill(rec_paths, exp_ct)
        if run_remote_proof:
            remote_proof = run_readonly_remote_head_proof(rec_paths, exp_bh)

    after_cand = verify_candidate_repositories(
        registry,
        recovery_members=list(EXPECTED_RECOVERY_15_NAMES),
        release_log_text=release_log_text,
        allow_dirty_vault_log_only=allow_dirty_vault_log_only,
    )
    after_drift_errors: list[str] = []
    for name in sorted(EXPECTED_RECOVERY_15_NAMES):
        b_rec = cand["repositories"].get(name) or {}
        a_rec = after_cand["repositories"].get(name) or {}
        if (
            b_rec.get("commit_sha") != a_rec.get("commit_sha")
            or b_rec.get("tree_sha") != a_rec.get("tree_sha")
        ):
            after_drift_errors.append(f"{name}: commit/tree drifted during snapshot-check execution")
    after_unchanged = after_cand["ok"] and not after_drift_errors

    complete_ladder = tuple(stages) == REQUIRED_CERTIFYING_STAGES
    manifest_payload: dict[str, Any] = {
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
    _atomic_write_json(manifest_path, manifest_payload)
    manifest_sha, manifest_bytes = _sha256_file(manifest_path)

    blocking_errors: list[str] = []
    if not interp_ok and interp_err:
        blocking_errors.append(interp_err)
    if retry_unexplained:
        blocking_errors.append("unexplained retry: prior attempt exists without --retry-reason")
    blocking_errors.extend(cand["errors"])
    for err in after_cand["errors"]:
        if err not in blocking_errors:
            blocking_errors.append(f"post-run: {err}")
    blocking_errors.extend(after_drift_errors)
    if not all_stages_ok:
        blocking_errors.append("one or more orchestrated stages failed")
    if not complete_ladder:
        blocking_errors.append("incomplete certifying stage ladder")
    if run_bundle_drill and not bundle_proof.get("ok"):
        blocking_errors.extend(bundle_proof.get("errors") or ["bundle drill failed"])
    if run_remote_proof and not remote_proof.get("ok"):
        blocking_errors.extend(remote_proof.get("errors") or ["remote proof failed"])

    desk_rec = cand["repositories"].get("kardenwort-desk") or {}
    vault_rec = cand["repositories"].get("vault") or {}
    receipt_payload: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "mode": mode,
        "provisional": mode != "final",
        "finalized": True,
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "duration_s": round(max(0.0, time.monotonic() - t0), 4),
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
            "prior_attempts": prior_attempts,
            "retry_reason": retry_reason,
            "retry_unexplained": retry_unexplained,
        },
        "retry_unexplained": retry_unexplained,
        "complete_ladder": complete_ladder,
        "after_candidate_unchanged": after_unchanged,
        "stages": stage_records,
        "bundle_restore_proof": bundle_proof,
        "remote_head_proof": remote_proof,
        "independent_verdict": "PENDING_FRESH_CONTEXT_REVIEW",
        "eligible_for_final_snapshot": False,
        "blocking_errors": blocking_errors,
        "ok": len(blocking_errors) == 0,
    }
    _atomic_write_json(receipt_path, receipt_payload)
    if cand["ok"]:
        handoff_text = format_owner_15_target_handoff("<OWNER_SNAPSHOT_TAG>", cand["repositories"])
        (output_dir / "owner_15_target_handoff.md").write_text(handoff_text, encoding="utf-8", newline="\n")
    return (0 if len(blocking_errors) == 0 else 1), receipt_payload
