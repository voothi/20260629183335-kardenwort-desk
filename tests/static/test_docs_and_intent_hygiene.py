"""Env-gated OKF v0.3 + ZID knowledge bundle and Layer-1 portability hygiene suite."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Mapping

import pytest

from tests.static.conftest import format_violation


REPO_ROOT = Path(__file__).resolve().parents[2]
WIKI_ENV_VAR = "KARDENWORT_WIKI_ROOT"
REQUIRED_STRUCTURAL_FILES = (
    "index.md",
    "log.md",
    "product/index.md",
    "contracts/index.md",
    "architecture/index.md",
    "adr/index.md",
    "governance/index.md",
)
RESERVED_MD_FILENAMES = frozenset({"index.md", "log.md"})
REQUIRED_CONCEPT_FIELDS = ("zid", "type", "title", "description", "status")
EXPECTED_UC_IDS = frozenset(f"UC-{i:02d}" for i in range(1, 13))

_ZID_FILENAME_RE = re.compile(r"^(\d{14})-[a-z0-9-]+\.md$")
_MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
_UC_ID_RE = re.compile(r"\bUC-\d{2}\b")
_EXTERNAL_SCHEMES = ("http://", "https://", "vault://", "mailto:")
_LAYER1_LEAK_RE = re.compile(
    r"(kardenwort_[a-z_]+\.py|http_server\.py|web/js/|assets/admin\.js|"
    r"config\.ini|anki-mapping\.ini|/api/v1/|127\.0\.0\.1:\d+|sqlite_master|"
    r"overview_selections|session_provider_state|save_receipts|data-testid|"
    r"#[0-9a-fA-F]{6}\b|\b\d+px\b)"
)
_ERROR_CONTRACT_REL = Path("contracts") / "20261213181510-service-api-sse-and-error-contracts.md"
_ERROR_STATUS_SECTION_RE = re.compile(
    r"## 3\. HTTP Status and Closed Error Catalog Contract(.*?)(?:\n## |\Z)",
    re.S,
)
_HTTP_STATUS_ROW_RE = re.compile(r"^\|\s*`(\d{3})`\s*\|\s*([^|]+)\|")
_ERROR_CODE_TOKEN_RE = re.compile(r"`([A-Z][A-Z0-9_]+)`")


def _parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        if ":" in line and not line.startswith((" ", "\t", "-")):
            key, raw_val = line.split(":", 1)
            fields[key.strip()] = raw_val.strip().strip('"').strip("'")
    return {}


def _iter_wiki_markdown(root: Path) -> list[Path]:
    return sorted(root.rglob("*.md"))


def _validate_concept_file(md_path: Path, root: Path) -> list[str]:
    rel = md_path.relative_to(root).as_posix()
    match = _ZID_FILENAME_RE.match(md_path.name)
    if not match:
        return [f"{rel}: filename does not match <14-digit-ZID>-<slug>.md"]
    expected_zid = match.group(1)
    fm = _parse_frontmatter(md_path.read_text(encoding="utf-8"))
    missing = [field for field in REQUIRED_CONCEPT_FIELDS if not fm.get(field)]
    if missing:
        return [f"{rel}: missing frontmatter field(s) {missing}"]
    if fm.get("zid") != expected_zid:
        return [f"{rel}: frontmatter zid={fm.get('zid')!r} != filename ZID {expected_zid!r}"]
    return []


def _find_broken_links_in_file(md_path: Path, root: Path) -> list[str]:
    rel = md_path.relative_to(root).as_posix()
    broken: list[str] = []
    for raw_target in _MD_LINK_RE.findall(md_path.read_text(encoding="utf-8")):
        target = raw_target.split("#", 1)[0].strip()
        if not target or target.startswith(_EXTERNAL_SCHEMES):
            continue
        if not (md_path.parent / target).resolve().exists():
            broken.append(f"{rel} -> {raw_target}")
    return broken


def resolve_wiki_root(
    repo_root: Path = REPO_ROOT,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve explicit KARDENWORT_WIKI_ROOT or auto-discover sibling wiki/ via linked openspec/."""
    source_env = os.environ if env is None else env
    raw = source_env.get(WIKI_ENV_VAR, "").strip()
    if raw:
        return Path(raw).resolve()
    openspec_dir = repo_root / "openspec"
    if not openspec_dir.exists():
        return None
    candidate = openspec_dir.resolve().parent / "wiki"
    if candidate.is_dir() and (candidate / "index.md").is_file():
        return candidate
    return None


