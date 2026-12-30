"""Idempotent local workspace bootstrap for Kardenwort monorepo and git worktrees."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any, Mapping, Sequence


REQUIRED_EXCLUDE_ENTRIES: tuple[str, ...] = (
    "AGENTS.md",
    "openspec/",
    ".venvs/",
    ".agent/",
    ".codex/",
)
EXCLUDE_BLOCK_HEADER = "# kardenwort workspace bootstrap (untracked local bridges)"

CANONICAL_VENV_VERSIONS: Mapping[str, str] = {
    "desk-313": "3.13",
    "argos-312": "3.12",
    "spacy-39": "3.9",
    "core-312": "3.12",
}
CORE_NLP_VENV_NAMES = frozenset({"spacy-39", "core-312"})
FORBIDDEN_VENV_MARKERS: tuple[str, ...] = (
    "deep-translator",
    "deep_translator",
    "20241122093311",
    "20260209094544",
)
FORBIDDEN_SITE_PATH_MARKERS: tuple[str, ...] = (
    "kardenwort",
    "deep-translator",
    "deep_translator",
    "20241223170748",
    "20241122093311",
    "20260209094544",
    "20260629183335",
    "20261220134408",
)
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class BootstrapError(RuntimeError):
    """Fail-fast error raised on invalid workspace, vault, link, or venv state."""


@dataclass(frozen=True)
class GitCheckoutInfo:
    """Resolved Git working-tree and common-dir metadata."""

    workspace_root: Path
    git_dir: Path
    git_common_dir: Path
    primary_root: Path
    is_worktree: bool


def _run_git(cwd: Path, args: Sequence[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise BootstrapError(f"git {' '.join(args)} failed in {cwd}: {detail}")
    return proc.stdout.strip()


def _resolve_git_path(workspace: Path, raw_path: str) -> Path:
    candidate = Path(raw_path)
    return (candidate if candidate.is_absolute() else workspace / candidate).resolve()


def inspect_git_checkout(
    workspace_arg: Path | None,
    primary_override: Path | None = None,
) -> GitCheckoutInfo:
    """Inspect active Git checkout and detect whether it is a linked git worktree."""
    probe_dir = (workspace_arg or Path.cwd()).resolve()
    if not probe_dir.is_dir():
        raise BootstrapError(f"Workspace directory does not exist: {probe_dir}")
    toplevel = Path(_run_git(probe_dir, ("rev-parse", "--show-toplevel"))).resolve()
    git_dir = _resolve_git_path(toplevel, _run_git(toplevel, ("rev-parse", "--git-dir")))
    git_common_dir = _resolve_git_path(toplevel, _run_git(toplevel, ("rev-parse", "--git-common-dir")))
    is_worktree = git_dir != git_common_dir
    detected_primary = git_common_dir.parent.resolve() if is_worktree else toplevel
    primary_root = primary_override.resolve() if primary_override is not None else detected_primary
    return GitCheckoutInfo(
        workspace_root=toplevel,
        git_dir=git_dir,
        git_common_dir=git_common_dir,
        primary_root=primary_root,
        is_worktree=is_worktree,
    )


def _vault_from_wiki_env(env_map: Mapping[str, str]) -> Path | None:
    env_wiki = env_map.get("KARDENWORT_WIKI_ROOT", "").strip()
    if not env_wiki:
        return None
    wiki_path = Path(env_wiki).resolve()
    if wiki_path.name.lower() == "wiki" and wiki_path.parent.is_dir():
        return wiki_path.parent
    return None


def resolve_vault_root(
    vault_arg: str | None,
    workspace_root: Path,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve private AI Brain project root without hardcoding machine paths."""
    if vault_arg and vault_arg.strip():
        return Path(vault_arg.strip()).resolve()
    env_map = os.environ if env is None else env
    env_vault = env_map.get("KARDENWORT_VAULT_ROOT", "").strip()
    if env_vault:
        return Path(env_vault).resolve()
    from_wiki = _vault_from_wiki_env(env_map)
    if from_wiki is not None:
        return from_wiki
    sibling_vault = Path(f"{workspace_root.parent}.vault") / "kardenwort-desk"
    if sibling_vault.is_dir():
        return sibling_vault.resolve()
    raise BootstrapError(
        "Cannot locate private vault project root. Pass --vault-root <path> or set KARDENWORT_VAULT_ROOT."
    )


