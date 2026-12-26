"""Single-owner persistence, validation, and reconciliation for exact Overview slot membership (D4 / A6)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from kardenwort_bundle_contracts import (
    BundleContractError,
    normalize_lemma_key,
    parse_strict_coord_int,
)

OVERVIEW_MEMBERS_MIGRATION = "20261226172703_overview_selection_members.sql"
OVERVIEW_PARENT_MIGRATIONS: FrozenSet[str] = frozenset({
    "20260907042302_overview_selections.sql",
    "20261128160500_overview_selections_sentence_index.sql",
})

SCHEMA_LEGACY_ABSENT = "legacy_absent"
SCHEMA_LEGACY_WHOLE_SLOT = "legacy_whole_slot"
SCHEMA_UPGRADED = "upgraded"

OverviewCoord = Tuple[int, int]
OverviewEntry = Union[Tuple[int, int], Tuple[int, int, str]]
OverviewSlotMap = Dict[OverviewCoord, Optional[FrozenSet[str]]]


class OverviewMembershipError(ValueError):
    """Structured fail-closed error for Overview membership schema, integrity, or identity faults."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


@dataclass(frozen=True)
class WordIdentityMoveContext:
    """Pre-mutation Overview state captured before updating a word's sentence, token, or lemma."""

    session_zid: str
    word_id: int
    old_coord: OverviewCoord
    new_coord: OverviewCoord
    old_norm_lemma: str
    new_norm_lemma: str
    src_had_parent: bool
    src_old_members: FrozenSet[str]
    dst_had_parent: bool
    dst_old_members: FrozenSet[str]
    was_selected: bool
    schema_state: str


# ---------------------------------------------------------------------------
# Pure Helpers
# ---------------------------------------------------------------------------
def has_partial_slots(slot_map: Mapping[OverviewCoord, Optional[FrozenSet[str]]]) -> bool:
    """Return True iff at least one selected slot holds a proper subset of constituents."""
    return any(members is not None for members in slot_map.values())


def has_lemma_collision(norm_lemmas: Sequence[str]) -> bool:
    """Return True iff a multi-constituent slot has blank or colliding normalized lemma keys."""
    if len(norm_lemmas) <= 1:
        return False
    if any(not key for key in norm_lemmas):
        return True
    return len(set(norm_lemmas)) != len(norm_lemmas)


def sort_overview_entry_key(entry: OverviewEntry) -> Tuple[int, int, str]:
    """Deterministic total sort key across mixed 2-tuple whole slots and 3-tuple partial members."""
    if len(entry) == 3:
        return (int(entry[0]), int(entry[1]), str(entry[2]))
    return (int(entry[0]), int(entry[1]), "")


def slot_map_to_entries(slot_map: Mapping[OverviewCoord, Optional[FrozenSet[str]]]) -> List[OverviewEntry]:
    """Convert canonical slot map to sorted 2-tuple (whole) and 3-tuple (partial) entries."""
    entries: List[OverviewEntry] = []
    for coord in sorted(slot_map):
        members = slot_map[coord]
        if members is None:
            entries.append((coord[0], coord[1]))
            continue
        for lemma_key in sorted(members):
            entries.append((coord[0], coord[1], lemma_key))
    return entries


def is_word_selected(
    slot_map: Mapping[OverviewCoord, Optional[FrozenSet[str]]],
    sentence_index: int,
    token_order: int,
    raw_lemma: Any,
) -> bool:
    """Check whether one specific word constituent is selected in the canonical Overview slot map."""
    coord = (int(sentence_index), int(token_order))
    if coord not in slot_map:
        return False
    members = slot_map[coord]
    if members is None:
        return True
    return normalize_lemma_key(raw_lemma) in members


def entry_matches_row(
    entries: AbstractSet[Any],
    sentence_index: int,
    token_order: int,
    raw_lemma: Optional[str] = None,
) -> bool:
    """Check whether a (s_idx, t_ord, raw_lemma) occurrence matches mixed whole/partial Overview entries."""
    coord = (int(sentence_index), int(token_order))
    if coord in entries:
        return True
    if raw_lemma is None:
        return False
    norm_lem = normalize_lemma_key(raw_lemma)
    return bool(norm_lem) and (coord[0], coord[1], norm_lem) in entries


def _parse_valid_coord(
    raw_s: Any,
    raw_t: Any,
    *,
    session_zid: str,
) -> OverviewCoord:
    try:
        s_idx = parse_strict_coord_int(raw_s, minimum=0, label="sentence_index", session_zid=session_zid)
        t_ord = parse_strict_coord_int(raw_t, minimum=0, label="token_order", session_zid=session_zid)
    except BundleContractError as err:
        raise OverviewMembershipError(err.error_code, err.message) from err
    return (s_idx, t_ord)


