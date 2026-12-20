import os
from pathlib import Path
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request

import pytest

import kardenwort_controller
import kardenwort_desk
from kardenwort_isolation import OFFLINE_MOCK_PORT, derive_protected_ports
from tests.live_asset_firewall import (
    UnsafeTestStorageError,
    collect_active_policies,
    consume_firewall_violation_summary,
    disable_live_asset_firewall,
    get_active_firewall_policy,
    install_live_asset_firewall,
    load_live_config,
    record_firewall_violation,
    validate_test_storage_paths,
)


TESTS_ROOT = Path(__file__).resolve().parent
REPO_ROOT = TESTS_ROOT.parent
CANONICAL_TIER_MARKERS = frozenset({"static", "unit", "integration", "e2e", "ahk"})


def _is_explicit_live_e6_run(config) -> bool:
    if os.environ.get("KARDENWORT_ALLOW_LIVE_E6", "").strip() == "1":
        return True
    markexpr = str(getattr(config.option, "markexpr", "") or "").strip()
    if markexpr == "live":
        return True
    raw_args = [str(a).replace("\\", "/").lower() for a in getattr(config, "args", ())]
    return any(arg.startswith("verification/") or "/verification/" in arg for arg in raw_args)


def _active_blocked_sidecar_ports() -> frozenset[int]:
    policy = get_active_firewall_policy()
    protected = policy.protected_ports if policy is not None else derive_protected_ports(load_live_config(REPO_ROOT))
    return protected | frozenset({OFFLINE_MOCK_PORT})


def _active_protected_ports() -> frozenset[int]:
    policy = get_active_firewall_policy()
    return policy.protected_ports if policy is not None else frozenset()


_LOOPBACK_OR_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::", "127.0.0.1", "localhost", "::1"})


def _is_loopback_host(host: str) -> bool:
    norm = (host or "").strip().lower().strip("[]")
    return norm in _LOOPBACK_OR_WILDCARD_HOSTS or norm.startswith("127.")


def pytest_configure(config):
    import tempfile
    from tests.owned_config_support import DefaultConfiguration

    policies = collect_active_policies(REPO_ROOT)
    extra_paths = {
        "basetemp": getattr(config.option, "basetemp", None),
        "log_file": getattr(config.option, "log_file", None),
        "junitxml": getattr(config.option, "xmlpath", None),
    }
    try:
        validate_test_storage_paths(policies, extra_paths=extra_paths)
    except UnsafeTestStorageError as exc:
        raise pytest.UsageError(str(exc)) from exc

    if not _is_explicit_live_e6_run(config):
        config._live_firewall_policy = install_live_asset_firewall(
            REPO_ROOT,
            extra_policies=policies[1:],
        )
    else:
        config._live_firewall_policy = None

    config._owned_default_directory = tempfile.TemporaryDirectory(prefix="desk-pytest-")
    owned_log_dir = Path(config._owned_default_directory.name) / "logs"
    owned_log_dir.mkdir(parents=True, exist_ok=True)
    config._owned_chrome_log = owned_log_dir / "chromium-debug.log"
    config._prev_sslkeylogfile = os.environ.pop("SSLKEYLOGFILE", None)
    config._prev_chrome_log_file = os.environ.get("CHROME_LOG_FILE")
    os.environ["CHROME_LOG_FILE"] = str(config._owned_chrome_log)
    config._owned_default_config = DefaultConfiguration(
        Path(kardenwort_desk.__file__).resolve().parent,
        Path(config._owned_default_directory.name),
        kardenwort_desk.load_config,
    )
    config._owned_default_patch = pytest.MonkeyPatch()
    config._owned_default_patch.setattr(kardenwort_desk, "load_config", config._owned_default_config)


@pytest.fixture(autouse=True)
def owned_default_configuration(tmp_path, monkeypatch, pytestconfig):
    monkeypatch.setattr(
        pytestconfig._owned_default_config,
        "owner",
        tmp_path.with_name(tmp_path.name + "-default-config"),
    )


