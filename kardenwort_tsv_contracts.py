"""Pure domain contracts for TSV transport, header planning, metadata binding, and companion matching.

External editing behavior for versioned Desk TSV downloads:
- Authenticated Desk downloads prepend a single leading comment line beginning with
  ``# kardenwort-desk-tsv-meta:`` containing a bounded UTF-8 JSON envelope (version 3)
  bound to the ordered headers, row count, sentence inventory, exact occurrence
  coordinates, and per-row SHA-256 checksums.
- The 92 study columns and external study exports are left completely unchanged.
- Modifying headers, cells, row order, or metadata while keeping the metadata line
  fails closed with HTTP 400 ``INVALID_PAYLOAD`` so accidental drift cannot import.
- To intentionally edit a downloaded TSV in an external tool and re-import it,
  remove the leading ``# kardenwort-desk-tsv-meta:`` line so the file enters the
  legacy import path (reported with ``identity_mode='legacy_inferred'`` and an
  explicit loss warning when coordinates are absent, or ``exact_explicit_columns``
  when explicit ``TokenOrder`` and ``SentenceSourceIndex`` columns are supplied).
"""
from __future__ import annotations

import csv
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union

import kardenwort_bundle_contracts as bundle_contracts
from kardenwort_grammar import GENDER_CODE_MAP
from kardenwort_translation_validation import is_stored_translation_failure


ZERO_ZID_SENTINEL = "00000000000000"
DESK_TSV_META_PREFIX = "# kardenwort-desk-tsv-meta:"
DESK_TSV_META_VERSION_V1 = 1
DESK_TSV_META_VERSION_V2 = 2
DESK_TSV_META_VERSION_V3 = 3
DESK_TSV_META_VERSION_V4 = 4
DESK_TSV_META_VERSION = DESK_TSV_META_VERSION_V3
OVERVIEW_SELECTIONS_MODE_EXACT = "exact_metadata"
OVERVIEW_SELECTIONS_MODE_UNAVAILABLE = "unavailable"
TRANSFER_QUALITY_EXACT_V3 = "exact_v3"
TRANSFER_QUALITY_EXACT_V4 = "exact_v4"
TRANSFER_QUALITY_HISTORICAL_V2 = "historical_v2_partial"
TRANSFER_QUALITY_HISTORICAL_V1 = "historical_v1_partial"
TRANSFER_QUALITY_LEGACY_UNVERSIONED = "legacy_unversioned_partial"
LEGACY_OVERVIEW_UNAVAILABLE_WARNING = (
    "Legacy TSV import without version 2 Desk metadata: "
    "Overview-only selection history is unavailable in this file."
)
LEGACY_PARTIAL_FACTS_WARNING = (
    "Historical TSV import without version 3 Desk metadata: "
    "omitted relational word facts and original header role bindings are not self-described in this file."
)
LEGACY_AMBIGUOUS_MAPPING_WARNING = (
    "Historical TSV contains custom non-canonical headers preserved as extras; "
    "supply a verified original mapping through an owner-controlled local legacy workflow "
    "to reinterpret historical custom roles."
)
MAX_DESK_TSV_META_BYTES = 2 * 1024 * 1024
MAX_DESK_TSV_PAYLOAD_BYTES = 10 * 1024 * 1024
MAX_DESK_TSV_ROWS = 200_000
MAX_LEGACY_EVIDENCE_KEY_CHARS = 128
MAX_LEGACY_EVIDENCE_VALUE_CHARS = 4096
MAX_LEGACY_EVIDENCE_PER_ROW = 32
MAX_LEGACY_EVIDENCE_TOTAL = 4096
MAX_V3_FACT_TEXT_CHARS = 65536

FORBIDDEN_HTTP_IMPORT_PATH_KEYS: FrozenSet[str] = frozenset({
    "path",
    "file_path",
    "filepath",
    "tsv_path",
    "mapping_file",
    "anki_mapping_file",
    "legacy_mapping_file",
    "legacy_mapping_path",
})

V3_WORD_FACT_FIELDS: Tuple[str, ...] = (
    "inflected_form",
    "pos",
    "morphology",
    "ipa",
    "gender",
    "word_destination",
    "word_destination_inflected",
    "selected",
    "leitner_box",
    "leitner_due",
    "deck",
    "classification_oxford",
    "classification_goethe",
)
V3_BINDING_KINDS: FrozenSet[str] = frozenset({
    "relational",
    "derived_context",
    "secondary_form",
    "extra",
})
_V3_ROLE_TO_PLAN_ROLE: Dict[str, str] = {
    "token_order": "token_order",
    "sentence_index": "sentence_index",
    "sentence_source": "sentence_source",
    "sentence_source_ipa": "sentence_source_ipa",
    "sentence_source_audio": "sentence_source_audio",
    "sentence_destination": "sentence_destination",
    "sentence_destination2": "sentence_destination2",
    "text_provenance": "text_provenance",
    "quotation": "quotation",
    "lemma": "lemma",
    "inflected_form": "inflected",
    "pos": "pos",
    "morphology": "morphology",
    "ipa": "ipa",
    "gender": "gender",
    "word_destination": "word_translation",
    "word_destination_inflected": "word_destination_inflected",
    "selected": "selected",
    "leitner_box": "leitner_box",
    "leitner_due": "leitner_due",
    "deck": "deck",
    "classification_oxford": "classification_oxford",
    "classification_goethe": "classification_goethe",
    "word_provenance": "word_provenance",
}
_PLAN_ROLE_TO_V3_ROLE: Dict[str, str] = {v: k for k, v in _V3_ROLE_TO_PLAN_ROLE.items()}
V3_RELATIONAL_ROLES: FrozenSet[str] = frozenset(_V3_ROLE_TO_PLAN_ROLE.keys())
V3_SECONDARY_FORM_ROLES: FrozenSet[str] = frozenset({
    "word_source_2",
    "word_source_inflected_form_2",
})
_V3_SECONDARY_CANONICAL_HEADERS: Dict[str, str] = {
    "wordsource2": "word_source_2",
    "wordsourceinflectedform2": "word_source_inflected_form_2",
}
V3_VALID_GENDER_CODES: FrozenSet[str] = frozenset(GENDER_CODE_MAP.values())
_V3_SENTENCE_DEST_ROLES: FrozenSet[str] = frozenset({"sentence_destination", "sentence_destination2"})
_V3_NULLABLE_TEXT_INDICES: FrozenSet[int] = frozenset({0, 1, 2, 3, 9, 10, 11, 12})
_V3_TRANSLATION_INDICES: FrozenSet[int] = frozenset({5, 6})
_V3_SENTENCE_ROLES: FrozenSet[str] = frozenset({
    "sentence_source",
    "sentence_destination",
    "sentence_destination2",
    "sentence_source_ipa",
    "sentence_source_audio",
    "text_provenance",
})

LEGACY_EVIDENCE_KINDS: FrozenSet[str] = frozenset({
    "role_alias",
    "padded_header",
    "conflict_alias",
})
FORBIDDEN_LEGACY_EVIDENCE_KEYS: FrozenSet[str] = frozenset({
    "session_zid",
    "sessionzid",
    "zid",
    "word_id",
    "wordid",
    "id",
    "path",
    "db_path",
    "tsv_path",
    "command",
    "cmd",
    "exec",
    "executable",
    "extra_fields",
    "extrafields",
    "occurrence_data",
    "occurrencedata",
})

LEGACY_PADDED_HEADER_WARNING = (
    "Projected legacy padded extra header into canonical column without modifying stored data."
)
LEGACY_ROLE_ALIAS_WARNING = (
    "Preserved historical extra role alias as legacy evidence without modifying authoritative relational fields."
)
LEGACY_CONFLICT_ALIAS_WARNING = (
    "Historical extra alias conflicted with canonical field; authoritative value kept and raw evidence preserved."
)

IDENTITY_MODE_EXACT_METADATA = "exact_metadata"
IDENTITY_MODE_EXACT_EXPLICIT = "exact_explicit_columns"
IDENTITY_MODE_LEGACY_INFERRED = "legacy_inferred"
LEGACY_INFERRED_WARNING = (
    "Legacy TSV import without Desk transport metadata or explicit coordinates: "
    "occurrence coordinates were deterministically inferred and may not preserve "
    "sparse token orders, contractions, or zero-word sentences."
)

_LEADING_ZID_RE = re.compile(r"^(\d{14})")
_STRICT_ZID_RE = re.compile(r"^\d{14}\Z")
_SAFE_SESSION_ZID_RE = re.compile(r"^[0-9A-Za-z_-]{1,128}\Z")
_META_UNSET = object()
_BCP47_LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_](?:[A-Za-z]{2,4}|\d{3}))*$")
_ASCII_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n|$)")
_DESK_META_MARKER_RE = re.compile(r"^#\s*kardenwort-desk-tsv-meta(?:\b|:)")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_BASE_ROLE_SYNONYMS: Dict[str, Tuple[str, ...]] = {
    "word_id": ("word_id", "wordid", "id"),
    "token_order": ("tokenorder", "token_order"),
    "session_zid": ("session_zid", "sessionzid"),
    "sentence_index": ("sentencesourceindex",),
    "sentence_source": ("sentencesource",),
    "sentence_source_ipa": ("sentencesourceipa",),
    "sentence_source_audio": ("sentencesourceaudio",),
    "sentence_destination": ("sentencedestination",),
    "sentence_destination2": ("sentencedestination2",),
    "text_provenance": ("text_provenance", "sentence_provenance"),
    "quotation": ("quotation",),
    "lemma": ("wordsource", "lemma"),
    "inflected": ("wordsourceinflectedform", "inflected_form", "inflectedform"),
    "word_translation": ("worddestination", "word_destination", "word_translation"),
    "word_destination_inflected": ("worddestinationinflectedform", "word_destination_inflected"),
    "selected": ("deskselected", "selected"),
    "pos": ("wordsourcepos", "pos"),
    "gender": ("wordsourcegender", "gender"),
    "ipa": ("wordsourceipa", "ipa"),
    "morphology": ("wordsourcemorphologyai", "morphology", "morphologyai"),
    "leitner_box": ("leitnerbox", "leitner_box"),
    "leitner_due": ("leitnerdue", "leitner_due"),
    "deck": ("deck",),
    "classification_oxford": ("classificationoxford", "classification_oxford"),
    "classification_goethe": ("classificationgoethe", "classification_goethe"),
    "word_provenance": ("word_provenance", "provenance"),
}
_ROLE_KEY_ALIASES: Dict[str, str] = {
    "oxford": "classification_oxford",
    "goethe": "classification_goethe",
    "sentence": "sentence_source",
    "provenance": "word_provenance",
    "sentence_provenance": "text_provenance",
    "word_destination": "word_translation",
}
_BASE_ALIAS_TO_ROLE: Dict[str, str] = {
    name: role_key
    for role_key, names in _BASE_ROLE_SYNONYMS.items()
    for name in names
}

_DERIVED_CONTEXT_COLS: FrozenSet[str] = frozenset({
    "sentencesourcecontextleft",
    "sentencesourcecontextright",
    "sentencedestinationcontextleft",
    "sentencedestinationcontextright",
    "sentencedestination2contextleft",
    "sentencedestination2contextright",
})

_ROLE_RESOLUTION_SPEC: Tuple[Tuple[str, Tuple[str, ...], Tuple[str, ...], Tuple[str, ...]], ...] = (
    ("session_zid", ("session_zid", "sessionzid"), (), ()),
    ("word_id", ("word_id", "wordid", "id"), (), ()),
    ("token_order", ("tokenorder", "token_order"), ("token_order",), ()),
    ("sentence_index", ("sentencesourceindex",), ("sentence_index",), ()),
    ("sentence_source", ("sentencesource",), ("sentence_source", "sentence"), ()),
    ("sentence_source_ipa", ("sentencesourceipa",), ("sentence_source_ipa",), ()),
    ("sentence_source_audio", ("sentencesourceaudio",), ("sentence_source_audio",), ()),
    ("text_provenance", ("text_provenance", "sentence_provenance"), ("text_provenance", "sentence_provenance"), ()),
    ("quotation", ("quotation",), ("quotation",), ()),
    ("lemma", ("wordsource",), ("lemma",), ("lemma",)),
    ("inflected", ("wordsourceinflectedform",), ("inflected",), ("inflected_form", "inflectedform")),
    (
        "word_translation",
        ("worddestination",),
        ("word_translation", "word_destination"),
        ("word_destination", "word_translation"),
    ),
    (
        "word_destination_inflected",
        ("worddestinationinflectedform",),
        ("word_destination_inflected",),
        ("word_destination_inflected",),
    ),
    ("selected", ("deskselected",), ("selected",), ("selected",)),
    ("pos", ("wordsourcepos",), ("pos",), ("pos",)),
    ("gender", ("wordsourcegender",), ("gender",), ("gender",)),
    ("morphology", ("wordsourcemorphologyai",), ("morphology",), ("morphology", "morphologyai")),
    ("ipa", ("wordsourceipa",), ("ipa",), ("ipa",)),
    ("leitner_box", ("leitnerbox",), ("leitner_box",), ("leitner_box",)),
    ("leitner_due", ("leitnerdue",), ("leitner_due",), ("leitner_due",)),
    ("deck", ("deck",), ("deck",), ()),
    (
        "classification_oxford",
        ("classificationoxford",),
        ("oxford", "classification_oxford"),
        ("classification_oxford",),
    ),
    (
        "classification_goethe",
        ("classificationgoethe",),
        ("goethe", "classification_goethe"),
        ("classification_goethe",),
    ),
    ("word_provenance", ("word_provenance", "provenance"), ("word_provenance", "provenance"), ()),
)

_META_TOP_KEYS: FrozenSet[str] = frozenset({
    "version",
    "headers_sha256",
    "row_count",
    "session",
    "sentences",
    "rows",
})
_META_V1_TOP_KEYS: FrozenSet[str] = _META_TOP_KEYS
_META_V2_REQUIRED_TOP_KEYS: FrozenSet[str] = _META_TOP_KEYS | frozenset({"overview_selections"})
_META_V2_ALLOWED_TOP_KEYS: FrozenSet[str] = _META_V2_REQUIRED_TOP_KEYS | frozenset({"legacy_evidence"})
_META_V3_REQUIRED_TOP_KEYS: FrozenSet[str] = _META_V2_REQUIRED_TOP_KEYS | frozenset({
    "header_bindings",
    "word_facts",
    "facts_sha256",
})
_META_V3_ALLOWED_TOP_KEYS: FrozenSet[str] = _META_V3_REQUIRED_TOP_KEYS | frozenset({"legacy_evidence"})
_META_V4_REQUIRED_TOP_KEYS: FrozenSet[str] = _META_V3_REQUIRED_TOP_KEYS | frozenset({
    "overview_members",
    "overview_members_sha256",
})
_META_V4_ALLOWED_TOP_KEYS: FrozenSet[str] = _META_V4_REQUIRED_TOP_KEYS | frozenset({"legacy_evidence"})
_META_ROOT_KEY_SPECS: Dict[int, Tuple[FrozenSet[str], FrozenSet[str]]] = {
    DESK_TSV_META_VERSION_V1: (_META_V1_TOP_KEYS, _META_V1_TOP_KEYS),
    DESK_TSV_META_VERSION_V2: (_META_V2_ALLOWED_TOP_KEYS, _META_V2_REQUIRED_TOP_KEYS),
    DESK_TSV_META_VERSION_V3: (_META_V3_ALLOWED_TOP_KEYS, _META_V3_REQUIRED_TOP_KEYS),
    DESK_TSV_META_VERSION_V4: (_META_V4_ALLOWED_TOP_KEYS, _META_V4_REQUIRED_TOP_KEYS),
}
_META_V3_BINDING_KEYS: FrozenSet[str] = frozenset({"index", "header", "kind", "role"})
_META_OVERVIEW_KEYS: FrozenSet[str] = frozenset({
    "sentence_index",
    "token_order",
    "constituents_sha256",
})
_META_V4_OVERVIEW_KEYS: FrozenSet[str] = _META_OVERVIEW_KEYS | frozenset({"scope"})
_META_V4_OVERVIEW_SCOPES: FrozenSet[str] = frozenset({"whole", "partial"})
_META_V4_OVERVIEW_MEMBER_KEYS: FrozenSet[str] = frozenset({
    "sentence_index",
    "token_order",
    "target_lemmas",
    "subset_sha256",
})
_META_LEGACY_EVIDENCE_KEYS: FrozenSet[str] = frozenset({
    "ordinal",
    "key",
    "value",
    "target",
    "kind",
    "row_sha256",
})
_META_SESSION_KEYS: FrozenSet[str] = frozenset({
    "slug",
    "source_language",
    "target_language",
    "text_mode",
    "source_raw_text",
})
_META_SENTENCE_KEYS: FrozenSet[str] = frozenset({
    "sentence_index",
    "sentence_source",
    "sentence_destination",
    "sentence_destination2",
    "sentence_source_ipa",
    "sentence_source_audio",
    "text_provenance",
})
_META_SENTENCE_OPTIONAL_KEYS: Tuple[str, ...] = (
    "sentence_destination",
    "sentence_destination2",
    "sentence_source_ipa",
    "sentence_source_audio",
    "text_provenance",
)
_META_ROW_REQUIRED_KEYS: FrozenSet[str] = frozenset({
    "ordinal",
    "sentence_index",
    "token_order",
    "quotation",
    "lemma",
    "row_sha256",
})
_META_ROW_ALLOWED_KEYS: FrozenSet[str] = _META_ROW_REQUIRED_KEYS | frozenset({
    "word_provenance",
    "explicit_extra_keys",
})
_META_SENT_VISIBLE_PAIRS: Tuple[Tuple[str, str], ...] = (
    ("sentence_source", "sentence_source"),
    ("sentence_destination", "sentence_destination"),
    ("sentence_destination2", "sentence_destination2"),
    ("sentence_source_ipa", "sentence_source_ipa"),
    ("sentence_source_audio", "sentence_source_audio"),
    ("text_provenance", "text_provenance"),
)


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


@dataclass(frozen=True)
class TsvHeaderPlan:
    """Canonical normalized header plan resolving roles, aliases, and consumed columns once."""

    raw_headers: Tuple[str, ...]
    clean_headers: Tuple[str, ...]
    norm_headers: Tuple[str, ...]
    index_by_norm: Mapping[str, int]
    role_indices: Mapping[str, int]
    consumed_indices: FrozenSet[int]
    wordsource2_index: Optional[int]
    inflected2_index: Optional[int]

    def col(self, role: str) -> Optional[int]:
        return self.role_indices.get(role)

    def has(self, role: str) -> bool:
        return role in self.role_indices

    def cell(self, row: Sequence[str], role: str) -> str:
        idx = self.role_indices.get(role)
        if idx is None or idx >= len(row):
            return ""
        val = row[idx]
        return "" if val is None else str(val)


def bounded_diag(value: Any, max_len: int = 48) -> str:
    """Format an untrusted value into a bounded diagnostic snippet."""
    raw = repr(value)
    if len(raw) <= max_len:
        return raw
    return f"{raw[:max_len]}... ({len(raw)} chars)"


def _pure_basename(name_or_path: Any) -> str:
    if name_or_path is None:
        return ""
    raw = str(name_or_path).replace("\\", "/")
    return raw.rsplit("/", 1)[-1]


# ---------------------------------------------------------------------------
# Import Session Identity & Query Multiplicity Resolution (F3/F5)
# ---------------------------------------------------------------------------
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
                f"Invalid sentinel ZID '{ZERO_ZID_SENTINEL}' in filename {bounded_diag(base)}.",
            )
        return None
    return candidate


def validate_strict_14digit_zid(raw: Any, *, field_name: str = "zid") -> str:
    """Validate an exact 14-digit non-sentinel session ZID string."""
    if not isinstance(raw, str):
        raise TsvContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a 14-digit session ZID string.")
    if not _STRICT_ZID_RE.match(raw) or raw == ZERO_ZID_SENTINEL:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Invalid 14-digit session ZID '{field_name}' value {bounded_diag(raw)}.",
        )
    return raw


