"""Pure domain contracts for admin batch scopes, session filters, and project hierarchies."""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple


ADMIN_MEMBERSHIP_HEADER = "X-Admin-Membership-Fingerprint"
MAX_ADMIN_MEMBERSHIP_HEADER_LEN = 4096
_MEMBERSHIP_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_MEMBERSHIP_B64_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_FINGERPRINT_STREAM_CHUNK = 2048
_SYNTH_LANG_RE = re.compile(r"^[a-z]{2,16}(?:-[a-z0-9]{2,8})?$")
MAX_PROJECT_HIERARCHY_DEPTH = 100
_ALLOWED_BATCH_MODES: FrozenSet[str] = frozenset({"explicit", "all_matching"})
_ALLOWED_FILTER_KEYS: FrozenSet[str] = frozenset({"query", "language", "assigned", "project_id"})
_ASSIGNED_STR_MAP: Dict[str, bool] = {
    "assigned": True,
    "true": True,
    "1": True,
    "unassigned": False,
    "false": False,
    "0": False,
}


class AdminContractError(ValueError):
    """Structured pure-core validation or hierarchy integrity error."""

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
class BatchFilter:
    """Validated session filter predicate shared by search and batch mutations."""

    query: Optional[str] = None
    language: Optional[str] = None
    assigned: Optional[bool] = None
    project_id: Optional[int] = None


@dataclass(frozen=True)
class BatchScope:
    """Validated admin batch mutation scope."""

    mode: str
    session_zids: Tuple[str, ...]
    filter: Optional[BatchFilter]
    excluded_zids: Tuple[str, ...]


def parse_positive_project_id(raw: Any, field_name: str = "project_id") -> int:
    """Validate a strict positive non-boolean integer project identifier."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Field '{field_name}' must be a positive integer",
        )
    return raw


def _parse_assigned_str(raw: str, *, strict_mutation: bool, field_name: str) -> Optional[bool]:
    norm = raw.strip().lower()
    if norm in _ASSIGNED_STR_MAP:
        return _ASSIGNED_STR_MAP[norm]
    if not norm and not strict_mutation:
        return None
    raise AdminContractError(
        "INVALID_PAYLOAD",
        f"Field '{field_name}' must be a boolean or one of assigned/unassigned/true/false/1/0",
    )


def parse_assigned_filter(
    raw: Any,
    *,
    strict_mutation: bool = True,
    field_name: str = "assigned",
) -> Optional[bool]:
    """Validate assignment filter value without accepting numeric flags or typos."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return _parse_assigned_str(raw, strict_mutation=strict_mutation, field_name=field_name)
    raise AdminContractError(
        "INVALID_PAYLOAD",
        f"Field '{field_name}' must be a boolean or supported assignment string",
    )


def parse_query_filter(
    raw: Any,
    *,
    strict_mutation: bool = True,
    field_name: str = "query",
) -> Optional[str]:
    """Validate session search query filter."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AdminContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a string")
    cleaned = raw.strip()
    if cleaned:
        return cleaned
    if strict_mutation:
        raise AdminContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a non-empty string")
    return None


def parse_language_filter(
    raw: Any,
    *,
    strict_mutation: bool = True,
    field_name: str = "language",
) -> Optional[str]:
    """Validate session language filter, rejecting wildcards and blanks in mutations."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AdminContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a string")
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() == "all":
        if strict_mutation:
            raise AdminContractError(
                "INVALID_PAYLOAD",
                f"Field '{field_name}' must be a concrete non-empty language code; omit it for all languages",
            )
        return None
    return cleaned


def normalize_session_filter(
    *,
    query: Any = None,
    language: Any = None,
    assigned: Any = None,
    project_id: Any = None,
    strict_mutation: bool = True,
    prefix: str = "",
) -> BatchFilter:
    """Validate and normalize filter fields for both search and batch commands."""
    pid = (
        parse_positive_project_id(project_id, f"{prefix}project_id")
        if project_id is not None
        else None
    )
    return BatchFilter(
        query=parse_query_filter(query, strict_mutation=strict_mutation, field_name=f"{prefix}query"),
        language=parse_language_filter(language, strict_mutation=strict_mutation, field_name=f"{prefix}language"),
        assigned=parse_assigned_filter(assigned, strict_mutation=strict_mutation, field_name=f"{prefix}assigned"),
        project_id=pid,
    )


def _validate_session_id_item(item: Any, field_name: str) -> str:
    if not isinstance(item, str):
        raise AdminContractError("INVALID_PAYLOAD", f"Each item in '{field_name}' must be a non-empty string")
    cleaned = item.strip()
    if not cleaned:
        raise AdminContractError("INVALID_PAYLOAD", f"Each item in '{field_name}' must be a non-empty string")
    return cleaned


def parse_session_id_list(
    raw: Any,
    field_name: str,
    *,
    allow_empty: bool,
    require_list: bool = True,
) -> Tuple[str, ...]:
    """Validate and stably deduplicate a list of non-blank session identifiers."""
    valid_type = list if require_list else (list, tuple)
    if not isinstance(raw, valid_type):
        raise AdminContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a list of session IDs")
    cleaned = tuple(dict.fromkeys(_validate_session_id_item(item, field_name) for item in raw))
    if not allow_empty and not cleaned:
        raise AdminContractError("INVALID_PAYLOAD", f"Field '{field_name}' must be a non-empty list")
    return cleaned


def parse_mutation_filter_object(raw_filter: Any) -> BatchFilter:
    """Validate an explicit JSON filter object for global batch mutations."""
    if not isinstance(raw_filter, dict):
        raise AdminContractError("INVALID_PAYLOAD", "Field 'filter' must be an object")
    unknown = sorted(str(key) for key in raw_filter if key not in _ALLOWED_FILTER_KEYS)
    if unknown:
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Unrecognized filter key(s): {', '.join(unknown)}",
        )
    for key, val in raw_filter.items():
        if val is None:
            raise AdminContractError(
                "INVALID_PAYLOAD",
                f"Field 'filter.{key}' cannot be null; omit the key to leave unconstrained",
            )
    return normalize_session_filter(
        query=raw_filter.get("query"),
        language=raw_filter.get("language"),
        assigned=raw_filter.get("assigned"),
        project_id=raw_filter.get("project_id"),
        strict_mutation=True,
        prefix="filter.",
    )


