"""Deterministic mechanical clean baseline importer and SHA-256 verifier for kardenwort-purple."""
from __future__ import annotations

import argparse
import configparser
from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
from typing import Any, Mapping, Sequence
import urllib.parse


DEFAULT_SNAPSHOT_TAG = "20261230104409-snapshot-desk"
DEFAULT_DESK_REF = "HEAD"
MANIFEST_RELPATH = "provenance/baseline_import_manifest.json"
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

DESK_EXCLUDED_PATHS = frozenset({
    ".codex/skills/openspec-apply-change/SKILL.md",
    ".codex/skills/openspec-archive-change/SKILL.md",
    ".codex/skills/openspec-explore/SKILL.md",
    ".codex/skills/openspec-note/SKILL.md",
    ".codex/skills/openspec-propose/SKILL.md",
})
AHK_REQUIRED_LIB_FILES = frozenset({
    "lib/WatchFolder.ahk",
    "lib/JsonParser.ahk",
    "lib/DeskStartup.ahk",
    "lib/ClipboardUtil.ahk",
    "lib/B64Util.ahk",
})
AHK_ALLOWED_PREFIXES = ("kardenwort-window/", "assets/numbers/")

FORBIDDEN_PUBLIC_DIR_SEGMENTS = frozenset({
    ".codex",
    ".agent",
    ".claude",
    ".gemini",
    "wiki",
    "openspec",
    "roles",
    "skills",
    "acceptance",
    ".venvs",
})
FORBIDDEN_PUBLIC_FILENAMES = frozenset({
    "agents.md",
    "claude.md",
    ".gitmodules",
})
SECRET_KEY_NAMES = frozenset({
    "api_key",
    "api_token",
    "token",
    "password",
    "secret",
    "auth_key",
    "access_key",
    "private_key",
})
SECRET_KEY_SUFFIXES = (
    "_api_key",
    "_token",
    "_secret",
    "_password",
    "_auth_key",
    "_access_key",
    "_private_key",
)
ROOT_SCAFFOLD_RELPATHS = frozenset({
    ".gitattributes",
    ".gitignore",
    "packages/contracts/README.md",
    "scripts/bootstrap_workspace.py",
    "scripts/run_quality_gate.py",
    MANIFEST_RELPATH,
})

ROOT_GITIGNORE_CONTENT = """.history
.obsidian
desktop.ini
**/desktop.ini

# Python and test caches
__pycache__/
*.pyc
*.pyo
*.pyd
.pytest_cache/
.coverage
coverage.json

# Local multi-Python virtualenvs and untracked private-brain bridges
.venvs/
AGENTS.md
openspec/
.agent/
.codex/
.claude/
.gemini/
.kilocode/

# Local scratch, logs, and transient files
scratch/
tmp/
/tmp
*.tmp
*.bak
*.log
"""

CONTRACTS_README_CONTENT = """# Kardenwort Contracts Package

Workspace package reserved for shared JSON schemas and cross-component contract modules.
Desk canonical schemas remain under `apps/desk/schemas/` at baseline import and are wired in Phase 3+.
"""

ROOT_QUALITY_GATE_DELEGATOR_CONTENT = '''"""Monorepo root delegator for Kardenwort Desk echeloned quality gates."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys


MONOREPO_ROOT = Path(__file__).resolve().parents[1]
DESK_ROOT = MONOREPO_ROOT / "apps" / "desk"
DESK_GATE_SCRIPT = DESK_ROOT / "scripts" / "run_quality_gate.py"


def _discover_wiki_root(monorepo_root: Path) -> str | None:
    openspec_dir = monorepo_root / "openspec"
    if not openspec_dir.exists():
        return None
    candidate = openspec_dir.resolve().parent / "wiki"
    if candidate.is_dir() and (candidate / "index.md").is_file():
        return str(candidate)
    return None


def build_delegated_env(
    base_env: dict[str, str] | None = None,
    *,
    monorepo_root: Path = MONOREPO_ROOT,
    desk_root: Path = DESK_ROOT,
) -> dict[str, str]:
    """Ensure KARDENWORT_MONOREPO_ROOT, KARDENWORT_REPO_ROOT, and wiki discovery match active checkout."""
    env = dict(os.environ if base_env is None else base_env)
    if not env.get("KARDENWORT_MONOREPO_ROOT", "").strip():
        env["KARDENWORT_MONOREPO_ROOT"] = str(monorepo_root.resolve())
    if not env.get("KARDENWORT_REPO_ROOT", "").strip():
        env["KARDENWORT_REPO_ROOT"] = str(desk_root.resolve())
    if not env.get("KARDENWORT_WIKI_ROOT", "").strip():
        discovered = _discover_wiki_root(monorepo_root)
        if discovered:
            env["KARDENWORT_WIKI_ROOT"] = discovered
    return env


def main(argv: list[str] | None = None) -> int:
    if not DESK_GATE_SCRIPT.is_file():
        print(f"ERROR: Missing Desk quality gate script: {DESK_GATE_SCRIPT}", file=sys.stderr)
        return 1
    args = sys.argv[1:] if argv is None else list(argv)
    env = build_delegated_env()
    proc = subprocess.run([sys.executable, str(DESK_GATE_SCRIPT), *args], cwd=DESK_ROOT, env=env)
    return int(proc.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
'''