@pytest.fixture(scope="session")
def wiki_root() -> Path:
    root = resolve_wiki_root(REPO_ROOT)
    if root is None:
        pytest.skip(f"{WIKI_ENV_VAR} not set and no sibling wiki/ discovered; skipping wiki hygiene checks.")
    assert root.is_dir() and (root / "index.md").is_file(), format_violation(
        rule=f"{WIKI_ENV_VAR} MUST point to a valid OKF v0.3 knowledge bundle directory containing index.md.",
        because=f"Configured path {root} is missing or lacks index.md.",
        fix=f"Set {WIKI_ENV_VAR} to the knowledge wiki root directory or unset it in public clones.",
    )
    return root


def _root_index_okf_valid(wiki_root: Path) -> bool:
    root_fm = _parse_frontmatter((wiki_root / "index.md").read_text(encoding="utf-8"))
    return root_fm.get("okf_version") == "0.3" and bool(root_fm.get("title")) and bool(root_fm.get("description"))


def _collect_concept_issues(wiki_root: Path) -> list[str]:
    issues: list[str] = []
    for md_path in _iter_wiki_markdown(wiki_root):
        if md_path.name not in RESERVED_MD_FILENAMES:
            issues.extend(_validate_concept_file(md_path, wiki_root))
    return issues


def test_wiki_okf_v03_structure_and_zid_frontmatter(wiki_root: Path) -> None:
    missing_structural = [rel for rel in REQUIRED_STRUCTURAL_FILES if not (wiki_root / rel).is_file()]
    root_ok = _root_index_okf_valid(wiki_root)
    concept_issues = _collect_concept_issues(wiki_root)
    assert not missing_structural and root_ok and not concept_issues, format_violation(
        rule="Knowledge bundle MUST conform to OKF v0.3 structure and ZID filename/frontmatter parity.",
        because=(
            f"missing_structural={missing_structural}, root_okf_valid={root_ok}, "
            f"concept_issues={concept_issues}."
        ),
        fix="Restore required OKF v0.3 structural files, okf_version: '0.3', and matching ZID frontmatter.",
    )


def test_wiki_has_zero_broken_relative_markdown_links(wiki_root: Path) -> None:
    broken: list[str] = []
    for md_path in _iter_wiki_markdown(wiki_root):
        broken.extend(_find_broken_links_in_file(md_path, wiki_root))
    assert not broken, format_violation(
        rule="All relative Markdown links inside the knowledge bundle MUST resolve to existing files.",
        because=f"Broken link(s): {broken}.",
        fix="Fix or remove broken relative Markdown links in the reported wiki documents.",
    )


def test_wiki_product_layer1_has_zero_implementation_leakage_and_covers_all_ucs(wiki_root: Path) -> None:
    product_dir = wiki_root / "product"
    leaks: list[str] = []
    found_ucs: set[str] = set()
    for md_path in sorted(product_dir.glob("*.md")):
        text = md_path.read_text(encoding="utf-8")
        found_ucs.update(_UC_ID_RE.findall(text))
        if md_path.name in RESERVED_MD_FILENAMES:
            continue
        fm = _parse_frontmatter(text)
        if fm.get("type") == "Review":
            continue
        hits = sorted(set(_LAYER1_LEAK_RE.findall(text)))
        if hits:
            leaks.append(f"{md_path.name}: {hits}")
    missing_ucs = sorted(EXPECTED_UC_IDS - found_ucs)
    assert not leaks and not missing_ucs, format_violation(
        rule=(
            "Layer-1 wiki/product/ docs MUST stay stack-portable (zero code/DB/CSS/config leaks) "
            "and cover UC-01..UC-12."
        ),
        because=f"leaks={leaks}, missing_ucs={missing_ucs}.",
        fix=(
            "Move implementation details into Layer 2 (contracts/) or Layer 3 (architecture/) "
            "and cover all UC-01..UC-12."
        ),
    )