def _group_incoming_overview_entries(
    entries: Sequence[Any],
    *,
    session_zid: str,
) -> Tuple[Set[OverviewCoord], Dict[OverviewCoord, Set[str]]]:
    whole_coords: Set[OverviewCoord] = set()
    partial_by_coord: Dict[OverviewCoord, Set[str]] = {}
    for item in entries:
        coord = _parse_valid_coord(item[0], item[1], session_zid=session_zid)
        if len(item) == 2:
            whole_coords.add(coord)
            continue
        if len(item) == 3:
            norm_lem = normalize_lemma_key(item[2])
            if not norm_lem:
                raise OverviewMembershipError(
                    "INVALID_PAYLOAD",
                    f"Overview member at {coord} requires a non-empty target_lemma for '{session_zid}'.",
                )
            partial_by_coord.setdefault(coord, set()).add(norm_lem)
            continue
        raise OverviewMembershipError(
            "INVALID_PAYLOAD",
            f"Invalid overview selection entry shape {item!r} for '{session_zid}'.",
        )
    if whole_coords & set(partial_by_coord):
        raise OverviewMembershipError(
            "INVALID_PAYLOAD",
            f"Conflicting whole and partial overview entries for '{session_zid}'.",
        )
    return whole_coords, partial_by_coord


# ---------------------------------------------------------------------------
# Schema Mode Inspection (Legacy Read-Only vs Upgraded vs Damaged)
# ---------------------------------------------------------------------------
def _existing_schema_tables(conn: Any) -> Set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('_migrations', 'overview_selections', 'overview_selection_members');"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _applied_overview_migrations(conn: Any, has_mig_tbl: bool) -> Set[str]:
    if not has_mig_tbl:
        return set()
    names = (OVERVIEW_MEMBERS_MIGRATION, *sorted(OVERVIEW_PARENT_MIGRATIONS))
    placeholders = ",".join("?" for _ in names)
    rows = conn.execute(
        f"SELECT filename FROM _migrations WHERE filename IN ({placeholders});",
        names,
    ).fetchall()
    return {str(r[0]) for r in rows}


def _parent_table_columns(conn: Any, has_parent_tbl: bool) -> Set[str]:
    if not has_parent_tbl:
        return set()
    rows = conn.execute("PRAGMA table_info(overview_selections);").fetchall()
    return {str(r[1]) for r in rows}


def _validate_upgraded_schema(
    has_parent: bool,
    has_members: bool,
    parent_cols: Set[str],
) -> str:
    if not (has_parent and has_members and "member_count" in parent_cols and "sentence_index" in parent_cols):
        raise OverviewMembershipError(
            "INVALID_STATE",
            "Upgraded overview membership schema is missing required tables or columns.",
        )
    return SCHEMA_UPGRADED


def _is_raw_upgraded_without_migrations(
    has_mig_tbl: bool,
    has_parent: bool,
    has_members: bool,
    parent_cols: Set[str],
) -> bool:
    if has_mig_tbl or not (has_parent and has_members):
        return False
    return "member_count" in parent_cols and "sentence_index" in parent_cols


def _check_unrecorded_upgrade_mismatch(
    has_mig_tbl: bool,
    has_parent: bool,
    has_members: bool,
    has_count: bool,
) -> None:
    if has_mig_tbl and (has_members or has_count):
        raise OverviewMembershipError(
            "INVALID_STATE",
            "Overview membership schema objects exist without matching _migrations record.",
        )
    if has_members != has_count or (has_members and not has_parent):
        raise OverviewMembershipError(
            "INVALID_STATE",
            "Partial or inconsistent overview membership schema detected.",
        )


def _validate_pre_upgrade_schema(
    *,
    has_mig_tbl: bool,
    has_parent_mig: bool,
    has_parent: bool,
    has_members: bool,
    parent_cols: Set[str],
) -> str:
    has_count = "member_count" in parent_cols
    _check_unrecorded_upgrade_mismatch(has_mig_tbl, has_parent, has_members, has_count)
    if _is_raw_upgraded_without_migrations(has_mig_tbl, has_parent, has_members, parent_cols):
        return SCHEMA_UPGRADED
    if has_parent_mig and not has_parent:
        raise OverviewMembershipError(
            "INVALID_STATE",
            "Required table overview_selections is missing from migrated database.",
        )
    return SCHEMA_LEGACY_WHOLE_SLOT if has_parent else SCHEMA_LEGACY_ABSENT


def inspect_overview_schema_state(conn: Any) -> str:
    """Classify schema as upgraded, genuine pre-upgrade legacy, or fail-closed INVALID_STATE."""
    tables = _existing_schema_tables(conn)
    has_mig_tbl = "_migrations" in tables
    has_parent = "overview_selections" in tables
    has_members = "overview_selection_members" in tables
    applied = _applied_overview_migrations(conn, has_mig_tbl)
    parent_cols = _parent_table_columns(conn, has_parent)
    if OVERVIEW_MEMBERS_MIGRATION in applied:
        return _validate_upgraded_schema(has_parent, has_members, parent_cols)
    return _validate_pre_upgrade_schema(
        has_mig_tbl=has_mig_tbl,
        has_parent_mig=bool(applied & OVERVIEW_PARENT_MIGRATIONS),
        has_parent=has_parent,
        has_members=has_members,
        parent_cols=parent_cols,
    )


def require_upgraded_schema_for_write(conn: Any) -> None:
    """Require an intact upgraded overview membership schema before writing."""
    state = inspect_overview_schema_state(conn)
    if state != SCHEMA_UPGRADED:
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Overview membership write requires upgraded schema, found '{state}'.",
        )