def _parse_optional_mode(body: Mapping[str, Any]) -> Optional[str]:
    if "mode" not in body:
        return None
    raw_mode = body["mode"]
    if not isinstance(raw_mode, str) or raw_mode not in _ALLOWED_BATCH_MODES:
        raise AdminContractError("INVALID_PAYLOAD", "Field 'mode' must be 'explicit' or 'all_matching'")
    return raw_mode


def _resolve_batch_mode(body: Mapping[str, Any]) -> str:
    explicit_mode = _parse_optional_mode(body)
    if "all_matching" not in body:
        return explicit_mode or "explicit"
    raw_flag = body["all_matching"]
    if not isinstance(raw_flag, bool):
        raise AdminContractError("INVALID_PAYLOAD", "Field 'all_matching' must be a boolean")
    if raw_flag is True:
        if explicit_mode is not None:
            raise AdminContractError(
                "INVALID_PAYLOAD",
                "Conflicting selectors: legacy 'all_matching=true' cannot be combined with 'mode'",
            )
        return "all_matching"
    if explicit_mode == "all_matching":
        raise AdminContractError(
            "INVALID_PAYLOAD",
            "Conflicting selectors: 'mode=all_matching' cannot be combined with 'all_matching=false'",
        )
    return "explicit"


def _resolve_explicit_key(body: Mapping[str, Any]) -> Optional[str]:
    has_session_zids = "session_zids" in body
    has_zids = "zids" in body
    if has_session_zids and has_zids:
        raise AdminContractError(
            "INVALID_PAYLOAD",
            "Conflicting selector aliases: provide either 'session_zids' or 'zids', not both",
        )
    if has_session_zids:
        return "session_zids"
    return "zids" if has_zids else None


def _decode_explicit_scope(
    body: Mapping[str, Any],
    explicit_key: Optional[str],
    excluded: Tuple[str, ...],
) -> BatchScope:
    if "filter" in body:
        raise AdminContractError("INVALID_PAYLOAD", "Field 'filter' is not allowed in explicit batch mode")
    if explicit_key is None:
        raise AdminContractError(
            "INVALID_PAYLOAD",
            "Explicit batch mode requires a non-empty 'session_zids' or 'zids' list",
        )
    ordered = parse_session_id_list(body[explicit_key], explicit_key, allow_empty=False, require_list=True)
    excluded_set = frozenset(excluded)
    remaining = tuple(z for z in ordered if z not in excluded_set)
    return BatchScope(mode="explicit", session_zids=remaining, filter=None, excluded_zids=excluded)


def _decode_global_scope(
    body: Mapping[str, Any],
    explicit_key: Optional[str],
    excluded: Tuple[str, ...],
) -> BatchScope:
    if explicit_key is not None:
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Field '{explicit_key}' cannot be combined with 'all_matching' batch mode",
        )
    if "filter" not in body:
        raise AdminContractError(
            "INVALID_PAYLOAD",
            "Global 'all_matching' mode requires an explicit 'filter' object (use {} for entire library)",
        )
    batch_filter = parse_mutation_filter_object(body["filter"])
    return BatchScope(mode="all_matching", session_zids=(), filter=batch_filter, excluded_zids=excluded)


def decode_batch_scope(body: Mapping[str, Any]) -> BatchScope:
    """Decode and validate an admin batch-delete or batch-link request payload."""
    if not isinstance(body, Mapping):
        raise AdminContractError("INVALID_PAYLOAD", "Batch payload must be an object")
    excluded = (
        parse_session_id_list(body["excluded_zids"], "excluded_zids", allow_empty=True, require_list=True)
        if "excluded_zids" in body
        else ()
    )
    explicit_key = _resolve_explicit_key(body)
    mode = _resolve_batch_mode(body)
    if mode == "all_matching":
        return _decode_global_scope(body, explicit_key, excluded)
    return _decode_explicit_scope(body, explicit_key, excluded)


# ---------------------------------------------------------------------------
# Pure Project Hierarchy Validation & Bounded Diagnostics (F6)
# ---------------------------------------------------------------------------
def _build_children_map(parent_by_id: Mapping[int, Optional[int]]) -> Dict[int, List[int]]:
    children_map: Dict[int, List[int]] = {}
    for pid, parent_id in parent_by_id.items():
        if parent_id is not None and parent_id in parent_by_id and parent_id != pid:
            children_map.setdefault(parent_id, []).append(pid)
    return children_map


def _next_validated_active_parent(
    active_parents: Mapping[int, Optional[int]],
    curr: int,
    start_id: int,
) -> Optional[int]:
    nxt = active_parents[curr]
    if nxt is not None and nxt not in active_parents:
        raise AdminContractError(
            "INVALID_STATE",
            f"Target parent {start_id} has a damaged ancestor chain: project {curr} references "
            f"missing or trashed parent {nxt}.",
        )
    return nxt


def _walk_active_ancestors(
    active_parents: Mapping[int, Optional[int]],
    start_id: int,
    forbidden_id: Optional[int],
    max_depth: int,
) -> int:
    visited: Set[int] = set()
    curr: Optional[int] = start_id
    while curr is not None:
        if forbidden_id is not None and curr == forbidden_id:
            raise AdminContractError(
                "INVALID_PAYLOAD",
                f"Cannot move project {forbidden_id} beneath its own descendant {start_id}.",
            )
        if curr in visited:
            raise AdminContractError(
                "INVALID_STATE",
                f"Target parent {start_id} belongs to an existing cycle involving project {curr}.",
            )
        visited.add(curr)
        curr = _next_validated_active_parent(active_parents, curr, start_id)
    depth = len(visited) - 1
    if depth > max_depth:
        raise AdminContractError(
            "INVALID_STATE",
            f"Target parent {start_id} exceeds maximum supported hierarchy depth ({max_depth}).",
        )
    return depth