def _parse_wiki_http_error_status_table(contract_path: Path) -> tuple[dict[str, int], dict[str, list[int]]]:
    text = contract_path.read_text(encoding="utf-8")
    section_match = _ERROR_STATUS_SECTION_RE.search(text)
    assert section_match is not None, format_violation(
        rule="Linked wiki contract doc MUST include Section 3 HTTP status table.",
        because=f"Missing '## 3. HTTP Status and Closed Error Catalog Contract' in {contract_path}.",
        fix="Restore Section 3 and its markdown HTTP status table in the contract document.",
    )
    status_by_code: dict[str, int] = {}
    duplicates: dict[str, list[int]] = {}
    for line in section_match.group(1).splitlines():
        row_match = _HTTP_STATUS_ROW_RE.match(line.strip())
        if not row_match:
            continue
        http_status = int(row_match.group(1))
        for code in _ERROR_CODE_TOKEN_RE.findall(row_match.group(2)):
            if code in status_by_code:
                duplicates.setdefault(code, [status_by_code[code]]).append(http_status)
            else:
                status_by_code[code] = http_status
    assert status_by_code, format_violation(
        rule="Linked wiki contract Section 3 MUST contain a non-empty HTTP status markdown table.",
        because=f"Parsed 0 error codes from Section 3 of {contract_path}.",
        fix="Populate rows formatted as '| `<status>` | `<ERROR_CODE>`, ... | ... |'.",
    )
    return status_by_code, duplicates


def test_wiki_http_error_status_table_matches_runtime_matrix_and_catalog(wiki_root: Path) -> None:
    import kardenwort_controller as controller

    contract_path = wiki_root / _ERROR_CONTRACT_REL
    assert contract_path.is_file(), format_violation(
        rule="Linked wiki error contract document MUST exist when wiki_root is available.",
        because=f"Missing contract file: {contract_path}.",
        fix="Restore wiki/contracts/20261213181510-service-api-sse-and-error-contracts.md.",
    )

    catalog = json.loads((REPO_ROOT / "schemas" / "error_catalog.json").read_text(encoding="utf-8"))
    catalog_code_list = [entry["code"] for entry in catalog["error_codes"]]
    assert len(catalog_code_list) == len(set(catalog_code_list)), format_violation(
        rule="schemas/error_catalog.json MUST NOT contain duplicate error codes.",
        because=f"Found duplicates among {len(catalog_code_list)} entries in schemas/error_catalog.json.",
        fix="Deduplicate error_codes entries in schemas/error_catalog.json.",
    )
    catalog_codes = set(catalog_code_list)
    matrix = dict(controller.ERROR_STATUS_MATRIX)
    matrix_codes = set(matrix.keys())
    assert matrix_codes == catalog_codes, format_violation(
        rule="Runtime ERROR_STATUS_MATRIX MUST match schemas/error_catalog.json 1:1.",
        because=(
            f"missing_from_matrix={sorted(catalog_codes - matrix_codes)}, "
            f"extra_in_matrix={sorted(matrix_codes - catalog_codes)}."
        ),
        fix="Synchronize kardenwort_controller.ERROR_STATUS_MATRIX with schemas/error_catalog.json.",
    )

    wiki_statuses, wiki_dups = _parse_wiki_http_error_status_table(contract_path)
    wiki_codes = set(wiki_statuses.keys())
    missing_in_wiki = sorted(matrix_codes - wiki_codes)
    extra_in_wiki = sorted(wiki_codes - matrix_codes)
    mismatched = {
        code: (matrix[code], wiki_statuses[code])
        for code in sorted(matrix_codes & wiki_codes)
        if wiki_statuses[code] != matrix[code]
    }
    assert not wiki_dups and not missing_in_wiki and not extra_in_wiki and not mismatched, format_violation(
        rule=(
            "Every code in ERROR_STATUS_MATRIX and schemas/error_catalog.json MUST appear once "
            "with matching HTTP status in wiki/contracts/20261213181510-service-api-sse-and-error-contracts.md."
        ),
        because=(
            f"duplicates={wiki_dups}, missing_in_wiki={missing_in_wiki}, "
            f"extra_in_wiki={extra_in_wiki}, status_mismatches_matrix_vs_wiki={mismatched}."
        ),
        fix="Reconcile Section 3 HTTP status table in the wiki contract doc with ERROR_STATUS_MATRIX.",
    )


def test_parse_wiki_http_error_status_table_stops_at_unnumbered_heading(tmp_path: Path) -> None:
    doc = tmp_path / "contract.md"
    doc.write_text(
        "## 3. HTTP Status and Closed Error Catalog Contract\n"
        "| HTTP Status | Canonical Error Code(s) | Exact Semantic Meaning |\n"
        "|---|---|---|\n"
        "| `500` | `INVALID_STATE` | Runtime inconsistency. |\n\n"
        "## Unnumbered Appendix\n"
        "| `418` | `FAKE_CODE` | Should not be parsed. |\n",
        encoding="utf-8",
    )
    assert _parse_wiki_http_error_status_table(doc) == ({"INVALID_STATE": 500}, {})


