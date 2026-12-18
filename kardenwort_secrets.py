"""Cross-platform external secrets store (~/.kardenwort/secrets.ini) with fail-fast validation."""
from __future__ import annotations

import configparser
from dataclasses import dataclass
import logging
import os
from pathlib import Path, PurePath
import stat
from typing import Any, Mapping, Optional, Sequence, Tuple


logger = logging.getLogger(__name__)

SEC_SECRETS = "secrets"
DEFAULT_SECRETS_DIRNAME = ".kardenwort"
DEFAULT_SECRETS_FILENAME = "secrets.ini"
DEFAULT_SECRETS_FILE_SPEC = "~/.kardenwort/secrets.ini"
ENV_SECRETS_FILE = "KARDENWORT_SECRETS_FILE"
ENV_HOME = "KARDENWORT_HOME"

POSIX_DIR_MODE = 0o700
POSIX_FILE_MODE = 0o600
POSIX_UNSAFE_MASK = 0o077

_REDACT_KEY_NAMES = frozenset({
    "api_key",
    "api_token",
    "token",
    "password",
    "secret",
    "prompt_template",
})


def _clean_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _is_config_parser(config: Any) -> bool:
    return hasattr(config, "has_section") and hasattr(config, "get")


def _read_mapping_option(mapping: Mapping[str, Any], section: str, key: str) -> str:
    nested = mapping.get(section)
    if isinstance(nested, Mapping) and key in nested:
        return _clean_text(nested[key])
    return _clean_text(mapping.get(f"{section}.{key}"))


def _read_config_option(config: Any, section: str, key: str) -> str:
    if config is None:
        return ""
    if _is_config_parser(config):
        if not config.has_section(section):
            return ""
        return _clean_text(config.get(section, key, fallback=""))
    if isinstance(config, Mapping):
        return _read_mapping_option(config, section, key)
    return ""


def _is_default_secrets_spec(raw: str) -> bool:
    return raw.strip().replace("\\", "/") == DEFAULT_SECRETS_FILE_SPEC


def _resolve_base_dir(base_dir: Any) -> Optional[PurePath]:
    if base_dir is None:
        return None
    return base_dir if isinstance(base_dir, PurePath) else Path(base_dir)


def _resolve_home_dir(home_dir: Any) -> PurePath:
    if home_dir is None:
        return Path.home()
    return home_dir if isinstance(home_dir, PurePath) else Path(home_dir)


def _expand_tilde(raw: str, home_dir: PurePath) -> Optional[PurePath]:
    if raw == "~":
        return home_dir
    if raw.startswith("~/") or raw.startswith("~\\"):
        rel = raw[2:].lstrip("/\\")
        return home_dir if not rel else home_dir / rel
    if raw.startswith("~"):
        raise ValueError(
            f"Unsupported named-user tilde path in secrets configuration: {raw!r}. "
            "Use '~/' for the current user's home directory or an explicit path."
        )
    return None


def _expand_path(raw: str, home_dir: PurePath, base_dir: Optional[PurePath]) -> PurePath:
    expanded = _expand_tilde(raw, home_dir)
    if expanded is not None:
        return expanded
    candidate = type(home_dir)(raw)
    if candidate.is_absolute() or base_dir is None:
        return candidate
    return base_dir / candidate


def _resolve_config_secrets_path(
    raw_cfg: str,
    resolved_home: PurePath,
    base_path: Optional[PurePath],
    default_path: PurePath,
) -> Tuple[PurePath, bool]:
    if _is_default_secrets_spec(raw_cfg):
        return default_path, False
    candidate = _expand_path(raw_cfg, resolved_home, base_path)
    return candidate, True


