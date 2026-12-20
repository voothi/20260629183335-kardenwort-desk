"""Pure domain contracts for session bundle ownership (F2), save intent, and sentence/word reconciliation (F3/F5)."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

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
SQLITE_MAX_INT = (1 << 63) - 1
MAX_COORD_INT = (1 << 31) - 1
MAX_COORD_RAW_DIGITS = 19
_HEADING_PREFIX_RE = re.compile(r"^\s*#{1,6}\s+")
_APOSTROPHE_RE = re.compile(r"[’‘´ʼ]")
_QUOTE_RE = re.compile(r"[“”«»]")
_WHITESPACE_RE = re.compile(r"\s+")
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
def validate_parent_session_zid(raw_zid: Any) -> str:
    """Validate that a bundle parent session identifier is a concrete non-blank string."""
    if not isinstance(raw_zid, str):
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid parent session_zid '{raw_zid!r}': must be a non-empty string.",
        )
    cleaned = raw_zid.strip()
    if not cleaned or cleaned == _ZERO_ZID_SENTINEL or cleaned != raw_zid:
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid session ZID '{raw_zid}' for SQLite storage persistence.",
        )
    return cleaned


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
    return "" if value is None else str(value).strip().lower()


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
    for rec in auth_sentences:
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


def _validate_single_source_raw_consistency(
    supplied: str,
    final_sentences: Sequence[Mapping[str, Any]],
    session_zid: str,
) -> str:
    if len(final_sentences) != 1:
        return supplied
    final_norm = normalize_sentence_text(str(final_sentences[0].get("sentence_source") or ""))
    sup_norm = normalize_sentence_text(supplied)
    if final_norm and sup_norm and final_norm not in sup_norm and sup_norm not in final_norm:
        raise BundleContractError(
            "INVALID_STATE",
            f"Inconsistent source_raw_text and sentence_source for session '{session_zid}'.",
        )
    return supplied


def _raw_text_or_empty(value: Optional[str]) -> str:
    return "" if value is None else str(value)


def _source_raw_unchanged_or_empty(supplied: str, existing_raw: str) -> bool:
    return supplied == "" or normalize_sentence_text(supplied) == normalize_sentence_text(existing_raw)


def resolve_session_source_raw_text(
    supplied_raw_text: Optional[str],
    *,
    existing_raw_text: Optional[str],
    final_sentences: Sequence[Mapping[str, Any]],
    existing_sentences_by_idx: Mapping[int, Mapping[str, Any]],
    text_mode: str,
    has_existing_session: bool,
    session_zid: str = "",
) -> str:
    """Derive coherent session source_raw_text from authoritative sentences when sources change."""
    supplied = _raw_text_or_empty(supplied_raw_text)
    existing_raw = _raw_text_or_empty(existing_raw_text)
    if not has_existing_session:
        return supplied if supplied != "" else _join_sentence_sources(final_sentences, text_mode)
    if not _sentences_source_changed(final_sentences, existing_sentences_by_idx):
        return supplied if supplied != "" else existing_raw
    if _source_raw_unchanged_or_empty(supplied, existing_raw):
        return _join_sentence_sources(final_sentences, text_mode)
    return _validate_single_source_raw_consistency(supplied, final_sentences, session_zid)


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


def _apply_sparse_extra_fields(merged: Dict[str, Any], incoming_w: Mapping[str, Any]) -> None:
    if "extra_fields" not in incoming_w:
        return
    val = incoming_w["extra_fields"]
    if isinstance(val, dict) and not val:
        merged["extra_fields"] = None


def _merge_single_sparse_word(
    existing_w: Mapping[str, Any],
    incoming_w: Mapping[str, Any],
) -> Dict[str, Any]:
    merged = dict(existing_w)
    for key, val in incoming_w.items():
        if key != "id":
            merged[key] = val
    merged["word_provenance"] = _resolve_sparse_word_provenance(existing_w, incoming_w)
    _apply_sparse_extra_fields(merged, incoming_w)
    return merged


def _build_new_sparse_word(
    incoming_w: Mapping[str, Any],
    *,
    session_zid: str,
    index: int,
) -> Dict[str, Any]:
    validate_word_required_text(incoming_w, field_name="quotation", session_zid=session_zid, index=index)
    validate_word_required_text(incoming_w, field_name="lemma", session_zid=session_zid, index=index)
    created = dict(incoming_w)
    created.setdefault("word_provenance", incoming_w.get("provenance"))
    return created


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

    updates: List[Dict[str, Any]] = []
    inserts: List[Dict[str, Any]] = []
    for idx, inc in enumerate(incoming_words):
        s_idx = int(inc["sentence_index"])
        t_ord = int(inc["token_order"])
        matched = match_existing_word(by_coord, s_idx, t_ord, inc.get("lemma"), strict_contraction=True)
        if matched:
            merged = _merge_single_sparse_word(matched, inc)
            updates.append(merged)
            untouched_by_id.pop(matched["id"], None)
        else:
            inserts.append(_build_new_sparse_word(inc, session_zid=session_zid, index=idx))

    combined = list(untouched_by_id.values()) + updates + inserts
    validate_unique_occurrence_coords(
        [(int(w["sentence_index"]), int(w["token_order"]), w.get("lemma"), w.get("quotation")) for w in combined],
        session_zid,
    )
    return updates, inserts
