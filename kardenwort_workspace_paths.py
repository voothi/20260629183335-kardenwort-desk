"""Pure workspace-root path resolver for Kardenwort monorepo and transition checkouts."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePath
from typing import Callable, Mapping, Optional, Tuple, Union


PathLikeValue = Union[str, PurePath]
ExistsPredicate = Callable[[PurePath], bool]

ENV_MONOREPO_ROOT = "KARDENWORT_MONOREPO_ROOT"
ENV_REPO_ROOT = "KARDENWORT_REPO_ROOT"

COMPONENT_ENV_VARS: Mapping[str, str] = {
    "desk": ENV_REPO_ROOT,
    "ahk_host": "KARDENWORT_NATIVE_REPO",
    "tts_cli": "KARDENWORT_TTS_CLI_REPO",
    "anki_importer": "KARDENWORT_IMPORTER_REPO",
    "anki_templates": "KARDENWORT_TEMPLATES_REPO",
    "intellifiller": "KARDENWORT_INTELLIFILLER_REPO",
    "anki_gtts_player": "KARDENWORT_GTTS_PLAYER_REPO",
    "contracts": "KARDENWORT_CONTRACTS_REPO",
    "core_nlp": "KARDENWORT_CORE_REPO",
    "deep_translator_lib": "KARDENWORT_TRANSLATOR_LIB_REPO",
    "deep_translator_server": "KARDENWORT_TRANSLATOR_REPO",
    "ankiconnect": "KARDENWORT_ANKICONNECT_REPO",
    "argotranslate": "KARDENWORT_ARGOTRANSLATE_REPO",
    "piper_tts": "KARDENWORT_PIPER_TTS_REPO",
    "venvs": "KARDENWORT_VENVS_ROOT",
}

MONOREPO_COMPONENT_RELPATHS: Mapping[str, Tuple[str, ...]] = {
    "desk": ("apps", "desk"),
    "ahk_host": ("apps", "ahk-host"),
    "tts_cli": ("apps", "tts-cli"),
    "anki_importer": ("apps", "anki-importer"),
    "anki_templates": ("apps", "anki-templates"),
    "intellifiller": ("apps", "intellifiller"),
    "anki_gtts_player": ("apps", "anki-gtts-player"),
    "contracts": ("packages", "contracts"),
    "core_nlp": ("packages", "core-nlp"),
    "deep_translator_lib": ("vendor", "deep-translator", "lib"),
    "deep_translator_server": ("vendor", "deep-translator", "server"),
    "ankiconnect": ("vendor", "ankiconnect"),
    "argotranslate": ("vendor", "argotranslate"),
    "piper_tts": ("vendor", "piper-tts"),
    "venvs": (".venvs",),
}

MONOREPO_VENV_INTERPRETERS: Mapping[str, Tuple[str, ...]] = {
    "desk-313": (".venvs", "desk-313", "Scripts", "python.exe"),
    "argos-312": (".venvs", "argos-312", "Scripts", "python.exe"),
    "spacy-39": (".venvs", "spacy-39", "Scripts", "python.exe"),
    "core-312": (".venvs", "core-312", "Scripts", "python.exe"),
}

MONOREPO_ENV_KEY_RELPATHS: Mapping[str, Tuple[str, ...]] = {
    "kardenwort_python": (".venvs", "spacy-39", "Scripts", "python.exe"),
    "kardenwort_workspace": ("packages", "core-nlp"),
    "deep_translator_python": (".venvs", "desk-313", "Scripts", "python.exe"),
    "translate_google_script": ("vendor", "deep-translator", "server", "translate_google.py"),
    "translate_deepl_script": ("vendor", "deep-translator", "server", "translate_deepl.py"),
    "argotranslate_python": (".venvs", "argos-312", "Scripts", "python.exe"),
    "argotranslate_script": (".venvs", "argos-312", "Scripts", "argos-translate"),
    "intellifiller_headless": ("apps", "intellifiller", "IntelliFiller", "headless_entrypoint.py"),
    "anki_tts_cli": ("apps", "tts-cli", "anki-tts-cli.py"),
}


@dataclass(frozen=True)
class WorkspaceLayout:
    """Resolved workspace root metadata for monorepo or transition checkouts."""

    desk_root: PurePath
    monorepo_root: Optional[PurePath]

    @property
    def is_monorepo(self) -> bool:
        return self.monorepo_root is not None


@dataclass(frozen=True)
class SidecarLaunchPaths:
    """Resolved workspace and entrypoint script paths for Desk sidecar processes."""

    kardenwort_workspace: PurePath
    spacy_script: PurePath
    translation_script: PurePath
    intellifiller_script: PurePath


def _validate_single_line_path(raw: str, label: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{label} must be a string path")
    if "\n" in raw or "\r" in raw:
        raise ValueError(f"{label} must be a single-line path")
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{label} must be a non-empty path")
    return cleaned


def _coerce_path(
    value: PathLikeValue,
    template: Optional[PurePath] = None,
    label: str = "path",
) -> PurePath:
    if isinstance(value, PurePath):
        return value
    cleaned = _validate_single_line_path(value, label)
    return type(template)(cleaned) if template is not None else Path(cleaned)


def _default_path_exists(candidate: PurePath) -> bool:
    return isinstance(candidate, Path) and candidate.exists()


def _join_relparts(base: PurePath, parts: Tuple[str, ...]) -> PurePath:
    current = base
    for part in parts:
        current = current / part
    return current


def _is_monorepo_root(candidate: PurePath, exists: ExistsPredicate) -> bool:
    desk_entry = _join_relparts(candidate, ("apps", "desk", "kardenwort_desk.py"))
    if not exists(desk_entry):
        return False
    return bool(exists(candidate / "packages") or exists(candidate / "vendor"))


def _read_env_override(
    env_map: Mapping[str, str],
    var_name: str,
    template: PurePath,
) -> Optional[PurePath]:
    raw = env_map.get(var_name)
    if raw is None:
        return None
    text = str(raw)
    if "\n" in text or "\r" in text:
        raise ValueError(f"{var_name} must be a single-line path")
    if not text.strip():
        return None
    return _coerce_path(text, template=template, label=var_name)


def _optional_explicit_override(
    raw: Optional[PathLikeValue],
    base: PurePath,
    label: str,
) -> Optional[PurePath]:
    if raw is None:
        return None
    if isinstance(raw, PurePath):
        candidate = raw
    else:
        text = str(raw)
        if "\n" in text or "\r" in text:
            raise ValueError(f"{label} must be a single-line path")
        if not text.strip():
            return None
        candidate = _coerce_path(text, template=base, label=label)
    return candidate if candidate.is_absolute() else base / candidate


def detect_monorepo_root(
    start_path: PathLikeValue,
    *,
    env: Optional[Mapping[str, str]] = None,
    path_exists: Optional[ExistsPredicate] = None,
) -> Optional[PurePath]:
    """Return the enclosing Kardenwort monorepo root, or None in standalone checkouts."""
    start = _coerce_path(start_path, label="start_path")
    env_map = os.environ if env is None else env
    override = _read_env_override(env_map, ENV_MONOREPO_ROOT, start)
    if override is not None:
        return override
    exists = _default_path_exists if path_exists is None else path_exists
    for candidate in (start, *start.parents):
        if _is_monorepo_root(candidate, exists):
            return candidate
    return None


def resolve_workspace_layout(
    start_path: PathLikeValue,
    *,
    env: Optional[Mapping[str, str]] = None,
    path_exists: Optional[ExistsPredicate] = None,
) -> WorkspaceLayout:
    """Resolve Desk and enclosing monorepo roots for start_path."""
    start = _coerce_path(start_path, label="start_path")
    root = detect_monorepo_root(start, env=env, path_exists=path_exists)
    desk_root = (
        _join_relparts(root, MONOREPO_COMPONENT_RELPATHS["desk"])
        if root is not None
        else start
    )
    return WorkspaceLayout(desk_root=desk_root, monorepo_root=root)


def _resolve_component_default(
    component: str,
    start: PurePath,
    env_map: Mapping[str, str],
    path_exists: Optional[ExistsPredicate],
    fallback_dir: Optional[PurePath],
) -> PurePath:
    root = detect_monorepo_root(start, env=env_map, path_exists=path_exists)
    if root is not None:
        return _join_relparts(root, MONOREPO_COMPONENT_RELPATHS[component])
    if fallback_dir is not None:
        return fallback_dir
    raise ValueError(
        f"Cannot resolve workspace component {component!r} outside a monorepo "
        "without an explicit override or environment variable."
    )


def resolve_component_path(
    component: str,
    start_path: PathLikeValue,
    *,
    env: Optional[Mapping[str, str]] = None,
    path_exists: Optional[ExistsPredicate] = None,
    explicit_override: Optional[PathLikeValue] = None,
    fallback_dir: Optional[PurePath] = None,
) -> PurePath:
    """Resolve a canonical monorepo component path with strict precedence."""
    if component not in MONOREPO_COMPONENT_RELPATHS:
        raise ValueError(f"Unknown workspace component: {component!r}")
    start = _coerce_path(start_path, label="start_path")
    explicit = _optional_explicit_override(explicit_override, start, component)
    if explicit is not None:
        return explicit
    env_map = os.environ if env is None else env
    env_path = _read_env_override(env_map, COMPONENT_ENV_VARS[component], start)
    if env_path is not None:
        return env_path
    return _resolve_component_default(component, start, env_map, path_exists, fallback_dir)


def resolve_venv_python(
    venv_name: str,
    start_path: PathLikeValue,
    *,
    env: Optional[Mapping[str, str]] = None,
    path_exists: Optional[ExistsPredicate] = None,
) -> PurePath:
    """Resolve a named multi-Python interpreter under the workspace .venvs/ root."""
    if venv_name not in MONOREPO_VENV_INTERPRETERS:
        raise ValueError(f"Unknown workspace virtualenv: {venv_name!r}")
    venvs_root = resolve_component_path(
        "venvs",
        start_path,
        env=env,
        path_exists=path_exists,
    )
    return _join_relparts(venvs_root, MONOREPO_VENV_INTERPRETERS[venv_name][1:])


def resolve_config_environment_path(
    key: str,
    raw_value: Optional[str],
    base_dir: PathLikeValue,
    *,
    env: Optional[Mapping[str, str]] = None,
    path_exists: Optional[ExistsPredicate] = None,
) -> Optional[PurePath]:
    """Resolve a [environment] config path relative to base_dir or detected monorepo root."""
    base = _coerce_path(base_dir, label="base_dir")
    explicit = _optional_explicit_override(raw_value, base, key)
    if explicit is not None:
        return explicit
    rel_parts = MONOREPO_ENV_KEY_RELPATHS.get(key)
    if rel_parts is None:
        return None
    root = detect_monorepo_root(base, env=env, path_exists=path_exists)
    return _join_relparts(root, rel_parts) if root is not None else None


def resolve_kardenwort_workspace(
    resolved_paths: Optional[Mapping[str, object]],
    base_dir: PathLikeValue,
    *,
    env: Optional[Mapping[str, str]] = None,
    path_exists: Optional[ExistsPredicate] = None,
    fallback_dir: Optional[PurePath] = None,
) -> PurePath:
    """Resolve the Core NLP workspace root from config, env, monorepo, or caller fallback."""
    base = _coerce_path(base_dir, label="base_dir")
    raw_ws = resolved_paths.get("kardenwort_workspace") if isinstance(resolved_paths, Mapping) else None
    explicit = raw_ws if isinstance(raw_ws, (str, PurePath)) else None
    default_fb = base if fallback_dir is None else fallback_dir
    return resolve_component_path(
        "core_nlp",
        base,
        env=env,
        path_exists=path_exists,
        explicit_override=explicit,
        fallback_dir=default_fb,
    )


def _configured_translator_server_script(
    desk_dir: PurePath,
    resolved_paths: Mapping[str, object],
) -> Optional[PurePath]:
    raw_server = resolved_paths.get("translate_server_script")
    if isinstance(raw_server, (str, PurePath)):
        explicit = _optional_explicit_override(raw_server, desk_dir, "translate_server_script")
        if explicit is not None:
            return explicit
    for key in ("translate_google_script", "translate_deepl_script"):
        raw_script = resolved_paths.get(key)
        if isinstance(raw_script, (str, PurePath)):
            script_path = _optional_explicit_override(raw_script, desk_dir, key)
            if script_path is not None:
                return script_path.parent / "translate_server.py"
    return None


def _resolve_translation_script(
    desk_dir: PurePath,
    resolved_paths: Mapping[str, object],
    env_map: Mapping[str, str],
    exists: ExistsPredicate,
) -> PurePath:
    configured = _configured_translator_server_script(desk_dir, resolved_paths)
    if configured is not None:
        return configured
    server_dir = resolve_component_path(
        "deep_translator_server",
        desk_dir,
        env=env_map,
        path_exists=exists,
        fallback_dir=desk_dir,
    )
    server_script = server_dir / "translate_server.py"
    if exists(server_script):
        return server_script
    root = detect_monorepo_root(desk_dir, env=env_map, path_exists=exists)
    if root is not None:
        lib_script = _join_relparts(root, MONOREPO_COMPONENT_RELPATHS["deep_translator_lib"]) / "translate_server.py"
        if exists(lib_script):
            return lib_script
    return server_script


def _resolve_intellifiller_script(
    desk_dir: PurePath,
    resolved_paths: Mapping[str, object],
    env_map: Mapping[str, str],
    exists: ExistsPredicate,
) -> PurePath:
    raw_script = resolved_paths.get("intellifiller_headless")
    if isinstance(raw_script, (str, PurePath)):
        explicit = _optional_explicit_override(raw_script, desk_dir, "intellifiller_headless")
        if explicit is not None and exists(explicit):
            return explicit
    intelli_ws = resolve_component_path(
        "intellifiller",
        desk_dir,
        env=env_map,
        path_exists=exists,
        fallback_dir=desk_dir,
    )
    nested = intelli_ws / "IntelliFiller" / "headless_entrypoint.py"
    if exists(nested):
        return nested
    flat = intelli_ws / "headless_entrypoint.py"
    return flat if exists(flat) else nested


def resolve_sidecar_paths(
    desk_dir: PathLikeValue,
    resolved_paths: Optional[Mapping[str, object]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    path_exists: Optional[ExistsPredicate] = None,
) -> SidecarLaunchPaths:
    """Resolve sidecar workspace and script paths without hardcoded sibling escapes."""
    desk = _coerce_path(desk_dir, label="desk_dir")
    paths_map: Mapping[str, object] = resolved_paths if isinstance(resolved_paths, Mapping) else {}
    env_map = os.environ if env is None else env
    exists = _default_path_exists if path_exists is None else path_exists
    kardenwort_ws = resolve_kardenwort_workspace(
        paths_map,
        desk,
        env=env_map,
        path_exists=exists,
        fallback_dir=desk,
    )
    spacy_script = _join_relparts(kardenwort_ws, ("src", "kardenwort", "server", "spacy_server.py"))
    translation_script = _resolve_translation_script(desk, paths_map, env_map, exists)
    intellifiller_script = _resolve_intellifiller_script(desk, paths_map, env_map, exists)
    return SidecarLaunchPaths(
        kardenwort_workspace=kardenwort_ws,
        spacy_script=spacy_script,
        translation_script=translation_script,
        intellifiller_script=intellifiller_script,
    )