def _compute_subtree_height(children_map: Mapping[int, Sequence[int]], root_id: int) -> int:
    max_height = 0
    visited: Set[int] = {root_id}
    queue: deque[Tuple[int, int]] = deque([(root_id, 0)])
    while queue:
        node_id, depth = queue.popleft()
        if depth > max_height:
            max_height = depth
        for child_id in children_map.get(node_id, ()):
            if child_id in visited:
                raise AdminContractError(
                    "INVALID_STATE",
                    f"Project {root_id} subtree contains an existing cycle at project {child_id}.",
                )
            visited.add(child_id)
            queue.append((child_id, depth + 1))
    return max_height


def _validate_target_parent_id(
    active_parents: Mapping[int, Optional[int]],
    target_id: Optional[int],
    new_parent_id: int,
    max_depth: int,
) -> int:
    clean_parent = parse_positive_project_id(new_parent_id, "parent_id")
    if target_id is not None and clean_parent == target_id:
        raise AdminContractError("INVALID_PAYLOAD", f"Project {target_id} cannot be its own parent.")
    if clean_parent not in active_parents:
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Parent project {clean_parent} does not exist or is in Trash.",
        )
    return _walk_active_ancestors(active_parents, clean_parent, target_id, max_depth)


def validate_project_parent_assignment(
    active_parents: Mapping[int, Optional[int]],
    target_id: Optional[int],
    new_parent_id: Optional[int],
    *,
    max_depth: int = MAX_PROJECT_HIERARCHY_DEPTH,
) -> None:
    """Validate creating or reparenting a project under the active hierarchy."""
    new_depth = 0
    if new_parent_id is not None:
        parent_depth = _validate_target_parent_id(active_parents, target_id, new_parent_id, max_depth)
        new_depth = parent_depth + 1
    subtree_height = 0
    if target_id is not None:
        effective = dict(active_parents)
        effective[target_id] = new_parent_id
        subtree_height = _compute_subtree_height(_build_children_map(effective), target_id)
    if new_depth + subtree_height > max_depth:
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Project hierarchy depth ({new_depth + subtree_height}) exceeds maximum allowed depth ({max_depth}).",
        )


def _collect_deleted_subtree(
    all_projects: Mapping[int, Tuple[Optional[int], Optional[str]]],
    root_id: int,
) -> Tuple[int, ...]:
    deleted_children: Dict[int, List[int]] = {}
    for pid, (parent_id, deleted_at) in all_projects.items():
        if deleted_at is not None and parent_id is not None:
            deleted_children.setdefault(parent_id, []).append(pid)
    ordered: List[int] = []
    seen: Set[int] = {root_id}
    queue: deque[int] = deque([root_id])
    while queue:
        curr = queue.popleft()
        ordered.append(curr)
        for child_id in deleted_children.get(curr, ()):
            if child_id not in seen:
                seen.add(child_id)
                queue.append(child_id)
    return tuple(ordered)


def _collect_deleted_ancestors(
    all_projects: Mapping[int, Tuple[Optional[int], Optional[str]]],
    start_parent: Optional[int],
    project_id: int,
) -> Tuple[int, ...]:
    ancestors: List[int] = []
    visited: Set[int] = {project_id}
    curr = start_parent
    while curr is not None:
        if curr in visited:
            raise AdminContractError(
                "INVALID_STATE",
                f"Cannot restore project {project_id}: ancestor hierarchy contains a cycle at project {curr}.",
            )
        if curr not in all_projects:
            raise AdminContractError(
                "INVALID_STATE",
                f"Cannot restore project {project_id}: ancestor project {curr} does not exist.",
            )
        visited.add(curr)
        parent_id, deleted_at = all_projects[curr]
        if deleted_at is not None:
            ancestors.append(curr)
        curr = parent_id
    return tuple(ancestors)


def _validate_effective_node(
    effective_parents: Mapping[int, Optional[int]],
    node_id: int,
    max_depth: int,
) -> None:
    visited: Set[int] = set()
    curr: Optional[int] = node_id
    while curr is not None:
        if curr in visited:
            raise AdminContractError(
                "INVALID_STATE",
                f"Restored hierarchy would contain a cycle involving project {curr}.",
            )
        visited.add(curr)
        nxt = effective_parents[curr]
        if nxt is not None and nxt not in effective_parents:
            raise AdminContractError(
                "INVALID_PAYLOAD",
                f"Cannot restore project {node_id}: parent project {nxt} is missing or still in Trash.",
            )
        curr = nxt
    if len(visited) - 1 > max_depth:
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Restored project {node_id} exceeds maximum allowed hierarchy depth ({max_depth}).",
        )


def _collect_affected_active_nodes(
    effective_parents: Mapping[int, Optional[int]],
    seed_ids: Sequence[int],
) -> Set[int]:
    children_map = _build_children_map(effective_parents)
    affected: Set[int] = set(seed_ids)
    queue: deque[int] = deque(seed_ids)
    while queue:
        curr = queue.popleft()
        for child_id in children_map.get(curr, ()):
            if child_id not in affected:
                affected.add(child_id)
                queue.append(child_id)
    return affected


def _build_effective_active_parents(
    all_projects: Mapping[int, Tuple[Optional[int], Optional[str]]],
    restore_set: Set[int],
) -> Dict[int, Optional[int]]:
    effective: Dict[int, Optional[int]] = {}
    for pid, (parent_id, deleted_at) in all_projects.items():
        if deleted_at is None or pid in restore_set:
            effective[pid] = parent_id
    return effective


def plan_and_validate_project_restore(
    all_projects: Mapping[int, Tuple[Optional[int], Optional[str]]],
    project_id: int,
    *,
    restore_parents: bool = True,
    max_depth: int = MAX_PROJECT_HIERARCHY_DEPTH,
) -> Tuple[Tuple[int, ...], Tuple[int, ...]]:
    """Plan a project restore and verify the effective active graph is valid."""
    entry = all_projects.get(project_id)
    if entry is None or entry[1] is None:
        return (), ()
    subtree = _collect_deleted_subtree(all_projects, project_id)
    ancestors = _collect_deleted_ancestors(all_projects, entry[0], project_id) if restore_parents else ()
    restore_set = set(subtree) | set(ancestors)
    effective_parents = _build_effective_active_parents(all_projects, restore_set)
    for node_id in sorted(_collect_affected_active_nodes(effective_parents, tuple(restore_set))):
        _validate_effective_node(effective_parents, node_id, max_depth)
    return subtree, ancestors