_COVERAGE_MATRIX_REL = Path("governance") / "20261215050436-coverage-matrix.md"
_SPEC_LEDGER_REL = Path("governance") / "20261215213406-spec-consolidation-ledger.md"
_CANONICAL_NODE_REF_RE = re.compile(
    r"(tests/(?:static|unit|integration|e2e|ahk)/test_[A-Za-z0-9_]+\.py::[A-Za-z0-9_*]+)"
)
_CANONICAL_FILE_REF_RE = re.compile(r"(tests/(?:static|unit|integration|e2e|ahk)/test_[A-Za-z0-9_]+\.py)")
_STALE_IMPORT_ROUTE_RE = re.compile(r"/api/v1/import/tsv\b")
_HISTORICAL_ROUTE_CONTEXT_RE = re.compile(
    r"(?:stale|nonexistent|retired|replacing|previous|old|legacy|former)\s+[`'\"]?(?:POST\s+)?/api/v1/import/tsv\b",
    re.IGNORECASE,
)
_TIER_ROW_LABELS: dict[str, str] = {
    "`E0` Static": "static",
    "`E1` Unit": "unit",
    "`E2` Smoke": "e2",
    "`E3` Integration": "integration",
    "`clone` (Track B)": "clone",
    "`E4` Full E2E": "e2e",
    "`E5` Native AHK": "ahk",
    "`canonical`": "canonical",
    "`combined`": "combined",
}


def _parse_coverage_matrix_tier_table(cm_text: str) -> tuple[dict[str, int], int | None, int | None]:
    counts: dict[str, int] = {}
    pytest_static_count: int | None = None
    flake8_targets: int | None = None
    sec1 = cm_text.split("## 1.", 1)[1].split("## 2.", 1)[0] if "## 1." in cm_text and "## 2." in cm_text else cm_text
    for line in sec1.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 4:
            continue
        tier_key = _TIER_ROW_LABELS.get(cells[0])
        if tier_key is None:
            continue
        m_num = re.match(r"^(\d+)\b", cells[3])
        if m_num:
            counts[tier_key] = int(m_num.group(1))
        if tier_key == "static":
            m_e0 = re.search(r"\((\d+)\s+in\s+`E0`", cells[3])
            if m_e0:
                pytest_static_count = int(m_e0.group(1))
            m_f8 = re.search(r"`(\d+)`\s+canonical\s+flake8\s+targets", cells[4] if len(cells) > 4 else "")
            if m_f8:
                flake8_targets = int(m_f8.group(1))
    return counts, pytest_static_count, flake8_targets


def _validate_sec2_uc_table(
    cm_text: str,
    base_node_markers: Mapping[str, frozenset[str]],
    smoke_bases: frozenset[str],
) -> list[str]:
    if "## 2." not in cm_text or "## 3." not in cm_text:
        return ["coverage matrix missing Section 2 UC traceability table"]
    sec2 = cm_text.split("## 2.", 1)[1].split("## 3.", 1)[0]
    errors: list[str] = []
    seen_ucs: set[str] = set()
    seen_smoke: set[str] = set()
    col_allowed: tuple[tuple[int, frozenset[str]], ...] = (
        (2, frozenset({"static", "unit"})),
        (3, frozenset({"integration", "clone"})),
        (4, frozenset({"e2e", "ahk"})),
    )
    for line in sec2.splitlines():
        if not line.startswith("| `UC-"):
            continue
        cols = [c.strip() for c in line.strip("|").split("|")]
        if len(cols) < 5:
            continue
        uc_m = _UC_ID_RE.search(cols[0])
        if uc_m:
            seen_ucs.add(uc_m.group(0))
        for col_idx, allowed_tiers in col_allowed:
            cell = cols[col_idx]
            current_file: str | None = None
            for token in re.findall(r"`([^`]+)`", cell):
                file_m = _CANONICAL_FILE_REF_RE.search(token)
                if file_m:
                    current_file = file_m.group(1)
                if "::" not in token:
                    continue
                if token.startswith("tests/"):
                    full_ref = token
                elif token.startswith("::") and current_file:
                    full_ref = f"{current_file}{token}"
                else:
                    continue
                if full_ref not in base_node_markers:
                    errors.append(f"Section 2 ({cols[0]}): missing canonical node {full_ref}")
                    continue
                file_tier = full_ref.split("/")[1]
                markers = base_node_markers[full_ref]
                if file_tier not in allowed_tiers and not (markers & allowed_tiers):
                    errors.append(
                        f"Section 2 ({cols[0]}): swapped tier for {full_ref} (allowed={sorted(allowed_tiers)})"
                    )
                if "smoke" in markers:
                    seen_smoke.add(full_ref)
    missing_ucs = sorted(EXPECTED_UC_IDS - seen_ucs)
    if missing_ucs:
        errors.append(f"Section 2 missing UC rows: {missing_ucs}")
    missing_smoke = sorted(smoke_bases - seen_smoke)
    if missing_smoke:
        errors.append(f"Section 2 missing smoke UC node(s): {missing_smoke}")
    return errors