# ---------------------------------------------------------------------------
# Batched Reads & Integrity Validation (O(1) Queries Per Session)
# ---------------------------------------------------------------------------
def _load_words_by_coord(conn: Any, session_zid: str) -> Dict[OverviewCoord, List[str]]:
    rows = conn.execute(
        "SELECT sentence_index, token_order, lemma FROM words "
        "WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC, id ASC;",
        (session_zid,),
    ).fetchall()
    grouped: Dict[OverviewCoord, List[str]] = {}
    for row in rows:
        coord = (int(row[0]), int(row[1]))
        grouped.setdefault(coord, []).append(normalize_lemma_key(row[2]))
    return grouped


def _build_legacy_by_token(words_by_coord: Mapping[OverviewCoord, Sequence[str]]) -> Dict[int, List[int]]:
    by_token: Dict[int, List[int]] = {}
    for s_idx, t_ord in words_by_coord:
        by_token.setdefault(t_ord, []).append(s_idx)
    return by_token


def _resolve_legacy_whole_coord(
    coord: OverviewCoord,
    words_by_coord: Mapping[OverviewCoord, Sequence[str]],
    by_token: Mapping[int, Sequence[int]],
) -> OverviewCoord:
    s_idx, t_ord = coord
    if coord in words_by_coord or s_idx != 1:
        return coord
    candidates = by_token.get(t_ord, ())
    if len(candidates) == 1:
        return (candidates[0], t_ord)
    return coord


def _read_legacy_whole_slots(conn: Any, session_zid: str) -> OverviewSlotMap:
    rows = conn.execute(
        "SELECT sentence_index, token_order FROM overview_selections "
        "WHERE session_zid = ? AND selected = 1 ORDER BY sentence_index ASC, token_order ASC;",
        (session_zid,),
    ).fetchall()
    if not rows:
        return {}
    words_by_coord = _load_words_by_coord(conn, session_zid)
    by_token = _build_legacy_by_token(words_by_coord)
    result: OverviewSlotMap = {}
    for row in rows:
        eff = _resolve_legacy_whole_coord((int(row[0]), int(row[1])), words_by_coord, by_token)
        result[eff] = None
    return result


def _load_upgraded_parents_and_details(
    conn: Any,
    session_zid: str,
) -> Tuple[Dict[OverviewCoord, Tuple[int, Any]], List[Any]]:
    parent_rows = conn.execute(
        "SELECT sentence_index, token_order, selected, member_count FROM overview_selections "
        "WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC;",
        (session_zid,),
    ).fetchall()
    detail_rows = conn.execute(
        "SELECT sentence_index, token_order, target_lemma FROM overview_selection_members "
        "WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC, target_lemma ASC;",
        (session_zid,),
    ).fetchall()
    parents = {(int(r[0]), int(r[1])): (int(r[2]), r[3]) for r in parent_rows}
    return parents, list(detail_rows)


def _validate_detail_lemma(session_zid: str, coord: OverviewCoord, raw_lemma: Any) -> str:
    if not isinstance(raw_lemma, str) or not raw_lemma or raw_lemma != normalize_lemma_key(raw_lemma):
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Corrupt overview_selection_members target_lemma {raw_lemma!r} at {coord} for '{session_zid}'.",
        )
    return raw_lemma


def _group_validated_details(
    session_zid: str,
    parents: Mapping[OverviewCoord, Tuple[int, Any]],
    detail_rows: Sequence[Any],
) -> Dict[OverviewCoord, List[str]]:
    grouped: Dict[OverviewCoord, List[str]] = {}
    for row in detail_rows:
        coord = (int(row[0]), int(row[1]))
        if coord not in parents:
            raise OverviewMembershipError(
                "INVALID_STATE",
                f"Orphan overview_selection_members row without parent at {coord} for '{session_zid}'.",
            )
        if parents[coord][0] == 0:
            continue
        lemma_key = _validate_detail_lemma(session_zid, coord, row[2])
        grouped.setdefault(coord, []).append(lemma_key)
    return grouped


def _validate_partial_slot_members(
    session_zid: str,
    coord: OverviewCoord,
    mem_count: int,
    coord_details: Sequence[str],
    live_lemmas: Sequence[str],
) -> FrozenSet[str]:
    if mem_count >= len(live_lemmas):
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Partial overview member_count {mem_count} must be strictly less than "
            f"{len(live_lemmas)} live constituent(s) at {coord} for '{session_zid}'.",
        )
    if has_lemma_collision(live_lemmas):
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Normalization collision at partial overview slot {coord} for '{session_zid}'.",
        )
    detail_set = frozenset(coord_details)
    if not detail_set.issubset(set(live_lemmas)):
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Overview member references nonexistent constituent at {coord} for '{session_zid}'.",
        )
    return detail_set


def _validate_member_count_int(session_zid: str, coord: OverviewCoord, mem_count: Any) -> int:
    if isinstance(mem_count, bool) or not isinstance(mem_count, int) or mem_count < 0:
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Invalid overview member_count {mem_count!r} at {coord} for '{session_zid}'.",
        )
    return mem_count


def _resolve_upgraded_selected_slot(
    session_zid: str,
    coord: OverviewCoord,
    raw_mem_count: Any,
    coord_details: Sequence[str],
    words_by_coord: Mapping[OverviewCoord, Sequence[str]],
    by_token: Mapping[int, Sequence[int]],
) -> Tuple[OverviewCoord, Optional[FrozenSet[str]]]:
    mem_count = _validate_member_count_int(session_zid, coord, raw_mem_count)
    if len(coord_details) != mem_count:
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Overview member detail count mismatch at {coord} for '{session_zid}': "
            f"expected {mem_count}, found {len(coord_details)}.",
        )
    if mem_count == 0:
        return _resolve_legacy_whole_coord(coord, words_by_coord, by_token), None
    members = _validate_partial_slot_members(
        session_zid, coord, mem_count, coord_details, words_by_coord.get(coord, ())
    )
    return coord, members