class ImportBaselineError(RuntimeError):
    """Fail-fast error raised when mechanical import or SHA-256 verification fails."""


@dataclass(frozen=True)
class SourceSpec:
    """Declarative mapping for one consolidated source repository."""

    source_id: str
    repo_dirname: str
    target_prefix: str
    filter_mode: str = "all"


CONSOLIDATION_SOURCES: tuple[SourceSpec, ...] = (
    SourceSpec("desk", "20260629183335-kardenwort-desk", "apps/desk", "desk_exclude_codex"),
    SourceSpec("ahk-host", "20240411110510-autohotkey", "apps/ahk-host", "ahk_host_subset"),
    SourceSpec("core-nlp", "20241223170748-kardenwort", "packages/core-nlp"),
    SourceSpec("deep-translator-lib", "20260209094544-deep-translator", "vendor/deep-translator/lib"),
    SourceSpec("deep-translator-server", "20241122093311-deep-translator", "vendor/deep-translator/server"),
    SourceSpec("anki-templates", "20241106211123-anki-templates", "apps/anki-templates"),
    SourceSpec("ankiconnect", "20251110002755-kardenwort-ankiconnect", "vendor/ankiconnect"),
    SourceSpec("anki-importer", "20250401192017-anki-csv-importer", "apps/anki-importer"),
    SourceSpec("intellifiller", "20251206123938-intellifiller-ai-addon-for-anki", "apps/intellifiller"),
    SourceSpec("argotranslate", "20241121100211-argotranslate", "vendor/argotranslate"),
    SourceSpec("piper-tts", "20241206010110-piper-tts", "vendor/piper-tts"),
    SourceSpec("anki-gtts-player", "20250421115831-anki-gtts-player", "apps/anki-gtts-player"),
    SourceSpec("tts-cli", "20260119103526-anki-tts-cli", "apps/tts-cli"),
)


@dataclass(frozen=True)
class ResolvedSource:
    """Validated source repository ref and commit SHAs."""

    spec: SourceSpec
    repo_dir: Path
    ref_spec: str
    resolved_sha: str
    snapshot_tag_sha: str


def _run_git_bytes(repo_dir: Path, args: Sequence[str]) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()
        raise ImportBaselineError(f"git {' '.join(args)} failed in {repo_dir}: {detail or proc.returncode}")
    return proc.stdout


def _run_git_text(repo_dir: Path, args: Sequence[str]) -> str:
    return _run_git_bytes(repo_dir, args).decode("utf-8").strip()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)


def should_include_source_path(spec: SourceSpec, rel_path: str) -> bool:
    """Apply deterministic allowlist/exclusion filter for a consolidated source repo."""
    norm = rel_path.replace("\\", "/").lstrip("/")
    if spec.filter_mode == "all":
        return True
    if spec.filter_mode == "desk_exclude_codex":
        return norm not in DESK_EXCLUDED_PATHS
    if spec.filter_mode == "ahk_host_subset":
        return norm in AHK_REQUIRED_LIB_FILES or norm.startswith(AHK_ALLOWED_PREFIXES)
    raise ImportBaselineError(f"Unknown filter_mode {spec.filter_mode!r} for {spec.source_id}")


def is_forbidden_public_path(rel_path: str) -> str | None:
    """Return violation label if rel_path breaches E0 public-code IP-boundary rules."""
    parts = [seg.lower() for seg in rel_path.replace("\\", "/").split("/") if seg]
    if not parts:
        return "empty_path"
    if parts[-1] in FORBIDDEN_PUBLIC_FILENAMES:
        return f"forbidden filename ({parts[-1]})"
    for seg in parts[:-1]:
        if seg in FORBIDDEN_PUBLIC_DIR_SEGMENTS:
            return f"forbidden directory ({seg})"
    return None