_CM_FLAKE8_TARGET_RE = re.compile(r"`?(\d+)`?\s+canonical\s+(?:flake8\s+)?targets", re.IGNORECASE)
_CM_PURE_UNIT_RE = re.compile(r"`?(\d+)`?\s+pure\s+unit\s+tests", re.IGNORECASE)
_LEDGER_POST_ARCHIVE_RE = re.compile(
    r"`(\d+)`\s+post-archive\s+items\s*=\s*`(\d+)`\s+canonical\s+specs\s*\+\s*`(\d+)`\s+queued\s+active\s+changes"
    r"(?:;\s*`(\d+)`\s+while\s+in-flight([^)]*))?"
)
_LEDGER_PLAIN_ITEMS_RE = re.compile(r"`(\d+)`\s+items\s+including\s+active\s+changes")
_LEDGER_SEC2_ROW_RE = re.compile(r"^\|\s*\d+\s*\|", re.MULTILINE)
_ZID_TOKEN_RE = re.compile(r"\b\d{14}\b")


def _validate_coverage_matrix_all_sections(
    cm_text: str,
    inventory: Mapping[str, object],
    canonical_target_count: int,
) -> list[str]:
    errors: list[str] = []
    pops = inventory.get("populations") or {}
    assert isinstance(pops, Mapping)
    exp_unit = len(pops.get("unit") or ())
    for raw_n in _CM_FLAKE8_TARGET_RE.findall(cm_text):
        if int(raw_n) != canonical_target_count:
            errors.append(
                f"coverage matrix cross-section flake8 target count drift: "
                f"doc={int(raw_n)} != actual={canonical_target_count}"
            )
    for raw_u in _CM_PURE_UNIT_RE.findall(cm_text):
        if int(raw_u) != exp_unit:
            errors.append(
                f"coverage matrix cross-section pure unit test count drift: "
                f"doc={int(raw_u)} != inventory={exp_unit}"
            )
    return errors


def _validate_coverage_matrix_semantics(
    cm_text: str,
    inventory: Mapping[str, object],
    canonical_target_count: int,
) -> list[str]:
    errors: list[str] = []
    pops = inventory.get("populations") or {}
    item_markers = inventory.get("item_markers") or {}
    assert isinstance(pops, Mapping) and isinstance(item_markers, Mapping)
    counts, pytest_static_n, flake8_n = _parse_coverage_matrix_tier_table(cm_text)
    for tier_key in ("static", "unit", "e2", "integration", "clone", "e2e", "ahk", "canonical", "combined"):
        exp_n = len(pops.get(tier_key) or ())
        obs_n = counts.get(tier_key)
        if obs_n != exp_n:
            errors.append(f"coverage matrix count drift for '{tier_key}': doc={obs_n!r} != inventory={exp_n}")
    exp_ps = len(pops.get("pytest:static") or ())
    if pytest_static_n != exp_ps:
        errors.append(f"coverage matrix E0 pytest:static count drift: doc={pytest_static_n!r} != inventory={exp_ps}")
    if flake8_n != canonical_target_count:
        errors.append(
            f"coverage matrix flake8 target count drift: doc={flake8_n!r} != actual={canonical_target_count}"
        )

    base_node_markers: dict[str, frozenset[str]] = {}
    for nid, mlist in item_markers.items():
        base = str(nid).split("[", 1)[0]
        base_node_markers[base] = base_node_markers.get(base, frozenset()) | frozenset(mlist)
    smoke_bases = frozenset(
        str(nid).split("[", 1)[0]
        for nid in (pops.get("e2") or ())
        if "smoke" in (item_markers.get(nid) or ())
    )

    for ref in sorted(set(_CANONICAL_NODE_REF_RE.findall(cm_text))):
        if "*" in ref:
            errors.append(f"coverage matrix forbids wildcard canonical ref: {ref}")
            continue
        if ref not in base_node_markers:
            errors.append(f"coverage matrix references missing/moved canonical node: {ref}")
            continue
        file_tier = ref.split("/")[1]
        if file_tier not in base_node_markers[ref]:
            errors.append(
                f"coverage matrix tier/marker mismatch for {ref}: markers={sorted(base_node_markers[ref])}"
            )

    errors.extend(_validate_sec2_uc_table(cm_text, base_node_markers, smoke_bases))
    errors.extend(_validate_coverage_matrix_all_sections(cm_text, inventory, canonical_target_count))
    return errors


