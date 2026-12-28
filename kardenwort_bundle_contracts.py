"""Pure domain contracts for session bundle ownership (F2), save intent, and sentence/word reconciliation (F3/F5)."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple
import unicodedata

from kardenwort_translation_validation import is_stored_translation_failure


FIELD_OMITTED = "omitted"
FIELD_CLEAR = "clear"
FIELD_VALUE = "value"

SAVE_MODE_REPLACE = "replace"
SAVE_MODE_SPARSE = "sparse"
SAVE_MODE_PROJECTION = "projection"
VALID_SAVE_MODES = frozenset({SAVE_MODE_REPLACE, SAVE_MODE_SPARSE, SAVE_MODE_PROJECTION})

TABULAR_AUTHORITY_AUTHORITATIVE = "authoritative"
TABULAR_AUTHORITY_MEDIA_ONLY = "media_only"
TABULAR_AUTHORITY_PROJECTION = "projection"
VALID_TABULAR_AUTHORITIES = frozenset({
    TABULAR_AUTHORITY_AUTHORITATIVE,
    TABULAR_AUTHORITY_MEDIA_ONLY,
    TABULAR_AUTHORITY_PROJECTION,
})

_ZERO_ZID_SENTINEL = "00000000000000"
_SAFE_SESSION_ZID_RE = re.compile(r"^[0-9A-Za-z_][0-9A-Za-z_-]{0,127}\Z")
_SAFE_SESSION_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,16}(?:[-_][A-Za-z0-9]{2,8}){0,2}\Z")
_FORBIDDEN_PATH_COMPONENT_CHARS = frozenset('/\\:*?"<>|')
_WINDOWS_RESERVED_DEVICE_STEMS: FrozenSet[str] = frozenset({
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
MAX_PATH_COMPONENT_CHARS = 128
SQLITE_MAX_INT = (1 << 63) - 1
MAX_COORD_INT = (1 << 31) - 1
MAX_COORD_RAW_DIGITS = 19
_HEADING_PREFIX_RE = re.compile(r"^\s*#{1,6}\s+")
_APOSTROPHE_RE = re.compile(r"[’‘´ʼ]")
_QUOTE_RE = re.compile(r"[“”«»]")
_WHITESPACE_RE = re.compile(r"\s+")
_UNICODE_WORD_RE = re.compile(r"\w+", re.UNICODE)
_EXPLICIT_EMPTY_STUDY_KEYS = frozenset({"WordSource2", "WordSourceInflectedForm2"})
_DIRECT_SENTENCE_STR_FIELDS = (
    "sentence_destination",
    "sentence_destination2",
    "sentence_source_ipa",
    "sentence_source_audio",
    "text_provenance",
    "provenance",
)


class BundleContractError(ValueError):
    """Structured pure-core error for bundle ownership, coordinate, intent, or sentence conflicts."""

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
class FieldFact:
    """Three-state observation for a single sentence field."""

    state: str
    value: Optional[str] = None


@dataclass(frozen=True)
class SentenceObservation:
    """Normalized per-row or per-record sentence facts before reduction."""

    sentence_source: FieldFact
    sentence_destination: FieldFact
    sentence_destination2: FieldFact
    sentence_source_ipa: FieldFact
    sentence_source_audio: FieldFact
    text_provenance: FieldFact


@dataclass(frozen=True)
class SaveIntent:
    """Explicit persistence intent resolved before any mutation or deletion."""

    mode: str
    input_kind: str
    replace_sentences: bool
    replace_words: bool
    tabular_authority: str
    explicit_mode: bool


@dataclass(frozen=True)
class PersistencePlan:
    """Validated, side-effect-free persistence plan computed once against the locked baseline."""

    session_zid: str
    intent: SaveIntent
    is_projection: bool
    session_record: Dict[str, Any]
    clear_all_sentences: bool
    clear_all_words: bool
    changed_sentence_word_clears: Tuple[int, ...]
    sentences_to_upsert: Tuple[Dict[str, Any], ...]
    words_to_update: Tuple[Dict[str, Any], ...]
    words_to_insert: Tuple[Dict[str, Any], ...]
    overview_coords_to_delete: Tuple[Tuple[int, int], ...]
    clear_all_overview: bool
    overview_slots_to_reconcile: Tuple[Tuple[int, int, Tuple[str, ...]], ...] = ()


OMITTED_FACT = FieldFact(FIELD_OMITTED, None)
CLEAR_FACT = FieldFact(FIELD_CLEAR, "")


def normalize_sentence_text(text: str) -> str:
    """Normalize sentence text for flexible matching across headers, spaces, and quotes."""
    if not text:
        return ""
    cleaned = text.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "")
    lines = [_HEADING_PREFIX_RE.sub("", line) for line in cleaned.splitlines()]
    joined = " ".join(lines)
    joined = _APOSTROPHE_RE.sub("'", joined)
    joined = _QUOTE_RE.sub('"', joined)
    return _WHITESPACE_RE.sub(" ", joined).strip()


# ---------------------------------------------------------------------------
# Save Intent Resolution
# ---------------------------------------------------------------------------
def _validate_save_mode(save_mode: Optional[str], *, insert_only: bool) -> Tuple[str, bool]:
    if save_mode is None:
        return SAVE_MODE_REPLACE, False
    if not isinstance(save_mode, str) or save_mode not in VALID_SAVE_MODES:
        raise BundleContractError(
            "INVALID_STATE",
            f"Unsupported save_mode {save_mode!r}; expected one of {sorted(VALID_SAVE_MODES)}.",
        )
    if insert_only and save_mode != SAVE_MODE_REPLACE:
        raise BundleContractError(
            "INVALID_STATE",
            f"insert_only=True requires save_mode='{SAVE_MODE_REPLACE}', got '{save_mode}'.",
        )
    return save_mode, True


_INPUT_KIND_TABLE = {
    (True, True, False): "structured",
    (True, True, True): "structured",
    (True, False, True): "hybrid",
    (False, False, True): "tabular",
    (True, False, False): "sentences_only",
    (False, True, False): "words_only",
    (False, False, False): "empty",
}


def _classify_input_kind(
    *,
    has_sentences: bool,
    has_words: bool,
    has_headers: bool,
    has_data_rows: bool,
) -> str:
    if has_headers != has_data_rows:
        raise BundleContractError(
            "INVALID_STATE",
            "Ambiguous tabular save: both headers and data_rows must be supplied together.",
        )
    has_tabular = has_headers and has_data_rows
    if has_words and has_tabular and not has_sentences:
        raise BundleContractError(
            "INVALID_STATE",
            "Ambiguous save input: cannot combine direct words with tabular rows without sentences.",
        )
    return _INPUT_KIND_TABLE[(has_sentences, has_words, has_tabular)]


def _build_projection_intent(input_kind: str, *, has_existing_session: bool, explicit_mode: bool) -> SaveIntent:
    if input_kind != "tabular":
        raise BundleContractError(
            "INVALID_STATE",
            f"save_mode='{SAVE_MODE_PROJECTION}' requires tabular headers and data_rows only.",
        )
    if not has_existing_session:
        raise BundleContractError(
            "INVALID_STATE",
            f"save_mode='{SAVE_MODE_PROJECTION}' requires an existing session.",
        )
    return SaveIntent(
        mode=SAVE_MODE_PROJECTION,
        input_kind=input_kind,
        replace_sentences=False,
        replace_words=False,
        tabular_authority=TABULAR_AUTHORITY_PROJECTION,
        explicit_mode=explicit_mode,
    )


def _build_replace_intent(
    input_kind: str,
    *,
    has_existing_words: bool,
    explicit_mode: bool,
) -> SaveIntent:
    if input_kind == "sentences_only" and has_existing_words:
        raise BundleContractError(
            "INVALID_STATE",
            "Ambiguous partial replacement: sentences supplied without words on an existing session with words; "
            "pass explicit words=[]/words=[...] for replace or save_mode='sparse'.",
        )
    if input_kind == "words_only" and not explicit_mode and has_existing_words:
        raise BundleContractError(
            "INVALID_STATE",
            "Ambiguous partial replacement: direct words supplied without explicit save_mode='replace' or 'sparse'.",
        )
    return SaveIntent(
        mode=SAVE_MODE_REPLACE,
        input_kind=input_kind,
        replace_sentences=input_kind in ("structured", "hybrid", "sentences_only", "tabular"),
        replace_words=input_kind in ("structured", "hybrid", "tabular", "words_only"),
        tabular_authority=TABULAR_AUTHORITY_AUTHORITATIVE,
        explicit_mode=explicit_mode,
    )


def _build_save_intent(
    mode: str,
    input_kind: str,
    *,
    explicit_mode: bool,
    has_existing_session: bool,
    has_existing_words: bool,
) -> SaveIntent:
    if mode == SAVE_MODE_PROJECTION:
        return _build_projection_intent(
            input_kind,
            has_existing_session=has_existing_session,
            explicit_mode=explicit_mode,
        )
    if mode == SAVE_MODE_SPARSE:
        if not has_existing_session:
            raise BundleContractError(
                "INVALID_STATE",
                f"save_mode='{SAVE_MODE_SPARSE}' requires an existing session.",
            )
        return SaveIntent(
            mode=SAVE_MODE_SPARSE,
            input_kind=input_kind,
            replace_sentences=False,
            replace_words=False,
            tabular_authority=TABULAR_AUTHORITY_AUTHORITATIVE,
            explicit_mode=explicit_mode,
        )
    return _build_replace_intent(
        input_kind,
        has_existing_words=has_existing_words,
        explicit_mode=explicit_mode,
    )


def resolve_save_intent(
    save_mode: Optional[str],
    *,
    has_sentences: bool,
    has_words: bool,
    has_headers: bool,
    has_data_rows: bool,
    insert_only: bool = False,
    has_existing_session: bool = False,
    has_existing_words: bool = False,
) -> SaveIntent:
    """Resolve and validate explicit save intent before any write or deletion."""
    mode, explicit_mode = _validate_save_mode(save_mode, insert_only=insert_only)
    input_kind = _classify_input_kind(
        has_sentences=has_sentences,
        has_words=has_words,
        has_headers=has_headers,
        has_data_rows=has_data_rows,
    )
    return _build_save_intent(
        mode,
        input_kind,
        explicit_mode=explicit_mode,
        has_existing_session=has_existing_session,
        has_existing_words=has_existing_words,
    )


# ---------------------------------------------------------------------------
# Ownership, Coordinate & Occurrence Validators (F2)
# ---------------------------------------------------------------------------
def _has_forbidden_path_char(value: str) -> bool:
    for ch in value:
        if ch in _FORBIDDEN_PATH_COMPONENT_CHARS or ch.isspace() or ord(ch) < 32 or ord(ch) == 127:
            return True
    return False


def _has_unsafe_dot_boundary(value: str) -> bool:
    return ".." in value or value.startswith(".") or value.endswith(".")


def is_windows_reserved_device_name(value: str) -> bool:
    """Return True iff value matches a Windows reserved DOS device stem (ignoring ADS colon, dot, trailing spaces)."""
    if not value:
        return False
    stem = value.split(":", 1)[0].split(".", 1)[0].rstrip(" .").lower()
    return stem in _WINDOWS_RESERVED_DEVICE_STEMS


def is_safe_path_component(value: str, *, max_len: int = MAX_PATH_COMPONENT_CHARS) -> bool:
    """Return True iff non-empty string is safe as a single filename component across OSes."""
    if not value or len(value) > max_len:
        return False
    if _has_unsafe_dot_boundary(value) or is_windows_reserved_device_name(value):
        return False
    return not _has_forbidden_path_char(value)


def validate_safe_path_component(
    raw: Any,
    *,
    field_name: str,
    allow_empty: bool = False,
    max_len: int = MAX_PATH_COMPONENT_CHARS,
) -> Optional[str]:
    """Validate an optional or required single-segment filename identifier (slug/language)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a string.")
    if raw == "":
        if allow_empty:
            return None
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' cannot be empty.")
    if not is_safe_path_component(raw, max_len=max_len):
        raise BundleContractError(
            "INVALID_PAYLOAD",
            f"Invalid '{field_name}' value {_bounded_value_repr(raw)}: forbidden path characters or whitespace.",
        )
    return raw


def validate_parent_session_zid(raw_zid: Any) -> str:
    """Validate that a bundle parent session identifier is a safe, URL-addressable non-sentinel ZID."""
    if not isinstance(raw_zid, str):
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid parent session_zid '{raw_zid!r}': must be a non-empty string.",
        )
    if (
        not _SAFE_SESSION_ZID_RE.match(raw_zid)
        or raw_zid == _ZERO_ZID_SENTINEL
        or is_windows_reserved_device_name(raw_zid)
    ):
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid session ZID '{raw_zid}' for SQLite storage persistence.",
        )
    return raw_zid


def validate_child_owner(
    record: Any,
    parent_zid: str,
    *,
    kind: str,
    index: int,
) -> None:
    """Reject explicitly null, blank, malformed, or foreign child session_zid values."""
    if not isinstance(record, Mapping):
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid {kind} record at index {index} for session '{parent_zid}': expected mapping.",
        )
    if "session_zid" not in record:
        return
    owner = record["session_zid"]
    if not isinstance(owner, str) or not owner.strip() or owner != parent_zid:
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid child session_zid '{owner!r}' on {kind}[{index}] for parent session '{parent_zid}'.",
        )


def validate_tabular_session_owner(cell_val: Any, parent_zid: str, *, row_index: int) -> None:
    """Validate an optional session_zid tabular column cell against the parent session."""
    if cell_val is None:
        return
    cleaned = str(cell_val).strip()
    if cleaned and cleaned != parent_zid:
        raise BundleContractError(
            "INVALID_STATE",
            f"Foreign tabular session_zid '{cleaned}' at row {row_index} for parent session '{parent_zid}'.",
        )


def _bounded_value_repr(value: Any, max_len: int = 48) -> str:
    raw = repr(value)
    if len(raw) <= max_len:
        return raw
    return f"{raw[:max_len]}... ({len(raw)} chars)"


def _parse_digit_str(value: str) -> Optional[int]:
    raw = value.strip()
    if not raw or not raw.isascii() or not raw.isdigit() or len(raw) > MAX_COORD_RAW_DIGITS:
        return None
    return int(raw)


def _coerce_coord_int(value: Any, label: str, session_zid: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        parsed = _parse_digit_str(value)
        if parsed is not None:
            return parsed
    raise BundleContractError(
        "INVALID_STATE",
        f"Invalid {label} {_bounded_value_repr(value)} for session '{session_zid}'",
    )


def parse_strict_coord_int(
    value: Any,
    *,
    minimum: int,
    label: str,
    session_zid: str,
    maximum: int = MAX_COORD_INT,
) -> int:
    """Parse a strict non-boolean integer coordinate within [minimum, min(maximum, SQLITE_MAX_INT)]."""
    number = _coerce_coord_int(value, label, session_zid)
    upper = min(maximum, SQLITE_MAX_INT)
    if number < minimum or number > upper:
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid {label} {_bounded_value_repr(value)} outside [{minimum}, {upper}] for session '{session_zid}'",
        )
    return number


_STRICT_SELECTED_STR_MAP: Mapping[str, int] = {
    "0": 0,
    "false": 0,
    "1": 1,
    "true": 1,
}