def _validate_active_ancestor_depth(
    active_parents: Mapping[int, Optional[int]],
    project_id: int,
    max_depth: int,
) -> int:
    visited: Set[int] = set()
    curr: Optional[int] = project_id
    while curr is not None:
        if curr in visited:
            raise AdminContractError(
                "INVALID_STATE",
                f"Cannot soft-delete project {project_id}: ancestor hierarchy contains a cycle at project {curr}.",
                details={"project_id": project_id, "cycle_node": curr, "visited": sorted(visited)},
            )
        if curr not in active_parents:
            raise AdminContractError(
                "INVALID_STATE",
                f"Cannot soft-delete project {project_id}: ancestor project {curr} is missing or already in Trash.",
                details={"project_id": project_id, "missing_ancestor_id": curr},
            )
        visited.add(curr)
        curr = active_parents[curr]
    depth = len(visited) - 1
    if depth > max_depth:
        raise AdminContractError(
            "INVALID_STATE",
            f"Cannot soft-delete project {project_id}: ancestor depth ({depth}) exceeds maximum ({max_depth}).",
            details={"project_id": project_id, "max_supported_depth": max_depth},
        )
    return depth


def _collect_validated_active_subtree(
    children_map: Mapping[int, Sequence[int]],
    root_id: int,
    root_depth: int,
    max_depth: int,
) -> Tuple[int, ...]:
    ordered: List[int] = []
    visited: Set[int] = {root_id}
    queue: deque[Tuple[int, int]] = deque([(root_id, root_depth)])
    while queue:
        pid, depth = queue.popleft()
        if depth > max_depth:
            raise AdminContractError(
                "INVALID_STATE",
                f"Cannot soft-delete project {root_id}: subtree exceeds maximum supported depth ({max_depth}) "
                f"at project {pid}.",
                details={"project_id": root_id, "exceeded_project_id": pid, "max_supported_depth": max_depth},
            )
        ordered.append(pid)
        for child_id in children_map.get(pid, ()):
            if child_id in visited:
                raise AdminContractError(
                    "INVALID_STATE",
                    f"Cannot soft-delete project {root_id}: subtree contains a cycle at project {child_id}.",
                    details={"project_id": root_id, "cycle_node": child_id},
                )
            visited.add(child_id)
            queue.append((child_id, depth + 1))
    return tuple(ordered)


def plan_and_validate_project_soft_delete(
    active_parents: Mapping[int, Optional[int]],
    project_id: int,
    *,
    max_depth: int = MAX_PROJECT_HIERARCHY_DEPTH,
) -> Tuple[int, ...]:
    """Validate ancestry and active descendant subtree before soft-deleting a project."""
    if project_id not in active_parents:
        return ()
    root_depth = _validate_active_ancestor_depth(active_parents, project_id, max_depth)
    children_map = _build_children_map(active_parents)
    return _collect_validated_active_subtree(children_map, project_id, root_depth, max_depth)


def resolve_project_ancestor_path(
    projects_by_id: Mapping[int, Mapping[str, Any]],
    project_id: int,
    *,
    max_depth: int = MAX_PROJECT_HIERARCHY_DEPTH,
) -> List[Dict[str, Any]]:
    """Resolve root-to-node ancestor path with bounded cycle and dangling-parent checks."""
    if project_id not in projects_by_id:
        return []
    chain: List[Dict[str, Any]] = []
    visited: Set[int] = set()
    curr: Optional[int] = project_id
    while curr is not None:
        if curr in visited:
            raise AdminContractError(
                "INVALID_STATE",
                f"Project hierarchy cycle detected while resolving path for project {project_id} "
                f"(repeated project {curr}).",
                details={"project_id": project_id, "cycle_node": curr, "visited": sorted(visited)},
            )
        if len(chain) > max_depth:
            raise AdminContractError(
                "INVALID_STATE",
                f"Project hierarchy exceeds maximum supported depth ({max_depth}) while resolving path "
                f"for project {project_id}.",
                details={"project_id": project_id, "max_supported_depth": max_depth},
            )
        row = projects_by_id.get(curr)
        if row is None:
            raise AdminContractError(
                "INVALID_STATE",
                f"Project hierarchy broken while resolving path for project {project_id}: "
                f"missing or trashed ancestor {curr}.",
                details={"project_id": project_id, "missing_ancestor_id": curr},
            )
        visited.add(curr)
        chain.append(dict(row))
        curr = row.get("parent_id")
    chain.reverse()
    return chain


def _canonical_cycle(nodes: Sequence[int]) -> List[int]:
    min_pos = min(range(len(nodes)), key=lambda idx: nodes[idx])
    return list(nodes[min_pos:]) + list(nodes[:min_pos])


def _extract_cycle_from_node(
    parent_by_id: Mapping[int, Optional[int]],
    start_id: int,
    state: Dict[int, int],
) -> Optional[List[int]]:
    trail: List[int] = []
    positions: Dict[int, int] = {}
    curr: Optional[int] = start_id
    cycle: Optional[List[int]] = None
    while curr is not None and curr in parent_by_id and state.get(curr, 0) != 2:
        if curr in positions:
            cycle = _canonical_cycle(trail[positions[curr]:])
            break
        positions[curr] = len(trail)
        trail.append(curr)
        state[curr] = 1
        curr = parent_by_id[curr]
    for node_id in trail:
        state[node_id] = 2
    return cycle


def _find_cycles_in_nodes(
    parent_by_id: Mapping[int, Optional[int]],
    node_ids: Sequence[int],
) -> List[List[int]]:
    state: Dict[int, int] = {}
    found: Dict[Tuple[int, ...], List[int]] = {}
    for node_id in sorted(node_ids):
        if state.get(node_id, 0) == 2:
            continue
        cycle = _extract_cycle_from_node(parent_by_id, node_id, state)
        if cycle is not None:
            found[tuple(cycle)] = cycle
    return [found[key] for key in sorted(found)]