def _validate_parent_selected_flag(session_zid: str, coord: OverviewCoord, sel_val: Any) -> int:
    if isinstance(sel_val, bool) or sel_val not in (0, 1):
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Invalid overview_selections.selected value {sel_val!r} at {coord} for '{session_zid}'.",
        )
    return int(sel_val)


def read_session_overview_membership(conn: Any, session_zid: str) -> OverviewSlotMap:
    """Batch-read and validate exact Overview membership for a session in O(1) SQL queries."""
    state = inspect_overview_schema_state(conn)
    if state == SCHEMA_LEGACY_ABSENT:
        return {}
    if state == SCHEMA_LEGACY_WHOLE_SLOT:
        return _read_legacy_whole_slots(conn, session_zid)

    parents, detail_rows = _load_upgraded_parents_and_details(conn, session_zid)
    details_by_coord = _group_validated_details(session_zid, parents, detail_rows)
    has_selected = any(_validate_parent_selected_flag(session_zid, c, v[0]) == 1 for c, v in parents.items())
    if not has_selected:
        return {}
    words_by_coord = _load_words_by_coord(conn, session_zid)
    by_token = _build_legacy_by_token(words_by_coord)
    result: OverviewSlotMap = {}
    for coord, (sel_val, mem_count) in parents.items():
        if sel_val == 0:
            continue
        eff_coord, members = _resolve_upgraded_selected_slot(
            session_zid, coord, mem_count, details_by_coord.get(coord, ()), words_by_coord, by_token
        )
        result[eff_coord] = members
    return result


def read_session_overview_coords(conn: Any, session_zid: str) -> Set[OverviewCoord]:
    """Pair-summary reader returning only selected (sentence_index, token_order) coordinates."""
    return set(read_session_overview_membership(conn, session_zid).keys())


def read_session_overview_entries(conn: Any, session_zid: str) -> List[OverviewEntry]:
    """Return sorted exact Overview entries (2-tuples for whole slots, 3-tuples for partial members)."""
    return slot_map_to_entries(read_session_overview_membership(conn, session_zid))


def _build_upgraded_fingerprint_rows(
    slot_map: Mapping[OverviewCoord, Optional[FrozenSet[str]]],
) -> Tuple[List[List[Any]], List[List[Any]]]:
    ov_rows: List[List[Any]] = []
    member_rows: List[List[Any]] = []
    for coord in sorted(slot_map):
        members = slot_map[coord]
        mem_count = 0 if members is None else len(members)
        ov_rows.append([coord[0], coord[1], 1, mem_count])
        if members is not None:
            member_rows.extend([coord[0], coord[1], lemma_key] for lemma_key in sorted(members))
    return ov_rows, member_rows


def collect_overview_fingerprint_rows(
    conn: Any,
    session_zid: str,
) -> Tuple[List[List[Any]], List[List[Any]]]:
    """Collect ordered overview parent and member rows for project synthesis input fingerprinting."""
    state = inspect_overview_schema_state(conn)
    if state == SCHEMA_LEGACY_ABSENT:
        return [], []
    if state == SCHEMA_LEGACY_WHOLE_SLOT:
        rows = conn.execute(
            "SELECT sentence_index, token_order, selected FROM overview_selections "
            "WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC;",
            (session_zid,),
        ).fetchall()
        return [[int(r[0]), int(r[1]), int(r[2])] for r in rows], []
    return _build_upgraded_fingerprint_rows(read_session_overview_membership(conn, session_zid))


# ---------------------------------------------------------------------------
# Single-Slot Inspection & Canonical Reconciliation (Zero INSERT OR REPLACE)
# ---------------------------------------------------------------------------
def _load_slot_live_lemmas(conn: Any, session_zid: str, s_idx: int, t_ord: int) -> List[str]:
    rows = conn.execute(
        "SELECT lemma FROM words WHERE session_zid = ? AND sentence_index = ? AND token_order = ? "
        "ORDER BY id ASC;",
        (session_zid, int(s_idx), int(t_ord)),
    ).fetchall()
    return [normalize_lemma_key(r[0]) for r in rows]


def _read_single_slot_state(
    conn: Any,
    session_zid: str,
    s_idx: int,
    t_ord: int,
    live_lemmas: Sequence[str],
) -> Tuple[bool, Set[str]]:
    coord = (int(s_idx), int(t_ord))
    parent = conn.execute(
        "SELECT selected, member_count FROM overview_selections "
        "WHERE session_zid = ? AND sentence_index = ? AND token_order = ?;",
        (session_zid, coord[0], coord[1]),
    ).fetchone()
    detail_rows = conn.execute(
        "SELECT target_lemma FROM overview_selection_members "
        "WHERE session_zid = ? AND sentence_index = ? AND token_order = ? ORDER BY target_lemma ASC;",
        (session_zid, coord[0], coord[1]),
    ).fetchall()
    if parent is None:
        if detail_rows:
            raise OverviewMembershipError(
                "INVALID_STATE",
                f"Orphan overview_selection_members row without parent at {coord} for '{session_zid}'.",
            )
        return False, set()
    sel_val = _validate_parent_selected_flag(session_zid, coord, parent[0])
    if sel_val == 0:
        return True, set()
    mem_count = _validate_member_count_int(session_zid, coord, parent[1])
    details = [_validate_detail_lemma(session_zid, coord, r[0]) for r in detail_rows]
    if len(details) != mem_count:
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Overview member detail count mismatch at {coord} for '{session_zid}': "
            f"expected {mem_count}, found {len(details)}.",
        )
    if mem_count == 0:
        return True, set(live_lemmas)
    return True, set(_validate_partial_slot_members(session_zid, coord, mem_count, details, live_lemmas))


