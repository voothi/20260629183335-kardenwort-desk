"""Pure domain contracts for session bundle ownership (F2) and sentence reconciliation (F5)."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from kardenwort_translation_validation import is_stored_translation_failure


FIELD_OMITTED = "omitted"
FIELD_CLEAR = "clear"
FIELD_VALUE = "value"

_ZERO_ZID_SENTINEL = "00000000000000"
_HEADING_PREFIX_RE = re.compile(r"^\s*#{1,6}\s+")
_APOSTROPHE_RE = re.compile(r"[’‘´ʼ]")
_QUOTE_RE = re.compile(r"[“”«»]")
_WHITESPACE_RE = re.compile(r"\s+")


class BundleContractError(ValueError):
    """Structured pure-core error for bundle ownership, coordinate, or sentence conflicts."""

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


def _parse_digit_str(value: str) -> Optional[int]:
    raw = value.strip()
    return int(raw) if raw and raw.isascii() and raw.isdigit() else None


def _coerce_coord_int(value: Any, label: str, session_zid: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        parsed = _parse_digit_str(value)
        if parsed is not None:
            return parsed
    raise BundleContractError("INVALID_STATE", f"Invalid {label} '{value!r}' for session '{session_zid}'")


def parse_strict_coord_int(value: Any, *, minimum: int, label: str, session_zid: str) -> int:
    """Parse a strict non-boolean integer coordinate at or above minimum."""
    number = _coerce_coord_int(value, label, session_zid)
    if number < minimum:
        raise BundleContractError(
            "INVALID_STATE",
            f"Invalid {label} '{value!r}' below {minimum} for session '{session_zid}'",
        )
    return number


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
# Three-State Field Classification & Commutative Reduction (F5)
# ---------------------------------------------------------------------------
def classify_tabular_source(raw: Any) -> FieldFact:
    """Classify a tabular SentenceSource cell while preserving non-blank padding verbatim."""
    if raw is None:
        return OMITTED_FACT
    raw_text = str(raw)
    return FieldFact(FIELD_VALUE, raw_text) if raw_text.strip() else OMITTED_FACT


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


def _classify_direct_provenance(record: Mapping[str, Any]) -> FieldFact:
    raw = record.get("text_provenance")
    if raw is None:
        raw = record.get("provenance")
    if raw is None:
        return OMITTED_FACT
    cleaned = str(raw).strip()
    return FieldFact(FIELD_VALUE, cleaned) if cleaned else CLEAR_FACT


def classify_direct_sentence(
    record: Mapping[str, Any],
    *,
    scrub_stored_failures: bool = True,
) -> SentenceObservation:
    """Convert a structured sentence dictionary into a three-state SentenceObservation."""
    return SentenceObservation(
        sentence_source=classify_tabular_source(record.get("sentence_source")),
        sentence_destination=_classify_direct_dest(
            record, "sentence_destination", scrub_stored_failures=scrub_stored_failures
        ),
        sentence_destination2=_classify_direct_dest(
            record, "sentence_destination2", scrub_stored_failures=scrub_stored_failures
        ),
        sentence_source_ipa=_classify_direct_media(record, "sentence_source_ipa"),
        sentence_source_audio=_classify_direct_media(record, "sentence_source_audio"),
        text_provenance=_classify_direct_provenance(record),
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


def _is_holistic_placeholder(
    source_fact: FieldFact,
    existing_source: str,
    *,
    allow_holistic_skip: bool,
) -> bool:
    if not allow_holistic_skip or source_fact.state != FIELD_VALUE or not existing_source:
        return False
    return normalize_sentence_text(source_fact.value or "") != normalize_sentence_text(existing_source)


def _resolve_same_source(source_fact: FieldFact, final_source: str, existing_source: str) -> bool:
    if not existing_source:
        return False
    if source_fact.state == FIELD_OMITTED:
        return True
    return normalize_sentence_text(final_source) == normalize_sentence_text(existing_source)


def _apply_dest_fact(fact: FieldFact, existing_val: Any, *, preserve_existing: bool) -> Optional[str]:
    if fact.state == FIELD_VALUE:
        return fact.value
    if fact.state == FIELD_CLEAR:
        return ""
    return _scrub_existing_dest(existing_val) if preserve_existing else None


def _apply_media_fact(fact: FieldFact, existing_val: Any, *, same_source: bool) -> Optional[str]:
    if fact.state == FIELD_VALUE:
        return fact.value
    if fact.state == FIELD_CLEAR:
        return ""
    return existing_val if same_source else None


def _apply_provenance_fact(
    fact: FieldFact,
    *,
    existing_val: Optional[str],
    default_provenance: Optional[str],
    dest_updated: bool,
    preserve_existing: bool,
) -> Optional[str]:
    if fact.state == FIELD_VALUE:
        return fact.value
    if fact.state == FIELD_CLEAR:
        return None
    if default_provenance and (dest_updated or not existing_val):
        return default_provenance
    return existing_val if preserve_existing else default_provenance


def _assemble_reconciled_sentence(
    reduced: SentenceObservation,
    *,
    session_zid: str,
    sentence_index: int,
    existing: Mapping[str, Any],
    existing_src: str,
    fallback_source_text: str,
    default_text_provenance: Optional[str],
    preserve_existing: bool,
) -> Dict[str, Any]:
    final_src = (
        reduced.sentence_source.value
        if reduced.sentence_source.state == FIELD_VALUE
        else (existing_src or fallback_source_text or "")
    )
    same_src = _resolve_same_source(reduced.sentence_source, final_src, existing_src)
    dest_updated = (
        reduced.sentence_destination.state != FIELD_OMITTED
        or reduced.sentence_destination2.state != FIELD_OMITTED
    )
    return {
        "session_zid": session_zid,
        "sentence_index": sentence_index,
        "sentence_source": final_src,
        "sentence_destination": _apply_dest_fact(
            reduced.sentence_destination, existing.get("sentence_destination"), preserve_existing=preserve_existing
        ),
        "sentence_destination2": _apply_dest_fact(
            reduced.sentence_destination2, existing.get("sentence_destination2"), preserve_existing=preserve_existing
        ),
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
            dest_updated=dest_updated,
            preserve_existing=preserve_existing,
        ),
    }


def reconcile_sentence_group(
    observations: Sequence[SentenceObservation],
    *,
    session_zid: str,
    sentence_index: int,
    existing_sentence: Optional[Mapping[str, Any]] = None,
    is_multi_sentence_existing: bool = False,
    fallback_source_text: str = "",
    default_text_provenance: Optional[str] = None,
) -> Dict[str, Any]:
    """Reconcile a group of tabular observations for one canonical sentence_index."""
    existing = existing_sentence or {}
    existing_src = str(existing.get("sentence_source") or "")
    src_fact = reduce_field_facts(
        [o.sentence_source for o in observations],
        field_name="sentence_source",
        sentence_index=sentence_index,
        session_zid=session_zid,
    )
    if _is_holistic_placeholder(src_fact, existing_src, allow_holistic_skip=is_multi_sentence_existing):
        return _preserve_existing_sentence_record(existing, session_zid, sentence_index)
    reduced = _reduce_observation_fields(
        observations, sentence_index=sentence_index, session_zid=session_zid
    )
    return _assemble_reconciled_sentence(
        reduced,
        session_zid=session_zid,
        sentence_index=sentence_index,
        existing=existing,
        existing_src=existing_src,
        fallback_source_text=fallback_source_text,
        default_text_provenance=default_text_provenance,
        preserve_existing=bool(existing),
    )


def _reconcile_direct_group(
    records: Sequence[Mapping[str, Any]],
    *,
    session_zid: str,
    sentence_index: int,
    existing_sentence: Optional[Mapping[str, Any]],
    default_text_provenance: Optional[str],
    scrub_stored_failures: bool = True,
) -> Dict[str, Any]:
    existing = existing_sentence or {}
    existing_src = str(existing.get("sentence_source") or "")
    reduced = _reduce_observation_fields(
        [classify_direct_sentence(rec, scrub_stored_failures=scrub_stored_failures) for rec in records],
        sentence_index=sentence_index,
        session_zid=session_zid,
    )
    final_src = reduced.sentence_source.value if reduced.sentence_source.state == FIELD_VALUE else ""
    same_src = _resolve_same_source(reduced.sentence_source, final_src, existing_src)
    return {
        "session_zid": session_zid,
        "sentence_index": sentence_index,
        "sentence_source": final_src,
        "sentence_destination": _apply_dest_fact(
            reduced.sentence_destination, existing.get("sentence_destination"), preserve_existing=False
        ),
        "sentence_destination2": _apply_dest_fact(
            reduced.sentence_destination2, existing.get("sentence_destination2"), preserve_existing=False
        ),
        "sentence_source_ipa": _apply_media_fact(
            reduced.sentence_source_ipa, existing.get("sentence_source_ipa"), same_source=same_src
        ),
        "sentence_source_audio": _apply_media_fact(
            reduced.sentence_source_audio, existing.get("sentence_source_audio"), same_source=same_src
        ),
        "text_provenance": _apply_provenance_fact(
            reduced.text_provenance,
            existing_val=None,
            default_provenance=default_text_provenance,
            dest_updated=True,
            preserve_existing=False,
        ),
    }


def reconcile_direct_sentences(
    sentences: Sequence[Mapping[str, Any]],
    *,
    session_zid: str,
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    default_text_provenance: Optional[str] = None,
    scrub_stored_failures: bool = True,
) -> List[Dict[str, Any]]:
    """Validate ownership/indices and reduce direct sentence records by canonical sentence_index."""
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
        )
        for s_idx in sorted(grouped)
    ]


def _merge_hybrid_media_field(
    auth_fact: FieldFact,
    tab_fact: FieldFact,
    existing_val: Any,
    *,
    same_existing_source: bool,
    field_name: str,
    sentence_index: int,
    session_zid: str,
) -> Optional[str]:
    merged = _reduce_two_facts(
        auth_fact,
        tab_fact,
        field_name=field_name,
        sentence_index=sentence_index,
        session_zid=session_zid,
    )
    return _apply_media_fact(merged, existing_val, same_source=same_existing_source)


def _collect_auth_observations_by_idx(
    auth_sentences: Sequence[Mapping[str, Any]],
    session_zid: str,
) -> Dict[int, SentenceObservation]:
    grouped: Dict[int, List[SentenceObservation]] = {}
    for rec in auth_sentences:
        s_idx = parse_strict_coord_int(
            rec.get("sentence_index"), minimum=0, label="sentence_index", session_zid=session_zid
        )
        grouped.setdefault(s_idx, []).append(classify_direct_sentence(rec))
    return {
        s_idx: _reduce_observation_fields(obs_list, sentence_index=s_idx, session_zid=session_zid)
        for s_idx, obs_list in grouped.items()
    }


def _obs_matches_auth_source(obs: SentenceObservation, auth_src: str) -> bool:
    if obs.sentence_source.state != FIELD_VALUE or not auth_src:
        return True
    return normalize_sentence_text(obs.sentence_source.value or "") == normalize_sentence_text(auth_src)


def _matching_hybrid_observations(
    obs_list: Sequence[SentenceObservation],
    auth_src: str,
) -> List[SentenceObservation]:
    return [obs for obs in obs_list if _obs_matches_auth_source(obs, auth_src)]


def _apply_hybrid_tabular_group(
    auth_row: Dict[str, Any],
    auth_obs: SentenceObservation,
    obs_list: Sequence[SentenceObservation],
    existing: Mapping[str, Any],
    *,
    s_idx: int,
    session_zid: str,
) -> None:
    auth_src = str(auth_row.get("sentence_source") or "")
    matching = _matching_hybrid_observations(obs_list, auth_src)
    if not matching:
        return
    tab_reduced = _reduce_observation_fields(
        matching,
        sentence_index=s_idx,
        session_zid=session_zid,
        include_source=(not auth_src),
    )
    same_ex = _resolve_same_source(
        FieldFact(FIELD_VALUE, auth_src) if auth_src else OMITTED_FACT,
        auth_src,
        str(existing.get("sentence_source") or ""),
    )
    auth_row["sentence_source_ipa"] = _merge_hybrid_media_field(
        auth_obs.sentence_source_ipa,
        tab_reduced.sentence_source_ipa,
        existing.get("sentence_source_ipa"),
        same_existing_source=same_ex,
        field_name="sentence_source_ipa",
        sentence_index=s_idx,
        session_zid=session_zid,
    )
    auth_row["sentence_source_audio"] = _merge_hybrid_media_field(
        auth_obs.sentence_source_audio,
        tab_reduced.sentence_source_audio,
        existing.get("sentence_source_audio"),
        same_existing_source=same_ex,
        field_name="sentence_source_audio",
        sentence_index=s_idx,
        session_zid=session_zid,
    )


def reconcile_hybrid_sentences(
    auth_sentences: Sequence[Mapping[str, Any]],
    tabular_groups: Mapping[int, Sequence[SentenceObservation]],
    *,
    session_zid: str,
    existing_by_idx: Mapping[int, Mapping[str, Any]],
    default_text_provenance: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Reconcile authoritative structured sentences with validated tabular row observations."""
    direct_rows = reconcile_direct_sentences(
        auth_sentences,
        session_zid=session_zid,
        existing_by_idx=existing_by_idx,
        default_text_provenance=default_text_provenance,
    )
    direct_by_idx = {row["sentence_index"]: dict(row) for row in direct_rows}
    auth_obs_by_idx = _collect_auth_observations_by_idx(auth_sentences, session_zid)

    for s_idx, obs_list in tabular_groups.items():
        if s_idx not in direct_by_idx:
            continue
        _apply_hybrid_tabular_group(
            direct_by_idx[s_idx],
            auth_obs_by_idx[s_idx],
            obs_list,
            existing_by_idx.get(s_idx) or {},
            s_idx=s_idx,
            session_zid=session_zid,
        )
    return [direct_by_idx[s_idx] for s_idx in sorted(direct_by_idx)]