def _active_change_names(openspec_root: Path) -> set[str]:
    changes_dir = openspec_root / "changes"
    if not changes_dir.is_dir():
        return set()
    return {p.name for p in changes_dir.iterdir() if p.is_dir() and p.name != "archive"}


def _count_open_named_changes(named_zids: list[str], active_names: set[str]) -> int:
    open_count = 0
    for zid in named_zids:
        if any(name.startswith(zid) for name in active_names):
            open_count += 1
    return open_count


def _check_post_archive_clause(
    match: re.Match[str],
    specs_n: int,
    active_names: set[str],
) -> list[str]:
    post_n, doc_specs, queued_n = int(match.group(1)), int(match.group(2)), int(match.group(3))
    errors: list[str] = []
    if doc_specs != specs_n or post_n != doc_specs + queued_n:
        errors.append(
            f"spec ledger post-archive arithmetic drift: {post_n} != {doc_specs} + {queued_n} (disk specs={specs_n})"
        )
    named_zids = _ZID_TOKEN_RE.findall(match.group(5) or "")
    inflight_open = _count_open_named_changes(named_zids, active_names)
    if match.group(4) is not None and int(match.group(4)) != post_n + len(named_zids):
        errors.append(f"spec ledger in-flight item count drift: {match.group(4)} != {post_n} + {len(named_zids)}")
    live_total = specs_n + len(active_names)
    if post_n + inflight_open != live_total:
        errors.append(
            f"spec ledger live OpenSpec total drift: expected={post_n + inflight_open} != disk={live_total}"
        )
    return errors


def _validate_spec_ledger_all_sections(
    ledger_text: str,
    openspec_root: Path,
    specs_n: int,
    retired_n: int,
    archival_n: int,
) -> list[str]:
    errors: list[str] = []
    if "## 2." in ledger_text:
        sec2 = ledger_text.split("## 2.", 1)[1].split("## 3.", 1)[0]
        sec2_rows = len(_LEDGER_SEC2_ROW_RE.findall(sec2))
        if sec2_rows != retired_n + archival_n:
            errors.append(f"spec ledger Section 2 row count drift: rows={sec2_rows} != {retired_n + archival_n}")
    active_names = _active_change_names(openspec_root)
    live_total = specs_n + len(active_names)
    for m in _LEDGER_POST_ARCHIVE_RE.finditer(ledger_text):
        errors.extend(_check_post_archive_clause(m, specs_n, active_names))
    for raw_total in _LEDGER_PLAIN_ITEMS_RE.findall(ledger_text):
        if int(raw_total) != live_total:
            errors.append(f"spec ledger plain total items drift: doc={int(raw_total)} != disk={live_total}")
    return errors


def _validate_spec_ledger_semantics(ledger_text: str, openspec_root: Path) -> list[str]:
    errors: list[str] = []
    specs_n = len([p for p in (openspec_root / "specs").iterdir() if p.is_dir()])
    retired_n = len([p for p in (openspec_root / "retired-meta-specs").iterdir() if p.is_dir()])
    archival_n = len([p for p in (openspec_root / "archival-8080-specs").iterdir() if p.is_dir()])
    cur_m = re.search(r"Current canonical baseline[^:]*:\s*`(\d+)`\s+directories", ledger_text)
    if cur_m is None or int(cur_m.group(1)) != specs_n:
        obs = cur_m.group(1) if cur_m else None
        errors.append(f"spec ledger canonical spec count drift: doc={obs!r} != disk={specs_n}")
    sep_m = re.search(
        r"`(\d+)`\s+moved to `openspec/retired-meta-specs/`,\s*`(\d+)`\s+moved to `openspec/archival-8080-specs/`",
        ledger_text,
    )
    if sep_m is None or int(sep_m.group(1)) != retired_n or int(sep_m.group(2)) != archival_n:
        errors.append(f"spec ledger separated counts drift (disk retired={retired_n}, archival={archival_n})")
    errors.extend(_validate_spec_ledger_all_sections(ledger_text, openspec_root, specs_n, retired_n, archival_n))
    return errors