def parse_strict_selected(value: Any, *, session_zid: str) -> int:
    """Parse strict study selection flag; reject malformed non-null values fail-fast."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int) and value in (0, 1):
        return value
    if isinstance(value, str):
        mapped = _STRICT_SELECTED_STR_MAP.get(value.strip().lower())
        if mapped is not None:
            return mapped
    raise BundleContractError(
        "INVALID_STATE",
        f"Invalid selected value {_bounded_value_repr(value)} for session '{session_zid}'.",
    )


def parse_strict_leitner_box(value: Any, *, session_zid: str) -> int:
    """Parse strict positive integer leitner_box within [1, MAX_COORD_INT]; reject malformed values."""
    return parse_strict_coord_int(
        value,
        minimum=1,
        maximum=MAX_COORD_INT,
        label="leitner_box",
        session_zid=session_zid,
    )


def validate_word_study_fields(word: Mapping[str, Any], *, session_zid: str) -> None:
    """Validate non-null selected and leitner_box values fail-fast before SQL execution."""
    raw_sel = word.get("selected")
    if raw_sel is not None:
        parse_strict_selected(raw_sel, session_zid=session_zid)
    raw_box = word.get("leitner_box")
    if raw_box is not None:
        parse_strict_leitner_box(raw_box, session_zid=session_zid)


def validate_word_required_text(
    word: Mapping[str, Any],
    *,
    field_name: str,
    session_zid: str,
    index: int,
) -> str:
    """Require a word text field to be explicitly present as a string."""
    if field_name not in word or not isinstance(word[field_name], str):
        raise BundleContractError(
            "INVALID_STATE",
            f"Word[{index}] in session '{session_zid}' requires string '{field_name}'.",
        )
    return word[field_name]


def _norm_identity_text(value: Any) -> str:
    return normalize_lemma_key(value)


def _count_coord_pairs(entries: Sequence[Tuple[int, int, Any, Any]]) -> Dict[Tuple[int, int], int]:
    counts: Dict[Tuple[int, int], int] = {}
    for s_idx, t_ord, _lem, _quot in entries:
        pair = (s_idx, t_ord)
        counts[pair] = counts.get(pair, 0) + 1
    return counts


def _check_shared_constituent(
    pair: Tuple[int, int],
    count: int,
    norm_lem: str,
    norm_quot: str,
    seen_quots: Dict[Tuple[int, int], str],
    session_zid: str,
) -> None:
    if count <= 1:
        return
    if not norm_lem or seen_quots.setdefault(pair, norm_quot) != norm_quot:
        raise BundleContractError(
            "INVALID_STATE",
            f"Duplicate occurrence coordinate {pair} with incompatible constituent identity "
            f"for session '{session_zid}'",
        )


def _parse_sparse_word_id_opt(word: Mapping[str, Any], session_zid: str) -> Optional[int]:
    raw_wid = word.get("id") if word.get("id") is not None else word.get("word_id")
    if raw_wid is None or str(raw_wid).strip() == "":
        return None
    return parse_strict_coord_int(raw_wid, minimum=1, label="word_id", session_zid=session_zid)


def _validate_sparse_unique_coords(
    words: Sequence[Mapping[str, Any]],
    session_zid: str,
) -> None:
    """Reject duplicate targets in sparse patches before merge."""
    seen_coords: Set[Tuple[int, int, str]] = set()
    seen_ids: Set[int] = set()
    for w in words:
        wid = _parse_sparse_word_id_opt(w, session_zid)
        if wid is not None:
            if wid in seen_ids:
                raise BundleContractError("INVALID_STATE", f"Duplicate word_id {wid} for session '{session_zid}'")
            seen_ids.add(wid)
            continue
        key = (int(w["sentence_index"]), int(w["token_order"]), _norm_identity_text(w.get("lemma")))
        if key in seen_coords:
            raise BundleContractError(
                "INVALID_STATE",
                f"Duplicate occurrence coordinate ({key[0]}, {key[1]}) for session '{session_zid}'",
            )
        seen_coords.add(key)


def validate_unique_occurrence_coords(
    entries: Sequence[Tuple[int, int, Any, Any]],
    session_zid: str,
) -> None:
    """Ensure unique (sentence_index, token_order, lemma) while allowing distinct-lemma contractions."""
    pair_counts = _count_coord_pairs(entries)
    seen_keys: Set[Tuple[int, int, str]] = set()
    seen_quots: Dict[Tuple[int, int], str] = {}
    for s_idx, t_ord, raw_lem, raw_quot in entries:
        pair = (s_idx, t_ord)
        norm_lem = _norm_identity_text(raw_lem)
        _check_shared_constituent(
            pair, pair_counts[pair], norm_lem, _norm_identity_text(raw_quot), seen_quots, session_zid
        )
        coord_key = (s_idx, t_ord, norm_lem)
        if coord_key in seen_keys:
            raise BundleContractError(
                "INVALID_STATE",
                f"Duplicate occurrence coordinate {coord_key} for session '{session_zid}'",
            )
        seen_keys.add(coord_key)


def validate_word_sentence_references(
    word_sent_indices: Sequence[int],
    effective_sentence_indices: AbstractSet[int],
    session_zid: str,
) -> None:
    """Ensure every word references a sentence_index present in the effective parent sentence set."""
    for s_idx in word_sent_indices:
        if s_idx not in effective_sentence_indices:
            raise BundleContractError(
                "INVALID_STATE",
                f"Orphaned word references sentence_index {s_idx} outside effective sentence set "
                f"for session '{session_zid}'.",
            )


# ---------------------------------------------------------------------------
# Three-State Field Classification & Commutative Reduction (F2/F3/F5)
# ---------------------------------------------------------------------------
def _validate_optional_str(
    value: Any,
    *,
    field_name: str,
    sentence_index: int,
    session_zid: str,
) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid {field_name} type {type(value).__name__} for sentence_index {sentence_index} "
            f"in session '{session_zid}': expected string or null.",
        )
    return value


def classify_direct_source(
    record: Mapping[str, Any],
    *,
    require_source: bool,
    sentence_index: int,
    session_zid: str,
) -> FieldFact:
    """Classify a structured sentence_source strictly, preserving explicit blanks verbatim."""
    if "sentence_source" not in record:
        if require_source:
            raise BundleContractError(
                "INVALID_STATE",
                f"Missing required sentence_source for sentence_index {sentence_index} in session '{session_zid}'.",
            )
        return OMITTED_FACT
    raw = record["sentence_source"]
    if not isinstance(raw, str):
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid sentence_source type {type(raw).__name__} for sentence_index {sentence_index} "
            f"in session '{session_zid}': expected string.",
        )
    return FieldFact(FIELD_VALUE, raw)


def classify_tabular_source(
    raw: Any,
    *,
    sentence_index: int = 0,
    session_zid: str = "",
) -> FieldFact:
    """Classify a tabular SentenceSource cell while preserving non-blank padding verbatim."""
    if raw is None:
        return OMITTED_FACT
    if not isinstance(raw, str):
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid tabular SentenceSource type {type(raw).__name__} for sentence_index {sentence_index} "
            f"in session '{session_zid}': expected string.",
        )
    return FieldFact(FIELD_VALUE, raw) if raw.strip() else OMITTED_FACT


def classify_tabular_dest(raw: Any, *, present: bool, clear_empty: bool) -> FieldFact:
    """Classify a tabular SentenceDestination/SentenceDestination2 cell."""
    if not present or raw is None:
        return OMITTED_FACT
    raw_text = str(raw)
    stripped = raw_text.strip()
    if is_stored_translation_failure(stripped):
        return CLEAR_FACT
    if stripped == "":
        return CLEAR_FACT if clear_empty else OMITTED_FACT
    return FieldFact(FIELD_VALUE, raw_text)


def classify_tabular_optional_text(
    raw: Any,
    *,
    present: bool,
    clear_empty: bool = False,
) -> FieldFact:
    """Classify tabular IPA, audio, or provenance cells."""
    if not present or raw is None:
        return OMITTED_FACT
    cleaned = str(raw).strip()
    if cleaned:
        return FieldFact(FIELD_VALUE, cleaned)
    return CLEAR_FACT if clear_empty else OMITTED_FACT


def _validate_direct_optional_fields(
    record: Mapping[str, Any],
    *,
    sentence_index: int,
    session_zid: str,
) -> None:
    for field_name in _DIRECT_SENTENCE_STR_FIELDS:
        if field_name in record:
            _validate_optional_str(
                record[field_name],
                field_name=field_name,
                sentence_index=sentence_index,
                session_zid=session_zid,
            )


def _classify_direct_dest(
    record: Mapping[str, Any],
    key: str,
    *,
    scrub_stored_failures: bool = True,
) -> FieldFact:
    if key not in record or record[key] is None:
        return OMITTED_FACT
    raw_text = str(record[key])
    stripped = raw_text.strip()
    if stripped == "" or (scrub_stored_failures and is_stored_translation_failure(stripped)):
        return CLEAR_FACT
    return FieldFact(FIELD_VALUE, raw_text)


def _classify_direct_media(record: Mapping[str, Any], key: str) -> FieldFact:
    if key not in record or record[key] is None:
        return OMITTED_FACT
    cleaned = str(record[key]).strip()
    return FieldFact(FIELD_VALUE, cleaned) if cleaned else CLEAR_FACT


def _extract_present_stripped(record: Mapping[str, Any], key: str) -> Optional[str]:
    if key not in record or record[key] is None:
        return None
    return str(record[key]).strip()


def _classify_direct_provenance(
    record: Mapping[str, Any],
    *,
    sentence_index: int,
    session_zid: str,
) -> FieldFact:
    tp_val = _extract_present_stripped(record, "text_provenance")
    p_val = _extract_present_stripped(record, "provenance")
    if tp_val is not None and p_val is not None and tp_val != p_val:
        raise BundleContractError(
            "INVALID_STATE",
            f"Conflicting text_provenance and provenance for sentence_index {sentence_index} "
            f"in session '{session_zid}'.",
        )
    chosen = tp_val if tp_val is not None else p_val
    if chosen is None:
        return OMITTED_FACT
    return FieldFact(FIELD_VALUE, chosen) if chosen else CLEAR_FACT


def classify_direct_sentence(
    record: Mapping[str, Any],
    *,
    scrub_stored_failures: bool = True,
    require_source: bool = True,
    sentence_index: int = 0,
    session_zid: str = "",
) -> SentenceObservation:
    """Convert a structured sentence dictionary into a validated three-state SentenceObservation."""
    _validate_direct_optional_fields(record, sentence_index=sentence_index, session_zid=session_zid)
    return SentenceObservation(
        sentence_source=classify_direct_source(
            record,
            require_source=require_source,
            sentence_index=sentence_index,
            session_zid=session_zid,
        ),
        sentence_destination=_classify_direct_dest(
            record, "sentence_destination", scrub_stored_failures=scrub_stored_failures
        ),
        sentence_destination2=_classify_direct_dest(
            record, "sentence_destination2", scrub_stored_failures=scrub_stored_failures
        ),
        sentence_source_ipa=_classify_direct_media(record, "sentence_source_ipa"),
        sentence_source_audio=_classify_direct_media(record, "sentence_source_audio"),
        text_provenance=_classify_direct_provenance(
            record, sentence_index=sentence_index, session_zid=session_zid
        ),
    )


def _reduce_two_facts(
    acc: FieldFact,
    item: FieldFact,
    *,
    field_name: str,
    sentence_index: int,
    session_zid: str,
) -> FieldFact:
    if item.state == FIELD_OMITTED:
        return acc
    if acc.state == FIELD_OMITTED:
        return item
    if acc.state == item.state and acc.value == item.value:
        return acc
    raise BundleContractError(
        "INVALID_STATE",
        f"Conflicting {field_name} values for sentence_index {sentence_index} in session '{session_zid}'",
        details={"field": field_name, "sentence_index": sentence_index, "session_zid": session_zid},
    )


def reduce_field_facts(
    facts: Sequence[FieldFact],
    *,
    field_name: str,
    sentence_index: int,
    session_zid: str,
) -> FieldFact:
    """Commutative, order-independent reduction over three-state field facts."""
    acc = OMITTED_FACT
    for fact in facts:
        acc = _reduce_two_facts(
            acc,
            fact,
            field_name=field_name,
            sentence_index=sentence_index,
            session_zid=session_zid,
        )
    return acc


def _reduce_field_attr(
    observations: Sequence[SentenceObservation],
    field_name: str,
    *,
    sentence_index: int,
    session_zid: str,
) -> FieldFact:
    return reduce_field_facts(
        [getattr(obs, field_name) for obs in observations],
        field_name=field_name,
        sentence_index=sentence_index,
        session_zid=session_zid,
    )


def _reduce_observation_fields(
    observations: Sequence[SentenceObservation],
    *,
    sentence_index: int,
    session_zid: str,
    include_source: bool = True,
) -> SentenceObservation:
    src_fact = (
        _reduce_field_attr(observations, "sentence_source", sentence_index=sentence_index, session_zid=session_zid)
        if include_source
        else OMITTED_FACT
    )
    return SentenceObservation(
        sentence_source=src_fact,
        sentence_destination=_reduce_field_attr(
            observations, "sentence_destination", sentence_index=sentence_index, session_zid=session_zid
        ),
        sentence_destination2=_reduce_field_attr(
            observations, "sentence_destination2", sentence_index=sentence_index, session_zid=session_zid
        ),
        sentence_source_ipa=_reduce_field_attr(
            observations, "sentence_source_ipa", sentence_index=sentence_index, session_zid=session_zid
        ),
        sentence_source_audio=_reduce_field_attr(
            observations, "sentence_source_audio", sentence_index=sentence_index, session_zid=session_zid
        ),
        text_provenance=_reduce_field_attr(
            observations, "text_provenance", sentence_index=sentence_index, session_zid=session_zid
        ),
    )


def _scrub_existing_dest(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value)
    return "" if is_stored_translation_failure(text) else text


def _preserve_existing_sentence_record(
    existing: Mapping[str, Any],
    session_zid: str,
    sentence_index: int,
) -> Dict[str, Any]:
    return {
        "session_zid": session_zid,
        "sentence_index": sentence_index,
        "sentence_source": existing.get("sentence_source") or "",
        "sentence_destination": _scrub_existing_dest(existing.get("sentence_destination")),
        "sentence_destination2": _scrub_existing_dest(existing.get("sentence_destination2")),
        "sentence_source_ipa": existing.get("sentence_source_ipa"),
        "sentence_source_audio": existing.get("sentence_source_audio"),
        "text_provenance": existing.get("text_provenance"),
    }


def _resolve_same_source(source_fact: FieldFact, final_source: str, existing_source: str) -> bool:
    norm_existing = normalize_sentence_text(existing_source)
    if not norm_existing:
        return False
    if source_fact.state == FIELD_OMITTED:
        return True
    return normalize_sentence_text(final_source) == norm_existing


def _apply_dest_fact(
    fact: FieldFact,
    existing_val: Any,
    *,
    same_source: bool,
    scrub_stored_failures: bool = True,
) -> Optional[str]:
    if fact.state == FIELD_VALUE:
        return fact.value
    if fact.state == FIELD_CLEAR:
        return ""
    if not same_source:
        return None
    return _scrub_existing_dest(existing_val) if scrub_stored_failures else existing_val


def _apply_media_fact(fact: FieldFact, existing_val: Any, *, same_source: bool) -> Optional[str]:
    if fact.state == FIELD_VALUE:
        return fact.value
    if fact.state == FIELD_CLEAR:
        return ""
    return existing_val if same_source else None


def _is_dest_edited(fact: FieldFact, existing_val: Any, *, same_source: bool) -> bool:
    if not same_source:
        return True
    if fact.state in (FIELD_OMITTED, FIELD_CLEAR):
        return False
    return fact.value != existing_val


def _resolve_omitted_provenance(
    *,
    existing_val: Optional[str],
    default_provenance: Optional[str],
    same_source: bool,
    dest_edited: bool,
    dest_supplied: bool,
    has_any_dest: bool,
) -> Optional[str]:
    if not has_any_dest:
        return None
    if not same_source or dest_edited:
        return default_provenance
    if existing_val:
        return existing_val
    return default_provenance if dest_supplied else None


def _apply_provenance_fact(
    fact: FieldFact,
    *,
    existing_val: Optional[str],
    default_provenance: Optional[str],
    same_source: bool,
    dest_edited: bool,
    dest_supplied: bool,
    has_any_dest: bool,
) -> Optional[str]:
    if fact.state == FIELD_VALUE:
        return fact.value
    if fact.state == FIELD_CLEAR:
        return None
    return _resolve_omitted_provenance(
        existing_val=existing_val,
        default_provenance=default_provenance,
        same_source=same_source,
        dest_edited=dest_edited,
        dest_supplied=dest_supplied,
        has_any_dest=has_any_dest,
    )


def _has_nonempty_text(value: Optional[str]) -> bool:
    return bool(value and value.strip())


def _dest_update_flags(
    reduced: SentenceObservation,
    ex_d1: Any,
    ex_d2: Any,
    *,
    same_source: bool,
) -> Tuple[bool, bool]:
    edited = (
        _is_dest_edited(reduced.sentence_destination, ex_d1, same_source=same_source)
        or _is_dest_edited(reduced.sentence_destination2, ex_d2, same_source=same_source)
    )
    supplied = (
        reduced.sentence_destination.state == FIELD_VALUE
        or reduced.sentence_destination2.state == FIELD_VALUE
    )
    return edited, supplied


def _assemble_reconciled_sentence(
    reduced: SentenceObservation,
    *,
    session_zid: str,
    sentence_index: int,
    existing: Mapping[str, Any],
    fallback_source_text: str = "",
    default_text_provenance: Optional[str] = None,
    scrub_stored_failures: bool = True,
) -> Dict[str, Any]:
    existing_src = str(existing.get("sentence_source") or "")
    final_src = (
        str(reduced.sentence_source.value)
        if reduced.sentence_source.state == FIELD_VALUE
        else (existing_src or fallback_source_text or "")
    )
    same_src = _resolve_same_source(reduced.sentence_source, final_src, existing_src)
    ex_d1 = existing.get("sentence_destination")
    ex_d2 = existing.get("sentence_destination2")
    final_d1 = _apply_dest_fact(
        reduced.sentence_destination, ex_d1, same_source=same_src, scrub_stored_failures=scrub_stored_failures
    )
    final_d2 = _apply_dest_fact(
        reduced.sentence_destination2, ex_d2, same_source=same_src, scrub_stored_failures=scrub_stored_failures
    )
    dest_edited, dest_supplied = _dest_update_flags(reduced, ex_d1, ex_d2, same_source=same_src)
    return {
        "session_zid": session_zid,
        "sentence_index": sentence_index,
        "sentence_source": final_src,
        "sentence_destination": final_d1,
        "sentence_destination2": final_d2,
        "sentence_source_ipa": _apply_media_fact(
            reduced.sentence_source_ipa, existing.get("sentence_source_ipa"), same_source=same_src
        ),
        "sentence_source_audio": _apply_media_fact(
            reduced.sentence_source_audio, existing.get("sentence_source_audio"), same_source=same_src
        ),
        "text_provenance": _apply_provenance_fact(
            reduced.text_provenance,
            existing_val=existing.get("text_provenance"),
            default_provenance=default_text_provenance,
            same_source=same_src,
            dest_edited=dest_edited,
            dest_supplied=dest_supplied,
            has_any_dest=(_has_nonempty_text(final_d1) or _has_nonempty_text(final_d2)),
        ),
    }


def _single_mismatched_norm(
    obs_list: Sequence[SentenceObservation],
    existing_norm: str,
) -> Optional[str]:
    norms: Set[str] = set()
    for obs in obs_list:
        if obs.sentence_source.state == FIELD_VALUE:
            norm_val = normalize_sentence_text(obs.sentence_source.value or "")
            if norm_val:
                norms.add(norm_val)
    if len(norms) == 1:
        sole = next(iter(norms))
        return sole if sole != existing_norm else None
    return None


def _collect_group_mismatched_sources(
    tabular_groups: Mapping[int, Sequence[SentenceObservation]],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
) -> Dict[int, str]:
    mismatched: Dict[int, str] = {}
    for s_idx, obs_list in tabular_groups.items():
        existing_row = existing_by_idx.get(s_idx)
        if existing_row is None:
            continue
        existing_norm = normalize_sentence_text(str(existing_row.get("sentence_source") or ""))
        if not existing_norm:
            continue
        mismatch = _single_mismatched_norm(obs_list, existing_norm)
        if mismatch is not None:
            mismatched[s_idx] = mismatch
    return mismatched


def _is_shared_banner(
    indices: AbstractSet[int],
    inc_norm: str,
    existing_by_idx: Mapping[int, Mapping[str, Any]],
) -> bool:
    if len(indices) < 2:
        return False
    distinct_existing: Set[str] = set()
    for idx in indices:
        distinct_existing.add(normalize_sentence_text(str(existing_by_idx[idx].get("sentence_source") or "")))
    return len(distinct_existing) >= 2 and inc_norm not in distinct_existing


def _shared_holistic_banner_indices(
    mismatched: Mapping[int, str],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
) -> Set[int]:
    by_banner: Dict[str, Set[int]] = {}
    for s_idx, inc_norm in mismatched.items():
        by_banner.setdefault(inc_norm, set()).add(s_idx)
    flagged: Set[int] = set()
    for inc_norm, indices in by_banner.items():
        if _is_shared_banner(indices, inc_norm, existing_by_idx):
            flagged.update(indices)
    return flagged


def detect_holistic_overview_indices(
    tabular_groups: Mapping[int, Sequence[SentenceObservation]],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    *,
    session_source_raw_text: str = "",
) -> Set[int]:
    """Identify multi-sentence holistic banner or whole-document echo rows strictly by structural evidence."""
    if len(existing_by_idx) < 2:
        return set()
    mismatched = _collect_group_mismatched_sources(tabular_groups, existing_by_idx)
    flagged = _shared_holistic_banner_indices(mismatched, existing_by_idx)
    raw_doc_norm = normalize_sentence_text(session_source_raw_text)
    if raw_doc_norm:
        for s_idx, inc_norm in mismatched.items():
            if inc_norm == raw_doc_norm:
                flagged.add(s_idx)
    return flagged


def reconcile_sentence_group(
    observations: Sequence[SentenceObservation],
    *,
    session_zid: str,
    sentence_index: int,
    existing_sentence: Optional[Mapping[str, Any]] = None,
    fallback_source_text: str = "",
    default_text_provenance: Optional[str] = None,
    scrub_stored_failures: bool = True,
) -> Dict[str, Any]:
    """Reconcile a group of tabular observations for one canonical sentence_index."""
    reduced = _reduce_observation_fields(
        observations, sentence_index=sentence_index, session_zid=session_zid
    )
    return _assemble_reconciled_sentence(
        reduced,
        session_zid=session_zid,
        sentence_index=sentence_index,
        existing=existing_sentence or {},
        fallback_source_text=fallback_source_text,
        default_text_provenance=default_text_provenance,
        scrub_stored_failures=scrub_stored_failures,
    )


def _check_partial_tabular_replace(
    tabular_groups: Mapping[int, Sequence[SentenceObservation]],
    existing_word_sent_indices: AbstractSet[int],
    session_zid: str,
) -> None:
    missing = sorted(set(existing_word_sent_indices) - set(tabular_groups))
    if missing:
        raise BundleContractError(
            "INVALID_STATE",
            f"Ambiguous partial multi-sentence tabular replacement for session '{session_zid}': "
            f"omits sentence(s) {missing}; supply full rows or use save_mode='sparse'.",
        )


def _seed_preserved_sentences(
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    session_zid: str,
) -> Dict[int, Dict[str, Any]]:
    return {
        k: _preserve_existing_sentence_record(ex_s, session_zid, k)
        for k, ex_s in existing_by_idx.items()
    }


def _resolve_tabular_holistic_indices(
    tabular_groups: Mapping[int, Sequence[SentenceObservation]],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    *,
    explicit_mode: bool,
    session_source_raw_text: str,
) -> Set[int]:
    if explicit_mode:
        return set()
    return detect_holistic_overview_indices(
        tabular_groups, existing_by_idx, session_source_raw_text=session_source_raw_text
    )


def _tabular_fallback_source(
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    tabular_groups: Mapping[int, Sequence[SentenceObservation]],
    fallback_source_text: str,
) -> str:
    if len(existing_by_idx) > 1 or len(tabular_groups) > 1:
        return ""
    return fallback_source_text


def _guard_tabular_replace(
    tabular_groups: Mapping[int, Sequence[SentenceObservation]],
    existing_word_sent_indices: AbstractSet[int],
    session_zid: str,
    *,
    save_mode: Optional[str],
    explicit_mode: bool,
) -> None:
    if save_mode == SAVE_MODE_REPLACE and not explicit_mode and existing_word_sent_indices:
        _check_partial_tabular_replace(tabular_groups, existing_word_sent_indices, session_zid)


def reconcile_tabular_sentences(
    tabular_groups: Mapping[int, Sequence[SentenceObservation]],
    *,
    session_zid: str,
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    existing_word_sent_indices: AbstractSet[int] = frozenset(),
    save_mode: Optional[str] = None,
    explicit_mode: bool = False,
    fallback_source_text: str = "",
    session_source_raw_text: str = "",
    default_text_provenance: Optional[str] = None,
    scrub_stored_failures: bool = True,
) -> List[Dict[str, Any]]:
    """Reconcile tabular sentence groups with explicit projection, partial-replace, and holistic rules."""
    sent_map = _seed_preserved_sentences(existing_by_idx, session_zid)
    if save_mode == SAVE_MODE_PROJECTION:
        return [sent_map[k] for k in sorted(sent_map)]
    _guard_tabular_replace(
        tabular_groups,
        existing_word_sent_indices,
        session_zid,
        save_mode=save_mode,
        explicit_mode=explicit_mode,
    )
    holistic_indices = _resolve_tabular_holistic_indices(
        tabular_groups, existing_by_idx, explicit_mode=explicit_mode, session_source_raw_text=session_source_raw_text
    )
    eff_fallback = _tabular_fallback_source(existing_by_idx, tabular_groups, fallback_source_text)
    for s_idx in sorted(tabular_groups):
        if s_idx in holistic_indices:
            continue
        sent_map[s_idx] = reconcile_sentence_group(
            tabular_groups[s_idx],
            session_zid=session_zid,
            sentence_index=s_idx,
            existing_sentence=existing_by_idx.get(s_idx),
            fallback_source_text=eff_fallback,
            default_text_provenance=default_text_provenance,
            scrub_stored_failures=scrub_stored_failures,
        )
    return [sent_map[k] for k in sorted(sent_map)]


def _reconcile_direct_group(
    records: Sequence[Mapping[str, Any]],
    *,
    session_zid: str,
    sentence_index: int,
    existing_sentence: Optional[Mapping[str, Any]],
    default_text_provenance: Optional[str],
    scrub_stored_failures: bool = True,
    require_source: bool = True,
    allow_sparse_inherit: bool = False,
) -> Dict[str, Any]:
    obs = [
        classify_direct_sentence(
            rec,
            scrub_stored_failures=scrub_stored_failures,
            require_source=require_source,
            sentence_index=sentence_index,
            session_zid=session_zid,
        )
        for rec in records
    ]
    reduced = _reduce_observation_fields(obs, sentence_index=sentence_index, session_zid=session_zid)
    if allow_sparse_inherit and reduced.sentence_source.state == FIELD_OMITTED and existing_sentence is None:
        raise BundleContractError(
            "INVALID_STATE",
            f"Sparse update for new sentence_index {sentence_index} in session '{session_zid}' "
            "requires explicit string sentence_source.",
        )
    return _assemble_reconciled_sentence(
        reduced,
        session_zid=session_zid,
        sentence_index=sentence_index,
        existing=existing_sentence or {},
        default_text_provenance=default_text_provenance,
        scrub_stored_failures=scrub_stored_failures,
    )


def reconcile_direct_sentences(
    sentences: Sequence[Mapping[str, Any]],
    *,
    session_zid: str,
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    default_text_provenance: Optional[str] = None,
    scrub_stored_failures: bool = True,
    require_source: bool = True,
    allow_sparse_inherit: bool = False,
) -> List[Dict[str, Any]]:
    """Validate ownership/indices/source and reduce direct sentence records by canonical sentence_index."""
    grouped: Dict[int, List[Mapping[str, Any]]] = {}
    for idx, rec in enumerate(sentences):
        validate_child_owner(rec, session_zid, kind="sentences", index=idx)
        s_idx = parse_strict_coord_int(
            rec.get("sentence_index"), minimum=0, label="sentence_index", session_zid=session_zid
        )
        grouped.setdefault(s_idx, []).append(rec)
    return [
        _reconcile_direct_group(
            grouped[s_idx],
            session_zid=session_zid,
            sentence_index=s_idx,
            existing_sentence=existing_by_idx.get(s_idx),
            default_text_provenance=default_text_provenance,
            scrub_stored_failures=scrub_stored_failures,
            require_source=require_source,
            allow_sparse_inherit=allow_sparse_inherit,
        )
        for s_idx in sorted(grouped)
    ]


def _collect_auth_observations_by_idx(
    auth_sentences: Sequence[Mapping[str, Any]],
    session_zid: str,
    *,
    require_source: bool = True,
) -> Dict[int, SentenceObservation]:
    grouped: Dict[int, List[SentenceObservation]] = {}
    for idx, rec in enumerate(auth_sentences):
        validate_child_owner(rec, session_zid, kind="sentences", index=idx)
        s_idx = parse_strict_coord_int(
            rec.get("sentence_index"), minimum=0, label="sentence_index", session_zid=session_zid
        )
        grouped.setdefault(s_idx, []).append(
            classify_direct_sentence(
                rec,
                require_source=require_source,
                sentence_index=s_idx,
                session_zid=session_zid,
            )
        )
    return {
        s_idx: _reduce_observation_fields(obs_list, sentence_index=s_idx, session_zid=session_zid)
        for s_idx, obs_list in grouped.items()
    }


def _obs_matches_auth_source(obs: SentenceObservation, auth_src: str) -> bool:
    if obs.sentence_source.state != FIELD_VALUE or not auth_src:
        return True
    return normalize_sentence_text(obs.sentence_source.value or "") == normalize_sentence_text(auth_src)


def _normalize_hybrid_tabular_dest(
    tab_reduced: SentenceObservation,
    auth_obs: SentenceObservation,
) -> FieldFact:
    d1 = tab_reduced.sentence_destination
    d2 = tab_reduced.sentence_destination2
    a2 = auth_obs.sentence_destination2
    is_padded_alias = (
        d1.state == FIELD_VALUE
        and a2.state == FIELD_VALUE
        and d1.value == a2.value
        and (d2.state == FIELD_OMITTED or d2.value == a2.value)
    )
    return OMITTED_FACT if is_padded_alias else d1


def _merge_hybrid_observation(
    auth_obs: SentenceObservation,
    tab_reduced: SentenceObservation,
    *,
    tabular_authority: str,
    s_idx: int,
    session_zid: str,
) -> SentenceObservation:
    if tabular_authority == TABULAR_AUTHORITY_MEDIA_ONLY:
        d1, d2, prov = auth_obs.sentence_destination, auth_obs.sentence_destination2, auth_obs.text_provenance
    else:
        tab_d1 = _normalize_hybrid_tabular_dest(tab_reduced, auth_obs)
        d1 = _reduce_two_facts(
            auth_obs.sentence_destination, tab_d1,
            field_name="sentence_destination", sentence_index=s_idx, session_zid=session_zid,
        )
        d2 = _reduce_two_facts(
            auth_obs.sentence_destination2, tab_reduced.sentence_destination2,
            field_name="sentence_destination2", sentence_index=s_idx, session_zid=session_zid,
        )
        prov = _reduce_two_facts(
            auth_obs.text_provenance, tab_reduced.text_provenance,
            field_name="text_provenance", sentence_index=s_idx, session_zid=session_zid,
        )
    ipa = _reduce_two_facts(
        auth_obs.sentence_source_ipa, tab_reduced.sentence_source_ipa,
        field_name="sentence_source_ipa", sentence_index=s_idx, session_zid=session_zid,
    )
    audio = _reduce_two_facts(
        auth_obs.sentence_source_audio, tab_reduced.sentence_source_audio,
        field_name="sentence_source_audio", sentence_index=s_idx, session_zid=session_zid,
    )
    return SentenceObservation(
        sentence_source=auth_obs.sentence_source,
        sentence_destination=d1,
        sentence_destination2=d2,
        sentence_source_ipa=ipa,
        sentence_source_audio=audio,
        text_provenance=prov,
    )


def _apply_hybrid_tabular_group(
    auth_obs: SentenceObservation,
    obs_list: Sequence[SentenceObservation],
    existing: Mapping[str, Any],
    *,
    s_idx: int,
    session_zid: str,
    tabular_authority: str,
    default_text_provenance: Optional[str],
) -> Dict[str, Any]:
    auth_src = str(auth_obs.sentence_source.value or "") if auth_obs.sentence_source.state == FIELD_VALUE else str(
        existing.get("sentence_source") or ""
    )
    matching = [obs for obs in obs_list if _obs_matches_auth_source(obs, auth_src)]
    if not matching:
        merged_obs = auth_obs
    else:
        tab_reduced = _reduce_observation_fields(
            matching,
            sentence_index=s_idx,
            session_zid=session_zid,
            include_source=False,
        )
        merged_obs = _merge_hybrid_observation(
            auth_obs,
            tab_reduced,
            tabular_authority=tabular_authority,
            s_idx=s_idx,
            session_zid=session_zid,
        )
    return _assemble_reconciled_sentence(
        merged_obs,
        session_zid=session_zid,
        sentence_index=s_idx,
        existing=existing,
        default_text_provenance=default_text_provenance,
    )


def _auth_source_map(
    auth_obs_by_idx: Mapping[int, SentenceObservation],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
) -> Mapping[int, Mapping[str, Any]]:
    sources: Dict[int, Dict[str, Any]] = {}
    for s_idx, obs in auth_obs_by_idx.items():
        if obs.sentence_source.state == FIELD_VALUE:
            sources[s_idx] = {"sentence_source": obs.sentence_source.value}
    return sources if sources else existing_by_idx


def _validate_sparse_hybrid_new_sentences(
    auth_obs_by_idx: Mapping[int, SentenceObservation],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    session_zid: str,
) -> None:
    for s_idx, obs in auth_obs_by_idx.items():
        if s_idx not in existing_by_idx and obs.sentence_source.state != FIELD_VALUE:
            raise BundleContractError(
                "INVALID_STATE",
                f"New sentence_index {s_idx} in sparse hybrid save for session '{session_zid}' "
                "requires explicit sentence_source.",
            )


def reconcile_hybrid_sentences(
    auth_sentences: Sequence[Mapping[str, Any]],
    tabular_groups: Mapping[int, Sequence[SentenceObservation]],
    *,
    session_zid: str,
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    default_text_provenance: Optional[str] = None,
    save_mode: str = SAVE_MODE_REPLACE,
    tabular_authority: str = TABULAR_AUTHORITY_MEDIA_ONLY,
    session_source_raw_text: str = "",
) -> List[Dict[str, Any]]:
    """Reconcile authoritative structured sentences with validated tabular row observations."""
    if tabular_authority not in VALID_TABULAR_AUTHORITIES:
        raise BundleContractError("INVALID_STATE", f"Invalid tabular_authority {tabular_authority!r}.")
    auth_obs_by_idx = _collect_auth_observations_by_idx(
        auth_sentences, session_zid, require_source=(save_mode == SAVE_MODE_REPLACE)
    )
    if save_mode == SAVE_MODE_SPARSE:
        _validate_sparse_hybrid_new_sentences(auth_obs_by_idx, existing_by_idx, session_zid)
    holistic = detect_holistic_overview_indices(
        tabular_groups,
        _auth_source_map(auth_obs_by_idx, existing_by_idx),
        session_source_raw_text=session_source_raw_text,
    )
    results: List[Dict[str, Any]] = []
    for s_idx in sorted(auth_obs_by_idx):
        obs_list = () if s_idx in holistic else tabular_groups.get(s_idx, ())
        results.append(
            _apply_hybrid_tabular_group(
                auth_obs_by_idx[s_idx],
                obs_list,
                existing_by_idx.get(s_idx) or {},
                s_idx=s_idx,
                session_zid=session_zid,
                tabular_authority=tabular_authority,
                default_text_provenance=default_text_provenance,
            )
        )
    return results


# ---------------------------------------------------------------------------
# Session source_raw_text Coherence
# ---------------------------------------------------------------------------
def _join_sentence_sources(sentences: Sequence[Mapping[str, Any]], text_mode: str) -> str:
    sep = "\n" if text_mode == "multi" else " "
    ordered = sorted(sentences, key=lambda s: int(s.get("sentence_index", 0)))
    parts = [str(s.get("sentence_source") or "") for s in ordered]
    return sep.join(parts)


def _sentences_source_changed(
    final_sentences: Sequence[Mapping[str, Any]],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
) -> bool:
    for sent in final_sentences:
        s_idx = int(sent["sentence_index"])
        if s_idx not in existing_by_idx:
            return True
        if str(sent.get("sentence_source") or "") != str(existing_by_idx[s_idx].get("sentence_source") or ""):
            return True
    return len(final_sentences) != len(existing_by_idx)


def _raw_text_or_empty(value: Optional[str]) -> str:
    return "" if value is None else str(value)


def _source_raw_unchanged_or_empty(supplied: str, existing_raw: str) -> bool:
    return supplied == "" or normalize_sentence_text(supplied) == normalize_sentence_text(existing_raw)


def _tokenize_source_words(text: str) -> Tuple[str, ...]:
    return tuple(_UNICODE_WORD_RE.findall(normalize_sentence_text(text).lower()))


def _find_contiguous_slice(
    haystack: Sequence[str],
    needle: Sequence[str],
    min_start: int,
) -> Optional[int]:
    n_len = len(needle)
    limit = len(haystack) - n_len + 1
    for start in range(min_start, max(min_start, limit)):
        if haystack[start : start + n_len] == needle:
            return start
    return None


def _next_token_slice_pos(
    raw_tokens: Tuple[str, ...],
    sent_tokens: Tuple[str, ...],
    cursor: int,
    prev_len: int,
) -> Optional[int]:
    starts = (cursor + prev_len, cursor + 1, cursor) if prev_len > 0 else (cursor,)
    for min_start in starts:
        hit = _find_contiguous_slice(raw_tokens, sent_tokens, min_start)
        if hit is not None:
            return hit
    return None


def _multi_tokens_cover_raw(
    raw_tokens: Tuple[str, ...],
    ordered_sources: Sequence[str],
) -> bool:
    if not raw_tokens:
        return all(not _tokenize_source_words(src) for src in ordered_sources)
    covered: Set[int] = set()
    cursor = 0
    prev_len = 0
    for src in ordered_sources:
        sent_tokens = _tokenize_source_words(src)
        if not sent_tokens:
            continue
        pos = _next_token_slice_pos(raw_tokens, sent_tokens, cursor, prev_len)
        if pos is None:
            return False
        covered.update(range(pos, pos + len(sent_tokens)))
        cursor = pos
        prev_len = len(sent_tokens)
    return len(covered) == len(raw_tokens)


def _is_multi_raw_coherent(
    supplied: str,
    final_sentences: Sequence[Mapping[str, Any]],
) -> bool:
    ordered = sorted(final_sentences, key=lambda s: int(s.get("sentence_index", 0)))
    ordered_sources = [str(s.get("sentence_source") or "") for s in ordered]
    if normalize_sentence_text(supplied) == normalize_sentence_text(" ".join(ordered_sources)):
        return True
    return _multi_tokens_cover_raw(_tokenize_source_words(supplied), ordered_sources)


def _tokens_match_single_raw(r_norm: str, s_norm: str) -> bool:
    if r_norm == s_norm:
        return True
    r_toks = _tokenize_source_words(r_norm)
    s_toks = _tokenize_source_words(s_norm)
    if not r_toks or not s_toks:
        return False
    if len(r_toks) >= len(s_toks):
        return _find_contiguous_slice(r_toks, s_toks, 0) is not None
    return _find_contiguous_slice(s_toks, r_toks, 0) is not None


def _validate_single_raw_coherent(supplied: str, sent_source: str, session_zid: str) -> None:
    s_norm = normalize_sentence_text(sent_source)
    r_norm = normalize_sentence_text(supplied)
    if not s_norm:
        if r_norm:
            raise BundleContractError(
                "INVALID_STATE",
                f"Inconsistent non-empty source_raw_text with blank sentence_source for session '{session_zid}'.",
            )
        return
    if not r_norm or not _tokens_match_single_raw(r_norm, s_norm):
        raise BundleContractError(
            "INVALID_STATE",
            f"Inconsistent source_raw_text and sentence_source for session '{session_zid}'.",
        )


def _validate_source_raw_coherence(
    supplied: str,
    final_sentences: Sequence[Mapping[str, Any]],
    session_zid: str,
) -> None:
    if not final_sentences:
        if normalize_sentence_text(supplied) != "":
            raise BundleContractError(
                "INVALID_STATE",
                f"Non-empty source_raw_text is inconsistent with empty sentences for session '{session_zid}'.",
            )
        return
    if len(final_sentences) == 1:
        _validate_single_raw_coherent(supplied, str(final_sentences[0].get("sentence_source") or ""), session_zid)
        return
    if not _is_multi_raw_coherent(supplied, final_sentences):
        raise BundleContractError(
            "INVALID_STATE",
            f"Inconsistent multi-sentence source_raw_text for session '{session_zid}'.",
        )


def _resolve_new_session_raw_text(
    supplied_raw_text: Optional[str],
    final_sentences: Sequence[Mapping[str, Any]],
    *,
    text_mode: str,
    session_zid: str,
    allow_companion_source_text: bool,
) -> str:
    if supplied_raw_text is None:
        return _join_sentence_sources(final_sentences, text_mode)
    supplied = str(supplied_raw_text)
    if supplied == "" and final_sentences:
        return _join_sentence_sources(final_sentences, text_mode)
    if not allow_companion_source_text:
        _validate_source_raw_coherence(supplied, final_sentences, session_zid)
    return supplied


def _resolve_unchanged_raw_text(
    supplied_raw_text: Optional[str],
    existing_raw: str,
    final_sentences: Sequence[Mapping[str, Any]],
    session_zid: str,
) -> str:
    if supplied_raw_text is None:
        return existing_raw
    supplied = str(supplied_raw_text)
    if normalize_sentence_text(supplied) == normalize_sentence_text(existing_raw):
        return supplied if supplied != "" else existing_raw
    _validate_source_raw_coherence(supplied, final_sentences, session_zid)
    return supplied


def _resolve_changed_raw_text(
    supplied_raw_text: Optional[str],
    existing_raw: str,
    final_sentences: Sequence[Mapping[str, Any]],
    *,
    text_mode: str,
    session_zid: str,
) -> str:
    if not final_sentences:
        candidate = existing_raw if supplied_raw_text is None else str(supplied_raw_text)
        _validate_source_raw_coherence(candidate, final_sentences, session_zid)
        return candidate
    supplied = _raw_text_or_empty(supplied_raw_text)
    if _source_raw_unchanged_or_empty(supplied, existing_raw):
        return _join_sentence_sources(final_sentences, text_mode)
    _validate_source_raw_coherence(supplied, final_sentences, session_zid)
    return supplied


def resolve_session_source_raw_text(
    supplied_raw_text: Optional[str],
    *,
    existing_raw_text: Optional[str],
    final_sentences: Sequence[Mapping[str, Any]],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    text_mode: str,
    has_existing_session: bool,
    session_zid: str = "",
    allow_companion_source_text: bool = False,
) -> str:
    """Derive or validate coherent session source_raw_text against authoritative sentences."""
    existing_raw = _raw_text_or_empty(existing_raw_text)
    if not has_existing_session:
        return _resolve_new_session_raw_text(
            supplied_raw_text,
            final_sentences,
            text_mode=text_mode,
            session_zid=session_zid,
            allow_companion_source_text=allow_companion_source_text,
        )
    if not _sentences_source_changed(final_sentences, existing_sentences_by_idx):
        return _resolve_unchanged_raw_text(supplied_raw_text, existing_raw, final_sentences, session_zid)
    return _resolve_changed_raw_text(
        supplied_raw_text, existing_raw, final_sentences, text_mode=text_mode, session_zid=session_zid
    )


# ---------------------------------------------------------------------------
# Word Identity, Provenance & Sparse Merge Planning
# ---------------------------------------------------------------------------
def _find_lemma_candidate(
    cands: Sequence[Dict[str, Any]],
    new_lemma: str,
) -> Optional[Dict[str, Any]]:
    for cand in cands:
        if _norm_identity_text(cand.get("lemma")) == new_lemma:
            return cand
    return None


def _match_nonblank_lemma_word(
    cands: Sequence[Dict[str, Any]],
    new_lemma: str,
) -> Dict[str, Any]:
    hit = _find_lemma_candidate(cands, new_lemma)
    if hit is not None:
        return hit
    if len(cands) == 1 and not _norm_identity_text(cands[0].get("lemma")):
        return cands[0]
    return {}


def _match_blank_lemma_word(
    cands: Sequence[Dict[str, Any]],
    sentence_idx: int,
    token_order: int,
    *,
    strict_contraction: bool,
) -> Dict[str, Any]:
    if len(cands) == 1:
        return cands[0]
    if strict_contraction:
        raise BundleContractError(
            "INVALID_STATE",
            f"Ambiguous omitted lemma for shared contraction coordinate ({sentence_idx}, {token_order}).",
        )
    return {}


def match_existing_word(
    existing_words_by_coord: Mapping[Tuple[Any, Any], Any],
    sentence_idx: int,
    token_order: int,
    lemma: Optional[str],
    *,
    strict_contraction: bool = False,
) -> Dict[str, Any]:
    """Match an incoming word to an existing occurrence strictly by (sentence_index, token_order, lemma)."""
    raw = existing_words_by_coord.get((sentence_idx, token_order))
    if not raw:
        return {}
    cands = [raw] if isinstance(raw, dict) else list(raw)
    new_lemma = _norm_identity_text(lemma)
    if new_lemma:
        return _match_nonblank_lemma_word(cands, new_lemma)
    return _match_blank_lemma_word(cands, sentence_idx, token_order, strict_contraction=strict_contraction)


def resolve_word_provenance(
    explicit_prov: Optional[str],
    *,
    explicit_clear: bool = False,
    existing_prov: Optional[str] = None,
    incoming_dest: Optional[str] = None,
    existing_dest: Optional[str] = None,
    dest_failed: bool = False,
    existing_dest_scrubbed: bool = False,
) -> Optional[str]:
    """Resolve word attribution without keeping stale provenance after an unattributed edit."""
    if explicit_clear:
        return None
    if explicit_prov:
        return explicit_prov
    if dest_failed or existing_dest_scrubbed:
        return None
    if incoming_dest is not None and incoming_dest != existing_dest:
        return None
    return existing_prov


def _has_explicit_empty_prov(incoming_w: Mapping[str, Any]) -> bool:
    for key in ("word_provenance", "provenance"):
        if key in incoming_w and incoming_w[key] in (None, ""):
            return True
    return False


def _resolve_sparse_word_provenance(
    existing_w: Mapping[str, Any],
    incoming_w: Mapping[str, Any],
) -> Optional[str]:
    explicit_prov = incoming_w.get("word_provenance") or incoming_w.get("provenance")
    explicit_clear = _has_explicit_empty_prov(incoming_w) and not explicit_prov
    dest_present = "word_destination" in incoming_w
    inc_dest = incoming_w["word_destination"] if dest_present else None
    dest_cleared = dest_present and inc_dest in (None, "") and bool(existing_w.get("word_destination"))
    return resolve_word_provenance(
        explicit_prov,
        explicit_clear=explicit_clear,
        existing_prov=existing_w.get("word_provenance"),
        incoming_dest=inc_dest,
        existing_dest=existing_w.get("word_destination"),
        dest_failed=dest_cleared,
    )


def _validate_extra_mapping(raw_val: Any, label: str) -> Dict[str, Any]:
    if not isinstance(raw_val, dict):
        raise BundleContractError("INVALID_STATE", f"Invalid extra_fields for {label}: expected mapping or null.")
    for key in raw_val:
        if str(key).strip().lower().replace("_", "") == "extrafields":
            raise BundleContractError("INVALID_STATE", f"Recursive extra_fields key forbidden for {label}.")
    return raw_val


def _merge_single_extra_key(target: Dict[str, Any], key: str, val: Any) -> None:
    if val is None or (val == "" and key not in _EXPLICIT_EMPTY_STUDY_KEYS):
        target.pop(key, None)
    else:
        target[key] = val


def _is_whole_map_clear(val: Any) -> bool:
    return val is None or (isinstance(val, dict) and not val)


def _apply_sparse_extra_fields(
    merged: Dict[str, Any],
    existing_w: Mapping[str, Any],
    incoming_w: Mapping[str, Any],
) -> None:
    if "extra_fields" not in incoming_w:
        return
    val = incoming_w["extra_fields"]
    if _is_whole_map_clear(val):
        merged["extra_fields"] = None
        return
    patch = _validate_extra_mapping(val, "sparse word update")
    base = existing_w.get("extra_fields")
    out = dict(base) if isinstance(base, dict) else {}
    for key, entry_val in patch.items():
        _merge_single_extra_key(out, key, entry_val)
    merged["extra_fields"] = out or None


def _validate_word_extra_fields_value(raw_val: Any, label: str) -> None:
    if raw_val is None:
        return
    if isinstance(raw_val, dict):
        _validate_extra_mapping(raw_val, label)
        return
    if isinstance(raw_val, str):
        if not raw_val.strip():
            return
        try:
            parsed = json.loads(raw_val)
        except ValueError as err:
            raise BundleContractError("INVALID_STATE", f"Malformed extra_fields JSON for {label}.") from err
        _validate_extra_mapping(parsed, label)
        return
    raise BundleContractError("INVALID_STATE", f"Invalid extra_fields for {label}: expected mapping or null.")


def _validate_sparse_null_fields(incoming_w: Mapping[str, Any]) -> None:
    for field in ("lemma", "quotation", "selected", "leitner_box"):
        if field in incoming_w and incoming_w[field] is None:
            raise BundleContractError("INVALID_STATE", f"Sparse word update cannot set required '{field}' to null.")


def _validate_sparse_blank_identity(
    existing_w: Mapping[str, Any],
    incoming_w: Mapping[str, Any],
) -> None:
    for field in ("lemma", "quotation"):
        if field in incoming_w and str(incoming_w[field]).strip() == "":
            if str(existing_w.get(field) or "").strip() != "":
                raise BundleContractError("INVALID_STATE", f"Sparse word update cannot clear existing '{field}'.")


def _validate_sparse_nonnull_fields(
    existing_w: Mapping[str, Any],
    incoming_w: Mapping[str, Any],
) -> None:
    _validate_sparse_null_fields(incoming_w)
    _validate_sparse_blank_identity(existing_w, incoming_w)


def _merge_single_sparse_word(
    existing_w: Mapping[str, Any],
    incoming_w: Mapping[str, Any],
) -> Dict[str, Any]:
    _validate_sparse_nonnull_fields(existing_w, incoming_w)
    merged = dict(existing_w)
    for key, val in incoming_w.items():
        if key not in ("id", "word_id", "extra_fields"):
            merged[key] = val
    merged["word_provenance"] = _resolve_sparse_word_provenance(existing_w, incoming_w)
    _apply_sparse_extra_fields(merged, existing_w, incoming_w)
    return merged


def _build_new_sparse_word(
    incoming_w: Mapping[str, Any],
    *,
    session_zid: str,
    index: int,
) -> Dict[str, Any]:
    _validate_sparse_null_fields(incoming_w)
    validate_word_required_text(incoming_w, field_name="quotation", session_zid=session_zid, index=index)
    validate_word_required_text(incoming_w, field_name="lemma", session_zid=session_zid, index=index)
    if "extra_fields" in incoming_w:
        _validate_word_extra_fields_value(incoming_w.get("extra_fields"), f"word[{index}]")
    created = {k: v for k, v in incoming_w.items() if k not in ("id", "word_id")}
    created.setdefault("word_provenance", incoming_w.get("provenance"))
    return created


def _index_words_by_id(words: Sequence[Mapping[str, Any]]) -> Dict[int, Dict[str, Any]]:
    result: Dict[int, Dict[str, Any]] = {}
    for w in words:
        if w.get("id") is not None:
            result[int(w["id"])] = dict(w)
    return result


def _extract_incoming_word_id(word: Mapping[str, Any], session_zid: str, index: int) -> Optional[int]:
    raw_id = word.get("id")
    raw_wid = word.get("word_id")
    if raw_id is None and raw_wid is None:
        return None
    if raw_id is not None and raw_wid is not None and str(raw_id).strip() != str(raw_wid).strip():
        raise BundleContractError(
            "INVALID_STATE",
            f"Conflicting id ({raw_id!r}) and word_id ({raw_wid!r}) on word[{index}] in session '{session_zid}'.",
        )
    chosen = raw_id if raw_id is not None else raw_wid
    return parse_strict_coord_int(chosen, minimum=1, label="word_id", session_zid=session_zid)


def _check_anchor_field_match(
    word: Mapping[str, Any],
    existing: Mapping[str, Any],
    field_name: str,
    session_zid: str,
    word_id: int,
) -> None:
    if field_name not in word or word[field_name] in (None, ""):
        return
    if _norm_identity_text(word[field_name]) != _norm_identity_text(existing.get(field_name)):
        raise BundleContractError(
            "INVALID_STATE",
            f"Row id {word_id} conflicts with supplied {field_name} in session '{session_zid}'.",
        )


def validate_word_id_anchor(
    word: Mapping[str, Any],
    existing_words_by_id: Mapping[int, Mapping[str, Any]],
    *,
    session_zid: str,
    index: int,
    has_existing_session: bool,
) -> Optional[int]:
    """Validate optional id/word_id anchor against coordinates, lemma, and quotation."""
    word_id = _extract_incoming_word_id(word, session_zid, index)
    if word_id is None:
        return None
    if not has_existing_session or word_id not in existing_words_by_id:
        raise BundleContractError(
            "INVALID_STATE",
            f"Unknown or foreign word id {word_id} on word[{index}] in session '{session_zid}'.",
        )
    ex = existing_words_by_id[word_id]
    if (int(word["sentence_index"]), int(word["token_order"])) != (
        int(ex["sentence_index"]),
        int(ex["token_order"]),
    ):
        raise BundleContractError(
            "INVALID_STATE",
            f"Row id {word_id} conflicts with supplied coordinates in session '{session_zid}'.",
        )
    _check_anchor_field_match(word, ex, "lemma", session_zid, word_id)
    _check_anchor_field_match(word, ex, "quotation", session_zid, word_id)
    return word_id


def _occurrence_identity_tuple(word: Mapping[str, Any]) -> Tuple[int, int, str, str]:
    return (
        int(word["sentence_index"]),
        int(word["token_order"]),
        _norm_identity_text(word.get("lemma")),
        _norm_identity_text(word.get("quotation")),
    )


def validate_unmarked_compatibility_write(
    *,
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    final_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    existing_words: Sequence[Mapping[str, Any]],
    final_words: Sequence[Mapping[str, Any]],
    session_zid: str,
) -> None:
    """Reject unmarked existing-session writes that drop sentences, words, or replace identities."""
    missing_sents = sorted(set(existing_sentences_by_idx) - set(final_sentences_by_idx))
    if missing_sents:
        raise BundleContractError(
            "INVALID_STATE",
            f"Unmarked save for session '{session_zid}' omits existing sentence(s) {missing_sents}; "
            "pass save_mode='replace' or save_mode='sparse'.",
        )
    final_identities = {_occurrence_identity_tuple(w) for w in final_words}
    missing_words = [
        _occurrence_identity_tuple(w)
        for w in existing_words
        if _occurrence_identity_tuple(w) not in final_identities
    ]
    if missing_words:
        raise BundleContractError(
            "INVALID_STATE",
            f"Unmarked save for session '{session_zid}' drops or replaces existing occurrence(s) "
            f"{missing_words[:3]}; pass save_mode='replace' or save_mode='sparse'.",
        )


def _constituent_signature(
    sent_source: str,
    words_at_coord: Sequence[Mapping[str, Any]],
) -> Tuple[str, FrozenSet[Tuple[str, str]]]:
    members = frozenset(
        (_norm_identity_text(w.get("lemma")), _norm_identity_text(w.get("quotation")))
        for w in words_at_coord
    )
    return normalize_sentence_text(sent_source), members


def _group_words_by_coord(
    words: Sequence[Mapping[str, Any]],
) -> Dict[Tuple[int, int], List[Mapping[str, Any]]]:
    grouped: Dict[Tuple[int, int], List[Mapping[str, Any]]] = {}
    for w in words:
        grouped.setdefault((int(w["sentence_index"]), int(w["token_order"])), []).append(w)
    return grouped


def _sent_source_at(sent_map: Mapping[int, Mapping[str, Any]], s_idx: int) -> str:
    row = sent_map.get(s_idx)
    return str(row.get("sentence_source") or "") if row else ""


def _overview_coord_matches(
    coord: Tuple[int, int],
    old_by_coord: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
    new_by_coord: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    final_sentences_by_idx: Mapping[int, Mapping[str, Any]],
) -> bool:
    old_w = old_by_coord.get(coord, ())
    new_w = new_by_coord.get(coord, ())
    if not old_w or not new_w:
        return False
    old_sig = _constituent_signature(_sent_source_at(existing_sentences_by_idx, coord[0]), old_w)
    new_sig = _constituent_signature(_sent_source_at(final_sentences_by_idx, coord[0]), new_w)
    return old_sig == new_sig


def plan_overview_selection_deletions(
    existing_overview_coords: AbstractSet[Tuple[int, int]],
    *,
    existing_words: Sequence[Mapping[str, Any]],
    final_words: Sequence[Mapping[str, Any]],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    final_sentences_by_idx: Mapping[int, Mapping[str, Any]],
) -> Tuple[Tuple[int, int], ...]:
    """Delete Overview slots unless sentence source and full constituent set match exactly."""
    if not existing_overview_coords:
        return ()
    old_by_coord = _group_words_by_coord(existing_words)
    new_by_coord = _group_words_by_coord(final_words)
    return tuple(
        coord
        for coord in sorted(existing_overview_coords)
        if not _overview_coord_matches(
            coord, old_by_coord, new_by_coord, existing_sentences_by_idx, final_sentences_by_idx
        )
    )


def _check_sparse_word_token_order(
    word: Mapping[str, Any],
    *,
    index: int,
    session_zid: str,
) -> int:
    if "token_order" not in word or word["token_order"] is None or word["token_order"] == "":
        raise BundleContractError(
            "INVALID_STATE",
            f"Word[{index}] in session '{session_zid}' requires explicit token_order.",
        )
    return parse_strict_coord_int(word["token_order"], minimum=0, label="token_order", session_zid=session_zid)


def _has_explicit_token_order(word: Mapping[str, Any]) -> bool:
    return "token_order" in word


def _normalize_single_word_for_plan(
    raw_w: Mapping[str, Any],
    *,
    idx: int,
    has_tok: bool,
    session_zid: str,
    has_existing_session: bool,
    require_full_text: bool,
    existing_words_by_id: Mapping[int, Mapping[str, Any]],
) -> Dict[str, Any]:
    validate_child_owner(raw_w, session_zid, kind="words", index=idx)
    w = dict(raw_w)
    s_idx = parse_strict_coord_int(
        w.get("sentence_index"), minimum=0, label="sentence_index", session_zid=session_zid
    )
    t_ord = (
        _check_sparse_word_token_order(w, index=idx, session_zid=session_zid)
        if (has_existing_session or has_tok)
        else idx
    )
    w["session_zid"] = session_zid
    w["sentence_index"] = s_idx
    w["token_order"] = t_ord
    validate_word_id_anchor(
        w, existing_words_by_id, session_zid=session_zid, index=idx, has_existing_session=has_existing_session
    )
    validate_word_study_fields(w, session_zid=session_zid)
    if require_full_text:
        validate_word_required_text(w, field_name="quotation", session_zid=session_zid, index=idx)
        validate_word_required_text(w, field_name="lemma", session_zid=session_zid, index=idx)
        if "extra_fields" in w:
            _validate_word_extra_fields_value(w.get("extra_fields"), f"word[{idx}]")
    return w


def _validate_normalized_word_coords(
    normalized: Sequence[Mapping[str, Any]],
    *,
    require_full_text: bool,
    session_zid: str,
) -> None:
    if require_full_text:
        validate_unique_occurrence_coords(
            [(w["sentence_index"], w["token_order"], w.get("lemma"), w.get("quotation")) for w in normalized],
            session_zid,
        )
        return
    _validate_sparse_unique_coords(normalized, session_zid)


def _normalize_word_coords_for_plan(
    words: Sequence[Mapping[str, Any]],
    *,
    session_zid: str,
    has_existing_session: bool,
    require_full_text: bool,
    existing_words_by_id: Mapping[int, Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    has_tok = [_has_explicit_token_order(w) for w in words]
    if not has_existing_session and any(has_tok) and not all(has_tok):
        raise BundleContractError(
            "INVALID_STATE",
            f"Mixed explicit and missing token_order values for new session '{session_zid}'.",
        )
    normalized = [
        _normalize_single_word_for_plan(
            raw_w,
            idx=idx,
            has_tok=has_tok[idx],
            session_zid=session_zid,
            has_existing_session=has_existing_session,
            require_full_text=require_full_text,
            existing_words_by_id=existing_words_by_id,
        )
        for idx, raw_w in enumerate(words)
    ]
    _validate_normalized_word_coords(normalized, require_full_text=require_full_text, session_zid=session_zid)
    return normalized


def _find_sparse_changed_sent_indices(
    reconciled_sentences: Sequence[Mapping[str, Any]],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
) -> Set[int]:
    changed: Set[int] = set()
    for sent in reconciled_sentences:
        s_idx = int(sent["sentence_index"])
        if s_idx not in existing_by_idx:
            continue
        old_norm = normalize_sentence_text(str(existing_by_idx[s_idx].get("sentence_source") or ""))
        new_norm = normalize_sentence_text(str(sent.get("sentence_source") or ""))
        if old_norm != new_norm:
            changed.add(s_idx)
    return changed


def _validate_one_changed_sentence_words(
    s_idx: int,
    incoming_words: Sequence[Mapping[str, Any]],
    *,
    has_words: bool,
    session_zid: str,
) -> None:
    if not has_words:
        raise BundleContractError(
            "INVALID_STATE",
            f"Sparse source change for sentence_index {s_idx} in session '{session_zid}' "
            "requires authoritative replacement words.",
        )
    sent_words = [w for w in incoming_words if int(w["sentence_index"]) == s_idx]
    if not sent_words and len(incoming_words) > 0:
        raise BundleContractError(
            "INVALID_STATE",
            f"Sparse source change for sentence_index {s_idx} in session '{session_zid}' "
            "omits replacement words for that sentence.",
        )
    for idx, w in enumerate(sent_words):
        validate_word_required_text(w, field_name="quotation", session_zid=session_zid, index=idx)
        validate_word_required_text(w, field_name="lemma", session_zid=session_zid, index=idx)


def _validate_sparse_changed_sentence_words(
    changed_indices: AbstractSet[int],
    existing_words: Sequence[Mapping[str, Any]],
    incoming_words: Sequence[Mapping[str, Any]],
    *,
    has_words: bool,
    session_zid: str,
) -> Tuple[int, ...]:
    existing_word_sents = {int(w["sentence_index"]) for w in existing_words}
    clears = [s_idx for s_idx in sorted(changed_indices) if s_idx in existing_word_sents]
    for s_idx in clears:
        _validate_one_changed_sentence_words(
            s_idx, incoming_words, has_words=has_words, session_zid=session_zid
        )
    return tuple(clears)


def _partition_words_by_sentence(
    words: Sequence[Mapping[str, Any]],
    excluded_sents: AbstractSet[int],
) -> Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]]]:
    kept: List[Mapping[str, Any]] = []
    cleared: List[Mapping[str, Any]] = []
    for w in words:
        (cleared if int(w["sentence_index"]) in excluded_sents else kept).append(w)
    return kept, cleared


def _validate_word_entries_unique(
    words: Sequence[Mapping[str, Any]],
    session_zid: str,
) -> None:
    validate_unique_occurrence_coords(
        [(int(w["sentence_index"]), int(w["token_order"]), w.get("lemma"), w.get("quotation")) for w in words],
        session_zid,
    )


def _split_sparse_words_for_clears(
    existing_words: Sequence[Mapping[str, Any]],
    incoming_words: Sequence[Mapping[str, Any]],
    changed_clears: AbstractSet[int],
    *,
    session_zid: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    kept_existing, _ = _partition_words_by_sentence(existing_words, changed_clears)
    normal_incoming, cleared_incoming = _partition_words_by_sentence(incoming_words, changed_clears)
    fresh_incoming = [
        _build_new_sparse_word(w, session_zid=session_zid, index=i)
        for i, w in enumerate(cleared_incoming)
    ]
    _validate_word_entries_unique(fresh_incoming, session_zid)
    updates, inserts = plan_sparse_word_merges(kept_existing, normal_incoming, session_zid=session_zid)
    updated_ids = {u["id"] for u in updates}
    untouched = [dict(w) for w in kept_existing if w["id"] not in updated_ids]
    return updates, inserts + fresh_incoming, untouched + updates + inserts + fresh_incoming


def _pick_session_str(
    session: Mapping[str, Any],
    existing: Mapping[str, Any],
    key: str,
    *,
    keep_ex: bool,
    default: str = "",
) -> str:
    val = session.get(key) if (key in session or not keep_ex) else existing.get(key, default)
    return str(val or default)


def _pick_session_synth_pid(
    session: Mapping[str, Any],
    existing: Mapping[str, Any],
    *,
    keep_ex: bool,
) -> Any:
    if "synthesized_project_id" in session:
        return session.get("synthesized_project_id")
    return existing.get("synthesized_project_id") if keep_ex else None


def _pick_created_at(
    session: Mapping[str, Any],
    existing: Mapping[str, Any],
    *,
    keep_ex: bool,
    now_iso: str,
) -> str:
    if session.get("created_at"):
        return str(session["created_at"])
    return str(existing.get("created_at") or now_iso) if keep_ex else now_iso


def _merge_session_record_fields(
    session: Mapping[str, Any],
    existing_sess: Optional[Mapping[str, Any]],
    *,
    session_zid: str,
    is_sparse: bool,
    source_raw_text: str,
    now_iso: str,
) -> Dict[str, Any]:
    ex = existing_sess or {}
    keep_ex = is_sparse and existing_sess is not None
    return {
        "zid": session_zid,
        "slug": _pick_session_str(session, ex, "slug", keep_ex=keep_ex),
        "source_language": _pick_session_str(session, ex, "source_language", keep_ex=keep_ex),
        "target_language": _pick_session_str(session, ex, "target_language", keep_ex=keep_ex),
        "text_mode": _pick_session_str(session, ex, "text_mode", keep_ex=keep_ex, default="single"),
        "source_raw_text": source_raw_text,
        "synthesized_project_id": _pick_session_synth_pid(session, ex, keep_ex=keep_ex),
        "created_at": _pick_created_at(session, ex, keep_ex=keep_ex, now_iso=now_iso),
        "updated_at": session.get("updated_at") or now_iso,
    }


def _resolve_tabular_plan_sentences(
    *,
    intent: SaveIntent,
    session_zid: str,
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    existing_words: Sequence[Mapping[str, Any]],
    tabular_sentence_groups: Mapping[int, Sequence[SentenceObservation]],
    existing_raw_text: str,
    default_text_provenance: Optional[str],
    fallback_source_text: str,
) -> List[Dict[str, Any]]:
    all_tab = reconcile_tabular_sentences(
        tabular_sentence_groups,
        session_zid=session_zid,
        existing_by_idx=existing_by_idx,
        existing_word_sent_indices={int(w["sentence_index"]) for w in existing_words},
        save_mode=intent.mode,
        explicit_mode=intent.explicit_mode,
        fallback_source_text=fallback_source_text,
        session_source_raw_text=existing_raw_text,
        default_text_provenance=default_text_provenance,
    )
    if intent.mode == SAVE_MODE_SPARSE:
        return [s for s in all_tab if s["sentence_index"] in tabular_sentence_groups]
    return all_tab


def _resolve_plan_sentences(
    *,
    intent: SaveIntent,
    session_zid: str,
    sentences: Optional[Sequence[Mapping[str, Any]]],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    existing_words: Sequence[Mapping[str, Any]],
    tabular_sentence_groups: Optional[Mapping[int, Sequence[SentenceObservation]]],
    existing_raw_text: str,
    default_text_provenance: Optional[str],
    fallback_source_text: str,
) -> List[Dict[str, Any]]:
    if intent.input_kind == "hybrid":
        return reconcile_hybrid_sentences(
            sentences or (),
            tabular_sentence_groups or {},
            session_zid=session_zid,
            existing_by_idx=existing_by_idx,
            default_text_provenance=default_text_provenance,
            save_mode=intent.mode,
            tabular_authority=intent.tabular_authority,
            session_source_raw_text=existing_raw_text,
        )
    if intent.input_kind == "tabular":
        return _resolve_tabular_plan_sentences(
            intent=intent,
            session_zid=session_zid,
            existing_by_idx=existing_by_idx,
            existing_words=existing_words,
            tabular_sentence_groups=tabular_sentence_groups or {},
            existing_raw_text=existing_raw_text,
            default_text_provenance=default_text_provenance,
            fallback_source_text=fallback_source_text,
        )
    if not sentences:
        return []
    is_sparse = intent.mode == SAVE_MODE_SPARSE
    return reconcile_direct_sentences(
        sentences,
        session_zid=session_zid,
        existing_by_idx=existing_by_idx,
        default_text_provenance=default_text_provenance,
        scrub_stored_failures=False,
        require_source=(not is_sparse),
        allow_sparse_inherit=is_sparse,
    )


def _plan_empty_projection_result(session_zid: str, intent: SaveIntent) -> PersistencePlan:
    return PersistencePlan(
        session_zid=session_zid,
        intent=intent,
        is_projection=True,
        session_record={},
        clear_all_sentences=False,
        clear_all_words=False,
        changed_sentence_word_clears=(),
        sentences_to_upsert=(),
        words_to_update=(),
        words_to_insert=(),
        overview_coords_to_delete=(),
        clear_all_overview=False,
    )


def _compute_replace_clear_flags(
    intent: SaveIntent,
    *,
    is_explicit_empty_clear: bool,
    sentences_supplied_empty: bool,
    words_supplied_empty: bool,
    reconciled_sentences: Sequence[Mapping[str, Any]],
    words_count: int,
) -> Tuple[bool, bool, bool]:
    if is_explicit_empty_clear:
        return True, True, True
    clear_words = (intent.replace_words and (words_count > 0 or words_supplied_empty)) or bool(reconciled_sentences)
    clear_sents = bool(reconciled_sentences) or (sentences_supplied_empty and words_supplied_empty)
    clear_ov = False
    return clear_sents, clear_words, clear_ov


def _effective_sentence_map_for_plan(
    *,
    is_sparse: bool,
    is_explicit_empty_clear: bool,
    reconciled_sentences: Sequence[Mapping[str, Any]],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
) -> Dict[int, Mapping[str, Any]]:
    if is_explicit_empty_clear:
        return {}
    if is_sparse:
        merged = dict(existing_by_idx)
        for sent in reconciled_sentences:
            merged[int(sent["sentence_index"])] = sent
        return merged
    if reconciled_sentences:
        return {int(sent["sentence_index"]): sent for sent in reconciled_sentences}
    return dict(existing_by_idx)


def _effective_raw_supplied(session: Mapping[str, Any]) -> Optional[str]:
    val = session.get("source_raw_text")
    return None if val is None else str(val)


def _should_treat_sents_present(
    sentences: Optional[Sequence[Mapping[str, Any]]],
    words: Optional[Sequence[Mapping[str, Any]]],
    *,
    has_existing: bool,
    has_tabular: bool,
) -> bool:
    if sentences is None:
        return False
    if sentences or words is None or not words:
        return True
    return (not has_existing) or has_tabular


def _uses_tabular_words(
    intent: SaveIntent,
    words: Optional[Sequence[Mapping[str, Any]]],
) -> bool:
    return intent.input_kind == "tabular" or (intent.input_kind == "hybrid" and words is None)


def _select_incoming_raw_words(
    intent: SaveIntent,
    words: Optional[Sequence[Mapping[str, Any]]],
    tabular_word_rows: Optional[Sequence[Mapping[str, Any]]],
    *,
    has_tabular: bool = False,
    session_zid: str = "",
) -> Sequence[Mapping[str, Any]]:
    if has_tabular and words is None and tabular_word_rows is None:
        raise BundleContractError(
            "INVALID_STATE",
            f"Tabular or hybrid save for session '{session_zid}' requires explicit tabular_word_rows.",
        )
    chosen = tabular_word_rows if _uses_tabular_words(intent, words) else words
    return () if chosen is None else chosen


def _check_unmarked_replace_if_needed(
    *,
    has_existing: bool,
    intent: SaveIntent,
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    effective_sent_map: Mapping[int, Mapping[str, Any]],
    existing_words: Sequence[Mapping[str, Any]],
    final_words: Sequence[Mapping[str, Any]],
    session_zid: str,
) -> None:
    if has_existing and intent.mode == SAVE_MODE_REPLACE and not intent.explicit_mode:
        validate_unmarked_compatibility_write(
            existing_sentences_by_idx=existing_sentences_by_idx,
            final_sentences_by_idx=effective_sent_map,
            existing_words=existing_words,
            final_words=final_words,
            session_zid=session_zid,
        )


def _sparse_old_members_for_coord(
    coord: Tuple[int, int],
    existing_overview_membership: Mapping[Tuple[int, int], Optional[AbstractSet[str]]],
    old_by_coord: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
) -> Set[str]:
    val = existing_overview_membership.get(coord)
    if val is None:
        return {_norm_identity_text(w.get("lemma")) for w in old_by_coord.get(coord, ())}
    return {_norm_identity_text(m) for m in val}


def _apply_sparse_update_to_members(
    old_word: Mapping[str, Any],
    upd_word: Mapping[str, Any],
    members_by_coord: Dict[Tuple[int, int], Set[str]],
    touched_coords: Set[Tuple[int, int]],
) -> None:
    old_coord = (int(old_word["sentence_index"]), int(old_word["token_order"]))
    new_coord = (int(upd_word["sentence_index"]), int(upd_word["token_order"]))
    old_lem = _norm_identity_text(old_word.get("lemma"))
    new_lem = _norm_identity_text(upd_word.get("lemma"))
    if old_coord == new_coord and old_lem == new_lem:
        return
    src_set = members_by_coord.get(old_coord)
    if src_set is None:
        return
    touched_coords.add(old_coord)
    if old_lem in src_set:
        src_set.discard(old_lem)
        members_by_coord.setdefault(new_coord, set()).add(new_lem)
        touched_coords.add(new_coord)


def _collect_sparse_surviving_members(
    existing_overview_coords: AbstractSet[Tuple[int, int]],
    existing_overview_membership: Mapping[Tuple[int, int], Optional[AbstractSet[str]]],
    old_by_coord: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
    new_by_coord: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
    cleared_sents: AbstractSet[int],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    final_sentences_by_idx: Mapping[int, Mapping[str, Any]],
) -> Tuple[List[Tuple[int, int]], Dict[Tuple[int, int], Set[str]]]:
    to_delete: List[Tuple[int, int]] = []
    members_by_coord: Dict[Tuple[int, int], Set[str]] = {}
    for coord in sorted(existing_overview_coords):
        old_src = _sent_source_at(existing_sentences_by_idx, coord[0])
        new_src = _sent_source_at(final_sentences_by_idx, coord[0])
        if coord[0] in cleared_sents or old_src != new_src or not new_by_coord.get(coord):
            to_delete.append(coord)
            continue
        members_by_coord[coord] = _sparse_old_members_for_coord(coord, existing_overview_membership, old_by_coord)
    return to_delete, members_by_coord


def _collect_sparse_touched_reconciliations(
    members_by_coord: Dict[Tuple[int, int], Set[str]],
    new_by_coord: Mapping[Tuple[int, int], Sequence[Mapping[str, Any]]],
    existing_words: Sequence[Mapping[str, Any]],
    words_to_update: Sequence[Mapping[str, Any]],
    words_to_insert: Sequence[Mapping[str, Any]],
) -> Tuple[Tuple[int, int, Tuple[str, ...]], ...]:
    touched: Set[Tuple[int, int]] = {
        (int(w["sentence_index"]), int(w["token_order"])) for w in words_to_insert
    } & set(members_by_coord)
    old_by_id = _index_words_by_id(existing_words)
    for upd in words_to_update:
        old_w = old_by_id.get(int(upd["id"])) if upd.get("id") is not None else None
        if old_w is not None:
            _apply_sparse_update_to_members(old_w, upd, members_by_coord, touched)
    reconcile: List[Tuple[int, int, Tuple[str, ...]]] = []
    for coord in sorted(touched):
        live_lemmas = {_norm_identity_text(w.get("lemma")) for w in new_by_coord.get(coord, ())}
        kept = tuple(sorted(members_by_coord.get(coord, set()) & live_lemmas))
        reconcile.append((coord[0], coord[1], kept))
    return tuple(reconcile)


def _plan_sparse_overview_updates(
    existing_overview_coords: AbstractSet[Tuple[int, int]],
    *,
    existing_overview_membership: Optional[Mapping[Tuple[int, int], Optional[AbstractSet[str]]]],
    existing_words: Sequence[Mapping[str, Any]],
    final_words: Sequence[Mapping[str, Any]],
    words_to_update: Sequence[Mapping[str, Any]],
    words_to_insert: Sequence[Mapping[str, Any]],
    changed_clears: Sequence[int],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    final_sentences_by_idx: Mapping[int, Mapping[str, Any]],
) -> Tuple[Tuple[Tuple[int, int], ...], Tuple[Tuple[int, int, Tuple[str, ...]], ...]]:
    if not existing_overview_coords:
        return (), ()
    if existing_overview_membership is None:
        ov_del = plan_overview_selection_deletions(
            existing_overview_coords,
            existing_words=existing_words,
            final_words=final_words,
            existing_sentences_by_idx=existing_sentences_by_idx,
            final_sentences_by_idx=final_sentences_by_idx,
        )
        return ov_del, ()
    old_by_coord = _group_words_by_coord(existing_words)
    new_by_coord = _group_words_by_coord(final_words)
    to_delete, members_by_coord = _collect_sparse_surviving_members(
        existing_overview_coords, existing_overview_membership, old_by_coord, new_by_coord,
        set(changed_clears), existing_sentences_by_idx, final_sentences_by_idx,
    )
    reconcile = _collect_sparse_touched_reconciliations(
        members_by_coord, new_by_coord, existing_words, words_to_update, words_to_insert
    )
    return tuple(to_delete), reconcile


def _compute_plan_flags_and_ov(
    *,
    intent: SaveIntent,
    is_empty_clear: bool,
    sentences: Optional[Sequence[Mapping[str, Any]]],
    words: Optional[Sequence[Mapping[str, Any]]],
    reconciled_sents: Sequence[Mapping[str, Any]],
    norm_words: Sequence[Mapping[str, Any]],
    existing_overview_coords: AbstractSet[Tuple[int, int]],
    existing_overview_membership: Optional[Mapping[Tuple[int, int], Optional[AbstractSet[str]]]],
    existing_words: Sequence[Mapping[str, Any]],
    final_words: Sequence[Mapping[str, Any]],
    words_to_update: Sequence[Mapping[str, Any]],
    words_to_insert: Sequence[Mapping[str, Any]],
    changed_clears: Sequence[int],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    effective_sent_map: Mapping[int, Mapping[str, Any]],
) -> Tuple[bool, bool, bool, Tuple[Tuple[int, int], ...], Tuple[Tuple[int, int, Tuple[str, ...]], ...]]:
    if intent.mode == SAVE_MODE_SPARSE:
        ov_del, ov_rec = _plan_sparse_overview_updates(
            existing_overview_coords,
            existing_overview_membership=existing_overview_membership,
            existing_words=existing_words,
            final_words=final_words,
            words_to_update=words_to_update,
            words_to_insert=words_to_insert,
            changed_clears=changed_clears,
            existing_sentences_by_idx=existing_sentences_by_idx,
            final_sentences_by_idx=effective_sent_map,
        )
        return False, False, False, ov_del, ov_rec
    clear_s, clear_w, clear_ov = _compute_replace_clear_flags(
        intent,
        is_explicit_empty_clear=is_empty_clear,
        sentences_supplied_empty=(sentences is not None and len(sentences) == 0),
        words_supplied_empty=(words is not None and len(words) == 0),
        reconciled_sentences=reconciled_sents,
        words_count=len(norm_words),
    )
    ov_del = () if is_empty_clear else plan_overview_selection_deletions(
        existing_overview_coords,
        existing_words=existing_words,
        final_words=final_words,
        existing_sentences_by_idx=existing_sentences_by_idx,
        final_sentences_by_idx=effective_sent_map,
    )
    return clear_s, clear_w, clear_ov, ov_del, ()


def _resolve_plan_text_mode(
    session: Mapping[str, Any],
    existing_session: Optional[Mapping[str, Any]],
    *,
    is_sparse: bool,
    has_existing: bool,
) -> str:
    if "text_mode" in session or not (is_sparse and has_existing):
        return str(session.get("text_mode") or "single")
    return str((existing_session or {}).get("text_mode") or "single")


def _should_treat_as_explicit_empty_clear(
    intent: SaveIntent,
    sentences: Optional[Sequence[Mapping[str, Any]]],
    words: Optional[Sequence[Mapping[str, Any]]],
) -> bool:
    return (
        intent.mode == SAVE_MODE_REPLACE
        and intent.explicit_mode
        and sentences is not None
        and words is not None
        and len(sentences) == 0
        and len(words) == 0
    )


def _finalize_plan_words(
    *,
    intent: SaveIntent,
    session_zid: str,
    existing_words: Sequence[Mapping[str, Any]],
    norm_words: List[Dict[str, Any]],
    reconciled_sentences: Sequence[Mapping[str, Any]],
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    has_words_input: bool,
) -> Tuple[Tuple[int, ...], List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    if intent.mode == SAVE_MODE_SPARSE:
        changed = _find_sparse_changed_sent_indices(reconciled_sentences, existing_by_idx)
        clears = _validate_sparse_changed_sentence_words(
            changed, existing_words, norm_words, has_words=has_words_input, session_zid=session_zid
        )
        updates, inserts, final_words = _split_sparse_words_for_clears(
            existing_words, norm_words, set(clears), session_zid=session_zid
        )
        return clears, updates, inserts, final_words
    final_words = norm_words if (intent.replace_words and (norm_words or has_words_input)) else list(existing_words)
    return (), [], norm_words, final_words


def _resolve_non_empty_clear_sentences(
    is_empty_clear: bool,
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    if is_empty_clear:
        return []
    return _resolve_plan_sentences(**kwargs)


def _is_partial_empty_sentence_clear(
    intent: SaveIntent,
    sentences: Optional[Sequence[Mapping[str, Any]]],
    words: Optional[Sequence[Mapping[str, Any]]],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
) -> bool:
    return (
        intent.explicit_mode
        and sentences is not None
        and len(sentences) == 0
        and words is None
        and bool(existing_sentences_by_idx)
    )


def _validate_replace_sentence_word_alignment(
    *,
    intent: SaveIntent,
    sentences: Optional[Sequence[Mapping[str, Any]]],
    words: Optional[Sequence[Mapping[str, Any]]],
    reconciled_sents: Sequence[Mapping[str, Any]],
    has_words_input: bool,
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    existing_words: Sequence[Mapping[str, Any]],
    session_zid: str,
) -> None:
    if intent.mode != SAVE_MODE_REPLACE:
        return
    if _is_partial_empty_sentence_clear(intent, sentences, words, existing_sentences_by_idx):
        raise BundleContractError(
            "INVALID_STATE",
            f"Explicit empty clear for session '{session_zid}' requires both sentences=[] and words=[].",
        )
    if reconciled_sents and not has_words_input and existing_words:
        raise BundleContractError(
            "INVALID_STATE",
            f"Replacing sentences in session '{session_zid}' without replacement words "
            "would cascade-delete existing words.",
        )


def _assemble_non_projection_plan(
    *,
    session_zid: str,
    intent: SaveIntent,
    session: Mapping[str, Any],
    sentences: Optional[Sequence[Mapping[str, Any]]],
    words: Optional[Sequence[Mapping[str, Any]]],
    treat_sents_present: bool,
    norm_words: List[Dict[str, Any]],
    has_words_input: bool,
    existing_session: Optional[Mapping[str, Any]],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    existing_words: Sequence[Mapping[str, Any]],
    existing_overview_coords: AbstractSet[Tuple[int, int]],
    existing_overview_membership: Optional[Mapping[Tuple[int, int], Optional[AbstractSet[str]]]] = None,
    tabular_sentence_groups: Optional[Mapping[int, Sequence[SentenceObservation]]],
    default_text_provenance: Optional[str],
    allow_companion_source_text: bool,
    insert_only: bool,
    now_iso: str,
) -> PersistencePlan:
    is_sparse = intent.mode == SAVE_MODE_SPARSE
    has_existing = existing_session is not None
    is_empty_clear = _should_treat_as_explicit_empty_clear(intent, sentences, words)
    existing_raw = str((existing_session or {}).get("source_raw_text") or "")
    reconciled_sents = _resolve_non_empty_clear_sentences(
        is_empty_clear,
        intent=intent,
        session_zid=session_zid,
        sentences=sentences if treat_sents_present else None,
        existing_by_idx=existing_sentences_by_idx,
        existing_words=existing_words,
        tabular_sentence_groups=tabular_sentence_groups,
        existing_raw_text=existing_raw,
        default_text_provenance=default_text_provenance,
        fallback_source_text=str(session.get("source_raw_text") or existing_raw),
    )
    _validate_replace_sentence_word_alignment(
        intent=intent,
        sentences=sentences,
        words=words,
        reconciled_sents=reconciled_sents,
        has_words_input=has_words_input,
        existing_sentences_by_idx=existing_sentences_by_idx,
        existing_words=existing_words,
        session_zid=session_zid,
    )
    eff_sent_map = _effective_sentence_map_for_plan(
        is_sparse=is_sparse,
        is_explicit_empty_clear=is_empty_clear,
        reconciled_sentences=reconciled_sents,
        existing_by_idx=existing_sentences_by_idx,
    )
    validate_word_sentence_references([w["sentence_index"] for w in norm_words], set(eff_sent_map), session_zid)
    changed_clears, w_updates, w_inserts, final_words = _finalize_plan_words(
        intent=intent,
        session_zid=session_zid,
        existing_words=existing_words,
        norm_words=norm_words,
        reconciled_sentences=reconciled_sents,
        existing_by_idx=existing_sentences_by_idx,
        has_words_input=has_words_input,
    )
    _check_unmarked_replace_if_needed(
        has_existing=has_existing,
        intent=intent,
        existing_sentences_by_idx=existing_sentences_by_idx,
        effective_sent_map=eff_sent_map,
        existing_words=existing_words,
        final_words=final_words,
        session_zid=session_zid,
    )
    eff_mode = _resolve_plan_text_mode(session, existing_session, is_sparse=is_sparse, has_existing=has_existing)
    raw_text = resolve_session_source_raw_text(
        _effective_raw_supplied(session),
        existing_raw_text=existing_raw,
        final_sentences=list(eff_sent_map.values()),
        existing_sentences_by_idx=existing_sentences_by_idx,
        text_mode=eff_mode,
        has_existing_session=has_existing,
        session_zid=session_zid,
        allow_companion_source_text=(allow_companion_source_text and insert_only),
    )
    session_record = _merge_session_record_fields(
        session, existing_session, session_zid=session_zid,
        is_sparse=is_sparse, source_raw_text=raw_text, now_iso=now_iso,
    )
    clear_s, clear_w, clear_ov, ov_del, ov_rec = _compute_plan_flags_and_ov(
        intent=intent,
        is_empty_clear=is_empty_clear,
        sentences=sentences,
        words=words,
        reconciled_sents=reconciled_sents,
        norm_words=norm_words,
        existing_overview_coords=existing_overview_coords,
        existing_overview_membership=existing_overview_membership,
        existing_words=existing_words,
        final_words=final_words,
        words_to_update=w_updates,
        words_to_insert=w_inserts,
        changed_clears=changed_clears,
        existing_sentences_by_idx=existing_sentences_by_idx,
        effective_sent_map=eff_sent_map,
    )
    return PersistencePlan(
        session_zid=session_zid,
        intent=intent,
        is_projection=False,
        session_record=session_record,
        clear_all_sentences=clear_s,
        clear_all_words=clear_w,
        changed_sentence_word_clears=changed_clears,
        sentences_to_upsert=tuple(reconciled_sents),
        words_to_update=tuple(w_updates),
        words_to_insert=tuple(w_inserts),
        overview_coords_to_delete=ov_del,
        clear_all_overview=clear_ov,
        overview_slots_to_reconcile=ov_rec,
    )


def plan_session_bundle_persistence(
    *,
    session: Mapping[str, Any],
    sentences: Optional[Sequence[Mapping[str, Any]]],
    words: Optional[Sequence[Mapping[str, Any]]],
    save_mode: Optional[str],
    insert_only: bool,
    existing_session: Optional[Mapping[str, Any]],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    existing_words: Sequence[Mapping[str, Any]],
    existing_overview_coords: AbstractSet[Tuple[int, int]],
    now_iso: str,
    existing_overview_membership: Optional[Mapping[Tuple[int, int], Optional[AbstractSet[str]]]] = None,
    tabular_sentence_groups: Optional[Mapping[int, Sequence[SentenceObservation]]] = None,
    tabular_word_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    has_tabular: bool = False,
    default_text_provenance: Optional[str] = None,
    allow_companion_source_text: bool = False,
) -> PersistencePlan:
    """Compute one validated persistence plan against the locked database baseline."""
    if not isinstance(session, Mapping):
        raise BundleContractError("INVALID_STATE", "Session bundle metadata must be a dictionary.")
    session_zid = validate_parent_session_zid(session.get("zid"))
    has_existing = existing_session is not None
    treat_sents = _should_treat_sents_present(
        sentences, words, has_existing=has_existing, has_tabular=has_tabular
    )
    intent = resolve_save_intent(
        save_mode,
        has_sentences=treat_sents,
        has_words=(words is not None),
        has_headers=has_tabular,
        has_data_rows=has_tabular,
        insert_only=insert_only,
        has_existing_session=has_existing,
        has_existing_words=bool(existing_words),
    )
    raw_words = _select_incoming_raw_words(
        intent, words, tabular_word_rows, has_tabular=has_tabular, session_zid=session_zid
    )
    norm_words = _normalize_word_coords_for_plan(
        raw_words,
        session_zid=session_zid,
        has_existing_session=has_existing,
        require_full_text=(intent.mode == SAVE_MODE_REPLACE),
        existing_words_by_id=_index_words_by_id(existing_words),
    )
    if intent.mode == SAVE_MODE_PROJECTION:
        validate_word_sentence_references(
            [w["sentence_index"] for w in norm_words], set(existing_sentences_by_idx), session_zid
        )
        return _plan_empty_projection_result(session_zid, intent)
    return _assemble_non_projection_plan(
        session_zid=session_zid,
        intent=intent,
        session=session,
        sentences=sentences,
        words=words,
        treat_sents_present=treat_sents,
        norm_words=norm_words,
        has_words_input=((words is not None) or (tabular_word_rows is not None)),
        existing_session=existing_session,
        existing_sentences_by_idx=existing_sentences_by_idx,
        existing_words=existing_words,
        existing_overview_coords=existing_overview_coords,
        existing_overview_membership=existing_overview_membership,
        tabular_sentence_groups=tabular_sentence_groups,
        default_text_provenance=default_text_provenance,
        allow_companion_source_text=allow_companion_source_text,
        insert_only=insert_only,
        now_iso=now_iso,
    )


def _check_contraction_blank_lemma(
    orig_cands: Sequence[Dict[str, Any]],
    inc: Mapping[str, Any],
    s_idx: int,
    t_ord: int,
) -> None:
    if len(orig_cands) > 1 and not _norm_identity_text(inc.get("lemma")):
        raise BundleContractError(
            "INVALID_STATE",
            f"Ambiguous omitted lemma for shared contraction coordinate ({s_idx}, {t_ord}).",
        )


def _resolve_sparse_match(
    inc: Mapping[str, Any],
    *,
    existing_by_id: Mapping[Any, Dict[str, Any]],
    by_coord: Mapping[Tuple[int, int], Sequence[Dict[str, Any]]],
    consumed_ids: Set[Any],
    session_zid: str,
    idx: int,
) -> Dict[str, Any]:
    anchor_id = _extract_incoming_word_id(inc, session_zid, idx)
    if anchor_id is not None:
        if anchor_id in consumed_ids:
            raise BundleContractError(
                "INVALID_STATE",
                f"Duplicate sparse update targeting word id {anchor_id} in session '{session_zid}'.",
            )
        return existing_by_id.get(anchor_id, {})
    s_idx, t_ord = int(inc["sentence_index"]), int(inc["token_order"])
    orig_cands = by_coord.get((s_idx, t_ord), ())
    _check_contraction_blank_lemma(orig_cands, inc, s_idx, t_ord)
    avail = [c for c in orig_cands if c["id"] not in consumed_ids]
    return match_existing_word({(s_idx, t_ord): avail}, s_idx, t_ord, inc.get("lemma"), strict_contraction=True)


def plan_sparse_word_merges(
    existing_words: Sequence[Mapping[str, Any]],
    incoming_words: Sequence[Mapping[str, Any]],
    *,
    session_zid: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Plan sparse word updates and inserts while preserving untouched occurrences and validating uniqueness."""
    by_coord: Dict[Tuple[int, int], List[Dict[str, Any]]] = {}
    untouched_by_id: Dict[Any, Dict[str, Any]] = {}
    for w in existing_words:
        w_dict = dict(w)
        by_coord.setdefault((int(w_dict["sentence_index"]), int(w_dict["token_order"])), []).append(w_dict)
        untouched_by_id[w_dict["id"]] = w_dict

    existing_by_id = dict(untouched_by_id)
    consumed_ids: Set[Any] = set()
    updates: List[Dict[str, Any]] = []
    inserts: List[Dict[str, Any]] = []
    for idx, inc in enumerate(incoming_words):
        matched = _resolve_sparse_match(
            inc,
            existing_by_id=existing_by_id,
            by_coord=by_coord,
            consumed_ids=consumed_ids,
            session_zid=session_zid,
            idx=idx,
        )
        if matched:
            consumed_ids.add(matched["id"])
            updates.append(_merge_single_sparse_word(matched, inc))
            untouched_by_id.pop(matched["id"], None)
        else:
            inserts.append(_build_new_sparse_word(inc, session_zid=session_zid, index=idx))

    combined = list(untouched_by_id.values()) + updates + inserts
    _validate_word_entries_unique(combined, session_zid)
    return updates, inserts


