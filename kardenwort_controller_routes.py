"""Declarative HTTP route registry and pure dispatcher resolution for kardenwort_controller."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Dict, FrozenSet, Mapping, Optional, Pattern, Sequence, Tuple


WORKER_STATUS_RE: Pattern[str] = re.compile(r"^/(?:api/v1/)?session(?:s)?/([0-9a-zA-Z_\-]+)/worker_status$")
SESSION_TSV_RE: Pattern[str] = re.compile(r"^/(?:api/v1/admin/sessions|api/v1/sessions|sessions)/([0-9a-zA-Z_\-]+)/tsv$")
ROOT_SESSION_QUERY_KEYS: Tuple[str, ...] = ("text", "session_zid", "zid", "project_id", "project")
ROOT_LOOKUP_HANDLER_NAME = "_route_lookup_or_session_render"


@dataclass(frozen=True)
class RouteSpec:
    """Declarative specification for an exact HTTP route path."""

    path: str
    methods: Tuple[str, ...]
    handler_name: str
    domain: str


@dataclass(frozen=True)
class PrefixRouteSpec:
    """Declarative specification for a prefix-matched HTTP route."""

    prefix: str
    methods: Tuple[str, ...]
    handler_name: str
    domain: str


@dataclass(frozen=True)
class PatternRouteSpec:
    """Declarative specification for a regex-matched HTTP route."""

    name: str
    pattern: Pattern[str]
    methods: Tuple[str, ...]
    handler_name: str
    domain: str


@dataclass(frozen=True)
class ResolvedRoute:
    """Resolved route target returned by resolve_route."""

    handler_name: str
    domain: str
    match: Optional[re.Match[str]] = None


_GET_OPT: Tuple[str, ...] = ("GET", "OPTIONS")
_POST_OPT: Tuple[str, ...] = ("POST", "OPTIONS")
_GET_POST_OPT: Tuple[str, ...] = ("GET", "POST", "OPTIONS")


EXACT_ROUTE_TABLE: Tuple[RouteSpec, ...] = (
    # Health & lifecycle
    RouteSpec("/health", _GET_OPT, "_route_health", "health"),
    RouteSpec("/api/v1/health", _GET_OPT, "_route_health", "health"),
    RouteSpec("/api/v1/shutdown", _POST_OPT, "_route_shutdown", "health"),
    RouteSpec("/admin/shutdown", _POST_OPT, "_route_shutdown", "health"),
    # SSE streaming
    RouteSpec("/events", _GET_OPT, "_route_events", "sse"),
    RouteSpec("/api/v1/events", _GET_OPT, "_route_events", "sse"),
    RouteSpec("/api/v1/events/subscriptions", _POST_OPT, "_route_events_subscriptions", "sse"),
    # State & preferences (handled via STATE_ROUTES -> _state_request)
    RouteSpec("/api/v1/config", _GET_POST_OPT, "_state_request", "state"),
    RouteSpec("/api/v1/client-view", _POST_OPT, "_state_request", "state"),
    RouteSpec("/api/v1/browser-state/import", _POST_OPT, "_state_request", "state"),
    RouteSpec("/api/v1/set-language", _POST_OPT, "_state_request", "state"),
    # Session lifecycle & mutations
    RouteSpec("/session/create", _POST_OPT, "_route_session_create", "session"),
    RouteSpec("/internal/selection", _POST_OPT, "_route_internal_selection", "session"),
    RouteSpec("/internal/stage", _POST_OPT, "_route_internal_stage", "session"),
    RouteSpec("/session/save", _POST_OPT, "_route_session_save", "session"),
    RouteSpec("/session/save-receipt", _POST_OPT, "_route_session_save", "session"),
    RouteSpec("/session/retext", _POST_OPT, "_route_session_retext", "session"),
    RouteSpec("/session/reword", _POST_OPT, "_route_session_reword", "session"),
    RouteSpec("/session/retry", _POST_OPT, "_route_session_retry", "session"),
    RouteSpec("/session/export", _POST_OPT, "_route_session_export", "session"),
    RouteSpec("/session/progressive/enqueue", _POST_OPT, "_route_progressive_enqueue", "session"),
    RouteSpec("/api/v1/queue/status", _GET_OPT, "_route_queue_status", "session"),
    RouteSpec("/session/queue/status", _GET_OPT, "_route_queue_status", "session"),
    RouteSpec("/queue/status", _GET_OPT, "_route_queue_status", "session"),
    RouteSpec("/session/status", _GET_OPT, "_route_session_status", "session"),
    # Render, language verification, lookup & GoldenDict
    RouteSpec("/api/v1/render", _GET_POST_OPT, "_route_api_render", "render"),
    RouteSpec("/render", _GET_POST_OPT, "_route_api_render", "render"),
    RouteSpec("/verify-language", _GET_OPT, "_route_verify_language", "language"),
    RouteSpec("/lookup", _GET_OPT, "_route_lookup_or_session_render", "lookup"),
    RouteSpec("/session/render", _GET_OPT, "_route_lookup_or_session_render", "lookup"),
    RouteSpec("/api/v1/lookup", _GET_OPT, "_route_api_lookup", "lookup"),
    RouteSpec("/api/v1/tag", _POST_OPT, "_route_api_tag", "lookup"),
    RouteSpec("/api/v1/export", _POST_OPT, "_route_api_export", "lookup"),
    RouteSpec("/api/v1/confirm-language", _POST_OPT, "_route_confirm_language", "language"),
    RouteSpec("/api/v1/spawn-tabs", _POST_OPT, "_route_spawn_tabs", "render"),
    # Audio synthesis & host-play aliases
    RouteSpec("/api/v1/audio/synthesize", _POST_OPT, "_route_audio", "audio"),
    RouteSpec("/api/v1/audio/play", _POST_OPT, "_route_audio", "audio"),
    RouteSpec("/session/play", _POST_OPT, "_route_audio", "audio"),
    # Admin UI & static web shell
    RouteSpec("/admin", _GET_OPT, "_route_admin_page", "admin"),
    RouteSpec("/admin/", _GET_OPT, "_route_admin_page", "admin"),
    RouteSpec("/admin.css", _GET_OPT, "_route_static_assets", "static"),
    RouteSpec("/admin.js", _GET_OPT, "_route_static_assets", "static"),
    RouteSpec("/", _GET_OPT, "_route_static_web", "static"),
    RouteSpec("/index.html", _GET_OPT, "_route_static_web", "static"),
    RouteSpec("/favicon.ico", _GET_OPT, "_route_static_web", "static"),
    # Admin projects
    RouteSpec("/api/v1/admin/projects", _GET_POST_OPT, "_route_admin_projects", "admin"),
    RouteSpec("/api/v1/admin/projects/update", _POST_OPT, "_route_admin_projects_update", "admin"),
    RouteSpec("/api/v1/admin/projects/delete", _POST_OPT, "_route_admin_projects_delete", "admin"),
    RouteSpec("/api/v1/admin/projects/link", _POST_OPT, "_route_admin_projects_link", "admin"),
    RouteSpec("/api/v1/admin/projects/batch-link", _POST_OPT, "_route_admin_projects_batch_link", "admin"),
    RouteSpec("/api/v1/admin/projects/unlink", _POST_OPT, "_route_admin_projects_unlink", "admin"),
    RouteSpec("/api/v1/admin/projects/reorder", _POST_OPT, "_route_admin_projects_reorder", "admin"),
    RouteSpec("/api/v1/admin/projects/export-deck", _POST_OPT, "_route_admin_projects_export_deck", "admin"),
    RouteSpec("/api/v1/admin/projects/synthesize", _GET_POST_OPT, "_route_admin_projects_synthesize", "admin"),
    # Admin sessions, trash, backup & maintenance
    RouteSpec("/api/v1/admin/sessions", _GET_OPT, "_route_admin_sessions", "admin"),
    RouteSpec("/api/v1/admin/sessions/delete", _POST_OPT, "_route_admin_sessions_delete", "admin"),
    RouteSpec("/api/v1/admin/sessions/batch-delete", _POST_OPT, "_route_admin_sessions_batch_delete", "admin"),
    RouteSpec("/api/v1/sessions/import-tsv", _POST_OPT, "_route_import_tsv", "admin"),
    RouteSpec("/api/v1/admin/sessions/import-tsv", _POST_OPT, "_route_import_tsv", "admin"),
    RouteSpec("/api/v1/admin/trash", _GET_OPT, "_route_admin_trash", "admin"),
    RouteSpec("/api/v1/admin/trash/restore", _POST_OPT, "_route_admin_trash_restore", "admin"),
    RouteSpec("/api/v1/admin/trash/purge", _POST_OPT, "_route_admin_trash_purge", "admin"),
    RouteSpec("/api/v1/admin/backup/snapshot", _POST_OPT, "_route_backup_snapshot", "admin"),
    RouteSpec("/api/v1/admin/backup/dump.sql", _GET_OPT, "_route_backup_dump_sql", "admin"),
    RouteSpec("/api/v1/admin/db/vacuum", _POST_OPT, "_route_db_vacuum", "admin"),
    RouteSpec("/api/v1/admin/telemetry", _GET_OPT, "_route_admin_telemetry", "admin"),
)

PREFIX_ROUTE_TABLE: Tuple[PrefixRouteSpec, ...] = (
    PrefixRouteSpec("/assets/", _GET_OPT, "_route_static_assets", "static"),
    PrefixRouteSpec("/css/", _GET_OPT, "_route_static_web", "static"),
    PrefixRouteSpec("/js/", _GET_OPT, "_route_static_web", "static"),
    PrefixRouteSpec("/web/", _GET_OPT, "_route_static_web", "static"),
)

PATTERN_ROUTE_TABLE: Tuple[PatternRouteSpec, ...] = (
    PatternRouteSpec("worker_status", WORKER_STATUS_RE, _GET_OPT, "_route_worker_status", "session"),
    PatternRouteSpec("session_tsv", SESSION_TSV_RE, _GET_OPT, "_route_session_tsv", "admin"),
)

EXACT_ROUTES_BY_PATH: Dict[str, RouteSpec] = {spec.path: spec for spec in EXACT_ROUTE_TABLE}
ROUTE_ALLOWED_METHODS: Dict[str, Tuple[str, ...]] = {spec.path: spec.methods for spec in EXACT_ROUTE_TABLE}


def is_root_session_query(qs: Mapping[str, Sequence[str]]) -> bool:
    """Return True when root '/' carries a lookup/session/project query parameter."""
    return any(bool((qs.get(key) or (None,))[0]) for key in ROOT_SESSION_QUERY_KEYS)


def _match_prefix_spec(path: str) -> Optional[PrefixRouteSpec]:
    for spec in PREFIX_ROUTE_TABLE:
        if path.startswith(spec.prefix):
            return spec
    return None


def _match_pattern_spec(path: str) -> Optional[Tuple[PatternRouteSpec, re.Match[str]]]:
    for spec in PATTERN_ROUTE_TABLE:
        matched = spec.pattern.match(path)
        if matched is not None:
            return spec, matched
    return None


def allowed_methods_for_path(path: str) -> Optional[Tuple[str, ...]]:
    """Return allowed HTTP methods for path from the declarative route tables."""
    direct = ROUTE_ALLOWED_METHODS.get(path)
    if direct is not None:
        return direct
    prefix_spec = _match_prefix_spec(path)
    if prefix_spec is not None:
        return prefix_spec.methods
    pattern_hit = _match_pattern_spec(path)
    if pattern_hit is not None:
        return pattern_hit[0].methods
    return None


def resolve_route(path: str, qs: Mapping[str, Sequence[str]]) -> Optional[ResolvedRoute]:
    """Resolve an HTTP request path and query dict to a declarative handler target."""
    if path == "/" and is_root_session_query(qs):
        return ResolvedRoute(ROOT_LOOKUP_HANDLER_NAME, "lookup")
    exact = EXACT_ROUTES_BY_PATH.get(path)
    if exact is not None:
        return ResolvedRoute(exact.handler_name, exact.domain)
    prefix_spec = _match_prefix_spec(path)
    if prefix_spec is not None:
        return ResolvedRoute(prefix_spec.handler_name, prefix_spec.domain)
    pattern_hit = _match_pattern_spec(path)
    if pattern_hit is not None:
        return ResolvedRoute(pattern_hit[0].handler_name, pattern_hit[0].domain, match=pattern_hit[1])
    return None


def all_declared_exact_paths() -> FrozenSet[str]:
    """Return the immutable set of all exact paths in EXACT_ROUTE_TABLE."""
    return frozenset(EXACT_ROUTES_BY_PATH)


def all_declared_handler_names() -> FrozenSet[str]:
    """Return every ControllerRequestHandler method name referenced by route tables."""
    exact_names = {spec.handler_name for spec in EXACT_ROUTE_TABLE}
    prefix_names = {spec.handler_name for spec in PREFIX_ROUTE_TABLE}
    pattern_names = {spec.handler_name for spec in PATTERN_ROUTE_TABLE}
    return frozenset(exact_names | prefix_names | pattern_names | {ROOT_LOOKUP_HANDLER_NAME})