def _find_stale_import_route_prescriptions(openspec_root: Path) -> list[str]:
    hits: list[str] = []
    for sub in ("changes", "specs"):
        base = openspec_root / sub
        if not base.is_dir():
            continue
        for md in sorted(base.rglob("*.md")):
            if "archive" in md.parts or md.name == "audit.md":
                continue
            for idx, line in enumerate(md.read_text(encoding="utf-8").splitlines(), start=1):
                if _STALE_IMPORT_ROUTE_RE.search(line) and not _HISTORICAL_ROUTE_CONTEXT_RE.search(line):
                    rel = md.relative_to(openspec_root).as_posix()
                    hits.append(f"{rel}:{idx}")
    return hits


def test_step719_governance_coverage_matrix_and_spec_ledger_semantic_parity(wiki_root: Path) -> None:
    """Step 7.19 Phase 6 Task 6.1: Enforce coverage matrix, spec ledger, and active queue semantic parity."""
    from scripts import run_quality_gate as rqg

    inv = rqg._load_reviewed_inventory()
    cm_path = wiki_root / _COVERAGE_MATRIX_REL
    ledger_path = wiki_root / _SPEC_LEDGER_REL
    assert cm_path.is_file() and ledger_path.is_file(), format_violation(
        rule="Governance coverage matrix (20261215050436) and spec ledger (20261215213406) MUST exist.",
        because="Required governance document missing under wiki_root/governance/.",
        fix="Restore both governance documents.",
    )
    cm_errors = _validate_coverage_matrix_semantics(
        cm_path.read_text(encoding="utf-8"), inv, len(rqg._flake8_canonical_targets())
    )
    openspec_root = wiki_root.parent / "openspec"
    ledger_errors = _validate_spec_ledger_semantics(ledger_path.read_text(encoding="utf-8"), openspec_root)
    route_errors = _find_stale_import_route_prescriptions(openspec_root)
    all_errors = cm_errors + ledger_errors + [f"stale /api/v1/import/tsv in {h}" for h in route_errors]
    assert not all_errors, format_violation(
        rule="Coverage matrix, spec ledger, and active OpenSpec queue MUST match inventory, specs, and live routes.",
        because=f"Found {len(all_errors)} semantic drift issue(s): {all_errors[:15]}",
        fix="Reconcile governance matrix/ledger counts, canonical node IDs, and registered route paths.",
    )