def validate_vault_targets(vault_root: Path) -> tuple[Path, Path]:
    """Validate that vault openspec/ directory and AGENTS.md pointer exist."""
    openspec_src = vault_root / "openspec"
    agents_src = vault_root / "AGENTS.md"
    if not openspec_src.is_dir():
        raise BootstrapError(f"Vault openspec/ directory missing: {openspec_src}")
    if not agents_src.is_file():
        raise BootstrapError(f"Vault AGENTS.md file missing: {agents_src}")
    return openspec_src.resolve(), agents_src.resolve()


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)


def _create_dir_junction(link_path: Path, target_dir: Path) -> None:
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
            raise BootstrapError(f"Failed creating NTFS junction {link_path} -> {target_dir}: {detail}")
        return
    os.symlink(target_dir, link_path, target_is_directory=True)


def ensure_dir_junction(link_path: Path, target_dir: Path, *, dry_run: bool) -> str:
    """Ensure link_path is a directory junction/symlink pointing to target_dir."""
    resolved_target = target_dir.resolve()
    if not resolved_target.is_dir():
        raise BootstrapError(f"Junction target directory does not exist: {resolved_target}")
    if link_path.exists() or _is_reparse_or_symlink(link_path):
        if _is_reparse_or_symlink(link_path) and link_path.resolve() == resolved_target:
            return "unchanged"
        raise BootstrapError(
            f"Refusing to overwrite existing path {link_path}: expected junction to {resolved_target}."
        )
    if dry_run:
        return "planned"
    link_path.parent.mkdir(parents=True, exist_ok=True)
    _create_dir_junction(link_path, resolved_target)
    return "created"


def _same_file_target(link_path: Path, target_file: Path) -> bool:
    try:
        if _is_reparse_or_symlink(link_path) and link_path.resolve() == target_file.resolve():
            return True
        return os.path.samefile(link_path, target_file)
    except OSError:
        return False


def _create_file_link(link_path: Path, target_file: Path) -> str:
    try:
        os.symlink(target_file, link_path)
        return "created_symlink"
    except OSError as sym_exc:
        try:
            os.link(target_file, link_path)
            return "created_hardlink"
        except OSError as hard_exc:
            raise BootstrapError(
                f"Cannot link {link_path} -> {target_file} via symlink ({sym_exc}) or hardlink ({hard_exc}). "
                "Enable Windows Developer Mode for symlinks or keep workspace and vault on the same NTFS volume."
            ) from hard_exc


def ensure_file_bridge(link_path: Path, target_file: Path, *, dry_run: bool) -> str:
    """Ensure link_path bridges target_file via symlink or same-volume hardlink (never copies)."""
    resolved_target = target_file.resolve()
    if not resolved_target.is_file():
        raise BootstrapError(f"Bridge target file does not exist: {resolved_target}")
    if link_path.exists() or _is_reparse_or_symlink(link_path):
        if _same_file_target(link_path, resolved_target):
            return "unchanged"
        raise BootstrapError(
            f"Refusing to overwrite existing file {link_path}: does not link to {resolved_target}."
        )
    if dry_run:
        return "planned"
    return _create_file_link(link_path, resolved_target)


def _format_updated_exclude(
    existing_text: str,
    existing_lines: set[str],
    missing: Sequence[str],
) -> str:
    prefix = "" if (not existing_text or existing_text.endswith("\n")) else "\n"
    block_lines: list[str] = []
    if EXCLUDE_BLOCK_HEADER not in existing_lines:
        block_lines.append(EXCLUDE_BLOCK_HEADER)
    block_lines.extend(missing)
    return existing_text + prefix + "\n".join(block_lines) + "\n"


def _read_existing_exclude_lines(exclude_path: Path) -> tuple[str, set[str]]:
    if not exclude_path.is_file():
        return "", set()
    text = exclude_path.read_text(encoding="utf-8")
    return text, {line.strip() for line in text.splitlines() if line.strip()}


def ensure_git_info_exclude(git_common_dir: Path, *, dry_run: bool) -> tuple[Path, list[str]]:
    """Idempotently add required untracked bridge patterns to <git_common_dir>/info/exclude."""
    exclude_path = git_common_dir / "info" / "exclude"
    existing_text, existing_lines = _read_existing_exclude_lines(exclude_path)
    missing = [entry for entry in REQUIRED_EXCLUDE_ENTRIES if entry not in existing_lines]
    if not missing or dry_run:
        return exclude_path, missing
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    updated = _format_updated_exclude(existing_text, existing_lines, missing)
    exclude_path.write_text(updated, encoding="utf-8", newline="\n")
    return exclude_path, missing


def _find_python_executable(venv_dir: Path) -> Path:
    for rel in (Path("Scripts") / "python.exe", Path("bin") / "python"):
        candidate = venv_dir / rel
        if candidate.is_file():
            return candidate
    raise BootstrapError(f"Virtualenv is missing Python executable: {venv_dir}")