def _is_ini_secret_key(key: str, section: str) -> bool:
    low = key.strip().lower()
    if low in SECRET_KEY_NAMES:
        return True
    if section.strip().lower() == "deepl" and low == "key":
        return True
    return low.endswith(SECRET_KEY_SUFFIXES)


def _has_url_userinfo(raw_val: str | None) -> bool:
    text = (raw_val or "").strip()
    if "://" not in text or "@" not in text:
        return False
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return False
    return bool(parsed.username or parsed.password)


def _scan_ini_items(rel_path: str, section: str, items: Sequence[tuple[str, str | None]]) -> list[str]:
    hits: list[str] = []
    for key, val in items:
        has_secret = _is_ini_secret_key(key, section) and bool((val or "").strip())
        if has_secret or _has_url_userinfo(val):
            hits.append(f"{rel_path}:[{section}] {key}")
    return hits


def scan_ini_file_for_secrets(cfg_path: Path, rel_path: str) -> list[str]:
    """Scan one INI / INI-template file for non-empty secret keys or URL userinfo."""
    parsed = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    try:
        parsed.read(cfg_path, encoding="utf-8-sig")
    except (configparser.Error, OSError, UnicodeDecodeError) as exc:
        return [f"{rel_path}:<PARSE_ERROR:{type(exc).__name__}>"]
    hits = _scan_ini_items(rel_path, "DEFAULT", list(parsed.defaults().items()))
    for section in parsed.sections():
        hits.extend(_scan_ini_items(rel_path, section, parsed.items(section)))
    return hits


def _assert_desk_clean_if_head(repo_dir: Path, ref_spec: str, *, allow_dirty_desk: bool) -> None:
    if ref_spec != "HEAD" or allow_dirty_desk:
        return
    porcelain = _run_git_text(repo_dir, ("status", "--porcelain"))
    dirty_lines = [line for line in porcelain.splitlines() if line.strip()]
    if dirty_lines:
        raise ImportBaselineError(
            f"Desk working tree has uncommitted changes ({len(dirty_lines)} entries): {dirty_lines[:5]}. "
            "Commit Phase 2 changes first or pass --allow-dirty-desk for dry-run drills."
        )


def resolve_sources(
    sources_root: Path,
    *,
    snapshot_tag: str,
    desk_ref: str,
    allow_dirty_desk: bool,
) -> list[ResolvedSource]:
    """Resolve and validate all 13 source repositories, tags, and Desk ancestry."""
    resolved: list[ResolvedSource] = []
    for spec in CONSOLIDATION_SOURCES:
        repo_dir = (sources_root / spec.repo_dirname).resolve()
        if not repo_dir.is_dir():
            raise ImportBaselineError(f"Missing source repository directory: {repo_dir}")
        ref_spec = desk_ref if spec.source_id == "desk" else snapshot_tag
        tag_sha = _run_git_text(repo_dir, ("rev-parse", f"{snapshot_tag}^{{commit}}"))
        ref_sha = _run_git_text(repo_dir, ("rev-parse", f"{ref_spec}^{{commit}}"))
        if spec.source_id == "desk":
            anc = subprocess.run(
                ["git", "-C", str(repo_dir), "merge-base", "--is-ancestor", tag_sha, ref_sha],
                stdin=subprocess.DEVNULL,
                capture_output=True,
            )
            if anc.returncode != 0:
                raise ImportBaselineError(
                    f"Desk ref {ref_spec} ({ref_sha[:9]}) is not a descendant of {snapshot_tag} ({tag_sha[:9]})."
                )
            _assert_desk_clean_if_head(repo_dir, ref_spec, allow_dirty_desk=allow_dirty_desk)
        resolved.append(
            ResolvedSource(
                spec=spec,
                repo_dir=repo_dir,
                ref_spec=ref_spec,
                resolved_sha=ref_sha,
                snapshot_tag_sha=tag_sha,
            )
        )
    return resolved