def test_step719_governance_semantic_validators_reject_drift_mutations(tmp_path: Path) -> None:
    """Step 7.19 Phase 6 Task 6.1: Prove E0 semantic checks reject drifted counts, swapped nodes, & bad routes."""
    inv = {
        "populations": {
            "static": ["tests/static/test_a.py::test_s1"],
            "pytest:static": ["tests/static/test_a.py::test_s1"],
            "unit": ["tests/unit/test_u.py::test_u1"],
            "e2": ["tests/static/test_a.py::test_s1", "tests/e2e/test_e2e_01.py::test_sm1"],
            "integration": ["tests/integration/test_i.py::test_i1"],
            "clone": ["tests/integration/test_c.py::test_c1"],
            "e2e": ["tests/e2e/test_e2e_01.py::test_sm1"],
            "ahk": ["tests/ahk/test_h.py::test_h1"],
            "canonical": [
                "tests/unit/test_u.py::test_u1",
                "tests/integration/test_i.py::test_i1",
                "tests/e2e/test_e2e_01.py::test_sm1",
            ],
            "combined": [
                "tests/static/test_a.py::test_s1",
                "tests/unit/test_u.py::test_u1",
                "tests/integration/test_i.py::test_i1",
                "tests/e2e/test_e2e_01.py::test_sm1",
            ],
        },
        "item_markers": {
            "tests/static/test_a.py::test_s1": ["static"],
            "tests/unit/test_u.py::test_u1": ["unit"],
            "tests/integration/test_i.py::test_i1": ["integration"],
            "tests/integration/test_c.py::test_c1": ["integration", "clone"],
            "tests/e2e/test_e2e_01.py::test_sm1": ["e2e", "smoke"],
            "tests/ahk/test_h.py::test_h1": ["ahk"],
        },
    }
    uc_rows = "\n".join(
        f"| `UC-{i:02d}` | W | `tests/unit/test_u.py::test_u1` | `tests/integration/test_i.py::test_i1` "
        f"| `tests/e2e/test_e2e_01.py::test_sm1` | - |"
        for i in range(1, 13)
    )
    good_cm = (
        "## 1. Tiers\n"
        "| Tier | Files | Defs | Items | Notes | Cmd |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| `E0` Static | f | 1 | 1 (1 in `E0`) | `56` canonical flake8 targets | c |\n"
        "| `E1` Unit | f | 1 | 1 | n | c |\n"
        "| `E2` Smoke | f | 2 | 2 | n | c |\n"
        "| `E3` Integration | f | 1 | 1 | n | c |\n"
        "| `clone` (Track B) | f | 1 | 1 | n | c |\n"
        "| `E4` Full E2E | f | 1 | 1 | n | c |\n"
        "| `E5` Native AHK | f | 1 | 1 | n | c |\n"
        "| `canonical` | f | 3 | 3 | n | c |\n"
        "| `combined` | f | 4 | 4 | n | c |\n"
        "## 2. UC\n"
        "| UC | W | Unit | Int | E2E | H |\n| --- | --- | --- | --- | --- | --- |\n"
        f"{uc_rows}\n"
        "## 3. End\n"
    )
    assert _validate_coverage_matrix_semantics(good_cm, inv, 56) == []
    drifted_cm = good_cm.replace("| `E1` Unit | f | 1 | 1 |", "| `E1` Unit | f | 1 | 99 |")
    assert any("count drift" in e for e in _validate_coverage_matrix_semantics(drifted_cm, inv, 56))
    missing_cm = good_cm.replace("test_u1", "test_ghost")
    assert any("missing" in e for e in _validate_coverage_matrix_semantics(missing_cm, inv, 56))
    assert any("swapped" in e for e in _validate_coverage_matrix_semantics(
        good_cm.replace("`tests/unit/test_u.py::test_u1`", "`tests/integration/test_i.py::test_i1`", 1), inv, 56
    ))

    # Spec ledger & stale route negative controls
    syn_os = tmp_path / "openspec"
    (syn_os / "specs" / "cap-a").mkdir(parents=True)
    (syn_os / "retired-meta-specs" / "m-a").mkdir(parents=True)
    (syn_os / "archival-8080-specs" / "a-a").mkdir(parents=True)
    (syn_os / "changes" / "chg-1").mkdir(parents=True)
    (syn_os / "changes" / "chg-1" / "tasks.md").write_text("Send POST /api/v1/import/tsv now.\n", encoding="utf-8")
    good_ledger = (
        "- **Current canonical baseline**: `1` directories\n"
        "- `1` moved to `openspec/retired-meta-specs/`, `1` moved to `openspec/archival-8080-specs/`\n"
    )
    assert _validate_spec_ledger_semantics(good_ledger, syn_os) == []
    assert _validate_spec_ledger_semantics(good_ledger.replace("`1` directories", "`99` directories"), syn_os) != []
    assert _find_stale_import_route_prescriptions(syn_os) == ["changes/chg-1/tasks.md:1"]

    # Step 7.20 Task 4.1: Cross-section drift controls for coverage matrix and spec ledger
    sec5_drifted_cm = good_cm + "## 5. Hygiene\n- `55 canonical targets` checked.\n"
    assert any("cross-section flake8 target count drift" in e for e in _validate_coverage_matrix_semantics(
        sec5_drifted_cm, inv, 56
    ))
    sec7_drifted_cm = good_cm + "## 7. Register\n- Leaving `99` pure unit tests.\n"
    assert any("cross-section pure unit test count drift" in e for e in _validate_coverage_matrix_semantics(
        sec7_drifted_cm, inv, 56
    ))
    plain_drifted_ledger = good_ledger + "- Passing (`99` items including active changes).\n"
    assert any("plain total items drift" in e for e in _validate_spec_ledger_semantics(plain_drifted_ledger, syn_os))
    post_ok_ledger = (
        good_ledger
        + "- Passing (`2` post-archive items = `1` canonical specs + `1` queued active changes).\n"
        + "## 2. Separated\n| 1 | m-a |\n| 2 | a-a |\n## 3. End\n"
    )
    assert _validate_spec_ledger_semantics(post_ok_ledger, syn_os) == []
    assert any(
        "Section 2 row count drift" in e
        for e in _validate_spec_ledger_semantics(post_ok_ledger.replace("| 2 | a-a |\n", ""), syn_os)
    )
    assert any(
        "live OpenSpec total drift" in e
        for e in _validate_spec_ledger_semantics(
            post_ok_ledger.replace("`2` post-archive items", "`3` post-archive items").replace(
                "`1` queued active changes", "`2` queued active changes"
            ),
            syn_os,
        )
    )