def validate_explicit_import_zid(raw: Any, *, field_name: str) -> Optional[str]:
    """Validate an explicit session_zid/zid parameter for HTTP or bundle import."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Field '{field_name}' must be a non-empty string.",
        )
    if (
        not _SAFE_SESSION_ZID_RE.match(raw)
        or raw == ZERO_ZID_SENTINEL
        or bundle_contracts.is_windows_reserved_device_name(raw)
    ):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Invalid '{field_name}' value {bounded_diag(raw)} for TSV import.",
        )
    return raw


def _collect_distinct_explicit_zids(fields: Sequence[Tuple[str, Any]]) -> Optional[str]:
    resolved: List[str] = []
    for field_name, raw_val in fields:
        val = validate_explicit_import_zid(raw_val, field_name=field_name)
        if val is not None:
            resolved.append(val)
    if len(set(resolved)) > 1:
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


def validate_optional_safe_path_param(raw: Any, *, field_name: str) -> Optional[str]:
    """Validate an optional single-segment path parameter (slug/language) fail-fast."""
    try:
        return bundle_contracts.validate_safe_path_component(raw, field_name=field_name, allow_empty=True)
    except bundle_contracts.BundleContractError as err:
        raise TsvContractError("INVALID_PAYLOAD", err.message) from err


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
    explicit_zid = _collect_distinct_explicit_zids((
        ("query.session_zid", query_session_zid),
        ("query.zid", query_zid),
        ("body.session_zid", body_session_zid),
        ("body.zid", body_zid),
    ))
    fname_zid = _collect_distinct_filename_zids((
        ("filename", filename),
        ("query.filename", query_filename),
        ("body.filename", body_filename),
    ))
    if explicit_zid and fname_zid and explicit_zid != fname_zid:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Conflicting explicit session_zid '{explicit_zid}' and filename ZID '{fname_zid}'.",
        )
    chosen = explicit_zid or fname_zid
    return chosen, (chosen is not None)


def _reduce_query_zid_list(qs: Mapping[str, Sequence[str]], key: str) -> Optional[str]:
    values = list(qs.get(key) or ())
    if not values:
        return None
    validated = [validate_explicit_import_zid(val, field_name=f"query.{key}") for val in values]
    if len(set(validated)) > 1:
        raise TsvContractError("INVALID_PAYLOAD", f"Conflicting repeated query parameter '{key}'.")
    return validated[0]


def _has_blank_in_repeated(cleaned: Sequence[Optional[str]]) -> bool:
    return len(cleaned) > 1 and any(item is None for item in cleaned)


def _first_unique_non_none(cleaned: Sequence[Optional[str]], key: str) -> Optional[str]:
    unique: Set[str] = set()
    for item in cleaned:
        if item is not None:
            unique.add(item)
    if len(unique) > 1:
        raise TsvContractError("INVALID_PAYLOAD", f"Conflicting repeated query parameter '{key}'.")
    return next(iter(unique), None)


def _reduce_query_opt_list(qs: Mapping[str, Sequence[str]], key: str) -> Optional[str]:
    values = list(qs.get(key) or ())
    if not values:
        return None
    cleaned = [validate_optional_string_param(val, field_name=f"query.{key}") for val in values]
    if _has_blank_in_repeated(cleaned):
        raise TsvContractError("INVALID_PAYLOAD", f"Blank value in repeated query parameter '{key}'.")
    return _first_unique_non_none(cleaned, key)


def _reduce_query_safe_path_list(qs: Mapping[str, Sequence[str]], key: str) -> Optional[str]:
    values = list(qs.get(key) or ())
    if not values:
        return None
    cleaned = [validate_optional_safe_path_param(val, field_name=f"query.{key}") for val in values]
    if _has_blank_in_repeated(cleaned):
        raise TsvContractError("INVALID_PAYLOAD", f"Blank value in repeated query parameter '{key}'.")
    return _first_unique_non_none(cleaned, key)


def _reconcile_query_body_scalar(q_val: Optional[str], b_val: Optional[str], key: str) -> Optional[str]:
    if q_val is not None and b_val is not None and q_val != b_val:
        raise TsvContractError("INVALID_PAYLOAD", f"Conflicting query and body values for '{key}'.")
    return b_val if b_val is not None else q_val


def reduce_import_request_params(
    qs: Mapping[str, Sequence[str]],
    *,
    body_session_zid: Any = None,
    body_zid: Any = None,
    body_filename: Any = None,
    body_language: Any = None,
    body_slug: Any = None,
) -> Tuple[Optional[str], bool, Optional[str], Optional[str], Optional[str]]:
    """Collect every query and body import selector and reject multiplicity or contradiction."""
    q_session_zid = _reduce_query_zid_list(qs, "session_zid")
    q_zid = _reduce_query_zid_list(qs, "zid")
    q_filename = _reduce_query_opt_list(qs, "filename")
    q_lang = _reduce_query_safe_path_list(qs, "language")
    q_slug = _reduce_query_safe_path_list(qs, "slug")
    b_filename = validate_optional_string_param(body_filename, field_name="body.filename")
    b_lang = validate_optional_safe_path_param(body_language, field_name="body.language")
    b_slug = validate_optional_safe_path_param(body_slug, field_name="body.slug")
    resolved_zid, is_explicit = resolve_import_identity(
        query_session_zid=q_session_zid,
        query_zid=q_zid,
        body_session_zid=body_session_zid,
        body_zid=body_zid,
        query_filename=q_filename,
        body_filename=b_filename,
    )
    language = _reconcile_query_body_scalar(q_lang, b_lang, "language")
    slug = _reconcile_query_body_scalar(q_slug, b_slug, "slug")
    return resolved_zid, is_explicit, (b_filename or q_filename), language, slug


def _collect_json_tsv_aliases(body: Mapping[str, Any]) -> List[str]:
    present: List[str] = []
    for key in ("tsv_content", "content", "tsv"):
        val = body.get(key)
        if val is None:
            continue
        if not isinstance(val, str):
            raise TsvContractError("INVALID_PAYLOAD", f"'{key}' must be a string.")
        present.append(val)
    return present


def extract_json_tsv_content(body: Mapping[str, Any]) -> str:
    """Extract TSV string from JSON aliases while rejecting non-strings or contradictory duplicates."""
    present = _collect_json_tsv_aliases(body)
    if not present:
        raise TsvContractError("MISSING_FIELD", "Missing 'tsv_content' in payload")
    if len(set(present)) > 1:
        raise TsvContractError("INVALID_PAYLOAD", "Conflicting TSV content aliases supplied in JSON payload.")
    if not present[0]:
        raise TsvContractError("MISSING_FIELD", "Missing 'tsv_content' in payload")
    return present[0]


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
# Strict UTF-8 & Continuous ASCII-Line Logical TSV Reader / Serializer (F5/F8)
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


def _iter_ascii_lines(text: str) -> Iterator[str]:
    """Yield lines split strictly on ASCII CR, LF, or CRLF, preserving Unicode separators as data."""
    for match in _ASCII_LINE_RE.finditer(text):
        chunk = match.group(0)
        if chunk:
            yield chunk


def _strip_ascii_eol(raw_line: str) -> str:
    if raw_line.endswith("\r\n"):
        return raw_line[:-2]
    if raw_line.endswith("\n") or raw_line.endswith("\r"):
        return raw_line[:-1]
    return raw_line


def split_leading_tsv_metadata(text: str) -> Tuple[List[str], str]:
    """Strip optional UTF-8 BOM and consume leading '#' comments / blank lines only before records."""
    cleaned = strip_leading_utf8_bom(text)
    comments: List[str] = []
    pos = 0
    for raw_line in _iter_ascii_lines(cleaned):
        clean_line = _strip_ascii_eol(raw_line)
        if clean_line == "":
            pos += len(raw_line)
            continue
        if clean_line.startswith("#"):
            comments.append(clean_line)
            pos += len(raw_line)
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
    reader = csv.reader(_iter_ascii_lines(body), delimiter="\t", strict=True)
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
    """Parse a continuous TSV stream preserving quoted newlines and Unicode separators."""
    raw_text = normalize_tsv_text_input(source)
    comments, body = split_leading_tsv_metadata(raw_text)
    rows = _read_logical_rows(body)
    if not rows:
        return comments, [], []
    return comments, rows[0], rows[1:]


TSV_WRITE_PURPOSE_WORKING = "working"
TSV_WRITE_PURPOSE_STUDY = "study"
TSV_WRITE_PURPOSE_TRANSFER = "transfer"
VALID_TSV_WRITE_PURPOSES: FrozenSet[str] = frozenset({
    TSV_WRITE_PURPOSE_WORKING,
    TSV_WRITE_PURPOSE_STUDY,
    TSV_WRITE_PURPOSE_TRANSFER,
})
_TSV_QUOTE_CHARS: Tuple[str, ...] = ("\t", "\n", "\r", '"')
_MAPPED_TRANSLATION_ROLES: FrozenSet[str] = frozenset({
    "word_translation",
    "word_destination_inflected",
    "sentence_destination",
    "sentence_destination2",
    "morphology",
    "ipa",
})
_DEFAULT_TRANSLATION_COLS_LOWER: FrozenSet[str] = frozenset({
    "worddestination",
    "worddestinationinflectedform",
    "sentencedestination",
    "sentencedestination2",
    "wordsourcemorphologyai",
    "wordsourceipa",
})


def _quote_tsv_cell(cell: Any, *, quote_leading_hash: bool = False) -> str:
    text = "" if cell is None else str(cell)
    if any(ch in text for ch in _TSV_QUOTE_CHARS) or (quote_leading_hash and text.startswith("#")):
        return '"' + text.replace('"', '""') + '"'
    return text


def _format_tsv_row(cells: Sequence[Any], *, quote_leading_hash: bool = False) -> str:
    if not cells:
        return ""
    first = _quote_tsv_cell(cells[0], quote_leading_hash=quote_leading_hash)
    return "\t".join([first] + [_quote_tsv_cell(cell) for cell in cells[1:]])


def detect_tsv_file_conventions(raw_bytes: bytes) -> Tuple[bool, str]:
    """Detect existing UTF-8 BOM and ASCII line-ending convention ('\\r\\n' vs '\\n')."""
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    lf_pos = raw_bytes.find(b"\n")
    if lf_pos > 0 and raw_bytes[lf_pos - 1 : lf_pos] == b"\r":
        return has_bom, "\r\n"
    return has_bom, "\n"


def serialize_logical_tsv(
    comments: Sequence[str],
    headers: Sequence[str],
    data_rows: Sequence[Sequence[Any]],
    *,
    line_ending: str = "\n",
    include_bom: bool = False,
) -> str:
    """Serialize comments, headers, and rows using lossless RFC-4180-compatible TSV quoting."""
    eol = "\r\n" if line_ending == "\r\n" else "\n"
    lines: List[str] = [f"{comment}{eol}" for comment in comments]
    if headers:
        lines.append(_format_tsv_row(headers, quote_leading_hash=True) + eol)
    quote_row_hash = not headers
    for row in data_rows:
        lines.append(_format_tsv_row(row, quote_leading_hash=quote_row_hash) + eol)
    body = "".join(lines)
    return ("\ufeff" + body) if include_bom else body


def _flatten_study_cell(cell: Any) -> str:
    text = "" if cell is None else str(cell)
    return text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _norm_mapped_role(raw_role: Any) -> str:
    clean = str(raw_role or "").strip().lower()
    return _ROLE_KEY_ALIASES.get(clean, clean)


def _mapping_col_role_pairs(mapping: Any) -> Sequence[Tuple[Any, Any]]:
    if mapping is None:
        return ()
    if hasattr(mapping, "has_section") and mapping.has_section("desk_columns"):
        return tuple(mapping.items("desk_columns"))
    if isinstance(mapping, Mapping):
        return tuple((col, role) for role, col in mapping.items() if col)
    return ()


def _extract_mapped_translation_cols(mapping: Any) -> Set[str]:
    return {
        str(col).strip().lower()
        for col, role in _mapping_col_role_pairs(mapping)
        if _norm_mapped_role(role) in _MAPPED_TRANSLATION_ROLES
    }


def resolve_translation_column_indices(
    headers: Sequence[str],
    mapping: Optional[Any] = None,
) -> FrozenSet[int]:
    """Return 0-based column indices mapped to translation/enrichment roles only."""
    target_names = _extract_mapped_translation_cols(mapping) | _DEFAULT_TRANSLATION_COLS_LOWER
    return frozenset(idx for idx, h in enumerate(headers) if str(h or "").strip().lower() in target_names)


def _sanitize_single_row_translations(
    row: Sequence[Any],
    translation_indices: FrozenSet[int],
) -> List[str]:
    out: List[str] = []
    for idx, cell in enumerate(row):
        text = "" if cell is None else str(cell)
        if idx in translation_indices and is_stored_translation_failure(text):
            out.append("")
        else:
            out.append(text)
    return out


def sanitize_mapped_translation_cells(
    headers: Sequence[str],
    data_rows: Sequence[Sequence[Any]],
    *,
    mapping: Optional[Any] = None,
) -> List[List[str]]:
    """Strip recognized stored translation failure markers strictly from mapped translation columns."""
    trans_indices = resolve_translation_column_indices(headers, mapping=mapping)
    return [_sanitize_single_row_translations(row, trans_indices) for row in data_rows]


def _normalize_study_rows(
    headers: Sequence[str],
    data_rows: Sequence[Sequence[Any]],
    mapping: Optional[Any],
    sanitize_translations: bool,
) -> List[List[str]]:
    if sanitize_translations:
        return sanitize_mapped_translation_cells(headers, data_rows, mapping=mapping)
    return [[("" if cell is None else str(cell)) for cell in row] for row in data_rows]


def _format_flattened_study_row(cells: Sequence[Any], *, quote_leading_hash: bool = False) -> str:
    return _format_tsv_row([_flatten_study_cell(c) for c in cells], quote_leading_hash=quote_leading_hash)


def serialize_study_tsv(
    headers: Sequence[str],
    data_rows: Sequence[Sequence[Any]],
    *,
    mapping: Optional[Any] = None,
    line_ending: str = "\n",
    sanitize_translations: bool = True,
) -> str:
    """Serialize single-line study TSV (header on line 1, one physical line per data row)."""
    eol = "\r\n" if line_ending == "\r\n" else "\n"
    effective_rows = _normalize_study_rows(headers, data_rows, mapping, sanitize_translations)
    lines: List[str] = []
    if headers:
        lines.append(_format_flattened_study_row(headers, quote_leading_hash=True) + eol)
    for row in effective_rows:
        lines.append(_format_flattened_study_row(row) + eol)
    return "".join(lines)


def classify_tsv_document(
    comments: Sequence[str],
    headers: Sequence[str],
    data_rows: Sequence[Sequence[str]],
    *,
    mapping: Optional[Any] = None,
) -> Dict[str, Any]:
    """Classify a parsed TSV by metadata content; fail closed on invalid, duplicate, or unsupported envelopes."""
    if not has_desk_tsv_metadata_marker(comments):
        return {"kind": "plain_working", "version": None, "meta": None}
    plan = build_tsv_header_plan(headers) if headers else None
    meta = parse_and_validate_desk_tsv_metadata(comments, plan, data_rows, raw_headers=headers)
    return {"kind": "versioned_transfer", "version": meta["version"], "meta": meta}


def classify_tsv_bytes(
    raw_bytes: bytes,
    *,
    mapping: Optional[Any] = None,
    label: str = "TSV file",
) -> Dict[str, Any]:
    """Decode, parse, and classify raw TSV bytes by metadata content before any source mutation."""
    has_bom, line_ending = detect_tsv_file_conventions(raw_bytes)
    text = decode_strict_utf8(raw_bytes, label=label, error_code="INVALID_STATE")
    comments, headers, data_rows = parse_logical_tsv_stream(text)
    classified = classify_tsv_document(comments, headers, data_rows, mapping=mapping)
    return {
        **classified,
        "comments": comments,
        "headers": headers,
        "data_rows": data_rows,
        "has_bom": has_bom,
        "line_ending": line_ending,
    }


EXPORT_SUBDIR_NAME = "_kardenwort_exports"
EXPORT_META_SUBDIR_NAME = ".m"
EXPORT_DEST_MODE_LEGACY_FLAT = "legacy_flat"
EXPORT_DEST_MODE_OWNER_CONTAINED = "owner_contained"
WINDOWS_EXPORT_PATH_UTF16_BUDGET = 250
_SAFE_STEM_CHAR_RE = re.compile(r"[^0-9A-Za-z._-]+")
_VALID_EXPORT_NAMESPACES: FrozenSet[str] = frozenset({"favorites", "temp"})
_PRIVATE_META_SPECS: Dict[str, Tuple[str, str]] = {
    "proof": ("p", ".kwmeta"),
    "pending": ("p", ".kwpend"),
    "staging": ("s", ".kwstage"),
    "journal": ("j", ".kwjournal"),
    "backup": ("b", ".kwbak"),
}


def utf16_code_unit_len(text: str) -> int:
    """Return the exact Windows UTF-16 code-unit length (supplementary chars count as 2)."""
    return len(text.encode("utf-16-le")) // 2


def validate_windows_utf16_path_budget(
    path_str: str,
    *,
    label: str,
    max_units: int = WINDOWS_EXPORT_PATH_UTF16_BUDGET,
) -> int:
    """Validate that a Windows path string fits within the UTF-16 code-unit budget."""
    units = utf16_code_unit_len(path_str)
    if units > max_units:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Refusing {label} path exceeding Windows UTF-16 path budget ({units} > {max_units} units).",
        )
    return units


def validate_relative_utf16_path_budget(
    root_path_str: str,
    rel_parts: Sequence[str],
    *,
    label: str,
    max_units: int = WINDOWS_EXPORT_PATH_UTF16_BUDGET,
) -> int:
    """Validate combined root + relative segments against the Windows UTF-16 budget."""
    cleaned_root = str(root_path_str).rstrip("\\/")
    joined = "\\".join([cleaned_root, *(str(p) for p in rel_parts)]) if cleaned_root else "\\".join(rel_parts)
    return validate_windows_utf16_path_budget(joined, label=label, max_units=max_units)


def _truncate_utf16_units(text: str, max_units: int) -> str:
    """Truncate text without splitting surrogate pairs so UTF-16 code units stay <= max_units."""
    if max_units <= 0 or not text:
        return ""
    out: List[str] = []
    used = 0
    for ch in text:
        step = 2 if ord(ch) > 0xFFFF else 1
        if used + step > max_units:
            break
        out.append(ch)
        used += step
    return "".join(out)


def canonical_export_owner_json(owner: Mapping[str, Any]) -> str:
    """Serialize an export owner tuple into canonical unambiguous UTF-8 JSON."""
    return json.dumps(dict(owner), sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def compute_export_owner_tuple_digest(owner: Mapping[str, Any], *, length: int = 16) -> str:
    """Compute a deterministic case-sensitive SHA-256 prefix over a canonical owner JSON tuple."""
    raw = canonical_export_owner_json(owner).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:length]


def compute_export_owner_digest(export_kind: str, owner_parts: Sequence[str]) -> str:
    """Compute a deterministic case-sensitive SHA-256 prefix over a length-delimited owner tuple."""
    pieces = [export_kind, *(str(p) for p in owner_parts)]
    encoded = "|".join(f"{len(part)}:{part}" for part in pieces).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _validate_export_namespace(namespace: Any) -> str:
    if not isinstance(namespace, str) or namespace not in _VALID_EXPORT_NAMESPACES:
        raise TsvContractError("INVALID_PAYLOAD", f"Unsupported export namespace {bounded_diag(namespace)}.")
    return namespace


def _validate_owner_string(raw: Any, *, field_name: str, allow_empty: bool = False) -> str:
    if not isinstance(raw, str):
        raise TsvContractError("INVALID_PAYLOAD", f"Export owner field '{field_name}' must be a string.")
    if "\x00" in raw:
        raise TsvContractError("INVALID_PAYLOAD", f"Export owner field '{field_name}' contains NUL byte.")
    if not allow_empty and not raw.strip():
        raise TsvContractError("INVALID_PAYLOAD", f"Export owner field '{field_name}' must be non-empty.")
    return raw


def _validate_positive_owner_int(raw: Any, *, field_name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise TsvContractError("INVALID_PAYLOAD", f"Export owner field '{field_name}' must be a positive integer.")
    return raw


def build_sqlite_session_export_owner(
    *,
    db_identity: str = "",
    session_zid: str,
    namespace: str,
    lang: str,
    prefix: str = "",
    component: str = "study_tsv",
) -> Dict[str, Any]:
    """Build the canonical case-sensitive owner tuple for a SQLite session study export."""
    clean_db = _validate_owner_string(db_identity, field_name="db_identity", allow_empty=True)
    clean_zid = _validate_owner_string(session_zid, field_name="session_zid")
    clean_ns = _validate_export_namespace(namespace)
    clean_lang = _validate_owner_string(lang, field_name="lang")
    clean_prefix = _validate_export_prefix(prefix)
    if component != "study_tsv":
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid sqlite_session component {bounded_diag(component)}.")
    return {
        "kind": "sqlite_session",
        "db_identity": clean_db,
        "session_zid": clean_zid,
        "namespace": clean_ns,
        "lang": clean_lang,
        "prefix": clean_prefix,
        "component": component,
    }


def build_tsv_working_export_owner(
    *,
    canonical_source_path: str,
    namespace: str,
    lang: str,
    prefix: str = "",
    component: str = "study_tsv",
) -> Dict[str, Any]:
    """Build the canonical owner tuple for a working TSV study export."""
    clean_src = _validate_owner_string(canonical_source_path, field_name="canonical_source_path")
    clean_ns = _validate_export_namespace(namespace)
    clean_lang = _validate_owner_string(lang, field_name="lang")
    clean_prefix = _validate_export_prefix(prefix)
    if component != "study_tsv":
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid tsv_working component {bounded_diag(component)}.")
    return {
        "kind": "tsv_working",
        "canonical_source_path": clean_src,
        "namespace": clean_ns,
        "lang": clean_lang,
        "prefix": clean_prefix,
        "component": component,
    }


def build_project_deck_export_owner(
    *,
    db_identity: str = "",
    project_id: int,
    namespace: str = "favorites",
    lang: str,
    prefix: str = "",
    component: str = "project_tsv",
) -> Dict[str, Any]:
    """Build the canonical owner tuple for a project deck TSV or JSON artifact."""
    clean_db = _validate_owner_string(db_identity, field_name="db_identity", allow_empty=True)
    clean_pid = _validate_positive_owner_int(project_id, field_name="project_id")
    clean_ns = _validate_export_namespace(namespace)
    clean_lang = _validate_owner_string(lang, field_name="lang")
    if prefix != "":
        raise TsvContractError("INVALID_PAYLOAD", "Project deck export owner prefix must be empty.")
    if component not in ("project_tsv", "project_json"):
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid project_deck component {bounded_diag(component)}.")
    return {
        "kind": "project_deck",
        "db_identity": clean_db,
        "project_id": clean_pid,
        "namespace": clean_ns,
        "lang": clean_lang,
        "prefix": "",
        "component": component,
    }


def build_companion_txt_export_owner(
    *,
    canonical_source_path: str,
    namespace: str = "favorites",
    lang: str,
    prefix: str = "",
    component: str = "companion_txt",
) -> Dict[str, Any]:
    """Build the canonical owner tuple for a companion source TXT export."""
    clean_src = _validate_owner_string(canonical_source_path, field_name="canonical_source_path")
    clean_ns = _validate_export_namespace(namespace)
    clean_lang = _validate_owner_string(lang, field_name="lang")
    clean_prefix = _validate_export_prefix(prefix)
    if component != "companion_txt":
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid companion_txt component {bounded_diag(component)}.")
    return {
        "kind": "companion_txt",
        "canonical_source_path": clean_src,
        "namespace": clean_ns,
        "lang": clean_lang,
        "prefix": clean_prefix,
        "component": component,
    }


def _validate_export_prefix(fav_prefix: str) -> str:
    prefix = "" if fav_prefix is None else str(fav_prefix)
    if not prefix:
        return ""
    if utf16_code_unit_len(prefix) > 64 or any(sep in prefix for sep in ("/", "\\", ":", "..", "\x00")):
        raise TsvContractError("INVALID_PAYLOAD", f"Unsafe favorites prefix {bounded_diag(prefix)}.")
    if not bundle_contracts.is_safe_path_component(f"{prefix}x.tsv", max_len=128):
        raise TsvContractError("INVALID_PAYLOAD", f"Unsafe favorites prefix {bounded_diag(prefix)}.")
    return prefix


def _validate_session_export_slug_and_lang(slug: str, lang: str) -> Tuple[str, str]:
    clean_slug = "" if slug is None else str(slug)
    if clean_slug and not bundle_contracts.is_safe_path_component(clean_slug, max_len=128):
        raise TsvContractError("INVALID_PAYLOAD", f"Unsafe session export slug {bounded_diag(clean_slug)}.")
    clean_lang = "" if lang is None else str(lang).strip()
    if not clean_lang or not bundle_contracts.is_safe_path_component(clean_lang, max_len=32):
        raise TsvContractError("INVALID_PAYLOAD", f"Unsafe session export language {bounded_diag(lang)}.")
    return clean_slug, clean_lang


def _validate_session_export_parts(
    session_zid: str,
    slug: str,
    lang: str,
    fav_prefix: str,
) -> Tuple[str, str, str, str]:
    try:
        clean_zid = bundle_contracts.validate_parent_session_zid(session_zid)
    except bundle_contracts.BundleContractError as exc:
        raise TsvContractError("INVALID_PAYLOAD", str(exc)) from exc
    clean_slug, clean_lang = _validate_session_export_slug_and_lang(slug, lang)
    clean_prefix = _validate_export_prefix(fav_prefix)
    return clean_zid, clean_slug, clean_lang, clean_prefix


def _bounded_export_stem(session_zid: str, slug: str, max_chars: int = 48) -> str:
    zid_head = _truncate_utf16_units(_SAFE_STEM_CHAR_RE.sub("_", session_zid), 20).strip("._-") or "session"
    slug_head = _truncate_utf16_units(_SAFE_STEM_CHAR_RE.sub("_", slug), 24).strip("._-") if slug else ""
    combined = f"{zid_head}-{slug_head}" if slug_head else zid_head
    trimmed = _truncate_utf16_units(combined, max_chars).rstrip("._-") or "session"
    if not bundle_contracts.is_safe_path_component(trimmed, max_len=max_chars):
        return f"s_{_truncate_utf16_units(zid_head, 16)}"
    return trimmed


def _format_export_filename(stem: str, lang: str, fav_prefix: str, save_to_favorites: bool) -> str:
    base = f"{fav_prefix}{stem}.{lang}.tsv"
    return base if save_to_favorites else f"temp_import_{base}"


def _is_safe_flat_filename(name: str, *, max_units: int = 190) -> bool:
    return bundle_contracts.is_safe_path_component(name, max_len=max_units) and utf16_code_unit_len(name) <= max_units


def _validate_bounded_filename(name: str, *, label: str, max_units: int = 140) -> str:
    if not bundle_contracts.is_safe_path_component(name, max_len=max_units) or utf16_code_unit_len(name) > max_units:
        raise TsvContractError("INVALID_PAYLOAD", f"Unsafe bounded {label} filename {bounded_diag(name)}.")
    return name


def plan_session_export_destination(
    session_zid: str,
    slug: str,
    lang: str,
    fav_prefix: str = "",
    *,
    save_to_favorites: bool = True,
    db_identity: str = "",
) -> Dict[str, Any]:
    """Plan a bounded, unambiguous export path preserving legacy flat names strictly for 14-digit ZIDs."""
    clean_zid, clean_slug, clean_lang, clean_prefix = _validate_session_export_parts(
        session_zid, slug, lang, fav_prefix
    )
    namespace = "favorites" if save_to_favorites else "temp"
    export_kind = "session" if save_to_favorites else "session_temp"
    owner = build_sqlite_session_export_owner(
        db_identity=db_identity,
        session_zid=clean_zid,
        namespace=namespace,
        lang=clean_lang,
        prefix=clean_prefix,
    )
    digest = compute_export_owner_tuple_digest(owner)
    stem = _bounded_export_stem(clean_zid, clean_slug, max_chars=48)
    bounded_name = _validate_bounded_filename(
        _format_export_filename(stem, clean_lang, clean_prefix, save_to_favorites),
        label="export",
    )
    owner_rel_parts = (EXPORT_SUBDIR_NAME, export_kind, digest, bounded_name)
    flat_stem = f"{clean_zid}-{clean_slug}" if clean_slug else clean_zid
    flat_name = _format_export_filename(flat_stem, clean_lang, clean_prefix, save_to_favorites)
    if _STRICT_ZID_RE.match(clean_zid) and _is_safe_flat_filename(flat_name):
        return {
            "mode": EXPORT_DEST_MODE_LEGACY_FLAT,
            "rel_parts": (flat_name,),
            "owner_rel_parts": owner_rel_parts,
            "owner_digest": digest,
            "owner": owner,
            "basename": flat_name,
            "owner_basename": bounded_name,
        }
    return {
        "mode": EXPORT_DEST_MODE_OWNER_CONTAINED,
        "rel_parts": owner_rel_parts,
        "owner_rel_parts": owner_rel_parts,
        "owner_digest": digest,
        "owner": owner,
        "basename": bounded_name,
        "owner_basename": bounded_name,
    }


def _bounded_working_tsv_stem(
    source_basename: str, clean_lang: str, *, default_stem: str = "study"
) -> Tuple[str, bool]:
    base = _pure_basename(source_basename)
    lang_tsv = f".{clean_lang}.tsv"
    if base.lower().endswith(lang_tsv.lower()):
        core = base[: -len(lang_tsv)]
        has_lang_suffix = True
    else:
        core = base[:-4] if base.lower().endswith(".tsv") else base
        has_lang_suffix = False
    safe = _truncate_utf16_units(_SAFE_STEM_CHAR_RE.sub("_", core), 48).strip("._-") or default_stem
    if not bundle_contracts.is_safe_path_component(safe, max_len=48):
        safe = default_stem
    return safe, has_lang_suffix


def _plan_companion_member(
    *,
    bounded_core_stem: str,
    has_lang_suffix: bool,
    companion_source_basename: str,
    companion_canonical_source_path: str,
    clean_lang: str,
    clean_prefix: str,
    owner_dir: Tuple[str, ...],
) -> Tuple[Dict[str, Any], bool]:
    if not bundle_contracts.is_safe_path_component(companion_source_basename, max_len=255):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Unsafe companion filename {bounded_diag(companion_source_basename)}.",
        )
    if not companion_source_basename.lower().endswith(".txt"):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Companion source filename must end with '.txt': {bounded_diag(companion_source_basename)}.",
        )
    comp_owner = build_companion_txt_export_owner(
        canonical_source_path=companion_canonical_source_path,
        namespace="favorites",
        lang=clean_lang,
        prefix=clean_prefix,
    )
    flat_txt = f"{clean_prefix}{companion_source_basename}"
    comp_lang_suffix = f".{clean_lang}.txt" if (
        has_lang_suffix and companion_source_basename.lower().endswith(f".{clean_lang}.txt".lower())
    ) else ".txt"
    bounded_txt = _validate_bounded_filename(
        f"{clean_prefix}{bounded_core_stem}{comp_lang_suffix}",
        label="companion export",
    )
    owner_rel = (*owner_dir, bounded_txt)
    flat_ok = _is_safe_flat_filename(flat_txt)
    member = {
        "role": "companion_txt",
        "owner": comp_owner,
        "flat_rel_parts": (flat_txt,) if flat_ok else None,
        "owner_rel_parts": owner_rel,
        "flat_basename": flat_txt if flat_ok else None,
        "owner_basename": bounded_txt,
        "is_tsv": False,
    }
    return member, flat_ok


def _finalize_paired_member_plan(member: Mapping[str, Any], use_flat: bool) -> Dict[str, Any]:
    mode = EXPORT_DEST_MODE_LEGACY_FLAT if use_flat else EXPORT_DEST_MODE_OWNER_CONTAINED
    rel_parts = member["flat_rel_parts"] if use_flat else member["owner_rel_parts"]
    basename = member["flat_basename"] if use_flat else member["owner_basename"]
    return {
        "role": member["role"],
        "mode": mode,
        "rel_parts": rel_parts,
        "owner_rel_parts": member["owner_rel_parts"],
        "owner": member["owner"],
        "basename": basename,
        "owner_basename": member["owner_basename"],
        "is_tsv": member["is_tsv"],
    }


def _plan_working_study_member(
    *,
    source_basename: str,
    study_owner: Dict[str, Any],
    clean_lang: str,
    clean_prefix: str,
    save_to_favorites: bool,
    owner_dir: Tuple[str, ...],
) -> Tuple[Dict[str, Any], bool, str, bool]:
    bounded_core, has_lang = _bounded_working_tsv_stem(source_basename, clean_lang)
    tsv_ext = f".{clean_lang}.tsv" if has_lang else ".tsv"
    flat_tsv = (
        f"{clean_prefix}{source_basename}"
        if save_to_favorites
        else f"temp_import_{clean_prefix}{source_basename}"
    )
    bounded_base = f"{clean_prefix}{bounded_core}{tsv_ext}"
    bounded_tsv = _validate_bounded_filename(
        bounded_base if save_to_favorites else f"temp_import_{bounded_base}",
        label="working TSV export",
    )
    flat_ok = _is_safe_flat_filename(flat_tsv)
    raw_member = {
        "role": "study_tsv",
        "owner": study_owner,
        "flat_rel_parts": (flat_tsv,) if flat_ok else None,
        "owner_rel_parts": (*owner_dir, bounded_tsv),
        "flat_basename": flat_tsv if flat_ok else None,
        "owner_basename": bounded_tsv,
        "is_tsv": True,
    }
    return raw_member, flat_ok, bounded_core, has_lang


def _require_safe_working_tsv_name(source_basename: Any) -> str:
    if not isinstance(source_basename, str) or not bundle_contracts.is_safe_path_component(
        source_basename, max_len=255
    ):
        raise TsvContractError("INVALID_PAYLOAD", f"Unsafe working TSV filename {bounded_diag(source_basename)}.")
    return source_basename


def _plan_optional_working_companion(
    *,
    save_to_favorites: bool,
    bounded_core: str,
    has_lang: bool,
    companion_source_basename: Optional[str],
    companion_canonical_source_path: Optional[str],
    clean_lang: str,
    clean_prefix: str,
    owner_dir: Tuple[str, ...],
) -> Tuple[Optional[Dict[str, Any]], bool]:
    if companion_source_basename is None or not save_to_favorites:
        return None, True
    return _plan_companion_member(
        bounded_core_stem=bounded_core,
        has_lang_suffix=has_lang,
        companion_source_basename=companion_source_basename,
        companion_canonical_source_path=str(companion_canonical_source_path or ""),
        clean_lang=clean_lang,
        clean_prefix=clean_prefix,
        owner_dir=owner_dir,
    )


def plan_tsv_working_export_destination(
    source_basename: str,
    *,
    canonical_source_path: str,
    lang: str,
    fav_prefix: str = "",
    save_to_favorites: bool = True,
    companion_source_basename: Optional[str] = None,
    companion_canonical_source_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Plan study TSV (and optional paired companion TXT) destinations as one unit."""
    clean_base = _require_safe_working_tsv_name(source_basename)
    _, clean_lang = _validate_session_export_slug_and_lang("", lang)
    clean_prefix = _validate_export_prefix(fav_prefix)
    namespace = "favorites" if save_to_favorites else "temp"
    kind_dir = "tsv" if save_to_favorites else "tsv_temp"
    study_owner = build_tsv_working_export_owner(
        canonical_source_path=canonical_source_path, namespace=namespace, lang=clean_lang, prefix=clean_prefix
    )
    digest = compute_export_owner_tuple_digest(study_owner)
    owner_dir = (EXPORT_SUBDIR_NAME, kind_dir, digest)
    study_raw, study_flat_ok, bounded_core, has_lang = _plan_working_study_member(
        source_basename=clean_base, study_owner=study_owner, clean_lang=clean_lang,
        clean_prefix=clean_prefix, save_to_favorites=save_to_favorites, owner_dir=owner_dir,
    )
    comp_raw, comp_flat_ok = _plan_optional_working_companion(
        save_to_favorites=save_to_favorites, bounded_core=bounded_core, has_lang=has_lang,
        companion_source_basename=companion_source_basename,
        companion_canonical_source_path=companion_canonical_source_path,
        clean_lang=clean_lang, clean_prefix=clean_prefix, owner_dir=owner_dir,
    )
    use_flat = study_flat_ok and comp_flat_ok
    study_member = _finalize_paired_member_plan(study_raw, use_flat)
    comp_member = _finalize_paired_member_plan(comp_raw, use_flat) if comp_raw is not None else None
    members = (study_member, comp_member) if comp_member is not None else (study_member,)
    return {
        "mode": EXPORT_DEST_MODE_LEGACY_FLAT if use_flat else EXPORT_DEST_MODE_OWNER_CONTAINED,
        "owner_digest": digest,
        "study": study_member,
        "companion": comp_member,
        "members": members,
    }