@dataclass(frozen=True)
class SecretsConfig:
    """Typed configuration for the cross-platform external secrets store."""

    secrets_file: str = DEFAULT_SECRETS_FILE_SPEC

    def __post_init__(self) -> None:
        if not isinstance(self.secrets_file, str):
            raise ValueError("secrets_file must be a string")
        if not self.secrets_file.strip():
            raise ValueError("secrets_file must be a non-empty path")
        if "\n" in self.secrets_file or "\r" in self.secrets_file:
            raise ValueError("secrets_file must be a single-line path")

    @classmethod
    def from_config(cls, config: Any) -> "SecretsConfig":
        if isinstance(config, cls):
            return config
        raw = _read_config_option(config, SEC_SECRETS, "secrets_file")
        return cls(secrets_file=raw or DEFAULT_SECRETS_FILE_SPEC)


def resolve_secrets_location(
    config: Any = None,
    base_dir: Any = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    home_dir: Any = None,
) -> Tuple[PurePath, bool]:
    """Return (resolved_path, is_explicit_override) in strict precedence order."""
    env_map = os.environ if env is None else env
    resolved_home = _resolve_home_dir(home_dir)
    base_path = _resolve_base_dir(base_dir)
    default_path = resolved_home / DEFAULT_SECRETS_DIRNAME / DEFAULT_SECRETS_FILENAME

    raw_file = _clean_text(env_map.get(ENV_SECRETS_FILE))
    if raw_file:
        return _expand_path(raw_file, resolved_home, base_path), True

    raw_home = _clean_text(env_map.get(ENV_HOME))
    if raw_home:
        return _expand_path(raw_home, resolved_home, base_path) / DEFAULT_SECRETS_FILENAME, True

    raw_cfg = _read_config_option(config, SEC_SECRETS, "secrets_file")
    if raw_cfg:
        return _resolve_config_secrets_path(raw_cfg, resolved_home, base_path, default_path)

    return default_path, False


def resolve_secrets_path(
    config: Any = None,
    base_dir: Any = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    home_dir: Any = None,
) -> PurePath:
    """Resolve the active secrets.ini path across Windows, macOS, and Linux."""
    return resolve_secrets_location(config, base_dir=base_dir, env=env, home_dir=home_dir)[0]


def is_unsafe_posix_mode(st_mode: int) -> bool:
    """Return True when a POSIX stat mode exposes group or world permission bits."""
    return bool(stat.S_IMODE(st_mode) & POSIX_UNSAFE_MASK)


def format_posix_permission_warning(path: PurePath, st_mode: int) -> Optional[str]:
    """Return a structured warning message if st_mode has unsafe POSIX bits, else None."""
    if not is_unsafe_posix_mode(st_mode):
        return None
    mode_oct = oct(stat.S_IMODE(st_mode))
    return f"External secrets file {path} has overly permissive mode {mode_oct}; expected 0o600"


def check_posix_permissions(
    path: Path,
    *,
    os_name: Optional[str] = None,
    st_mode: Optional[int] = None,
) -> Optional[str]:
    """Audit POSIX permissions on secrets.ini and log a warning when group/world bits are set."""
    effective_os = os.name if os_name is None else os_name
    if effective_os != "posix":
        return None
    mode = path.stat().st_mode if st_mode is None else st_mode
    warning = format_posix_permission_warning(path, mode)
    if warning:
        logger.warning(warning)
    return warning


