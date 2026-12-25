"""Run Kardenwort Golden Fixtures (isolated-by-default with Live-Asset & Port Firewall)."""
from __future__ import annotations

import argparse
import configparser
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from typing import Any, Iterator
import uuid


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from kardenwort_isolation import OFFLINE_MOCK_PORT, TestingIsolationConfig, derive_protected_ports  # noqa: E402
from tests.fixtures.sidecar_twins import digital_twin_suite  # noqa: E402
from tests.live_asset_firewall import (  # noqa: E402
    FirewallViolationError,
    OFFLINE_FIREWALL_ACTIVE_ENV,
    OFFLINE_FIREWALL_LOG_ENV,
    OFFLINE_FIREWALL_ROOT_ENV,
    OFFLINE_FIREWALL_SECRETS_ENV,
    UnsafeTestStorageError,
    checked_firewall_lifetime,
    collect_active_policies,
    isolate_logging_env,
    load_live_config,
    prepare_child_firewall_bootstrap,
    scoped_env_and_cwd,
    validate_test_storage_paths,
)


ISOLATED_GOLDEN_TOKEN = "isolated-e7-golden-token"
_BOOTSTRAP_SCRIPT_RE = re.compile(
    r'<script[^>]*\bid=["\']kardenwort-bootstrap["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
# Per-fixture expected (min_sentences, max_sentences, min_windows, max_windows) bounds.
GOLDEN_FIXTURE_BOUNDS: dict[str, tuple[int, int, int, int]] = {
    "20260807190100-golden.en": (3, 3, 4, 4),
    "20260807200100-golden.en": (3, 3, 4, 4),
    "20260807210100-golden.en": (3, 3, 4, 4),
    "20260807220100-golden.en": (3, 3, 4, 4),
    "20260807230100-golden.en": (3, 3, 4, 4),
    "20260807190200-golden.de": (8, 8, 9, 9),
    "20260807200200-golden.de": (8, 8, 9, 9),
    "20260807210200-golden.de": (8, 8, 9, 9),
    "20260807220200-golden.de": (8, 8, 9, 9),
    "20260807230200-golden.de": (8, 8, 9, 9),
}


class _IsolatedEnqueueHandler(BaseHTTPRequestHandler):
    """Minimal loopback receiver for /session/progressive/enqueue in isolated golden runs."""

    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/api/v1/health":
            self._send_json(200, {"status": "success"})
            return
        self._send_json(404, {"status": "error", "message": "Not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length > 0:
            self.rfile.read(length)
        expected_token = getattr(self.server, "api_token", "")
        provided_token = (self.headers.get("X-API-Token") or "").strip()
        if expected_token and provided_token != expected_token:
            self._send_json(403, {"status": "error", "error_code": "UNAUTHORIZED", "message": "Unauthorized"})
            return
        if self.path.split("?", 1)[0] == "/session/progressive/enqueue":
            self._send_json(200, {"status": "success"})
            return
        self._send_json(404, {"status": "error", "message": "Not found"})


class _IsolatedEnqueueServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def _bind_isolated_enqueue_server(
    configured_port: int,
    protected_ports: frozenset[int],
    api_token: str,
) -> _IsolatedEnqueueServer:
    if configured_port != 0:
        if configured_port in protected_ports:
            raise ValueError(f"Isolated controller port {configured_port} collides with live protected port")
        if configured_port == OFFLINE_MOCK_PORT:
            raise ValueError(f"Isolated controller port {configured_port} collides with OFFLINE_MOCK_PORT")
        server = _IsolatedEnqueueServer(("127.0.0.1", configured_port), _IsolatedEnqueueHandler)
        server.api_token = api_token
        return server
    for _ in range(32):
        server = _IsolatedEnqueueServer(("127.0.0.1", 0), _IsolatedEnqueueHandler)
        bound = int(server.server_address[1])
        if bound not in protected_ports and bound != OFFLINE_MOCK_PORT:
            server.api_token = api_token
            return server
        server.server_close()
    raise RuntimeError("Failed to bind isolated controller enqueue port outside live protected ports")


@contextmanager
def _isolated_controller_enqueue_server(
    configured_port: int,
    protected_ports: frozenset[int],
    api_token: str,
) -> Iterator[int]:
    server = _bind_isolated_enqueue_server(configured_port, protected_ports, api_token)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()


def _resolve_relative_entries(cfg: configparser.ConfigParser, repo_root: Path) -> None:
    sections_keys: list[tuple[str, str]] = []
    if cfg.has_section("environment"):
        sections_keys.extend(("environment", k) for k in list(cfg["environment"].keys()))
    if cfg.has_option("settings", "anki_mapping_file"):
        sections_keys.append(("settings", "anki_mapping_file"))
    for section, key in sections_keys:
        raw_val = (cfg.get(section, key, fallback="") or "").strip()
        if not raw_val:
            continue
        candidate = Path(raw_val)
        if candidate.is_absolute():
            continue
        resolved = (repo_root / candidate).resolve()
        if resolved.exists():
            cfg.set(section, key, str(resolved))


def _resolve_isolated_scan_roots(
    cfg: configparser.ConfigParser,
    repo_root: Path,
    results_dir: Path,
) -> None:
    if not cfg.has_option("wordfill", "scan_roots"):
        return
    raw = cfg.get("wordfill", "scan_roots", fallback="") or ""
    tokens = [tok.strip() for tok in re.split(r"[,\r\n]+", raw) if tok.strip()]
    live_results = (repo_root / "results").resolve()
    resolved_roots: list[str] = []
    for tok in tokens:
        cand = Path(tok)
        full = cand.resolve() if cand.is_absolute() else (repo_root / cand).resolve()
        if full == live_results:
            resolved_roots.append(str(results_dir))
        else:
            resolved_roots.append(str(full))
    if not resolved_roots:
        resolved_roots.append(str(results_dir))
    cfg.set("wordfill", "scan_roots", ", ".join(resolved_roots))


def _build_isolated_config(
    repo_root: Path,
    base_config_path: Path,
    iso_dir: Path,
    ports: dict[str, int],
    api_token: str,
) -> tuple[Path, Path, Path, Path]:
    iso_dir.mkdir(parents=True, exist_ok=True)
    results_dir = iso_dir / "results"
    favorites_dir = iso_dir / "favorites"
    results_dir.mkdir(parents=True, exist_ok=True)
    favorites_dir.mkdir(parents=True, exist_ok=True)
    db_path = iso_dir / "isolated.db"
    secrets_path = iso_dir / "secrets.ini"
    secrets_path.write_text("", encoding="utf-8")
    deepl_settings = iso_dir / "deepl-settings.ini"
    deepl_settings.write_text("[Security]\n", encoding="utf-8")

    cfg = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    cfg.read(base_config_path, encoding="utf-8-sig")
    _resolve_relative_entries(cfg, repo_root)
    _resolve_isolated_scan_roots(cfg, repo_root, results_dir)

    for sec in (
        "environment",
        "storage",
        "project_structure",
        "settings",
        "server",
        "services",
        "secrets",
        "pipeline",
        "triggers",
    ):
        if not cfg.has_section(sec):
            cfg.add_section(sec)

    if cfg.has_option("storage", "fallback_to_tsv"):
        cfg.remove_option("storage", "fallback_to_tsv")

    cfg.set("environment", "deepl_settings_file", str(deepl_settings))
    cfg.set("storage", "backend", "sqlite")
    cfg.set("storage", "sqlite_db_path", str(db_path))
    cfg.set("project_structure", "generated_results_dir", str(results_dir))
    cfg.set("settings", "favorites_output_dir", str(favorites_dir))
    cfg.set("settings", "send_to_anki_after_export", "false")
    cfg.set("secrets", "secrets_file", str(secrets_path))
    cfg.set("server", "enabled", "true")
    cfg.set("server", "host", "127.0.0.1")
    cfg.set("server", "port", str(ports["controller"]))
    cfg.set("server", "controller_port", str(ports["controller"]))
    cfg.set("server", "api_key", api_token)
    cfg.set("services", "spacy_server_url", f"http://127.0.0.1:{ports['spacy']}")
    cfg.set("services", "translation_server_url", f"http://127.0.0.1:{ports['translation']}")
    cfg.set("services", "intellifiller_server_url", f"http://127.0.0.1:{ports['intellifiller']}")
    cfg.set("services", "anki_connect_url", f"http://127.0.0.1:{ports['anki_connect']}")
    cfg.set("pipeline", "fast_connectivity_check_ips", "")
    cfg.set("pipeline", "failover_strategy", "chain")
    cfg.set("pipeline", "text_provider_chain", "google, deepl, argos")
    cfg.set("pipeline", "lemma_provider_chain", "google, deepl, argos")

    iso_cfg_path = iso_dir / "config.ini"
    with iso_cfg_path.open("w", encoding="utf-8") as handle:
        cfg.write(handle)
    return iso_cfg_path, db_path, results_dir, favorites_dir


def _verify_fixture_bounds(
    zid: str,
    sentences: list[Any],
    expected_windows: int,
    fixture_name: str | None = None,
) -> None:
    if len(sentences) < 1:
        raise AssertionError(f"[{zid}] Expected >= 1 parsed sentence, got {len(sentences)}")
    if expected_windows < 1:
        raise AssertionError(f"[{zid}] Expected >= 1 window, got {expected_windows}")
    if fixture_name and fixture_name in GOLDEN_FIXTURE_BOUNDS:
        min_s, max_s, min_w, max_w = GOLDEN_FIXTURE_BOUNDS[fixture_name]
        if not (min_s <= len(sentences) <= max_s):
            raise AssertionError(
                f"[{zid}] Fixture {fixture_name} sentence_count={len(sentences)} outside [{min_s}, {max_s}]"
            )
        if not (min_w <= expected_windows <= max_w):
            raise AssertionError(
                f"[{zid}] Fixture {fixture_name} expected_windows={expected_windows} outside [{min_w}, {max_w}]"
            )


def _verify_bootstrap_json(html: str, zid: str) -> dict[str, Any]:
    match = _BOOTSTRAP_SCRIPT_RE.search(html)
    if match is None:
        raise AssertionError(f"[{zid}] Rendered HTML missing <script id=\"kardenwort-bootstrap\"> JSON island")
    raw_json = match.group(1).strip()
    try:
        payload = json.loads(raw_json)
    except ValueError as exc:
        raise AssertionError(f"[{zid}] Invalid #kardenwort-bootstrap JSON: {exc}") from exc
    if not isinstance(payload, dict) or not payload:
        raise AssertionError(f"[{zid}] #kardenwort-bootstrap JSON must be a non-empty object")
    session_data = payload.get("session_data") if isinstance(payload.get("session_data"), dict) else {}
    observed_zids = {
        str(val)
        for val in (
            payload.get("zid"),
            payload.get("session_zid"),
            session_data.get("zid"),
            session_data.get("session_zid"),
        )
        if val
    }
    if zid not in observed_zids:
        raise AssertionError(f"[{zid}] #kardenwort-bootstrap ZID mismatch: observed={sorted(observed_zids)}")
    return payload


def _verify_twin_traffic(
    zid: str,
    source_text: str,
    *,
    spacy_requests: int | None = None,
    translation_requests: int | None = None,
    expect_translation_traffic: bool = False,
) -> None:
    if spacy_requests is not None and any(ch.isalpha() for ch in source_text) and spacy_requests <= 0:
        raise AssertionError(f"[{zid}] Expected > 0 SpaCy Digital Twin requests, observed {spacy_requests}")
    if translation_requests is not None and expect_translation_traffic and translation_requests <= 0:
        raise AssertionError(
            f"[{zid}] Expected > 0 Translation Digital Twin requests for auto-translation, "
            f"observed {translation_requests}"
        )


def _verify_sqlite_translations(
    conn: sqlite3.Connection,
    zid: str,
    *,
    expect_text_translations: bool,
    expect_word_translations: bool,
) -> None:
    if expect_text_translations:
        sent_trans = conn.execute(
            "SELECT COUNT(*) FROM sentences WHERE session_zid = ? "
            "AND TRIM(COALESCE(sentence_destination, '')) != ''",
            (zid,),
        ).fetchone()[0]
        if sent_trans <= 0:
            raise AssertionError(f"[{zid}] Expected non-empty persisted sentence translations, found {sent_trans}")
    if expect_word_translations:
        word_trans = conn.execute(
            "SELECT COUNT(*) FROM words WHERE session_zid = ? "
            "AND TRIM(COALESCE(word_destination, '')) != ''",
            (zid,),
        ).fetchone()[0]
        if word_trans <= 0:
            raise AssertionError(f"[{zid}] Expected non-empty persisted word translations, found {word_trans}")


def _verify_isolated_golden_output(
    html: Any,
    iso_db: Path,
    zid: str,
    source_text: str,
    sentences: list[Any],
    expected_windows: int,
    smc: Any,
    *,
    fixture_name: str | None = None,
    spacy_requests: int | None = None,
    translation_requests: int | None = None,
    expect_text_translations: bool = False,
    expect_word_translations: bool = False,
) -> tuple[int, int, int, bool]:
    """Assert concrete HTML bootstrap, fixture bounds, twin traffic, and isolated SQLite invariants."""
    _verify_fixture_bounds(zid, sentences, expected_windows, fixture_name=fixture_name)
    if smc is not None and expected_windows != smc.get_expected_window_count(len(sentences)):
        raise AssertionError(
            f"[{zid}] expected_windows={expected_windows} mismatches SentencesModeConfig"
        )
    if not isinstance(html, str) or not html.strip():
        raise AssertionError(f"[{zid}] run_render_flow returned empty or non-string HTML")
    lower_html = html.lower()
    if "<html" not in lower_html or "</html>" not in lower_html:
        raise AssertionError(f"[{zid}] Rendered HTML missing <html>...</html> structure")
    if zid not in html:
        raise AssertionError(f"[{zid}] Rendered HTML does not contain session ZID {zid!r}")
    _verify_bootstrap_json(html, zid)
    _verify_twin_traffic(
        zid,
        source_text,
        spacy_requests=spacy_requests,
        translation_requests=translation_requests,
        expect_translation_traffic=expect_text_translations or expect_word_translations,
    )
    if not iso_db.is_file() or iso_db.stat().st_size == 0:
        raise AssertionError(f"[{zid}] Isolated SQLite database missing or empty at {iso_db}")

    conn = sqlite3.connect(f"{iso_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        session_rows = conn.execute("SELECT COUNT(*) FROM sessions WHERE zid = ?", (zid,)).fetchone()[0]
        if session_rows != 1:
            raise AssertionError(f"[{zid}] Expected 1 sessions row for {zid}, found {session_rows}")
        db_sentence_count = conn.execute(
            "SELECT COUNT(*) FROM sentences WHERE session_zid = ?", (zid,)
        ).fetchone()[0]
        if db_sentence_count != len(sentences):
            raise AssertionError(
                f"[{zid}] SQLite sentences count mismatch: db={db_sentence_count}, parsed={len(sentences)}"
            )
        db_word_count = conn.execute(
            "SELECT COUNT(*) FROM words WHERE session_zid = ?", (zid,)
        ).fetchone()[0]
        if any(ch.isalpha() for ch in source_text) and db_word_count <= 0:
            raise AssertionError(
                f"[{zid}] Expected > 0 SQLite words rows for alphabetic source text, found {db_word_count}"
            )
        _verify_sqlite_translations(
            conn,
            zid,
            expect_text_translations=expect_text_translations,
            expect_word_translations=expect_word_translations,
        )
    finally:
        conn.close()

    return len(html.encode("utf-8")), int(db_sentence_count), int(db_word_count), True


def _cleanup_default_temp_dir(path: Path) -> tuple[bool, str | None]:
    try:
        shutil.rmtree(path)
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if path.exists():
        return False, f"directory still present after removal: {path}"
    try:
        path.parent.rmdir()
    except OSError:
        pass
    return True, None


def _validate_golden_summary_entries(
    runs: list[dict[str, Any]],
    summary_entries: list[dict[str, Any]],
    *,
    require_all_fixtures: bool,
    dry_run: bool,
) -> list[str]:
    errors: list[str] = []
    if not summary_entries or len(summary_entries) != len(runs):
        errors.append(
            f"incomplete golden fixture execution: expected {len(runs)} run(s), recorded {len(summary_entries)}"
        )
    seen_list = [str(e.get("fixture") or "") for e in summary_entries]
    if require_all_fixtures:
        if len(seen_list) != len(set(seen_list)):
            errors.append("duplicate golden fixture entries recorded in certifying run")
        seen = set(seen_list)
        missing = sorted(set(GOLDEN_FIXTURE_BOUNDS) - seen)
        extra = sorted(seen - set(GOLDEN_FIXTURE_BOUNDS))
        if missing:
            errors.append(f"missing required golden fixture(s): {', '.join(missing)}")
        if extra:
            errors.append(f"unexpected golden fixture(s): {', '.join(extra)}")
    for entry in summary_entries:
        fixture = str(entry.get("fixture") or "unknown")
        elapsed = entry.get("elapsed_ms")
        bad_elapsed = (
            isinstance(elapsed, bool)
            or not isinstance(elapsed, (int, float))
            or not math.isfinite(elapsed)
            or elapsed < 0
        )
        if bad_elapsed:
            errors.append(f"[{fixture}] invalid elapsed_ms={elapsed!r}")
        if entry.get("checks_passed") is not True:
            errors.append(f"[{fixture}] checks_passed is not True")
        if not dry_run:
            if entry.get("dry_run") is not False:
                errors.append(f"[{fixture}] entry recorded dry_run != False in non-dry run")
            html_bytes = entry.get("html_bytes")
            if isinstance(html_bytes, bool) or not isinstance(html_bytes, int) or html_bytes <= 0:
                errors.append(f"[{fixture}] invalid html_bytes={html_bytes!r}")
            for db_key in ("db_sentence_count", "db_word_count"):
                db_val = entry.get(db_key)
                if isinstance(db_val, bool) or not isinstance(db_val, int) or db_val <= 0:
                    errors.append(f"[{fixture}] invalid {db_key}={db_val!r}")
            bounds = GOLDEN_FIXTURE_BOUNDS.get(fixture)
            sent_cnt = entry.get("db_sentence_count")
            if bounds is not None and type(sent_cnt) is int and not (bounds[0] <= sent_cnt <= bounds[1]):
                errors.append(
                    f"[{fixture}] db_sentence_count={sent_cnt} outside GOLDEN_FIXTURE_BOUNDS [{bounds[0]}, {bounds[1]}]"
                )
    return errors


def _resolve_isolated_output_root(isolated_dir: str | None) -> Path:
    if isolated_dir:
        root = Path(isolated_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = Path(tempfile.gettempdir()) / "kardenwort-e7-goldens" / f"run-{stamp}-{os.getpid()}"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _resolve_repo_head(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _run_isolated_goldens(
    repo_root: Path,
    runs: list[dict[str, Any]],
    kardenwort_desk: Any,
    *,
    isolated_dir: str | None = None,
    dry_run: bool = False,
    protected_root: Path | None = None,
    require_all_fixtures: bool = False,
    workload_hook: Any = None,
    teardown_hook: Any = None,
    run_id: str | None = None,
) -> int:
    if not runs:
        print("[FAIL] isolated goldens error: 0 golden fixtures matched")
        return 1
    effective_run_id = str(run_id or f"goldens-{uuid.uuid4().hex[:12]}")
    started_at = datetime.now(timezone.utc).isoformat()
    repo_head = _resolve_repo_head(repo_root)

    fw_root = Path(protected_root).resolve() if protected_root is not None else repo_root.resolve()
    policies = collect_active_policies(fw_root)
    try:
        validate_test_storage_paths(
            policies,
            extra_paths={"isolated_dir": isolated_dir},
        )
    except UnsafeTestStorageError as exc:
        print(f"[FAIL] isolated goldens unsafe storage path: {exc}")
        return 1
    live_cfg = load_live_config(fw_root)
    protected_ports = derive_protected_ports(live_cfg)
    testing_cfg = TestingIsolationConfig.from_config(live_cfg, protected_ports=protected_ports)
    live_cfg_path = repo_root / "config.ini"
    template_cfg = repo_root / "config.ini.template"
    explicit_dir = bool(isolated_dir)
    iso_root = _resolve_isolated_output_root(isolated_dir)
    secrets_home = iso_root / ".kardenwort-home"
    secrets_home.mkdir(parents=True, exist_ok=True)
    (secrets_home / "secrets.ini").write_text("", encoding="utf-8")
    iso_env, _ = isolate_logging_env(iso_root / "logs")

    summary_entries: list[dict[str, Any]] = []
    firewall_violations: list[str] = []
    firewall_violation_total: int = 0
    completeness_errors: list[str] = []
    error_message: str | None = None
    failed = False

    owned_cwd = iso_root / "cwd"
    owned_cwd.mkdir(parents=True, exist_ok=True)
    fw_dir = iso_root / "offline_firewall"
    violation_log = fw_dir / "child_violations.jsonl"
    boot_dir = prepare_child_firewall_bootstrap(fw_dir / "bootstrap", fw_root, violation_log)
    existing_pp = os.environ.get("PYTHONPATH", "")
    pp_parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
    for entry in (str(repo_root), str(boot_dir)):
        if entry in pp_parts:
            pp_parts.remove(entry)
    child_pp = os.pathsep.join([str(boot_dir), str(repo_root), *pp_parts])
    resolved_runs = [
        {
            **run,
            "dir": Path(run["dir"]).resolve(),
            "file": Path(run["file"]).resolve(),
            "config": Path(run["config"]).resolve(),
        }
        for run in runs
    ]
    scoped_env = {
        "KARDENWORT_HOME": str(secrets_home),
        "KARDENWORT_SECRETS_FILE": None,
        "SSLKEYLOGFILE": None,
        "CHROME_LOG_FILE": iso_env["CHROME_LOG_FILE"],
        "PYTHONPATH": child_pp,
        OFFLINE_FIREWALL_ACTIVE_ENV: "1",
        OFFLINE_FIREWALL_ROOT_ENV: str(fw_root),
        OFFLINE_FIREWALL_LOG_ENV: str(violation_log),
        OFFLINE_FIREWALL_SECRETS_ENV: policies[0].live_secrets_path,
    }

    explicit_twin_ports = frozenset(
        port
        for port in (
            testing_cfg.spacy_twin_port,
            testing_cfg.translation_twin_port,
            testing_cfg.intellifiller_twin_port,
            testing_cfg.anki_connect_twin_port,
        )
        if port != 0
    )
    controller_excluded_ports = protected_ports | explicit_twin_ports

    try:
        with scoped_env_and_cwd(scoped_env, cwd=owned_cwd):
            with checked_firewall_lifetime(
                fw_root,
                policy=policies[0],
                extra_policies=policies[1:],
                on_teardown=teardown_hook,
                violation_log_path=violation_log,
            ):
                with (
                    _isolated_controller_enqueue_server(
                        testing_cfg.controller_port, controller_excluded_ports, ISOLATED_GOLDEN_TOKEN
                    ) as ctrl_port,
                    digital_twin_suite(
                        translation_kwargs={"semicolon_split": True},
                        testing_cfg=testing_cfg,
                        protected_ports=protected_ports,
                    ) as twins,
                ):
                    twin_ports = {
                        "controller": ctrl_port,
                        "spacy": twins.spacy.port,
                        "translation": twins.translation.port,
                        "intellifiller": twins.intellifiller.port,
                        "anki_connect": twins.ankiconnect.port,
                    }
                    if set(twin_ports.values()) & protected_ports:
                        raise RuntimeError(f"Isolated twin port collided with live protected ports: {twin_ports}")

                    for idx, run in enumerate(resolved_runs, start=1):
                        run_dir = iso_root / f"{idx:02d}-{run['dir'].name}"
                        if run["config"].exists():
                            source_cfg = run["config"]
                        elif live_cfg_path.exists():
                            source_cfg = live_cfg_path
                        else:
                            source_cfg = template_cfg

                        iso_cfg, iso_db, iso_results, _ = _build_isolated_config(
                            repo_root, source_cfg, run_dir, twin_ports, ISOLATED_GOLDEN_TOKEN
                        )
                        cfg, resolved_paths, _, _ = kardenwort_desk.load_config(iso_cfg)
                        source_text = run["file"].read_text(encoding="utf-8")
                        sentences, _, smc = kardenwort_desk.parse_source_sentences(source_text, "multi", cfg)
                        expected_windows = smc.get_expected_window_count(len(sentences))
                        is_progressive = (
                            cfg.get("rendering", "display_mode", fallback="").strip().lower() == "progressive"
                        )
                        prog_text = (
                            cfg.get("pipeline", "progressive_text_translation", fallback="true").strip().lower()
                            == "true"
                        )
                        prog_lemma = (
                            cfg.get("pipeline", "progressive_lemma_translation", fallback="true").strip().lower()
                            == "true"
                        )
                        auto_text = cfg.get("triggers", "run_text_translation", fallback="").strip().lower() == "auto"
                        auto_lemma = (
                            cfg.get("triggers", "run_lemma_base_translation", fallback="").strip().lower() == "auto"
                        )
                        expect_text_trans = auto_text and (not is_progressive or not prog_text)
                        expect_word_trans = auto_lemma and (not is_progressive or not prog_lemma)
                        spacy_before = len(twins.spacy.requests)
                        trans_before = len(twins.translation.requests)

                        t0 = time.perf_counter()
                        if not dry_run:
                            html = kardenwort_desk.run_render_flow(
                                text=source_text,
                                language=run["lang"],
                                zid=run["zid"],
                                text_mode="multi",
                                config=cfg,
                                resolved_paths=resolved_paths,
                                spawn_children=False,
                            )
                            spacy_delta = len(twins.spacy.requests) - spacy_before
                            trans_delta = len(twins.translation.requests) - trans_before
                            (
                                html_bytes,
                                db_sentence_count,
                                db_word_count,
                                checks_passed,
                            ) = _verify_isolated_golden_output(
                                html,
                                iso_db,
                                run["zid"],
                                source_text,
                                sentences,
                                expected_windows,
                                smc,
                                fixture_name=run["dir"].name,
                                spacy_requests=spacy_delta,
                                translation_requests=trans_delta,
                                expect_text_translations=expect_text_trans,
                                expect_word_translations=expect_word_trans,
                            )
                            (run_dir / f"{run['zid']}.html").write_text(html, encoding="utf-8")
                        else:
                            _verify_fixture_bounds(
                                run["zid"], sentences, expected_windows, fixture_name=run["dir"].name
                            )
                            spacy_delta, trans_delta = 0, 0
                            html_bytes, db_sentence_count, db_word_count, checks_passed = 0, 0, 0, True
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        summary_entries.append(
                            {
                                "fixture": run["dir"].name,
                                "zid": run["zid"],
                                "language": run["lang"],
                                "sentence_count": len(sentences),
                                "expected_windows": expected_windows,
                                "html_bytes": html_bytes,
                                "db_sentence_count": db_sentence_count,
                                "db_word_count": db_word_count,
                                "spacy_requests": spacy_delta,
                                "translation_requests": trans_delta,
                                "checks_passed": checks_passed,
                                "isolated_db": str(iso_db),
                                "isolated_results": str(iso_results),
                                "twin_ports": dict(twin_ports),
                                "dry_run": dry_run,
                                "elapsed_ms": elapsed_ms,
                            }
                        )
                    if workload_hook is not None:
                        workload_hook(iso_root, summary_entries)
    except FirewallViolationError as fw_exc:
        failed = True
        firewall_violations = list(fw_exc.violations)
        firewall_violation_total = fw_exc.total_count
        error_message = str(fw_exc)
        (iso_root / "failure.log").write_text(traceback.format_exc(), encoding="utf-8")
        print(f"[FAIL] isolated goldens firewall violation(s): {error_message} (log: {iso_root / 'failure.log'})")
    except Exception as exc:
        failed = True
        error_message = f"{type(exc).__name__}: {exc}"
        (iso_root / "failure.log").write_text(traceback.format_exc(), encoding="utf-8")
        print(f"[FAIL] isolated goldens error: {error_message} (log: {iso_root / 'failure.log'})")
    except BaseException as exc:
        failed = True
        error_message = f"{type(exc).__name__}: {exc}"
        (iso_root / "failure.log").write_text(traceback.format_exc(), encoding="utf-8")
        print(f"[FAIL] isolated goldens aborted: {error_message} (log: {iso_root / 'failure.log'})")
    finally:
        if not failed:
            completeness_errors = _validate_golden_summary_entries(
                runs,
                summary_entries,
                require_all_fixtures=require_all_fixtures,
                dry_run=dry_run,
            )
            if completeness_errors:
                failed = True
                error_message = "; ".join(completeness_errors)
                print(f"[FAIL] isolated goldens completeness error: {error_message}")

        all_checks_passed = bool(
            not failed
            and not firewall_violations
            and not completeness_errors
            and summary_entries
            and all(entry.get("checks_passed") for entry in summary_entries)
        )
        summary_path = iso_root / "isolated_golden_summary.json"
        summary_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "run_id": effective_run_id,
                    "head": repo_head,
                    "started_at": started_at,
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                    "finalized": True,
                    "expected_fixture_count": len(GOLDEN_FIXTURE_BOUNDS),
                    "status": "fail" if failed else "pass",
                    "checks_passed": all_checks_passed,
                    "dry_run": dry_run,
                    "release_certifying": bool(
                        not dry_run
                        and require_all_fixtures
                        and all_checks_passed
                        and len(summary_entries) == len(GOLDEN_FIXTURE_BOUNDS)
                    ),
                    "isolated_dir": str(iso_root),
                    "protected_ports": sorted(protected_ports),
                    "firewall_violations": firewall_violations,
                    "firewall_violation_total": firewall_violation_total,
                    "completeness_errors": completeness_errors,
                    "error": error_message,
                    "runs": summary_entries,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    if failed:
        return 1

    if not explicit_dir:
        cleaned, clean_err = _cleanup_default_temp_dir(iso_root)
        if not cleaned:
            print(f"[FAIL] isolated goldens temp output cleanup failed ({iso_root}): {clean_err}")
            return 1
        if dry_run:
            print(
                f"[PASS] isolated goldens diagnostic run ({len(summary_entries)} fixture(s), "
                "non-certifying: --dry-run, cleaned temp output): firewall active, zero live mutations."
            )
        else:
            print(
                f"[PASS] isolated goldens ({len(summary_entries)} fixture(s), dry_run=False, "
                "cleaned temp output): firewall active, zero live mutations."
            )
    else:
        if not (iso_root / "isolated_golden_summary.json").is_file():
            print(f"[FAIL] isolated goldens explicit summary missing at {iso_root / 'isolated_golden_summary.json'}")
            return 1
        if dry_run:
            print(
                f"[PASS] isolated goldens diagnostic run ({len(summary_entries)} fixture(s), "
                f"non-certifying: --dry-run, summary={iso_root / 'isolated_golden_summary.json'}): "
                "firewall active, zero live mutations."
            )
        else:
            print(
                f"[PASS] isolated goldens ({len(summary_entries)} fixture(s), dry_run=False, "
                f"summary={iso_root / 'isolated_golden_summary.json'}): firewall active, zero live mutations."
            )
    return 0


def _discover_golden_runs(
    fixtures_dir: Path,
    includes: list[str],
    excludes: list[str],
    count: int,
) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for d in sorted(fixtures_dir.glob("*-golden.*")):
        if not d.is_dir():
            continue
        if includes and not any(inc in d.name for inc in includes):
            continue
        if excludes and any(exc in d.name for exc in excludes):
            continue
        name_parts = d.name.split("-")
        if len(name_parts) >= 2 and len(d.suffixes) >= 1:
            zid = name_parts[0]
            lang = d.suffixes[-1].strip(".")
            source_file = d / "source.txt"
            config_file = d / "config.ini"
            if not source_file.exists():
                print(f"Skipping {d.name} - missing source.txt")
                continue
            runs.append(
                {
                    "name": f"{lang.upper()} Golden Sample",
                    "lang": lang,
                    "zid": zid,
                    "dir": d,
                    "file": source_file,
                    "config": config_file,
                }
            )
    return runs * max(1, count)


def _close_all_kardenwort_windows(kardenwort_desk: Any) -> None:
    try:
        ahk_exe = kardenwort_desk.get_ahk_executable()
        if not ahk_exe:
            return
        print("Cleaning up existing Kardenwort desk windows...")
        script = 'SetTitleMatchMode(2)\nids := WinGetList("Kardenwort - ")\nfor id in ids\n    try WinClose(id)'
        subprocess.run([ahk_exe, "*"], input=script, text=True, timeout=15)
        time.sleep(1)
    except Exception as exc:
        print(f"Cleanup warning: {exc}")


def _run_live_unsafe_goldens(
    repo_root: Path,
    runs: list[dict[str, Any]],
    kardenwort_desk: Any,
    no_sidecars: bool,
) -> int:
    from kardenwort_controller import ProcessSupervisor

    config_path = repo_root / "config.ini"
    config_backup = repo_root / "config.ini.backup"

    live_config = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    if config_path.exists():
        live_config.read(config_path, encoding="utf-8-sig")
    backend_timeout = live_config.getint("profiling", "backend_timeout", fallback=90)
    ui_timeout = live_config.getint("profiling", "ui_timeout", fallback=90)
    cleanup_delay = live_config.getint("profiling", "cleanup_delay", fallback=5)

    if config_backup.exists():
        print(f"Found existing {config_backup.name}. Restoring it first.")
        shutil.copy2(config_backup, config_path)
        config_backup.unlink()

    if config_path.exists():
        shutil.copy2(config_path, config_backup)
        print(f"Backed up live config.ini to {config_backup.name}")

    supervisor = None
    if not no_sidecars:
        has_services = live_config.has_section("services") or any(
            run["config"].exists() and "[services]" in run["config"].read_text(encoding="utf-8")
            for run in runs
        )
        if has_services:
            loaded_config, resolved_paths, _, _ = kardenwort_desk.load_config(config_path)
            print("Initializing sidecar supervisor for persistent microservices...")
            supervisor = ProcessSupervisor(loaded_config, resolved_paths, enabled=True)
            supervisor.start()

    suite_failed = False
    try:
        for i, run in enumerate(runs):
            if i > 0 and cleanup_delay > 0:
                print(f"Waiting {cleanup_delay}s for visual inspection before next run...")
                time.sleep(cleanup_delay)
            print("=" * 50)
            print(f"Starting test for {run['lang']}...")
            _close_all_kardenwort_windows(kardenwort_desk)
            print(f"Running {run['name']} (Native AHK Flow)...")

            if run["config"].exists():
                shutil.copy2(run["config"], config_path)
                print(f"Swapped in test-specific config.ini from {run['dir'].name}")
            else:
                if config_backup.exists():
                    shutil.copy2(config_backup, config_path)
                print(f"WARNING: No test-specific config.ini found for {run['dir'].name}.")

            test_config = kardenwort_desk.load_kardenwort_config(repo_root)
            results_dir_str = test_config.get("project_structure", "generated_results_dir", fallback="./results")
            results_dir = Path(results_dir_str)
            if not results_dir.is_absolute():
                results_dir = (repo_root / results_dir).resolve()

            master_dt = datetime.strptime(run["zid"], "%Y%m%d%H%M%S")
            end_zid = (master_dt + timedelta(minutes=15)).strftime("%Y%m%d%H%M%S")

            if results_dir.exists():
                for existing_file in results_dir.rglob("*"):
                    if (
                        existing_file.is_file()
                        and len(existing_file.name) >= 14
                        and existing_file.name[:14].isdigit()
                        and run["zid"] <= existing_file.name[:14] <= end_zid
                    ):
                        try:
                            existing_file.unlink()
                        except OSError as exc:
                            print(f"Warning: could not delete {existing_file}: {exc}")

            try:
                start_time = time.time()
                speed_trace = results_dir / "speed_trace.jsonl"
                initial_size = speed_trace.stat().st_size if speed_trace.exists() else 0

                success = kardenwort_desk.spawn_ahk(
                    ["--zid", run["zid"], "--language", run["lang"], "--desk", str(run["file"])],
                    repo_root,
                )
                if not success:
                    suite_failed = True
                    print(f"FAILED: {run['name']} could not be initiated.")
                    continue

                print(f"SUCCESS: {run['name']} initiated via AHK.")
                try:
                    source_text = run["file"].read_text(encoding="utf-8")
                    test_config = kardenwort_desk.load_kardenwort_config(repo_root)
                    sentences, _, smc = kardenwort_desk.parse_source_sentences(source_text, "multi", test_config)
                    expected_count = smc.get_expected_window_count(len(sentences))
                except Exception as exc:
                    print(f"Warning: Could not dynamically count sentences: {exc}")
                    expected_count = 4 if run["lang"] == "en" else 9

                completed_zids: set[str] = set()
                while len(completed_zids) < expected_count:
                    if speed_trace.exists():
                        try:
                            with speed_trace.open("r", encoding="utf-8") as handle:
                                handle.seek(initial_size)
                                for line in handle:
                                    try:
                                        data = json.loads(line)
                                        if data.get("phase") == "html_generation" and data.get("zid"):
                                            trace_zid = str(data["zid"])
                                            if run["zid"] <= trace_zid <= end_zid:
                                                completed_zids.add(trace_zid)
                                    except (ValueError, TypeError):
                                        pass
                        except OSError:
                            pass
                    if time.time() - start_time > backend_timeout:
                        print(f"TIMEOUT waiting for backend traces: {len(completed_zids)}/{expected_count}")
                        break
                    time.sleep(0.5)

                ahk_repo_env = os.environ.get("AHK_REPO_PATH")
                ahk_repo = Path(ahk_repo_env) if ahk_repo_env else next(repo_root.parent.glob("*-autohotkey"), None)
                if not ahk_repo:
                    print("Could not find autohotkey repository. Set AHK_REPO_PATH.")
                    continue
                ahk_script = ahk_repo / "kardenwort-window" / "tests" / "wait_for_windows.ahk"
                if not ahk_script.exists():
                    print(f"Wait script not found at {ahk_script}")
                    continue

                ahk_exe = kardenwort_desk.get_ahk_executable()
                ui_wait_passed = True
                if ahk_exe:
                    res = subprocess.run(
                        [ahk_exe, str(ahk_script), str(expected_count), str(ui_timeout)],
                        capture_output=True,
                        text=True,
                    )
                    if res.returncode != 0:
                        ui_wait_passed = False
                        print(f"UI Wait FAILED: {res.stdout.strip()}")

                val_start = time.time()
                validation_failed = True
                missing_details: list[str] = []
                while time.time() - val_start < backend_timeout:
                    all_passed = True
                    missing_details = []
                    if len(completed_zids) < expected_count:
                        all_passed = False
                        missing_details.append(f"Only found {len(completed_zids)}/{expected_count} traces")
                    if not ui_wait_passed:
                        all_passed = False
                        missing_details.append("AHK window wait failed")
                    if all_passed:
                        validation_failed = False
                        break
                    time.sleep(1.0)

                if validation_failed:
                    suite_failed = True
                    for msg in missing_details:
                        print(f"    [FAILED] {msg}")
                    with speed_trace.open("a", encoding="utf-8") as handle:
                        handle.write(
                            json.dumps(
                                {
                                    "zid": run["zid"],
                                    "phase": "validation_failed",
                                    "duration": 0.0,
                                    "status": "failed",
                                    "timestamp": datetime.now(timezone.utc).isoformat(),
                                }
                            )
                            + "\n"
                        )
            except Exception as exc:
                suite_failed = True
                print(f"ERROR: {exc}")

        subprocess.run([sys.executable, str(repo_root / "profiling" / "analyze_traces.py")])
        _close_all_kardenwort_windows(kardenwort_desk)
    finally:
        if supervisor:
            supervisor.stop()
        _close_all_kardenwort_windows(kardenwort_desk)
        if config_backup.exists():
            shutil.copy2(config_backup, config_path)
            config_backup.unlink()
            print("Restored original config.ini")

    return 1 if suite_failed else 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Kardenwort Golden Fixtures (isolated by default)")
    parser.add_argument("--include", nargs="+", help="Only run fixtures matching these ZIDs or names")
    parser.add_argument("--exclude", nargs="+", help="Skip fixtures matching these ZIDs or names")
    parser.add_argument("--count", type=int, default=1, help="Number of times to repeat the suite")
    parser.add_argument("--no-sidecars", action="store_true", help="Disable sidecar supervision in --live-unsafe mode")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--isolated",
        action="store_true",
        default=False,
        help="Default safe mode: run strictly against isolated config, SQLite DB, twin ports, and firewall.",
    )
    mode_group.add_argument(
        "--live-unsafe",
        action="store_true",
        default=False,
        help="Explicit opt-in to mutate live config.ini/results and drive live AHK windows.",
    )
    parser.add_argument("--isolated-dir", default=None, help="Explicit run-owned directory for isolated outputs")
    parser.add_argument("--repo-root", default=None, help="Override protected repo root (isolated process tests)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Diagnostic opt-out (non-certifying): validate isolated config/DB/twin-port/sentence setup only.",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="Optional run identifier bound into finalized isolated_golden_summary.json",
    )
    return parser


def main() -> None:
    import kardenwort_desk

    parser = build_arg_parser()
    args = parser.parse_args()
    if args.count < 1:
        print(f"[FAIL] --count must be >= 1, got {args.count}")
        sys.exit(1)

    fixtures_dir = REPO_ROOT / "tests" / "fixtures"
    runs = _discover_golden_runs(
        fixtures_dir,
        args.include or [],
        args.exclude or [],
        args.count,
    )
    if not runs:
        print(f"[FAIL] No golden fixtures matched under {fixtures_dir}")
        sys.exit(1)

    if not args.live_unsafe:
        protected_root = Path(args.repo_root).resolve() if args.repo_root else REPO_ROOT
        unfiltered = not args.include and not args.exclude
        sys.exit(
            _run_isolated_goldens(
                REPO_ROOT,
                runs,
                kardenwort_desk,
                isolated_dir=args.isolated_dir,
                dry_run=args.dry_run,
                protected_root=protected_root,
                require_all_fixtures=unfiltered,
                run_id=args.run_id,
            )
        )

    sys.exit(_run_live_unsafe_goldens(REPO_ROOT, runs, kardenwort_desk, args.no_sidecars))


if __name__ == "__main__":
    main()