_MAX_SELECTOR_INT = 2_147_483_647


def _parse_selector_digit_string(raw: str, *, field_name: str) -> int:
    clean = raw.strip()
    if not clean or not clean.isascii() or not clean.isdigit() or len(clean) > 12:
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a valid integer.")
    return int(clean)


def parse_strict_selector_int(raw: Any, *, field_name: str, minimum: int = 0) -> int:
    """Parse a strict non-boolean integer selector bounded to safe SQLite coordinates."""
    if isinstance(raw, bool):
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be an integer, not boolean.")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str):
        val = _parse_selector_digit_string(raw, field_name=field_name)
    else:
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be an integer.")
    if val < minimum or val > _MAX_SELECTOR_INT:
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' is out of allowed range.")
    return val


def parse_optional_selector_int(raw: Any, *, field_name: str, minimum: int = 0) -> Optional[int]:
    """Parse an optional strict integer selector, preserving None when omitted."""
    if raw is None:
        return None
    return parse_strict_selector_int(raw, field_name=field_name, minimum=minimum)


def parse_word_id_aliases(delta: Mapping[str, Any]) -> Optional[int]:
    """Validate both word_id and id aliases and reject mismatches or invalid types."""
    wid = parse_optional_selector_int(delta.get("word_id"), field_name="word_id", minimum=1)
    aid = parse_optional_selector_int(delta.get("id"), field_name="id", minimum=1)
    if wid is not None and aid is not None and wid != aid:
        raise BundleContractError("INVALID_PAYLOAD", f"Conflicting word_id ({wid}) and id ({aid}) selectors.")
    return wid if wid is not None else aid


