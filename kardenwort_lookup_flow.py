"""Pure functional core helpers for lookup-flow orchestration and persistence planning."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple


INVISIBLE_LOOKUP_CHARS: Tuple[str, ...] = ("\u200b", "\u200c", "\u200d", "\ufeff")


@dataclass(frozen=True)
class LookupColumns:
    """Resolved column indices for lookup-flow row operations."""

    col_lemma: int
    col_word_dest: int
    col_index: int
    col_token_order: int
    col_sentence_dest: int


@dataclass(frozen=True)
class LookupPersistPlan:
    """Declarative enrichment and persistence execution plan for run_lookup_flow."""

    save_before_intellifiller: bool
    run_sqlite_intellifiller: bool
    run_tsv_intellifiller: bool
    clear_enrichment_cols: bool
    save_at_end: bool


@dataclass(frozen=True)
class FastTranslationProjection:
    """Pure non-mutating result separating coordinate-keyed and row-index provenances."""

    rows: List[List[Any]]
    coord_provenances: Dict[Tuple[int, int, str], str]
    row_provenances: Dict[int, str]


def strip_invisible_lookup_chars(text: Any) -> Any:
    """Remove zero-width and BOM characters from a non-empty lookup string."""
    if not text:
        return text
    cleaned = text
    for ch in INVISIBLE_LOOKUP_CHARS:
        cleaned = cleaned.replace(ch, "")
    return cleaned


def resolve_lookup_strategy(
    goldendict: Any,
    config_strategy: Optional[str],
    sentence_match_strategy: Any,
    no_checksum_lookup: bool,
) -> str:
    """Resolve effective sentence match strategy for lookup cache probes."""
    if no_checksum_lookup:
        return "none"
    if sentence_match_strategy is not None:
        raw = getattr(sentence_match_strategy, "value", sentence_match_strategy)
        return str(raw).lower()
    gd_strategy = goldendict.get("sentence_match_strategy") if isinstance(goldendict, dict) else None
    if gd_strategy:
        return str(gd_strategy).lower()
    return str(config_strategy or "normalized").lower()


def resolve_allow_checksum_fallback(
    goldendict: Any,
    config_allow: bool,
    allow_checksum_fallback: Optional[bool],
) -> bool:
    """Resolve whether lookup cache may fall back to checksum matching."""
    if allow_checksum_fallback is not None:
        return bool(allow_checksum_fallback)
    if isinstance(goldendict, dict) and "allow_checksum_fallback" in goldendict:
        return bool(goldendict["allow_checksum_fallback"])
    return bool(config_allow)


def should_probe_lookup_cache(
    ttl_seconds: int,
    effective_strategy: str,
    target_lang: Optional[str],
) -> bool:
    """Return True iff lookup cache lookup is allowed for the given parameters."""
    return ttl_seconds > 0 and effective_strategy != "none" and bool(str(target_lang or "").strip())


def extract_cached_sqlite_zid(cached_res: Any) -> Optional[str]:
    """Extract session ZID from a cached SQLite lookup dictionary."""
    if not isinstance(cached_res, dict):
        return None
    session = cached_res.get("session")
    session_zid = session.get("zid") if isinstance(session, dict) else None
    return session_zid or cached_res.get("zid")


def _header_index(headers: Sequence[str], name: Optional[str]) -> int:
    if name and name in headers:
        return headers.index(name)
    return -1


def resolve_lookup_columns(headers: Sequence[str], role_fields: Mapping[str, str]) -> LookupColumns:
    """Resolve all canonical lookup column indices from headers and role_fields."""
    sentence_idx_col = role_fields.get("sentence_index", "SentenceSourceIndex")
    return LookupColumns(
        col_lemma=_header_index(headers, role_fields.get("lemma")),
        col_word_dest=_header_index(headers, role_fields.get("word_translation")),
        col_index=_header_index(headers, sentence_idx_col),
        col_token_order=_header_index(headers, "TokenOrder"),
        col_sentence_dest=_header_index(headers, role_fields.get("sentence_destination")),
    )


def resolve_wordfill_lemma_col(headers: Sequence[str], col_lemma: int) -> int:
    """Resolve lemma column index for wordfill, falling back to WordSource."""
    if col_lemma != -1:
        return col_lemma
    return _header_index(headers, "WordSource")


def parse_row_nonneg_int(row: Sequence[Any], col_idx: int, default: int) -> int:
    """Parse a non-negative ASCII integer coordinate from a TSV row cell."""
    if col_idx < 0 or len(row) <= col_idx:
        return default
    raw = str(row[col_idx]).strip()
    if raw.isascii() and raw.isdigit():
        return int(raw)
    return default


def build_lookup_row_coord(
    data_rows: Sequence[Sequence[Any]],
    r_idx: int,
    lemma_str: str,
    col_index: int,
    col_token_order: int,
) -> Tuple[int, int, str]:
    """Build canonical (sentence_index, token_order, lower_lemma) coordinate key."""
    row_obj = data_rows[r_idx]
    s_val = parse_row_nonneg_int(row_obj, col_index, 1)
    t_val = parse_row_nonneg_int(row_obj, col_token_order, r_idx)
    return (s_val, t_val, lemma_str.strip().lower())


def collect_unique_wordfill_lemmas(
    data_rows: Sequence[Sequence[Any]],
    col_lemma_wf: int,
) -> Dict[str, List[int]]:
    """Map each non-empty lemma to its ordered row indices for wordfill."""
    if col_lemma_wf < 0:
        return {}
    seen_lemmas: Dict[str, List[int]] = {}
    for idx, row in enumerate(data_rows):
        if len(row) <= col_lemma_wf:
            continue
        lemma_val = row[col_lemma_wf].strip()
        if lemma_val:
            seen_lemmas.setdefault(lemma_val, []).append(idx)
    return seen_lemmas


def collect_untranslated_lemmas(
    data_rows: Sequence[Sequence[Any]],
    col_lemma: int,
    col_word_dest: int,
    is_empty_fn: Callable[[Sequence[Any], int], bool],
) -> List[str]:
    """Collect deduplicated lemmas whose destination cells are currently empty."""
    if col_lemma < 0 or col_word_dest < 0:
        return []
    pending: List[str] = []
    for row in data_rows:
        if len(row) <= col_lemma:
            continue
        lemma = row[col_lemma].strip()
        if lemma and is_empty_fn(row, col_word_dest):
            pending.append(lemma)
    return list(dict.fromkeys(pending))


def _pad_and_write_cell(row: List[Any], col_idx: int, value: str) -> None:
    if col_idx < 0:
        raise ValueError(f"Column index must be non-negative, got {col_idx}")
    if len(row) <= col_idx:
        row.extend([""] * (col_idx - len(row) + 1))
    row[col_idx] = value


def _has_valid_fast_cols(cols: LookupColumns) -> bool:
    return cols.col_lemma >= 0 and cols.col_word_dest >= 0


def _extract_fast_target_lemma(
    row: Sequence[Any],
    cols: LookupColumns,
    is_empty_fn: Callable[[Sequence[Any], int], bool],
) -> str:
    if not _has_valid_fast_cols(cols) or len(row) <= cols.col_lemma or not is_empty_fn(row, cols.col_word_dest):
        return ""
    return row[cols.col_lemma].strip()


def _apply_single_fast_translation_row(
    row: Sequence[Any],
    r_idx: int,
    cols: LookupColumns,
    translations: Mapping[str, Any],
    fast_prov: str,
    is_empty_fn: Callable[[Sequence[Any], int], bool],
    is_unfinished_fn: Callable[[str], bool],
    coord_fn: Callable[[int, str], Tuple[int, int, str]],
) -> Tuple[List[Any], Optional[Tuple[Tuple[int, int, str], int, str]]]:
    copied = list(row)
    lemma = _extract_fast_target_lemma(copied, cols, is_empty_fn)
    if not lemma:
        return copied, None
    raw_trans = translations.get(lemma, "")
    trans_str = "" if raw_trans is None else str(raw_trans)
    if is_unfinished_fn(trans_str):
        return copied, None
    _pad_and_write_cell(copied, cols.col_word_dest, trans_str)
    eff_row_prov = getattr(raw_trans, "provenance", None) or fast_prov
    return copied, (coord_fn(r_idx, lemma), r_idx, eff_row_prov)


def apply_fast_translations_to_rows(
    data_rows: Sequence[Sequence[Any]],
    cols: LookupColumns,
    translations: Mapping[str, Any],
    fast_prov: str,
    is_empty_fn: Callable[[Sequence[Any], int], bool],
    is_unfinished_fn: Callable[[str], bool],
    coord_fn: Callable[[int, str], Tuple[int, int, str]],
) -> FastTranslationProjection:
    """Return copied rows with populated destination cells and separated provenance maps."""
    out_rows: List[List[Any]] = []
    coord_provs: Dict[Tuple[int, int, str], str] = {}
    row_provs: Dict[int, str] = {}
    for r_idx, row in enumerate(data_rows):
        copied, applied = _apply_single_fast_translation_row(
            row, r_idx, cols, translations, fast_prov, is_empty_fn, is_unfinished_fn, coord_fn
        )
        out_rows.append(copied)
        if applied is not None:
            coord_key, row_index, eff_prov = applied
            coord_provs[coord_key] = eff_prov
            row_provs[row_index] = eff_prov
    return FastTranslationProjection(
        rows=out_rows,
        coord_provenances=coord_provs,
        row_provenances=row_provs,
    )


def _resolve_role_or_default_col(
    headers: Sequence[str],
    role_fields: Mapping[str, str],
    role: str,
    fallback_header: str,
) -> int:
    col_name = role_fields.get(role) or fallback_header
    return _header_index(headers, col_name)


def resolve_enrichment_clear_columns(
    headers: Sequence[str],
    desk_columns: Mapping[str, str],
) -> List[int]:
    """Resolve column indices to clear when IntelliFiller enrichment is disabled."""
    role_fields = {role: field for field, role in desk_columns.items() if field in headers}
    candidates = (
        _resolve_role_or_default_col(headers, role_fields, "morphology", "WordSourceMorphologyAI"),
        _resolve_role_or_default_col(headers, role_fields, "ipa", "WordSourceIPA"),
    )
    return [idx for idx in candidates if idx != -1]


def _clear_row_cols(row: Sequence[Any], valid_cols: Sequence[int]) -> List[Any]:
    copied = list(row)
    for col_idx in valid_cols:
        if len(copied) > col_idx:
            copied[col_idx] = ""
    return copied


def clear_unfilled_enrichment_columns(
    data_rows: Sequence[Sequence[Any]],
    col_indices: Sequence[int],
    filled_row_indices: Set[int],
) -> List[List[Any]]:
    """Return copied rows with enrichment cells cleared for rows not pre-filled by WordFill."""
    valid_cols = [idx for idx in col_indices if idx >= 0]
    return [
        list(row) if r_idx in filled_row_indices else _clear_row_cols(row, valid_cols)
        for r_idx, row in enumerate(data_rows)
    ]


def plan_lookup_enrichment_and_persistence(
    run_intellifiller: bool,
    is_sqlite: bool,
) -> LookupPersistPlan:
    """Choose the single-save SQLite, TSV IntelliFiller, or standard lookup persistence plan."""
    if run_intellifiller and is_sqlite:
        return LookupPersistPlan(
            save_before_intellifiller=True,
            run_sqlite_intellifiller=True,
            run_tsv_intellifiller=False,
            clear_enrichment_cols=False,
            save_at_end=False,
        )
    if run_intellifiller:
        return LookupPersistPlan(
            save_before_intellifiller=False,
            run_sqlite_intellifiller=False,
            run_tsv_intellifiller=True,
            clear_enrichment_cols=False,
            save_at_end=True,
        )
    return LookupPersistPlan(
        save_before_intellifiller=False,
        run_sqlite_intellifiller=False,
        run_tsv_intellifiller=False,
        clear_enrichment_cols=True,
        save_at_end=True,
    )