def list_source_tree_blobs(source: ResolvedSource) -> tuple[dict[str, str], list[str]]:
    """Return (included_rel -> git_blob_sha1, excluded_rels) from git ls-tree -r -z."""
    raw = _run_git_bytes(source.repo_dir, ("ls-tree", "-r", "-z", source.resolved_sha))
    included: dict[str, str] = {}
    excluded: list[str] = []
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        meta_b, rel_b = entry.split(b"\t", 1)
        mode, obj_type, blob_sha = meta_b.decode("ascii").split(" ")
        rel = rel_b.decode("utf-8").replace("\\", "/")
        if not should_include_source_path(source.spec, rel):
            excluded.append(rel)
            continue
        if mode not in ("100644", "100755") or obj_type != "blob":
            raise ImportBaselineError(
                f"Forbidden git mode/type ({mode} {obj_type}) in {source.spec.source_id}:{rel}."
            )
        included[rel] = blob_sha
    _validate_source_subset_invariants(source.spec, included, excluded)
    return included, sorted(excluded)


def _check_ahk_subset(included: Mapping[str, str]) -> None:
    missing_libs = sorted(AHK_REQUIRED_LIB_FILES - set(included))
    has_win = any(p.startswith("kardenwort-window/") for p in included)
    has_icons = any(p.startswith("assets/numbers/") for p in included)
    if missing_libs or not has_win or not has_icons:
        raise ImportBaselineError(
            f"AHK subset invariant failed: missing_libs={missing_libs}, has_win={has_win}, has_icons={has_icons}."
        )


def _check_ip_boundary_all(spec: SourceSpec, included: Mapping[str, str]) -> None:
    for rel in included:
        dest_rel = f"{spec.target_prefix}/{rel}"
        reason = is_forbidden_public_path(dest_rel)
        if reason is not None:
            raise ImportBaselineError(f"Allowlisted path violates IP boundary: {dest_rel} ({reason})")


def _validate_source_subset_invariants(
    spec: SourceSpec,
    included: Mapping[str, str],
    excluded: Sequence[str],
) -> None:
    del excluded
    if not included:
        raise ImportBaselineError(f"Source {spec.source_id} produced 0 allowlisted files.")
    if spec.filter_mode == "ahk_host_subset":
        _check_ahk_subset(included)
    if spec.filter_mode == "desk_exclude_codex":
        leaked = sorted(DESK_EXCLUDED_PATHS & set(included))
        if leaked:
            raise ImportBaselineError(f"Desk exclusion failed for paths: {leaked}")
    _check_ip_boundary_all(spec, included)


def _validate_tar_member_rel(name: str, source_id: str) -> str:
    rel = name.replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        raise ImportBaselineError(f"Unsafe tar member path {name!r} from {source_id}.")
    return rel


def _read_tar_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    source: ResolvedSource,
) -> tuple[str, bytes] | None:
    if member.isdir():
        return None
    if not member.isfile():
        raise ImportBaselineError(
            f"Refusing non-regular tar member {member.name!r} (type={member.type!r}) in {source.spec.source_id}."
        )
    rel = _validate_tar_member_rel(member.name, source.spec.source_id)
    if not should_include_source_path(source.spec, rel):
        return None
    stream = archive.extractfile(member)
    if stream is None:
        raise ImportBaselineError(f"Failed reading tar stream for {source.spec.source_id}:{rel}.")
    return rel, stream.read()


def extract_git_archive_bytes(source: ResolvedSource, expected_rels: set[str]) -> dict[str, bytes]:
    """Stream git archive --format=tar mechanically in binary mode and return allowlisted bytes."""
    raw_tar = _run_git_bytes(source.repo_dir, ("archive", "--format=tar", source.resolved_sha))
    extracted: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as archive:
        for member in archive.getmembers():
            item = _read_tar_member(archive, member, source)
            if item is not None:
                extracted[item[0]] = item[1]
    missing = sorted(expected_rels - set(extracted))
    extra = sorted(set(extracted) - expected_rels)
    if missing or extra:
        raise ImportBaselineError(
            f"Archive file-set mismatch for {source.spec.source_id}: missing={missing[:5]}, extra={extra[:5]}."
        )
    return extracted


def _resolve_bootstrap_copy_source(target_root: Path) -> Path:
    desk_bootstrap = target_root / "apps" / "desk" / "scripts" / "bootstrap_workspace.py"
    if desk_bootstrap.is_file():
        return desk_bootstrap
    local_bootstrap = Path(__file__).resolve().parent / "bootstrap_workspace.py"
    if local_bootstrap.is_file():
        return local_bootstrap
    raise ImportBaselineError(
        "Missing scripts/bootstrap_workspace.py in exported Desk tree and importer script directory."
    )