def _build_project_member_raw(
    *,
    role: str,
    owner: Dict[str, Any],
    flat_name: str,
    owner_dir: Tuple[str, ...],
    bounded_name: str,
    use_flat: bool,
    is_tsv: bool,
) -> Dict[str, Any]:
    return _finalize_paired_member_plan(
        {
            "role": role,
            "owner": owner,
            "flat_rel_parts": (flat_name,) if use_flat else None,
            "owner_rel_parts": (*owner_dir, bounded_name),
            "flat_basename": flat_name if use_flat else None,
            "owner_basename": bounded_name,
            "is_tsv": is_tsv,
        },
        use_flat,
    )


def plan_project_deck_export_destination(
    project_id: int,
    slug: Optional[str],
    lang: str,
    *,
    db_identity: str = "",
    namespace: str = "favorites",
) -> Dict[str, Any]:
    """Plan paired project TSV and JSON destinations as one unit with a shared owner stem."""
    clean_pid = _validate_positive_owner_int(project_id, field_name="project_id")
    raw_slug = str(slug) if (slug is not None and str(slug).strip()) else f"project_{clean_pid}"
    clean_slug, clean_lang = _validate_session_export_slug_and_lang(raw_slug, lang)
    clean_ns = _validate_export_namespace(namespace)
    tsv_owner = build_project_deck_export_owner(
        db_identity=db_identity, project_id=clean_pid, namespace=clean_ns, lang=clean_lang, component="project_tsv"
    )
    json_owner = build_project_deck_export_owner(
        db_identity=db_identity, project_id=clean_pid, namespace=clean_ns, lang=clean_lang, component="project_json"
    )
    digest = compute_export_owner_tuple_digest({
        "kind": "project_deck_pair",
        "db_identity": tsv_owner["db_identity"],
        "project_id": clean_pid,
        "namespace": clean_ns,
        "lang": clean_lang,
    })
    owner_dir = (EXPORT_SUBDIR_NAME, "project", digest)
    bounded_stem = _bounded_export_stem(str(clean_pid), clean_slug, max_chars=48)
    flat_base = f"{clean_pid}-{clean_slug}.{clean_lang}"
    flat_tsv, flat_json = f"{flat_base}.tsv", f"{flat_base}.json"
    bounded_tsv = _validate_bounded_filename(f"{bounded_stem}.{clean_lang}.tsv", label="project TSV")
    bounded_json = _validate_bounded_filename(f"{bounded_stem}.{clean_lang}.json", label="project JSON")
    use_flat = _is_safe_flat_filename(flat_tsv) and _is_safe_flat_filename(flat_json)
    tsv_member = _build_project_member_raw(
        role="project_tsv", owner=tsv_owner, flat_name=flat_tsv,
        owner_dir=owner_dir, bounded_name=bounded_tsv, use_flat=use_flat, is_tsv=True,
    )
    json_member = _build_project_member_raw(
        role="project_json", owner=json_owner, flat_name=flat_json,
        owner_dir=owner_dir, bounded_name=bounded_json, use_flat=use_flat, is_tsv=False,
    )
    return {
        "mode": EXPORT_DEST_MODE_LEGACY_FLAT if use_flat else EXPORT_DEST_MODE_OWNER_CONTAINED,
        "owner_digest": digest,
        "tsv": tsv_member,
        "json": json_member,
        "members": (tsv_member, json_member),
    }


def plan_private_metadata_rel_parts(kind: str, token: str) -> Tuple[str, ...]:
    """Return contained private metadata path parts under _kardenwort_exports/.m/ with zero study extensions."""
    if kind not in _PRIVATE_META_SPECS:
        raise TsvContractError("INVALID_PAYLOAD", f"Unsupported private metadata kind {bounded_diag(kind)}.")
    if not isinstance(token, str) or not bundle_contracts.is_safe_path_component(token, max_len=64):
        raise TsvContractError("INVALID_PAYLOAD", f"Unsafe private metadata token {bounded_diag(token)}.")
    subdir, ext = _PRIVATE_META_SPECS[kind]
    return (EXPORT_SUBDIR_NAME, EXPORT_META_SUBDIR_NAME, subdir, f"{token}{ext}")


_EXPORT_LANG_CODE_RE = re.compile(r"^[a-z]{2,16}(?:-[a-z0-9]{2,8})?$")


