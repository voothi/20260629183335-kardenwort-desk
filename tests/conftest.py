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
    OFFLINE_FIREWALL_ACTIVE_ENV,
    OFFLINE_FIREWALL_LOG_ENV,
    OFFLINE_FIREWALL_ROOT_ENV,
    OFFLINE_FIREWALL_SECRETS_ENV,
    UnsafeTestStorageError,
    _is_loopback_or_wildcard,
    collect_active_policies,
    consume_firewall_violation_summary,
    disable_live_asset_firewall,
    get_active_firewall_policy,
    install_live_asset_firewall,
    load_live_config,
    prepare_child_firewall_bootstrap,
    prepare_isolated_browser_launch,
    record_firewall_violation,
    scoped_env_and_cwd,
    set_firewall_scope,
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


def _is_loopback_host(host: str) -> bool:
    return _is_loopback_or_wildcard(host)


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

    config._live_firewall_policies = policies
    config._owned_default_directory = tempfile.TemporaryDirectory(prefix="desk-pytest-")
    owned_root = Path(config._owned_default_directory.name)
    owned_log_dir = owned_root / "logs"
    owned_log_dir.mkdir(parents=True, exist_ok=True)
    owned_browser_cwd = owned_root / "browser_cwd"
    owned_browser_cwd.mkdir(parents=True, exist_ok=True)
    config._owned_log_dir = owned_log_dir
    config._owned_browser_cwd = owned_browser_cwd
    config._owned_chrome_log = owned_log_dir / "chromium-debug.log"

    saved_env_keys = (
        "SSLKEYLOGFILE",
        "CHROME_LOG_FILE",
        "PYTHONPATH",
        OFFLINE_FIREWALL_ACTIVE_ENV,
        OFFLINE_FIREWALL_ROOT_ENV,
        OFFLINE_FIREWALL_LOG_ENV,
        OFFLINE_FIREWALL_SECRETS_ENV,
    )
    config._saved_env = {key: os.environ.get(key) for key in saved_env_keys}
    os.environ.pop("SSLKEYLOGFILE", None)
    os.environ["CHROME_LOG_FILE"] = str(config._owned_chrome_log)

    config._firewall_session_failures = []
    if not _is_explicit_live_e6_run(config):
        fw_dir = owned_root / "offline_firewall"
        violation_log = fw_dir / "child_violations.jsonl"
        boot_dir = prepare_child_firewall_bootstrap(fw_dir / "bootstrap", REPO_ROOT, violation_log)
        config._live_firewall_policy = install_live_asset_firewall(
            REPO_ROOT,
            extra_policies=policies[1:],
            violation_log_path=violation_log,
            live_secrets_override=Path(policies[0].live_secrets_path),
        )
        set_firewall_scope("collection")
        existing_pp = os.environ.get("PYTHONPATH", "")
        pp_parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
        for entry in (str(REPO_ROOT), str(boot_dir)):
            if entry in pp_parts:
                pp_parts.remove(entry)
        os.environ["PYTHONPATH"] = os.pathsep.join([str(boot_dir), str(REPO_ROOT), *pp_parts])
        os.environ[OFFLINE_FIREWALL_ACTIVE_ENV] = "1"
        os.environ[OFFLINE_FIREWALL_ROOT_ENV] = str(REPO_ROOT)
        os.environ[OFFLINE_FIREWALL_LOG_ENV] = str(violation_log)
        os.environ[OFFLINE_FIREWALL_SECRETS_ENV] = policies[0].live_secrets_path
    else:
        config._live_firewall_policy = None

    config._owned_default_config = DefaultConfiguration(
        Path(kardenwort_desk.__file__).resolve().parent,
        owned_root,
        kardenwort_desk.load_config,
    )
    unit_secrets_home = owned_root / "unit-secrets-home"
    unit_secrets_home.mkdir(parents=True, exist_ok=True)
    (unit_secrets_home / "secrets.ini").write_text("", encoding="utf-8")
    config._owned_unit_secrets_home = unit_secrets_home
    config._owned_unit_default_owner = owned_root / "unit-default-config"
    config._owned_default_patch = pytest.MonkeyPatch()
    config._owned_default_patch.setattr(kardenwort_desk, "load_config", config._owned_default_config)


@pytest.fixture(autouse=True)
def owned_default_configuration(request, monkeypatch, pytestconfig):
    if request.node.get_closest_marker("unit") is not None:
        owner = pytestconfig._owned_unit_default_owner
    else:
        tmp_path = request.getfixturevalue("tmp_path")
        owner = tmp_path.with_name(tmp_path.name + "-default-config")
    monkeypatch.setattr(pytestconfig._owned_default_config, "owner", owner)