def _upsert_parent_slot(
    conn: Any,
    session_zid: str,
    s_idx: int,
    t_ord: int,
    selected: int,
    member_count: int,
) -> int:
    cursor = conn.execute(
        "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected, member_count) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(session_zid, sentence_index, token_order) DO UPDATE SET "
        "selected = excluded.selected, member_count = excluded.member_count;",
        (session_zid, int(s_idx), int(t_ord), int(selected), int(member_count)),
    )
    return int(cursor.rowcount or 0)


def _clear_slot_details(conn: Any, session_zid: str, s_idx: int, t_ord: int) -> None:
    conn.execute(
        "DELETE FROM overview_selection_members "
        "WHERE session_zid = ? AND sentence_index = ? AND token_order = ?;",
        (session_zid, int(s_idx), int(t_ord)),
    )


def _replace_slot_details(
    conn: Any,
    session_zid: str,
    s_idx: int,
    t_ord: int,
    sorted_members: Sequence[str],
) -> None:
    _clear_slot_details(conn, session_zid, s_idx, t_ord)
    if sorted_members:
        conn.executemany(
            "INSERT INTO overview_selection_members (session_zid, sentence_index, token_order, target_lemma) "
            "VALUES (?, ?, ?, ?);",
            [(session_zid, int(s_idx), int(t_ord), lemma_key) for lemma_key in sorted_members],
        )


def _delete_slot_parent(conn: Any, session_zid: str, s_idx: int, t_ord: int) -> int:
    cursor = conn.execute(
        "DELETE FROM overview_selections "
        "WHERE session_zid = ? AND sentence_index = ? AND token_order = ?;",
        (session_zid, int(s_idx), int(t_ord)),
    )
    return int(cursor.rowcount or 0)


def _reconcile_empty_intended(
    conn: Any,
    session_zid: str,
    s_idx: int,
    t_ord: int,
    *,
    upsert_when_empty: bool,
    delete_when_empty: bool,
    had_parent: bool,
) -> int:
    _clear_slot_details(conn, session_zid, s_idx, t_ord)
    if delete_when_empty:
        return _delete_slot_parent(conn, session_zid, s_idx, t_ord)
    if upsert_when_empty or had_parent:
        return _upsert_parent_slot(conn, session_zid, s_idx, t_ord, 0, 0)
    return 0


def reconcile_slot_membership(
    conn: Any,
    session_zid: str,
    s_idx: int,
    t_ord: int,
    intended_members: AbstractSet[str],
    *,
    upsert_when_empty: bool = False,
    delete_when_empty: bool = False,
    had_parent: bool = True,
) -> int:
    """Atomically reconcile overview_selections.selected, member_count, and detail rows for one slot."""
    require_upgraded_schema_for_write(conn)
    live_lemmas = _load_slot_live_lemmas(conn, session_zid, s_idx, t_ord)
    if not live_lemmas:
        return _delete_slot_parent(conn, session_zid, s_idx, t_ord)

    norm_intended = {normalize_lemma_key(m) for m in intended_members}
    if not norm_intended:
        return _reconcile_empty_intended(
            conn, session_zid, s_idx, t_ord,
            upsert_when_empty=upsert_when_empty,
            delete_when_empty=delete_when_empty,
            had_parent=had_parent,
        )

    live_set = set(live_lemmas)
    if not norm_intended.issubset(live_set):
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Overview intended members {sorted(norm_intended)} missing from live slot ({s_idx}, {t_ord}).",
        )
    if norm_intended == live_set:
        _clear_slot_details(conn, session_zid, s_idx, t_ord)
        return _upsert_parent_slot(conn, session_zid, s_idx, t_ord, 1, 0)

    if has_lemma_collision(live_lemmas):
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Normalization collision at overview slot ({s_idx}, {t_ord}) in '{session_zid}'.",
        )
    sorted_members = sorted(norm_intended)
    rc = _upsert_parent_slot(conn, session_zid, s_idx, t_ord, 1, len(sorted_members))
    _replace_slot_details(conn, session_zid, s_idx, t_ord, sorted_members)
    return rc


