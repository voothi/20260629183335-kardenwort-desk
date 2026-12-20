"""Pure domain contracts for TSV imports (F3), logical TSV streaming (F8), and companion matching (F4)."""
from __future__ import annotations

import csv
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

import kardenwort_bundle_contracts as bundle_contracts


ZERO_ZID_SENTINEL = "00000000000000"
_LEADING_ZID_RE = re.compile(r"^(\d{14})")
_BCP47_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_](?:[A-Za-z]{2,4}|\d{3}))*$")

_BASE_ROLE_SYNONYMS: Dict[str, Tuple[str, ...]] = {
    "token_order": ("tokenorder", "token_order"),
    "session_zid": ("session_zid", "sessionzid"),
    "sentence_index": ("sentencesourceindex",),
    "sentence_source": ("sentencesource",),
    "sentence_destination": ("sentencedestination",),
    "sentence_destination2": ("sentencedestination2",),
    "lemma": ("wordsource", "lemma"),
    "word_translation": ("worddestination", "word_destination", "word_translation"),
    "selected": ("deskselected", "selected"),
}
_BASE_ALIAS_TO_ROLE: Dict[str, str] = {
    name: role_key
    for role_key, names in _BASE_ROLE_SYNONYMS.items()
    for name in names
}


class TsvContractError(ValueError):
    """Structured pure-core error for TSV ingestion, identity, streaming, and companion contracts."""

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


# ---------------------------------------------------------------------------
# Import Session Identity Resolution (F3)
# ---------------------------------------------------------------------------
def _pure_basename(name_or_path: Any) -> str:
    if name_or_path is None:
        return ""
    raw = str(name_or_path).replace("\\", "/")
    return raw.rsplit("/", 1)[-1]


def extract_filename_zid(filename: Any, *, reject_sentinel: bool = True) -> Optional[str]:
    """Extract leading 14-digit ZID from a filename; never silently return the all-zero sentinel."""
    base = _pure_basename(filename)
    if not base:
        return None
    match = _LEADING_ZID_RE.match(base)
    if not match:
        return None
    candidate = match.group(1)
    if candidate == ZERO_ZID_SENTINEL:
        if reject_sentinel:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Invalid sentinel ZID '{ZERO_ZID_SENTINEL}' in filename '{base}'.",
            )
        return None
    return candidate


def validate_explicit_import_zid(raw: Any, *, field_name: str) -> Optional[str]:
    """Validate an explicit session_zid/zid parameter for HTTP or bundle import."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Field '{field_name}' must be a non-empty string.",
        )
    cleaned = raw.strip()
    if not cleaned or cleaned == ZERO_ZID_SENTINEL or cleaned != raw:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Invalid '{field_name}' value '{raw}' for TSV import.",
        )
    return cleaned


def _collect_distinct_explicit_zids(fields: Sequence[Tuple[str, Any]]) -> Optional[str]:
    resolved: List[str] = []
    for field_name, raw_val in fields:
        val = validate_explicit_import_zid(raw_val, field_name=field_name)
        if val is not None:
            resolved.append(val)
    unique = set(resolved)
    if len(unique) > 1:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            "Conflicting session_zid/zid values supplied for TSV import.",
        )
    return resolved[0] if resolved else None


def validate_optional_string_param(raw: Any, *, field_name: str) -> Optional[str]:
    """Validate an optional string import parameter without coercing non-string values."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Field '{field_name}' must be a string.",
        )
    return raw.strip() or None


def _collect_distinct_filename_zids(fields: Sequence[Tuple[str, Any]]) -> Optional[str]:
    resolved: List[str] = []
    for field_name, raw_val in fields:
        cleaned = validate_optional_string_param(raw_val, field_name=field_name)
        fname_zid = extract_filename_zid(cleaned, reject_sentinel=True)
        if fname_zid is not None:
            resolved.append(fname_zid)
    if len(set(resolved)) > 1:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            "Conflicting filename ZID values supplied for TSV import.",
        )
    return resolved[0] if resolved else None


def resolve_import_identity(
    *,
    query_session_zid: Any = None,
    query_zid: Any = None,
    body_session_zid: Any = None,
    body_zid: Any = None,
    filename: Any = None,
    query_filename: Any = None,
    body_filename: Any = None,
) -> Tuple[Optional[str], bool]:
    """Resolve explicit and filename import identity once; reject contradictions and sentinels."""
    explicit_zid = _collect_distinct_explicit_zids(
        (
            ("query.session_zid", query_session_zid),
            ("query.zid", query_zid),
            ("body.session_zid", body_session_zid),
            ("body.zid", body_zid),
        )
    )
    fname_zid = _collect_distinct_filename_zids(
        (
            ("filename", filename),
            ("query.filename", query_filename),
            ("body.filename", body_filename),
        )
    )
    if explicit_zid and fname_zid and explicit_zid != fname_zid:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Conflicting explicit session_zid '{explicit_zid}' and filename ZID '{fname_zid}'.",
        )
    chosen = explicit_zid or fname_zid
    return chosen, (chosen is not None)