def _probe_python_major_minor(py_exe: Path) -> str:
    proc = subprocess.run(
        [str(py_exe), "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise BootstrapError(f"Failed querying Python version from {py_exe}: {detail}")
    return proc.stdout.strip()


def _site_packages_dir(venv_dir: Path) -> Path:
    win_sp = venv_dir / "Lib" / "site-packages"
    if win_sp.is_dir():
        return win_sp
    for candidate in sorted((venv_dir / "lib").glob("python*/site-packages")):
        if candidate.is_dir():
            return candidate
    raise BootstrapError(f"Virtualenv is missing site-packages directory: {venv_dir}")


def _scan_pth_or_egg_link(path: Path) -> list[str]:
    hits: list[str] = []
    text = path.read_text(encoding="utf-8", errors="replace")
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        low = line.lower()
        if path.suffix.lower() == ".egg-link" or any(m in low for m in FORBIDDEN_SITE_PATH_MARKERS):
            hits.append(f"{path.name}:{lineno} -> {line[:120]}")
    return hits


def _has_forbidden_url_marker(url: str, *, has_archive_info: bool) -> bool:
    low = url.lower()
    if any(m in low for m in FORBIDDEN_SITE_PATH_MARKERS):
        return True
    return low.startswith("file://") and not has_archive_info


def _direct_url_violation(data: Mapping[str, Any], label: str) -> list[str]:
    url = str(data.get("url") or "").strip()
    dir_info = data.get("dir_info")
    editable = isinstance(dir_info, dict) and bool(dir_info.get("editable"))
    has_archive_info = isinstance(data.get("archive_info"), dict)
    if editable or isinstance(dir_info, dict) or _has_forbidden_url_marker(url, has_archive_info=has_archive_info):
        return [f"{label}: editable={editable}, url={url[:120]}"]
    return []


def _scan_direct_url(path: Path) -> list[str]:
    label = f"{path.parent.name}/{path.name}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{label}: unreadable JSON ({exc})"]
    if not isinstance(data, dict):
        return [f"{label}: expected JSON object"]
    return _direct_url_violation(data, label)


def _scan_site_packages_violations(sp_dir: Path) -> list[str]:
    violations: list[str] = []
    for pth in sorted(sp_dir.glob("*.pth")) + sorted(sp_dir.glob("*.egg-link")):
        violations.extend(_scan_pth_or_egg_link(pth))
    for direct in sorted(sp_dir.glob("*.dist-info/direct_url.json")):
        violations.extend(_scan_direct_url(direct))
    return violations


def audit_single_venv(name: str, venv_dir: Path) -> dict[str, Any]:
    """Validate that a single venv is third-party-only and matches expected Python version."""
    if name not in CANONICAL_VENV_VERSIONS:
        raise BootstrapError(
            f"Unexpected virtualenv {name!r} in {venv_dir.parent}. "
            f"Allowed names: {sorted(CANONICAL_VENV_VERSIONS)}."
        )
    resolved_low = str(venv_dir.resolve()).lower()
    if any(marker in resolved_low for marker in FORBIDDEN_VENV_MARKERS):
        raise BootstrapError(
            f"Forbidden legacy deep-translator virtualenv detected for {name!r}: {venv_dir.resolve()}."
        )
    py_exe = _find_python_executable(venv_dir)
    actual_ver = _probe_python_major_minor(py_exe)
    expected_ver = CANONICAL_VENV_VERSIONS[name]
    if actual_ver != expected_ver:
        raise BootstrapError(
            f"Virtualenv {name!r} has Python {actual_ver}, expected {expected_ver} ({py_exe})."
        )
    violations = _scan_site_packages_violations(_site_packages_dir(venv_dir))
    if violations:
        raise BootstrapError(
            f"Virtualenv {name!r} MUST contain third-party packages only (no editable/workspace installs): "
            f"{violations[:10]}"
        )
    return {"name": name, "python": str(py_exe), "version": actual_ver, "third_party_only": True}


def parse_local_venv_mappings(raw_items: Sequence[str]) -> list[tuple[str, Path]]:
    """Parse --link-local-venv NAME=PATH CLI options."""
    mappings: list[tuple[str, Path]] = []
    for raw in raw_items:
        if "=" not in raw:
            raise BootstrapError(f"Invalid --link-local-venv value {raw!r}; expected NAME=PATH.")
        name, raw_path = raw.split("=", 1)
        clean_name = name.strip()
        clean_path = raw_path.strip()
        if clean_name not in CANONICAL_VENV_VERSIONS:
            raise BootstrapError(
                f"Unknown virtualenv name {clean_name!r}; allowed: {sorted(CANONICAL_VENV_VERSIONS)}."
            )
        if not clean_path:
            raise BootstrapError(f"Empty source path for --link-local-venv {clean_name!r}.")
        mappings.append((clean_name, Path(clean_path).resolve()))
    return mappings


def wire_primary_local_venvs(
    venvs_dir: Path,
    mappings: Sequence[tuple[str, Path]],
    *,
    dry_run: bool,
) -> dict[str, str]:
    """Audit and wire requested local third-party venvs into primary .venvs/<name> via junctions."""
    actions: dict[str, str] = {}
    for name, src_dir in mappings:
        audit_single_venv(name, src_dir)
        if not dry_run:
            venvs_dir.mkdir(parents=True, exist_ok=True)
        actions[name] = ensure_dir_junction(venvs_dir / name, src_dir, dry_run=dry_run)
    return actions


def _assert_required_venvs(
    audited: Mapping[str, Any],
    venvs_dir: Path,
    *,
    allow_partial: bool,
) -> None:
    if "desk-313" not in audited:
        raise BootstrapError(f"Required runtime 'desk-313' missing under {venvs_dir}.")
    if allow_partial:
        return
    if "argos-312" not in audited:
        raise BootstrapError(f"Required runtime 'argos-312' missing under {venvs_dir}.")
    if not (CORE_NLP_VENV_NAMES & set(audited)):
        raise BootstrapError(
            f"At least one Core NLP runtime ({sorted(CORE_NLP_VENV_NAMES)}) is required under {venvs_dir}."
        )


def validate_venvs_root(
    venvs_dir: Path,
    *,
    allow_partial: bool = False,
) -> dict[str, dict[str, Any]]:
    """Validate every runtime under .venvs/ and enforce required multi-Python coverage."""
    if not venvs_dir.is_dir():
        raise BootstrapError(
            f"Local .venvs/ directory not found at {venvs_dir}. "
            "Populate third-party-only runtimes (or pass --link-local-venv NAME=PATH)."
        )
    entries = sorted(p for p in venvs_dir.iterdir() if p.is_dir() or _is_reparse_or_symlink(p))
    audited = {entry.name: audit_single_venv(entry.name, entry) for entry in entries}
    _assert_required_venvs(audited, venvs_dir, allow_partial=allow_partial)
    return audited


def verify_worktree_import_isolation(workspace_root: Path, desk_python: Path) -> str:
    """Prove shared .venvs/ desk Python imports workspace modules strictly from active worktree."""
    desk_dir = workspace_root / "apps" / "desk"
    probe_module = desk_dir / "kardenwort_workspace_paths.py"
    if not probe_module.is_file():
        return "skipped_pre_monorepo"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(desk_dir)
    proc = subprocess.run(
        [
            str(desk_python),
            "-B",
            "-I",
            "-c",
            (
                "import os, sys, pathlib; "
                "sys.path.insert(0, os.environ['PYTHONPATH']); "
                "import kardenwort_workspace_paths as m; "
                "print(pathlib.Path(m.__file__).resolve())"
            ),
        ],
        cwd=workspace_root,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise BootstrapError(f"Import-isolation probe failed: {detail}")
    imported_path = Path(proc.stdout.strip()).resolve()
    expected_path = probe_module.resolve()
    if imported_path != expected_path:
        raise BootstrapError(
            f"Cross-worktree import detected: imported {imported_path}, expected {expected_path}."
        )
    return str(imported_path)


def _setup_shared_venvs(
    venvs_dir: Path,
    venvs_src: Path,
    args: argparse.Namespace,
) -> tuple[str, dict[str, str], dict[str, dict[str, Any]]]:
    link_state = ensure_dir_junction(venvs_dir, venvs_src, dry_run=args.dry_run)
    inspect_dir = venvs_src if args.dry_run and not venvs_dir.exists() else venvs_dir
    audited = validate_venvs_root(inspect_dir, allow_partial=args.allow_partial_venvs)
    return link_state, {}, audited


def _setup_primary_venvs(
    venvs_dir: Path,
    local_mappings: Sequence[tuple[str, Path]],
    args: argparse.Namespace,
) -> tuple[str, dict[str, str], dict[str, dict[str, Any]]]:
    wired = wire_primary_local_venvs(venvs_dir, local_mappings, dry_run=args.dry_run)
    if args.dry_run and local_mappings and not venvs_dir.exists():
        audited = {name: audit_single_venv(name, src) for name, src in local_mappings}
        _assert_required_venvs(audited, venvs_dir, allow_partial=args.allow_partial_venvs)
        return "planned_primary_venvs", wired, audited
    if args.allow_missing_venvs and not venvs_dir.exists():
        return "missing_allowed", wired, {}
    audited = validate_venvs_root(venvs_dir, allow_partial=args.allow_partial_venvs)
    return "primary_local", wired, audited


def _setup_venvs_step(
    info: GitCheckoutInfo,
    args: argparse.Namespace,
) -> tuple[str, dict[str, str], dict[str, dict[str, Any]]]:
    venvs_dir = info.workspace_root / ".venvs"
    if args.venvs_source:
        return _setup_shared_venvs(venvs_dir, Path(args.venvs_source).resolve(), args)
    if info.is_worktree:
        return _setup_shared_venvs(venvs_dir, (info.primary_root / ".venvs").resolve(), args)
    local_mappings = parse_local_venv_mappings(args.link_local_venv or ())
    return _setup_primary_venvs(venvs_dir, local_mappings, args)


def run_bootstrap(args: argparse.Namespace) -> dict[str, Any]:
    """Execute idempotent workspace bootstrap and return structured audit summary."""
    workspace_arg = Path(args.workspace) if args.workspace else None
    primary_arg = Path(args.primary_root) if args.primary_root else None
    info = inspect_git_checkout(workspace_arg, primary_override=primary_arg)
    vault_root = resolve_vault_root(args.vault_root, info.workspace_root)
    openspec_src, agents_src = validate_vault_targets(vault_root)

    exclude_path, added_excludes = ensure_git_info_exclude(info.git_common_dir, dry_run=args.dry_run)
    openspec_state = ensure_dir_junction(info.workspace_root / "openspec", openspec_src, dry_run=args.dry_run)
    agents_state = ensure_file_bridge(info.workspace_root / "AGENTS.md", agents_src, dry_run=args.dry_run)
    venvs_state, wired_venvs, audited_venvs = _setup_venvs_step(info, args)

    isolation_result = "skipped_missing_desk_venv"
    if "desk-313" in audited_venvs and not args.dry_run:
        desk_py = Path(audited_venvs["desk-313"]["python"])
        isolation_result = verify_worktree_import_isolation(info.workspace_root, desk_py)

    return {
        "dry_run": bool(args.dry_run),
        "workspace_root": str(info.workspace_root),
        "primary_root": str(info.primary_root),
        "is_worktree": info.is_worktree,
        "vault_root": str(vault_root),
        "git_info_exclude": str(exclude_path),
        "exclude_entries_added": added_excludes,
        "links": {
            "openspec": openspec_state,
            "AGENTS.md": agents_state,
            ".venvs": venvs_state,
        },
        "wired_local_venvs": wired_venvs,
        "audited_venvs": audited_venvs,
        "import_isolation_probe": isolation_result,
    }


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Idempotently bootstrap untracked vault bridges, .git/info/exclude, and .venvs/ validation."
    )
    parser.add_argument("--workspace", default=None, help="Target checkout or git worktree directory.")
    parser.add_argument("--vault-root", default=None, help="Private AI Brain project root containing openspec/.")
    parser.add_argument("--primary-root", default=None, help="Optional primary checkout root override.")
    parser.add_argument("--venvs-source", default=None, help="Optional shared primary .venvs/ directory override.")
    parser.add_argument(
        "--link-local-venv",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="Wire a verified local third-party venv into primary .venvs/<NAME> via NTFS junction (repeatable).",
    )
    parser.add_argument(
        "--allow-partial-venvs",
        action="store_true",
        default=False,
        help="Allow validation with desk-313 only (skip requiring argos-312 and Core NLP runtimes).",
    )
    parser.add_argument(
        "--allow-missing-venvs",
        action="store_true",
        default=False,
        help="Allow primary checkout dry-runs before .venvs/ has been populated.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Inspect and report planned changes without mutating filesystem or .git/info/exclude.",
    )
    parser.add_argument("--json", action="store_true", default=False, help="Emit structured JSON output.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = run_bootstrap(args)
    except BootstrapError as exc:
        print(f"BOOTSTRAP ERROR: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        mode = "DRY-RUN" if report["dry_run"] else "APPLIED"
        print(f"[{mode}] workspace={report['workspace_root']} worktree={report['is_worktree']}")
        print(f"  git_info_exclude={report['git_info_exclude']} added={report['exclude_entries_added']}")
        print(f"  links={report['links']}")
        print(f"  audited_venvs={sorted(report['audited_venvs'])}")
        print(f"  import_isolation_probe={report['import_isolation_probe']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