def toggle_overview_member(
    conn: Any,
    session_zid: str,
    s_idx: int,
    t_ord: int,
    target_lemma: Optional[str],
    selected: bool,
) -> bool:
    """Toggle one constituent (or whole slot when target_lemma is None) with canonical reconciliation."""
    require_upgraded_schema_for_write(conn)
    live_lemmas = _load_slot_live_lemmas(conn, session_zid, s_idx, t_ord)
    if not live_lemmas:
        return False
    if has_lemma_collision(live_lemmas):
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Normalization collision at overview slot ({s_idx}, {t_ord}) in '{session_zid}'.",
        )
    had_parent, s_old = _read_single_slot_state(conn, session_zid, s_idx, t_ord, live_lemmas)
    if target_lemma is None:
        s_new: Set[str] = set(live_lemmas) if selected else set()
    else:
        norm_key = normalize_lemma_key(target_lemma)
        if norm_key not in set(live_lemmas):
            return False
        s_new = (s_old | {norm_key}) if selected else (s_old - {norm_key})
    rc = reconcile_slot_membership(
        conn, session_zid, s_idx, t_ord, s_new, upsert_when_empty=True, had_parent=had_parent
    )
    return rc > 0


# ---------------------------------------------------------------------------
# Word Mutation Hooks (Insert, Delete, Restore, Rename, Move, Plan, Legacy 0->1)
# ---------------------------------------------------------------------------
def check_slot_no_collision(
    conn: Any,
    session_zid: str,
    s_idx: int,
    t_ord: int,
    incoming_lemmas: Sequence[Any],
    *,
    exclude_word_id: Optional[int] = None,
) -> None:
    """Reject normalization collisions at (session_zid, s_idx, t_ord) before mutating words."""
    if exclude_word_id is None:
        rows = conn.execute(
            "SELECT lemma FROM words WHERE session_zid = ? AND sentence_index = ? AND token_order = ?;",
            (session_zid, int(s_idx), int(t_ord)),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT lemma FROM words WHERE session_zid = ? AND sentence_index = ? AND token_order = ? "
            "AND id != ?;",
            (session_zid, int(s_idx), int(t_ord), int(exclude_word_id)),
        ).fetchall()
    combined = [normalize_lemma_key(r[0]) for r in rows] + [normalize_lemma_key(lem) for lem in incoming_lemmas]
    if has_lemma_collision(combined):
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Normalization collision at occurrence ({s_idx}, {t_ord}) in session '{session_zid}'.",
        )


def capture_slots_before_word_mutation(
    conn: Any,
    session_zid: str,
    coords: Iterable[OverviewCoord],
) -> Dict[OverviewCoord, Tuple[bool, Set[str]]]:
    """Capture exact pre-mutation Overview slot states S_old BEFORE modifying words."""
    state = inspect_overview_schema_state(conn)
    if state != SCHEMA_UPGRADED:
        return {}
    captured: Dict[OverviewCoord, Tuple[bool, Set[str]]] = {}
    for coord in sorted({(int(c[0]), int(c[1])) for c in coords}):
        live_lemmas = _load_slot_live_lemmas(conn, session_zid, coord[0], coord[1])
        captured[coord] = _read_single_slot_state(conn, session_zid, coord[0], coord[1], live_lemmas)
    return captured


def _group_deleted_lemmas_by_coord(
    deleted_records: Sequence[Mapping[str, Any]],
) -> Dict[OverviewCoord, Set[str]]:
    by_coord: Dict[OverviewCoord, Set[str]] = {}
    for rec in deleted_records:
        coord = (int(rec["sentence_index"]), int(rec["token_order"]))
        by_coord.setdefault(coord, set()).add(normalize_lemma_key(rec.get("lemma")))
    return by_coord


def reconcile_after_word_deletions(
    conn: Any,
    session_zid: str,
    deleted_records: Sequence[Mapping[str, Any]],
    pre_states: Mapping[OverviewCoord, Tuple[bool, Set[str]]],
) -> Set[Tuple[int, int, str]]:
    """Reconcile affected Overview slots after word deletion; return exact deleted selected triples."""
    if not deleted_records or not pre_states:
        return set()
    by_coord = _group_deleted_lemmas_by_coord(deleted_records)
    selected_deleted: Set[Tuple[int, int, str]] = set()
    for coord in sorted(by_coord):
        had_parent, s_old = pre_states.get(coord, (False, set()))
        removed_set = by_coord[coord]
        selected_deleted.update((coord[0], coord[1], lem) for lem in (removed_set & s_old))
        if not had_parent:
            continue
        live_after = set(_load_slot_live_lemmas(conn, session_zid, coord[0], coord[1]))
        reconcile_slot_membership(
            conn, session_zid, coord[0], coord[1], (s_old - removed_set) & live_after,
            upsert_when_empty=False, delete_when_empty=False, had_parent=True,
        )
    return selected_deleted


def reconcile_after_word_restores(
    conn: Any,
    session_zid: str,
    restored_records: Sequence[Mapping[str, Any]],
    pre_states: Mapping[OverviewCoord, Tuple[bool, Set[str]]],
) -> None:
    """Reconcile affected Overview slots after Undo restore without widening surviving siblings."""
    if not restored_records:
        return
    added_sel_by_coord: Dict[OverviewCoord, Set[str]] = {}
    touched_coords: Set[OverviewCoord] = set()
    for rec in restored_records:
        coord = (int(rec["sentence_index"]), int(rec["token_order"]))
        touched_coords.add(coord)
        if rec.get("_overview_selected") is True:
            added_sel_by_coord.setdefault(coord, set()).add(normalize_lemma_key(rec.get("lemma")))
    for coord in sorted(touched_coords):
        had_parent, s_pre = pre_states.get(coord, (False, set()))
        s_new = set(s_pre) | added_sel_by_coord.get(coord, set())
        if not s_new and not had_parent:
            continue
        reconcile_slot_membership(
            conn, session_zid, coord[0], coord[1], s_new,
            upsert_when_empty=False, delete_when_empty=False, had_parent=had_parent,
        )