@pytest.fixture(autouse=True)
def isolate_external_secrets_home(tmp_path, monkeypatch):
    """Redirect external secrets lookup per test so tests never read ~/.kardenwort/secrets.ini."""
    secrets_home = tmp_path.with_name(tmp_path.name + "-secrets-home")
    secrets_home.mkdir(parents=True, exist_ok=True)
    (secrets_home / "secrets.ini").write_text("", encoding="utf-8")
    monkeypatch.delenv("KARDENWORT_SECRETS_FILE", raising=False)
    monkeypatch.setenv("KARDENWORT_HOME", str(secrets_home))


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args, pytestconfig):
    """Redirect Chromium debug logging away from repo root debug.log into pytest-owned temp storage."""
    existing = list(browser_type_launch_args.get("args") or [])
    chrome_log = getattr(pytestconfig, "_owned_chrome_log", None)
    if chrome_log is not None and not any(str(a).startswith("--log-file=") for a in existing):
        existing.append(f"--log-file={chrome_log}")
    return {**browser_type_launch_args, "args": existing}


def pytest_unconfigure(config):
    disable_live_asset_firewall()
    if hasattr(config, "_prev_sslkeylogfile"):
        prev_ssl = config._prev_sslkeylogfile
        if prev_ssl is not None:
            os.environ["SSLKEYLOGFILE"] = prev_ssl
    if hasattr(config, "_prev_chrome_log_file"):
        prev_chrome = config._prev_chrome_log_file
        if prev_chrome is None:
            os.environ.pop("CHROME_LOG_FILE", None)
        else:
            os.environ["CHROME_LOG_FILE"] = prev_chrome
    patch = getattr(config, "_owned_default_patch", None)
    if patch is not None:
        patch.undo()
    owned_dir = getattr(config, "_owned_default_directory", None)
    if owned_dir is not None:
        owned_dir.cleanup()


def _resolve_tier_marker(item_path: Path, tests_root: Path) -> str | None:
    try:
        rel_parts = item_path.resolve().relative_to(tests_root).parts
    except ValueError:
        return None
    if len(rel_parts) == 1:
        filename = rel_parts[0]
        if filename.startswith("test_") and filename.endswith(".py"):
            return "legacy"
        return None
    tier = rel_parts[0]
    if tier in CANONICAL_TIER_MARKERS:
        return tier
    return None


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    for item in items:
        marker_name = _resolve_tier_marker(Path(item.path), TESTS_ROOT)
        if marker_name and not item.get_closest_marker(marker_name):
            item.add_marker(getattr(pytest.mark, marker_name))


@pytest.fixture
def owned_browser_lifetime(browser, monkeypatch):
    from tests.browser_test_clients import BrowserClients

    clients = BrowserClients(browser, monkeypatch)
    try:
        yield clients
    finally:
        clients.close()


@pytest.fixture(autouse=True)
def capture_raw_stdout_in_tests(monkeypatch):
    """Redirect sys.__stdout__ to sys.stdout so pytest captures emit_payload() output cleanly."""
    monkeypatch.setattr(sys, "__stdout__", sys.stdout)


@pytest.fixture(autouse=True)
def assert_no_unhandled_firewall_violations():
    """Fail teardown if any unhandled Live-Asset Firewall breach occurred (even if swallowed by except Exception)."""
    consume_firewall_violation_summary()
    yield
    summary = consume_firewall_violation_summary()
    if summary.total > 0:
        lines = [f"Unhandled Live-Asset Firewall violation(s) recorded (total={summary.total}):"]
        lines.extend(f"  - {item}" for item in summary.samples)
        if summary.omitted > 0:
            lines.append(f"  - ... ({summary.omitted} more omitted)")
        pytest.fail("\n".join(lines))