def ensure_secrets_store(path: Path, *, os_name: Optional[str] = None) -> Path:
    """Create the secrets directory and UTF-8 (no-BOM) file with 0o700/0o600 permissions on POSIX."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text("", encoding="utf-8")
    effective_os = os.name if os_name is None else os_name
    if effective_os == "posix":
        os.chmod(target.parent, POSIX_DIR_MODE)
        os.chmod(target, POSIX_FILE_MODE)
    return target


def _read_secrets_file(path: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    try:
        text = path.read_text(encoding="utf-8-sig")
        cp.read_string(text)
    except (OSError, UnicodeDecodeError, configparser.Error) as exc:
        raise ValueError(
            f"Failed to load external secrets file {path}: {type(exc).__name__}"
        ) from exc
    return cp


def load_secrets_config(
    config: Any = None,
    base_dir: Any = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    home_dir: Any = None,
) -> configparser.ConfigParser:
    """Load external secrets.ini; fail fast on missing explicit overrides or malformed INI files."""
    resolved, is_explicit = resolve_secrets_location(
        config, base_dir=base_dir, env=env, home_dir=home_dir
    )
    path = resolved if isinstance(resolved, Path) else Path(str(resolved))
    if not path.exists():
        if is_explicit:
            raise ValueError(f"Configured external secrets file not found: {path}")
        return configparser.ConfigParser(allow_no_value=True, interpolation=None)
    if not path.is_file():
        raise ValueError(f"External secrets path is not a regular file: {path}")
    check_posix_permissions(path)
    return _read_secrets_file(path)


def resolve_secret(
    config: Any,
    section: str,
    key: str,
    *,
    base_dir: Any = None,
    env: Optional[Mapping[str, str]] = None,
    home_dir: Any = None,
) -> str:
    """Resolve a secret from explicit inline config first, then external secrets.ini."""
    inline = _read_config_option(config, section, key)
    if inline:
        return inline
    cp = load_secrets_config(config, base_dir=base_dir, env=env, home_dir=home_dir)
    return _clean_text(cp.get(section, key, fallback=""))


def _is_secret_key_name(key: str) -> bool:
    low = key.lower()
    if low in _REDACT_KEY_NAMES:
        return True
    return low.endswith(("_api_key", "_token", "_secret", "_password"))


def _iter_inline_secrets(config: Any) -> list[str]:
    if not _is_config_parser(config):
        return []
    found: list[str] = []
    for section in config.sections():
        for key, value in config[section].items():
            cleaned = _clean_text(value)
            if cleaned and _is_secret_key_name(key):
                found.append(cleaned)
    return found


def collect_external_secrets(
    config: Any = None,
    base_dir: Any = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    home_dir: Any = None,
) -> Tuple[str, ...]:
    """Return deduplicated non-empty secret values loaded from external secrets.ini."""
    cp = load_secrets_config(config, base_dir=base_dir, env=env, home_dir=home_dir)
    values: list[str] = []
    for section in cp.sections():
        for _, raw_value in cp.items(section):
            cleaned = _clean_text(raw_value)
            if cleaned:
                values.append(cleaned)
    return tuple(dict.fromkeys(values))


def _safe_external_secrets(
    config: Any,
    base_dir: Any,
    env: Optional[Mapping[str, str]],
    home_dir: Any,
) -> Tuple[str, ...]:
    try:
        return collect_external_secrets(config, base_dir=base_dir, env=env, home_dir=home_dir)
    except ValueError as exc:
        logger.warning("Skipping external secrets during redaction: %s", exc)
        return ()


def collect_redaction_secrets(
    config: Any = None,
    base_dir: Any = None,
    *,
    extra: Sequence[str] = (),
    env: Optional[Mapping[str, str]] = None,
    home_dir: Any = None,
) -> Tuple[str, ...]:
    """Collect all inline, explicit, and external secret values for error redaction."""
    collected = [_clean_text(item) for item in extra if _clean_text(item)]
    collected.extend(_iter_inline_secrets(config))
    collected.extend(_safe_external_secrets(config, base_dir, env, home_dir))
    return tuple(dict.fromkeys(collected))


def resolve_controller_secrets(
    config: Any,
    goldendict: Optional[Mapping[str, Any]],
    resolved_paths: Optional[Mapping[str, Any]],
) -> Tuple[str, Tuple[str, ...]]:
    """Resolve controller api_key and pre-cached external secrets tuple at startup."""
    base_dir = resolved_paths.get("base_dir") if isinstance(resolved_paths, Mapping) else None
    gd_key = _clean_text(goldendict.get("server_api_key")) if isinstance(goldendict, Mapping) else ""
    api_key = gd_key or resolve_secret(config, "server", "api_key", base_dir=base_dir)
    external = collect_external_secrets(config, base_dir=base_dir)
    return api_key, external