def format_import_conflict_message(
    session_zid: str,
    *,
    deleted_at: Any = None,
    synthesized_project_id: Any = None,
) -> str:
    """Build a safe, non-leaking HTTP 409 conflict diagnostic for an existing session identity."""
    if deleted_at is not None:
        return f"Import conflict: session '{session_zid}' already exists in Trash."
    if synthesized_project_id is not None:
        return f"Import conflict: session '{session_zid}' belongs to a synthesized project session."
    return f"Import conflict: session '{session_zid}' already exists."


# ---------------------------------------------------------------------------
# Strict UTF-8 & Logical Quoted TSV Stream Parsing / Serialization (F8)
# ---------------------------------------------------------------------------
def decode_strict_utf8(
    raw_bytes: bytes,
    *,
    label: str = "TSV payload",
    error_code: str = "INVALID_PAYLOAD",
) -> str:
    """Decode raw bytes strictly as UTF-8 without replacement characters."""
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as err:
        raise TsvContractError(
            error_code,
            f"Invalid UTF-8 byte sequence in {label} at byte offset {err.start}.",
        ) from err


def strip_leading_utf8_bom(text: str) -> str:
    """Strip a single leading UTF-8 BOM only at index 0."""
    return text[1:] if text.startswith("\ufeff") else text


def _next_line_span(text: str, pos: int) -> Tuple[str, int]:
    nl_idx = text.find("\n", pos)
    if nl_idx == -1:
        raw_line = text[pos:]
        next_pos = len(text)
    else:
        raw_line = text[pos:nl_idx]
        next_pos = nl_idx + 1
    clean_line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
    return clean_line, next_pos


def split_leading_tsv_metadata(text: str) -> Tuple[List[str], str]:
    """Strip optional UTF-8 BOM and consume leading '#' comments / blank lines only before records."""
    cleaned = strip_leading_utf8_bom(text)
    comments: List[str] = []
    pos = 0
    total = len(cleaned)
    while pos < total:
        line_clean, next_pos = _next_line_span(cleaned, pos)
        if line_clean == "":
            pos = next_pos
            continue
        if line_clean.startswith("#"):
            comments.append(line_clean)
            pos = next_pos
            continue
        return comments, cleaned[pos:]
    return comments, ""


def normalize_tsv_text_input(source: Union[str, Sequence[str]]) -> str:
    """Convert raw TSV string or line sequence into a continuous stream preserving record newlines."""
    if isinstance(source, str):
        return source
    lines = [str(line) for line in source]
    if any(line.endswith("\n") or line.endswith("\r") for line in lines):
        return "".join(lines)
    return "\n".join(lines)


def _read_logical_rows(body: str) -> List[List[str]]:
    if not body:
        return []
    reader = csv.reader(body.splitlines(keepends=True), delimiter="\t", strict=True)
    rows: List[List[str]] = []
    try:
        for row in reader:
            if row:
                rows.append(row)
    except csv.Error as err:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Malformed TSV quoting or record structure: {err}",
        ) from err
    return rows


def parse_logical_tsv_stream(
    source: Union[str, Sequence[str]],
) -> Tuple[List[str], List[str], List[List[str]]]:
    """Parse a continuous TSV stream into (comments, headers, data_rows) preserving quoted multiline fields."""
    raw_text = normalize_tsv_text_input(source)
    comments, body = split_leading_tsv_metadata(raw_text)
    rows = _read_logical_rows(body)
    if not rows:
        return comments, [], []
    return comments, rows[0], rows[1:]


def _quote_tsv_cell(cell: Any) -> str:
    text = "" if cell is None else str(cell)
    if "\t" in text or "\n" in text or "\r" in text or '"' in text:
        return '"' + text.replace('"', '""') + '"'
    return text


def _format_tsv_row(cells: Sequence[Any]) -> str:
    return "\t".join(_quote_tsv_cell(cell) for cell in cells)


