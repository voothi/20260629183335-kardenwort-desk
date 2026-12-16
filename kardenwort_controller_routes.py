"""Declarative HTTP route registry and pure dispatcher resolution for kardenwort_controller."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Dict, FrozenSet, Mapping, Optional, Pattern, Sequence, Tuple


WORKER_STATUS_RE: Pattern[str] = re.compile(r"^/(?:api/v1/)?session(?:s)?/([0-9a-zA-Z_\-]+)/worker_status$")
SESSION_TSV_RE: Pattern[str] = re.compile(
    r"^/(?:api/v1/admin/sessions|api/v1/sessions|sessions)/([0-9a-zA-Z_\-]+)/tsv$"
)
ROOT_SESSION_QUERY_KEYS: Tuple[str, ...] = ("text", "session_zid", "zid", "project_id", "project")
ROOT_LOOKUP_HANDLER_NAME = "_route_lookup_or_session_render"


VALID_AUTH_POLICIES: FrozenSet[str] = frozenset({
    "token_required",
    "browser_or_token",
    "get_public_post_token",
    "optional_token_redacted",
    "public",
})


@dataclass(frozen=True)
class RouteSpec:
    """Declarative specification for an exact HTTP route path."""

    path: str
    methods: Tuple[str, ...]
    handler_name: str
    domain: str
    auth_policy: str = "token_required"


@dataclass(frozen=True)
class PrefixRouteSpec:
    """Declarative specification for a prefix-matched HTTP route."""

    prefix: str
    methods: Tuple[str, ...]
    handler_name: str
    domain: str
    auth_policy: str = "public"


@dataclass(frozen=True)
class PatternRouteSpec:
    """Declarative specification for a regex-matched HTTP route."""

    name: str
    pattern: Pattern[str]
    methods: Tuple[str, ...]
    handler_name: str
    domain: str
    auth_policy: str = "token_required"


@dataclass(frozen=True)
class ResolvedRoute:
    """Resolved route target returned by resolve_route."""

    handler_name: str
    domain: str
    match: Optional[re.Match[str]] = None
    auth_policy: str = "token_required"


_GET_OPT: Tuple[str, ...] = ("GET", "OPTIONS")
_POST_OPT: Tuple[str, ...] = ("POST", "OPTIONS")
_GET_POST_OPT: Tuple[str, ...] = ("GET", "POST", "OPTIONS")
_AUTH_PUBLIC = "public"
_AUTH_TOKEN = "token_required"
_AUTH_BROWSER = "browser_or_token"
_AUTH_GET_PUBLIC_POST_TOKEN = "get_public_post_token"
_AUTH_OPTIONAL_REDACTED = "optional_token_redacted"


EXACT_ROUTE_TABLE: Tuple[RouteSpec, ...] = (
    # Health & lifecycle
    RouteSpec("/health", _GET_OPT, "_route_health", "health", _AUTH_PUBLIC),
    RouteSpec("/api/v1/health", _GET_OPT, "_route_health", "health", _AUTH_PUBLIC),
    RouteSpec("/api/v1/shutdown", _POST_OPT, "_route_shutdown", "health", _AUTH_TOKEN),
    RouteSpec("/admin/shutdown", _POST_OPT, "_route_shutdown", "health", _AUTH_TOKEN),
    # SSE streaming
    RouteSpec("/events", _GET_OPT, "_route_events", "sse", _AUTH_TOKEN),
    RouteSpec("/api/v1/events", _GET_OPT, "_route_events", "sse", _AUTH_TOKEN),
    RouteSpec("/api/v1/events/subscriptions", _POST_OPT, "_route_events_subscriptions", "sse", _AUTH_TOKEN),
    # State & preferences (handled via STATE_ROUTES -> _state_request)
    RouteSpec("/api/v1/config", _GET_POST_OPT, "_state_request", "state", _AUTH_GET_PUBLIC_POST_TOKEN),
    RouteSpec("/api/v1/client-view", _POST_OPT, "_state_request", "state", _AUTH_TOKEN),
    RouteSpec("/api/v1/browser-state/import", _POST_OPT, "_state_request", "state", _AUTH_TOKEN),
    RouteSpec("/api/v1/set-language", _POST_OPT, "_state_request", "state", _AUTH_TOKEN),
    # Session lifecycle & mutations
    RouteSpec("/session/create", _POST_OPT, "_route_session_create", "session", _AUTH_TOKEN),
    RouteSpec("/internal/selection", _POST_OPT, "_route_internal_selection", "session", _AUTH_TOKEN),
    RouteSpec("/internal/stage", _POST_OPT, "_route_internal_stage", "session", _AUTH_TOKEN),
    RouteSpec("/session/save", _POST_OPT, "_route_session_save", "session", _AUTH_TOKEN),
    RouteSpec("/session/save-receipt", _POST_OPT, "_route_session_save", "session", _AUTH_TOKEN),
    RouteSpec("/session/retext", _POST_OPT, "_route_session_retext", "session", _AUTH_TOKEN),
    RouteSpec("/session/reword", _POST_OPT, "_route_session_reword", "session", _AUTH_TOKEN),
    RouteSpec("/session/retry", _POST_OPT, "_route_session_retry", "session", _AUTH_TOKEN),
    RouteSpec("/session/export", _POST_OPT, "_route_session_export", "session", _AUTH_TOKEN),
    RouteSpec("/session/progressive/enqueue", _POST_OPT, "_route_progressive_enqueue", "session", _AUTH_TOKEN),
    RouteSpec("/api/v1/queue/status", _GET_OPT, "_route_queue_status", "session", _AUTH_OPTIONAL_REDACTED),
    RouteSpec("/session/queue/status", _GET_OPT, "_route_queue_status", "session", _AUTH_OPTIONAL_REDACTED),
    RouteSpec("/queue/status", _GET_OPT, "_route_queue_status", "session", _AUTH_OPTIONAL_REDACTED),
    RouteSpec("/session/status", _GET_OPT, "_route_session_status", "session", _AUTH_TOKEN),
    # Render, language verification, lookup & GoldenDict
    RouteSpec("/api/v1/render", _GET_POST_OPT, "_route_api_render", "render", _AUTH_TOKEN),
    RouteSpec("/render", _GET_POST_OPT, "_route_api_render", "render", _AUTH_TOKEN),
    RouteSpec("/verify-language", _GET_OPT, "_route_verify_language", "language", _AUTH_BROWSER),
    RouteSpec("/lookup", _GET_OPT, "_route_lookup_or_session_render", "lookup", _AUTH_BROWSER),
    RouteSpec("/session/render", _GET_OPT, "_route_lookup_or_session_render", "lookup", _AUTH_BROWSER),
    RouteSpec("/api/v1/lookup", _GET_OPT, "_route_api_lookup", "lookup", _AUTH_TOKEN),
    RouteSpec("/api/v1/tag", _POST_OPT, "_route_api_tag", "lookup", _AUTH_TOKEN),
    RouteSpec("/api/v1/export", _POST_OPT, "_route_api_export", "lookup", _AUTH_TOKEN),
    RouteSpec("/api/v1/confirm-language", _POST_OPT, "_route_confirm_language", "language", _AUTH_TOKEN),
    RouteSpec("/api/v1/spawn-tabs", _POST_OPT, "_route_spawn_tabs", "render", _AUTH_TOKEN),
    # Audio synthesis & host-play aliases
    RouteSpec("/api/v1/audio/synthesize", _POST_OPT, "_route_audio", "audio", _AUTH_TOKEN),
    RouteSpec("/api/v1/audio/play", _POST_OPT, "_route_audio", "audio", _AUTH_TOKEN),
    RouteSpec("/session/play", _POST_OPT, "_route_audio", "audio", _AUTH_TOKEN),
    # Admin UI & static web shell
    RouteSpec("/admin", _GET_OPT, "_route_admin_page", "admin", _AUTH_BROWSER),
    RouteSpec("/admin/", _GET_OPT, "_route_admin_page", "admin", _AUTH_BROWSER),
    RouteSpec("/admin.css", _GET_OPT, "_route_static_assets", "static", _AUTH_PUBLIC),
    RouteSpec("/admin.js", _GET_OPT, "_route_static_assets", "static", _AUTH_PUBLIC),
    RouteSpec("/", _GET_OPT, "_route_static_web", "static", _AUTH_PUBLIC),
    RouteSpec("/index.html", _GET_OPT, "_route_static_web", "static", _AUTH_PUBLIC),
    RouteSpec("/favicon.ico", _GET_OPT, "_route_static_web", "static", _AUTH_PUBLIC),
    # Admin projects
    RouteSpec("/api/v1/admin/projects", _GET_POST_OPT, "_route_admin_projects", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/projects/update", _POST_OPT, "_route_admin_projects_update", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/projects/delete", _POST_OPT, "_route_admin_projects_delete", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/projects/link", _POST_OPT, "_route_admin_projects_link", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/projects/batch-link", _POST_OPT, "_route_admin_projects_batch_link", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/projects/unlink", _POST_OPT, "_route_admin_projects_unlink", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/projects/reorder", _POST_OPT, "_route_admin_projects_reorder", "admin", _AUTH_TOKEN),
    RouteSpec(
        "/api/v1/admin/projects/export-deck", _POST_OPT, "_route_admin_projects_export_deck", "admin", _AUTH_TOKEN
    ),
    RouteSpec(
        "/api/v1/admin/projects/synthesize", _GET_POST_OPT, "_route_admin_projects_synthesize", "admin", _AUTH_TOKEN
    ),
    # Admin sessions, trash, backup & maintenance
    RouteSpec("/api/v1/admin/sessions", _GET_OPT, "_route_admin_sessions", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/sessions/delete", _POST_OPT, "_route_admin_sessions_delete", "admin", _AUTH_TOKEN),
    RouteSpec(
        "/api/v1/admin/sessions/batch-delete", _POST_OPT, "_route_admin_sessions_batch_delete", "admin", _AUTH_TOKEN
    ),
    RouteSpec("/api/v1/sessions/import-tsv", _POST_OPT, "_route_import_tsv", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/sessions/import-tsv", _POST_OPT, "_route_import_tsv", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/trash", _GET_OPT, "_route_admin_trash", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/trash/restore", _POST_OPT, "_route_admin_trash_restore", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/trash/purge", _POST_OPT, "_route_admin_trash_purge", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/backup/snapshot", _POST_OPT, "_route_backup_snapshot", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/backup/dump.sql", _GET_OPT, "_route_backup_dump_sql", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/db/vacuum", _POST_OPT, "_route_db_vacuum", "admin", _AUTH_TOKEN),
    RouteSpec("/api/v1/admin/telemetry", _GET_OPT, "_route_admin_telemetry", "admin", _AUTH_TOKEN),
)

PREFIX_ROUTE_TABLE: Tuple[PrefixRouteSpec, ...] = (
    PrefixRouteSpec("/assets/", _GET_OPT, "_route_static_assets", "static", _AUTH_PUBLIC),
    PrefixRouteSpec("/css/", _GET_OPT, "_route_static_web", "static", _AUTH_PUBLIC),
    PrefixRouteSpec("/js/", _GET_OPT, "_route_static_web", "static", _AUTH_PUBLIC),
    PrefixRouteSpec("/web/", _GET_OPT, "_route_static_web", "static", _AUTH_PUBLIC),
)

PATTERN_ROUTE_TABLE: Tuple[PatternRouteSpec, ...] = (
    PatternRouteSpec("worker_status", WORKER_STATUS_RE, _GET_OPT, "_route_worker_status", "session", _AUTH_TOKEN),
    PatternRouteSpec("session_tsv", SESSION_TSV_RE, _GET_OPT, "_route_session_tsv", "admin", _AUTH_TOKEN),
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


def auth_policy_for_path(path: str, qs: Optional[Mapping[str, Sequence[str]]] = None) -> Optional[str]:
    """Return declared authentication policy for path from the route tables."""
    if path == "/" and qs and is_root_session_query(qs):
        return _AUTH_BROWSER
    exact = EXACT_ROUTES_BY_PATH.get(path)
    if exact is not None:
        return exact.auth_policy
    prefix_spec = _match_prefix_spec(path)
    if prefix_spec is not None:
        return prefix_spec.auth_policy
    pattern_hit = _match_pattern_spec(path)
    if pattern_hit is not None:
        return pattern_hit[0].auth_policy
    return None


def resolve_route(path: str, qs: Mapping[str, Sequence[str]]) -> Optional[ResolvedRoute]:
    """Resolve an HTTP request path and query dict to a declarative handler target."""
    if path == "/" and is_root_session_query(qs):
        return ResolvedRoute(ROOT_LOOKUP_HANDLER_NAME, "lookup", auth_policy=_AUTH_BROWSER)
    exact = EXACT_ROUTES_BY_PATH.get(path)
    if exact is not None:
        return ResolvedRoute(exact.handler_name, exact.domain, auth_policy=exact.auth_policy)
    prefix_spec = _match_prefix_spec(path)
    if prefix_spec is not None:
        return ResolvedRoute(prefix_spec.handler_name, prefix_spec.domain, auth_policy=prefix_spec.auth_policy)
    pattern_hit = _match_pattern_spec(path)
    if pattern_hit is not None:
        return ResolvedRoute(
            pattern_hit[0].handler_name,
            pattern_hit[0].domain,
            match=pattern_hit[1],
            auth_policy=pattern_hit[0].auth_policy,
        )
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