def validate_optional_export_language(raw: Any) -> Optional[str]:
    """Validate an optional export language code string or None."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise TsvContractError("INVALID_PAYLOAD", "Field 'language' must be a string or null.")
    cleaned = raw.strip()
    if not cleaned or not _EXPORT_LANG_CODE_RE.fullmatch(cleaned.lower()):
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid export language {bounded_diag(raw)}.")
    return cleaned.lower()


def _split_export_filename_suffix(basename: str) -> Tuple[str, str]:
    lower = basename.lower()
    for ext in (".tsv", ".json"):
        if lower.endswith(ext):
            stem = basename[:-len(ext)]
            if "." in stem:
                head, maybe_lang = stem.rsplit(".", 1)
                if _EXPORT_LANG_CODE_RE.fullmatch(maybe_lang.lower()):
                    return head, f".{maybe_lang}{ext}"
            return stem, ext
    return basename, ""


def bound_detached_import_basename(basename: str, *, max_utf16_units: int = 80) -> str:
    """Shorten an overlong detached import filename preserving temp_import_, ZID, and suffix."""
    if utf16_code_unit_len(basename) <= max_utf16_units:
        return basename
    prefix = "temp_import_" if basename.startswith("temp_import_") else ""
    rest = basename[len(prefix):]
    core, suffix = _split_export_filename_suffix(rest)
    budget = max(12, max_utf16_units - utf16_code_unit_len(prefix) - utf16_code_unit_len(suffix) - 9)
    digest = hashlib.sha256(basename.encode("utf-8")).hexdigest()[:8]
    short_core = _truncate_utf16_units(core, budget).rstrip("._-") or "export"
    return _validate_bounded_filename(f"{prefix}{short_core}_{digest}{suffix}", label="detached import")


def plan_detached_import_rel_parts(op_id: str, basename: str) -> Tuple[str, ...]:
    """Return contained relative path segments for an immutable operation-owned detached importer copy."""
    if not bundle_contracts.is_safe_path_component(op_id, max_len=64):
        raise TsvContractError("INVALID_PAYLOAD", f"Unsafe detached import operation id {bounded_diag(op_id)}.")
    if not bundle_contracts.is_safe_path_component(basename, max_len=190):
        raise TsvContractError("INVALID_PAYLOAD", f"Unsafe detached import filename {bounded_diag(basename)}.")
    return (EXPORT_SUBDIR_NAME, "detached_import", op_id, basename)


def _normalize_member_headers(headers: Sequence[str]) -> Tuple[List[str], Dict[str, int]]:
    clean_list: List[str] = []
    norm_to_idx: Dict[str, int] = {}
    for idx, raw in enumerate(headers):
        clean = str(raw or "").strip()
        norm = clean.lower()
        if not norm:
            raise TsvContractError("INVALID_PAYLOAD", "Project aggregate member contains an empty column header.")
        if norm in norm_to_idx:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Duplicate normalized column header {bounded_diag(clean)} in project aggregate member.",
            )
        clean_list.append(clean)
        norm_to_idx[norm] = idx
    return clean_list, norm_to_idx


def _norm_aggregate_role(raw_role: Any) -> str:
    norm = _norm_mapped_role(raw_role)
    return "sentence_index" if norm == "sentence_idx" else norm


def _extract_member_role_bindings(
    norm_to_idx: Mapping[str, int],
    roles: Optional[Mapping[str, str]],
) -> Dict[str, str]:
    col_to_role: Dict[str, str] = {}
    if not roles:
        return col_to_role
    for role_name, col_name in roles.items():
        if not col_name:
            continue
        norm_col = str(col_name).strip().lower()
        if norm_col in norm_to_idx:
            norm_role = _norm_aggregate_role(role_name)
            prev = col_to_role.get(norm_col)
            if prev is not None and prev != norm_role:
                raise TsvContractError(
                    "INVALID_PAYLOAD",
                    f"Incompatible role binding for column {bounded_diag(col_name)} ('{prev}' vs '{norm_role}').",
                )
            col_to_role[norm_col] = norm_role
    return col_to_role


def _merge_global_role_bindings(
    global_col_roles: Dict[str, str],
    global_role_cols: Dict[str, str],
    member_col_roles: Mapping[str, str],
) -> None:
    for norm_col, norm_role in member_col_roles.items():
        prev_role = global_col_roles.get(norm_col)
        if prev_role is not None and prev_role != norm_role:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Incompatible role binding across project members for column '{norm_col}' "
                f"('{prev_role}' vs '{norm_role}').",
            )
        prev_col = global_role_cols.get(norm_role)
        if prev_col is not None and prev_col != norm_col:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Incompatible role binding across project members for role '{norm_role}' "
                f"('{prev_col}' vs '{norm_col}').",
            )
        global_col_roles[norm_col] = norm_role
        global_role_cols[norm_role] = norm_col


def _collect_present_header_norms(member_header_lists: Sequence[Sequence[str]]) -> Set[str]:
    present: Set[str] = set()
    for hdrs in member_header_lists:
        present.update(h.lower() for h in hdrs)
    return present


def _append_unique_header(
    union: List[str],
    norm_to_pos: Dict[str, int],
    label: str,
) -> None:
    norm = label.lower()
    if norm and norm not in norm_to_pos:
        norm_to_pos[norm] = len(union)
        union.append(label)


def _build_ordered_aggregate_union(
    canonical_base: Sequence[str],
    member_header_lists: Sequence[Sequence[str]],
) -> Tuple[List[str], Dict[str, int]]:
    present_norms = _collect_present_header_norms(member_header_lists)
    union: List[str] = []
    norm_to_pos: Dict[str, int] = {}
    for base_h in canonical_base:
        clean = str(base_h or "").strip()
        if clean.lower() in present_norms:
            _append_unique_header(union, norm_to_pos, clean)
    for hdrs in member_header_lists:
        for h in hdrs:
            _append_unique_header(union, norm_to_pos, h)
    return union, norm_to_pos


def _resolve_aggregate_role_index(
    norm_to_pos: Mapping[str, int],
    global_col_roles: Mapping[str, str],
    role_name: str,
    fallback_norms: Tuple[str, ...],
) -> int:
    for norm_col, bound_role in global_col_roles.items():
        if bound_role == role_name and norm_col in norm_to_pos:
            return norm_to_pos[norm_col]
    for fb in fallback_norms:
        if fb in norm_to_pos:
            return norm_to_pos[fb]
    return -1


def plan_project_aggregate_layout(
    members: Sequence[Mapping[str, Any]],
    *,
    canonical_base: Sequence[str] = (),
) -> Dict[str, Any]:
    """Validate every project member layout and precompute per-layout index maps into one ordered union."""
    global_col_roles: Dict[str, str] = {}
    global_role_cols: Dict[str, str] = {}
    cleaned_lists: List[List[str]] = []
    raw_keys: List[Tuple[str, ...]] = []
    for member in members:
        raw_headers = list(member.get("headers") or ())
        if not raw_headers:
            continue
        clean_hdrs, norm_to_idx = _normalize_member_headers(raw_headers)
        col_roles = _extract_member_role_bindings(norm_to_idx, member.get("roles"))
        _merge_global_role_bindings(global_col_roles, global_role_cols, col_roles)
        cleaned_lists.append(clean_hdrs)
        raw_keys.append(tuple(raw_headers))

    union_headers, norm_to_pos = _build_ordered_aggregate_union(canonical_base, cleaned_lists)
    layout_maps: Dict[Tuple[str, ...], Tuple[Tuple[int, int], ...]] = {}
    for raw_key, clean_hdrs in zip(raw_keys, cleaned_lists):
        if raw_key not in layout_maps:
            layout_maps[raw_key] = tuple((src_i, norm_to_pos[h.lower()]) for src_i, h in enumerate(clean_hdrs))

    return {
        "headers": union_headers,
        "layout_maps": layout_maps,
        "selected_index": _resolve_aggregate_role_index(
            norm_to_pos, global_col_roles, "selected", ("deskselected", "selected")
        ),
        "deck_index": _resolve_aggregate_role_index(norm_to_pos, global_col_roles, "deck", ("deck",)),
    }


def remap_project_aggregate_row(
    row: Sequence[Any],
    index_map: Sequence[Tuple[int, int]],
    width: int,
) -> List[str]:
    """Remap one member row into the target aggregate union width, padding absent cells explicitly."""
    out = [""] * width
    row_len = len(row)
    for src_i, dst_i in index_map:
        if src_i < row_len:
            val = row[src_i]
            out[dst_i] = "" if val is None else str(val)
    return out


# ---------------------------------------------------------------------------
# Mapping Validation & Canonical Header Plan (F4/F5)
# ---------------------------------------------------------------------------
def _validate_mapping_fields_section(fields: Sequence[str]) -> None:
    seen: Set[str] = set()
    for raw_name in fields:
        norm = str(raw_name).strip().lower()
        if not norm:
            raise TsvContractError("INVALID_STATE", "Mapping [fields] contains an empty column name.")
        if norm in seen:
            raise TsvContractError(
                "INVALID_STATE",
                f"Mapping [fields] contains duplicate column {bounded_diag(raw_name)}.",
            )
        seen.add(norm)


def _validate_mapping_desk_columns(desk_columns: Mapping[str, Any]) -> None:
    seen_cols: Set[str] = set()
    seen_roles: Dict[str, str] = {}
    for raw_col, raw_role in desk_columns.items():
        col_norm = str(raw_col).strip().lower()
        role_norm = str(raw_role or "").strip().lower()
        if not col_norm or not role_norm:
            raise TsvContractError("INVALID_STATE", "Mapping [desk_columns] contains an empty column or role.")
        if col_norm in seen_cols:
            raise TsvContractError(
                "INVALID_STATE",
                f"Mapping [desk_columns] contains duplicate column {bounded_diag(raw_col)}.",
            )
        seen_cols.add(col_norm)
        role_canon = _ROLE_KEY_ALIASES.get(role_norm, role_norm)
        prev_col = seen_roles.get(role_canon)
        if prev_col is not None:
            raise TsvContractError(
                "INVALID_STATE",
                f"Ambiguous mapping [desk_columns]: '{prev_col}' and '{raw_col}' both map to role '{role_canon}'.",
            )
        seen_roles[role_canon] = str(raw_col)


def validate_anki_mapping_sections(mapping: Any) -> None:
    """Validate [fields] and [desk_columns] sections of an Anki mapping configuration."""
    if not mapping:
        return
    if "fields" in mapping:
        _validate_mapping_fields_section(list(mapping["fields"].keys()))
    if "desk_columns" in mapping:
        _validate_mapping_desk_columns(dict(mapping["desk_columns"]))


def _register_custom_role_alias(
    alias_to_role: Dict[str, str],
    role_key: str,
    col_name: Any,
) -> None:
    canon_role = _ROLE_KEY_ALIASES.get(role_key, role_key)
    if canon_role not in _BASE_ROLE_SYNONYMS or not col_name:
        return
    col_norm = str(col_name).strip().lower()
    if col_norm and col_norm not in alias_to_role:
        alias_to_role[col_norm] = canon_role


def _build_role_synonym_map(role_fields: Mapping[str, str]) -> Dict[str, str]:
    alias_to_role: Dict[str, str] = dict(_BASE_ALIAS_TO_ROLE)
    for role_key, col_name in (role_fields or {}).items():
        _register_custom_role_alias(alias_to_role, role_key, col_name)
    return alias_to_role


def _normalize_headers(headers: Sequence[str]) -> Tuple[Tuple[str, ...], Tuple[str, ...], Dict[str, int]]:
    clean_list: List[str] = []
    norm_list: List[str] = []
    index_by_norm: Dict[str, int] = {}
    for idx, raw_header in enumerate(headers):
        clean = str(raw_header).strip()
        norm = clean.lower()
        if not norm:
            raise TsvContractError("INVALID_PAYLOAD", "TSV header row contains an empty column name.")
        if norm in index_by_norm:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Duplicate TSV header column {bounded_diag(raw_header)}.",
            )
        clean_list.append(clean)
        norm_list.append(norm)
        index_by_norm[norm] = idx
    return tuple(clean_list), tuple(norm_list), index_by_norm


def _check_header_role_duplicates(
    headers: Sequence[str],
    norm_headers: Sequence[str],
    role_fields: Mapping[str, str],
) -> None:
    seen_roles: Dict[str, str] = {}
    alias_to_role = _build_role_synonym_map(role_fields)
    for raw_header, norm in zip(headers, norm_headers):
        role_key = alias_to_role.get(norm)
        if not role_key:
            continue
        prev = seen_roles.get(role_key)
        if prev is not None:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Duplicate mapped TSV headers {bounded_diag(prev)} and {bounded_diag(raw_header)} "
                f"for role '{role_key}'.",
            )
        seen_roles[role_key] = str(raw_header)


def _lookup_norm_col(index_by_norm: Mapping[str, int], name: Any) -> Optional[int]:
    if not name:
        return None
    norm = str(name).strip().lower()
    return index_by_norm.get(norm) if norm else None


def _first_present_col(index_by_norm: Mapping[str, int], candidates: Sequence[str]) -> Optional[int]:
    for cand in candidates:
        hit = index_by_norm.get(cand)
        if hit is not None:
            return hit
    return None


def _resolve_spec_role_col(
    index_by_norm: Mapping[str, int],
    norm_roles: Mapping[str, str],
    canonical: Sequence[str],
    role_keys: Sequence[str],
    aliases: Sequence[str],
) -> Optional[int]:
    hit = _first_present_col(index_by_norm, canonical)
    if hit is not None:
        return hit
    for rk in role_keys:
        hit = _lookup_norm_col(index_by_norm, norm_roles.get(rk))
        if hit is not None:
            return hit
    return _first_present_col(index_by_norm, aliases)


def _resolve_plan_destination_cols(
    index_by_norm: Mapping[str, int],
    norm_roles: Mapping[str, str],
) -> Tuple[Optional[int], Optional[int]]:
    cfg_dst = _lookup_norm_col(index_by_norm, norm_roles.get("sentence_destination"))
    cfg_dst2 = _lookup_norm_col(index_by_norm, norm_roles.get("sentence_destination2"))
    canon_dst = index_by_norm.get("sentencedestination")
    canon_dst2 = index_by_norm.get("sentencedestination2")
    dst = canon_dst if canon_dst is not None else cfg_dst
    dst2 = cfg_dst2 if cfg_dst2 is not None else canon_dst2
    if dst is not None and dst == dst2:
        dst2 = None
    return dst, dst2


def _assign_if_present(target: Dict[str, int], key: str, value: Optional[int]) -> None:
    if value is not None:
        target[key] = value


def _normalize_role_fields_map(role_fields: Mapping[str, str]) -> Dict[str, str]:
    normalized: Dict[str, str] = {}
    for key, val in (role_fields or {}).items():
        if val:
            normalized[str(key).strip().lower()] = str(val).strip()
    return normalized


def _resolve_all_plan_roles(
    index_by_norm: Mapping[str, int],
    role_fields: Mapping[str, str],
) -> Dict[str, int]:
    norm_roles = _normalize_role_fields_map(role_fields)
    resolved: Dict[str, int] = {}
    for role, canonical, role_keys, aliases in _ROLE_RESOLUTION_SPEC:
        hit = _resolve_spec_role_col(index_by_norm, norm_roles, canonical, role_keys, aliases)
        _assign_if_present(resolved, role, hit)
    dst, dst2 = _resolve_plan_destination_cols(index_by_norm, norm_roles)
    _assign_if_present(resolved, "sentence_destination", dst)
    _assign_if_present(resolved, "sentence_destination2", dst2)
    return resolved


def _compute_consumed_indices(
    index_by_norm: Mapping[str, int],
    role_indices: Mapping[str, int],
) -> FrozenSet[int]:
    consumed = set(role_indices.values())
    for ctx_col in _DERIVED_CONTEXT_COLS:
        idx = index_by_norm.get(ctx_col)
        if idx is not None:
            consumed.add(idx)
    return frozenset(consumed)


def build_tsv_header_plan(
    headers: Sequence[str],
    *,
    role_fields: Mapping[str, str] = (),
) -> TsvHeaderPlan:
    """Validate headers and build one canonical plan honoring canonical names, roles, and aliases."""
    if not headers:
        raise TsvContractError("INVALID_PAYLOAD", "TSV input is missing a header row.")
    rf = dict(role_fields) if role_fields else {}
    clean_headers, norm_headers, index_by_norm = _normalize_headers(headers)
    _check_header_role_duplicates(headers, norm_headers, rf)
    role_indices = _resolve_all_plan_roles(index_by_norm, rf)
    norm_roles = {str(k).strip().lower(): str(v).strip() for k, v in rf.items() if v}
    ws2_idx = index_by_norm.get("wordsource2")
    inf2_idx = _resolve_spec_role_col(
        index_by_norm, norm_roles, ("wordsourceinflectedform2",), ("inflected2", "inflected_2"), ()
    )
    return TsvHeaderPlan(
        raw_headers=tuple(str(h) for h in headers),
        clean_headers=clean_headers,
        norm_headers=norm_headers,
        index_by_norm=index_by_norm,
        role_indices=role_indices,
        consumed_indices=_compute_consumed_indices(index_by_norm, role_indices),
        wordsource2_index=ws2_idx,
        inflected2_index=inf2_idx,
    )


def validate_tsv_headers_and_rows(
    headers: Sequence[str],
    data_rows: Sequence[Sequence[str]],
    *,
    role_fields: Mapping[str, str],
) -> None:
    """Validate unique mapped headers and bounded record widths before bundle extraction."""
    plan = build_tsv_header_plan(headers, role_fields=role_fields)
    col_count = len(plan.clean_headers)
    for idx, row in enumerate(data_rows):
        if len(row) > col_count:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"TSV data row {idx + 1} has {len(row)} columns, exceeding {col_count} headers.",
            )


def _should_keep_extra_cell(
    plan: TsvHeaderPlan,
    col_idx: int,
    val: str,
    lemma: str,
    inflected_form: str,
    explicit_keys: FrozenSet[str],
) -> bool:
    key = plan.clean_headers[col_idx]
    if key in explicit_keys:
        return True
    if col_idx == plan.wordsource2_index:
        return val != lemma
    if col_idx == plan.inflected2_index:
        return val != inflected_form
    return val != ""


def _raw_cell_text(row: Sequence[str], col_idx: int) -> str:
    if col_idx >= len(row):
        return ""
    raw = row[col_idx]
    return "" if raw is None else str(raw)


def extract_row_extra_fields(
    plan: TsvHeaderPlan,
    row: Sequence[str],
    *,
    lemma: str,
    inflected_form: Optional[str],
    explicit_extra_keys: Sequence[str] = (),
) -> Optional[Dict[str, Any]]:
    """Extract all non-consumed columns including independent study fields and explicit empties."""
    explicit_set = frozenset(explicit_extra_keys)
    inf_str = inflected_form or ""
    extra: Dict[str, Any] = {}
    for col_idx, key in enumerate(plan.clean_headers):
        if col_idx in plan.consumed_indices:
            continue
        val = _raw_cell_text(row, col_idx)
        if _should_keep_extra_cell(plan, col_idx, val, lemma, inf_str, explicit_set):
            extra[key] = val
    return extra or None


def validate_tsv_owner_column(
    plan: TsvHeaderPlan,
    data_rows: Sequence[Sequence[str]],
    parent_zid: str,
) -> None:
    """Validate normalized session_zid/SessionZid owner cells against parent_zid."""
    owner_idx = plan.col("session_zid")
    if owner_idx is None:
        return
    for row_idx, row in enumerate(data_rows):
        if owner_idx >= len(row):
            continue
        try:
            bundle_contracts.validate_tabular_session_owner(row[owner_idx], parent_zid, row_index=row_idx)
        except bundle_contracts.BundleContractError as err:
            raise TsvContractError("INVALID_PAYLOAD", err.message) from err


def _required_coord_indices(plan: TsvHeaderPlan, require_coords: bool) -> List[int]:
    if not require_coords:
        return []
    result: List[int] = []
    for role in ("sentence_index", "token_order"):
        idx = plan.col(role)
        if idx is not None:
            result.append(idx)
    return result


def validate_tsv_required_row_cells(
    plan: TsvHeaderPlan,
    data_rows: Sequence[Sequence[str]],
    *,
    require_coords: bool = False,
) -> None:
    """Reject rows exceeding header width or truncating active required coordinate columns."""
    col_count = len(plan.clean_headers)
    req_cols = _required_coord_indices(plan, require_coords)
    for row_idx, row in enumerate(data_rows):
        if len(row) > col_count:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"TSV data row {row_idx + 1} has {len(row)} columns, exceeding {col_count} headers.",
            )
        for req_idx in req_cols:
            if req_idx >= len(row):
                raise TsvContractError(
                    "INVALID_PAYLOAD",
                    f"TSV data row {row_idx + 1} omits required column '{plan.clean_headers[req_idx]}'.",
                )


# ---------------------------------------------------------------------------
# Bounded Coordinate & Study-Field Parsers (F5)
# ---------------------------------------------------------------------------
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


def _parse_optional_coord_cells(
    raw_values: Sequence[str],
    *,
    label: str,
    session_zid: str,
) -> List[Optional[int]]:
    parsed: List[Optional[int]] = []
    for raw in raw_values:
        cleaned = str(raw).strip() if raw is not None else ""
        if not cleaned:
            parsed.append(None)
            continue
        try:
            parsed.append(
                bundle_contracts.parse_strict_coord_int(
                    cleaned,
                    minimum=0,
                    maximum=bundle_contracts.MAX_COORD_INT,
                    label=label,
                    session_zid=session_zid,
                )
            )
        except bundle_contracts.BundleContractError as err:
            raise TsvContractError("INVALID_PAYLOAD", err.message) from err
    return parsed


def _require_all_present_coords(
    parsed: Sequence[Optional[int]],
    *,
    label: str,
    session_zid: str,
) -> List[int]:
    concrete: List[int] = []
    for val in parsed:
        if val is None:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Missing {label} in TSV with explicit coordinates for session '{session_zid}'.",
            )
        concrete.append(int(val))
    return concrete


def _normalize_explicit_sentence_indices(
    parsed: Sequence[Optional[int]],
    *,
    session_zid: str,
) -> List[int]:
    concrete = _require_all_present_coords(parsed, label="SentenceSourceIndex", session_zid=session_zid)
    shift = 1 if min(concrete) == 0 else 0
    shifted: List[int] = []
    for val in concrete:
        adj = val + shift
        if adj > bundle_contracts.MAX_COORD_INT:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Invalid SentenceSourceIndex after zero-based normalization for session '{session_zid}'.",
            )
        shifted.append(adj)
    return shifted


def resolve_tsv_sentence_indices_with_mode(
    raw_indices: Sequence[str],
    sentence_sources: Sequence[str],
    *,
    session_zid: str,
    has_sent_idx_col: bool,
) -> Tuple[List[int], bool]:
    """Resolve explicit or legacy TSV sentence indices and report whether inference occurred."""
    if not has_sent_idx_col:
        return _group_legacy_sentence_sources(sentence_sources), True
    parsed = _parse_optional_coord_cells(raw_indices, label="SentenceSourceIndex", session_zid=session_zid)
    if not any(val is not None for val in parsed):
        return _group_legacy_sentence_sources(sentence_sources), True
    return _normalize_explicit_sentence_indices(parsed, session_zid=session_zid), False


def resolve_tsv_sentence_indices(
    raw_indices: Sequence[str],
    sentence_sources: Sequence[str],
    *,
    session_zid: str,
    has_sent_idx_col: bool,
) -> List[int]:
    """Resolve explicit or legacy TSV sentence indices strictly without silently coercing invalid values."""
    indices, _inferred = resolve_tsv_sentence_indices_with_mode(
        raw_indices, sentence_sources, session_zid=session_zid, has_sent_idx_col=has_sent_idx_col
    )
    return indices


def resolve_tsv_token_orders(
    raw_orders: Sequence[str],
    *,
    session_zid: str,
    has_token_order_col: bool,
) -> Tuple[List[int], bool]:
    """Resolve explicit or legacy TokenOrder values; reject mixed blank and explicit entries."""
    if not has_token_order_col:
        return list(range(len(raw_orders))), True
    parsed = _parse_optional_coord_cells(raw_orders, label="TokenOrder", session_zid=session_zid)
    if not any(val is not None for val in parsed):
        return list(range(len(raw_orders))), True
    return _require_all_present_coords(parsed, label="TokenOrder", session_zid=session_zid), False


def parse_tsv_leitner_box(raw: Any, *, row_idx: int) -> int:
    """Parse optional LeitnerBox integer strictly with digit budget and bounds."""
    clean = "" if raw is None else str(raw).strip()
    if not clean:
        return 1
    try:
        return bundle_contracts.parse_strict_coord_int(
            clean,
            minimum=1,
            maximum=bundle_contracts.MAX_COORD_INT,
            label="LeitnerBox",
            session_zid=f"row-{row_idx + 1}",
        )
    except bundle_contracts.BundleContractError as err:
        raise TsvContractError("INVALID_PAYLOAD", err.message) from err


# ---------------------------------------------------------------------------
# Versioned Desk TSV Transport Metadata Reader (F4, Reader-First)
# ---------------------------------------------------------------------------
def compute_tsv_headers_sha256(headers: Sequence[str]) -> str:
    """Compute canonical SHA-256 digest over ordered trimmed header names."""
    payload = json.dumps([str(h).strip() for h in headers], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_tsv_row_sha256(cells: Sequence[str], *, header_count: int) -> str:
    """Compute canonical SHA-256 digest over a logical row cell array padded to header_count."""
    padded = [("" if c is None else str(c)) for c in cells[:header_count]]
    if len(padded) < header_count:
        padded.extend([""] * (header_count - len(padded)))
    payload = json.dumps(padded, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _no_duplicate_pairs_hook(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for key, val in pairs:
        if key in obj:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Duplicate key {bounded_diag(key)} in Desk TSV metadata envelope.",
            )
        obj[key] = val
    return obj


def _reject_json_constant(token: str) -> Any:
    raise TsvContractError("INVALID_PAYLOAD", f"Invalid JSON constant {bounded_diag(token)} in Desk TSV metadata.")


def _strict_json_loads(payload: str) -> Any:
    try:
        return json.loads(
            payload,
            object_pairs_hook=_no_duplicate_pairs_hook,
            parse_constant=_reject_json_constant,
        )
    except TsvContractError:
        raise
    except (json.JSONDecodeError, ValueError, TypeError) as err:
        raise TsvContractError("INVALID_PAYLOAD", f"Malformed Desk TSV metadata JSON: {err}") from err


def _validate_meta_line_shape(line: str) -> str:
    if "\r" in line or "\n" in line or not line.startswith(DESK_TSV_META_PREFIX):
        raise TsvContractError("INVALID_PAYLOAD", "Malformed Desk TSV metadata prefix or line ending.")
    if len(line.encode("utf-8")) > MAX_DESK_TSV_META_BYTES:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Desk TSV metadata exceeds {MAX_DESK_TSV_META_BYTES} byte limit.",
        )
    return line


def has_desk_tsv_metadata_marker(comments: Sequence[str]) -> bool:
    """Return True if any leading comment starts with a Desk TSV metadata marker."""
    return any(_DESK_META_MARKER_RE.match(str(c).lstrip().lower()) for c in comments)


def extract_desk_tsv_metadata_line(comments: Sequence[str]) -> Optional[str]:
    """Return the single Desk metadata comment line if present, or reject duplicates/oversize."""
    matches = [c for c in comments if _DESK_META_MARKER_RE.match(str(c).lstrip().lower())]
    if not matches:
        return None
    if len(matches) > 1:
        raise TsvContractError("INVALID_PAYLOAD", "Duplicate Desk TSV metadata record.")
    return _validate_meta_line_shape(str(matches[0]))


def _require_exact_int(
    value: Any,
    *,
    field_name: str,
    minimum: int,
    maximum: int,
    error_code: str = "INVALID_PAYLOAD",
) -> int:
    if type(value) is not int or value < minimum or value > maximum:
        raise TsvContractError(
            error_code,
            f"Invalid integer '{field_name}' {bounded_diag(value)} in Desk TSV metadata.",
        )
    return value


def _require_str(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Field '{field_name}' in Desk TSV metadata must be a string.",
        )
    return value


def _require_optional_str(value: Any, *, field_name: str) -> Optional[str]:
    if value is None:
        return None
    return _require_str(value, field_name=field_name)


def _require_key_set(
    obj: Any,
    *,
    allowed: FrozenSet[str],
    required: FrozenSet[str],
    label: str,
) -> Mapping[str, Any]:
    if not isinstance(obj, dict):
        raise TsvContractError("INVALID_PAYLOAD", f"Desk TSV metadata '{label}' must be an object.")
    keys = set(obj.keys())
    unknown = sorted(keys - allowed)
    if unknown:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Desk TSV metadata '{label}' contains unsupported key(s): {unknown[:4]}.",
        )
    missing = sorted(required - keys)
    if missing:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Desk TSV metadata '{label}' is missing required key(s): {missing[:4]}.",
        )
    return obj


def _validate_meta_session(raw: Any) -> Dict[str, str]:
    obj = _require_key_set(raw, allowed=_META_SESSION_KEYS, required=_META_SESSION_KEYS, label="session")
    text_mode = _require_str(obj["text_mode"], field_name="session.text_mode")
    if text_mode not in ("single", "multi"):
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata 'session.text_mode' must be single or multi.")
    session_meta = {key: _require_str(obj[key], field_name=f"session.{key}") for key in _META_SESSION_KEYS}
    validate_optional_safe_path_param(session_meta["slug"], field_name="session.slug")
    validate_optional_safe_path_param(session_meta["source_language"], field_name="session.source_language")
    return session_meta


def _validate_v3_opt_sentence_str(value: Any, field_name: str) -> Optional[str]:
    text = _validate_v3_nullable_text(value, field_name)
    if text is not None and not text.strip():
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid v3 sentence fact '{field_name}'.")
    return text


def is_exact_transfer_version(version: Any) -> bool:
    """Named version-dispatch helper: True strictly for self-describing exact transfer versions (v3, v4)."""
    return type(version) is int and version in (DESK_TSV_META_VERSION_V3, DESK_TSV_META_VERSION_V4)


def is_v4_transfer_version(version: Any) -> bool:
    """Named version-dispatch helper: True strictly for partial-member exact transfer version v4."""
    return type(version) is int and version == DESK_TSV_META_VERSION_V4


def is_exact_transfer_quality(quality: Any) -> bool:
    """Return True strictly for exact self-describing transfer qualities (exact_v3, exact_v4)."""
    return quality in (TRANSFER_QUALITY_EXACT_V3, TRANSFER_QUALITY_EXACT_V4)


def select_transfer_version_for_overview(has_partial_slots: bool) -> int:
    """Select conditional transfer version: v4 iff partial shared-slot Overview members exist, else v3."""
    return DESK_TSV_META_VERSION_V4 if has_partial_slots else DESK_TSV_META_VERSION_V3


def _validate_meta_sentence_optional_field(
    value: Any,
    key: str,
    pos: int,
    version: int,
) -> Optional[str]:
    field_name = f"sentences[{pos}].{key}"
    if not is_exact_transfer_version(version):
        return _require_optional_str(value, field_name=field_name)
    if key in _V3_SENTENCE_DEST_ROLES:
        return _validate_v3_translation_text(value, field_name)
    return _validate_v3_opt_sentence_str(value, field_name)


def _validate_meta_sentence_source(value: Any, pos: int, version: int) -> str:
    text = _require_str(value, field_name="sentence_source")
    if is_exact_transfer_version(version) and len(text) > MAX_V3_FACT_TEXT_CHARS:
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid v3 sentence fact 'sentences[{pos}].sentence_source'.")
    return text


def _validate_meta_sentence_item(
    raw: Any,
    pos: int,
    prev_idx: Optional[int],
    *,
    version: int = DESK_TSV_META_VERSION_V1,
) -> Dict[str, Any]:
    obj = _require_key_set(
        raw, allowed=_META_SENTENCE_KEYS, required=_META_SENTENCE_KEYS, label=f"sentences[{pos}]"
    )
    s_idx = _require_exact_int(
        obj["sentence_index"], field_name="sentence_index", minimum=0, maximum=bundle_contracts.MAX_COORD_INT
    )
    if prev_idx is not None and s_idx <= prev_idx:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata sentences must be strictly ordered and unique.")
    rec: Dict[str, Any] = {
        "sentence_index": s_idx,
        "sentence_source": _validate_meta_sentence_source(obj["sentence_source"], pos, version),
    }
    for key in _META_SENTENCE_OPTIONAL_KEYS:
        rec[key] = _validate_meta_sentence_optional_field(obj[key], key, pos, version)
    return rec


def _validate_meta_sentences(
    raw: Any,
    row_count: int,
    *,
    version: int = DESK_TSV_META_VERSION_V1,
) -> Tuple[List[Dict[str, Any]], Dict[int, Dict[str, Any]]]:
    if not isinstance(raw, list) or len(raw) > MAX_DESK_TSV_ROWS:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata 'sentences' must be a bounded array.")
    if row_count > 0 and not raw:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata is missing sentence records for data rows.")
    result: List[Dict[str, Any]] = []
    by_idx: Dict[int, Dict[str, Any]] = {}
    prev_idx: Optional[int] = None
    for pos, item in enumerate(raw):
        rec = _validate_meta_sentence_item(item, pos, prev_idx, version=version)
        prev_idx = rec["sentence_index"]
        result.append(rec)
        by_idx[prev_idx] = rec
    return result, by_idx


def _validate_explicit_extra_keys(raw: Any, plan: TsvHeaderPlan, pos: int) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise TsvContractError("INVALID_PAYLOAD", f"rows[{pos}].explicit_extra_keys must be an array.")
    seen: Set[str] = set()
    clean_keys: List[str] = []
    for item in raw:
        key = _require_str(item, field_name=f"rows[{pos}].explicit_extra_keys[]")
        idx = plan.index_by_norm.get(key.strip().lower())
        if idx is None or idx in plan.consumed_indices:
            raise TsvContractError("INVALID_PAYLOAD", f"Invalid explicit_extra_key {bounded_diag(key)} at row {pos}.")
        clean_k = plan.clean_headers[idx]
        if clean_k in seen:
            raise TsvContractError("INVALID_PAYLOAD", f"Invalid explicit_extra_key {bounded_diag(key)} at row {pos}.")
        seen.add(clean_k)
        clean_keys.append(clean_k)
    return tuple(clean_keys)


def _check_visible_coord(plan: TsvHeaderPlan, row: Sequence[str], role: str, expected: int, pos: int) -> None:
    if not plan.has(role):
        return
    raw_cell = plan.cell(row, role).strip()
    if not raw_cell:
        return
    parsed = _parse_optional_coord_cells([raw_cell], label=role, session_zid=f"row-{pos + 1}")[0]
    if parsed != expected:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Desk TSV metadata '{role}' conflicts with visible cell at row {pos + 1}.",
        )


def _assert_visible_text(
    plan: TsvHeaderPlan,
    row: Sequence[str],
    role: str,
    expected: Any,
    label: str,
    pos: int,
) -> None:
    if not plan.has(role):
        return
    exp_text = "" if expected is None else str(expected)
    if plan.cell(row, role) != exp_text:
        raise TsvContractError("INVALID_PAYLOAD", f"Desk TSV metadata '{label}' mismatch at row {pos + 1}.")


def _check_visible_row_agreement(
    entry: Mapping[str, Any],
    sent: Mapping[str, Any],
    plan: TsvHeaderPlan,
    row: Sequence[str],
    pos: int,
) -> None:
    _check_visible_coord(plan, row, "sentence_index", entry["sentence_index"], pos)
    _check_visible_coord(plan, row, "token_order", entry["token_order"], pos)
    for role in ("quotation", "lemma", "word_provenance"):
        _assert_visible_text(plan, row, role, entry[role], role, pos)
    for role, field in _META_SENT_VISIBLE_PAIRS:
        _assert_visible_text(plan, row, role, sent[field], field, pos)


def _validate_meta_row_item(
    raw: Any,
    pos: int,
    row: Sequence[str],
    plan: TsvHeaderPlan,
    sents_by_idx: Mapping[int, Mapping[str, Any]],
) -> Dict[str, Any]:
    obj = _require_key_set(
        raw, allowed=_META_ROW_ALLOWED_KEYS, required=_META_ROW_REQUIRED_KEYS, label=f"rows[{pos}]"
    )
    ordinal = _require_exact_int(obj["ordinal"], field_name="ordinal", minimum=0, maximum=MAX_DESK_TSV_ROWS)
    if ordinal != pos:
        raise TsvContractError("INVALID_PAYLOAD", f"Desk TSV metadata row order mismatch at ordinal {pos}.")
    s_idx = _require_exact_int(
        obj["sentence_index"], field_name="sentence_index", minimum=0, maximum=bundle_contracts.MAX_COORD_INT
    )
    if s_idx not in sents_by_idx:
        raise TsvContractError("INVALID_PAYLOAD", f"Desk TSV metadata row {pos} references unknown sentence_index.")
    t_ord = _require_exact_int(
        obj["token_order"], field_name="token_order", minimum=0, maximum=bundle_contracts.MAX_COORD_INT
    )
    digest = _require_str(obj["row_sha256"], field_name="row_sha256")
    expected_digest = compute_tsv_row_sha256(row, header_count=len(plan.clean_headers))
    if not _SHA256_HEX_RE.match(digest) or digest != expected_digest:
        raise TsvContractError("INVALID_PAYLOAD", f"Desk TSV metadata row checksum mismatch at row {pos + 1}.")
    entry = {
        "ordinal": ordinal,
        "sentence_index": s_idx,
        "token_order": t_ord,
        "quotation": _require_str(obj["quotation"], field_name="quotation"),
        "lemma": _require_str(obj["lemma"], field_name="lemma"),
        "row_sha256": digest,
        "word_provenance": _require_optional_str(obj.get("word_provenance"), field_name="word_provenance"),
        "explicit_extra_keys": _validate_explicit_extra_keys(obj.get("explicit_extra_keys"), plan, pos),
    }
    _check_visible_row_agreement(entry, sents_by_idx[s_idx], plan, row, pos)
    return entry


def _validate_entry_coords_unique(coords: Sequence[Tuple[int, int, Any, Any]], session_zid: str) -> None:
    try:
        bundle_contracts.validate_unique_occurrence_coords(coords, session_zid or "desk-tsv")
    except bundle_contracts.BundleContractError as err:
        raise TsvContractError("INVALID_PAYLOAD", err.message) from err


def _validate_meta_rows(
    raw: Any,
    row_count: int,
    data_rows: Sequence[Sequence[str]],
    plan: TsvHeaderPlan,
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    session_zid: str,
) -> List[Dict[str, Any]]:
    if not isinstance(raw, list) or len(raw) != row_count or len(data_rows) != row_count:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata row_count does not match logical rows.")
    entries = [
        _validate_meta_row_item(raw[pos], pos, data_rows[pos], plan, sents_by_idx)
        for pos in range(row_count)
    ]
    coords = [(e["sentence_index"], e["token_order"], e["lemma"], e["quotation"]) for e in entries]
    _validate_entry_coords_unique(coords, session_zid)
    return entries


def compute_overview_slot_constituents_sha256(
    sentence_index: int,
    token_order: int,
    sentence_source: str,
    member_rows: Sequence[Mapping[str, Any]],
) -> str:
    """Compute a deterministic SHA-256 digest binding an Overview slot to its ordered members."""
    ordered = sorted(member_rows, key=lambda rec: int(rec["ordinal"]))
    payload = {
        "s": int(sentence_index),
        "t": int(token_order),
        "src": str(sentence_source or ""),
        "members": [
            [int(r["ordinal"]), str(r["quotation"]), str(r["lemma"]), str(r["row_sha256"])]
            for r in ordered
        ],
    }
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _group_meta_rows_by_slot(
    rows_meta: Sequence[Mapping[str, Any]],
) -> Dict[Tuple[int, int], List[Mapping[str, Any]]]:
    slots: Dict[Tuple[int, int], List[Mapping[str, Any]]] = {}
    for row_meta in rows_meta:
        coord = (int(row_meta["sentence_index"]), int(row_meta["token_order"]))
        slots.setdefault(coord, []).append(row_meta)
    return slots


def compute_v4_overview_subset_sha256(
    constituents_sha256: str,
    sentence_index: int,
    token_order: int,
    target_lemmas: Sequence[str],
) -> str:
    """Compute UTF-8 compact JSON (ensure_ascii=False) SHA-256 binding a v4 partial slot subset."""
    payload = [str(constituents_sha256), int(sentence_index), int(token_order), [str(lem) for lem in target_lemmas]]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_v4_overview_members_sha256(
    overview_slots: Sequence[Mapping[str, Any]],
    subset_sha_by_coord: Mapping[Tuple[int, int], str],
) -> str:
    """Compute UTF-8 compact JSON (ensure_ascii=False) SHA-256 binding ordered v4 slot scopes and subsets."""
    rows = [
        [
            str(slot["constituents_sha256"]),
            str(slot["scope"]),
            subset_sha_by_coord.get((int(slot["sentence_index"]), int(slot["token_order"]))),
        ]
        for slot in overview_slots
    ]
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _validate_meta_overview_item_common(
    obj: Mapping[str, Any],
    pos: int,
    prev_coord: Optional[Tuple[int, int]],
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    slot_rows_map: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
) -> Tuple[Tuple[int, int], str]:
    s_idx = _require_exact_int(
        obj["sentence_index"], field_name="sentence_index", minimum=0, maximum=bundle_contracts.MAX_COORD_INT
    )
    t_ord = _require_exact_int(
        obj["token_order"], field_name="token_order", minimum=0, maximum=bundle_contracts.MAX_COORD_INT
    )
    coord = (s_idx, t_ord)
    if prev_coord is not None and coord <= prev_coord:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            "Desk TSV metadata overview_selections must be strictly ordered and unique.",
        )
    slot_rows = slot_rows_map.get(coord)
    if s_idx not in sents_by_idx or not slot_rows:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Desk TSV metadata overview_selections[{pos}] references missing occurrence {coord}.",
        )
    digest = _require_str(obj["constituents_sha256"], field_name="constituents_sha256")
    expected = compute_overview_slot_constituents_sha256(
        s_idx, t_ord, sents_by_idx[s_idx]["sentence_source"], slot_rows
    )
    if not _SHA256_HEX_RE.match(digest) or digest != expected:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Desk TSV metadata overview_selections[{pos}] constituents checksum mismatch.",
        )
    return coord, digest


def _validate_meta_overview_item(
    raw: Any,
    pos: int,
    prev_coord: Optional[Tuple[int, int]],
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    slot_rows_map: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
) -> Tuple[int, int]:
    obj = _require_key_set(
        raw,
        allowed=_META_OVERVIEW_KEYS,
        required=_META_OVERVIEW_KEYS,
        label=f"overview_selections[{pos}]",
    )
    coord, _ = _validate_meta_overview_item_common(obj, pos, prev_coord, sents_by_idx, slot_rows_map)
    return coord


def _validate_meta_overview_selections(
    raw: Any,
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
) -> List[Tuple[int, int]]:
    if not isinstance(raw, list) or len(raw) > MAX_DESK_TSV_ROWS:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata 'overview_selections' must be a bounded array.")
    slot_rows_map = _group_meta_rows_by_slot(rows_meta)
    coords: List[Tuple[int, int]] = []
    prev_coord: Optional[Tuple[int, int]] = None
    for pos, item in enumerate(raw):
        coord = _validate_meta_overview_item(item, pos, prev_coord, sents_by_idx, slot_rows_map)
        prev_coord = coord
        coords.append(coord)
    return coords


def _validate_v4_overview_slot_item(
    raw: Any,
    pos: int,
    prev_coord: Optional[Tuple[int, int]],
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    slot_rows_map: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
) -> Dict[str, Any]:
    obj = _require_key_set(
        raw,
        allowed=_META_V4_OVERVIEW_KEYS,
        required=_META_V4_OVERVIEW_KEYS,
        label=f"overview_selections[{pos}]",
    )
    coord, digest = _validate_meta_overview_item_common(obj, pos, prev_coord, sents_by_idx, slot_rows_map)
    scope = _require_str(obj["scope"], field_name=f"overview_selections[{pos}].scope")
    if scope not in _META_V4_OVERVIEW_SCOPES:
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid v4 overview scope {bounded_diag(scope)} at {coord}.")
    return {
        "sentence_index": coord[0],
        "token_order": coord[1],
        "constituents_sha256": digest,
        "scope": scope,
    }


def _v4_unique_slot_lemmas(slot_rows: Sequence[Mapping[str, Any]], coord: Tuple[int, int]) -> Set[str]:
    if len(slot_rows) < 2:
        raise TsvContractError("INVALID_PAYLOAD", f"v4 partial slot {coord} requires at least 2 constituents.")
    lemmas: Set[str] = set()
    for row_meta in slot_rows:
        norm = bundle_contracts.normalize_lemma_key(row_meta.get("lemma"))
        if not norm or norm in lemmas:
            raise TsvContractError("INVALID_PAYLOAD", f"v4 partial slot {coord} has ambiguous or blank lemma.")
        lemmas.add(norm)
    return lemmas


def _validate_v4_single_target_lemma(
    raw_lem: Any,
    prev_lem: Optional[str],
    slot_lemmas: Set[str],
    coord: Tuple[int, int],
    pos: int,
) -> str:
    lem = _require_str(raw_lem, field_name=f"overview_members[{pos}].target_lemmas[]")
    if not lem or lem != bundle_contracts.normalize_lemma_key(lem):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"v4 overview_members[{pos}] contains unnormalized or blank lemma at {coord}.",
        )
    if prev_lem is not None and lem <= prev_lem:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"v4 overview_members[{pos}].target_lemmas must be strictly sorted and unique at {coord}.",
        )
    if lem not in slot_lemmas:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"v4 overview_members[{pos}] lemma {bounded_diag(lem)} does not match any constituent at {coord}.",
        )
    return lem


def _validate_v4_target_lemmas(
    raw_list: Any,
    slot_rows: Sequence[Mapping[str, Any]],
    coord: Tuple[int, int],
    pos: int,
) -> List[str]:
    slot_lemmas = _v4_unique_slot_lemmas(slot_rows, coord)
    if not isinstance(raw_list, list) or not raw_list or len(raw_list) >= len(slot_rows):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"v4 overview_members[{pos}].target_lemmas must be a non-empty proper subset at {coord}.",
        )
    lemmas: List[str] = []
    prev_lem: Optional[str] = None
    for raw_lem in raw_list:
        lem = _validate_v4_single_target_lemma(raw_lem, prev_lem, slot_lemmas, coord, pos)
        prev_lem = lem
        lemmas.append(lem)
    return lemmas


def _validate_v4_member_item(
    raw: Any,
    pos: int,
    prev_coord: Optional[Tuple[int, int]],
    partial_digests: Mapping[Tuple[int, int], str],
    slot_rows_map: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
) -> Dict[str, Any]:
    obj = _require_key_set(
        raw,
        allowed=_META_V4_OVERVIEW_MEMBER_KEYS,
        required=_META_V4_OVERVIEW_MEMBER_KEYS,
        label=f"overview_members[{pos}]",
    )
    s_idx = _require_exact_int(
        obj["sentence_index"], field_name="sentence_index", minimum=0, maximum=bundle_contracts.MAX_COORD_INT
    )
    t_ord = _require_exact_int(
        obj["token_order"], field_name="token_order", minimum=0, maximum=bundle_contracts.MAX_COORD_INT
    )
    coord = (s_idx, t_ord)
    if prev_coord is not None and coord <= prev_coord:
        raise TsvContractError("INVALID_PAYLOAD", "v4 overview_members must be strictly ordered and unique.")
    slot_digest = partial_digests.get(coord)
    if slot_digest is None:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"v4 overview_members[{pos}] coordinate {coord} does not match a partial overview slot.",
        )
    target_lemmas = _validate_v4_target_lemmas(obj["target_lemmas"], slot_rows_map[coord], coord, pos)
    sub_sha = _require_str(obj["subset_sha256"], field_name=f"overview_members[{pos}].subset_sha256")
    expected_sub = compute_v4_overview_subset_sha256(slot_digest, s_idx, t_ord, target_lemmas)
    if not _SHA256_HEX_RE.match(sub_sha) or sub_sha != expected_sub:
        raise TsvContractError("INVALID_PAYLOAD", f"v4 overview_members[{pos}] subset_sha256 mismatch.")
    return {
        "sentence_index": s_idx,
        "token_order": t_ord,
        "target_lemmas": target_lemmas,
        "subset_sha256": sub_sha,
    }


def _collect_v4_overview_slots(
    raw: Any,
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    slot_rows_map: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
) -> Tuple[List[Dict[str, Any]], Dict[Tuple[int, int], str]]:
    if not isinstance(raw, list) or len(raw) > MAX_DESK_TSV_ROWS:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata 'overview_selections' must be a bounded array.")
    slots: List[Dict[str, Any]] = []
    partial_digests: Dict[Tuple[int, int], str] = {}
    prev_coord: Optional[Tuple[int, int]] = None
    for pos, item in enumerate(raw):
        slot = _validate_v4_overview_slot_item(item, pos, prev_coord, sents_by_idx, slot_rows_map)
        coord = (slot["sentence_index"], slot["token_order"])
        prev_coord = coord
        slots.append(slot)
        if slot["scope"] == "partial":
            partial_digests[coord] = slot["constituents_sha256"]
    if not partial_digests:
        raise TsvContractError("INVALID_PAYLOAD", "v4 transfer requires at least one partial overview slot.")
    return slots, partial_digests


def _build_v4_overview_entries(
    slots: Sequence[Mapping[str, Any]],
    members_by_coord: Mapping[Tuple[int, int], Sequence[str]],
) -> List[Any]:
    entries: List[Any] = []
    for slot in slots:
        coord = (int(slot["sentence_index"]), int(slot["token_order"]))
        if slot["scope"] == "whole":
            entries.append(coord)
        else:
            for lem in members_by_coord[coord]:
                entries.append((coord[0], coord[1], lem))
    return entries


def _collect_v4_overview_members(
    raw_members: Any,
    partial_digests: Mapping[Tuple[int, int], str],
    slot_rows_map: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
) -> Tuple[List[Dict[str, Any]], Dict[Tuple[int, int], List[str]], Dict[Tuple[int, int], str]]:
    if not isinstance(raw_members, list) or not raw_members or len(raw_members) > MAX_DESK_TSV_ROWS:
        raise TsvContractError("INVALID_PAYLOAD", "v4 overview_members must be a non-empty bounded array.")
    members: List[Dict[str, Any]] = []
    members_by_coord: Dict[Tuple[int, int], List[str]] = {}
    subset_sha_by_coord: Dict[Tuple[int, int], str] = {}
    prev_coord: Optional[Tuple[int, int]] = None
    for pos, raw_item in enumerate(raw_members):
        mem = _validate_v4_member_item(raw_item, pos, prev_coord, partial_digests, slot_rows_map)
        coord = (mem["sentence_index"], mem["token_order"])
        prev_coord = coord
        members.append(mem)
        members_by_coord[coord] = mem["target_lemmas"]
        subset_sha_by_coord[coord] = mem["subset_sha256"]
    if set(members_by_coord.keys()) != set(partial_digests.keys()):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            "v4 overview_members must match partial overview_selections slots 1:1.",
        )
    return members, members_by_coord, subset_sha_by_coord


def _validate_meta_v4_overview(
    obj: Mapping[str, Any],
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
) -> Tuple[List[Any], List[Dict[str, Any]], str]:
    slot_rows_map = _group_meta_rows_by_slot(rows_meta)
    slots, partial_digests = _collect_v4_overview_slots(obj["overview_selections"], sents_by_idx, slot_rows_map)
    members, members_by_coord, subset_sha_by_coord = _collect_v4_overview_members(
        obj["overview_members"], partial_digests, slot_rows_map
    )
    ov_mem_sha = _require_str(obj["overview_members_sha256"], field_name="overview_members_sha256")
    expected_mem_sha = compute_v4_overview_members_sha256(slots, subset_sha_by_coord)
    if not _SHA256_HEX_RE.match(ov_mem_sha) or ov_mem_sha != expected_mem_sha:
        raise TsvContractError("INVALID_PAYLOAD", "v4 overview_members_sha256 checksum mismatch.")
    return _build_v4_overview_entries(slots, members_by_coord), members, ov_mem_sha


def _validate_legacy_ev_key(obj: Mapping[str, Any], pos: int) -> str:
    key_str = _require_str(obj["key"], field_name=f"legacy_evidence[{pos}].key")
    norm_key = key_str.strip().lower()
    if not norm_key or len(key_str) > MAX_LEGACY_EVIDENCE_KEY_CHARS:
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid legacy_evidence[{pos}].key length.")
    if norm_key in FORBIDDEN_LEGACY_EVIDENCE_KEYS:
        raise TsvContractError("INVALID_PAYLOAD", f"Forbidden key in legacy_evidence[{pos}].")
    return key_str


def _validate_legacy_ev_strings(obj: Mapping[str, Any], pos: int) -> Tuple[str, str, str, str]:
    key_str = _validate_legacy_ev_key(obj, pos)
    value_str = _require_str(obj["value"], field_name=f"legacy_evidence[{pos}].value")
    if len(value_str) > MAX_LEGACY_EVIDENCE_VALUE_CHARS:
        raise TsvContractError("INVALID_PAYLOAD", f"Oversized legacy_evidence[{pos}].value.")
    target_str = _require_str(obj["target"], field_name=f"legacy_evidence[{pos}].target")
    if not target_str.strip() or len(target_str) > MAX_LEGACY_EVIDENCE_KEY_CHARS:
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid legacy_evidence[{pos}].target.")
    kind_str = _require_str(obj["kind"], field_name=f"legacy_evidence[{pos}].kind")
    if kind_str not in LEGACY_EVIDENCE_KINDS:
        raise TsvContractError("INVALID_PAYLOAD", f"Unsupported legacy_evidence[{pos}].kind.")
    return key_str, value_str, target_str, kind_str


def _is_visible_extra_header(plan: TsvHeaderPlan, key_str: str) -> bool:
    idx = plan.index_by_norm.get(key_str.strip().lower())
    return idx is not None and idx not in plan.consumed_indices and plan.clean_headers[idx] == key_str


def _role_names_for_index(plan: TsvHeaderPlan, idx: int) -> Set[str]:
    return {role for role, r_idx in plan.role_indices.items() if r_idx == idx}


def _allowed_role_alias_targets(plan: TsvHeaderPlan, norm_key: str) -> Set[str]:
    targets: Set[str] = set()
    base_role = _BASE_ALIAS_TO_ROLE.get(norm_key)
    if base_role is not None:
        targets.add(base_role)
        role_col = plan.col(base_role)
        if role_col is not None:
            targets.add(plan.clean_headers[role_col])
    if norm_key in _DERIVED_CONTEXT_COLS:
        targets.add(norm_key)
    idx = plan.index_by_norm.get(norm_key)
    if idx is not None and idx in plan.consumed_indices:
        targets.add(plan.clean_headers[idx])
        targets.update(_role_names_for_index(plan, idx))
    return targets


def _resolve_non_role_target_idx(plan: TsvHeaderPlan, target_str: str, norm_target: str) -> Optional[int]:
    target_idx = plan.index_by_norm.get(norm_target)
    if target_idx is None or target_idx in plan.consumed_indices:
        return None
    return target_idx if plan.clean_headers[target_idx] == target_str else None


def _is_valid_non_role_legacy_ev(
    plan: TsvHeaderPlan,
    key_str: str,
    value_str: str,
    target_str: str,
    kind_str: str,
    row_cells: Sequence[str],
    explicit_extra_keys: Sequence[str],
) -> bool:
    norm_key = key_str.strip().lower()
    norm_target = target_str.strip().lower()
    if norm_key != norm_target or key_str == target_str:
        return False
    target_idx = _resolve_non_role_target_idx(plan, target_str, norm_target)
    if target_idx is None:
        return False
    visible = _raw_cell_text(row_cells, target_idx)
    if kind_str == "padded_header":
        return value_str == visible
    return visible != "" or target_str in explicit_extra_keys


def _validate_legacy_ev_semantics(
    key_str: str,
    value_str: str,
    target_str: str,
    kind_str: str,
    plan: TsvHeaderPlan,
    row_cells: Sequence[str],
    explicit_extra_keys: Sequence[str],
    pos: int,
) -> None:
    if _is_visible_extra_header(plan, key_str):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Desk TSV metadata legacy_evidence[{pos}] cannot collide with visible header column.",
        )
    if kind_str == "role_alias":
        if target_str not in _allowed_role_alias_targets(plan, key_str.strip().lower()):
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"Desk TSV metadata legacy_evidence[{pos}] role_alias does not bind to a recognized relational role.",
            )
        return
    if not _is_valid_non_role_legacy_ev(
        plan, key_str, value_str, target_str, kind_str, row_cells, explicit_extra_keys
    ):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"Desk TSV metadata legacy_evidence[{pos}] {kind_str} does not bind to a visible non-role header.",
        )


def _validate_legacy_ev_item(
    raw: Any,
    pos: int,
    prev_sort_key: Optional[Tuple[int, str]],
    rows_meta: Sequence[Mapping[str, Any]],
    data_rows: Sequence[Sequence[str]],
    plan: TsvHeaderPlan,
) -> Dict[str, Any]:
    obj = _require_key_set(
        raw,
        allowed=_META_LEGACY_EVIDENCE_KEYS,
        required=_META_LEGACY_EVIDENCE_KEYS,
        label=f"legacy_evidence[{pos}]",
    )
    if not rows_meta:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata legacy_evidence requires data rows.")
    ordinal = _require_exact_int(obj["ordinal"], field_name="ordinal", minimum=0, maximum=len(rows_meta) - 1)
    key_str, value_str, target_str, kind_str = _validate_legacy_ev_strings(obj, pos)
    _validate_legacy_ev_semantics(
        key_str,
        value_str,
        target_str,
        kind_str,
        plan,
        data_rows[ordinal],
        rows_meta[ordinal]["explicit_extra_keys"],
        pos,
    )
    sort_key = (ordinal, key_str)
    if prev_sort_key is not None and sort_key <= prev_sort_key:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            "Desk TSV metadata legacy_evidence must be strictly ordered and unique by (ordinal, key).",
        )
    digest = _require_str(obj["row_sha256"], field_name="row_sha256")
    if not _SHA256_HEX_RE.match(digest) or digest != rows_meta[ordinal]["row_sha256"]:
        raise TsvContractError("INVALID_PAYLOAD", f"Desk TSV metadata legacy_evidence[{pos}] row checksum mismatch.")
    return {
        "ordinal": ordinal,
        "key": key_str,
        "value": value_str,
        "target": target_str,
        "kind": kind_str,
        "row_sha256": digest,
    }


def _validate_meta_legacy_evidence(
    raw: Any,
    rows_meta: Sequence[Mapping[str, Any]],
    data_rows: Sequence[Sequence[str]],
    plan: TsvHeaderPlan,
) -> List[Dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_LEGACY_EVIDENCE_TOTAL:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata 'legacy_evidence' must be a bounded array.")
    items: List[Dict[str, Any]] = []
    per_row_counts: Dict[int, int] = {}
    prev_sort_key: Optional[Tuple[int, str]] = None
    for pos, raw_item in enumerate(raw):
        entry = _validate_legacy_ev_item(raw_item, pos, prev_sort_key, rows_meta, data_rows, plan)
        prev_sort_key = (entry["ordinal"], entry["key"])
        row_cnt = per_row_counts.get(entry["ordinal"], 0) + 1
        if row_cnt > MAX_LEGACY_EVIDENCE_PER_ROW:
            raise TsvContractError("INVALID_PAYLOAD", "Too many legacy_evidence entries for a single row.")
        per_row_counts[entry["ordinal"]] = row_cnt
        items.append(entry)
    return items


def reject_forbidden_http_import_path_params(
    qs: Mapping[str, Sequence[str]],
    body: Optional[Mapping[str, Any]] = None,
) -> None:
    """Reject any caller-supplied filesystem or mapping path parameter on HTTP TSV import routes."""
    for raw_k in qs.keys():
        if str(raw_k).strip().lower() in FORBIDDEN_HTTP_IMPORT_PATH_KEYS:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"HTTP TSV import does not accept filesystem or mapping path parameter {bounded_diag(raw_k)}. "
                "Use an owner-controlled local legacy workflow for verified mapping files.",
            )
    if not isinstance(body, Mapping):
        return
    for raw_k in body.keys():
        if str(raw_k).strip().lower() in FORBIDDEN_HTTP_IMPORT_PATH_KEYS:
            raise TsvContractError(
                "INVALID_PAYLOAD",
                f"HTTP TSV import does not accept filesystem or mapping path parameter {bounded_diag(raw_k)}. "
                "Use an owner-controlled local legacy workflow for verified mapping files.",
            )


def _validate_meta_root_for_version(raw_obj: Any) -> Tuple[int, Mapping[str, Any]]:
    if not isinstance(raw_obj, dict):
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata 'root' must be an object.")
    if "version" not in raw_obj:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata 'root' is missing required key(s): ['version'].")
    version = _require_exact_int(raw_obj["version"], field_name="version", minimum=1, maximum=1000)
    spec = _META_ROOT_KEY_SPECS.get(version)
    if spec is None:
        raise TsvContractError("INVALID_PAYLOAD", f"Unsupported Desk TSV metadata version {version}.")
    allowed, required = spec
    return version, _require_key_set(raw_obj, allowed=allowed, required=required, label="root")


def _canonical_reserved_v3_expectation(norm_header: str) -> Optional[Tuple[str, FrozenSet[str]]]:
    if norm_header in FORBIDDEN_LEGACY_EVIDENCE_KEYS:
        return ("forbidden", frozenset())
    if norm_header in _DERIVED_CONTEXT_COLS:
        return ("derived_context", frozenset({norm_header}))
    sec_role = _V3_SECONDARY_CANONICAL_HEADERS.get(norm_header)
    if sec_role is not None:
        return ("secondary_form", frozenset({sec_role}))
    base_role = _BASE_ALIAS_TO_ROLE.get(norm_header)
    if base_role is None:
        return None
    v3_role = _PLAN_ROLE_TO_V3_ROLE.get(base_role)
    if v3_role is None:
        return ("forbidden", frozenset())
    if v3_role in _V3_SENTENCE_DEST_ROLES:
        return ("relational", _V3_SENTENCE_DEST_ROLES)
    return ("relational", frozenset({v3_role}))


def _assert_v3_binding_respects_reserved(header: str, kind: str, role: Optional[str], pos: int) -> None:
    norm_header = header.strip().lower()
    reserved = _canonical_reserved_v3_expectation(norm_header)
    if reserved is None:
        return
    exp_kind, allowed_roles = reserved
    if exp_kind == "forbidden" or kind != exp_kind or role not in allowed_roles:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"v3 header_bindings[{pos}] illegally rebinds reserved header {bounded_diag(header)}.",
        )


def _validate_v3_binding_role(kind: str, raw_role: Any, pos: int) -> Optional[str]:
    if kind == "extra":
        if raw_role is not None:
            raise TsvContractError("INVALID_PAYLOAD", f"v3 extra header_bindings[{pos}].role must be null.")
        return None
    role = _require_str(raw_role, field_name=f"header_bindings[{pos}].role")
    allow_map = {
        "relational": V3_RELATIONAL_ROLES,
        "derived_context": _DERIVED_CONTEXT_COLS,
        "secondary_form": V3_SECONDARY_FORM_ROLES,
    }
    if role not in allow_map[kind]:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"v3 header_bindings[{pos}] has unsupported {kind} role {bounded_diag(role)}.",
        )
    return role


def _record_unique_v3_role(
    seen_roles: Dict[str, Set[str]],
    kind: str,
    role: Optional[str],
    pos: int,
) -> None:
    if role is None:
        return
    bucket = seen_roles.setdefault(kind, set())
    if role in bucket:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"v3 header_bindings[{pos}] assigns duplicate {kind} role {bounded_diag(role)}.",
        )
    bucket.add(role)


def _validate_v3_binding_header(raw_header: Any, expected_header: str, pos: int) -> str:
    header = _require_str(raw_header, field_name=f"header_bindings[{pos}].header")
    if header != expected_header or not header or len(header) > MAX_LEGACY_EVIDENCE_KEY_CHARS:
        raise TsvContractError("INVALID_PAYLOAD", f"v3 header_bindings[{pos}] header mismatch.")
    return header


def _validate_v3_single_binding(
    raw: Any,
    pos: int,
    expected_header: str,
    seen_roles: Dict[str, Set[str]],
) -> Dict[str, Any]:
    obj = _require_key_set(
        raw, allowed=_META_V3_BINDING_KEYS, required=_META_V3_BINDING_KEYS, label=f"header_bindings[{pos}]"
    )
    idx = _require_exact_int(obj["index"], field_name=f"header_bindings[{pos}].index", minimum=0, maximum=10000)
    if idx != pos:
        raise TsvContractError("INVALID_PAYLOAD", f"v3 header_bindings[{pos}] index mismatch ({idx}).")
    header = _validate_v3_binding_header(obj["header"], expected_header, pos)
    kind = _require_str(obj["kind"], field_name=f"header_bindings[{pos}].kind")
    if kind not in V3_BINDING_KINDS:
        raise TsvContractError("INVALID_PAYLOAD", f"v3 header_bindings[{pos}] has invalid kind.")
    role = _validate_v3_binding_role(kind, obj["role"], pos)
    _assert_v3_binding_respects_reserved(header, kind, role, pos)
    _record_unique_v3_role(seen_roles, kind, role, pos)
    return {"index": idx, "header": header, "kind": kind, "role": role}


def _validate_v3_header_bindings(
    raw: Any,
    clean_headers: Sequence[str],
) -> List[Dict[str, Any]]:
    if not isinstance(raw, list) or len(raw) != len(clean_headers):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            "v3 header_bindings must declare exactly one binding per ordered header column.",
        )
    seen_roles: Dict[str, Set[str]] = {}
    return [
        _validate_v3_single_binding(raw[pos], pos, clean_headers[pos], seen_roles)
        for pos in range(len(clean_headers))
    ]


def _collect_v3_plan_indices(
    bindings: Sequence[Mapping[str, Any]],
) -> Tuple[Dict[str, int], Set[int], Optional[int], Optional[int]]:
    role_indices: Dict[str, int] = {}
    consumed: Set[int] = set()
    secondary: Dict[str, int] = {}
    for b in bindings:
        col_idx = int(b["index"])
        kind = b["kind"]
        role = b["role"]
        if kind == "relational":
            role_indices[_V3_ROLE_TO_PLAN_ROLE[role]] = col_idx
            consumed.add(col_idx)
        elif kind == "derived_context":
            consumed.add(col_idx)
        elif kind == "secondary_form":
            secondary[role] = col_idx
    return role_indices, consumed, secondary.get("word_source_2"), secondary.get("word_source_inflected_form_2")


def build_tsv_header_plan_from_v3_bindings(
    headers: Sequence[str],
    header_bindings: Any,
) -> Tuple[TsvHeaderPlan, List[Dict[str, Any]]]:
    """Validate v3 ordered header_bindings and build the authoritative TsvHeaderPlan."""
    if not headers:
        raise TsvContractError("INVALID_PAYLOAD", "TSV input is missing a header row.")
    clean_headers, norm_headers, index_by_norm = _normalize_headers(headers)
    bindings = _validate_v3_header_bindings(header_bindings, clean_headers)
    role_indices, consumed, ws2_idx, inf2_idx = _collect_v3_plan_indices(bindings)
    plan = TsvHeaderPlan(
        raw_headers=tuple(str(h) for h in headers),
        clean_headers=clean_headers,
        norm_headers=norm_headers,
        index_by_norm=index_by_norm,
        role_indices=role_indices,
        consumed_indices=frozenset(consumed),
        wordsource2_index=ws2_idx,
        inflected2_index=inf2_idx,
    )
    return plan, bindings


def _validate_v3_nullable_text(value: Any, field_name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or value == "" or len(value) > MAX_V3_FACT_TEXT_CHARS:
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid v3 word_facts '{field_name}'.")
    return value


def _validate_v3_translation_text(value: Any, field_name: str) -> Optional[str]:
    text = _validate_v3_nullable_text(value, field_name)
    if text is None:
        return None
    cleaned = text.strip()
    if not cleaned or is_stored_translation_failure(cleaned):
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid v3 translation fact '{field_name}'.")
    return text


def _validate_v3_gender(value: Any, field_name: str) -> Optional[str]:
    text = _validate_v3_nullable_text(value, field_name)
    if text is not None and text not in V3_VALID_GENDER_CODES:
        raise TsvContractError("INVALID_PAYLOAD", f"Invalid v3 gender fact '{field_name}'.")
    return text


def _validate_v3_fact_element(pos: int, idx: int, value: Any) -> Any:
    field_name = f"word_facts[{pos}].{V3_WORD_FACT_FIELDS[idx]}"
    if idx in _V3_NULLABLE_TEXT_INDICES:
        return _validate_v3_nullable_text(value, field_name)
    if idx == 4:
        return _validate_v3_gender(value, field_name)
    if idx in _V3_TRANSLATION_INDICES:
        return _validate_v3_translation_text(value, field_name)
    if idx == 7:
        return _require_exact_int(value, field_name=field_name, minimum=0, maximum=1)
    return _require_exact_int(value, field_name=field_name, minimum=1, maximum=bundle_contracts.MAX_COORD_INT)


def _validate_v3_word_fact_row(raw_row: Any, pos: int) -> Tuple[Dict[str, Any], List[Any]]:
    if not isinstance(raw_row, list) or len(raw_row) != len(V3_WORD_FACT_FIELDS):
        raise TsvContractError(
            "INVALID_PAYLOAD",
            f"v3 word_facts[{pos}] must be a {len(V3_WORD_FACT_FIELDS)}-element array.",
        )
    typed_list = [_validate_v3_fact_element(pos, idx, raw_row[idx]) for idx in range(len(V3_WORD_FACT_FIELDS))]
    return dict(zip(V3_WORD_FACT_FIELDS, typed_list)), typed_list


def _validate_v3_word_facts(
    raw: Any,
    row_count: int,
) -> Tuple[List[Dict[str, Any]], List[List[Any]]]:
    if not isinstance(raw, list) or len(raw) != row_count:
        raise TsvContractError("INVALID_PAYLOAD", "v3 word_facts length does not match row_count.")
    dicts: List[Dict[str, Any]] = []
    arrays: List[List[Any]] = []
    for pos in range(row_count):
        f_dict, f_arr = _validate_v3_word_fact_row(raw[pos], pos)
        dicts.append(f_dict)
        arrays.append(f_arr)
    return dicts, arrays


def compute_v3_facts_sha256(
    headers_sha256: str,
    header_bindings: Sequence[Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
    word_facts_arrays: Sequence[Sequence[Any]],
    *,
    version: int = DESK_TSV_META_VERSION_V3,
) -> str:
    """Compute canonical UTF-8 SHA-256 binding v3/v4 header_bindings, rows, and typed word_facts."""
    if not is_exact_transfer_version(version):
        raise TsvContractError("INVALID_PAYLOAD", f"Unsupported exact transfer version {version} for facts_sha256.")
    payload = {
        "v": version,
        "headers_sha256": str(headers_sha256),
        "header_bindings": [
            [int(b["index"]), str(b["header"]), str(b["kind"]), b["role"]]
            for b in header_bindings
        ],
        "rows": [
            [
                int(r["ordinal"]),
                int(r["sentence_index"]),
                int(r["token_order"]),
                str(r["quotation"]),
                str(r["lemma"]),
                str(r["row_sha256"]),
                r.get("word_provenance"),
                list(r.get("explicit_extra_keys") or ()),
            ]
            for r in rows_meta
        ],
        "word_facts": [list(arr) for arr in word_facts_arrays],
    }
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _str_or_empty(val: Any) -> str:
    return "" if val is None else str(val)


def _v3_expected_visible_cell(
    v3_role: str,
    entry: Mapping[str, Any],
    sent: Mapping[str, Any],
    facts: Mapping[str, Any],
) -> str:
    if v3_role in ("token_order", "sentence_index", "quotation", "lemma", "word_provenance"):
        return _str_or_empty(entry.get(v3_role))
    if v3_role in _V3_SENTENCE_ROLES:
        return _str_or_empty(sent.get(v3_role))
    if v3_role == "selected":
        return "1" if facts["selected"] == 1 else ""
    return _str_or_empty(facts[v3_role])


def _check_v3_visible_agreement(
    bindings: Sequence[Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    word_facts: Sequence[Mapping[str, Any]],
    data_rows: Sequence[Sequence[str]],
) -> None:
    rel_bindings = [(b["index"], b["role"]) for b in bindings if b["kind"] == "relational"]
    for pos, row in enumerate(data_rows):
        entry = rows_meta[pos]
        sent = sents_by_idx[entry["sentence_index"]]
        facts = word_facts[pos]
        for col_idx, v3_role in rel_bindings:
            expected = _v3_expected_visible_cell(v3_role, entry, sent, facts)
            actual = _raw_cell_text(row, col_idx)
            if actual != expected:
                raise TsvContractError(
                    "INVALID_PAYLOAD",
                    f"v3 visible cell disagrees with authoritative '{v3_role}' at row {pos + 1}.",
                )


def _validate_meta_v2_extensions(
    version: int,
    obj: Mapping[str, Any],
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
    data_rows: Sequence[Sequence[str]],
    plan: TsvHeaderPlan,
) -> Tuple[List[Any], bool, List[Dict[str, Any]], List[Dict[str, Any]], Optional[str]]:
    if version == DESK_TSV_META_VERSION_V1:
        return [], False, [], [], None
    legacy_evidence = _validate_meta_legacy_evidence(obj.get("legacy_evidence"), rows_meta, data_rows, plan)
    if is_v4_transfer_version(version):
        ov_entries, ov_members, ov_mem_sha = _validate_meta_v4_overview(obj, sents_by_idx, rows_meta)
        return ov_entries, True, legacy_evidence, ov_members, ov_mem_sha
    overview_coords = _validate_meta_overview_selections(obj["overview_selections"], sents_by_idx, rows_meta)
    return overview_coords, True, legacy_evidence, [], None


def _transfer_quality_for_version(version: int) -> str:
    if version == DESK_TSV_META_VERSION_V4:
        return TRANSFER_QUALITY_EXACT_V4
    if version == DESK_TSV_META_VERSION_V3:
        return TRANSFER_QUALITY_EXACT_V3
    if version == DESK_TSV_META_VERSION_V2:
        return TRANSFER_QUALITY_HISTORICAL_V2
    return TRANSFER_QUALITY_HISTORICAL_V1


def _validate_v3_facts_and_agreement(
    obj: Mapping[str, Any],
    hdr_sha: str,
    bindings: Sequence[Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
    sents_by_idx: Mapping[int, Mapping[str, Any]],
    data_rows: Sequence[Sequence[str]],
    *,
    version: int = DESK_TSV_META_VERSION_V3,
) -> Tuple[List[Dict[str, Any]], str]:
    word_facts, word_facts_arrays = _validate_v3_word_facts(obj["word_facts"], len(rows_meta))
    facts_sha = _require_str(obj["facts_sha256"], field_name="facts_sha256")
    expected_sha = compute_v3_facts_sha256(hdr_sha, bindings, rows_meta, word_facts_arrays, version=version)
    if not _SHA256_HEX_RE.match(facts_sha) or facts_sha != expected_sha:
        raise TsvContractError("INVALID_PAYLOAD", f"Desk TSV v{version} facts_sha256 checksum mismatch.")
    _check_v3_visible_agreement(bindings, rows_meta, sents_by_idx, word_facts, data_rows)
    return word_facts, facts_sha


def _parse_raw_meta_envelope(comments: Sequence[str]) -> Optional[Tuple[int, Mapping[str, Any]]]:
    meta_line = extract_desk_tsv_metadata_line(comments)
    if meta_line is None:
        return None
    raw_json = meta_line[len(DESK_TSV_META_PREFIX):].strip()
    if not raw_json:
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata payload is empty.")
    return _validate_meta_root_for_version(_strict_json_loads(raw_json))


def parse_raw_desk_tsv_meta_envelope(comments: Sequence[str]) -> Optional[Tuple[int, Mapping[str, Any]]]:
    """Parse and validate the root Desk metadata envelope once; return (version, obj) or None."""
    return _parse_raw_meta_envelope(comments)


def detect_desk_tsv_meta_version(comments: Sequence[str]) -> Optional[int]:
    """Return the validated Desk metadata version (1, 2, 3, or 4), or None when unversioned."""
    parsed = _parse_raw_meta_envelope(comments)
    return None if parsed is None else parsed[0]


def _resolve_plan_for_meta_version(
    version: int,
    obj: Mapping[str, Any],
    plan: Optional[TsvHeaderPlan],
    raw_headers: Optional[Sequence[str]],
) -> Tuple[TsvHeaderPlan, List[Dict[str, Any]]]:
    if is_exact_transfer_version(version):
        hdr_source = raw_headers if raw_headers is not None else (plan.raw_headers if plan is not None else ())
        return build_tsv_header_plan_from_v3_bindings(hdr_source, obj["header_bindings"])
    if plan is None:
        raise TsvContractError("INVALID_PAYLOAD", "Missing TSV header plan for metadata validation.")
    return plan, []


def _require_matching_headers_sha256(raw_sha: Any, clean_headers: Sequence[str]) -> str:
    hdr_sha = _require_str(raw_sha, field_name="headers_sha256")
    if not _SHA256_HEX_RE.match(hdr_sha) or hdr_sha != compute_tsv_headers_sha256(clean_headers):
        raise TsvContractError("INVALID_PAYLOAD", "Desk TSV metadata headers checksum mismatch.")
    return hdr_sha


def parse_and_validate_desk_tsv_metadata(
    comments: Sequence[str],
    plan: Optional[TsvHeaderPlan],
    data_rows: Sequence[Sequence[str]],
    *,
    session_zid: str = "",
    raw_headers: Optional[Sequence[str]] = None,
    _parsed_root: Any = _META_UNSET,
) -> Optional[Dict[str, Any]]:
    """Parse and strictly validate a leading Desk metadata line (v1, v2, v3, or v4), or None if absent."""
    parsed_root = _parse_raw_meta_envelope(comments) if _parsed_root is _META_UNSET else _parsed_root
    if parsed_root is None:
        return None
    version, obj = parsed_root
    active_plan, bindings = _resolve_plan_for_meta_version(version, obj, plan, raw_headers)
    hdr_sha = _require_matching_headers_sha256(obj["headers_sha256"], active_plan.clean_headers)
    row_count = _require_exact_int(obj["row_count"], field_name="row_count", minimum=0, maximum=MAX_DESK_TSV_ROWS)
    session_meta = _validate_meta_session(obj["session"])
    sentences_meta, sents_by_idx = _validate_meta_sentences(obj["sentences"], row_count, version=version)
    rows_meta = _validate_meta_rows(obj["rows"], row_count, data_rows, active_plan, sents_by_idx, session_zid)
    overview_coords, overview_available, legacy_ev, ov_members, ov_mem_sha = _validate_meta_v2_extensions(
        version, obj, sents_by_idx, rows_meta, data_rows, active_plan
    )
    result: Dict[str, Any] = {
        "version": version,
        "transfer_quality": _transfer_quality_for_version(version),
        "headers_sha256": hdr_sha,
        "row_count": row_count,
        "session": session_meta,
        "sentences": sentences_meta,
        "rows": rows_meta,
        "overview_selections": overview_coords,
        "overview_selections_available": overview_available,
        "legacy_evidence": legacy_ev,
        "authoritative_plan": active_plan,
    }
    if is_exact_transfer_version(version):
        word_facts, facts_sha = _validate_v3_facts_and_agreement(
            obj, hdr_sha, bindings, rows_meta, sents_by_idx, data_rows, version=version
        )
        result["header_bindings"] = bindings
        result["word_facts"] = word_facts
        result["facts_sha256"] = facts_sha
    if is_v4_transfer_version(version):
        result["overview_members"] = ov_members
        result["overview_members_sha256"] = ov_mem_sha
    return result


def _serialize_v3_opt_sentence_str(value: Any, field_name: str) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_V3_FACT_TEXT_CHARS:
        raise TsvContractError("INVALID_STATE", f"Unrepresentable v3 sentence field '{field_name}'.")
    return value


def _serialize_v3_sentence_source(value: Any, field_name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > MAX_V3_FACT_TEXT_CHARS:
        raise TsvContractError("INVALID_STATE", f"Unrepresentable v3 sentence field '{field_name}'.")
    return value


def _build_meta_session_obj(session: Mapping[str, Any]) -> Dict[str, str]:
    text_mode = str(session.get("text_mode") or "single")
    if text_mode not in ("single", "multi"):
        raise TsvContractError("INVALID_STATE", f"Unsupported session text_mode {bounded_diag(text_mode)}.")
    return {
        "slug": str(session.get("slug") or ""),
        "source_language": str(session.get("source_language") or ""),
        "target_language": str(session.get("target_language") or ""),
        "text_mode": text_mode,
        "source_raw_text": str(session.get("source_raw_text") or ""),
    }


def _build_meta_sentence_list(
    sentences: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    ordered = sorted(sentences, key=lambda rec: int(rec.get("sentence_index", 0)))
    items: List[Dict[str, Any]] = []
    for pos, rec in enumerate(ordered):
        s_idx = _require_exact_int(
            int(rec.get("sentence_index", 0)),
            field_name="sentence_index",
            minimum=0,
            maximum=bundle_contracts.MAX_COORD_INT,
            error_code="INVALID_STATE",
        )
        items.append({
            "sentence_index": s_idx,
            "sentence_source": _serialize_v3_sentence_source(
                rec.get("sentence_source"), f"sentences[{pos}].sentence_source"
            ),
            "sentence_destination": _serialize_v3_translation(
                rec.get("sentence_destination"), f"sentences[{pos}].sentence_destination"
            ),
            "sentence_destination2": _serialize_v3_translation(
                rec.get("sentence_destination2"), f"sentences[{pos}].sentence_destination2"
            ),
            "sentence_source_ipa": _serialize_v3_opt_sentence_str(
                rec.get("sentence_source_ipa"), f"sentences[{pos}].sentence_source_ipa"
            ),
            "sentence_source_audio": _serialize_v3_opt_sentence_str(
                rec.get("sentence_source_audio"), f"sentences[{pos}].sentence_source_audio"
            ),
            "text_provenance": _serialize_v3_opt_sentence_str(
                rec.get("text_provenance"), f"sentences[{pos}].text_provenance"
            ),
        })
    return items


def _opt_text_or_none(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    return str(value)


def _needs_explicit_extra_key(
    plan: TsvHeaderPlan,
    col_idx: int,
    val: str,
    lemma: str,
    inflected_form: str,
) -> bool:
    if val == "":
        return True
    if col_idx == plan.wordsource2_index and val == lemma:
        return True
    if col_idx == plan.inflected2_index and val == inflected_form:
        return True
    return False


def _extra_key_if_needed(
    raw_k: Any,
    raw_v: Any,
    plan: TsvHeaderPlan,
    lemma: str,
    inflected_form: str,
) -> Optional[str]:
    idx = plan.index_by_norm.get(str(raw_k).strip().lower())
    if idx is None or idx in plan.consumed_indices:
        return None
    val = "" if raw_v is None else str(raw_v)
    if _needs_explicit_extra_key(plan, idx, val, lemma, inflected_form):
        return plan.clean_headers[idx]
    return None


def _collect_explicit_extra_keys(
    word: Mapping[str, Any],
    plan: TsvHeaderPlan,
    *,
    lemma: str,
    inflected_form: str,
) -> List[str]:
    ef = word.get("extra_fields")
    if not isinstance(ef, Mapping):
        return []
    keys: List[str] = []
    seen: Set[str] = set()
    for raw_k, raw_v in ef.items():
        clean_k = _extra_key_if_needed(raw_k, raw_v, plan, lemma, inflected_form)
        if clean_k is not None and clean_k not in seen:
            seen.add(clean_k)
            keys.append(clean_k)
    return keys


def _build_meta_row_entry(
    pos: int,
    word: Mapping[str, Any],
    row: Sequence[str],
    plan: TsvHeaderPlan,
) -> Dict[str, Any]:
    lemma = str(word.get("lemma") or "")
    inf_form = str(word.get("inflected_form") or "")
    s_idx = _require_exact_int(
        int(word.get("sentence_index", 0)),
        field_name="sentence_index",
        minimum=0,
        maximum=bundle_contracts.MAX_COORD_INT,
    )
    t_ord = _require_exact_int(
        int(word.get("token_order", 0)),
        field_name="token_order",
        minimum=0,
        maximum=bundle_contracts.MAX_COORD_INT,
    )
    entry: Dict[str, Any] = {
        "ordinal": pos,
        "sentence_index": s_idx,
        "token_order": t_ord,
        "quotation": str(word.get("quotation") or ""),
        "lemma": lemma,
        "row_sha256": compute_tsv_row_sha256(row, header_count=len(plan.clean_headers)),
        "word_provenance": _opt_text_or_none(word.get("word_provenance")),
    }
    explicit_keys = _collect_explicit_extra_keys(word, plan, lemma=lemma, inflected_form=inf_form)
    if explicit_keys:
        entry["explicit_extra_keys"] = explicit_keys
    return entry


def _build_meta_overview_selections(
    overview_selections: Sequence[Tuple[int, int]],
    sentences_meta: Sequence[Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    sents_by_idx = {int(s["sentence_index"]): s for s in sentences_meta}
    slot_rows_map = _group_meta_rows_by_slot(rows_meta)
    unique_coords = sorted({(int(c[0]), int(c[1])) for c in overview_selections})
    result: List[Dict[str, Any]] = []
    for s_idx, t_ord in unique_coords:
        slot_rows = slot_rows_map.get((s_idx, t_ord))
        if s_idx not in sents_by_idx or not slot_rows:
            raise TsvContractError(
                "INVALID_STATE",
                f"Cannot export Overview selection ({s_idx}, {t_ord}) without matching occurrence rows.",
            )
        digest = compute_overview_slot_constituents_sha256(
            s_idx, t_ord, sents_by_idx[s_idx]["sentence_source"], slot_rows
        )
        result.append({
            "sentence_index": s_idx,
            "token_order": t_ord,
            "constituents_sha256": digest,
        })
    return result


def _is_safe_legacy_ev_target_and_kind(target_str: str, kind_str: str) -> bool:
    if not target_str.strip() or len(target_str) > MAX_LEGACY_EVIDENCE_KEY_CHARS:
        return False
    return kind_str in LEGACY_EVIDENCE_KINDS


def _assert_safe_legacy_ev_fields(
    key_str: str,
    value_str: str,
    target_str: str,
    kind_str: str,
) -> None:
    norm_key = key_str.strip().lower()
    if not norm_key or norm_key in FORBIDDEN_LEGACY_EVIDENCE_KEYS:
        raise TsvContractError("INVALID_STATE", "Refusing to serialize unsafe or oversized legacy_evidence.")
    if len(key_str) > MAX_LEGACY_EVIDENCE_KEY_CHARS or len(value_str) > MAX_LEGACY_EVIDENCE_VALUE_CHARS:
        raise TsvContractError("INVALID_STATE", "Refusing to serialize unsafe or oversized legacy_evidence.")
    if not _is_safe_legacy_ev_target_and_kind(target_str, kind_str):
        raise TsvContractError("INVALID_STATE", "Refusing to serialize unsafe or oversized legacy_evidence.")


def _build_meta_legacy_ev_entry(
    raw_item: Mapping[str, Any],
    rows_meta: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    if not rows_meta:
        raise TsvContractError("INVALID_STATE", "Cannot export legacy_evidence without data rows.")
    ordinal = _require_exact_int(
        raw_item["ordinal"],
        field_name="ordinal",
        minimum=0,
        maximum=len(rows_meta) - 1,
    )
    key_str = str(raw_item["key"])
    value_str = str(raw_item["value"])
    target_str = str(raw_item["target"])
    kind_str = str(raw_item["kind"])
    _assert_safe_legacy_ev_fields(key_str, value_str, target_str, kind_str)
    return {
        "ordinal": ordinal,
        "key": key_str,
        "value": value_str,
        "target": target_str,
        "kind": kind_str,
        "row_sha256": rows_meta[ordinal]["row_sha256"],
    }


def _build_meta_legacy_evidence(
    legacy_evidence: Sequence[Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    if not legacy_evidence:
        return []
    entries = sorted(
        (_build_meta_legacy_ev_entry(item, rows_meta) for item in legacy_evidence),
        key=lambda e: (e["ordinal"], e["key"]),
    )
    if len(entries) > MAX_LEGACY_EVIDENCE_TOTAL:
        raise TsvContractError("INVALID_STATE", "Legacy evidence exceeds bounded transport limit.")
    seen: Set[Tuple[int, str]] = set()
    per_row: Dict[int, int] = {}
    for entry in entries:
        sk = (entry["ordinal"], entry["key"])
        row_cnt = per_row.get(entry["ordinal"], 0) + 1
        if sk in seen or row_cnt > MAX_LEGACY_EVIDENCE_PER_ROW:
            raise TsvContractError("INVALID_STATE", "Duplicate or excessive legacy_evidence entries.")
        seen.add(sk)
        per_row[entry["ordinal"]] = row_cnt
    return entries


def _validate_transfer_single_sentence(pos: int, rec: Any, seen_s: Set[int]) -> int:
    if not isinstance(rec, Mapping):
        raise TsvContractError("INVALID_STATE", f"Sentence record {pos} is not a mapping.")
    s_idx = _require_exact_int(
        rec.get("sentence_index"),
        field_name=f"sentences[{pos}].sentence_index",
        minimum=0,
        maximum=bundle_contracts.MAX_COORD_INT,
        error_code="INVALID_STATE",
    )
    if s_idx in seen_s:
        raise TsvContractError("AMBIGUOUS_OCCURRENCE", f"Duplicate sentence_index {s_idx} in stored session.")
    _serialize_v3_sentence_source(rec.get("sentence_source"), f"sentences[{pos}].sentence_source")
    _serialize_v3_translation(rec.get("sentence_destination"), f"sentences[{pos}].sentence_destination")
    _serialize_v3_translation(rec.get("sentence_destination2"), f"sentences[{pos}].sentence_destination2")
    for key in ("sentence_source_ipa", "sentence_source_audio", "text_provenance"):
        _serialize_v3_opt_sentence_str(rec.get(key), f"sentences[{pos}].{key}")
    seen_s.add(s_idx)
    return s_idx


def _validate_transfer_sentences(sentences: Sequence[Mapping[str, Any]]) -> Set[int]:
    if not isinstance(sentences, Sequence):
        raise TsvContractError("INVALID_STATE", "Session sentences collection is invalid for exact transfer.")
    seen_s: Set[int] = set()
    for pos, rec in enumerate(sentences):
        _validate_transfer_single_sentence(pos, rec, seen_s)
    return seen_s


def _validate_transfer_single_word(
    pos: int,
    word: Mapping[str, Any],
    sent_indices: Set[int],
    seen_identities: Set[Tuple[int, int, str, str]],
) -> Tuple[int, int, str]:
    if not isinstance(word, Mapping):
        raise TsvContractError("INVALID_STATE", f"Word record {pos} is not a mapping.")
    s_idx = _require_exact_int(
        word.get("sentence_index"),
        field_name=f"words[{pos}].sentence_index",
        minimum=0,
        maximum=bundle_contracts.MAX_COORD_INT,
        error_code="INVALID_STATE",
    )
    if s_idx not in sent_indices:
        raise TsvContractError("INVALID_STATE", f"Word record {pos} references missing sentence_index {s_idx}.")
    t_ord = _require_exact_int(
        word.get("token_order"),
        field_name=f"words[{pos}].token_order",
        minimum=0,
        maximum=bundle_contracts.MAX_COORD_INT,
        error_code="INVALID_STATE",
    )
    quot = str(word.get("quotation") or "")
    lemma = str(word.get("lemma") or "")
    ident = (s_idx, t_ord, quot.strip().lower(), lemma.strip().lower())
    if ident in seen_identities:
        raise TsvContractError(
            "AMBIGUOUS_OCCURRENCE",
            f"Duplicate or ambiguous occurrence identity at ({s_idx}, {t_ord}, {bounded_diag(lemma)}).",
        )
    seen_identities.add(ident)
    build_v3_word_facts_array(word)
    return s_idx, t_ord, bundle_contracts.normalize_lemma_key(lemma)


def _parse_transfer_overview_entry(
    pos: int,
    coord: Any,
    slot_counts: Mapping[Tuple[int, int], int],
) -> Tuple[Tuple[int, int], Optional[str]]:
    if not isinstance(coord, (tuple, list)) or len(coord) not in (2, 3):
        raise TsvContractError("INVALID_STATE", f"Overview selection[{pos}] coordinate is malformed.")
    s_idx = _require_exact_int(
        coord[0], field_name=f"overview_selections[{pos}][0]",
        minimum=0, maximum=bundle_contracts.MAX_COORD_INT, error_code="INVALID_STATE",
    )
    t_ord = _require_exact_int(
        coord[1], field_name=f"overview_selections[{pos}][1]",
        minimum=0, maximum=bundle_contracts.MAX_COORD_INT, error_code="INVALID_STATE",
    )
    pair = (s_idx, t_ord)
    if pair not in slot_counts:
        raise TsvContractError("INVALID_STATE", f"Overview selection {pair} references missing occurrence slot.")
    if len(coord) == 2:
        return pair, None
    raw_lem = coord[2]
    norm_lem = bundle_contracts.normalize_lemma_key(raw_lem) if isinstance(raw_lem, str) else ""
    if not norm_lem:
        raise TsvContractError("INVALID_STATE", f"Overview selection[{pos}] has blank or non-string target_lemma.")
    return pair, norm_lem


def _validate_partial_transfer_slots(
    partial_by_coord: Mapping[Tuple[int, int], Set[str]],
    slot_counts: Mapping[Tuple[int, int], int],
    slot_lemmas: Mapping[Tuple[int, int], Set[str]],
) -> None:
    for pair, members in partial_by_coord.items():
        slot_size = slot_counts[pair]
        live_set = slot_lemmas[pair]
        if slot_size < 2 or len(live_set) != slot_size:
            raise TsvContractError(
                "INVALID_STATE",
                f"Cannot emit v4 partial Overview slot {pair} without unique distinct constituents.",
            )
        if not members.issubset(live_set) or len(members) >= slot_size:
            raise TsvContractError(
                "INVALID_STATE",
                f"Partial Overview selection at {pair} must be a strict proper subset of live constituents.",
            )


def _group_transfer_overview_entries(
    overview_selections: Sequence[Any],
    slot_counts: Mapping[Tuple[int, int], int],
    slot_lemmas: Mapping[Tuple[int, int], Set[str]],
) -> Tuple[Set[Tuple[int, int]], Dict[Tuple[int, int], Set[str]]]:
    whole_coords: Set[Tuple[int, int]] = set()
    partial_by_coord: Dict[Tuple[int, int], Set[str]] = {}
    for pos, coord in enumerate(overview_selections):
        pair, norm_lem = _parse_transfer_overview_entry(pos, coord, slot_counts)
        if norm_lem is None:
            if pair in partial_by_coord:
                raise TsvContractError("INVALID_STATE", f"Mixed whole and partial Overview entries at {pair}.")
            whole_coords.add(pair)
            continue
        if pair in whole_coords:
            raise TsvContractError("INVALID_STATE", f"Mixed whole and partial Overview entries at {pair}.")
        partial_by_coord.setdefault(pair, set()).add(norm_lem)
    _validate_partial_transfer_slots(partial_by_coord, slot_counts, slot_lemmas)
    return whole_coords, partial_by_coord


def _collect_transfer_slot_inventory(
    words: Sequence[Mapping[str, Any]],
    sent_indices: Set[int],
) -> Tuple[Dict[Tuple[int, int], int], Dict[Tuple[int, int], Set[str]]]:
    seen_identities: Set[Tuple[int, int, str, str]] = set()
    slot_counts: Dict[Tuple[int, int], int] = {}
    slot_lemmas: Dict[Tuple[int, int], Set[str]] = {}
    for pos, word in enumerate(words):
        s_idx, t_ord, norm_lem = _validate_transfer_single_word(pos, word, sent_indices, seen_identities)
        pair = (s_idx, t_ord)
        slot_counts[pair] = slot_counts.get(pair, 0) + 1
        if norm_lem:
            slot_lemmas.setdefault(pair, set()).add(norm_lem)
    return slot_counts, slot_lemmas


def validate_transfer_snapshot_bundle(
    session: Any,
    sentences: Sequence[Mapping[str, Any]],
    words: Sequence[Mapping[str, Any]],
    overview_selections: Sequence[Any] = (),
) -> Tuple[Set[Tuple[int, int]], Dict[Tuple[int, int], Set[str]]]:
    """Validate raw transaction bundle facts before display projection or v3/v4 serialization."""
    if not isinstance(session, Mapping):
        raise TsvContractError("INVALID_STATE", "Missing session record for exact transfer.")
    if len(words) > MAX_DESK_TSV_ROWS:
        raise TsvContractError("INVALID_STATE", f"Row count exceeds {MAX_DESK_TSV_ROWS} limit.")
    sent_indices = _validate_transfer_sentences(sentences)
    slot_counts, slot_lemmas = _collect_transfer_slot_inventory(words, sent_indices)
    return _group_transfer_overview_entries(overview_selections, slot_counts, slot_lemmas)


def _build_meta_overview_v4_sections(
    whole_coords: Set[Tuple[int, int]],
    partial_by_coord: Mapping[Tuple[int, int], Set[str]],
    sentences_meta: Sequence[Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], str]:
    sents_by_idx = {int(s["sentence_index"]): s for s in sentences_meta}
    slot_rows_map = _group_meta_rows_by_slot(rows_meta)
    all_coords = sorted(whole_coords | set(partial_by_coord.keys()))
    overview_slots: List[Dict[str, Any]] = []
    overview_members: List[Dict[str, Any]] = []
    subset_sha_by_coord: Dict[Tuple[int, int], str] = {}
    for coord in all_coords:
        s_idx, t_ord = coord
        slot_rows = slot_rows_map.get(coord)
        if s_idx not in sents_by_idx or not slot_rows:
            raise TsvContractError(
                "INVALID_STATE",
                f"Cannot export Overview selection {coord} without matching occurrence rows.",
            )
        digest = compute_overview_slot_constituents_sha256(
            s_idx, t_ord, sents_by_idx[s_idx]["sentence_source"], slot_rows
        )
        is_partial = coord in partial_by_coord
        overview_slots.append({
            "sentence_index": s_idx,
            "token_order": t_ord,
            "constituents_sha256": digest,
            "scope": "partial" if is_partial else "whole",
        })
        if is_partial:
            lemmas = sorted(partial_by_coord[coord])
            sub_sha = compute_v4_overview_subset_sha256(digest, s_idx, t_ord, lemmas)
            subset_sha_by_coord[coord] = sub_sha
            overview_members.append({
                "sentence_index": s_idx,
                "token_order": t_ord,
                "target_lemmas": lemmas,
                "subset_sha256": sub_sha,
            })
    ov_mem_sha = compute_v4_overview_members_sha256(overview_slots, subset_sha_by_coord)
    return overview_slots, overview_members, ov_mem_sha


def _verify_v3_writer_agreement(
    header_bindings: Sequence[Mapping[str, Any]],
    rows_meta: Sequence[Mapping[str, Any]],
    sentences_meta: Sequence[Mapping[str, Any]],
    word_facts_arrays: Sequence[Sequence[Any]],
    data_rows: Sequence[Sequence[str]],
) -> None:
    sents_by_idx = {int(s["sentence_index"]): s for s in sentences_meta}
    word_facts_dicts = [dict(zip(V3_WORD_FACT_FIELDS, arr)) for arr in word_facts_arrays]
    try:
        _check_v3_visible_agreement(header_bindings, rows_meta, sents_by_idx, word_facts_dicts, data_rows)
    except TsvContractError as err:
        raise TsvContractError("INVALID_STATE", err.message) from err


def _assemble_exact_transfer_envelope(
    *,
    version: int,
    hdr_sha: str,
    row_count: int,
    session_meta: Dict[str, str],
    sentences_meta: List[Dict[str, Any]],
    rows_meta: List[Dict[str, Any]],
    overview_meta: List[Dict[str, Any]],
    header_bindings: List[Dict[str, Any]],
    word_facts_arrays: List[List[Any]],
    facts_sha: str,
    overview_members: Optional[List[Dict[str, Any]]] = None,
    overview_members_sha256: Optional[str] = None,
    legacy_meta: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    envelope: Dict[str, Any] = {
        "version": version,
        "headers_sha256": hdr_sha,
        "row_count": row_count,
        "session": session_meta,
        "sentences": sentences_meta,
        "rows": rows_meta,
        "overview_selections": overview_meta,
    }
    if is_v4_transfer_version(version):
        envelope["overview_members"] = list(overview_members or ())
        envelope["overview_members_sha256"] = str(overview_members_sha256 or "")
    envelope["header_bindings"] = header_bindings
    envelope["word_facts"] = word_facts_arrays
    envelope["facts_sha256"] = facts_sha
    if legacy_meta:
        envelope["legacy_evidence"] = list(legacy_meta)
    return envelope


def build_desk_tsv_metadata_comment(
    *,
    session: Mapping[str, Any],
    sentences: Sequence[Mapping[str, Any]],
    words: Sequence[Mapping[str, Any]],
    headers: Sequence[str],
    data_rows: Sequence[Sequence[str]],
    role_fields: Mapping[str, str] = (),
    overview_selections: Sequence[Any] = (),
    legacy_evidence: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Build a bounded single-line conditional v3/v4 Desk metadata comment without parent IDs or secrets."""
    if len(words) != len(data_rows):
        raise TsvContractError("INVALID_STATE", "Word count and TSV row count disagree during download export.")
    whole_coords, partial_by_coord = validate_transfer_snapshot_bundle(session, sentences, words, overview_selections)
    version = select_transfer_version_for_overview(bool(partial_by_coord))
    plan, header_bindings = build_v3_header_bindings(headers, role_fields=role_fields)
    hdr_sha = compute_tsv_headers_sha256(plan.clean_headers)
    sentences_meta = _build_meta_sentence_list(sentences)
    rows_meta = [
        _build_meta_row_entry(pos, words[pos], data_rows[pos], plan)
        for pos in range(len(data_rows))
    ]
    if is_v4_transfer_version(version):
        overview_meta, overview_members, ov_mem_sha = _build_meta_overview_v4_sections(
            whole_coords, partial_by_coord, sentences_meta, rows_meta
        )
    else:
        overview_meta = _build_meta_overview_selections(sorted(whole_coords), sentences_meta, rows_meta)
        overview_members, ov_mem_sha = None, None
    word_facts_arrays = [build_v3_word_facts_array(words[pos]) for pos in range(len(data_rows))]
    _verify_v3_writer_agreement(header_bindings, rows_meta, sentences_meta, word_facts_arrays, data_rows)
    facts_sha = compute_v3_facts_sha256(hdr_sha, header_bindings, rows_meta, word_facts_arrays, version=version)
    envelope = _assemble_exact_transfer_envelope(
        version=version,
        hdr_sha=hdr_sha,
        row_count=len(data_rows),
        session_meta=_build_meta_session_obj(session),
        sentences_meta=sentences_meta,
        rows_meta=rows_meta,
        overview_meta=overview_meta,
        header_bindings=header_bindings,
        word_facts_arrays=word_facts_arrays,
        facts_sha=facts_sha,
        overview_members=overview_members,
        overview_members_sha256=ov_mem_sha,
        legacy_meta=_build_meta_legacy_evidence(legacy_evidence, rows_meta),
    )
    line = f"{DESK_TSV_META_PREFIX} {json.dumps(envelope, ensure_ascii=True, separators=(',', ':'))}"
    if len(line.encode("utf-8")) > MAX_DESK_TSV_META_BYTES:
        raise TsvContractError(
            "INVALID_STATE",
            f"Desk TSV metadata exceeds {MAX_DESK_TSV_META_BYTES} byte limit.",
        )
    return line