def _reachable_depths_from_roots(
    all_projects: Sequence[Mapping[str, Any]],
    children_map: Mapping[int, Sequence[int]],
) -> Dict[int, int]:
    depths: Dict[int, int] = {}
    queue: deque[Tuple[int, int]] = deque()
    for row in all_projects:
        if row.get("parent_id") is None:
            pid = int(row["id"])
            depths[pid] = 0
            queue.append((pid, 0))
    while queue:
        pid, depth = queue.popleft()
        for child_id in children_map.get(pid, ()):
            if child_id not in depths:
                depths[child_id] = depth + 1
                queue.append((child_id, depth + 1))
    return depths


def _format_hierarchy_issues(
    cycles: Sequence[Sequence[int]],
    dangling: Sequence[Mapping[str, int]],
    unreachable: Sequence[int],
    excessive: Sequence[int],
    max_depth: int,
) -> List[str]:
    issues: List[str] = []
    if cycles:
        issues.append(f"Cycle(s) detected involving project IDs {list(cycles)}; break cycle by setting parent_id=NULL.")
    if dangling:
        issues.append(f"Dangling or trashed parent reference(s): {list(dangling)}.")
    if unreachable:
        issues.append(f"Unreachable active project ID(s) omitted from root discovery: {list(unreachable)}.")
    if excessive:
        issues.append(f"Project ID(s) exceed maximum supported depth {max_depth}: {list(excessive)}.")
    return issues


def _find_dangling_parents(parent_by_id: Mapping[int, Optional[int]]) -> List[Dict[str, int]]:
    dangling: List[Dict[str, int]] = []
    for pid, parent_id in sorted(parent_by_id.items()):
        if parent_id is not None and parent_id not in parent_by_id:
            dangling.append({"project_id": pid, "parent_id": parent_id})
    return dangling


def _partition_graph_depths(
    parent_by_id: Mapping[int, Optional[int]],
    depths: Mapping[int, int],
    max_depth: int,
) -> Tuple[List[int], List[int]]:
    unreachable: List[int] = []
    excessive: List[int] = []
    for pid in sorted(parent_by_id):
        depth = depths.get(pid)
        if depth is None:
            unreachable.append(pid)
        elif depth > max_depth:
            excessive.append(pid)
    return unreachable, excessive


def diagnose_project_graph(
    all_projects: Sequence[Mapping[str, Any]],
    *,
    max_depth: int = MAX_PROJECT_HIERARCHY_DEPTH,
) -> Dict[str, Any]:
    """Perform bounded read-only diagnosis of a project hierarchy."""
    parent_by_id: Dict[int, Optional[int]] = {int(row["id"]): row.get("parent_id") for row in all_projects}
    dangling = _find_dangling_parents(parent_by_id)
    children_map = _build_children_map(parent_by_id)
    depths = _reachable_depths_from_roots(all_projects, children_map)
    unreachable, excessive = _partition_graph_depths(parent_by_id, depths, max_depth)
    cycles = _find_cycles_in_nodes(parent_by_id, unreachable)
    issues = _format_hierarchy_issues(cycles, dangling, unreachable, excessive, max_depth)
    return {
        "ok": len(issues) == 0,
        "max_supported_depth": max_depth,
        "total_projects": len(parent_by_id),
        "reachable_count": len(depths),
        "unreachable_project_ids": unreachable,
        "cycles": cycles,
        "dangling_parents": dangling,
        "excessive_depth_project_ids": excessive,
        "issues": issues,
    }


def _parse_tree_max_depth(max_depth: Optional[int], supported_depth: int) -> int:
    if max_depth is None:
        return supported_depth
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
        raise AdminContractError("INVALID_PAYLOAD", "Field 'max_depth' must be a non-negative integer")
    return min(max_depth, supported_depth)


def _validate_subtree_health(
    children_map: Mapping[int, Sequence[int]],
    root_id: int,
    root_depth: int,
    supported_depth: int,
) -> None:
    visited: Set[int] = {root_id}
    queue: deque[Tuple[int, int]] = deque([(root_id, root_depth)])
    while queue:
        pid, depth = queue.popleft()
        if depth > supported_depth:
            raise AdminContractError(
                "INVALID_STATE",
                f"Project subtree rooted at {root_id} exceeds maximum supported depth ({supported_depth}) "
                f"at project {pid}.",
                details={"project_id": root_id, "exceeded_project_id": pid, "max_supported_depth": supported_depth},
            )
        for child_id in children_map.get(pid, ()):
            if child_id in visited:
                raise AdminContractError(
                    "INVALID_STATE",
                    f"Project subtree rooted at {root_id} contains a cycle involving project {child_id}.",
                    details={"project_id": root_id, "cycle_node": child_id},
                )
            visited.add(child_id)
            queue.append((child_id, depth + 1))


def _build_tree_node(
    raw_map: Mapping[int, Mapping[str, Any]],
    children_map: Mapping[int, Sequence[int]],
    sessions_by_project: Mapping[int, Sequence[Dict[str, Any]]],
    pid: int,
    depth: int,
    effective_max_depth: int,
) -> Dict[str, Any]:
    node = dict(raw_map[pid])
    node["sessions"] = list(sessions_by_project.get(pid, ()))
    node["children"] = []
    if depth >= effective_max_depth:
        return node
    for child_id in children_map.get(pid, ()):
        node["children"].append(
            _build_tree_node(raw_map, children_map, sessions_by_project, child_id, depth + 1, effective_max_depth)
        )
    return node


def _true_root_ids(all_projects: Sequence[Mapping[str, Any]]) -> List[int]:
    return [int(row["id"]) for row in all_projects if row.get("parent_id") is None]


def _build_full_project_tree(
    all_projects: Sequence[Mapping[str, Any]],
    raw_map: Mapping[int, Mapping[str, Any]],
    children_map: Mapping[int, Sequence[int]],
    sessions_by_project: Mapping[int, Sequence[Dict[str, Any]]],
    effective_max_depth: int,
    supported_depth: int,
) -> List[Dict[str, Any]]:
    diag = diagnose_project_graph(all_projects, max_depth=supported_depth)
    if not diag["ok"]:
        raise AdminContractError(
            "INVALID_STATE",
            "Project hierarchy corruption detected: " + "; ".join(diag["issues"]),
            details={"diagnostics": diag},
        )
    return [
        _build_tree_node(raw_map, children_map, sessions_by_project, rid, 0, effective_max_depth)
        for rid in _true_root_ids(all_projects)
    ]


