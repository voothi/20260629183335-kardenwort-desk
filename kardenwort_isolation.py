"""Pure self-declared port derivation and isolated testing port validation (CC <= 7)."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
from typing import Any, FrozenSet, Iterable, Mapping, Optional, Tuple
import urllib.parse


SEC_SERVER = "server"
SEC_SERVICES = "services"
SEC_INTELLIFILLER = "intellifiller"
SEC_TESTING = "testing"
OFFLINE_MOCK_PORT: int = 59999

TESTING_PORT_KEYS: Tuple[str, ...] = (
    "controller_port",
    "spacy_twin_port",
    "translation_twin_port",
    "intellifiller_twin_port",
    "anki_connect_twin_port",
)
_SERVER_PORT_KEYS: Tuple[str, ...] = ("port", "controller_port")
_SERVICE_URL_KEYS: Tuple[str, ...] = (
    "spacy_server_url",
    "translation_server_url",
    "intellifiller_server_url",
    "anki_connect_url",
)
_LOOPBACK_HOSTS: FrozenSet[str] = frozenset({"127.0.0.1", "localhost", "localhost.", "::1"})


def _clean_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _is_config_parser(config: Any) -> bool:
    return hasattr(config, "has_section") and hasattr(config, "get")


def _read_mapping_option(mapping: Mapping[str, Any], section: str, key: str) -> Any:
    nested = mapping.get(section)
    if isinstance(nested, Mapping) and key in nested:
        return nested[key]
    return mapping.get(f"{section}.{key}")


def _read_option(config: Any, section: str, key: str) -> Any:
    if config is None:
        return None
    if _is_config_parser(config):
        if not config.has_section(section):
            return None
        return config.get(section, key, fallback=None)
    if isinstance(config, Mapping):
        return _read_mapping_option(config, section, key)
    return None


def _coerce_int_strict(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"Invalid {label}: {raw!r} (expected integer port)")
    text = _clean_text(raw)
    if not text or not text.isascii() or not text.isdigit():
        raise ValueError(f"Invalid {label}: {raw!r} (expected integer port)")
    return int(text)


def _parse_port_int(raw: Any, label: str, *, allow_zero: bool, min_nonzero: int = 1) -> int:
    value = _coerce_int_strict(raw, label)
    if value == 0 and allow_zero:
        return 0
    if value < min_nonzero or value > 65535:
        bound = f"0 or {min_nonzero}..65535" if allow_zero else f"{min_nonzero}..65535"
        raise ValueError(f"Invalid {label}: {raw!r} (expected {bound})")
    return value


def _split_extra_port_tokens(raw: Any) -> Tuple[Any, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return tuple(tok.strip() for tok in raw.split(",") if tok.strip())
    if isinstance(raw, Iterable):
        return tuple(raw)
    raise ValueError(f"Invalid [{SEC_TESTING}].extra_protected_ports: {raw!r}")


def _parse_extra_protected_ports(raw: Any) -> Tuple[int, ...]:
    tokens = _split_extra_port_tokens(raw)
    parsed = [
        _parse_port_int(tok, f"[{SEC_TESTING}].extra_protected_ports", allow_zero=False, min_nonzero=1)
        for tok in tokens
    ]
    return tuple(sorted(set(parsed)))


def _is_loopback_host(host: str) -> bool:
    norm = host.strip().lower().strip("[]")
    if norm in _LOOPBACK_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(norm)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(addr.is_loopback or (mapped is not None and mapped.is_loopback))


def _extract_url_netloc(raw_url: str, label: str) -> str:
    text = _clean_text(raw_url)
    if not text:
        return ""
    parts = urllib.parse.urlsplit(text)
    if not parts.scheme or not parts.netloc:
        raise ValueError(
            f"Invalid {label}: {raw_url!r} (expected full URL with scheme and host)"
        )
    return parts.netloc


def _split_ipv6_hostport(hostport: str, label: str) -> Tuple[str, Optional[str]]:
    end = hostport.find("]")
    if end < 0:
        raise ValueError(f"Invalid {label}: malformed IPv6 host in {hostport!r}")
    host = hostport[: end + 1]
    rest = hostport[end + 1 :]
    if not rest:
        return host, None
    if not rest.startswith(":"):
        raise ValueError(f"Invalid {label}: unexpected suffix after IPv6 host in {hostport!r}")
    return host, rest[1:]


def _split_hostport(netloc: str, label: str) -> Tuple[str, Optional[str]]:
    hostport = netloc.rsplit("@", 1)[-1]
    if hostport.startswith("["):
        return _split_ipv6_hostport(hostport, label)
    if ":" not in hostport:
        return hostport, None
    host, _, port_token = hostport.partition(":")
    return host, port_token


def _extract_url_port(raw_url: str, label: str, *, loopback_only: bool = False) -> Optional[int]:
    netloc = _extract_url_netloc(raw_url, label)
    if not netloc:
        return None
    host, port_token = _split_hostport(netloc, label)
    if not host.strip().strip("[]"):
        raise ValueError(f"Invalid {label}: empty host in {raw_url!r}")
    if port_token is None:
        return None
    port = _parse_port_int(port_token, label, allow_zero=False, min_nonzero=1)
    if loopback_only and not _is_loopback_host(host):
        return None
    return port


def _collect_server_ports(config: Any) -> set[int]:
    ports: set[int] = set()
    for key in _SERVER_PORT_KEYS:
        raw = _read_option(config, SEC_SERVER, key)
        if _clean_text(raw):
            port = _parse_port_int(raw, f"[{SEC_SERVER}].{key}", allow_zero=True, min_nonzero=1)
            if port > 0:
                ports.add(port)
    return ports


def _collect_service_ports(config: Any) -> set[int]:
    ports: set[int] = set()
    for key in _SERVICE_URL_KEYS:
        raw = _read_option(config, SEC_SERVICES, key)
        port = _extract_url_port(_clean_text(raw), f"[{SEC_SERVICES}].{key}", loopback_only=False)
        if port is not None:
            ports.add(port)
    return ports


def derive_protected_ports(config: Any) -> FrozenSet[int]:
    """Derive all live loopback ports dynamically from config without hardcoded defaults."""
    ports = _collect_server_ports(config) | _collect_service_ports(config)
    llm_port = _extract_url_port(
        _clean_text(_read_option(config, SEC_INTELLIFILLER, "base_url")),
        f"[{SEC_INTELLIFILLER}].base_url",
        loopback_only=True,
    )
    if llm_port is not None:
        ports.add(llm_port)
    extra = _parse_extra_protected_ports(_read_option(config, SEC_TESTING, "extra_protected_ports"))
    ports.update(extra)
    return frozenset(ports)


def _check_testing_port_collisions(key: str, port: int, protected: FrozenSet[int]) -> None:
    if port == 0:
        return
    if port == OFFLINE_MOCK_PORT:
        raise ValueError(
            f"Testing port [{SEC_TESTING}].{key}={port} collides with reserved OFFLINE_MOCK_PORT"
        )
    if port in protected:
        raise ValueError(
            f"Testing port [{SEC_TESTING}].{key}={port} collides with live protected port {port}"
        )


def resolve_testing_port(
    config: Any,
    key: str,
    protected_ports: Optional[Iterable[int]] = None,
) -> int:
    """Resolve a [testing] port (0 = ephemeral or 1024..65535), failing fast on live collision."""
    if key not in TESTING_PORT_KEYS:
        raise ValueError(f"Unknown [{SEC_TESTING}] port key: {key!r}")
    raw = _read_option(config, SEC_TESTING, key)
    if not _clean_text(raw):
        return 0
    port = _parse_port_int(raw, f"[{SEC_TESTING}].{key}", allow_zero=True, min_nonzero=1024)
    protected = derive_protected_ports(config) if protected_ports is None else frozenset(protected_ports)
    _check_testing_port_collisions(key, port, protected)
    return port


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_testing_port_attr(name: str, value: Any, protected: FrozenSet[int]) -> None:
    if not _is_plain_int(value):
        raise ValueError(f"TestingIsolationConfig.{name} must be an integer, got {value!r}")
    if value == 0:
        return
    if not (1024 <= value <= 65535):
        raise ValueError(f"TestingIsolationConfig.{name}={value} must be 0 or 1024..65535")
    if value == OFFLINE_MOCK_PORT:
        raise ValueError(f"TestingIsolationConfig.{name}={value} collides with OFFLINE_MOCK_PORT")
    if value in protected:
        raise ValueError(f"TestingIsolationConfig.{name}={value} collides with extra_protected_ports")


def _validate_extra_ports_tuple(extra: Any) -> FrozenSet[int]:
    if not isinstance(extra, tuple):
        raise ValueError("TestingIsolationConfig.extra_protected_ports must be a tuple of ints")
    for item in extra:
        if not _is_plain_int(item) or not (1 <= item <= 65535):
            raise ValueError(f"Invalid extra_protected_ports entry: {item!r} (expected 1..65535)")
    return frozenset(extra)


def _validate_distinct_testing_ports(config: "TestingIsolationConfig") -> None:
    seen: dict[int, str] = {}
    for key in TESTING_PORT_KEYS:
        port = getattr(config, key)
        if port == 0:
            continue
        if port in seen:
            raise ValueError(
                f"TestingIsolationConfig.{key}={port} collides with "
                f"TestingIsolationConfig.{seen[port]}={port}"
            )
        seen[port] = key


def _validate_config_against_protected(config: "TestingIsolationConfig", protected: FrozenSet[int]) -> None:
    for key in TESTING_PORT_KEYS:
        _check_testing_port_collisions(key, getattr(config, key), protected)


@dataclass(frozen=True)
class TestingIsolationConfig:
    """Typed configuration for self-declared isolated testing, twin, and clone ports."""

    controller_port: int = 0
    spacy_twin_port: int = 0
    translation_twin_port: int = 0
    intellifiller_twin_port: int = 0
    anki_connect_twin_port: int = 0
    extra_protected_ports: Tuple[int, ...] = ()

    def __post_init__(self) -> None:
        protected = _validate_extra_ports_tuple(self.extra_protected_ports)
        for key in TESTING_PORT_KEYS:
            _validate_testing_port_attr(key, getattr(self, key), protected)
        _validate_distinct_testing_ports(self)

    @classmethod
    def from_config(
        cls,
        config: Any,
        *,
        protected_ports: Optional[Iterable[int]] = None,
    ) -> "TestingIsolationConfig":
        if isinstance(config, cls):
            if protected_ports is not None:
                _validate_config_against_protected(config, frozenset(protected_ports))
            return config
        derived = derive_protected_ports(config)
        protected = derived if protected_ports is None else (derived | frozenset(protected_ports))
        extra = _parse_extra_protected_ports(_read_option(config, SEC_TESTING, "extra_protected_ports"))
        resolved = {key: resolve_testing_port(config, key, protected) for key in TESTING_PORT_KEYS}
        return cls(extra_protected_ports=extra, **resolved)