def _col_cells(plan: TsvHeaderPlan, data_rows: Sequence[Sequence[str]], role: str) -> List[str]:
    return [plan.cell(row, role) for row in data_rows]


def _check_legacy_unique_coords(
    plan: TsvHeaderPlan,
    data_rows: Sequence[Sequence[str]],
    s_indices: Sequence[int],
    t_orders: Sequence[int],
    session_zid: str,
) -> None:
    coords = [
        (s_indices[i], t_orders[i], plan.cell(row, "lemma"), plan.cell(row, "quotation"))
        for i, row in enumerate(data_rows)
    ]
    _validate_entry_coords_unique(coords, session_zid)


def _legacy_mode_and_warnings(inferred: bool) -> Tuple[str, List[str]]:
    if inferred:
        return IDENTITY_MODE_LEGACY_INFERRED, [LEGACY_INFERRED_WARNING]
    return IDENTITY_MODE_EXACT_EXPLICIT, []


def _validate_legacy_restore_coords(
    plan: TsvHeaderPlan,
    data_rows: Sequence[Sequence[str]],
    session_zid: str,
) -> Tuple[str, bool, List[str]]:
    s_indices, s_inf = resolve_tsv_sentence_indices_with_mode(
        _col_cells(plan, data_rows, "sentence_index"),
        _col_cells(plan, data_rows, "sentence_source"),
        session_zid=session_zid,
        has_sent_idx_col=plan.has("sentence_index"),
    )
    t_orders, t_inf = resolve_tsv_token_orders(
        _col_cells(plan, data_rows, "token_order"),
        session_zid=session_zid,
        has_token_order_col=plan.has("token_order"),
    )
    inferred = s_inf or t_inf
    if not inferred:
        _check_legacy_unique_coords(plan, data_rows, s_indices, t_orders, session_zid)
    mode, warnings = _legacy_mode_and_warnings(inferred)
    return mode, inferred, warnings