def reconcile_after_word_inserts(
    conn: Any,
    session_zid: str,
    inserted_coords: Iterable[OverviewCoord],
    pre_states: Mapping[OverviewCoord, Tuple[bool, Set[str]]],
) -> None:
    """Preserve exact S_pre on slots receiving newly inserted siblings so selection never widens."""
    if not pre_states:
        return
    for coord in sorted({(int(c[0]), int(c[1])) for c in inserted_coords}):
        had_parent, s_pre = pre_states.get(coord, (False, set()))
        if not s_pre:
            continue
        reconcile_slot_membership(
            conn, session_zid, coord[0], coord[1], s_pre,
            upsert_when_empty=False, delete_when_empty=False, had_parent=had_parent,
        )


def _resolve_updated_identity(
    row: Any,
    new_sentence_index: Optional[int],
    new_token_order: Optional[int],
    new_lemma: Optional[str],
) -> Tuple[OverviewCoord, OverviewCoord, str, str]:
    old_coord = (int(row[1]), int(row[2]))
    old_norm = normalize_lemma_key(row[3])
    eff_s = old_coord[0] if new_sentence_index is None else int(new_sentence_index)
    eff_t = old_coord[1] if new_token_order is None else int(new_token_order)
    new_norm = old_norm if new_lemma is None else normalize_lemma_key(new_lemma)
    return old_coord, (eff_s, eff_t), old_norm, new_norm


def prepare_word_identity_change(
    conn: Any,
    word_id: int,
    *,
    new_sentence_index: Optional[int] = None,
    new_token_order: Optional[int] = None,
    new_lemma: Optional[str] = None,
) -> Optional[WordIdentityMoveContext]:
    """Validate destination collision and capture S_old BEFORE updating a word's identity columns."""
    row = conn.execute(
        "SELECT session_zid, sentence_index, token_order, lemma FROM words WHERE id = ?;",
        (int(word_id),),
    ).fetchone()
    if row is None:
        return None
    session_zid = str(row[0])
    old_coord, new_coord, old_norm, new_norm = _resolve_updated_identity(
        row, new_sentence_index, new_token_order, new_lemma
    )
    if new_coord == old_coord and new_norm == old_norm:
        return None
    check_slot_no_collision(conn, session_zid, new_coord[0], new_coord[1], [new_norm], exclude_word_id=int(word_id))
    schema_state = inspect_overview_schema_state(conn)
    if schema_state != SCHEMA_UPGRADED:
        return None
    captured = capture_slots_before_word_mutation(conn, session_zid, (old_coord, new_coord))
    src_had, src_old = captured.get(old_coord, (False, set()))
    dst_had, dst_old = captured.get(new_coord, (False, set()))
    return WordIdentityMoveContext(
        session_zid=session_zid,
        word_id=int(word_id),
        old_coord=old_coord,
        new_coord=new_coord,
        old_norm_lemma=old_norm,
        new_norm_lemma=new_norm,
        src_had_parent=src_had,
        src_old_members=frozenset(src_old),
        dst_had_parent=dst_had,
        dst_old_members=frozenset(dst_old),
        was_selected=(old_norm in src_old),
        schema_state=schema_state,
    )


def _finalize_same_slot_rename(conn: Any, ctx: WordIdentityMoveContext) -> None:
    if not ctx.src_had_parent:
        return
    s_new = set(ctx.src_old_members)
    if ctx.was_selected:
        s_new.discard(ctx.old_norm_lemma)
        s_new.add(ctx.new_norm_lemma)
    reconcile_slot_membership(
        conn, ctx.session_zid, ctx.old_coord[0], ctx.old_coord[1], s_new, had_parent=True
    )


def _finalize_cross_slot_move(conn: Any, ctx: WordIdentityMoveContext) -> None:
    if ctx.src_had_parent:
        s_src = set(ctx.src_old_members) - {ctx.old_norm_lemma}
        reconcile_slot_membership(
            conn, ctx.session_zid, ctx.old_coord[0], ctx.old_coord[1], s_src, had_parent=True
        )
    if not (ctx.was_selected or ctx.dst_had_parent):
        return
    s_dst = set(ctx.dst_old_members)
    if ctx.was_selected:
        s_dst.add(ctx.new_norm_lemma)
    reconcile_slot_membership(
        conn, ctx.session_zid, ctx.new_coord[0], ctx.new_coord[1], s_dst, had_parent=ctx.dst_had_parent
    )


def finalize_word_identity_change(conn: Any, ctx: Optional[WordIdentityMoveContext]) -> None:
    """Reconcile source and destination Overview slots AFTER updating a word's identity columns."""
    if ctx is None or ctx.schema_state != SCHEMA_UPGRADED:
        return
    if ctx.old_coord == ctx.new_coord:
        _finalize_same_slot_rename(conn, ctx)
        return
    _finalize_cross_slot_move(conn, ctx)