def serialize_logical_tsv(
    comments: Sequence[str],
    headers: Sequence[str],
    data_rows: Sequence[Sequence[Any]],
) -> str:
    """Serialize comments, headers, and rows using RFC-4180-compatible TSV quoting preserving embedded newlines."""
    lines: List[str] = [f"{comment}\n" for comment in comments]
    if headers:
        lines.append(_format_tsv_row(headers) + "\n")
    for row in data_rows:
        lines.append(_format_tsv_row(row) + "\n")
    return "".join(lines)


def _register_custom_role_alias(
    alias_to_role: Dict[str, str],
    role_key: str,
    col_name: Any,
) -> None:
    if role_key not in _BASE_ROLE_SYNONYMS or not col_name:
        return
    col_norm = str(col_name).strip().lower()
    if col_norm and col_norm not in alias_to_role:
        alias_to_role[col_norm] = role_key


def _build_role_synonym_map(role_fields: Mapping[str, str]) -> Dict[str, str]:
    alias_to_role: Dict[str, str] = dict(_BASE_ALIAS_TO_ROLE)
    for role_key, col_name in (role_fields or {}).items():
        _register_custom_role_alias(alias_to_role, role_key, col_name)
    return alias_to_role


def _check_header_duplicates(headers: Sequence[str], role_fields: Mapping[str, str]) -> None:
    seen_lower: Set[str] = set()
    seen_roles: Dict[str, str] = {}
    alias_to_role = _build_role_synonym_map(role_fields)
    for raw_header in headers:
        norm = str(raw_header).strip().lower()
        if not norm:
            raise TsvContractError("INVALID_PAYLOAD", "TSV header row contains an empty column name.")
        if norm in seen_lower:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Duplicate TSV header column '{raw_header}'.",
            )
        seen_lower.add(norm)
        role_key = alias_to_role.get(norm)
        if role_key:
            prev = seen_roles.get(role_key)
            if prev is not None:
                raise TsvContractError(
                    "INVALID_PAYLOAD",
                    f"Duplicate mapped TSV headers '{prev}' and '{raw_header}' for role '{role_key}'.",
                )
            seen_roles[role_key] = str(raw_header)


def validate_tsv_headers_and_rows(
    headers: Sequence[str],
    data_rows: Sequence[Sequence[str]],
    *,
    role_fields: Mapping[str, str],
) -> None:
    """Validate unique mapped headers and bounded record widths before bundle extraction."""
    if not headers:
        raise TsvContractError("INVALID_PAYLOAD", "TSV input is missing a header row.")
    _check_header_duplicates(headers, role_fields)
    col_count = len(headers)
    for idx, row in enumerate(data_rows):
        if len(row) > col_count:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"TSV data row {idx + 1} has {len(row)} columns, exceeding {col_count} headers.",
            )


def _group_legacy_sentence_sources(sentence_sources: Sequence[str]) -> List[int]:
    raw_map: Dict[str, int] = {}
    resolved: List[int] = []
    for src in sentence_sources:
        if not src:
            resolved.append(1)
            continue
        if src not in raw_map:
            raw_map[src] = len(raw_map) + 1
        resolved.append(raw_map[src])
    return resolved


def _parse_optional_sentence_indices(
    raw_indices: Sequence[str],
    *,
    session_zid: str,
) -> List[Optional[int]]:
    parsed: List[Optional[int]] = []
    for raw in raw_indices:
        cleaned = str(raw).strip() if raw is not None else ""
        if not cleaned:
            parsed.append(None)
            continue
        try:
            parsed.append(
                bundle_contracts.parse_strict_coord_int(
                    cleaned, minimum=0, label="SentenceSourceIndex", session_zid=session_zid
                )
            )
        except bundle_contracts.BundleContractError as err:
            raise TsvContractError("INVALID_PAYLOAD", err.message) from err
    return parsed


def _normalize_explicit_sentence_indices(
    parsed: Sequence[Optional[int]],
    *,
    session_zid: str,
) -> List[int]:
    if any(val is None for val in parsed):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Missing SentenceSourceIndex in TSV with explicit sentence coordinates for session '{session_zid}'.",
        )
    concrete = [int(val) for val in parsed if val is not None]
    shift = 1 if min(concrete) == 0 else 0
    return [val + shift for val in concrete]


def resolve_tsv_sentence_indices(
    raw_indices: Sequence[str],
    sentence_sources: Sequence[str],
    *,
    session_zid: str,
    has_sent_idx_col: bool,
) -> List[int]:
    """Resolve explicit or legacy TSV sentence indices strictly without silently coercing invalid values."""
    if not has_sent_idx_col:
        return _group_legacy_sentence_sources(sentence_sources)
    parsed = _parse_optional_sentence_indices(raw_indices, session_zid=session_zid)
    if not any(val is not None for val in parsed):
        return _group_legacy_sentence_sources(sentence_sources)
    return _normalize_explicit_sentence_indices(parsed, session_zid=session_zid)