def _write_root_scaffold(target_root: Path) -> dict[str, dict[str, Any]]:
    bootstrap_src = _resolve_bootstrap_copy_source(target_root)
    desk_gitattributes = target_root / "apps" / "desk" / ".gitattributes"
    if not desk_gitattributes.is_file():
        raise ImportBaselineError("Exported Desk baseline is missing .gitattributes.")
    (target_root / "scripts").mkdir(parents=True, exist_ok=True)
    (target_root / "packages" / "contracts").mkdir(parents=True, exist_ok=True)
    shutil.copy2(bootstrap_src, target_root / "scripts" / "bootstrap_workspace.py")
    shutil.copy2(desk_gitattributes, target_root / ".gitattributes")
    (target_root / "scripts" / "run_quality_gate.py").write_bytes(
        ROOT_QUALITY_GATE_DELEGATOR_CONTENT.encode("utf-8")
    )
    (target_root / ".gitignore").write_bytes(ROOT_GITIGNORE_CONTENT.encode("utf-8"))
    (target_root / "packages" / "contracts" / "README.md").write_bytes(
        CONTRACTS_README_CONTENT.encode("utf-8")
    )
    records: dict[str, dict[str, Any]] = {}
    for rel in sorted(ROOT_SCAFFOLD_RELPATHS - {MANIFEST_RELPATH}):
        raw = (target_root / rel).read_bytes()
        records[rel] = {"sha256": _sha256_bytes(raw), "size": len(raw)}
    return records


def _filter_walk_dirs(
    root_path: Path,
    rel_dir: Path,
    dirs: list[str],
    ignore_top: frozenset[str],
    reparse_hits: list[str],
) -> None:
    is_top = rel_dir == Path(".")
    kept: list[str] = []
    for dname in dirs:
        if is_top and (dname == ".git" or dname in ignore_top):
            continue
        if _is_reparse_or_symlink(root_path / dname):
            reparse_hits.append(dname if is_top else (rel_dir / dname).as_posix())
            continue
        kept.append(dname)
    dirs[:] = kept


def _collect_walk_files(
    root_path: Path,
    rel_dir: Path,
    filenames: Sequence[str],
    ignore_top: frozenset[str],
    files: set[str],
    reparse_hits: list[str],
) -> None:
    is_top = rel_dir == Path(".")
    for fname in filenames:
        if is_top and fname in ignore_top:
            continue
        rel_posix = fname if is_top else (rel_dir / fname).as_posix()
        if _is_reparse_or_symlink(root_path / fname):
            reparse_hits.append(rel_posix)
        else:
            files.add(rel_posix)


def _walk_target_files(target_root: Path, *, ignore_bootstrap_links: bool) -> tuple[set[str], list[str]]:
    bootstrap_top = frozenset({"AGENTS.md", "openspec", ".venvs", ".agent", ".codex"})
    ignore_top = bootstrap_top if ignore_bootstrap_links else frozenset()
    files: set[str] = set()
    reparse_hits: list[str] = []
    for root, dirs, filenames in os.walk(target_root, followlinks=False):
        root_path = Path(root)
        rel_dir = root_path.relative_to(target_root)
        _filter_walk_dirs(root_path, rel_dir, dirs, ignore_top, reparse_hits)
        _collect_walk_files(root_path, rel_dir, filenames, ignore_top, files, reparse_hits)
    return files, sorted(reparse_hits)


def _collect_expected_sources(
    sources: Sequence[ResolvedSource],
) -> tuple[dict[str, tuple[str, int, str]], list[dict[str, Any]]]:
    expected_imported: dict[str, tuple[str, int, str]] = {}
    source_summaries: list[dict[str, Any]] = []
    for source in sources:
        blobs, excluded = list_source_tree_blobs(source)
        archive_bytes = extract_git_archive_bytes(source, set(blobs))
        file_entries: dict[str, dict[str, Any]] = {}
        for rel in sorted(blobs):
            dest_rel = f"{source.spec.target_prefix}/{rel}"
            if dest_rel in expected_imported or dest_rel in ROOT_SCAFFOLD_RELPATHS:
                raise ImportBaselineError(f"Target path collision detected: {dest_rel}")
            raw = archive_bytes[rel]
            digest = _sha256_bytes(raw)
            expected_imported[dest_rel] = (digest, len(raw), blobs[rel])
            file_entries[dest_rel] = {"sha256": digest, "size": len(raw), "git_blob_sha1": blobs[rel]}
        source_summaries.append({
            "source_id": source.spec.source_id,
            "repo_name": source.spec.repo_dirname,
            "target_prefix": source.spec.target_prefix,
            "ref_spec": source.ref_spec,
            "snapshot_tag_sha": source.snapshot_tag_sha,
            "resolved_commit_sha": source.resolved_sha,
            "imported_file_count": len(file_entries),
            "excluded_file_count": len(excluded),
            "files": file_entries,
        })
    return expected_imported, source_summaries