def build_validated_project_tree(
    all_projects: Sequence[Mapping[str, Any]],
    sessions_by_project: Mapping[int, Sequence[Dict[str, Any]]],
    *,
    project_id: Optional[int] = None,
    max_depth: Optional[int] = MAX_PROJECT_HIERARCHY_DEPTH,
    supported_depth: int = MAX_PROJECT_HIERARCHY_DEPTH,
) -> List[Dict[str, Any]]:
    """Build a bounded project tree after verifying hierarchy health."""
    effective_max_depth = _parse_tree_max_depth(max_depth, supported_depth)
    raw_map: Dict[int, Dict[str, Any]] = {int(row["id"]): dict(row) for row in all_projects}
    parent_by_id: Dict[int, Optional[int]] = {pid: row.get("parent_id") for pid, row in raw_map.items()}
    children_map = _build_children_map(parent_by_id)
    if project_id is None:
        return _build_full_project_tree(
            all_projects, raw_map, children_map, sessions_by_project, effective_max_depth, supported_depth
        )
    if project_id not in raw_map:
        return []
    ancestors = resolve_project_ancestor_path(raw_map, project_id, max_depth=supported_depth)
    _validate_subtree_health(children_map, project_id, len(ancestors) - 1, supported_depth)
    return [_build_tree_node(raw_map, children_map, sessions_by_project, project_id, 0, effective_max_depth)]


# ---------------------------------------------------------------------------
# Pure Membership Fingerprint & Precondition Contracts (F1)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class AdminMembershipPrecondition:
    """Validated browser membership precondition header bound to a canonical filter."""

    raw: str
    filter: BatchFilter
    digest: str


def _invalid_membership_header() -> AdminContractError:
    return AdminContractError("INVALID_PAYLOAD", f"Invalid '{ADMIN_MEMBERSHIP_HEADER}' header")


def canonical_session_filter_dict(batch_filter: Optional[BatchFilter]) -> Dict[str, Any]:
    """Return canonical four-key representation of a session filter."""
    filt = batch_filter if batch_filter is not None else BatchFilter()
    return {
        "assigned": filt.assigned,
        "language": filt.language,
        "project_id": filt.project_id,
        "query": filt.query,
    }


class OutOfOrderMembershipStreamError(ValueError):
    """Raised when an ordered membership ZID stream is not in canonical ascending order."""