def _overview_mode_and_warnings(overview_available: bool) -> Tuple[str, List[str]]:
    if overview_available:
        return OVERVIEW_SELECTIONS_MODE_EXACT, []
    return OVERVIEW_SELECTIONS_MODE_UNAVAILABLE, [LEGACY_OVERVIEW_UNAVAILABLE_WARNING]


def _classify_v3_single_header_binding(
    plan: TsvHeaderPlan,
    col_idx: int,
    role_by_col: Mapping[int, str],
) -> Dict[str, Any]:
    header = plan.clean_headers[col_idx]
    norm = plan.norm_headers[col_idx]
    plan_role = role_by_col.get(col_idx)
    if plan_role is not None:
        v3_role = _PLAN_ROLE_TO_V3_ROLE.get(plan_role)
        if v3_role is None:
            raise TsvContractError("INVALID_STATE", f"Non-portable header role {bounded_diag(plan_role)} in v3 export.")
        return {"index": col_idx, "header": header, "kind": "relational", "role": v3_role}
    if norm in _DERIVED_CONTEXT_COLS:
        return {"index": col_idx, "header": header, "kind": "derived_context", "role": norm}
    if col_idx == plan.wordsource2_index:
        return {"index": col_idx, "header": header, "kind": "secondary_form", "role": "word_source_2"}
    if col_idx == plan.inflected2_index:
        return {"index": col_idx, "header": header, "kind": "secondary_form", "role": "word_source_inflected_form_2"}
    return {"index": col_idx, "header": header, "kind": "extra", "role": None}