def _check_file_digests(
    target_root: Path,
    expected_imported: Mapping[str, tuple[str, int, str]],
) -> list[str]:
    mismatches: list[str] = []
    for dest_rel, (exp_sha, exp_size, _) in sorted(expected_imported.items()):
        fpath = target_root / dest_rel
        if not fpath.is_file():
            continue
        actual_bytes = fpath.read_bytes()
        actual_sha = _sha256_bytes(actual_bytes)
        if actual_sha != exp_sha or len(actual_bytes) != exp_size:
            mismatches.append(f"{dest_rel}: expected={exp_sha[:16]} actual={actual_sha[:16]}")
    return mismatches


def _scan_target_ini_secrets(target_root: Path, disk_files: set[str]) -> list[str]:
    hits: list[str] = []
    for rel in sorted(disk_files):
        low = rel.lower()
        if low.endswith(".ini") or low.endswith(".ini.template"):
            hits.extend(scan_ini_file_for_secrets(target_root / rel, rel))
    return hits


def _build_verification_summary(
    expected_imported: Mapping[str, tuple[str, int, str]],
    disk_files: set[str],
    source_summaries: list[dict[str, Any]],
    error_buckets: Mapping[str, list[str]],
) -> dict[str, Any]:
    verified = not any(error_buckets.values())
    return {
        "verified": verified,
        "total_imported_files": len(expected_imported),
        "total_scaffold_files": len(ROOT_SCAFFOLD_RELPATHS),
        "total_disk_files": len(disk_files),
        "reparse_point_count": len(error_buckets["reparse_points"]),
        "missing_file_count": len(error_buckets["missing_files"]),
        "unexpected_file_count": len(error_buckets["unexpected_files"]),
        "sha256_mismatch_count": len(error_buckets["sha256_mismatches"]),
        "scaffold_copy_mismatch_count": len(error_buckets["scaffold_copy_mismatches"]),
        "forbidden_ip_path_count": len(error_buckets["forbidden_ip_paths"]),
        "ini_secret_hit_count": len(error_buckets["ini_secret_hits"]),
        "errors": {key: items[:20] for key, items in error_buckets.items()},
        "sources": source_summaries,
    }


def verify_imported_tree(
    target_root: Path,
    sources: Sequence[ResolvedSource],
    *,
    ignore_bootstrap_links: bool = False,
) -> dict[str, Any]:
    """Independently re-stream all 13 git archives and verify 0-delta SHA-256 parity and IP/INI guards."""
    if not target_root.is_dir():
        raise ImportBaselineError(f"Target directory does not exist for verification: {target_root}")
    disk_files, reparse_hits = _walk_target_files(target_root, ignore_bootstrap_links=ignore_bootstrap_links)
    expected_imported, source_summaries = _collect_expected_sources(sources)
    expected_all = set(expected_imported) | ROOT_SCAFFOLD_RELPATHS
    error_buckets = {
        "reparse_points": reparse_hits,
        "missing_files": sorted(expected_all - disk_files),
        "unexpected_files": sorted(disk_files - expected_all),
        "sha256_mismatches": _check_file_digests(target_root, expected_imported),
        "scaffold_copy_mismatches": _verify_scaffold_byte_copies(target_root),
        "forbidden_ip_paths": [
            f"{rel} ({reason})"
            for rel in sorted(disk_files)
            for reason in (is_forbidden_public_path(rel),)
            if reason is not None
        ],
        "ini_secret_hits": _scan_target_ini_secrets(target_root, disk_files),
    }
    return _build_verification_summary(expected_imported, disk_files, source_summaries, error_buckets)


def _verify_scaffold_byte_copies(target_root: Path) -> list[str]:
    bootstrap_src = _resolve_bootstrap_copy_source(target_root)
    pairs = (
        (target_root / "scripts" / "bootstrap_workspace.py", bootstrap_src, "scripts/bootstrap_workspace.py"),
        (target_root / ".gitattributes", target_root / "apps" / "desk" / ".gitattributes", ".gitattributes"),
    )
    mismatches: list[str] = []
    for root_file, src_file, label in pairs:
        if not root_file.is_file() or not src_file.is_file():
            mismatches.append(f"missing copy pair: {label} vs {src_file.name}")
            continue
        if root_file.read_bytes() != src_file.read_bytes():
            mismatches.append(f"byte mismatch: {label} != {src_file.name}")
    return mismatches