@pytest.fixture(autouse=True)
def isolate_microservice_sidecars(request, monkeypatch):
    """Hermetically isolate automated test runs from live self-declared localhost daemon ports."""
    is_legacy = request.node.get_closest_marker("legacy") is not None
    legacy_blocked_ports = _active_blocked_sidecar_ports() if is_legacy else frozenset()
    orig_check = kardenwort_desk.check_endpoint_reachable

    def sandboxed_check(
        server_url: str,
        connect_timeout: float = kardenwort_desk.MICROSERVICE_CONNECT_TIMEOUT_DEFAULT,
    ) -> bool:
        if not server_url:
            return False
        parsed = urllib.parse.urlparse(server_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if is_legacy:
            if port in legacy_blocked_ports:
                return False
            return orig_check(server_url, connect_timeout=connect_timeout)
        if _is_loopback_host(host) and port == OFFLINE_MOCK_PORT:
            return False
        if _is_loopback_host(host) and port in _active_protected_ports():
            msg = (
                f"Live-Asset Firewall blocked canonical check_endpoint_reachable "
                f"targeting live protected port {port} ({server_url!r})"
            )
            record_firewall_violation(msg)
            raise PermissionError(msg)
        return orig_check(server_url, connect_timeout=connect_timeout)

    monkeypatch.setattr(kardenwort_desk, "check_endpoint_reachable", sandboxed_check)

    orig_probe = kardenwort_controller.ProcessSupervisor.probe_health

    def sandboxed_probe(self, service, timeout=1.0):
        if is_legacy:
            if service.port in legacy_blocked_ports:
                service.is_healthy = False
                return False
            return orig_probe(self, service, timeout=timeout)
        host = getattr(service, "host", "127.0.0.1") or "127.0.0.1"
        if _is_loopback_host(host) and service.port == OFFLINE_MOCK_PORT:
            service.is_healthy = False
            return False
        if _is_loopback_host(host) and service.port in _active_protected_ports():
            msg = (
                f"Live-Asset Firewall blocked canonical probe_health "
                f"targeting live protected port {service.port} ({host!r})"
            )
            record_firewall_violation(msg)
            raise PermissionError(msg)
        return orig_probe(self, service, timeout=timeout)

    monkeypatch.setattr(kardenwort_controller.ProcessSupervisor, "probe_health", sandboxed_probe)

    orig_urlopen = urllib.request.urlopen

    def sandboxed_urlopen(url, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, *args, **kwargs):
        req_url = url.full_url if isinstance(url, urllib.request.Request) else str(url)
        parsed = urllib.parse.urlparse(req_url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        host = parsed.hostname or ""
        if is_legacy:
            if _is_loopback_host(host) and port in legacy_blocked_ports:
                raise urllib.error.URLError(
                    ConnectionRefusedError(10061, f"Sandboxed port {port} blocked in test harness")
                )
            return orig_urlopen(url, data, timeout, *args, **kwargs)
        if _is_loopback_host(host) and port == OFFLINE_MOCK_PORT:
            raise urllib.error.URLError(
                ConnectionRefusedError(10061, f"Sandboxed port {port} blocked in test harness")
            )
        if _is_loopback_host(host) and port in _active_protected_ports():
            msg = (
                f"Live-Asset Firewall blocked canonical urlopen "
                f"targeting live protected port {port} ({req_url!r})"
            )
            record_firewall_violation(msg)
            raise PermissionError(msg)
        return orig_urlopen(url, data, timeout, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", sandboxed_urlopen)


def _clear_in_memory_provider_state() -> None:
    with kardenwort_desk._cooldown_lock:
        kardenwort_desk._provider_cooldowns.clear()
    with kardenwort_desk._session_providers_lock:
        kardenwort_desk._active_session_providers.clear()


@pytest.fixture(autouse=True)
def reset_provider_cooldowns():
    """Ensure in-memory provider circuit breaker cooldown states do not leak across tests."""
    _clear_in_memory_provider_state()
    yield
    _clear_in_memory_provider_state()
    for handler in list(getattr(kardenwort_desk.logger, "handlers", [])):
        stream = getattr(handler, "stream", None)
        if stream is not None and getattr(stream, "closed", False):
            kardenwort_desk.logger.removeHandler(handler)