def _insert_whole_slots_raw(
    conn: Any,
    session_zid: str,
    whole_coords: Sequence[OverviewCoord],
    schema_state: str,
) -> None:
    if not whole_coords:
        return
    if schema_state == SCHEMA_UPGRADED:
        conn.executemany(
            "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected, member_count) "
            "VALUES (?, ?, ?, 1, 0);",
            [(session_zid, s_idx, t_ord) for s_idx, t_ord in whole_coords],
        )
        return
    conn.executemany(
        "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected) "
        "VALUES (?, ?, ?, 1);",
        [(session_zid, s_idx, t_ord) for s_idx, t_ord in whole_coords],
    )


def insert_overview_selections(
    conn: Any,
    session_zid: str,
    entries: Sequence[Any],
    *,
    require_table: bool = False,
) -> None:
    """Insert whole-slot (2-tuple) and exact partial-member (3-tuple) Overview selections in caller tx."""
    if not entries:
        return
    state = inspect_overview_schema_state(conn)
    if state == SCHEMA_LEGACY_ABSENT:
        if require_table:
            raise OverviewMembershipError(
                "INVALID_STATE",
                "overview_selections table is missing during transactional import.",
            )
        return
    whole_coords, partial_by_coord = _group_incoming_overview_entries(entries, session_zid=session_zid)
    if partial_by_coord and state != SCHEMA_UPGRADED:
        raise OverviewMembershipError(
            "INVALID_STATE",
            "Partial overview selections require upgraded overview_selection_members schema.",
        )
    _insert_whole_slots_raw(conn, session_zid, sorted(whole_coords), state)
    for coord in sorted(partial_by_coord):
        reconcile_slot_membership(
            conn, session_zid, coord[0], coord[1], partial_by_coord[coord], had_parent=False
        )


def delete_sentence_overview_selections(conn: Any, session_zid: str, sentence_index: int) -> None:
    """Delete Overview selections (and cascaded details) for one deleted sentence."""
    state = inspect_overview_schema_state(conn)
    if state == SCHEMA_LEGACY_ABSENT:
        return
    conn.execute(
        "DELETE FROM overview_selections WHERE session_zid = ? AND sentence_index = ?;",
        (session_zid, int(sentence_index)),
    )


def apply_persistence_plan_overview(conn: Any, plan: Any) -> None:
    """Apply PersistencePlan overview clears, deletions, and sparse reconciliations atomically."""
    state = inspect_overview_schema_state(conn)
    if state == SCHEMA_LEGACY_ABSENT:
        return
    if plan.clear_all_overview:
        conn.execute("DELETE FROM overview_selections WHERE session_zid = ?;", (plan.session_zid,))
        return
    if plan.overview_coords_to_delete:
        conn.executemany(
            "DELETE FROM overview_selections "
            "WHERE session_zid = ? AND sentence_index = ? AND token_order = ?;",
            [(plan.session_zid, s_idx, t_ord) for s_idx, t_ord in plan.overview_coords_to_delete],
        )
    to_reconcile = getattr(plan, "overview_slots_to_reconcile", ()) or ()
    for s_idx, t_ord, members in to_reconcile:
        reconcile_slot_membership(
            conn, plan.session_zid, int(s_idx), int(t_ord), set(members), had_parent=True
        )


def _assert_no_zero_index_overview_conflict(conn: Any, session_zid: str) -> bool:
    zero_orders = {
        int(r[0])
        for r in conn.execute(
            "SELECT token_order FROM overview_selections WHERE session_zid = ? AND sentence_index = 0;",
            (session_zid,),
        ).fetchall()
    }
    if not zero_orders:
        return False
    one_orders = {
        int(r[0])
        for r in conn.execute(
            "SELECT token_order FROM overview_selections WHERE session_zid = ? AND sentence_index = 1;",
            (session_zid,),
        ).fetchall()
    }
    if zero_orders & one_orders:
        raise OverviewMembershipError(
            "INVALID_STATE",
            f"Conflicting overview_selections destination at sentence_index=1 for session '{session_zid}'.",
        )
    return True


def promote_legacy_zero_index_overview(conn: Any, session_zid: str) -> None:
    """Promote sentence_index 0->1 parent first, copy details second, and delete parent 0 last."""
    state = inspect_overview_schema_state(conn)
    if state == SCHEMA_LEGACY_ABSENT:
        return
    if not _assert_no_zero_index_overview_conflict(conn, session_zid):
        return
    if state == SCHEMA_UPGRADED:
        read_session_overview_membership(conn, session_zid)
        conn.execute(
            "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected, member_count) "
            "SELECT session_zid, 1, token_order, selected, member_count FROM overview_selections "
            "WHERE session_zid = ? AND sentence_index = 0;",
            (session_zid,),
        )
        conn.execute(
            "INSERT INTO overview_selection_members (session_zid, sentence_index, token_order, target_lemma) "
            "SELECT session_zid, 1, token_order, target_lemma FROM overview_selection_members "
            "WHERE session_zid = ? AND sentence_index = 0;",
            (session_zid,),
        )
        conn.execute(
            "DELETE FROM overview_selections WHERE session_zid = ? AND sentence_index = 0;",
            (session_zid,),
        )
        return
    conn.execute(
        "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected) "
        "SELECT session_zid, 1, token_order, selected FROM overview_selections "
        "WHERE session_zid = ? AND sentence_index = 0;",
        (session_zid,),
    )
    conn.execute(
        "DELETE FROM overview_selections WHERE session_zid = ? AND sentence_index = 0;",
        (session_zid,),
    )