# ---------------------------------------------------------------------------
# Identity-Bound Companion Source Selection & Validation (F4)
# ---------------------------------------------------------------------------
def _extract_lang_suffix_from_name(filename: str) -> Optional[str]:
    base = _pure_basename(filename)
    dot = base.rfind(".")
    stem = base[:dot] if dot > 0 else base
    parts = stem.split(".")
    if len(parts) > 1 and _BCP47_LANG_RE.fullmatch(parts[-1]):
        return parts[-1]
    return None


def _is_translation_sidecar_name(txt_name: str, source_lang: str, target_lang: str) -> bool:
    t_lang = target_lang.strip().lower()
    s_lang = source_lang.strip().lower()
    if not t_lang or t_lang == s_lang:
        return False
    cand_lang = _extract_lang_suffix_from_name(txt_name)
    return bool(cand_lang and cand_lang.lower() == t_lang)


def _match_rank_candidates(
    expected_name: str,
    dir_txt_names: Sequence[str],
    *,
    source_lang: str,
    target_lang: str,
) -> Optional[str]:
    expected_lower = expected_name.lower()
    matches = [
        name
        for name in dir_txt_names
        if name.lower() == expected_lower
        and not _is_translation_sidecar_name(name, source_lang, target_lang)
    ]
    if len(matches) > 1:
        raise TsvContractError(
            "INVALID_STATE",
            f"Ambiguous companion source files matching '{expected_name}': {sorted(matches)}",
        )
    return matches[0] if matches else None


def _companion_rank_targets(tsv_name: str, zid: str, slug: str, source_lang: str) -> List[Tuple[str, str]]:
    base = _pure_basename(tsv_name)
    stem = base[:-4] if base.lower().endswith(".tsv") else base
    exact_name = f"{stem}.txt"
    targets: List[Tuple[str, str]] = [(exact_name, "companion_exact")]
    if source_lang:
        unsuf_name = f"{zid}-{slug}.txt" if slug else f"{zid}.txt"
        if unsuf_name.lower() != exact_name.lower():
            targets.append((unsuf_name, "companion_unsuffixed"))
    return targets


def select_companion_source_txt(
    tsv_name: str,
    *,
    zid: str,
    slug: str,
    source_lang: str,
    target_lang: str,
    dir_txt_names: Sequence[str],
) -> Tuple[Optional[str], Optional[str]]:
    """Select exact stem first, then matching unsuffixed slug/ZID; never fall back to ZID prefix globbing."""
    for expected_name, origin in _companion_rank_targets(tsv_name, zid, slug, source_lang):
        matched = _match_rank_candidates(
            expected_name,
            dir_txt_names,
            source_lang=source_lang,
            target_lang=target_lang,
        )
        if matched is not None:
            return matched, origin
    return None, None


def validate_companion_source_text(
    raw_bytes: bytes,
    *,
    filename: str,
    has_nonempty_sentences: bool,
) -> str:
    """Strictly decode a selected companion source text and reject empty text for non-empty sessions."""
    text = strip_leading_utf8_bom(
        decode_strict_utf8(raw_bytes, label=f"companion source '{filename}'", error_code="INVALID_STATE")
    )
    if has_nonempty_sentences and not text.strip():
        raise TsvContractError(
            "INVALID_STATE",
            f"Companion source text '{filename}' is empty for a non-empty session.",
        )
    return text


def reconstruct_migration_source_text(
    sentences: Sequence[Mapping[str, Any]],
    *,
    filename: str,
) -> str:
    """Reconstruct source_raw_text strictly from complete ordered sentence_source facts."""
    ordered = sorted(sentences, key=lambda rec: int(rec.get("sentence_index", 0)))
    if not ordered:
        raise TsvContractError(
            "INVALID_STATE",
            f"Cannot reconstruct source text for '{filename}': no sentence records present.",
        )
    parts: List[str] = []
    for rec in ordered:
        src = str(rec.get("sentence_source") or "")
        if not src.strip():
            raise TsvContractError(
                "INVALID_STATE",
                f"Cannot reconstruct source text for '{filename}': missing sentence_source at "
                f"sentence_index {rec.get('sentence_index')}.",
            )
        parts.append(src)
    return "\n".join(parts)
