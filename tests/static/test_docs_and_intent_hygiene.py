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