def _encode_canonical_filter_json(batch_filter: Optional[BatchFilter]) -> bytes:
    return json.dumps(
        canonical_session_filter_dict(batch_filter),
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")


def _encode_canonical_filter_b64_from_bytes(filter_bytes: bytes) -> str:
    return base64.urlsafe_b64encode(filter_bytes).decode("ascii").rstrip("=")


def _encode_canonical_filter_b64(batch_filter: Optional[BatchFilter]) -> str:
    return _encode_canonical_filter_b64_from_bytes(_encode_canonical_filter_json(batch_filter))


def _new_membership_hasher(filter_bytes: bytes) -> Any:
    hasher = hashlib.sha256()
    hasher.update(b'{"filter":')
    hasher.update(filter_bytes)
    hasher.update(b',"v":1,"zids":[')
    return hasher


def _finalize_membership_fingerprint(filter_bytes: bytes, hasher: Any) -> str:
    hasher.update(b"]}")
    return f"v1.{_encode_canonical_filter_b64_from_bytes(filter_bytes)}.{hasher.hexdigest()}"


def _encode_zid_chunk(chunk: List[str]) -> str:
    for item in chunk:
        if not (item.isascii() and item.isdigit()):
            return json.dumps(chunk, separators=(",", ":"), ensure_ascii=False)[1:-1]
    return '"' + '","'.join(chunk) + '"'


def _flush_zid_chunk(hasher: Any, chunk: List[str], is_first: bool) -> bool:
    if not chunk:
        return is_first
    raw = _encode_zid_chunk(chunk)
    hasher.update((raw if is_first else "," + raw).encode("utf-8"))
    chunk.clear()
    return False


def compute_admin_membership_fingerprint_from_ordered_stream(
    batch_filter: Optional[BatchFilter],
    ordered_zids: Iterable[str],
) -> Tuple[int, str]:
    """Stream canonical ascending ZIDs directly into SHA-256 without buffering the full set."""
    filter_bytes = _encode_canonical_filter_json(batch_filter)
    hasher = _new_membership_hasher(filter_bytes)
    chunk: List[str] = []
    prev: Optional[str] = None
    is_first = True
    row_count = 0
    for raw_zid in ordered_zids:
        row_count += 1
        z = str(raw_zid).strip()
        if not z or z == prev:
            continue
        if prev is not None and z < prev:
            raise OutOfOrderMembershipStreamError("Stream ZIDs are not in canonical ascending order")
        prev = z
        chunk.append(z)
        if len(chunk) >= _FINGERPRINT_STREAM_CHUNK:
            is_first = _flush_zid_chunk(hasher, chunk, is_first)
    _flush_zid_chunk(hasher, chunk, is_first)
    return row_count, _finalize_membership_fingerprint(filter_bytes, hasher)


def compute_admin_membership_fingerprint(
    batch_filter: Optional[BatchFilter],
    eligible_zids: Sequence[str],
) -> str:
    """Compute a deterministic versioned fingerprint over filter and sorted eligible IDs."""
    sorted_zids = sorted({str(z).strip() for z in eligible_zids if str(z).strip()})
    filter_bytes = _encode_canonical_filter_json(batch_filter)
    hasher = _new_membership_hasher(filter_bytes)
    is_first = True
    for idx in range(0, len(sorted_zids), _FINGERPRINT_STREAM_CHUNK):
        is_first = _flush_zid_chunk(hasher, sorted_zids[idx : idx + _FINGERPRINT_STREAM_CHUNK], is_first)
    return _finalize_membership_fingerprint(filter_bytes, hasher)


def _parse_canonical_assigned(raw: Any) -> Optional[bool]:
    if raw is None or isinstance(raw, bool):
        return raw
    raise _invalid_membership_header()


def _parse_canonical_str_field(raw: Any, *, disallow_all: bool = False) -> Optional[str]:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise _invalid_membership_header()
    if not raw or raw != raw.strip():
        raise _invalid_membership_header()
    if disallow_all and raw.lower() == "all":
        raise _invalid_membership_header()
    return raw


def _parse_canonical_project_id(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise _invalid_membership_header()
    return raw


def _decode_canonical_filter_b64(b64_part: str) -> BatchFilter:
    if not _MEMBERSHIP_B64_RE.fullmatch(b64_part):
        raise _invalid_membership_header()
    padded = b64_part + ("=" * (-len(b64_part) % 4))
    try:
        raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise _invalid_membership_header() from exc
    if not isinstance(parsed, dict) or set(parsed.keys()) != _ALLOWED_FILTER_KEYS:
        raise _invalid_membership_header()
    filt = BatchFilter(
        query=_parse_canonical_str_field(parsed["query"]),
        language=_parse_canonical_str_field(parsed["language"], disallow_all=True),
        assigned=_parse_canonical_assigned(parsed["assigned"]),
        project_id=_parse_canonical_project_id(parsed["project_id"]),
    )
    if _encode_canonical_filter_b64(filt) != b64_part:
        raise _invalid_membership_header()
    return filt


def parse_admin_membership_token(raw_value: Any) -> AdminMembershipPrecondition:
    """Parse and strictly validate an X-Admin-Membership-Fingerprint header value."""
    if not isinstance(raw_value, str):
        raise _invalid_membership_header()
    cleaned = raw_value.strip()
    if not cleaned or len(cleaned) > MAX_ADMIN_MEMBERSHIP_HEADER_LEN:
        raise _invalid_membership_header()
    parts = cleaned.split(".")
    if len(parts) != 3 or parts[0] != "v1" or not _MEMBERSHIP_DIGEST_RE.fullmatch(parts[2]):
        raise _invalid_membership_header()
    filt = _decode_canonical_filter_b64(parts[1])
    return AdminMembershipPrecondition(raw=cleaned, filter=filt, digest=parts[2])


def verify_admin_membership_digest_result(
    expected: AdminMembershipPrecondition,
    actual_filter: BatchFilter,
    actual_fp: str,
    actual_count: int,
    *,
    ineligible_targets: Sequence[str] = (),
) -> None:
    """Verify confirmed filter, precomputed fingerprint digest, and explicit target eligibility."""
    if expected.filter != actual_filter:
        raise AdminContractError(
            "ROW_STALE",
            "Confirmed filter does not match the current request; refresh and confirm again.",
            details={"reason": "filter_mismatch"},
        )
    if not hmac.compare_digest(actual_fp, expected.raw):
        raise AdminContractError(
            "ROW_STALE",
            "Confirmed session membership changed; refresh and confirm again.",
            details={"reason": "membership_changed", "actual_count": actual_count},
        )
    if ineligible_targets:
        raise AdminContractError(
            "ROW_STALE",
            "One or more confirmed sessions are no longer eligible; refresh and confirm again.",
            details={"reason": "explicit_target_ineligible", "ineligible_zids": list(ineligible_targets)},
        )


def verify_admin_membership_match(
    expected: AdminMembershipPrecondition,
    actual_filter: BatchFilter,
    actual_eligible_zids: Sequence[str],
    *,
    explicit_targets: Optional[Sequence[str]] = None,
) -> None:
    """Verify confirmed filter, full eligible ID set, and explicit target eligibility."""
    actual_fp = compute_admin_membership_fingerprint(actual_filter, actual_eligible_zids)
    ineligible: List[str] = []
    if explicit_targets:
        eligible_set = frozenset(actual_eligible_zids)
        ineligible = [z for z in explicit_targets if z not in eligible_set]
    verify_admin_membership_digest_result(
        expected,
        actual_filter,
        actual_fp,
        len(actual_eligible_zids),
        ineligible_targets=ineligible,
    )


# ---------------------------------------------------------------------------
# Pure Project Synthesis Admission & Durable Receipt Contracts (F1)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ProjectSynthesisRequest:
    """Validated project synthesis or materialization request contract."""

    project_id: int
    materialize: bool
    enrich_headings: bool
    normalized_language: str
    effective_language: Optional[str]
    requested_session_zid: Optional[str]


def parse_strict_optional_bool(body: Mapping[str, Any], field_name: str) -> bool:
    """Parse an optional strict JSON boolean (omission -> False; rejects strings, ints, null)."""
    if field_name not in body:
        return False
    raw = body[field_name]
    if not isinstance(raw, bool):
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Field '{field_name}' must be a JSON boolean (true or false)",
        )
    return raw


def normalize_project_synthesis_language(raw: Any) -> Tuple[str, Optional[str]]:
    """Normalize project synthesis language intent ('auto' when omitted/None)."""
    if raw is None:
        return "auto", None
    if not isinstance(raw, str):
        raise AdminContractError("INVALID_PAYLOAD", "Field 'language' must be a string or null")
    cleaned = raw.strip().lower()
    if cleaned == "auto":
        return "auto", None
    if not _SYNTH_LANG_RE.fullmatch(cleaned):
        raise AdminContractError(
            "INVALID_PAYLOAD",
            "Field 'language' must be 'auto' or a valid language code",
        )
    return cleaned, cleaned


def parse_strict_target_zid(raw: Any, field_name: str = "session_zid") -> str:
    """Validate an explicit non-sentinel 14-digit ASCII string session ZID without whitespace."""
    if not isinstance(raw, str):
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Field '{field_name}' must be a 14-digit string ZID",
        )
    if len(raw) != 14 or not raw.isascii() or not raw.isdigit() or raw == "00000000000000":
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Invalid '{field_name}' for project materialization (expected non-sentinel 14-digit ZID)",
        )
    return raw


def _agree_optional_pair(
    primary: Optional[Any],
    alias: Optional[Any],
    message: str,
) -> Any:
    if primary is not None and alias is not None and primary != alias:
        raise AdminContractError("INVALID_PAYLOAD", message)
    return primary if primary is not None else alias


def _parse_optional_zid(body: Mapping[str, Any], field_name: str) -> Optional[str]:
    if field_name not in body:
        return None
    return parse_strict_target_zid(body[field_name], field_name)