def _plan_all_exports(sources: Sequence[ResolvedSource]) -> list[tuple[ResolvedSource, dict[str, bytes]]]:
    seen_targets: set[str] = set(ROOT_SCAFFOLD_RELPATHS)
    planned: list[tuple[ResolvedSource, dict[str, bytes]]] = []
    for source in sources:
        blobs, _ = list_source_tree_blobs(source)
        archive_bytes = extract_git_archive_bytes(source, set(blobs))
        for rel in archive_bytes:
            dest_rel = f"{source.spec.target_prefix}/{rel}"
            if dest_rel in seen_targets:
                raise ImportBaselineError(f"Duplicate destination path across sources: {dest_rel}")
            seen_targets.add(dest_rel)
        planned.append((source, archive_bytes))
    return planned


def _write_planned_exports(
    target_root: Path,
    planned: Sequence[tuple[ResolvedSource, Mapping[str, bytes]]],
) -> None:
    target_root.mkdir(parents=True, exist_ok=False)
    for source, archive_bytes in planned:
        for rel, raw_bytes in sorted(archive_bytes.items()):
            dest_path = target_root / source.spec.target_prefix / rel
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(raw_bytes)


def _summarize_source_commits(sources_list: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "source_id": s["source_id"],
            "repo_name": s["repo_name"],
            "target_prefix": s["target_prefix"],
            "ref_spec": s["ref_spec"],
            "snapshot_tag_sha": s["snapshot_tag_sha"],
            "resolved_commit_sha": s["resolved_commit_sha"],
            "imported_file_count": s["imported_file_count"],
            "excluded_file_count": s["excluded_file_count"],
        }
        for s in sources_list
    ]


def execute_mechanical_import(
    target_root: Path,
    sources: Sequence[ResolvedSource],
    *,
    snapshot_tag: str,
) -> dict[str, Any]:
    """Mechanically export all 13 git archives into a fresh target_root and verify 0-delta parity."""
    if target_root.exists():
        raise ImportBaselineError(
            f"Refusing to import into existing path {target_root}. Delete/move it or run with --verify-only."
        )
    planned = _plan_all_exports(sources)
    _write_planned_exports(target_root, planned)
    scaffold_records = _write_root_scaffold(target_root)
    manifest_path = target_root / MANIFEST_RELPATH
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text("{}\n", encoding="utf-8", newline="\n")

    verification = verify_imported_tree(target_root, sources, ignore_bootstrap_links=False)
    manifest_payload = {
        "schema_version": 1,
        "transfer_method": "git-archive-binary-mechanical-only",
        "snapshot_tag": snapshot_tag,
        "scaffold_files": scaffold_records,
        "verification": {k: v for k, v in verification.items() if k != "sources"},
        "sources": verification["sources"],
    }
    manifest_path.write_text(
        json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    final_check = verify_imported_tree(target_root, sources, ignore_bootstrap_links=False)
    if not final_check["verified"]:
        raise ImportBaselineError(
            f"Post-import SHA-256 verification failed: {json.dumps(final_check['errors'], indent=2)}"
        )
    return {
        "mode": "import_and_verify",
        "snapshot_tag": snapshot_tag,
        "manifest_path": str(manifest_path),
        "verification": {k: v for k, v in final_check.items() if k != "sources"},
        "source_commits": _summarize_source_commits(final_check["sources"]),
    }


def format_baseline_commit_message(snapshot_tag: str, source_commits: Sequence[Mapping[str, Any]]) -> str:
    """Build suggested baseline git commit message listing snapshot tag and all 13 source SHAs."""
    lines = [
        f"Initialize kardenwort-purple baseline from {snapshot_tag}",
        "",
        f"Reference snapshot tag: {snapshot_tag}",
        "Mechanical transfer: git archive --format=tar (binary-only, 0 SHA-256 deltas)",
        "Source commits:",
    ]
    for src in source_commits:
        lines.append(
            f"- {src['source_id']} ({src['repo_name']} -> {src['target_prefix']}): "
            f"ref={src['ref_spec']} commit={src['resolved_commit_sha']} "
            f"tag_sha={src['snapshot_tag_sha']} files={src['imported_file_count']} "
            f"excluded={src['excluded_file_count']}"
        )
    return "\n".join(lines)


def _default_sources_root() -> Path:
    return Path(__file__).resolve().parents[2]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Mechanically export the 13 consolidated Kardenwort repos and verify 0-delta SHA-256 parity."
    )
    parser.add_argument("--target", required=True, help="Target monorepo root (must not exist unless --verify-only).")
    parser.add_argument("--sources-root", default=None, help="Parent directory containing the 13 source repos.")
    parser.add_argument(
        "--snapshot-tag",
        default=DEFAULT_SNAPSHOT_TAG,
        help=f"Coordinated snapshot tag for the 12 non-Desk sources (default: {DEFAULT_SNAPSHOT_TAG}).",
    )
    parser.add_argument(
        "--desk-ref",
        default=DEFAULT_DESK_REF,
        help=f"Git ref for Desk export (default: {DEFAULT_DESK_REF}; verified descendant of --snapshot-tag).",
    )
    parser.add_argument("--verify-only", action="store_true", default=False, help="Verify target tree read-only.")
    parser.add_argument(
        "--ignore-bootstrap-links",
        action="store_true",
        default=False,
        help="Ignore untracked root bootstrap links (AGENTS.md, openspec, .venvs, .agent, .codex) in --verify-only.",
    )
    parser.add_argument("--allow-dirty-desk", action="store_true", default=False, help="Allow dirty Desk in dry-runs.")
    parser.add_argument("--report-path", default=None, help="Optional external JSON report output path.")
    parser.add_argument("--json", action="store_true", default=False, help="Emit structured JSON summary.")
    return parser.parse_args(argv)