def _parse_nonblank_fingerprint_str(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise BundleContractError(
            "INVALID_PAYLOAD",
            f"Field '{field_name}' must be a non-empty string.",
        )
    return raw


def _optional_nonblank_tag_fp(body: Mapping[str, Any], field_name: str) -> Optional[str]:
    if field_name not in body:
        return None
    return _parse_nonblank_fingerprint_str(body[field_name], field_name)


def _check_tag_fp_agreement(fp: Optional[str], exp: Optional[str]) -> str:
    if fp is not None and exp is not None and fp != exp:
        raise BundleContractError(
            "INVALID_PAYLOAD",
            "Conflicting 'fingerprint' and 'expected_fingerprint' values.",
        )
    return fp if fp is not None else str(exp)


def parse_required_tag_fingerprint(body: Mapping[str, Any]) -> str:
    """Validate required Tag fingerprint (with legacy expected_fingerprint alias) before save_session (F23/D16)."""
    fp = _optional_nonblank_tag_fp(body, "fingerprint")
    exp = _optional_nonblank_tag_fp(body, "expected_fingerprint")
    if fp is None and exp is None:
        raise BundleContractError("MISSING_FIELD", "Missing required payload field: 'fingerprint'")
    return _check_tag_fp_agreement(fp, exp)


def validate_tag_sentence_consistency(
    top_sentence_idx: Optional[int],
    occurrence_targets: Optional[Sequence[Mapping[str, Any]]],
) -> None:
    """Reject contradictory top-level sentence_idx vs occurrence_targets[*].sentence_idx (F23/D16)."""
    if top_sentence_idx is None or not occurrence_targets:
        return
    if any(target.get("sentence_idx") != top_sentence_idx for target in occurrence_targets):
        raise BundleContractError(
            "INVALID_PAYLOAD",
            "Contradictory top-level 'sentence_idx' and 'occurrence_targets.sentence_idx'.",
        )


def trim_boundary_whitespace(text: str) -> str:
    """Trim leading and trailing Unicode White_Space plus U+FEFF (D1)."""
    prev = None
    cur = text
    while cur != prev:
        prev = cur
        cur = cur.strip().strip("\ufeff")
    return cur


def parse_optional_target_lemma(raw: Any) -> Optional[str]:
    """Validate optional target_lemma selector strictly as a string and normalize."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise BundleContractError("INVALID_PAYLOAD", "Field 'target_lemma' must be a string.")
    clean = normalize_lemma_key(raw)
    return clean or None


def normalize_lemma_key(raw: Any) -> str:
    """Return canonical trimmed lowercase NFC lemma key (shared across D1 and D4)."""
    if raw is None:
        return ""
    return trim_boundary_whitespace(unicodedata.normalize("NFC", str(raw))).lower()


def parse_strict_supplied_target_lemma(raw: Any) -> Optional[str]:
    """Validate target_lemma at mutation boundaries: None -> None, blank or non-string -> INVALID_PAYLOAD."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise BundleContractError("INVALID_PAYLOAD", "Field 'target_lemma' must be a string.")
    clean = normalize_lemma_key(raw)
    if not clean:
        raise BundleContractError("INVALID_PAYLOAD", "Field 'target_lemma' cannot be blank when supplied.")
    return clean


def parse_strict_lemma_write_value(raw: Any, *, field_name: str = "value") -> str:
    """Validate proposed lemma string on write: non-empty after NFC + Unicode White_Space/U+FEFF trim."""
    if not isinstance(raw, str):
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a string.")
    trimmed = trim_boundary_whitespace(raw)
    if not trim_boundary_whitespace(unicodedata.normalize("NFC", raw)):
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' cannot be empty or whitespace-only.")
    return trimmed


_STRICT_SELECTION_TRUE_TOKENS = frozenset({"1", "true"})
_STRICT_SELECTION_FALSE_TOKENS = frozenset({"0", "false"})


def _parse_strict_selection_text(raw: str, field_name: str) -> bool:
    if raw == "":
        return False
    token = trim_boundary_whitespace(raw).lower()
    if token in _STRICT_SELECTION_TRUE_TOKENS:
        return True
    if token in _STRICT_SELECTION_FALSE_TOKENS:
        return False
    raise BundleContractError("INVALID_PAYLOAD", f"Selection field '{field_name}' has an unsupported value.")


def parse_strict_selection_write_value(raw: Any, *, field_name: str = "value") -> bool:
    """Validate explicit selection write against the closed D2 value domain."""
    if type(raw) is bool:
        return raw
    if type(raw) is int and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        return _parse_strict_selection_text(raw, field_name)
    raise BundleContractError("INVALID_PAYLOAD", f"Selection field '{field_name}' has an unsupported type.")


def parse_strict_text_write_value(raw: Any, *, field_name: str = "value") -> str:
    """Require an exact string value for ordinary text edits (allowing empty-string clears)."""
    if not isinstance(raw, str):
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a string.")
    return raw


_SAVE_FIELD_ALIAS_MAP: Dict[str, str] = {
    "quotation": "quotation",
    "wordsource": "lemma",
    "lemma": "lemma",
    "wordsourceinflectedform": "inflected_form",
    "inflectedform": "inflected_form",
    "worddestination": "word_destination",
    "worddestinationinflectedform": "word_destination_inflected",
    "worddestinationinflected": "word_destination_inflected",
    "wordsourcemorphologyai": "morphology",
    "morphology": "morphology",
    "wordsourceipa": "ipa",
    "ipa": "ipa",
    "deskselected": "selected",
    "selected": "selected",
    "leitnerbox": "leitner_box",
    "leitnerdue": "leitner_due",
    "deck": "deck",
    "classificationoxford": "classification_oxford",
    "classificationgoethe": "classification_goethe",
    "wordsourcepos": "pos",
    "pos": "pos",
    "wordsourcegender": "gender",
    "gender": "gender",
}

_DESK_ROLE_TO_SAVE_FIELD: Dict[str, str] = {
    "lemma": "lemma",
    "quotation": "quotation",
    "inflected": "inflected_form",
    "word_translation": "word_destination",
    "word_destination_inflected": "word_destination_inflected",
    "morphology": "morphology",
    "ipa": "ipa",
    "pos": "pos",
    "gender": "gender",
    "selected": "selected",
    "deck": "deck",
    "oxford": "classification_oxford",
    "goethe": "classification_goethe",
}


def _resolve_desk_column_role(norm_col: str, desk_columns: Optional[Mapping[str, str]]) -> Optional[str]:
    if not desk_columns:
        return None
    for field, role in desk_columns.items():
        if field and str(field).strip().lower().replace("_", "") == norm_col:
            mapped = _DESK_ROLE_TO_SAVE_FIELD.get(str(role or "").strip().lower())
            if mapped:
                return mapped
    return None


def resolve_save_semantic_field(col_name: str, desk_columns: Optional[Mapping[str, str]] = None) -> str:
    """Resolve an edit column name or configured alias to its canonical semantic field."""
    clean = str(col_name or "").strip().lower()
    norm = clean.replace("_", "")
    mapped = _resolve_desk_column_role(norm, desk_columns)
    if mapped:
        return mapped
    alias = _SAVE_FIELD_ALIAS_MAP.get(norm)
    if alias:
        return alias
    return f"extra:{clean}"


def validate_save_delta_value(
    raw_value: Any,
    *,
    field_name: str,
    is_selection: bool = False,
    is_lemma: bool = False,
) -> Any:
    """Shared pure Save write validator across SQLite and working TSV (D1, D2, D3, D8)."""
    if is_selection:
        return parse_strict_selection_write_value(raw_value, field_name=field_name)
    if is_lemma:
        return parse_strict_lemma_write_value(raw_value, field_name=field_name)
    return parse_strict_text_write_value(raw_value, field_name=field_name)


def _parse_client_id_str(raw: Any) -> str:
    if not isinstance(raw, str):
        raise BundleContractError("INVALID_PAYLOAD", "Field 'client_id' must be a non-empty string.")
    clean = raw.strip()
    if not clean or len(clean) > 128:
        raise BundleContractError("INVALID_PAYLOAD", "Field 'client_id' must be a non-empty string.")
    return clean


def _parse_strict_positive_int_only(raw: Any, *, field_name: str) -> Optional[int]:
    if raw is None:
        return None
    if type(raw) is not int or raw < 1 or raw > _MAX_SELECTOR_INT:
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a positive integer.")
    return raw


def parse_optional_client_save_ordering(
    raw_client_id: Any,
    raw_client_save_seq: Any,
) -> Tuple[Optional[str], Optional[int]]:
    """Validate optional F14 same-view ordering metadata (client_id + client_save_seq)."""
    if raw_client_id is None:
        if raw_client_save_seq is not None:
            raise BundleContractError("INVALID_PAYLOAD", "Field 'client_save_seq' requires 'client_id'.")
        return None, None
    client_id = _parse_client_id_str(raw_client_id)
    seq = _parse_strict_positive_int_only(raw_client_save_seq, field_name="client_save_seq")
    return client_id, seq


def _build_rename_dependency_graph(
    moves: Sequence[Tuple[int, Tuple[int, int], str, str]],
) -> Tuple[Dict[int, List[int]], Dict[int, int]]:
    releaser_by_key: Dict[Tuple[int, int, str], int] = {}
    edges: Dict[int, List[int]] = {}
    in_degree: Dict[int, int] = {}
    for pos, (_slot, coord, old_norm, _new_norm) in enumerate(moves):
        releaser_by_key[(coord[0], coord[1], old_norm)] = pos
        edges[pos] = []
        in_degree[pos] = 0
    for pos, (_slot, coord, _old_norm, new_norm) in enumerate(moves):
        releaser = releaser_by_key.get((coord[0], coord[1], new_norm))
        if releaser is not None and releaser != pos:
            edges[releaser].append(pos)
            in_degree[pos] += 1
    return edges, in_degree


def _topo_sort_rename_graph(edges: Mapping[int, Sequence[int]], in_degree: Dict[int, int]) -> List[int]:
    ready = [pos for pos, deg in in_degree.items() if deg == 0]
    ordered: List[int] = []
    while ready:
        ready.sort()
        cur = ready.pop(0)
        ordered.append(cur)
        for nxt in edges[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
    return ordered


def order_dependent_lemma_renames(
    moves: Sequence[Tuple[int, Tuple[int, int], str, str]],
) -> List[int]:
    """Return dependency-safe index order for acyclic lemma renames; reject cycles with INVALID_PAYLOAD."""
    edges, in_degree = _build_rename_dependency_graph(moves)
    ordered = _topo_sort_rename_graph(edges, in_degree)
    if len(ordered) != len(moves):
        raise BundleContractError(
            "INVALID_PAYLOAD",
            "Cyclic lemma rename swap cannot be applied in one Save batch without temporary identities.",
        )
    return ordered


def parse_strict_bool_flag(raw: Any, *, field_name: str) -> bool:
    """Require an exact Python bool (rejecting strings, integers, and None)."""
    if type(raw) is not bool:
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a boolean.")
    return raw


def parse_optional_bool_flag(raw: Any, *, field_name: str, default: bool = False) -> bool:
    """Return default when raw is None; otherwise require an exact Python bool."""
    if raw is None:
        return default
    return parse_strict_bool_flag(raw, field_name=field_name)


def _positive_sentence_or_none(value: Optional[int]) -> Optional[int]:
    if value is None or value < 1:
        return None
    return value


def resolve_positive_sentence_agreement(
    sentence_idx: Optional[int],
    target_sentence_idx: Optional[int],
) -> Optional[int]:
    """Return agreed positive child sentence index or raise INVALID_PAYLOAD on contradiction."""
    pos_s = _positive_sentence_or_none(sentence_idx)
    pos_t = _positive_sentence_or_none(target_sentence_idx)
    if pos_s is not None and pos_t is not None and pos_s != pos_t:
        raise BundleContractError(
            "INVALID_PAYLOAD",
            f"Conflicting sentence_idx ({pos_s}) and target_sentence_idx ({pos_t}).",
        )
    return pos_t if pos_t is not None else pos_s


def resolve_effective_sentence_selector(
    raw_sentence_idx: Any,
    raw_target_sentence_idx: Any,
    raw_overview: Any = None,
) -> Tuple[Optional[int], Optional[int], bool, Optional[int]]:
    """Parse sentence_idx, target_sentence_idx, and strict overview flag; reject any positive conflict."""
    overview = parse_optional_bool_flag(raw_overview, field_name="overview", default=False)
    s_idx = parse_optional_selector_int(raw_sentence_idx, field_name="sentence_idx", minimum=0)
    target_s = parse_optional_selector_int(
        raw_target_sentence_idx, field_name="target_sentence_idx", minimum=1
    )
    eff_s = resolve_positive_sentence_agreement(s_idx, target_s)
    return s_idx, target_s, overview, eff_s


def validate_save_deltas_batch(deltas: Any) -> Sequence[Mapping[str, Any]]:
    """Validate that Save deltas is a list of mapping objects (preserving empty list [])."""
    if not isinstance(deltas, list):
        raise BundleContractError("INVALID_PAYLOAD", "Field 'deltas' must be a list of delta objects.")
    for idx, item in enumerate(deltas):
        if not isinstance(item, Mapping):
            raise BundleContractError("INVALID_PAYLOAD", f"Delta at index {idx} must be an object.")
    return deltas


def _validate_tsv_restore_record(record: Any, *, final_len: int) -> Tuple[int, List[str]]:
    if not isinstance(record, Mapping):
        raise BundleContractError("INVALID_PAYLOAD", "Invalid TSV restoration record.")
    pos = parse_strict_selector_int(record.get("row_id"), field_name="row_id", minimum=0)
    if pos >= final_len:
        raise BundleContractError(
            "INVALID_PAYLOAD",
            f"Restoration row_id {pos} is out of bounds for reconstructed length {final_len}.",
        )
    values = record.get("values")
    if not isinstance(values, list) or any(not isinstance(cell, str) for cell in values):
        raise BundleContractError("INVALID_PAYLOAD", "TSV restoration values must be a list of strings.")
    return pos, list(values)


def reconstruct_tsv_undo_rows(
    remaining_rows: Sequence[Sequence[str]],
    restore_records: Sequence[Mapping[str, Any]],
) -> List[List[str]]:
    """Place restored TSV rows at exact original positions against reconstructed final length."""
    final_len = len(remaining_rows) + len(restore_records)
    by_pos: Dict[int, List[str]] = {}
    for rec in restore_records:
        pos, values = _validate_tsv_restore_record(rec, final_len=final_len)
        if pos in by_pos:
            raise BundleContractError("INVALID_PAYLOAD", f"Duplicate TSV restoration position {pos}.")
        by_pos[pos] = values
    rem_iter = iter(remaining_rows)
    return [by_pos[i] if i in by_pos else list(next(rem_iter)) for i in range(final_len)]


_RESTORE_INT_SPECS: Tuple[Tuple[str, int, int, bool], ...] = (
    ("sentence_index", 0, MAX_COORD_INT, True),
    ("token_order", 0, MAX_COORD_INT, True),
    ("id", 1, SQLITE_MAX_INT, False),
    ("selected", 0, 1, False),
    ("leitner_box", 1, MAX_COORD_INT, False),
)
_RESTORE_INT_COL_NAMES = frozenset(spec[0] for spec in _RESTORE_INT_SPECS)
_RESTORE_REQUIRED_TEXT_COLS = ("session_zid", "quotation", "lemma")


def _check_restore_int_field(
    record: Mapping[str, Any],
    key: str,
    minimum: int,
    maximum: int,
    required: bool,
) -> None:
    if key not in record or record[key] is None:
        if required:
            raise BundleContractError("INVALID_PAYLOAD", f"Undo record requires integer '{key}'.")
        return
    val = record[key]
    if type(val) is not int or val < minimum or val > maximum:
        raise BundleContractError("INVALID_PAYLOAD", f"Undo record field '{key}' must be an integer in range.")


def _check_restore_required_text(record: Mapping[str, Any]) -> None:
    for req_col in _RESTORE_REQUIRED_TEXT_COLS:
        if req_col not in record or not isinstance(record[req_col], str):
            raise BundleContractError("INVALID_PAYLOAD", f"Undo record requires string '{req_col}'.")


def _check_restore_optional_text(record: Mapping[str, Any]) -> None:
    for col, val in record.items():
        if col == "_overview_selected" or col in _RESTORE_INT_COL_NAMES or val is None:
            continue
        if not isinstance(val, str):
            raise BundleContractError("INVALID_PAYLOAD", f"Undo record field '{col}' must be a string or null.")


def _check_restore_overview_flag(record: Mapping[str, Any]) -> None:
    raw_flag = record.get("_overview_selected")
    if raw_flag is not None and type(raw_flag) is not bool:
        raise BundleContractError("INVALID_PAYLOAD", "Invalid restoration overview flag.")


def _check_restore_columns(record: Mapping[str, Any], allowed_columns: AbstractSet[str]) -> None:
    columns = [col for col in record if col != "_overview_selected"]
    if not columns or not set(columns).issubset(allowed_columns):
        raise BundleContractError("INVALID_PAYLOAD", "Invalid restoration fields.")


def validate_sqlite_restore_record_shape(
    record: Any,
    *,
    session_zid: str,
    allowed_columns: AbstractSet[str],
) -> Dict[str, Any]:
    """Validate SQLite Undo record shape, owner, required fields, and strict non-bool integer types."""
    if not isinstance(record, dict):
        raise BundleContractError("INVALID_PAYLOAD", "Invalid restoration record.")
    if record.get("session_zid") != session_zid:
        raise BundleContractError("INVALID_PAYLOAD", "Undo deletion identity mismatch.")
    _check_restore_columns(record, allowed_columns)
    _check_restore_overview_flag(record)
    for key, minimum, maximum, required in _RESTORE_INT_SPECS:
        _check_restore_int_field(record, key, minimum, maximum, required)
    _check_restore_required_text(record)
    _check_restore_optional_text(record)
    return record


def _validate_save_session_zid_payload(raw_target: Any) -> str:
    try:
        return validate_parent_session_zid(raw_target)
    except BundleContractError as exc:
        raise BundleContractError("INVALID_PAYLOAD", str(exc)) from exc


def _looks_like_tsv_file_target(raw_target: str) -> bool:
    return "\\" in raw_target or "/" in raw_target or raw_target.lower().endswith(".tsv")


def resolve_save_session_target(
    raw_target: Any,
    *,
    explicit_session_key: bool = False,
) -> Tuple[str, Optional[str]]:
    """Classify a Save target into ('session', validated_zid) or ('file', None) without prefix fallback."""
    if explicit_session_key:
        return "session", _validate_save_session_zid_payload(raw_target)
    if hasattr(raw_target, "__fspath__"):
        return "file", None
    if not isinstance(raw_target, str) or not raw_target:
        raise BundleContractError("INVALID_PAYLOAD", "Invalid Save session or file target.")
    if _looks_like_tsv_file_target(raw_target):
        return "file", None
    return "session", _validate_save_session_zid_payload(raw_target)


def validate_optional_session_language(
    raw: Any,
    *,
    field_name: str = "language",
    allow_empty: bool = True,
) -> Optional[str]:
    """Validate an optional session/route language tag rejecting separators, traversal, and glob chars."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a string.")
    cleaned = raw.strip()
    if not cleaned:
        if allow_empty:
            return None
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' cannot be empty.")
    if not _SAFE_SESSION_LANGUAGE_RE.fullmatch(cleaned) or is_windows_reserved_device_name(cleaned):
        raise BundleContractError(
            "INVALID_PAYLOAD",
            f"Invalid '{field_name}' value {_bounded_value_repr(raw)}.",
        )
    return cleaned


def _has_control_char(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_optional_trace_id(
    raw: Any,
    *,
    field_name: str = "trace_id",
    max_len: int = 256,
) -> Optional[str]:
    """Validate an optional trace_id rejecting leading '-', NUL, CR/LF, and control characters."""
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise BundleContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a string.")
    if len(raw) > max_len or raw.lstrip().startswith("-") or _has_control_char(raw):
        raise BundleContractError(
            "INVALID_PAYLOAD",
            f"Invalid '{field_name}' value {_bounded_value_repr(raw)}.",
        )
    return raw


_REDACT_URL_USERINFO_RE = re.compile(
    r'(https?://)([^/\s"\'<>?#]+)@',
    re.IGNORECASE,
)
_REDACT_URL_TOKEN_PARAM_RE = re.compile(
    r'([?&#](?:token|api[-_]?token|api[-_]?key|auth[-_]?key|access[-_]?key'
    r'|private[-_]?key|access[-_]?token|password|secret)=)([^&#\s"\'\\]+)',
    re.IGNORECASE,
)
_REDACT_ESC_DQ_VAL = r'\\"(?:\\\\(?:\\\\|\\"|[^\\"\r\n])|\\[^\\"\r\n]|[^\\"\r\n])*(?:\\")?'
_REDACT_ESC_SQ_VAL = r"\\'(?:\\\\(?:\\\\|\\'|[^\\'\r\n])|\\[^\\'\r\n]|[^\\'\r\n])*(?:\\')?"
_REDACT_DQ_VAL = r'"(?:\\[^\r\n]|[^\\"\r\n])*\\?"?'
_REDACT_SQ_VAL = r"'(?:\\[^\r\n]|[^\\'\r\n])*\\?'?"
_REDACT_KV_QUOTED_VAL = rf'(?:{_REDACT_ESC_DQ_VAL}|{_REDACT_ESC_SQ_VAL}|{_REDACT_DQ_VAL}|{_REDACT_SQ_VAL})'
_REDACT_AUTH_HEADER_RE = re.compile(
    r'\b(authorization)(\\?["\']?\s*[:=]\s*)'
    rf'(?:((?:bearer|basic|deepl-auth-key|token)\s+)?(?:{_REDACT_KV_QUOTED_VAL}|[^\s"\',;\\]+))',
    re.IGNORECASE,
)
_REDACT_STANDALONE_AUTH_RE = re.compile(
    rf'\b((?:bearer|deepl-auth-key)\s+)(?:{_REDACT_KV_QUOTED_VAL}|[^\s"\',;\\]+)',
    re.IGNORECASE,
)
_REDACT_SECRET_KV_RE = re.compile(
    r'\b(x-api-token|x-api-key|api[-_]?key|api[-_]?token|auth[-_]?key'
    r'|access[-_]?key|private[-_]?key|access[-_]?token|password|secret)\b'
    rf'(\\?["\']?\s*[:=]\s*)(?:{_REDACT_KV_QUOTED_VAL}|[^\s,;&#"\']+)',
    re.IGNORECASE,
)
_REDACT_POSIX_ROOTS = r'/(?:home|Users|root|tmp|var|etc|opt|usr|mnt|srv|private)/'
_REDACT_PATH_END_BOUND = r'(?=$|[\s\'",;)\]:]|\.(?:$|[\s\'",;)\]]))'
_REDACT_PATH_EXT_STOP = r'\.[A-Za-z0-9]{1,10}' + _REDACT_PATH_END_BOUND
_REDACT_PATH_DIR_GUARD = rf'(?!{_REDACT_PATH_EXT_STOP}|(?i:\bhttps?/)|\s[/\\])'
_REDACT_WIN_DIR_SEG = rf'(?:{_REDACT_PATH_DIR_GUARD}[^/\\:*?"<>|\r\n\'",;])+[/\\]'
_REDACT_WIN_FILE_EXT = rf'[^\s/\\:*?"<>|\r\n\'",;)]+(?: [^\s/\\:*?"<>|\r\n\'",;)]+)*?{_REDACT_PATH_EXT_STOP}'
_REDACT_WIN_FILE_PLAIN = r'[^\s/\\:*?"<>|\r\n\'",;)]+'
_REDACT_POSIX_DIR_SEG = rf'(?:{_REDACT_PATH_DIR_GUARD}[^/\r\n\'",;:])+/'
_REDACT_POSIX_FILE_EXT = rf'[^\s/\r\n\'",;:)]+(?: [^\s/\r\n\'",;:)]+)*?{_REDACT_PATH_EXT_STOP}'
_REDACT_POSIX_FILE_PLAIN = r'[^\s/\r\n\'",;:)]+'
_REDACT_PRIVATE_TOKEN_STOP = r'\s\'",;)\]\(\[\{=:'
_REDACT_PRIVATE_TAIL_EXT = (
    rf'[^\s/\\:*?"<>|\r\n\'",;)\]]+(?: [^\s/\\:*?"<>|\r\n\'",;)\]]+)*?{_REDACT_PATH_EXT_STOP}'
)
_REDACT_PRIVATE_TAIL_PLAIN = r'[^\s\'",;)\]]*'

_REDACT_UNC_PATH_RE = re.compile(
    r'(?<=")(?:\\\\|(?<![A-Za-z0-9_:])//|\\\?\?[/\\])(?:[?.][/\\])?[^"\r\n]+(?=")'
    r"|(?<=')(?:\\\\|(?<![A-Za-z0-9_:])//|\\\?\?[/\\])(?:[?.][/\\])?[^'\r\n]+(?=')"
    rf'|(?:\\\\[?.]|\\\?\?)[/\\][A-Za-z]:[/\\]'
    rf'(?:{_REDACT_WIN_DIR_SEG})*(?:{_REDACT_WIN_FILE_EXT}|{_REDACT_WIN_FILE_PLAIN})'
    rf'|(?:\\\\[?.]|\\\?\?)[/\\]UNC[/\\][^\s/\\:*?"<>|\r\n\'",;)]+[/\\]'
    rf'(?:{_REDACT_WIN_DIR_SEG})*(?:{_REDACT_WIN_FILE_EXT}|{_REDACT_WIN_FILE_PLAIN})'
    rf'|\\\?\?[/\\][^\s/\\:*?"<>|\r\n\'",;)]+(?:[/\\](?:{_REDACT_WIN_DIR_SEG})*'
    rf'(?:{_REDACT_WIN_FILE_EXT}|{_REDACT_WIN_FILE_PLAIN}))?'
    rf'|(?:\\\\|(?<![A-Za-z0-9_:])//)[^\s/\\:*?"<>|\r\n\'",;)]+[/\\]'
    rf'(?:{_REDACT_WIN_DIR_SEG})*(?:{_REDACT_WIN_FILE_EXT}|{_REDACT_WIN_FILE_PLAIN})'
)
_REDACT_PRIVATE_EXPORT_PATH_RE = re.compile(
    r'(?<=")(?=[^"\r\n]*")[^"\r\n]*_kardenwort_exports[/\\](?:\.m|detached_import)[^"\r\n]*(?=")'
    r"|(?<=')(?=[^'\r\n]*')[^'\r\n]*_kardenwort_exports[/\\](?:\.m|detached_import)[^'\r\n]*(?=')"
    rf'|(?<![^{_REDACT_PRIVATE_TOKEN_STOP}])(?:[^{_REDACT_PRIVATE_TOKEN_STOP}]*[/\\])?'
    r'_kardenwort_exports[/\\](?:\.m|detached_import)'
    rf'(?:[/\\](?:{_REDACT_WIN_DIR_SEG})*(?:{_REDACT_PRIVATE_TAIL_EXT}|{_REDACT_PRIVATE_TAIL_PLAIN}))?',
    re.IGNORECASE,
)
_REDACT_WIN_PATH_RE = re.compile(
    r'(?<=")[A-Za-z]:[/\\][^"\r\n]+(?=")'
    r"|(?<=')[A-Za-z]:[/\\][^'\r\n]+(?=')"
    rf'|(?<![A-Za-z0-9_])[A-Za-z]:[/\\](?:{_REDACT_WIN_DIR_SEG})*(?:{_REDACT_WIN_FILE_EXT}|{_REDACT_WIN_FILE_PLAIN})'
)
_REDACT_POSIX_PATH_RE = re.compile(
    rf'(?<="){_REDACT_POSIX_ROOTS}[^"\r\n]+(?=")'
    rf"|(?<='){_REDACT_POSIX_ROOTS}[^'\r\n]+(?=')"
    rf'|(?<![A-Za-z0-9_:])(?:{_REDACT_POSIX_ROOTS})(?:{_REDACT_POSIX_DIR_SEG})*'
    rf'(?:{_REDACT_POSIX_FILE_EXT}|{_REDACT_POSIX_FILE_PLAIN})'
)


def _replace_auth_header(match: re.Match[str]) -> str:
    scheme = match.group(3) or ""
    return f"{match.group(1)}{match.group(2)}{scheme}[REDACTED]"


def redact_url_tokens(text: Any) -> str:
    """Redact URL userinfo and sensitive query-string parameter values while preserving URL structure."""
    if not text:
        return ""
    redacted = _REDACT_URL_USERINFO_RE.sub(r'\1[REDACTED]@', str(text))
    return _REDACT_URL_TOKEN_PARAM_RE.sub(r'\1[REDACTED]', redacted)


def _redact_literal_secrets(text: str, secrets: Sequence[str]) -> str:
    ordered = sorted(
        {value for value in secrets if isinstance(value, str) and value},
        key=lambda value: (-len(value), value),
    )
    redacted = text
    for value in ordered:
        redacted = re.sub(re.escape(value), '[redacted]', redacted, flags=re.IGNORECASE)
    return redacted


def redact_sensitive_text(text: Any, secrets: Sequence[str] = ()) -> str:
    """Single-owner URL-safe redaction of secrets, auth headers, UNC/NT/Windows/POSIX, and private export paths."""
    if not text:
        return ""
    redacted = redact_url_tokens(text)
    redacted = _REDACT_AUTH_HEADER_RE.sub(_replace_auth_header, redacted)
    redacted = _REDACT_STANDALONE_AUTH_RE.sub(r'\1[REDACTED]', redacted)
    redacted = _REDACT_SECRET_KV_RE.sub(r'\1\2[REDACTED]', redacted)
    redacted = _REDACT_UNC_PATH_RE.sub('[PATH]', redacted)
    redacted = _REDACT_WIN_PATH_RE.sub('[PATH]', redacted)
    redacted = _REDACT_POSIX_PATH_RE.sub('[PATH]', redacted)
    if "_kardenwort_exports" in redacted.lower():
        redacted = _REDACT_PRIVATE_EXPORT_PATH_RE.sub('[PATH]', redacted)
    return _redact_literal_secrets(redacted, secrets) if secrets else redacted