def resolve_project_synthesis_target_zid(body: Mapping[str, Any]) -> Optional[str]:
    """Validate session_zid and zid aliases when supplied and reject disagreements."""
    primary = _parse_optional_zid(body, "session_zid")
    alias = _parse_optional_zid(body, "zid")
    if primary is None and alias is None:
        return None
    return _agree_optional_pair(
        primary,
        alias,
        "Conflicting target aliases: 'session_zid' and 'zid' must agree",
    )


def _parse_positive_project_id_str(raw: str, field_name: str) -> int:
    if not raw or raw != raw.strip() or not raw.isascii() or not raw.isdigit():
        raise AdminContractError(
            "INVALID_PAYLOAD",
            f"Field '{field_name}' must be a positive integer",
        )
    return parse_positive_project_id(int(raw), field_name)


def _parse_project_id_value(raw: Any, field_name: str, *, allow_str: bool) -> int:
    if allow_str and isinstance(raw, str):
        return _parse_positive_project_id_str(raw, field_name)
    return parse_positive_project_id(raw, field_name)


def _extract_single_query_value(qs: Mapping[str, Sequence[str]], key: str) -> Tuple[bool, Any]:
    if key not in qs:
        return False, None
    values = qs[key]
    if not values:
        return False, None
    if len(values) != 1:
        raise AdminContractError("INVALID_PAYLOAD", f"Query parameter '{key}' must appear at most once")
    return True, values[0]


def _extract_body_alias_value(body: Mapping[str, Any], key: str) -> Tuple[bool, Any]:
    if key not in body:
        return False, None
    return True, body[key]


def _combine_project_id_aliases(
    has_pid: bool,
    raw_pid: Any,
    has_alias: bool,
    raw_alias: Any,
    *,
    allow_str: bool,
) -> int:
    if not has_pid and not has_alias:
        raise AdminContractError("MISSING_FIELD", "Missing 'project_id' in payload/parameters")
    pid_val = _parse_project_id_value(raw_pid, "project_id", allow_str=allow_str) if has_pid else None
    alias_val = _parse_project_id_value(raw_alias, "project", allow_str=allow_str) if has_alias else None
    return int(
        _agree_optional_pair(
            pid_val,
            alias_val,
            "Conflicting project aliases: 'project_id' and 'project' must agree",
        )
    )


def resolve_project_id_aliases(mapping_or_qs: Mapping[str, Any], *, allow_str: bool) -> int:
    """Validate project_id and project aliases across JSON bodies or query mappings."""
    if allow_str:
        has_pid, raw_pid = _extract_single_query_value(mapping_or_qs, "project_id")
        has_alias, raw_alias = _extract_single_query_value(mapping_or_qs, "project")
    else:
        has_pid, raw_pid = _extract_body_alias_value(mapping_or_qs, "project_id")
        has_alias, raw_alias = _extract_body_alias_value(mapping_or_qs, "project")
    return _combine_project_id_aliases(has_pid, raw_pid, has_alias, raw_alias, allow_str=allow_str)


def decode_project_synthesis_post_request(body: Mapping[str, Any]) -> ProjectSynthesisRequest:
    """Decode and strictly validate POST /api/v1/admin/projects/synthesize payload."""
    if not isinstance(body, Mapping):
        raise AdminContractError("INVALID_PAYLOAD", "Synthesis payload must be a JSON object")
    project_id = resolve_project_id_aliases(body, allow_str=False)
    materialize = parse_strict_optional_bool(body, "materialize")
    enrich_headings = parse_strict_optional_bool(body, "enrich_headings")
    norm_lang, eff_lang = normalize_project_synthesis_language(body.get("language"))
    target_zid = resolve_project_synthesis_target_zid(body)
    return ProjectSynthesisRequest(
        project_id=project_id,
        materialize=materialize,
        enrich_headings=enrich_headings,
        normalized_language=norm_lang,
        effective_language=eff_lang,
        requested_session_zid=target_zid,
    )


def decode_project_synthesis_get_request(qs: Mapping[str, Sequence[str]]) -> ProjectSynthesisRequest:
    """Decode passive GET /api/v1/admin/projects/synthesize query parameters."""
    project_id = resolve_project_id_aliases(qs, allow_str=True)
    has_lang, raw_lang = _extract_single_query_value(qs, "language")
    norm_lang, eff_lang = normalize_project_synthesis_language(raw_lang if has_lang else None)
    return ProjectSynthesisRequest(
        project_id=project_id,
        materialize=False,
        enrich_headings=False,
        normalized_language=norm_lang,
        effective_language=eff_lang,
        requested_session_zid=None,
    )


def compute_project_materialization_digest(
    session_zid: str,
    project_id: int,
    normalized_language: str,
    enrich_headings: bool,
) -> str:
    """Compute canonical SHA-256 command digest binding replay to exact command intent."""
    payload = json.dumps(
        {
            "v": 1,
            "session_zid": str(session_zid),
            "project_id": int(project_id),
            "language": str(normalized_language),
            "enrich_headings": bool(enrich_headings),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _receipt_fields_tuple(receipt: Mapping[str, Any]) -> Tuple[Any, Any, Any, Any, Any]:
    return (
        receipt.get("schema_version"),
        receipt.get("session_zid"),
        receipt.get("project_id"),
        receipt.get("normalized_language"),
        receipt.get("enrich_headings"),
    )


def verify_project_materialization_receipt(
    receipt: Optional[Mapping[str, Any]],
    *,
    session_zid: str,
    project_id: int,
    normalized_language: str,
    enrich_headings: bool,
) -> bool:
    """Verify durable receipt matches target, schema version, project, language, and heading intent."""
    if not isinstance(receipt, Mapping):
        return False
    expected_fields = (1, session_zid, int(project_id), normalized_language, 1 if enrich_headings else 0)
    if _receipt_fields_tuple(receipt) != expected_fields:
        return False
    expected_digest = compute_project_materialization_digest(
        session_zid, project_id, normalized_language, enrich_headings
    )
    actual_digest = str(receipt.get("command_digest") or "")
    return hmac.compare_digest(actual_digest, expected_digest)