def build_v3_header_bindings(
    headers: Sequence[str],
    *,
    role_fields: Mapping[str, str] = (),
) -> Tuple[TsvHeaderPlan, List[Dict[str, Any]]]:
    """Build ordered v3 header_bindings from one pinned header list and role plan."""
    plan = build_tsv_header_plan(headers, role_fields=role_fields)
    role_by_col = {col_idx: role for role, col_idx in plan.role_indices.items()}
    bindings = [
        _classify_v3_single_header_binding(plan, col_idx, role_by_col)
        for col_idx in range(len(plan.clean_headers))
    ]
    _validate_v3_header_bindings(bindings, plan.clean_headers)
    return plan, bindings


def _serialize_v3_opt_str(value: Any, field_name: str) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > MAX_V3_FACT_TEXT_CHARS:
        raise TsvContractError("INVALID_STATE", f"Unrepresentable v3 value for '{field_name}'.")
    return value


def _serialize_v3_gender(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or value not in V3_VALID_GENDER_CODES:
        raise TsvContractError("INVALID_STATE", f"Unrepresentable v3 gender value {bounded_diag(value)}.")
    return value


def _serialize_v3_translation(value: Any, field_name: str) -> Optional[str]:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise TsvContractError("INVALID_STATE", f"Unrepresentable v3 translation for '{field_name}'.")
    cleaned = value.strip()
    if not cleaned or is_stored_translation_failure(cleaned) or len(value) > MAX_V3_FACT_TEXT_CHARS:
        raise TsvContractError("INVALID_STATE", f"Unrepresentable v3 translation for '{field_name}'.")
    return value


def _serialize_v3_int_fact(value: Any, *, field_name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or value < minimum or value > maximum:
        raise TsvContractError("INVALID_STATE", f"Unrepresentable v3 integer for '{field_name}'.")
    return value


def build_v3_word_facts_array(word: Mapping[str, Any]) -> List[Any]:
    """Serialize one occurrence's 13 authoritative typed word facts in exact V3_WORD_FACT_FIELDS order."""
    return [
        _serialize_v3_opt_str(word.get("inflected_form"), "inflected_form"),
        _serialize_v3_opt_str(word.get("pos"), "pos"),
        _serialize_v3_opt_str(word.get("morphology"), "morphology"),
        _serialize_v3_opt_str(word.get("ipa"), "ipa"),
        _serialize_v3_gender(word.get("gender")),
        _serialize_v3_translation(word.get("word_destination"), "word_destination"),
        _serialize_v3_translation(word.get("word_destination_inflected"), "word_destination_inflected"),
        _serialize_v3_int_fact(word.get("selected"), field_name="selected", minimum=0, maximum=1),
        _serialize_v3_int_fact(
            word.get("leitner_box"), field_name="leitner_box", minimum=1, maximum=bundle_contracts.MAX_COORD_INT
        ),
        _serialize_v3_opt_str(word.get("leitner_due"), "leitner_due"),
        _serialize_v3_opt_str(word.get("deck"), "deck"),
        _serialize_v3_opt_str(word.get("classification_oxford"), "classification_oxford"),
        _serialize_v3_opt_str(word.get("classification_goethe"), "classification_goethe"),
    ]


def _detect_ambiguous_legacy_headers(plan: TsvHeaderPlan) -> List[str]:
    ambiguous: List[str] = []
    for col_idx, clean_hdr in enumerate(plan.clean_headers):
        if col_idx in plan.consumed_indices:
            continue
        if col_idx in (plan.wordsource2_index, plan.inflected2_index):
            continue
        if plan.norm_headers[col_idx] != "note":
            ambiguous.append(clean_hdr)
    return ambiguous


def _legacy_transfer_warnings(
    plan: TsvHeaderPlan,
    base_warnings: Sequence[str],
    *,
    is_v3: bool,
) -> Tuple[List[str], List[str]]:
    if is_v3:
        return list(base_warnings), []
    warnings = list(base_warnings)
    if LEGACY_PARTIAL_FACTS_WARNING not in warnings:
        warnings.append(LEGACY_PARTIAL_FACTS_WARNING)
    ambiguous = _detect_ambiguous_legacy_headers(plan)
    if ambiguous and LEGACY_AMBIGUOUS_MAPPING_WARNING not in warnings:
        warnings.append(LEGACY_AMBIGUOUS_MAPPING_WARNING)
    return warnings, ambiguous


def _validate_v3_restore_path(
    comments: Sequence[str],
    headers: Sequence[str],
    data_rows: Sequence[Sequence[str]],
    session_zid: str,
    *,
    parsed_root: Any = _META_UNSET,
) -> Dict[str, Any]:
    desk_meta = parse_and_validate_desk_tsv_metadata(
        comments, None, data_rows, session_zid=session_zid, raw_headers=headers, _parsed_root=parsed_root
    )
    assert desk_meta is not None
    v3_plan = desk_meta["authoritative_plan"]
    validate_tsv_required_row_cells(v3_plan, data_rows, require_coords=False)
    validate_tsv_owner_column(v3_plan, data_rows, session_zid)
    return {
        "identity_mode": IDENTITY_MODE_EXACT_METADATA,
        "identity_inferred": False,
        "warnings": [],
        "overview_selections_mode": OVERVIEW_SELECTIONS_MODE_EXACT,
        "overview_selections_available": True,
        "transport_version": desk_meta["version"],
        "transfer_quality": desk_meta["transfer_quality"],
        "authoritative_word_facts_available": True,
        "header_bindings_available": True,
        "ambiguous_legacy_headers": [],
        "desk_meta": desk_meta,
        "plan": v3_plan,
    }


def _validate_legacy_or_v12_restore_path(
    comments: Sequence[str],
    headers: Sequence[str],
    data_rows: Sequence[Sequence[str]],
    session_zid: str,
    role_fields: Mapping[str, str],
    *,
    parsed_root: Any = _META_UNSET,
) -> Dict[str, Any]:
    plan = build_tsv_header_plan(headers, role_fields=role_fields)
    validate_tsv_required_row_cells(plan, data_rows, require_coords=False)
    validate_tsv_owner_column(plan, data_rows, session_zid)
    desk_meta = parse_and_validate_desk_tsv_metadata(
        comments, plan, data_rows, session_zid=session_zid, _parsed_root=parsed_root
    )
    if desk_meta is not None:
        overview_available = bool(desk_meta.get("overview_selections_available", False))
        ov_mode, ov_warnings = _overview_mode_and_warnings(overview_available)
        warnings, ambiguous = _legacy_transfer_warnings(plan, ov_warnings, is_v3=False)
        return {
            "identity_mode": IDENTITY_MODE_EXACT_METADATA,
            "identity_inferred": False,
            "warnings": warnings,
            "overview_selections_mode": ov_mode,
            "overview_selections_available": overview_available,
            "transport_version": desk_meta["version"],
            "transfer_quality": desk_meta["transfer_quality"],
            "authoritative_word_facts_available": False,
            "header_bindings_available": False,
            "ambiguous_legacy_headers": ambiguous,
            "desk_meta": desk_meta,
            "plan": plan,
        }
    if not data_rows:
        warnings, ambiguous = _legacy_transfer_warnings(plan, [LEGACY_OVERVIEW_UNAVAILABLE_WARNING], is_v3=False)
        return {
            "identity_mode": IDENTITY_MODE_LEGACY_INFERRED,
            "identity_inferred": False,
            "warnings": warnings,
            "overview_selections_mode": OVERVIEW_SELECTIONS_MODE_UNAVAILABLE,
            "overview_selections_available": False,
            "transport_version": None,
            "transfer_quality": TRANSFER_QUALITY_LEGACY_UNVERSIONED,
            "authoritative_word_facts_available": False,
            "header_bindings_available": False,
            "ambiguous_legacy_headers": ambiguous,
            "desk_meta": None,
            "plan": plan,
        }
    mode, inferred, base_warnings = _validate_legacy_restore_coords(plan, data_rows, session_zid)
    base_warnings.append(LEGACY_OVERVIEW_UNAVAILABLE_WARNING)
    warnings, ambiguous = _legacy_transfer_warnings(plan, base_warnings, is_v3=False)
    return {
        "identity_mode": mode,
        "identity_inferred": inferred,
        "warnings": warnings,
        "overview_selections_mode": OVERVIEW_SELECTIONS_MODE_UNAVAILABLE,
        "overview_selections_available": False,
        "transport_version": None,
        "transfer_quality": TRANSFER_QUALITY_LEGACY_UNVERSIONED,
        "authoritative_word_facts_available": False,
        "header_bindings_available": False,
        "ambiguous_legacy_headers": ambiguous,
        "desk_meta": None,
        "plan": plan,
    }


def _is_http_safe_receiver_binding(role: str, col_norm: str) -> bool:
    base_role = _BASE_ALIAS_TO_ROLE.get(col_norm)
    return base_role == role or (col_norm == "sentencedestination2" and role == "sentence_destination")


def filter_http_safe_receiver_role_fields(role_fields: Mapping[str, str]) -> Dict[str, str]:
    """Retain only canonical built-in role bindings (never custom or swapped receiver roles) on non-v3 HTTP uploads."""
    filtered: Dict[str, str] = {}
    for raw_role, raw_col in role_fields.items():
        role_key = str(raw_role or "").strip().lower()
        role = _ROLE_KEY_ALIASES.get(role_key, role_key)
        col = str(raw_col or "").strip()
        if col and _is_http_safe_receiver_binding(role, col.lower()):
            filtered[role] = col
    return filtered


def validate_tsv_records_for_restore(
    comments: Sequence[str],
    headers: Sequence[str],
    data_rows: Sequence[Sequence[str]],
    *,
    session_zid: str,
    role_fields: Mapping[str, str] = (),
    _parsed_root: Any = _META_UNSET,
) -> Dict[str, Any]:
    """Validate headers, row widths, owner column, metadata version, and coordinates for TSV restore."""
    parsed_root = _parse_raw_meta_envelope(comments) if _parsed_root is _META_UNSET else _parsed_root
    if parsed_root is not None and is_exact_transfer_version(parsed_root[0]):
        return _validate_v3_restore_path(comments, headers, data_rows, session_zid, parsed_root=parsed_root)
    return _validate_legacy_or_v12_restore_path(
        comments, headers, data_rows, session_zid, role_fields, parsed_root=parsed_root
    )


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


# ---------------------------------------------------------------------------
# Historical Stored Extra-Field Projection for Read-Only Restore (F2)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class StoredExtraProjection:
    """Read-only projection of persisted words.extra_fields without DB mutation."""

    extra_headers: Tuple[str, ...]
    projected_row_extras: Tuple[Dict[str, Any], ...]
    legacy_evidence: Tuple[Dict[str, Any], ...]
    warnings: Tuple[str, ...]
    export_blocked_reason: Optional[str]


class _ExtraProjectionState:
    __slots__ = ("extra_headers", "extra_by_norm", "legacy_evidence", "warnings", "seen_warnings", "blocked_reason")

    def __init__(self) -> None:
        self.extra_headers: List[str] = []
        self.extra_by_norm: Dict[str, str] = {}
        self.legacy_evidence: List[Dict[str, Any]] = []
        self.warnings: List[str] = []
        self.seen_warnings: Set[str] = set()
        self.blocked_reason: Optional[str] = None

    def add_warning(self, message: str) -> None:
        if message not in self.seen_warnings:
            self.seen_warnings.add(message)
            self.warnings.append(message)

    def block_export(self, reason: str) -> None:
        if self.blocked_reason is None:
            self.blocked_reason = reason


def _is_internal_extra_key(raw_k: Any) -> bool:
    return str(raw_k).strip().lower().replace("_", "") in ("extrafields", "occurrencedata")


def _scalar_extra_text(raw_v: Any) -> Optional[str]:
    if raw_v is None:
        return ""
    if isinstance(raw_v, (str, int, float, bool)):
        return str(raw_v)
    return None


def _group_row_extra_entries(
    extra: Mapping[str, Any],
) -> Tuple[Dict[str, List[Tuple[str, Any]]], bool]:
    grouped: Dict[str, List[Tuple[str, Any]]] = {}
    has_blank = False
    for raw_k, raw_v in extra.items():
        if _is_internal_extra_key(raw_k):
            continue
        key_str = str(raw_k)
        norm = key_str.strip().lower()
        if not norm:
            has_blank = True
            continue
        grouped.setdefault(norm, []).append((key_str, raw_v))
    return grouped, has_blank


def _pick_canonical_entry(canon_col: str, entries: Sequence[Tuple[str, Any]]) -> Tuple[str, Any]:
    return min(
        entries,
        key=lambda pair: (0 if pair[0] == canon_col else (1 if pair[0] == pair[0].strip() else 2), pair[0]),
    )


def _check_evidence_representable(
    key_str: str,
    raw_v: Any,
    *,
    row_ev_count: int,
    total_ev_count: int,
) -> Tuple[Optional[str], Optional[str]]:
    norm = key_str.strip().lower()
    if norm in FORBIDDEN_LEGACY_EVIDENCE_KEYS:
        return None, "Stored historical extra_fields contains a restricted owner/path/command key."
    if len(key_str) > MAX_LEGACY_EVIDENCE_KEY_CHARS:
        return None, "Stored historical extra_fields contains an oversized alias key."
    val_str = _scalar_extra_text(raw_v)
    if val_str is None:
        return None, "Stored historical extra_fields contains a non-scalar alias value."
    if len(val_str) > MAX_LEGACY_EVIDENCE_VALUE_CHARS:
        return None, "Stored historical extra_fields contains an oversized alias value."
    if row_ev_count >= MAX_LEGACY_EVIDENCE_PER_ROW or total_ev_count >= MAX_LEGACY_EVIDENCE_TOTAL:
        return None, "Stored historical extra_fields exceeds bounded legacy evidence limits."
    return val_str, None


def _append_legacy_evidence(
    state: _ExtraProjectionState,
    ordinal: int,
    key_str: str,
    raw_v: Any,
    target: str,
    kind: str,
    row_ev_count: int,
) -> int:
    val_str, block_msg = _check_evidence_representable(
        key_str, raw_v, row_ev_count=row_ev_count, total_ev_count=len(state.legacy_evidence)
    )
    if block_msg is not None:
        state.block_export(block_msg)
        return row_ev_count
    state.legacy_evidence.append({
        "ordinal": ordinal,
        "key": key_str,
        "value": val_str,
        "target": target,
        "kind": kind,
    })
    return row_ev_count + 1


def _classify_role_alias_group(
    state: _ExtraProjectionState,
    ordinal: int,
    target: str,
    entries: Sequence[Tuple[str, Any]],
    row_ev_count: int,
) -> int:
    for key_str, raw_v in sorted(entries, key=lambda pair: pair[0]):
        row_ev_count = _append_legacy_evidence(
            state, ordinal, key_str, raw_v, target, "role_alias", row_ev_count
        )
    state.add_warning(LEGACY_ROLE_ALIAS_WARNING)
    return row_ev_count


def _classify_alias_siblings(
    state: _ExtraProjectionState,
    ordinal: int,
    canon_col: str,
    winner_key: str,
    winner_text: Optional[str],
    entries: Sequence[Tuple[str, Any]],
    row_ev_count: int,
) -> int:
    for key_str, raw_v in sorted(entries, key=lambda pair: pair[0]):
        if key_str == winner_key:
            continue
        sib_text = _scalar_extra_text(raw_v)
        if winner_text is not None and sib_text == winner_text:
            continue
        row_ev_count = _append_legacy_evidence(
            state, ordinal, key_str, raw_v, canon_col, "conflict_alias", row_ev_count
        )
        state.add_warning(LEGACY_CONFLICT_ALIAS_WARNING)
    return row_ev_count


def _classify_projected_group(
    state: _ExtraProjectionState,
    ordinal: int,
    canon_col: str,
    entries: Sequence[Tuple[str, Any]],
    projected: Dict[str, Any],
    row_ev_count: int,
) -> int:
    winner_key, winner_val = _pick_canonical_entry(canon_col, entries)
    projected[canon_col] = winner_val
    winner_text = _scalar_extra_text(winner_val)
    if winner_text is None:
        state.block_export("Stored historical extra_fields contains a non-scalar column value.")
    if winner_key != canon_col:
        row_ev_count = _append_legacy_evidence(
            state, ordinal, winner_key, winner_val, canon_col, "padded_header", row_ev_count
        )
        state.add_warning(LEGACY_PADDED_HEADER_WARNING)
    return _classify_alias_siblings(
        state, ordinal, canon_col, winner_key, winner_text, entries, row_ev_count
    )


def _register_unmapped_extra_header(
    state: _ExtraProjectionState,
    norm: str,
    entries: Sequence[Tuple[str, Any]],
) -> str:
    if norm in FORBIDDEN_LEGACY_EVIDENCE_KEYS:
        state.block_export("Stored historical extra_fields contains a restricted owner/path/command key.")
        return ""
    existing = state.extra_by_norm.get(norm)
    if existing is not None:
        return existing
    clean_name = min(
        entries,
        key=lambda pair: (0 if pair[0] == pair[0].strip() else 1, pair[0]),
    )[0].strip()
    state.extra_by_norm[norm] = clean_name
    state.extra_headers.append(clean_name)
    return clean_name


def _role_or_consumed_target(
    base_plan: TsvHeaderPlan,
    alias_to_role: Mapping[str, str],
    norm: str,
) -> Optional[str]:
    if norm in alias_to_role:
        return alias_to_role[norm]
    if norm in _DERIVED_CONTEXT_COLS:
        return norm
    base_idx = base_plan.index_by_norm.get(norm)
    if base_idx is not None and base_idx in base_plan.consumed_indices:
        return base_plan.clean_headers[base_idx]
    return None


def _classify_single_word_extras(
    state: _ExtraProjectionState,
    base_plan: TsvHeaderPlan,
    alias_to_role: Mapping[str, str],
    ordinal: int,
    extra: Mapping[str, Any],
) -> Dict[str, Any]:
    grouped, has_blank = _group_row_extra_entries(extra)
    if has_blank:
        state.block_export("Stored historical extra_fields contains a blank header key.")
    projected: Dict[str, Any] = {}
    row_ev_count = 0
    for norm in sorted(grouped):
        entries = grouped[norm]
        role_target = _role_or_consumed_target(base_plan, alias_to_role, norm)
        if role_target is not None:
            row_ev_count = _classify_role_alias_group(state, ordinal, role_target, entries, row_ev_count)
            continue
        base_idx = base_plan.index_by_norm.get(norm)
        canon_col = (
            base_plan.clean_headers[base_idx]
            if base_idx is not None
            else _register_unmapped_extra_header(state, norm, entries)
        )
        if not canon_col:
            continue
        row_ev_count = _classify_projected_group(state, ordinal, canon_col, entries, projected, row_ev_count)
    return projected


def classify_stored_extra_fields_for_restore(
    *,
    base_plan: TsvHeaderPlan,
    words: Sequence[Mapping[str, Any]],
    parsed_extras: Sequence[Mapping[str, Any]],
    role_fields: Mapping[str, str] = (),
) -> StoredExtraProjection:
    """Classify already-stored extra_fields into canonical headers, projected values, and legacy evidence."""
    state = _ExtraProjectionState()
    alias_to_role = _build_role_synonym_map(role_fields)
    projected_rows: List[Dict[str, Any]] = []
    for ordinal in range(len(words)):
        raw_extra = parsed_extras[ordinal] if ordinal < len(parsed_extras) else {}
        projected_rows.append(
            _classify_single_word_extras(state, base_plan, alias_to_role, ordinal, raw_extra or {})
        )
    ordered_evidence = sorted(state.legacy_evidence, key=lambda item: (item["ordinal"], item["key"]))
    return StoredExtraProjection(
        extra_headers=tuple(state.extra_headers),
        projected_row_extras=tuple(projected_rows),
        legacy_evidence=tuple(ordered_evidence),
        warnings=tuple(state.warnings),
        export_blocked_reason=state.blocked_reason,
    )


# ---------------------------------------------------------------------------
# Pure Read-Only Historical Import Comparison (Task 4.6)
# ---------------------------------------------------------------------------
_COMPARE_SESSION_FIELDS: Tuple[str, ...] = (
    "slug",
    "source_language",
    "target_language",
    "text_mode",
    "source_raw_text",
)
_COMPARE_SENTENCE_FIELDS: Tuple[str, ...] = (
    "sentence_source",
    "sentence_destination",
    "sentence_destination2",
    "sentence_source_ipa",
    "sentence_source_audio",
    "text_provenance",
)
_COMPARE_WORD_FIELDS: Tuple[str, ...] = V3_WORD_FACT_FIELDS + ("word_provenance", "extra_fields")


def _diff_named_fields(
    orig: Mapping[str, Any],
    imp: Mapping[str, Any],
    fields: Sequence[str],
) -> Dict[str, Dict[str, Any]]:
    diffs: Dict[str, Dict[str, Any]] = {}
    for field in fields:
        ov = orig.get(field)
        iv = imp.get(field)
        if ov != iv:
            diffs[field] = {"original": ov, "imported": iv}
    return diffs


def _index_unique_records(
    records: Sequence[Mapping[str, Any]],
    key_fn: Any,
) -> Tuple[Dict[Any, Mapping[str, Any]], List[Any]]:
    indexed: Dict[Any, Mapping[str, Any]] = {}
    duplicates: List[Any] = []
    for rec in records:
        key = key_fn(rec)
        if key in indexed:
            duplicates.append(key)
        else:
            indexed[key] = rec
    return indexed, duplicates


def _diff_sentence_collections(
    orig_sents: Sequence[Mapping[str, Any]],
    imp_sents: Sequence[Mapping[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    o_map, o_dups = _index_unique_records(orig_sents, lambda s: int(s["sentence_index"]))
    i_map, i_dups = _index_unique_records(imp_sents, lambda s: int(s["sentence_index"]))
    missing = sorted(set(o_map) - set(i_map))
    additional = sorted(set(i_map) - set(o_map))
    changed: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for s_idx in sorted(set(o_map) & set(i_map)):
        fd = _diff_named_fields(o_map[s_idx], i_map[s_idx], _COMPARE_SENTENCE_FIELDS)
        if fd:
            changed[s_idx] = fd
    dup_unknowns = _build_duplicate_unknowns("sentence", o_dups, i_dups)
    return {"missing_in_imported": missing, "additional_in_imported": additional, "changed": changed}, dup_unknowns


def _word_identity_key(word: Mapping[str, Any]) -> Tuple[int, int, str, str]:
    return (
        int(word["sentence_index"]),
        int(word["token_order"]),
        str(word.get("quotation") or ""),
        str(word.get("lemma") or ""),
    )


def _build_duplicate_unknowns(
    entity: str,
    orig_dups: Sequence[Any],
    imp_dups: Sequence[Any],
) -> List[Dict[str, Any]]:
    unknowns: List[Dict[str, Any]] = []
    if orig_dups:
        unknowns.append({
            "kind": f"duplicate_original_{entity}_identities",
            "count": len(orig_dups),
            "message": f"Original session contains {len(orig_dups)} duplicate {entity} identity row(s).",
        })
    if imp_dups:
        unknowns.append({
            "kind": f"duplicate_imported_{entity}_identities",
            "count": len(imp_dups),
            "message": f"Imported session contains {len(imp_dups)} duplicate {entity} identity row(s).",
        })
    return unknowns


def _diff_word_collections(
    orig_words: Sequence[Mapping[str, Any]],
    imp_words: Sequence[Mapping[str, Any]],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    o_map, o_dups = _index_unique_records(orig_words, _word_identity_key)
    i_map, i_dups = _index_unique_records(imp_words, _word_identity_key)
    missing = [list(k) for k in sorted(set(o_map) - set(i_map))]
    additional = [list(k) for k in sorted(set(i_map) - set(o_map))]
    changed: List[Dict[str, Any]] = []
    for key in sorted(set(o_map) & set(i_map)):
        fd = _diff_named_fields(o_map[key], i_map[key], _COMPARE_WORD_FIELDS)
        if fd:
            changed.append({"identity": list(key), "fields": fd})
    dup_unknowns = _build_duplicate_unknowns("occurrence", o_dups, i_dups)
    return {"missing_in_imported": missing, "additional_in_imported": additional, "changed": changed}, dup_unknowns


def _collect_comparison_unknowns(
    orig_bundle: Optional[Mapping[str, Any]],
    imp_bundle: Optional[Mapping[str, Any]],
    *,
    original_mapping_known: bool,
) -> List[Dict[str, Any]]:
    unknowns: List[Dict[str, Any]] = []
    if orig_bundle is None:
        unknowns.append({
            "kind": "missing_original_source",
            "message": "Original source session is absent; omitted facts and historical provenance cannot be verified.",
        })
    if imp_bundle is None:
        unknowns.append({
            "kind": "missing_imported_session",
            "message": "Imported session is absent from the inspected database.",
        })
    if not original_mapping_known:
        unknowns.append({
            "kind": "unknown_original_mapping",
            "message": "Original writer anki-mapping.ini is unknown; custom non-canonical extras cannot be "
            "reinterpreted as relational roles without owner-verified mapping evidence.",
        })
    return unknowns


def _empty_comparison_report(
    original_zid: str,
    imported_zid: str,
    unknowns: List[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "comparable": False,
        "original_zid": original_zid,
        "imported_zid": imported_zid,
        "identical": False,
        "session_diffs": {},
        "sentence_diffs": {"missing_in_imported": [], "additional_in_imported": [], "changed": {}},
        "occurrence_diffs": {"missing_in_imported": [], "additional_in_imported": [], "changed": []},
        "overview_selection_diffs": {"missing_in_imported": [], "additional_in_imported": []},
        "unknown_evidence": unknowns,
    }


def _has_comparison_diffs(
    sess_diffs: Mapping[str, Any],
    sent_diffs: Mapping[str, Any],
    word_diffs: Mapping[str, Any],
    ov_diffs: Mapping[str, Any],
) -> bool:
    collections = (
        sess_diffs,
        sent_diffs["missing_in_imported"],
        sent_diffs["additional_in_imported"],
        sent_diffs["changed"],
        word_diffs["missing_in_imported"],
        word_diffs["additional_in_imported"],
        word_diffs["changed"],
        ov_diffs["missing_in_imported"],
        ov_diffs["additional_in_imported"],
    )
    return any(bool(item) for item in collections)


def _normalize_overview_diff_entry(entry: Sequence[Any]) -> Tuple[Any, ...]:
    if len(entry) == 3:
        return (int(entry[0]), int(entry[1]), str(entry[2]))
    return (int(entry[0]), int(entry[1]))


def _overview_diff_sort_key(entry: Tuple[Any, ...]) -> Tuple[int, int, str]:
    return (int(entry[0]), int(entry[1]), str(entry[2]) if len(entry) == 3 else "")


def _diff_overview_coords(
    orig_overview: Sequence[Sequence[Any]],
    imp_overview: Sequence[Sequence[Any]],
) -> Dict[str, List[List[Any]]]:
    o_ov = {_normalize_overview_diff_entry(c) for c in orig_overview}
    i_ov = {_normalize_overview_diff_entry(c) for c in imp_overview}
    return {
        "missing_in_imported": [list(c) for c in sorted(o_ov - i_ov, key=_overview_diff_sort_key)],
        "additional_in_imported": [list(c) for c in sorted(i_ov - o_ov, key=_overview_diff_sort_key)],
    }


def _require_distinct_comparison_zids(original_zid: str, imported_zid: str) -> None:
    if not original_zid or not imported_zid or original_zid == imported_zid:
        raise TsvContractError(
            "INVALID_PAYLOAD",
            "Historical comparison requires two distinct owner-supplied session ZIDs.",
        )


def compare_session_bundles_readonly(
    orig_bundle: Optional[Mapping[str, Any]],
    orig_overview: Sequence[Tuple[int, int]],
    imp_bundle: Optional[Mapping[str, Any]],
    imp_overview: Sequence[Tuple[int, int]],
    *,
    original_zid: str,
    imported_zid: str,
    original_mapping_known: bool = True,
) -> Dict[str, Any]:
    """Compare an explicitly owner-selected original and imported session without mutating or inferring ownership."""
    _require_distinct_comparison_zids(original_zid, imported_zid)
    unknowns = _collect_comparison_unknowns(
        orig_bundle, imp_bundle, original_mapping_known=original_mapping_known
    )
    if orig_bundle is None or imp_bundle is None:
        return _empty_comparison_report(original_zid, imported_zid, unknowns)
    sess_diffs = _diff_named_fields(orig_bundle["session"], imp_bundle["session"], _COMPARE_SESSION_FIELDS)
    sent_diffs, sent_dups = _diff_sentence_collections(
        orig_bundle.get("sentences", ()), imp_bundle.get("sentences", ())
    )
    word_diffs, word_dups = _diff_word_collections(orig_bundle.get("words", ()), imp_bundle.get("words", ()))
    unknowns.extend(sent_dups)
    unknowns.extend(word_dups)
    ov_diffs = _diff_overview_coords(orig_overview, imp_overview)
    identical = not (_has_comparison_diffs(sess_diffs, sent_diffs, word_diffs, ov_diffs) or unknowns)
    return {
        "comparable": True,
        "original_zid": original_zid,
        "imported_zid": imported_zid,
        "identical": identical,
        "session_diffs": sess_diffs,
        "sentence_diffs": sent_diffs,
        "occurrence_diffs": word_diffs,
        "overview_selection_diffs": ov_diffs,
        "unknown_evidence": unknowns,
    }