@pytest.fixture(autouse=True)
def isolate_external_secrets_home(request, monkeypatch, pytestconfig):
    """Redirect external secrets lookup per test so tests never read ~/.kardenwort/secrets.ini."""
    if request.node.get_closest_marker("unit") is not None:
        secrets_home = pytestconfig._owned_unit_secrets_home
    else:
        tmp_path = request.getfixturevalue("tmp_path")
        secrets_home = tmp_path.with_name(tmp_path.name + "-secrets-home")
        secrets_home.mkdir(parents=True, exist_ok=True)
        (secrets_home / "secrets.ini").write_text("", encoding="utf-8")
    monkeypatch.delenv("KARDENWORT_SECRETS_FILE", raising=False)
    monkeypatch.setenv("KARDENWORT_HOME", str(secrets_home))


@pytest.fixture(scope="session")
def playwright(pytestconfig):
    """Start Playwright Node driver from an owned cwd with isolated logging env, restoring cwd/env immediately."""
    from playwright.sync_api import sync_playwright

    browser_cwd = getattr(pytestconfig, "_owned_browser_cwd", None)
    chrome_log = getattr(pytestconfig, "_owned_chrome_log", None)
    env_updates = {"SSLKEYLOGFILE": None}
    if chrome_log is not None:
        env_updates["CHROME_LOG_FILE"] = str(chrome_log)
    with scoped_env_and_cwd(env_updates, cwd=browser_cwd):
        pw_cm = sync_playwright()
        pw = pw_cm.start()
    try:
        yield pw
    finally:
        pw_cm.__exit__(None, None, None)


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args, pytestconfig):
    """Redirect Chromium debug logging away from repo root debug.log into pytest-owned temp storage."""
    existing = list(browser_type_launch_args.get("args") or [])
    policies = getattr(pytestconfig, "_live_firewall_policies", ()) or collect_active_policies(REPO_ROOT)
    log_dir = getattr(pytestconfig, "_owned_log_dir", None)
    browser_cwd = getattr(pytestconfig, "_owned_browser_cwd", None)
    if log_dir is None or browser_cwd is None:
        return dict(browser_type_launch_args)
    launch_args, iso_env, _, _ = prepare_isolated_browser_launch(
        log_dir,
        browser_cwd,
        policies=policies,
        existing_args=existing,
        base_env=browser_type_launch_args.get("env"),
    )
    return {**browser_type_launch_args, "args": launch_args, "env": iso_env}


def _format_firewall_summary(stage: str, summary) -> str:
    lines = [f"Unhandled Live-Asset Firewall violation(s) at {stage} (total={summary.total}):"]
    lines.extend(f"  - {item}" for item in summary.samples)
    if summary.omitted > 0:
        lines.append(f"  - ... ({summary.omitted} more omitted)")
    return "\n".join(lines)


def pytest_collection_finish(session):
    if getattr(session.config, "_live_firewall_policy", None) is not None:
        set_firewall_scope("session_setup")


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    if getattr(session.config, "_live_firewall_policy", None) is None:
        return
    set_firewall_scope("session_finalize")
    summary = consume_firewall_violation_summary(finalize=True)
    if summary.total > 0:
        report = _format_firewall_summary("session_finalize", summary)
        failures = getattr(session.config, "_firewall_session_failures", None)
        if failures is not None:
            failures.append(report)
        print(report, file=sys.stderr)
        if int(getattr(session, "exitstatus", exitstatus)) == 0:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    failures = getattr(config, "_firewall_session_failures", None) or []
    if not failures:
        return
    terminalreporter.write_sep("=", "Live-Asset Firewall Session Accounting", red=True)
    for msg in failures:
        terminalreporter.write_line(msg)


def pytest_unconfigure(config):
    if getattr(config, "_live_firewall_policy", None) is not None:
        set_firewall_scope("unconfigure")
        late = consume_firewall_violation_summary(finalize=True)
        if late.total > 0:
            print(_format_firewall_summary("unconfigure", late), file=sys.stderr)
    disable_live_asset_firewall()
    saved_env = getattr(config, "_saved_env", None)
    if saved_env is not None:
        for key, prev_val in saved_env.items():
            if prev_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev_val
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
def assert_no_unhandled_firewall_violations(request):
    """Fail if any unhandled Live-Asset Firewall breach occurred before, during, or after this test."""
    pre_summary = consume_firewall_violation_summary(finalize=False)
    if pre_summary.total > 0:
        pre_report = _format_firewall_summary(f"pre-case:{request.node.nodeid}", pre_summary)
        failures = getattr(request.config, "_firewall_session_failures", None)
        if failures is not None:
            failures.append(pre_report)
        pytest.fail(pre_report)
    set_firewall_scope(f"case:{request.node.nodeid}")
    try:
        yield
    finally:
        post_summary = consume_firewall_violation_summary(finalize=False)
        set_firewall_scope("inter-test")
        if post_summary.total > 0:
            post_report = _format_firewall_summary(f"case:{request.node.nodeid}", post_summary)
            failures = getattr(request.config, "_firewall_session_failures", None)
            if failures is not None:
                failures.append(post_report)
            pytest.fail(post_report)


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
        active_policy = get_active_firewall_policy()
        if active_policy is not None and active_policy.block_external_network and host and not _is_loopback_host(host):
            msg = f"Live-Asset Firewall blocked external urlopen egress ({req_url!r})"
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