def _write_optional_report(report_path_arg: str | None, payload: Mapping[str, Any]) -> None:
    if not report_path_arg:
        return
    report_path = Path(report_path_arg).resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def _run_verify_only_cli(
    args: argparse.Namespace,
    target_root: Path,
    sources: Sequence[ResolvedSource],
) -> int:
    check = verify_imported_tree(target_root, sources, ignore_bootstrap_links=args.ignore_bootstrap_links)
    payload: dict[str, Any] = {
        "mode": "verify_only",
        "snapshot_tag": args.snapshot_tag,
        "target": str(target_root),
        "verification": {k: v for k, v in check.items() if k != "sources"},
    }
    _write_optional_report(args.report_path, payload)
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        v = payload["verification"]
        print(
            f"[VERIFY-ONLY] verified={v['verified']} imported={v['total_imported_files']} "
            f"scaffold={v['total_scaffold_files']} sha256_mismatches={v['sha256_mismatch_count']} "
            f"missing={v['missing_file_count']} unexpected={v['unexpected_file_count']} "
            f"ip_violations={v['forbidden_ip_path_count']} ini_secrets={v['ini_secret_hit_count']}"
        )
    return 0 if check["verified"] else 1


def _run_import_cli(
    args: argparse.Namespace,
    target_root: Path,
    sources: Sequence[ResolvedSource],
) -> int:
    result = execute_mechanical_import(target_root, sources, snapshot_tag=args.snapshot_tag)
    result["suggested_commit_message"] = format_baseline_commit_message(args.snapshot_tag, result["source_commits"])
    _write_optional_report(args.report_path, result)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    v = result["verification"]
    print(
        f"[IMPORT+VERIFY PASS] imported={v['total_imported_files']} scaffold={v['total_scaffold_files']} "
        f"sha256_mismatches={v['sha256_mismatch_count']} missing={v['missing_file_count']} "
        f"unexpected={v['unexpected_file_count']} ip_violations={v['forbidden_ip_path_count']} "
        f"ini_secrets={v['ini_secret_hit_count']}"
    )
    print(f"Manifest: {result['manifest_path']}")
    print("\nNext manual owner Git commands (script never mutates Git history):")
    print(f'  git -C "{target_root}" init')
    print(f'  git -C "{target_root}" add -A')
    print(f'  git -C "{target_root}" commit -m "Initialize kardenwort-purple baseline from {args.snapshot_tag}"')
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    sources_root = Path(args.sources_root).resolve() if args.sources_root else _default_sources_root()
    target_root = Path(args.target).resolve()
    try:
        sources = resolve_sources(
            sources_root,
            snapshot_tag=args.snapshot_tag,
            desk_ref=args.desk_ref,
            allow_dirty_desk=args.allow_dirty_desk,
        )
        if args.verify_only:
            return _run_verify_only_cli(args, target_root, sources)
        return _run_import_cli(args, target_root, sources)
    except ImportBaselineError as exc:
        print(f"IMPORT ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
