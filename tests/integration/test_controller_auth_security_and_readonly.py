"""Canonical integration suite for controller auth, CORS/CSRF, HTML escaping, redaction, and passive GETs.

Covers UC-11 and UC-12 over real loopback HTTP controllers, real isolated SQLite databases,
and loopback Digital Twins (`tests/fixtures/sidecar_twins.py`) with zero DB mocks and zero sleeps.
"""
from __future__ import annotations

import configparser
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Iterator
import urllib.error
import urllib.request

import pytest

import kardenwort_controller as controller
from kardenwort_controller import ControllerRequestHandler, ProcessSupervisor, SessionArbiter, _controller_runtime
import kardenwort_delivery as delivery
import kardenwort_desk as desk
import kardenwort_enrichment as enrichment
from kardenwort_events import EventDispatcher
import kardenwort_isolation as isolation_cfg
from kardenwort_isolation import OFFLINE_MOCK_PORT
import kardenwort_reword as reword
import kardenwort_secrets as secrets_store
from kardenwort_state_runtime import refresh_preferences
from tests.browser_test_server import create_browser_test_server
from tests.fixtures.sidecar_twins import DigitalTwinSuite, digital_twin_suite


ROOT_DIR = Path(__file__).resolve().parents[2]
TOKEN = "phase3-auth-secret-token"
SESSION_ZID = "20261214130001"
DONOR_ZID = "20261214130002"
DRAFT_ZID = "20261214130003"

HEADERS = [
    "TokenOrder",
    "Quotation",
    "WordSource",
    "WordSourceInflectedForm",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "WordDestination",
    "WordSourceIPA",
    "WordSourceMorphologyAI",
    "WordSourcePOS",
    "WordSourceGender",
    "ClassificationOxford",
    "Provenance",
    "DeskSelected",
]

BROWSER_NAV_HEADERS = {
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Site": "none",
}

HOSTILE_LITERAL = (
    'q"\'&<img src=x onerror=window.__xss=1></script>'
    '<script>window.__xss=2</script> prose Uebersetzung'
)
SKELETON_POISON = "literal skeleton-loader <img src=x onerror=window.__xss=3>"


class _Http10Handler(ControllerRequestHandler):
    protocol_version = "HTTP/1.0"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_raw(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], str]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        resp = opener.open(req, timeout=8.0)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        raw = resp.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status, hdrs, raw


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    status, hdrs, raw = _http_raw(url, method=method, headers=headers, body=body)
    return status, hdrs, json.loads(raw)


def _http_duplicate_host_request(port: int, path: str, host_a: str, host_b: str) -> tuple[int, str]:
    lines = [
        f"GET {path} HTTP/1.1",
        f"Host: {host_a}",
        f"Host: {host_b}",
        "Connection: close",
        "",
        "",
    ]
    raw_req = "\r\n".join(lines).encode("ascii")
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.sendall(raw_req)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    status_line = text.splitlines()[0] if text else ""
    parts = status_line.split()
    status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
    return status_code, text


@contextmanager
def _controller_world(
    tmp_path: Path,
    *,
    init_db: bool = True,
    token: str = TOKEN,
) -> Iterator[tuple[str, Any, Any, DigitalTwinSuite]]:
    with digital_twin_suite() as twins:
        config, paths, gd, _ = desk.load_config(ROOT_DIR / "config.ini")
        results_dir = tmp_path / "results"
        favorites_dir = tmp_path / "favorites"
        results_dir.mkdir(parents=True, exist_ok=True)
        favorites_dir.mkdir(parents=True, exist_ok=True)
        db_path = tmp_path / "controller.db"

        deepl_settings = tmp_path / "deepl-settings.ini"
        deepl_secrets = tmp_path / "deepl-secrets.ini"
        deepl_settings.write_text("[Security]\nSecretsPath=deepl-secrets.ini\n", encoding="utf-8")
        deepl_secrets.write_text("[DeepL]\nKey=dGVzdC1rZXk=\n", encoding="utf-8")

        config.read_dict(
            {
                "storage": {
                    "backend": "sqlite",
                    "sqlite_db_path": str(db_path),
                },
                "project_structure": {"generated_results_dir": str(results_dir)},
                "environment": {"deepl_settings_file": str(deepl_settings)},
                "services": {
                    "spacy_server_url": twins.spacy_url,
                    "translation_server_url": twins.translation_url,
                    "intellifiller_server_url": twins.intellifiller_url,
                },
                "rendering": {"display_mode": "monolithic"},
                "sentences_mode": {"enabled": "false"},
                "wordfill": {"enabled": "false"},
                "pipeline": {
                    "text_provider_chain": "google",
                    "lemma_provider_chain": "google",
                    "failover_strategy": "strict",
                    "fast_connectivity_check_ips": "",
                    "progressive_text_translation": "false",
                },
                "server": {"update_delivery": "controller", "api_key": token},
            }
        )
        paths = dict(paths)
        paths.update(
            base_dir=tmp_path,
            results_dir=results_dir,
            generated_results_dir=results_dir,
            favorites_output_dir=favorites_dir,
            sqlite_db_path=db_path,
            storage_backend="sqlite",
            deepl_settings_file=deepl_settings,
        )
        with _controller_runtime(create_browser_test_server(_Http10Handler)) as server:
            config.set("server", "port", str(server.server_port))
            config.set("server", "controller_port", str(server.server_port))
            gd = dict(gd)
            gd.update(
                server_enabled=True,
                server_api_key=token,
                server_host="127.0.0.1",
                server_port=server.server_port,
                run_intellifiller=False,
            )
            server.config = config
            server.resolved_paths = paths
            server.goldendict = gd
            server.api_key = token
            server.seq_counter = 0
            server.seq_lock = threading.Lock()
            server.start_time = time.time()
            server.arbiter = SessionArbiter(config, paths, wordfill_cfg={"enabled": False})
            server.arbiter.goldendict = gd
            server.supervisor = ProcessSupervisor(config, paths, enabled=False)
            server.wordfill = desk.resolve_wordfill_config(config, paths)
            adapter = (
                desk.SqliteStorageAdapter(config=config, resolved_paths=paths, db_path=db_path)
                if init_db
                else None
            )
            if init_db:
                refresh_preferences(config, paths)
            server.ui_cfg = desk.resolve_ui_config(config)
            server.start()
            yield f"http://127.0.0.1:{server.server_port}", server, adapter, twins


def _seed_session(
    adapter: Any,
    zid: str = SESSION_ZID,
    *,
    slug: str = "auth-session",
    sentence: str = "Das Haus ist alt.",
    word: str = "Haus",
    trans: str = "house",
    ipa: str = "/haʊs/",
    morph: str = "Substantiv",
) -> None:
    adapter.save_session(
        session_zid=zid,
        slug=slug,
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=sentence,
        headers=list(HEADERS),
        data_rows=[
            [
                "0", word, word, word, "1", sentence, trans,
                trans, ipa, morph, "n.", "n", "3k:A1", "live:test", "1",
            ]
        ],
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": sentence,
                "sentence_destination": trans,
                "sentence_destination2": trans,
                "text_provenance": "live:test",
            }
        ],
    )


def _set_unconfigured_key(server: Any, mode: str) -> None:
    if mode == "absent":
        if hasattr(server, "api_key"):
            delattr(server, "api_key")
        if server.config.has_option("server", "api_key"):
            server.config.remove_option("server", "api_key")
    elif mode == "empty":
        server.api_key = ""
        server.config.set("server", "api_key", "")
    elif mode == "whitespace":
        server.api_key = "   \t\n  "
        server.config.set("server", "api_key", "   \t\n  ")
    else:
        raise ValueError(f"Unknown key mode: {mode}")


def _snapshot_db(adapter: Any) -> dict[str, list[dict[str, Any]]]:
    with adapter.db.get_connection(read_only=True) as conn:
        return {
            "sessions": [dict(r) for r in conn.execute("SELECT * FROM sessions ORDER BY zid").fetchall()],
            "sentences": [
                dict(r)
                for r in conn.execute("SELECT * FROM sentences ORDER BY session_zid, sentence_index").fetchall()
            ],
            "words": [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM words ORDER BY session_zid, sentence_index, token_order"
                ).fetchall()
            ],
            "projects": [dict(r) for r in conn.execute("SELECT * FROM projects ORDER BY id").fetchall()],
            "project_sessions": [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM project_sessions ORDER BY project_id, order_index, session_zid"
                ).fetchall()
            ],
            "overview_selections": [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM overview_selections ORDER BY session_zid, sentence_index, token_order"
                ).fetchall()
            ],
        }


def _snapshot_dir(directory: Path) -> dict[str, str]:
    if not directory.exists():
        return {}
    return {
        str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.rglob("*"))
        if p.is_file() and p.name not in ("db.log", "speed_trace.jsonl")
    }


# =============================================================================
# 1. Fail-Closed API Token Auth, Path Traversal & TSV Content-Disposition
# =============================================================================

@pytest.mark.parametrize("key_mode", ["empty", "whitespace", "absent"])
def test_unconfigured_api_key_fails_closed_across_sensitive_routes(tmp_path: Path, key_mode: str):
    with _controller_world(tmp_path) as (server_url, server, adapter, _):
        _seed_session(adapter, SESSION_ZID)
        pid = adapter.db.create_project(title="SecretProject", slug="secret-proj")
        adapter.db.link_session_to_project(pid, SESSION_ZID)

        dispatcher = EventDispatcher.get_instance()
        stream_id = f"stream-unconfig-{key_mode}"
        q = dispatcher.register_stream(stream_id, [SESSION_ZID])
        with server.arbiter.enrichment_queue._lock:
            server.arbiter.enrichment_queue._active_progressive_sessions[SESSION_ZID] = True
        try:
            _set_unconfigured_key(server, key_mode)

            st, _, payload = _http_json(
                f"{server_url}/api/v1/events/subscriptions",
                method="POST",
                body={"stream_id": stream_id, "sessions": [SESSION_ZID]},
            )
            assert st == 403 and payload.get("error_code") == "TOKEN_NOT_CONFIGURED"

            st_dump, _, raw_dump = _http_raw(f"{server_url}/api/v1/admin/backup/dump.sql")
            assert st_dump == 403
            assert json.loads(raw_dump).get("error_code") == "TOKEN_NOT_CONFIGURED"
            assert "CREATE TABLE" not in raw_dump

            sensitive_gets = (
                f"/api/v1/sessions/{SESSION_ZID}/tsv",
                f"/api/v1/admin/sessions/{SESSION_ZID}/tsv",
                f"/sessions/{SESSION_ZID}/tsv",
                "/api/v1/admin/sessions",
                "/api/v1/admin/trash",
                "/api/v1/admin/telemetry",
                "/api/v1/admin/projects",
                f"/api/v1/admin/projects/synthesize?project_id={pid}",
                f"/events?session={SESSION_ZID}",
                f"/api/v1/events?session={SESSION_ZID}",
                f"/session/status?zid={SESSION_ZID}",
                f"/api/v1/sessions/{SESSION_ZID}/worker_status",
            )
            for route in sensitive_gets:
                st_r, _, raw_r = _http_raw(f"{server_url}{route}")
                assert st_r == 403, (route, key_mode, st_r, raw_r[:200])
                assert json.loads(raw_r).get("error_code") == "TOKEN_NOT_CONFIGURED"
                assert "SecretProject" not in raw_r
                assert "Das Haus ist alt." not in raw_r

            st_null, _, pay_null = _http_json(f"{server_url}/api/v1/health", headers={"Origin": "null"})
            assert st_null == 403 and pay_null.get("error_code") == "TOKEN_NOT_CONFIGURED"

            # Positive controls remain open without leaking active_progressive_sessions
            st_h, _, pay_h = _http_json(f"{server_url}/api/v1/health")
            assert st_h == 200 and pay_h["data"]["ok"] is True

            st_c, _, pay_c = _http_json(f"{server_url}/api/v1/config")
            assert st_c == 200 and pay_c["status"] == "success"

            st_q, _, pay_q = _http_json(f"{server_url}/api/v1/queue/status")
            assert st_q == 200 and "active_progressive_sessions" not in pay_q["data"]
        finally:
            dispatcher.unregister_stream(stream_id, q)
            with server.arbiter.enrichment_queue._lock:
                server.arbiter.enrichment_queue._active_progressive_sessions.pop(SESSION_ZID, None)


def test_configured_token_traversal_queue_status_and_tsv_disposition(tmp_path: Path):
    with _controller_world(tmp_path) as (server_url, server, adapter, _):
        _seed_session(adapter, SESSION_ZID, slug='привет"мир')

        # Path traversal under /web/ is rejected
        st_trav, _, _ = _http_raw(f"{server_url}/web/../assets/admin.html")
        assert st_trav in (401, 403)

        # /api/v1/queue/status redacts active_progressive_sessions without token, includes it with valid token
        st_no, _, pay_no = _http_json(f"{server_url}/api/v1/queue/status")
        assert st_no == 200 and "active_progressive_sessions" not in pay_no["data"]

        st_ok, _, pay_ok = _http_json(
            f"{server_url}/api/v1/queue/status",
            headers={"X-API-Token": server.api_key},
        )
        assert st_ok == 200 and "active_progressive_sessions" in pay_ok["data"]

        # Wrong token on mutating route fails with 403 + no-store + no-referrer + no secret leak
        st_wrong, hdrs_wrong, body_wrong = _http_raw(
            f"{server_url}/session/create",
            method="POST",
            headers={"X-API-Token": "wrong-secret"},
            body={"text": "Haus.", "language": "de", "bypass_lang_check": True},
        )
        assert st_wrong == 403
        assert hdrs_wrong.get("cache-control") == "no-store"
        assert hdrs_wrong.get("referrer-policy") == "no-referrer"
        assert server.api_key not in body_wrong

        # TSV download sanitizes Unicode & quotes in Content-Disposition
        st_tsv, hdrs_tsv, body_tsv = _http_raw(
            f"{server_url}/api/v1/sessions/{SESSION_ZID}/tsv",
            headers={"X-API-Token": server.api_key},
        )
        assert st_tsv == 200
        cd = hdrs_tsv.get("content-disposition", "")
        assert "attachment; filename=" in cd
        assert "filename*=UTF-8''" in cd
        assert "\r" not in cd and "\n" not in cd
        assert "Haus" in body_tsv


# =============================================================================
# 2. Hostile Origin / CORS Rejection, Duplicate Host & GoldenDict Iframe CSRF
# =============================================================================

def test_hostile_cors_duplicate_host_and_goldendict_iframe_csrf(tmp_path: Path):
    with _controller_world(tmp_path) as (server_url, server, adapter, _):
        _seed_session(adapter, SESSION_ZID)
        before_db = _snapshot_db(adapter)
        hostile_origins = ("http://127.0.0.1:59998", "http://localhost:59998", "https://evil.example")

        routes = (
            ("/session/create", "POST", {"text": "Das Haus ist alt.", "language": "de", "bypass_lang_check": True}),
            ("/admin", "GET", None),
            ("/admin/", "GET", None),
            (f"/api/v1/lookup?session_zid={SESSION_ZID}&language=de", "GET", None),
            (f"/lookup?session_zid={SESSION_ZID}", "GET", None),
        )
        for path, method, body in routes:
            for origin in hostile_origins:
                _, opt_hdrs, _ = _http_raw(
                    f"{server_url}{path}",
                    method="OPTIONS",
                    headers={"Origin": origin, "Access-Control-Request-Method": method},
                )
                assert opt_hdrs.get("access-control-allow-origin") != origin

            st_err, err_hdrs, err_body = _http_raw(
                f"{server_url}{path}",
                method=method,
                headers={"Origin": "http://127.0.0.1:59998"},
                body=body,
            )
            assert st_err == 403
            assert err_hdrs.get("cache-control") == "no-store"
            assert err_hdrs.get("referrer-policy") == "no-referrer"
            assert err_hdrs.get("access-control-allow-origin") != "http://127.0.0.1:59998"
            assert server.api_key not in err_body

        # Duplicate Host header rejected on raw HTTP/1.1 connection
        dup_status, _ = _http_duplicate_host_request(
            server.server_port,
            f"/lookup?session_zid={SESSION_ZID}",
            f"127.0.0.1:{server.server_port}",
            "evil.example",
        )
        assert dup_status in (400, 403)

        # Cross-site no-referrer iframe CSRF attacks rejected with frame-ancestors 'none'
        qt_ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) QtWebEngine/6.7.0 Chrome/118.0.0.0 Safari/537.36"
        )
        lookup_path = "/lookup?text=Das+Haus+ist+alt.&language=de&view=goldendict"
        for bad_headers in (
            {
                "User-Agent": qt_ua,
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
            },
            {
                "User-Agent": f"{qt_ua} GoldenDict/WebEngine",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
            },
        ):
            st_csrf, hdrs_csrf, body_csrf = _http_raw(f"{server_url}{lookup_path}", headers=bad_headers)
            assert st_csrf == 403
            assert hdrs_csrf.get("content-security-policy") == "frame-ancestors 'none'"
            assert server.api_key not in body_csrf

        assert _snapshot_db(adapter) == before_db

        # Positive controls: trusted GoldenDict Referer & top-level document navigation
        expected_csp = f"frame-ancestors {ControllerRequestHandler._GOLDENDICT_FRAME_ANCESTORS}"
        for good_headers in (
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "Referer": "gdlookup://localhost/",
            },
            dict(BROWSER_NAV_HEADERS, **{"User-Agent": qt_ua}),
        ):
            st_ok, hdrs_ok, _ = _http_raw(f"{server_url}{lookup_path}", headers=good_headers)
            assert st_ok == 200
            assert hdrs_ok.get("content-security-policy") == expected_csp


# =============================================================================
# 3. HTML Escaping Sinks & Token-Free Rendering (Pure Python)
# =============================================================================

def test_html_escaping_sinks_and_lookup_token_isolation(tmp_path: Path):
    base_cfg_path = ROOT_DIR / "config.ini"
    if not base_cfg_path.is_file():
        base_cfg_path = ROOT_DIR / "config.ini.template"
    config, paths, gd, _ = desk.load_config(base_cfg_path)
    deepl_settings = tmp_path / "deepl-settings.ini"
    deepl_settings.write_text("[Security]\n", encoding="utf-8")
    config.set("environment", "deepl_settings_file", str(deepl_settings))
    config.set("pipeline", "fast_connectivity_check_ips", "")
    config.set("storage", "backend", "tsv")
    config.set("rendering", "display_mode", "monolithic")
    config.set("sentences_mode", "enabled", "true")
    config.set("sentences_mode", "delivery_mode", "container")
    config.set("wordfill", "enabled", "false")
    config.set("classification", "enabled", "true")

    paths = dict(paths)
    paths.update(
        storage_backend="tsv",
        sqlite_db_path=tmp_path / "escape.db",
        results_dir=tmp_path,
        generated_results_dir=tmp_path,
    )
    leaked_key = "lookup-secret-must-not-resurrect"
    gd = dict(gd)
    gd.update(
        server_enabled=True,
        server_api_key=leaked_key,
        sections=["source", "translation", "lemmas"],
        lemma_columns=["inflected", "lemma", "translation", "ipa", "morphology", "pos", "gender"],
    )

    hostile_rows = [
        [
            "0", "Haus", HOSTILE_LITERAL, HOSTILE_LITERAL, "1",
            "Das Haus ist alt.", "Dom staryi.",
            HOSTILE_LITERAL, HOSTILE_LITERAL, HOSTILE_LITERAL,
            HOSTILE_LITERAL, HOSTILE_LITERAL, f"3k:{HOSTILE_LITERAL}", HOSTILE_LITERAL, "1",
        ],
        [
            "1", "Baum", "Baum", "Baum", "2",
            "Der Baum ist hoch.", "Derevo vysokoe.",
            SKELETON_POISON, SKELETON_POISON, SKELETON_POISON,
            "n.", "m", "5k:B2", "live:test", "0",
        ],
    ]

    with digital_twin_suite(translation_kwargs={"semicolon_split": True}) as twins:
        twins.apply_to_config(config)

        # 1. Lookup HTML with explicit api_token="" must not resurrect server_api_key or leak raw XSS
        html_empty = desk.render_lookup_html(
            text="Das Haus ist alt.",
            language="de",
            target_lang="ru",
            config=config,
            resolved_paths=paths,
            zid=SESSION_ZID,
            goldendict=gd,
            comments=[],
            headers=list(HEADERS),
            data_rows=hostile_rows,
            sentence_translation=HOSTILE_LITERAL,
            session_zid=SESSION_ZID,
            api_token="",
            server_enabled=True,
        )
        assert leaked_key not in html_empty
        assert '"server_api_key"' not in html_empty
        assert "<img src=x onerror=" not in html_empty
        assert "</script><script>" not in html_empty

        # 2. Disabled lookup HTML emits zero <script> tags, zero tokens, zero duplicate title attrs
        admitted = "admitted-token-only"
        html_disabled = desk.render_lookup_html(
            text="Das Haus ist alt.",
            language="de",
            target_lang="ru",
            config=config,
            resolved_paths=paths,
            zid=SESSION_ZID,
            goldendict=gd,
            comments=[],
            headers=list(HEADERS),
            data_rows=hostile_rows,
            sentence_translation="Dom staryi.",
            session_zid=SESSION_ZID,
            api_token=admitted,
            server_enabled=False,
        )
        assert admitted not in html_disabled
        assert leaked_key not in html_disabled
        assert "<script" not in html_disabled.lower()
        assert "<img src=x onerror=" not in html_disabled
        dup_titles = re.findall(r'<button\b[^>]*\btitle="[^"]*"[^>]*\btitle="[^"]*"[^>]*>', html_disabled)
        assert dup_titles == []

        # 3. Full Desk HTML via run_render_flow escapes hostile payloads across cells & JSON islands
        tsv_path = tmp_path / f"{SESSION_ZID}-hostile.de.tsv"
        desk.save_tsv_rows_safely(tsv_path, [], list(HEADERS), hostile_rows)
        desk_html = desk.run_render_flow(
            text="Das Haus ist alt.\nDer Baum ist hoch.",
            language="de",
            zid=SESSION_ZID,
            text_mode="multi",
            config=config,
            resolved_paths=paths,
            tsv_path=tsv_path,
            spawn_children=False,
            api_token="",
            server_enabled=False,
        )
        assert "<img src=x onerror=" not in desk_html
        assert "</script><script>" not in desk_html
        assert leaked_key not in desk_html


# =============================================================================
# 4. HTTP 500 Secret & Windows/Unix Path Redaction (/api/v1/... Preserved)
# =============================================================================

def test_http_500_redacts_secrets_and_paths_while_preserving_api_routes(
    tmp_path: Path, monkeypatch, caplog
):
    direct_msg = (
        "Failed opening C:/Users/Alice Smith/my secret.db and "
        r"C:\Users\Alice\a b c d e.tsv and /home/alice/my dir/a b c d e.ini "
        "on route=/api/v1/admin/sessions because http/1.1 error"
    )
    assert controller._redact_unhandled_error(direct_msg) == (
        "Failed opening [PATH] and [PATH] and [PATH] "
        "on route=/api/v1/admin/sessions because http/1.1 error"
    )

    with _controller_world(tmp_path) as (server_url, server, _, _):
        configured_key = server.api_key
        secret_msg = (
            f"Unhandled failure Bearer top-bearer-secret-999 "
            f"api_key=param-secret-888 X-API-Token: hdr-secret-777 "
            f"raw_key={configured_key} "
            r"win=C:\Users\Alice Smith\AppData\Local\kardenwort.db "
            "posix=/home/alice/private dir/secret.ini "
            "route=/api/v1/admin/sessions"
        )

        def _boom():
            raise RuntimeError(secret_msg)

        monkeypatch.setattr(server.arbiter, "get_queue_status", _boom)

        with caplog.at_level(logging.ERROR, logger="kardenwort.desk.controller"):
            st, _, payload = _http_json(
                f"{server_url}/api/v1/queue/status",
                headers={"X-API-Token": configured_key},
            )

        assert st == 500
        assert payload["status"] == "error"
        assert payload["error_code"] == "SERVER_ERROR"

        log_text = "\n".join(rec.getMessage() for rec in caplog.records)
        combined = json.dumps(payload) + "\n" + log_text
        for forbidden in (
            "top-bearer-secret-999",
            "param-secret-888",
            "hdr-secret-777",
            configured_key,
            "Alice Smith",
            "kardenwort.db",
            "/home/alice/private dir/secret.ini",
        ):
            assert forbidden not in combined, f"Leaked {forbidden!r} in 500 response/logs"
        assert "/api/v1/admin/sessions" in log_text


# =============================================================================
# 5. Passive GET Read-Only Guarantees (SQLite Abort Triggers + Digital Twins)
# =============================================================================

def test_passive_gets_are_strictly_readonly_with_zero_db_or_provider_side_effects(tmp_path: Path):
    with _controller_world(tmp_path) as (server_url, server, adapter, twins):
        server.config.set("wordfill", "enabled", "true")
        server.config.set("wordfill", "scan_roots", str(server.resolved_paths["results_dir"]))
        server.wordfill = desk.resolve_wordfill_config(server.config, server.resolved_paths)

        _seed_session(adapter, DONOR_ZID, slug="donor", ipa="/haʊs/", morph="Substantiv, n.")
        _seed_session(adapter, SESSION_ZID, slug="target", ipa="", morph="")
        pid = adapter.db.create_project(title="ReadOnly Project", slug="readonly-proj")
        adapter.db.link_session_to_project(pid, SESSION_ZID, order_index=0)

        # Install real SQLite write-abort triggers on core tables (zero DB mocks!)
        guard_tables = ("sessions", "sentences", "words", "projects", "project_sessions", "overview_selections")
        with adapter.db.get_connection() as conn:
            for tbl in guard_tables:
                for op in ("INSERT", "UPDATE", "DELETE"):
                    conn.execute(
                        f"CREATE TRIGGER trg_ro_{tbl}_{op.lower()} BEFORE {op} ON {tbl} "
                        f"BEGIN SELECT RAISE(ABORT, 'passive GET attempted {op} on {tbl}'); END;"
                    )

        with controller._DRAFT_SESSIONS_LOCK:
            controller._DRAFT_SESSIONS[DRAFT_ZID] = {
                "text": "Das Haus ist alt.",
                "language": "en",
                "text_mode": "single",
                "theme": "dark",
                "zoom": "100",
                "tsv_path": None,
                "seq_num": None,
                "mismatch_info": {
                    "is_mismatch": True,
                    "detected_language": "de",
                    "expected_language": "en",
                    "detected_name": "German",
                    "expected_name": "English",
                    "confidence": 0.99,
                    "action": "prompt",
                    "text": "Das Haus ist alt.",
                    "session_zid": DRAFT_ZID,
                },
            }

        before_db = _snapshot_db(adapter)
        before_files = _snapshot_dir(Path(server.resolved_paths["results_dir"]))
        try:
            passive_requests = (
                (f"/session/render?session_zid={SESSION_ZID}", BROWSER_NAV_HEADERS),
                (f"/?zid={SESSION_ZID}", BROWSER_NAV_HEADERS),
                (
                    "/lookup?text=Das+Haus+ist+alt.&language=de&view=goldendict",
                    {
                        "Sec-Fetch-Mode": "navigate",
                        "Sec-Fetch-Dest": "iframe",
                        "Sec-Fetch-Site": "cross-site",
                        "Referer": "gdlookup://localhost/",
                    },
                ),
                (f"/api/v1/lookup?session_zid={SESSION_ZID}&language=de", {"X-API-Token": server.api_key}),
                (f"/session/render?project_id={pid}", BROWSER_NAV_HEADERS),
                (f"/api/v1/admin/projects/synthesize?project_id={pid}", {"X-API-Token": server.api_key}),
                (f"/verify-language?session_zid={DRAFT_ZID}", BROWSER_NAV_HEADERS),
            )
            for route, hdrs in passive_requests:
                st, _, body = _http_raw(f"{server_url}{route}", headers=hdrs)
                assert st == 200, (route, st, body[:200])

            assert _snapshot_db(adapter) == before_db
            assert _snapshot_dir(Path(server.resolved_paths["results_dir"])) == before_files
            assert twins.spacy.requests == []
            assert twins.translation.requests == []
            assert twins.intellifiller.requests == []
        finally:
            with controller._DRAFT_SESSIONS_LOCK:
                controller._DRAFT_SESSIONS.pop(DRAFT_ZID, None)


def test_passive_get_missing_sqlite_db_fails_without_creating_file(tmp_path: Path):
    with _controller_world(tmp_path, init_db=False) as (server_url, server, _, _):
        db_path = Path(server.resolved_paths["sqlite_db_path"])
        assert not db_path.exists()
        st, _, _ = _http_raw(
            f"{server_url}/session/render?session_zid=20261214999999",
            headers=BROWSER_NAV_HEADERS,
        )
        assert st == 500
        assert not db_path.exists(), "Passive GET must never implicitly create a missing SQLite DB"


# =============================================================================
# 6. ERR_UNSUPPORTED_PROVIDER & Exhaustive ERROR_STATUS_MATRIX Parity
# =============================================================================

def test_err_unsupported_provider_and_error_status_matrix_parity(tmp_path: Path, monkeypatch):
    catalog = json.loads((ROOT_DIR / "schemas" / "error_catalog.json").read_text(encoding="utf-8"))
    catalog_codes = {entry["code"] for entry in catalog["error_codes"]}
    enum_codes = {member.value for member in desk.ErrorCode}
    matrix_codes = set(controller.ERROR_STATUS_MATRIX.keys())

    assert matrix_codes == enum_codes
    assert matrix_codes == catalog_codes
    assert controller.ERROR_STATUS_MATRIX["ERR_UNSUPPORTED_PROVIDER"] == 400

    stage_err = desk._translation_stage_error(
        desk.TranslationException("Unsupported provider", envelope={"code": "ERR_UNSUPPORTED_PROVIDER"})
    )
    assert stage_err["code"] == "ERR_UNSUPPORTED_PROVIDER"
    assert stage_err["retryable"] is False

    with _controller_world(tmp_path) as (server_url, server, _, _):
        headers = {"X-API-Token": server.api_key}
        expected_cases = (
            (desk.ErrorCode.ERR_UNSUPPORTED_PROVIDER, 400),
            (desk.ErrorCode.MUTATION_NOT_ALLOWED, 403),
            (desk.ErrorCode.ERR_DECK_NOT_FOUND, 404),
            (desk.ErrorCode.AMBIGUOUS_OCCURRENCE, 409),
            (desk.ErrorCode.ERR_NOTE_TYPE_MISMATCH, 422),
            (desk.ErrorCode.ERR_RATE_LIMIT, 429),
            (desk.ErrorCode.ERR_TRANSLATION_FAILED, 502),
            (desk.ErrorCode.ERR_ANKI_NOT_RUNNING, 503),
            (desk.ErrorCode.ERR_TIMEOUT, 504),
            (desk.ErrorCode.DEPENDENCY_MISSING, 500),
        )
        for code, expected_status in expected_cases:
            monkeypatch.setattr(
                server.arbiter,
                "get_queue_status",
                lambda c=code: (_ for _ in ()).throw(desk.StructuredError(c, f"Simulated {c.value}")),
            )
            st, _, payload = _http_json(f"{server_url}/api/v1/queue/status", headers=headers)
            assert st == expected_status, (code, st, payload)
            assert payload["error_code"] == code.value

        # Verify /api/v1/config 409 ROW_STALE conflict envelope
        st_get, _, snap = _http_json(f"{server_url}/api/v1/config", headers=headers)
        assert st_get == 200
        rev = snap["data"]["preferences"]["revisions"]["filter_selected_only"]
        st_set, _, _ = _http_json(
            f"{server_url}/api/v1/config",
            method="POST",
            headers=headers,
            body={"filter_selected_only": True, "expected_revision": rev},
        )
        assert st_set == 200

        st_conf, _, conf = _http_json(
            f"{server_url}/api/v1/config",
            method="POST",
            headers=headers,
            body={"filter_selected_only": False, "expected_revision": rev},
        )
        assert st_conf == 409
        assert conf["status"] == "error"
        assert conf["ok"] is False
        assert conf["error_code"] == "ROW_STALE"
        assert "current" in conf and "current" in conf["data"]


# =============================================================================
# 7. Translation Sidecar Config Fail-Fast & SQLite Provenance Diagnostics
# =============================================================================

def test_translation_sidecar_config_fails_fast_and_preserves_valid_flags():
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.add_section("services")
    cfg.set("services", "translation_server_url", "http://127.0.0.1:8082")
    cfg.add_section("translation")
    cfg.set("translation", "google_max_concurrency", "2")
    cfg.set("translation", "google_request_delay", "0.25")
    cfg.set("translation", "enable_translation_cache", "false")
    cfg.set("translation", "cache_size", "4096")
    cfg.set("translation", "auto_provider_failover", "true")
    cfg.set("translation", "warmup_argos", "false")
    cfg.set("translation", "argos_concurrency", "3")

    sup = ProcessSupervisor(cfg, {}, enabled=False)
    try:
        cmd = sup.services["translation"].launch_cmd
        assert cmd[cmd.index("--google-concurrency") + 1] == "2"
        assert cmd[cmd.index("--google-delay") + 1] == "0.25"
        assert "--no-cache" in cmd
        assert cmd[cmd.index("--cache-size") + 1] == "4096"
        assert "--auto-failover" in cmd
        assert "--no-warmup-argos" in cmd
        assert "--warmup-argos" not in cmd
        assert cmd[cmd.index("--argos-concurrency") + 1] == "3"
    finally:
        sup.job.close()

    zero_delay_cfg = configparser.ConfigParser(interpolation=None)
    zero_delay_cfg.add_section("translation")
    zero_delay_cfg.set("translation", "google_request_delay", "0")
    sup_zero = ProcessSupervisor(zero_delay_cfg, {}, enabled=False)
    try:
        zero_cmd = sup_zero.services["translation"].launch_cmd
        assert zero_cmd[zero_cmd.index("--google-delay") + 1] == "0"
    finally:
        sup_zero.job.close()

    empty_sup = ProcessSupervisor(configparser.ConfigParser(interpolation=None), {}, enabled=False)
    try:
        empty_cmd = empty_sup.services["translation"].launch_cmd
        assert "--auto-failover" in empty_cmd
        assert "--warmup-argos" in empty_cmd
        assert empty_cmd[empty_cmd.index("--argos-concurrency") + 1] == "2"
        for omitted in ("--google-concurrency", "--google-delay", "--cache-size", "--no-cache"):
            assert omitted not in empty_cmd
    finally:
        empty_sup.job.close()

    malformed_cases = (
        ("google_max_concurrency", "not-an-int"),
        ("google_max_concurrency", "0"),
        ("google_request_delay", "fast"),
        ("google_request_delay", "-0.5"),
        ("google_request_delay", "-0.0"),
        ("google_request_delay", "nan"),
        ("enable_translation_cache", "maybe"),
        ("cache_size", "huge"),
        ("cache_size", "0"),
        ("auto_provider_failover", "sometimes"),
        ("warmup_argos", "later"),
        ("argos_concurrency", "two"),
        ("argos_concurrency", "-1"),
    )
    for key, bad_val in malformed_cases:
        bad_cfg = configparser.ConfigParser(interpolation=None)
        bad_cfg.add_section("translation")
        bad_cfg.set("translation", key, bad_val)
        with pytest.raises(ValueError, match=re.escape(key)):
            ProcessSupervisor(bad_cfg, {}, enabled=False)

    # spacy_model_idle_ttl: valid values preserve/omit --model-ttl; malformed values fail fast
    ttl_zero_cfg = configparser.ConfigParser(interpolation=None)
    ttl_zero_cfg.read_dict({"services": {"spacy_model_idle_ttl": "0"}})
    sup_ttl_zero = ProcessSupervisor(ttl_zero_cfg, {}, enabled=False)
    try:
        assert "--model-ttl" not in sup_ttl_zero.services["spacy"].launch_cmd
    finally:
        sup_ttl_zero.job.close()

    ttl_pos_cfg = configparser.ConfigParser(interpolation=None)
    ttl_pos_cfg.read_dict({"services": {"spacy_model_idle_ttl": "300"}})
    sup_ttl_pos = ProcessSupervisor(ttl_pos_cfg, {}, enabled=False)
    try:
        spacy_cmd = sup_ttl_pos.services["spacy"].launch_cmd
        assert spacy_cmd[spacy_cmd.index("--model-ttl") + 1] == "300"
    finally:
        sup_ttl_pos.job.close()

    for bad_ttl in ("abc", "-1", "-0", "1.5"):
        bad_ttl_cfg = configparser.ConfigParser(interpolation=None)
        bad_ttl_cfg.read_dict({"services": {"spacy_model_idle_ttl": bad_ttl}})
        with pytest.raises(ValueError, match="spacy_model_idle_ttl"):
            ProcessSupervisor(bad_ttl_cfg, {}, enabled=False)

    assert controller._build_translation_sidecar_args(None) == []


def test_session_provenance_sqlite_errors_log_warnings_instead_of_silent_pass(
    tmp_path: Path, monkeypatch, caplog
):
    with _controller_world(tmp_path) as (_, server, adapter, _):
        raw_conn = sqlite3.connect(adapter.db.db_path)
        try:
            raw_conn.execute("DROP TABLE words;")
            raw_conn.execute("DROP TABLE sentences;")
            raw_conn.commit()
        finally:
            raw_conn.close()

        target_zid = "20261215183001"
        monkeypatch.setattr(
            controller,
            "core_lookup",
            lambda **kwargs: {
                "session_zid": target_zid,
                "tsv_path": None,
                "comments": [],
                "headers": list(HEADERS),
                "data_rows": [
                    [
                        "0", "Haus", "Haus", "Haus", "1", "Das Haus ist alt.", "house",
                        "house", "", "", "n.", "n", "", "", "0",
                    ]
                ],
                "sentence_translation": "house",
                "fingerprint": "fp-prov-test",
            },
        )

        with caplog.at_level(logging.WARNING, logger="kardenwort.desk.controller"):
            res = server.arbiter.create_session(
                text="Das Haus ist alt.",
                language="de",
                target_lang="ru",
                zid=target_zid,
                bypass_lang_check=True,
            )

        assert res["session_zid"] == target_zid
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(
            "word" in msg.lower() and target_zid in msg and "no such table: words" in msg
            for msg in warnings
        ), warnings
        assert any(
            "text" in msg.lower() and target_zid in msg and "no such table: sentences" in msg
            for msg in warnings
        ), warnings


# =============================================================================
# 8. External Secrets Store Integration & Redaction (Step 7.5 Task 1.2)
# =============================================================================

def test_external_secrets_store_resolution_and_controller_redaction(
    tmp_path: Path, monkeypatch, caplog
):
    """Step 7.5 Task 1.2: Python consumers and controller auth/redaction resolve keys from secrets.ini."""
    ext_server_key = "ext-srv-secret-847291"
    ext_llm_key = "ext-llm-secret-559102"
    ext_deepl_key = "ext-deepl-secret-331904"

    secrets_file = tmp_path / "external-secrets.ini"
    secrets_file.write_text(
        "[server]\n"
        f"api_key = {ext_server_key}\n"
        "[intellifiller]\n"
        f"api_key = {ext_llm_key}\n"
        "[deepl]\n"
        f"api_key = {ext_deepl_key}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("KARDENWORT_SECRETS_FILE", str(secrets_file))

    cfg_dir = tmp_path / "desk-cfg"
    cfg_dir.mkdir()
    mapping_path = cfg_dir / "anki-mapping.ini"
    mapping_path.write_text("", encoding="utf-8")
    empty_key_ini = cfg_dir / "config.ini"
    empty_key_ini.write_text(
        "[settings]\n"
        "anki_mapping_file = ./anki-mapping.ini\n"
        "[server]\n"
        "enabled = true\n"
        "host = 127.0.0.1\n"
        "port = 18335\n"
        "api_key =\n"
        "[storage]\n"
        "backend = sqlite\n"
        f"sqlite_db_path = {tmp_path / 'ext_sec.db'}\n",
        encoding="utf-8",
    )

    loaded_cfg, loaded_paths, loaded_gd, _ = desk.load_config(empty_key_ini)
    assert loaded_gd["server_api_key"] == ext_server_key
    assert desk.get_deepl_key(loaded_cfg, loaded_paths["base_dir"]) == ext_deepl_key
    assert enrichment.provider_options(loaded_cfg, base_dir=loaded_paths["base_dir"])["api_key"] == ext_llm_key
    stage_req = delivery._build_stage_request(loaded_cfg, SESSION_ZID, {"stage": "done"})
    assert stage_req.get_header("X-api-token") == ext_server_key

    # Legacy deepl_settings_file fallback still works when [deepl] api_key is absent
    no_deepl_secrets = tmp_path / "no-deepl-secrets.ini"
    no_deepl_secrets.write_text(f"[server]\napi_key = {ext_server_key}\n", encoding="utf-8")
    monkeypatch.setenv("KARDENWORT_SECRETS_FILE", str(no_deepl_secrets))
    legacy_dir = tmp_path / "legacy-deepl"
    legacy_dir.mkdir()
    (legacy_dir / "deepl_sec.ini").write_text("[DeepL]\nKey = bGVnYWN5LWRlZXBs\n", encoding="utf-8")
    (legacy_dir / "settings.ini").write_text(
        "[Security]\nSalt =\nSecretsPath = deepl_sec.ini\n", encoding="utf-8"
    )
    legacy_cfg = configparser.ConfigParser(interpolation=None)
    legacy_cfg.read_dict({"environment": {"deepl_settings_file": "settings.ini"}})
    assert desk.get_deepl_key(legacy_cfg, legacy_dir) == "bGVnYWN5LWRlZXBs"

    # Switch back to full secrets.ini and verify controller auth + redaction of ALL external secrets
    monkeypatch.setenv("KARDENWORT_SECRETS_FILE", str(secrets_file))
    with _controller_world(tmp_path / "ctrl-ext") as (server_url, server, _, _):
        server.config.set("server", "api_key", "")
        server.api_key, server.external_secrets = secrets_store.resolve_controller_secrets(
            server.config, {}, server.resolved_paths
        )
        assert server.api_key == ext_server_key
        assert ext_llm_key in server.external_secrets
        assert ext_deepl_key in server.external_secrets
        assert ext_llm_key in controller._reword_secrets(server.config)

        st_ok, _, pay_ok = _http_json(
            f"{server_url}/api/v1/queue/status",
            headers={"X-API-Token": ext_server_key},
        )
        assert st_ok == 200 and "active_progressive_sessions" in pay_ok["data"]

        def _boom_ext():
            raise RuntimeError(f"leaked {ext_server_key} {ext_llm_key} {ext_deepl_key}")

        monkeypatch.setattr(server.arbiter, "get_queue_status", _boom_ext)
        with caplog.at_level(logging.ERROR, logger="kardenwort.desk.controller"):
            st_err, _, pay_err = _http_json(
                f"{server_url}/api/v1/queue/status",
                headers={"X-API-Token": ext_server_key},
            )
        assert st_err == 500
        combined = json.dumps(pay_err) + "\n" + "\n".join(r.getMessage() for r in caplog.records)
        for secret_val in (ext_server_key, ext_llm_key, ext_deepl_key):
            assert secret_val not in combined


# =============================================================================
# 9. Query-Parameter Token Rejection (Step 7.5 Task 1.4 / Owner Decision 3A)
# =============================================================================

def test_query_parameter_token_admission_rejected_across_controller_routes(tmp_path: Path):
    """Step 7.5 Task 1.4 (Decision 3A): ?token= and ?api_token= are rejected (403 UNAUTHORIZED); header auth works."""
    with _controller_world(tmp_path) as (server_url, server, adapter, _):
        _seed_session(adapter, SESSION_ZID)
        secret = server.api_key
        query_token_routes = (
            f"/api/v1/queue/status?token={secret}",
            f"/api/v1/queue/status?api_token={secret}",
            "/api/v1/queue/status?token=",
            "/api/v1/queue/status?api_token=",
            "/api/v1/queue/status?token",
            "/api/v1/queue/status?TOKEN=",
            "/session/queue/status?token=",
            "/queue/status?api_token=",
            f"/api/v1/sessions/{SESSION_ZID}/worker_status?token={secret}",
            f"/api/v1/sessions/{SESSION_ZID}/worker_status?api_token={secret}",
            f"/api/v1/sessions/{SESSION_ZID}/worker_status?token=",
            f"/api/v1/sessions/{SESSION_ZID}/worker_status?api_token=",
            f"/api/v1/admin/projects?token={secret}",
            f"/api/v1/admin/projects?api_token={secret}",
            f"/api/v1/admin/sessions?token={secret}",
            f"/api/v1/sessions/{SESSION_ZID}/tsv?token={secret}",
        )
        for route in query_token_routes:
            st, _, raw = _http_raw(f"{server_url}{route}")
            assert st == 403, (route, st, raw[:200])
            payload = json.loads(raw)
            assert payload.get("error_code") == "UNAUTHORIZED"
            assert secret not in raw
            assert "active_progressive_sessions" not in raw

        # Bare /api/v1/queue/status remains public with active_progressive_sessions redacted
        st_bare, _, pay_bare = _http_json(f"{server_url}/api/v1/queue/status")
        assert st_bare == 200 and "active_progressive_sessions" not in pay_bare["data"]

        # Header authentication succeeds on all status and admin routes
        hdrs = {"X-API-Token": secret}
        st_q, _, pay_q = _http_json(f"{server_url}/api/v1/queue/status", headers=hdrs)
        assert st_q == 200 and "active_progressive_sessions" in pay_q["data"]

        st_w, _, pay_w = _http_json(f"{server_url}/api/v1/sessions/{SESSION_ZID}/worker_status", headers=hdrs)
        assert st_w == 200 and pay_w["status"] == "success"

        st_p, _, pay_p = _http_json(f"{server_url}/api/v1/admin/projects", headers=hdrs)
        assert st_p == 200 and pay_p["data"]["ok"] is True


def test_health_and_structured_error_redact_secrets_and_local_paths(tmp_path: Path, monkeypatch):
    """Step 7.6 Task 2.1: /health and StructuredError responses redact secrets and local paths."""
    with _controller_world(tmp_path) as (server_url, server, _, _):
        secret = server.api_key
        ext_secret = "EXT_LLM_REDACT_PROBE_9911"
        server.external_secrets = (ext_secret,)
        win_path = r"C:\Users\Alice\secrets.ini"
        posix_path = "/home/alice/.kardenwort/secrets.ini"
        leaked_text = f"db failed {secret} {ext_secret} at {win_path} and {posix_path}"

        # 1a. Pure contract: _redact_health_db_status redacts returned {"ok": False, "error": ...}
        redacted_status = controller._redact_health_db_status({"ok": False, "error": leaked_text}, server)
        err_h2 = redacted_status["error"]
        for sensitive in (secret, ext_secret, win_path, posix_path):
            assert sensitive not in err_h2
        assert "[redacted]" in err_h2.lower() and "[PATH]" in err_h2

        # 1b. Real corrupted SQLite file on /health reports ok=False with zero leaked secrets/paths
        bad_db_path = tmp_path / "corrupt_health.db"
        bad_db_path.write_bytes(b"not-a-valid-sqlite-database-header")
        orig_db_path = server.resolved_paths["sqlite_db_path"]
        server.resolved_paths["sqlite_db_path"] = bad_db_path
        server.config.set("storage", "sqlite_db_path", str(bad_db_path))
        try:
            st_real, _, pay_real = _http_json(f"{server_url}/api/v1/health")
        finally:
            server.resolved_paths["sqlite_db_path"] = orig_db_path
            server.config.set("storage", "sqlite_db_path", str(orig_db_path))
        assert st_real == 200 and pay_real["data"]["database"]["ok"] is False
        real_err = pay_real["data"]["database"].get("error", "")
        assert real_err and str(bad_db_path) not in real_err

        # 1c. /health exception branch redacts secrets and local paths over HTTP (zero DB mocks)
        def _raise_health_err(_cfg):
            raise RuntimeError(leaked_text)

        monkeypatch.setattr(controller, "operation_configuration", _raise_health_err)
        st_h1, _, pay_h1 = _http_json(f"{server_url}/health")
        assert st_h1 == 200
        err_h1 = pay_h1["data"]["database"]["error"]
        for sensitive in (secret, ext_secret, win_path, posix_path):
            assert sensitive not in err_h1
        assert "[redacted]" in err_h1.lower() and "[PATH]" in err_h1

        # 2. StructuredError message and details are redacted before JSON serialization
        def _raise_structured():
            raise desk.StructuredError(
                desk.ErrorCode.CONFIGURATION_ERROR,
                f"bad config {secret} at {win_path}",
                details={"cause": f"external {ext_secret} in {posix_path}", "nested": [win_path]},
            )

        monkeypatch.setattr(server.arbiter, "get_queue_status", _raise_structured)
        st_se, _, pay_se = _http_json(
            f"{server_url}/api/v1/queue/status",
            headers={"X-API-Token": secret},
        )
        assert st_se == 500 and pay_se["error_code"] == "CONFIGURATION_ERROR"
        dumped = json.dumps(pay_se)
        for sensitive in (secret, ext_secret, win_path, posix_path):
            assert sensitive not in dumped
        assert "[redacted]" in pay_se["message"].lower() and "[PATH]" in pay_se["message"]
        assert "[redacted]" in pay_se["details"]["cause"].lower() and "[PATH]" in pay_se["details"]["cause"]
        assert pay_se["details"]["nested"] == ["[PATH]"]


def test_session_status_propagates_storage_faults_as_500_instead_of_404(tmp_path: Path, monkeypatch):
    """Step 7.5 Task 2.3: /session/status returns 500 CONFIGURATION_ERROR on storage faults, 404 only on NOT_FOUND."""
    with _controller_world(tmp_path) as (server_url, server, _, _):
        hdrs = {"X-API-Token": server.api_key}
        missing_zid = "20261216999999"

        # Genuinely absent session remains 404 NOT_FOUND
        st_missing, _, pay_missing = _http_json(
            f"{server_url}/session/status?zid={missing_zid}",
            headers=hdrs,
        )
        assert st_missing == 404 and pay_missing["error_code"] == "NOT_FOUND"

        class _BrokenAdapter:
            backend_name = "tsv"

            def __init__(self, err: Exception):
                self._err = err

            def restore_session(self, zid, results_dir=None, **kwargs):
                raise self._err

        for fault in (
            desk.StructuredError(desk.ErrorCode.CONFIGURATION_ERROR, "broken storage config"),
            OSError("disk I/O unavailable"),
        ):
            monkeypatch.setattr(
                controller,
                "get_storage_adapter",
                lambda *args, _fault=fault, **kwargs: _BrokenAdapter(_fault),
            )
            st_err, _, pay_err = _http_json(
                f"{server_url}/session/status?zid={missing_zid}",
                headers=hdrs,
            )
            assert st_err == 500, (fault, st_err, pay_err)
            assert pay_err["error_code"] == "CONFIGURATION_ERROR"


def test_verify_language_spawn_tabs_and_http_save_leitner_box_persistence(tmp_path: Path, monkeypatch):
    """Step 7.5 Task 5.3: /verify-language, /api/v1/spawn-tabs origin guard, and HTTP /session/save LeitnerBox."""
    with _controller_world(tmp_path) as (server_url, server, adapter, _):
        hdrs = {"X-API-Token": server.api_key}

        # 1. Real /verify-language with seeded _DRAFT_SESSIONS mismatch renders mismatch HTML
        draft_zid = "20261216531111"
        with controller._DRAFT_SESSIONS_LOCK:
            controller._DRAFT_SESSIONS[draft_zid] = {
                "text": "The quick brown fox.",
                "language": "de",
                "mismatch_info": {
                    "session_zid": draft_zid,
                    "is_mismatch": True,
                    "detected_language": "en",
                    "configured_language": "de",
                    "text_preview": "The quick brown fox.",
                },
            }
        try:
            st_vl, _, html_vl = _http_raw(
                f"{server_url}/verify-language?session_zid={draft_zid}",
                headers=BROWSER_NAV_HEADERS,
            )
            assert st_vl == 200
            assert "submitChoice" in html_vl and draft_zid in html_vl and "en" in html_vl
        finally:
            with controller._DRAFT_SESSIONS_LOCK:
                controller._DRAFT_SESSIONS.pop(draft_zid, None)

        # 2. /api/v1/spawn-tabs sanitizes same-origin URLs and rejects off-origin URLs
        opened_urls: list[str] = []
        monkeypatch.setattr(controller.webbrowser, "open_new_tab", lambda u: opened_urls.append(u) or True)

        st_ok, _, pay_ok = _http_json(
            f"{server_url}/api/v1/spawn-tabs",
            method="POST",
            headers=hdrs,
            body={"children": [{"zid": SESSION_ZID, "seq_num": "2"}]},
        )
        assert st_ok == 200 and pay_ok["data"]["spawned"] == 1
        assert len(opened_urls) == 1 and SESSION_ZID in opened_urls[0]

        st_bad, _, pay_bad = _http_json(
            f"{server_url}/api/v1/spawn-tabs",
            method="POST",
            headers=hdrs,
            body={"urls": ["https://evil.example/phish"]},
        )
        assert st_bad == 400 and pay_bad["error_code"] == "INVALID_PAYLOAD"

        # 3. HTTP POST /session/save updating LeitnerBox persists cast integer into SQLite
        adapter.save_session(
            session_zid=SESSION_ZID,
            slug="leitner-http",
            source_language="de",
            target_language="ru",
            text_mode="single",
            source_raw_text="Das Haus.",
            sentences=[{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Дом."}],
            words=[
                {
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Haus",
                    "lemma": "Haus",
                    "word_destination": "дом",
                    "selected": 0,
                }
            ],
        )
        st_lb, _, pay_lb = _http_json(
            f"{server_url}/session/save",
            method="POST",
            headers=hdrs,
            body={
                "session_zid": SESSION_ZID,
                "deltas": [
                    {
                        "row_id": 0,
                        "sentence_idx": 1,
                        "token_order": 0,
                        "column": "LeitnerBox",
                        "value": "4",
                    }
                ],
                "language": "de",
            },
        )
        assert st_lb == 500 and pay_lb["error_code"] == "DESK_FAILED"
        assert "not inline-editable" in pay_lb["message"]

        st_wd, _, pay_wd = _http_json(
            f"{server_url}/session/save",
            method="POST",
            headers=hdrs,
            body={
                "session_zid": SESSION_ZID,
                "deltas": [
                    {
                        "row_id": 0,
                        "sentence_idx": 1,
                        "token_order": 0,
                        "column": "WordDestination",
                        "value": "домик",
                    }
                ],
                "language": "de",
            },
        )
        assert st_wd == 200, pay_wd
        assert adapter.update_word(SESSION_ZID, 1, 0, "LeitnerBox", "4") is True
        with adapter.db.get_connection(read_only=True) as conn:
            row = conn.execute(
                "SELECT word_destination, leitner_box FROM words "
                "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0;",
                (SESSION_ZID,),
            ).fetchone()
            assert row is not None and row["word_destination"] == "домик" and row["leitner_box"] == 4


def test_tsv_passive_get_session_render_non_english_uses_restored_tsv_and_language(tmp_path: Path):
    """Non-English TSV passive GET /session/render without &language= must render 200 read-only."""
    with _controller_world(tmp_path) as (server_url, server, _, _):
        tsv_zid = "20261216180501"
        tsv_dir = tmp_path / "tsv_ws" / "results"
        tsv_dir.mkdir(parents=True, exist_ok=True)
        tsv_file = tsv_dir / f"{tsv_zid}-tsv-readonly.de.tsv"
        tsv_headers = [
            "TokenOrder",
            "Quotation",
            "WordSource",
            "SentenceSourceIndex",
            "SentenceSource",
            "SentenceDestination",
            "WordDestination",
            "DeskSelected",
        ]
        tsv_file.write_text(
            "\t".join(tsv_headers)
            + "\n"
            + "\t".join(["0", "Haus", "Haus", "1", "Das Haus.", "Дом.", "дом", "1"])
            + "\n",
            encoding="utf-8",
        )
        before_sha = hashlib.sha256(tsv_file.read_bytes()).hexdigest()

        server.config.set("storage", "backend", "tsv")
        server.config.set("rendering", "display_mode", "monolithic")
        server.config.set("sentences_mode", "enabled", "false")
        server.config.set("wordfill", "enabled", "false")
        server.resolved_paths["storage_backend"] = "tsv"
        server.resolved_paths["kardenwort_workspace"] = str(tmp_path / "tsv_ws")
        server.resolved_paths["results_dir"] = str(tsv_dir)
        server.resolved_paths["generated_results_dir"] = str(tsv_dir)

        restored = desk.TsvStorageAdapter(
            config=server.config,
            resolved_paths=server.resolved_paths,
        ).restore_session(tsv_zid)
        assert restored["source_language"] == "de"
        assert Path(restored["tsv_path"]) == tsv_file

        status, _, body = _http_raw(
            f"{server_url}/session/render?session_zid={tsv_zid}",
            headers=dict(BROWSER_NAV_HEADERS),
        )
        assert status == 200, f"Expected 200 for non-English TSV passive render, got {status}: {body[:200]}"
        assert "Haus" in body
        assert hashlib.sha256(tsv_file.read_bytes()).hexdigest() == before_sha
        assert list(tsv_dir.glob("*.update.js")) == []


def test_tsv_restore_3_and_5_char_languages_txt_io_propagation_and_api_render_parity(tmp_path: Path):
    """Step 7.7 Task 1.2: 3/5-char TSV suffix restore, .txt IO propagation, and /api/v1/render parity."""
    with _controller_world(tmp_path) as (server_url, server, _, _):
        tsv_dir = tmp_path / "tsv_ws" / "results"
        tsv_dir.mkdir(parents=True, exist_ok=True)
        tsv_headers = [
            "TokenOrder",
            "Quotation",
            "WordSource",
            "SentenceSourceIndex",
            "SentenceSource",
            "SentenceDestination",
            "WordDestination",
            "DeskSelected",
        ]

        und_zid = "20261216120000"
        und_tsv = tsv_dir / f"{und_zid}-hello.und.tsv"
        und_tsv.write_text(
            "\t".join(tsv_headers)
            + "\n"
            + "\t".join(["0", "HelloToken", "HelloToken", "1", "HelloToken world.", "Privet.", "privet", "1"])
            + "\n",
            encoding="utf-8",
        )

        reg_zid = "20261216120001"
        reg_tsv = tsv_dir / f"{reg_zid}-bonjour.zh-CN.tsv"
        reg_tsv.write_text(
            "\t".join(tsv_headers)
            + "\n"
            + "\t".join(["0", "Nihao", "Nihao", "1", "Nihao.", "Privet.", "privet", "1"])
            + "\n",
            encoding="utf-8",
        )

        bad_txt_zid = "20261216120002"
        bad_txt_tsv = tsv_dir / f"{bad_txt_zid}-badtxt.und.tsv"
        bad_txt_tsv.write_text(
            "\t".join(tsv_headers)
            + "\n"
            + "\t".join(["0", "Tok", "Tok", "1", "Tok.", "Tok.", "tok", "0"])
            + "\n",
            encoding="utf-8",
        )
        (tsv_dir / f"{bad_txt_zid}-badtxt.und.txt").write_bytes(b"\xff\xfe\x00\x80")

        server.config.set("storage", "backend", "tsv")
        server.config.set("rendering", "display_mode", "monolithic")
        server.config.set("sentences_mode", "enabled", "false")
        server.config.set("wordfill", "enabled", "false")
        server.resolved_paths["storage_backend"] = "tsv"
        server.resolved_paths["kardenwort_workspace"] = str(tmp_path / "tsv_ws")
        server.resolved_paths["results_dir"] = str(tsv_dir)
        server.resolved_paths["generated_results_dir"] = str(tsv_dir)

        tsv_adapter = desk.TsvStorageAdapter(config=server.config, resolved_paths=server.resolved_paths)
        restored_und = tsv_adapter.restore_session(und_zid)
        assert restored_und["slug"] == "hello"
        assert restored_und["source_language"] == "und"
        assert Path(restored_und["tsv_path"]) == und_tsv

        restored_reg = tsv_adapter.restore_session(reg_zid)
        assert restored_reg["slug"] == "bonjour"
        assert restored_reg["source_language"] == "zh-cn"
        assert Path(restored_reg["tsv_path"]) == reg_tsv

        with pytest.raises(desk.StructuredError) as bad_txt_exc:
            tsv_adapter.restore_session(bad_txt_zid)
        assert bad_txt_exc.value.error_code == desk.ErrorCode.INVALID_STATE
        assert "byte offset" in str(bad_txt_exc.value)

        hdrs = {"X-API-Token": server.api_key}
        st_api, _, pay_api = _http_json(
            f"{server_url}/api/v1/render",
            method="POST",
            headers=hdrs,
            body={"session_zid": und_zid},
        )
        assert st_api == 200, pay_api
        html_out = pay_api.get("data", {}).get("html", "") if isinstance(pay_api, dict) else ""
        assert "HelloToken" in html_out


def test_session_status_warm_cache_and_tsv_io_faults_return_500(tmp_path: Path):
    """Step 7.7 Task 1.2: Warm-cache SQLite faults and TSV/TXT IO faults return HTTP 500 instead of 200/404."""
    with _controller_world(tmp_path) as (server_url, server, _, _):
        hdrs = {"X-API-Token": server.api_key}

        # 1. Warm-cache branch with corrupt SQLite DB file returns 500 CONFIGURATION_ERROR (zero DB mocks)
        warm_zid = "20261216120100"
        corrupt_db = tmp_path / "corrupt_warm.db"
        corrupt_db.write_bytes(b"not a valid sqlite database payload")
        corrupt_cfg = configparser.ConfigParser(interpolation=None)
        corrupt_cfg.read_dict({"storage": {"backend": "sqlite", "sqlite_db_path": str(corrupt_db)}})
        corrupt_paths = dict(server.resolved_paths, sqlite_db_path=str(corrupt_db), storage_backend="sqlite")
        server.arbiter.storage_adapter = desk.SqliteStorageAdapter(
            config=corrupt_cfg,
            resolved_paths=corrupt_paths,
            db_path=corrupt_db,
            read_only=True,
        )
        with server.arbiter._lock:
            server.arbiter.sessions[warm_zid] = {
                "headers": ["TokenOrder", "Quotation", "WordSource"],
                "data_rows": [["0", "Haus", "Haus"]],
                "language": "de",
                "text_mode": "single",
                "text": "Das Haus.",
            }
        try:
            st_warm, _, pay_warm = _http_json(
                f"{server_url}/session/status?zid={warm_zid}",
                headers=hdrs,
            )
            assert st_warm == 500, pay_warm
            assert pay_warm["error_code"] == "CONFIGURATION_ERROR"
        finally:
            with server.arbiter._lock:
                server.arbiter.sessions.pop(warm_zid, None)

        # 2. TSV branch with corrupt .tsv and corrupt .txt returns 500, while absent ZID remains 404
        tsv_dir = tmp_path / "status_tsv" / "results"
        tsv_dir.mkdir(parents=True, exist_ok=True)
        bad_tsv_zid = "20261216120101"
        (tsv_dir / f"{bad_tsv_zid}-broken.de.tsv").write_bytes(b"\xff\xfe\x00\x80")

        bad_txt_zid = "20261216120102"
        (tsv_dir / f"{bad_txt_zid}-ok.de.tsv").write_text(
            "TokenOrder\tQuotation\tWordSource\n0\tHaus\tHaus\n",
            encoding="utf-8",
        )
        (tsv_dir / f"{bad_txt_zid}-ok.de.txt").write_bytes(b"\xff\xfe\x00\x80")

        server.config.set("storage", "backend", "tsv")
        server.resolved_paths["storage_backend"] = "tsv"
        server.resolved_paths["results_dir"] = str(tsv_dir)
        server.resolved_paths["generated_results_dir"] = str(tsv_dir)

        st_bad_tsv, _, pay_bad_tsv = _http_json(
            f"{server_url}/session/status?zid={bad_tsv_zid}",
            headers=hdrs,
        )
        assert st_bad_tsv == 500, pay_bad_tsv
        assert pay_bad_tsv["error_code"] == "INVALID_STATE"

        st_bad_txt, _, pay_bad_txt = _http_json(
            f"{server_url}/session/status?zid={bad_txt_zid}",
            headers=hdrs,
        )
        assert st_bad_txt == 500, pay_bad_txt
        assert pay_bad_txt["error_code"] == "INVALID_STATE"

        st_missing, _, pay_missing = _http_json(
            f"{server_url}/session/status?zid=20261216999888",
            headers=hdrs,
        )
        assert st_missing == 404, pay_missing
        assert pay_missing["error_code"] == "NOT_FOUND"


def test_readonly_session_render_offline_fallback_skips_network_probe_and_sqlite_writes(
    tmp_path: Path, monkeypatch
):
    """Step 7.13 Task 1.3: GET /session/render (read_only=True) skips offline probes and SQLite writes."""
    with _controller_world(tmp_path) as (server_url, server, adapter, _):
        _seed_session(adapter, SESSION_ZID)
        server.config.set("pipeline", "failover_strategy", "offline_fallback")
        server.config.set("pipeline", "text_provider_chain", "google")
        server.config.set("pipeline", "lemma_provider_chain", "google")
        server.config.set("pipeline", "fast_connectivity_check_ips", "8.8.8.8")
        server.config.set("triggers", "run_text_translation", "manual")
        server.config.set("triggers", "run_lemma_base_translation", "manual")

        probe_calls: list[Any] = []
        monkeypatch.setattr(
            desk,
            "is_network_online_multi",
            lambda *args, **kwargs: probe_calls.append((args, kwargs)) or False,
        )

        st, _, raw = _http_raw(
            f"{server_url}/session/render?zid={SESSION_ZID}",
            headers={"X-API-Token": server.api_key},
        )
        assert st == 200, raw[:300]
        assert probe_calls == []
        assert desk.is_provider_cooled_down(
            "google", config=server.config, resolved_paths=server.resolved_paths
        ) is False


def test_public_health_strips_database_path_and_flags_corrupt_table_counts(tmp_path: Path):
    """Step 7.13 Task 2.1: /health strips database_path and flags ok=False on table B-tree corruption."""
    from kardenwort_db import KardenwortDB

    with _controller_world(tmp_path) as (server_url, server, adapter, _):
        _seed_session(adapter, SESSION_ZID)
        live_db_path = Path(server.resolved_paths["sqlite_db_path"])

        # 1. Internal Python KardenwortDB.get_status() preserves database_path for CLI/legacy diagnostics
        internal_status = adapter.db.get_status()
        assert internal_status["ok"] is True
        assert internal_status["database_path"] == str(live_db_path)

        # 2. Public /health and /api/v1/health never expose database_path or raw filesystem paths
        for endpoint in ("/health", "/api/v1/health"):
            st, _, payload = _http_json(f"{server_url}{endpoint}")
            assert st == 200, payload
            db_obj = payload["data"]["database"]
            assert db_obj["ok"] is True
            assert "database_path" not in db_obj
            raw_json = json.dumps(payload)
            assert str(live_db_path) not in raw_json
            assert str(tmp_path) not in raw_json

        # 3. Real SQLite per-table B-tree corruption marks ok=False + error while keeping database_path redacted
        corrupt_table_db = tmp_path / "corrupt_table_btree.db"
        cdb = KardenwortDB(db_path=corrupt_table_db)
        cdb.run_migrations()
        with cdb.get_connection() as conn:
            conn.execute("CREATE TABLE corrupt_probe (id INTEGER PRIMARY KEY, body TEXT);")
            conn.execute("INSERT INTO corrupt_probe(body) VALUES ('payload');")
            page_size = conn.execute("PRAGMA page_size;").fetchone()[0]
            rootpage = conn.execute(
                "SELECT rootpage FROM sqlite_master WHERE type='table' AND name='corrupt_probe';"
            ).fetchone()[0]
            conn.execute("PRAGMA journal_mode=DELETE;")
        assert rootpage >= 2
        raw_bytes = bytearray(corrupt_table_db.read_bytes())
        start = (rootpage - 1) * page_size
        raw_bytes[start : start + page_size] = b"\xff" * page_size
        corrupt_table_db.write_bytes(bytes(raw_bytes))

        # Direct Python status keeps database_path and reports ok=False + table count -1 + error
        direct_corrupt = KardenwortDB(db_path=corrupt_table_db, read_only=True).get_status()
        assert direct_corrupt["database_path"] == str(corrupt_table_db)
        assert direct_corrupt["ok"] is False
        assert direct_corrupt["tables"]["corrupt_probe"] == -1
        assert direct_corrupt.get("error")

        # HTTP /health and /api/v1/health reflect ok=False + redacted error with zero database_path leak
        server.config.set("storage", "sqlite_db_path", str(corrupt_table_db))
        server.resolved_paths["sqlite_db_path"] = str(corrupt_table_db)
        for endpoint in ("/health", "/api/v1/health"):
            st_c, _, pay_c = _http_json(f"{server_url}{endpoint}")
            assert st_c == 200, pay_c
            db_c = pay_c["data"]["database"]
            assert db_c["ok"] is False
            assert db_c["tables"]["corrupt_probe"] == -1
            assert db_c.get("error")
            assert "database_path" not in db_c
            assert str(corrupt_table_db) not in json.dumps(pay_c)


def test_controller_auth_bytesafe_nonascii_nonstr_tokens_and_universal_query_rejection(tmp_path: Path):
    """Step 7.13 Task 2.2: Non-ASCII/non-string tokens return 403 UNAUTHORIZED and ?token= fails on all routes."""
    import inspect

    sig = inspect.signature(ControllerRequestHandler._authenticate_token)
    assert sig.parameters["require_configured"].default is True

    with _controller_world(tmp_path) as (server_url, server, adapter, _):
        _seed_session(adapter, SESSION_ZID)
        port = int(server.server_port)

        # 1. Universal query-parameter token rejection across public & config routes (even with valid header)
        hdrs = {"X-API-Token": server.api_key}
        for route in (
            "/health?token=abc",
            "/health?api_token=abc",
            "/health?token=",
            "/api/v1/health?token=abc",
            "/api/v1/config?token=",
            "/api/v1/config?api_token=abc",
            "/api/v1/config?TOKEN=abc",
        ):
            st_q, _, raw_q = _http_raw(f"{server_url}{route}", headers=hdrs)
            assert st_q == 403, (route, st_q, raw_q[:200])
            assert json.loads(raw_q).get("error_code") == "UNAUTHORIZED"

        # 2. Non-ASCII token in X-API-Token and Authorization: Bearer headers returns 403 UNAUTHORIZED (never 500)
        for hdr_line in (
            b"X-API-Token: \xd1\x82\xd0\xbe\xd0\xba\xd0\xb5\xd0\xbd",
            b"Authorization: Bearer \xc3\xa9\xc3\xa0\xc3\xbc",
        ):
            raw_req = (
                f"GET /api/v1/admin/projects HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Connection: close\r\n"
            ).encode("ascii") + hdr_line + b"\r\n\r\n"
            with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
                sock.sendall(raw_req)
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
            resp_text = b"".join(chunks).decode("utf-8", errors="replace")
            status_line, _, resp_body = resp_text.partition("\r\n\r\n")
            assert "403" in status_line.splitlines()[0], (hdr_line, status_line, resp_body)
            assert json.loads(resp_body).get("error_code") == "UNAUTHORIZED"

        # 3. Non-ASCII and non-string JSON body tokens return 403 UNAUTHORIZED on both _authenticate_token & admission
        orig_key = server.api_key
        try:
            # Verify non-string JSON token is NOT coerced via str() even if server.api_key == "12345" or "True"
            for configured_key, bad_token in (
                (orig_key, "токен"),
                ("12345", 12345),
                ("True", True),
                (orig_key, False),
                (orig_key, ["a"]),
                (orig_key, {"k": "v"}),
            ):
                server.api_key = configured_key
                for ep, body_base in (
                    ("/session/save", {"session_zid": SESSION_ZID, "changes": []}),
                    ("/api/v1/render", {"session_zid": SESSION_ZID}),
                ):
                    body = dict(body_base, token=bad_token)
                    st_b, _, pay_b = _http_json(f"{server_url}{ep}", method="POST", body=body)
                    assert st_b == 403, (ep, bad_token, st_b, pay_b)
                    assert pay_b.get("error_code") == "UNAUTHORIZED"
        finally:
            server.api_key = orig_key


def test_sibling_routes_propagate_storage_faults_500_and_warm_tsv_unresolved_work(tmp_path: Path):
    """Step 7.13 Task 2.3: Render/lookup/tsv return 500 on storage faults and warm-TSV status tolerates NOT_FOUND."""
    import kardenwort_controller as ctrl

    with _controller_world(tmp_path) as (server_url, server, _, _):
        hdrs = {"X-API-Token": server.api_key}

        # 1. Corrupt TSV/TXT UTF-8 files return HTTP 500 INVALID_STATE across render, lookup, and tsv routes
        tsv_dir = tmp_path / "sibling_tsv" / "results"
        tsv_dir.mkdir(parents=True, exist_ok=True)
        bad_tsv_zid = "20261218202301"
        (tsv_dir / f"{bad_tsv_zid}-corrupt.de.tsv").write_bytes(b"\xff\xfe\x00\x80")
        bad_txt_zid = "20261218202302"
        (tsv_dir / f"{bad_txt_zid}-corrupt.de.tsv").write_text(
            "TokenOrder\tQuotation\tWordSource\n0\tHaus\tHaus\n", encoding="utf-8"
        )
        (tsv_dir / f"{bad_txt_zid}-corrupt.de.txt").write_bytes(b"\xff\xfe\x00\x80")

        server.config.set("storage", "backend", "tsv")
        server.resolved_paths["storage_backend"] = "tsv"
        server.resolved_paths["results_dir"] = str(tsv_dir)
        server.resolved_paths["generated_results_dir"] = str(tsv_dir)

        # Even if a draft session exists for bad_tsv_zid, corrupt storage MUST NOT fall back to draft/404
        with ctrl._DRAFT_SESSIONS_LOCK:
            ctrl._DRAFT_SESSIONS[bad_tsv_zid] = {
                "text": "Draft fallback must not mask corrupt storage.",
                "language": "de",
                "text_mode": "single",
            }
        try:
            for zid in (bad_tsv_zid, bad_txt_zid):
                for route in (
                    f"/session/render?zid={zid}",
                    f"/api/v1/lookup?session_zid={zid}",
                    f"/api/v1/sessions/{zid}/tsv",
                ):
                    st, _, pay = _http_json(f"{server_url}{route}", headers=hdrs)
                    assert st == 500, (route, st, pay)
                    assert pay.get("error_code") == "INVALID_STATE"
        finally:
            with ctrl._DRAFT_SESSIONS_LOCK:
                ctrl._DRAFT_SESSIONS.pop(bad_tsv_zid, None)

        # Genuine missing TSV session still returns 404 NOT_FOUND across all three routes
        missing_zid = "20261218999999"
        for route in (
            f"/session/render?zid={missing_zid}",
            f"/api/v1/lookup?session_zid={missing_zid}",
            f"/api/v1/sessions/{missing_zid}/tsv",
        ):
            st_m, _, pay_m = _http_json(f"{server_url}{route}", headers=hdrs)
            assert st_m == 404, (route, st_m, pay_m)
            assert pay_m.get("error_code") == "NOT_FOUND"

        # Warm memory-only TSV session (no .tsv file on disk yet) returns 200 on /session/status
        warm_tsv_zid = "20261218202303"
        server.arbiter.storage_adapter = desk.TsvStorageAdapter(
            config=server.config, resolved_paths=server.resolved_paths
        )
        with server.arbiter._lock:
            server.arbiter.sessions[warm_tsv_zid] = {
                "headers": ["TokenOrder", "Quotation", "WordSource"],
                "data_rows": [["0", "Haus", "Haus"]],
                "language": "de",
                "text_mode": "single",
                "text": "Das Haus.",
            }
        try:
            st_warm, _, pay_warm = _http_json(
                f"{server_url}/session/status?zid={warm_tsv_zid}", headers=hdrs
            )
            assert st_warm == 200, pay_warm
            assert pay_warm["data"]["unresolved_work"] == {
                "text": {"state": "unknown", "sentence_indices": []},
                "lemmas": [],
            }
        finally:
            with server.arbiter._lock:
                server.arbiter.sessions.pop(warm_tsv_zid, None)
            server.arbiter.storage_adapter = None

        # 2. Corrupt SQLite table B-trees (keeping preferences intact so routes execute strictly)
        #    propagate 500 CONFIGURATION_ERROR across project & session routes
        from kardenwort_db import KardenwortDB

        corrupt_db = tmp_path / "sibling_corrupt.db"
        cdb = KardenwortDB(db_path=corrupt_db)
        cdb.run_migrations()
        pid = cdb.create_project("P1")
        with cdb.get_connection() as conn:
            conn.execute(
                "INSERT INTO sessions(zid, slug, source_language, target_language, text_mode, source_raw_text) "
                "VALUES (?, 's1', 'de', 'ru', 'single', 'Das Haus.');",
                (SESSION_ZID,),
            )
            page_size = conn.execute("PRAGMA page_size;").fetchone()[0]
            pages = [
                row[0]
                for row in conn.execute(
                    "SELECT rootpage FROM sqlite_master WHERE type='table' AND name IN ('projects', 'sessions');"
                ).fetchall()
            ]
            conn.execute("PRAGMA journal_mode=DELETE;")
        raw_db = bytearray(corrupt_db.read_bytes())
        for rootpage in pages:
            assert rootpage >= 2
            start = (rootpage - 1) * page_size
            raw_db[start : start + page_size] = b"\xff" * page_size
        corrupt_db.write_bytes(bytes(raw_db))

        server.config.set("storage", "backend", "sqlite")
        server.config.set("storage", "sqlite_db_path", str(corrupt_db))
        server.resolved_paths["storage_backend"] = "sqlite"
        server.resolved_paths["sqlite_db_path"] = str(corrupt_db)

        for route in (
            f"/session/render?project_id={pid}",
            f"/api/v1/lookup?project_id={pid}",
            f"/session/render?zid={SESSION_ZID}",
            f"/api/v1/lookup?session_zid={SESSION_ZID}",
            f"/api/v1/sessions/{SESSION_ZID}/tsv",
        ):
            st_db, _, pay_db = _http_json(f"{server_url}{route}", headers=hdrs)
            assert st_db == 500, (route, st_db, pay_db)
            assert pay_db.get("error_code") == "CONFIGURATION_ERROR"


def test_import_tsv_auth_bounded_content_only_no_path_probe_and_preference_capture(tmp_path: Path):
    """Step 7.14 Task 3.3: Both import aliases enforce auth, content-only bounds, strict UTF-8, and preferences."""
    from kardenwort_controller import MAX_IMPORT_TSV_BYTES
    from kardenwort_db import KardenwortDB
    from kardenwort_sqlite_preferences import PreferencesAdapter

    with _controller_world(tmp_path, token="import-sec-token") as (server_url, server, adapter, _twins):
        paths = server.resolved_paths
        db = KardenwortDB(db_path=paths["sqlite_db_path"])
        hdrs = {"X-API-Token": "import-sec-token"}
        sentinel_file = tmp_path / "secret-disk-sentinel.tsv"
        sentinel_file.write_text(
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\n"
            "0\t1\tTop secret text.\tSecret\tSecret\n",
            encoding="utf-8",
        )
        valid_tsv = (
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\n"
            "0\t1\tBonjour monde.\tBonjour\tBonjour\n"
        )

        # Commit default_language='fr' independently so request-owned preference capture is verified
        independent_prefs = PreferencesAdapter(db)
        independent_prefs.initialize(server.config)
        independent_prefs.set("default_language", "fr")

        for idx, route in enumerate(("/api/v1/sessions/import-tsv", "/api/v1/admin/sessions/import-tsv"), start=1):
            # 1. Unauthenticated request fails closed (403) without touching DB or preferences
            st_unauth, _, _ = _http_json(
                f"{server_url}{route}",
                method="POST",
                body={"tsv_content": valid_tsv, "session_zid": f"2026121922100{idx}"},
                headers={"X-API-Token": "wrong-token"},
            )
            assert st_unauth == 403
            assert db.get_session_bundle(f"2026121922100{idx}") is None

            # 2. Local filesystem path passed in JSON or raw body is NEVER probed/imported (400 INVALID_PAYLOAD)
            st_path_j, _, pay_path_j = _http_json(
                f"{server_url}{route}",
                method="POST",
                body={"tsv_content": str(sentinel_file), "session_zid": f"2026121922101{idx}"},
                headers=hdrs,
            )
            assert st_path_j == 400 and pay_path_j.get("error_code") == "INVALID_PAYLOAD"
            assert db.get_session_bundle(f"2026121922101{idx}") is None

            # 3. Oversized raw Content-Length rejected before body consumption (400 INVALID_PAYLOAD)
            oversized_req = urllib.request.Request(
                f"{server_url}{route}?session_zid=2026121922102{idx}",
                data=b"x",
                headers={
                    "X-API-Token": "import-sec-token",
                    "Content-Type": "text/tab-separated-values",
                    "Content-Length": str(MAX_IMPORT_TSV_BYTES + 1),
                },
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as over_exc:
                urllib.request.urlopen(oversized_req, timeout=10)
            assert over_exc.value.code == 400

            # 4. Malformed UTF-8 bytes rejected strictly with 400 INVALID_PAYLOAD
            bad_utf8_req = urllib.request.Request(
                f"{server_url}{route}?session_zid=2026121922103{idx}",
                data=b"WordSource\tSentenceSource\n\xff\xfe\tSatz.\n",
                headers={
                    "X-API-Token": "import-sec-token",
                    "Content-Type": "text/tab-separated-values",
                },
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as utf_exc:
                urllib.request.urlopen(bad_utf8_req, timeout=10)
            assert utf_exc.value.code == 400
            assert db.get_session_bundle(f"2026121922103{idx}") is None

            # 5. Valid content-only import observes committed SQLite default_language='fr'
            ok_zid = f"2026121922104{idx}"
            st_ok, _, pay_ok = _http_json(
                f"{server_url}{route}",
                method="POST",
                body={"tsv_content": valid_tsv, "session_zid": ok_zid},
                headers=hdrs,
            )
            assert st_ok == 200, pay_ok
            assert pay_ok["data"]["source_language"] == "fr"
            created = db.get_session_bundle(ok_zid)
            assert created is not None and created["session"]["source_language"] == "fr"


def _create_synthetic_protected_repo(base_dir: Path) -> Path:
    fake_repo = base_dir / "synthetic-protected-repo"
    (fake_repo / "data").mkdir(parents=True)
    (fake_repo / "results").mkdir()
    (fake_repo / "favorites").mkdir()
    (fake_repo / "config.ini").write_text(
        "[storage]\n"
        "backend = sqlite\n"
        "sqlite_db_path = data/synthetic_live.db\n"
        "[project_structure]\n"
        "generated_results_dir = ./results\n"
        "[settings]\n"
        "favorites_output_dir = ./favorites\n"
        "anki_mapping_file = anki-mapping.ini\n"
        "[server]\n"
        "port = 54391\n"
        "controller_port = 54391\n",
        encoding="utf-8",
    )
    (fake_repo / "anki-mapping.ini").write_text("[fields]\nWordSource\n", encoding="utf-8")
    (fake_repo / "debug.log").write_text("synthetic-baseline-log\n", encoding="utf-8")
    conn = sqlite3.connect(str(fake_repo / "data" / "synthetic_live.db"))
    conn.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY);")
    conn.commit()
    conn.close()
    return fake_repo


def _run_child_python(code: str, *, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("SSLKEYLOGFILE", None)
    existing_pp = env.get("PYTHONPATH", "")
    parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
    root_str = str(ROOT_DIR)
    if root_str not in parts:
        parts.append(root_str)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT_DIR,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=90,
        env=env,
    )


def test_e7_standalone_runners_checked_firewall_lifetime_in_child_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.14 Task 5.1: Separate child processes prove swallowed blocks, concurrent probes, teardown & E7 fail."""
    fake_repo = _create_synthetic_protected_repo(tmp_path)

    # 1. Concurrent negative probe in Thread A MUST NOT hide unrelated violation in Thread B;
    #    teardown violation + primary workload error MUST preserve BOTH errors.
    child_concurrency = _run_child_python(
        f"""
from pathlib import Path
import threading
from tests.live_asset_firewall import (
    FirewallViolationError,
    checked_firewall_lifetime,
    expect_firewall_violation,
)

fake_repo = Path({str(fake_repo)!r})
probe_entered = threading.Event()
worker_done = threading.Event()

def probe_thread():
    with expect_firewall_violation():
        probe_entered.set()
        worker_done.wait(timeout=5.0)
        try:
            open(fake_repo / "config.ini", "a", encoding="utf-8")
        except PermissionError:
            pass

def worker_thread():
    assert probe_entered.wait(timeout=5.0)
    try:
        open(fake_repo / "anki-mapping.ini", "a", encoding="utf-8")
    except PermissionError:
        pass
    finally:
        worker_done.set()

try:
    with checked_firewall_lifetime(fake_repo):
        t1 = threading.Thread(target=probe_thread)
        t2 = threading.Thread(target=worker_thread)
        t1.start(); t2.start()
        t1.join(timeout=5.0); t2.join(timeout=5.0)
    raise SystemExit("EXPECTED_CONCURRENT_VIOLATION")
except FirewallViolationError as err:
    assert any("anki-mapping.ini" in v for v in err.violations), err.violations
    assert not any("config.ini" in v for v in err.violations), err.violations

def bad_teardown():
    try:
        open(fake_repo / "debug.log", "a", encoding="utf-8")
    except PermissionError:
        pass

try:
    with checked_firewall_lifetime(fake_repo, on_teardown=bad_teardown):
        raise ValueError("primary workload boom")
    raise SystemExit("EXPECTED_JOINT_VIOLATION")
except FirewallViolationError as err:
    assert isinstance(err.workload_error, ValueError)
    assert "primary workload boom" in str(err)
    assert any("debug.log" in v for v in err.violations), err.violations
print("CHILD_CONCURRENCY_AND_JOINT_OK")
"""
    )
    assert child_concurrency.returncode == 0, child_concurrency.stdout + "\n" + child_concurrency.stderr
    assert "CHILD_CONCURRENCY_AND_JOINT_OK" in child_concurrency.stdout

    # 2. Swallowed block in profiling/run_goldens._run_isolated_goldens fails before [PASS] & retains explicit dir.
    golden_out = tmp_path / "golden-swallow-out"
    child_golden = _run_child_python(
        f"""
from pathlib import Path
import socket
import sqlite3
import kardenwort_desk as desk
from profiling import run_goldens

fake_repo = Path({str(fake_repo)!r})
out_dir = Path({str(golden_out)!r})
runs = run_goldens._discover_golden_runs(Path("tests/fixtures"), ["20260807190100"], [], 1)
assert len(runs) == 1

def swallow_breaches(_iso_root, _entries):
    try:
        sqlite3.connect(str(fake_repo / "data" / "synthetic_live.db"))
    except PermissionError:
        pass
    try:
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", 54391))
        finally:
            s.close()
    except PermissionError:
        pass

rc = run_goldens._run_isolated_goldens(
    run_goldens.REPO_ROOT,
    runs,
    desk,
    isolated_dir=str(out_dir),
    dry_run=True,
    protected_root=fake_repo,
    require_all_fixtures=False,
    workload_hook=swallow_breaches,
)
raise SystemExit(rc)
"""
    )
    assert child_golden.returncode == 1, child_golden.stdout + "\n" + child_golden.stderr
    assert "[FAIL]" in child_golden.stdout
    assert "[PASS]" not in child_golden.stdout
    golden_summary = json.loads((golden_out / "isolated_golden_summary.json").read_text(encoding="utf-8"))
    assert golden_summary["status"] == "fail"
    assert len(golden_summary["firewall_violations"]) >= 2
    assert any("synthetic_live.db" in v for v in golden_summary["firewall_violations"])
    assert any("54391" in v for v in golden_summary["firewall_violations"])

    # 3. Swallowed block in scripts/benchmark_release_interactions.run_benchmark fails before [PASS] & logs isolated.
    bench_out = tmp_path / "bench-swallow-out"
    child_bench = _run_child_python(
        f"""
from pathlib import Path
import os
from scripts import benchmark_release_interactions as bench

fake_repo = Path({str(fake_repo)!r})
out_dir = Path({str(bench_out)!r})
args = bench.build_arg_parser().parse_args([
    "--sizes", "100",
    "--samples", "1",
    "--output", str(out_dir),
    "--repo-root", str(fake_repo),
])

def swallow_config_write(_tmp_root, _result):
    assert "SSLKEYLOGFILE" not in os.environ
    assert os.environ.get("CHROME_LOG_FILE", "").endswith("chromium-debug.log")
    try:
        open(fake_repo / "config.ini", "a", encoding="utf-8")
    except PermissionError:
        pass

rc = bench.run_benchmark(args, repo_root=fake_repo, workload_hook=swallow_config_write)
raise SystemExit(rc)
""",
        extra_env={"SSLKEYLOGFILE": str(tmp_path / "should-not-be-inherited.keylog")},
    )
    assert child_bench.returncode == 1, child_bench.stdout + "\n" + child_bench.stderr
    assert "[FAIL]" in child_bench.stdout
    assert "[PASS]" not in child_bench.stdout
    bench_payload = json.loads((bench_out / "measurements.json").read_text(encoding="utf-8"))
    assert any("config.ini" in v for v in bench_payload["firewall_violations"])
    assert (fake_repo / "debug.log").read_text(encoding="utf-8") == "synthetic-baseline-log\n"

    # 4. Failure from either standalone runner propagates non-zero through run_quality_gate._run_e7.
    from scripts import run_quality_gate as rqg

    monkeypatch.setattr(
        rqg,
        "_run_subprocess",
        lambda name, cmd, **kwargs: rqg.StepOutcome(
            name=name,
            ok=(name != "E7:goldens"),
            elapsed=0.1,
            summary="[FAIL] isolated goldens firewall violation(s)" if name == "E7:goldens" else "[PASS]",
            details="[FAIL] Live-Asset Firewall recorded 1 violation(s)",
        ),
    )
    assert rqg._run_e7(compact=True) == 1


def _write_synthetic_holdout_inventory(
    holdout_dir: Path,
    filename: str,
    node_ids: list[str],
    item_markers: dict[str, list[str]] | None = None,
) -> Path:
    import hashlib

    raw = (holdout_dir / filename).read_bytes()
    markers = item_markers if item_markers is not None else {nid: [] for nid in node_ids}
    inv = {
        "schema_version": 1,
        "reviewed_revision": "synthetic-fixture-baseline",
        "test_files": {filename: {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}},
        "support_files": {},
        "total_collected": len(node_ids),
        "node_ids": list(node_ids),
        "item_markers": markers,
    }
    inv_path = holdout_dir / "holdout_inventory.json"
    inv_path.write_text(json.dumps(inv, indent=2), encoding="utf-8")
    return inv_path


def test_quality_gate_subprocess_holdout_partial_skip_deselection_and_compact_failure(tmp_path: Path):
    """Step 7.14 Task 5.5 + Step 7.19 Task 5.4: Explicit synthetic holdout fixture controls & output redaction."""
    holdout_dir = tmp_path / "synthetic-holdout"
    holdout_dir.mkdir()
    (holdout_dir / "test_synthetic_holdout.py").write_text(
        "import pytest\n"
        "def test_ok():\n"
        "    assert True\n"
        "def test_skipped():\n"
        "    pytest.skip('forced skip')\n",
        encoding="utf-8",
    )
    _write_synthetic_holdout_inventory(
        holdout_dir,
        "test_synthetic_holdout.py",
        ["test_synthetic_holdout.py::test_ok", "test_synthetic_holdout.py::test_skipped"],
    )
    # 0. Implicit certifying CLI run against in-tree synthetic fixture MUST fail explicitly (Task 5.4 G4).
    proc_cert_reject = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg.main(['--tier', 'holdout', '--compact']))\n",
        extra_env={"KARDENWORT_HOLDOUT_ROOT": str(holdout_dir)},
    )
    assert proc_cert_reject.returncode == 1
    assert "outside public repository" in proc_cert_reject.stdout

    # 1. Partial skip with explicit fixture baseline fails strictly and passes non-certifying only with allow_skip.
    proc_fail = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg._run_holdout(compact=True, allow_skip=False, synthetic_fixture_mode=True))\n",
        extra_env={"KARDENWORT_HOLDOUT_ROOT": str(holdout_dir)},
    )
    assert proc_fail.returncode == 1, proc_fail.stdout + proc_fail.stderr
    assert "[FAIL] holdout" in proc_fail.stdout and "skipped tests" in proc_fail.stdout
    assert "test_synthetic_holdout" not in proc_fail.stdout and "test_skipped" not in proc_fail.stdout

    proc_opt = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg._run_holdout(compact=True, allow_skip=True, synthetic_fixture_mode=True))\n",
        extra_env={"KARDENWORT_HOLDOUT_ROOT": str(holdout_dir)},
    )
    assert proc_opt.returncode == 0, proc_opt.stdout + proc_opt.stderr
    assert "[SKIP] holdout" in proc_opt.stdout and "non-certifying" in proc_opt.stdout
    assert "test_synthetic_holdout" not in proc_opt.stdout

    # 2. Failing holdout test MUST STILL FAIL even with allow_skip=True and redact private IDs from public output.
    (holdout_dir / "test_synthetic_holdout.py").write_text(
        "import pytest\n"
        "def test_boom():\n"
        "    assert 1 == 2, 'synthetic compact boom'\n"
        "def test_skipped():\n"
        "    pytest.skip('forced skip')\n",
        encoding="utf-8",
    )
    _write_synthetic_holdout_inventory(
        holdout_dir,
        "test_synthetic_holdout.py",
        ["test_synthetic_holdout.py::test_boom", "test_synthetic_holdout.py::test_skipped"],
    )
    proc_boom = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg._run_holdout(compact=True, allow_skip=True, synthetic_fixture_mode=True))\n",
        extra_env={"KARDENWORT_HOLDOUT_ROOT": str(holdout_dir)},
    )
    assert proc_boom.returncode == 1, proc_boom.stdout + proc_boom.stderr
    assert "[FAIL] holdout" in proc_boom.stdout and "private details redacted" in proc_boom.stdout
    assert "test_boom" not in proc_boom.stdout and "test_synthetic_holdout" not in proc_boom.stdout

    # 3. Empty holdout dir (0 tests executed) fails even with allow_skip=True.
    empty_holdout = tmp_path / "empty-holdout"
    empty_holdout.mkdir()
    proc_empty = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg._run_holdout(compact=True, allow_skip=True, synthetic_fixture_mode=True))\n",
        extra_env={"KARDENWORT_HOLDOUT_ROOT": str(empty_holdout)},
    )
    assert proc_empty.returncode == 1, proc_empty.stdout + proc_empty.stderr
    assert "[FAIL] holdout" in proc_empty.stdout


def test_phase1_quality_gate_subprocess_negative_controls(tmp_path: Path):
    """Step 7.15 Task 1.5 + Step 7.19 Task 5.4: Explicit holdout subprocess controls reject xfail/xpass/narrowing."""
    import sys
    from scripts import run_quality_gate as rqg

    cases = [
        (
            "xfail",
            "import pytest\n"
            "def test_ok():\n    assert True\n"
            "@pytest.mark.xfail(reason='hide fail')\n"
            "def test_xf():\n    assert False\n",
            ["test_case.py::test_ok", "test_case.py::test_xf"],
            {"test_case.py::test_ok": [], "test_case.py::test_xf": ["xfail"]},
            {},
        ),
        (
            "xpass",
            "import pytest\n"
            "def test_ok():\n    assert True\n"
            "@pytest.mark.xfail(strict=False, reason='unexpected pass')\n"
            "def test_xp():\n    assert True\n",
            ["test_case.py::test_ok", "test_case.py::test_xp"],
            {"test_case.py::test_ok": [], "test_case.py::test_xp": ["xfail"]},
            {},
        ),
        (
            "env_narrow",
            "def test_ok():\n    assert True\n"
            "def test_other():\n    assert True\n",
            ["test_case.py::test_ok", "test_case.py::test_other"],
            None,
            {"PYTEST_ADDOPTS": "-k test_ok"},
        ),
        (
            "teardown_err",
            "import pytest\n"
            "@pytest.fixture\n"
            "def bad_td():\n    yield\n    raise RuntimeError('boom teardown')\n"
            "def test_td(bad_td):\n    assert True\n",
            ["test_case.py::test_td"],
            None,
            {},
        ),
        (
            "collect_err",
            "def test_broken(:\n    pass\n",
            ["test_case.py::test_broken"],
            None,
            {},
        ),
    ]
    for label, source, node_ids, markers, extra_env in cases:
        case_dir = tmp_path / f"holdout-{label}"
        case_dir.mkdir()
        (case_dir / "test_case.py").write_text(source, encoding="utf-8")
        _write_synthetic_holdout_inventory(case_dir, "test_case.py", node_ids, markers)
        env = {"KARDENWORT_HOLDOUT_ROOT": str(case_dir), **extra_env}
        proc = _run_child_python(
            "from scripts import run_quality_gate as rqg\n"
            "raise SystemExit(rqg._run_holdout(compact=True, allow_skip=True, synthetic_fixture_mode=True))\n",
            extra_env=env,
        )
        assert proc.returncode == 1, f"{label} should fail: {proc.stdout}\n{proc.stderr}"
        assert "[PASS] holdout" not in proc.stdout, f"{label} emitted certifying PASS: {proc.stdout}"
        assert "test_case.py" not in proc.stdout, f"{label} leaked private filename: {proc.stdout}"

    # Clean passing synthetic fixture with explicit baseline succeeds without mutating files or leaving temp dirs
    clean_dir = tmp_path / "holdout-clean"
    clean_dir.mkdir()
    test_file = clean_dir / "test_clean.py"
    test_src = "def test_a():\n    assert 1 == 1\ndef test_b():\n    assert 2 == 2\n"
    test_file.write_text(test_src, encoding="utf-8")
    _write_synthetic_holdout_inventory(
        clean_dir, "test_clean.py", ["test_clean.py::test_a", "test_clean.py::test_b"]
    )
    owned_tmp = tmp_path / "owned-gate-tmp"
    owned_tmp.mkdir()
    proc_ok = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg._run_holdout(compact=True, synthetic_fixture_mode=True))\n",
        extra_env={
            "KARDENWORT_HOLDOUT_ROOT": str(clean_dir),
            "TEMP": str(owned_tmp),
            "TMP": str(owned_tmp),
        },
    )
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    assert "[PASS] holdout" in proc_ok.stdout and "non-certifying" in proc_ok.stdout
    assert "test_clean" not in proc_ok.stdout and "test_a" not in proc_ok.stdout
    assert test_file.read_text(encoding="utf-8") == test_src
    assert list(owned_tmp.glob("kw-gate-*")) == [] and list(owned_tmp.glob("kw-holdout-*")) == []

    # Timeout control via real short child process
    timed = rqg._run_subprocess(
        "holdout-timeout",
        [sys.executable, "-c", "import threading; threading.Event().wait(30)"],
        timeout=1,
    )
    assert timed.ok is False and "timed out" in timed.summary.lower()

    # Subprocess inventory mutation controls: missing, extra, swap, duplicate, and re-marked IDs fail
    inv_proc = _run_child_python(
        "import copy\n"
        "from scripts import run_quality_gate as rqg\n"
        "inv = rqg._load_reviewed_inventory()\n"
        "nodes = sorted(inv['item_markers'].keys())\n"
        "markers = inv['item_markers']\n"
        "spec = rqg._TIER_SPECS['E1']\n"
        "victim = inv['populations']['unit'][0]\n"
        "ghost = victim + '_ghost'\n"
        "cases = [\n"
        "    ('missing', [n for n in nodes if n != victim], {k: v for k, v in markers.items() if k != victim}),\n"
        "    ('extra', [*nodes, ghost], {**markers, ghost: ['unit']}),\n"
        "    ('swap', [ghost if n == victim else n for n in nodes], "
        "{**{k: v for k, v in markers.items() if k != victim}, ghost: ['unit']}),\n"
        "    ('dup', [*nodes, victim], markers),\n"
        "    ('remarked', nodes, {**copy.deepcopy(markers), victim: ['integration']}),\n"
        "]\n"
        "for label, sel, mk in cases:\n"
        "    _, _, _, err = rqg._partition_discovered_nodes(\n"
        "        spec, {'selected': sel, 'item_markers': mk}, inventory=inv\n"
        "    )\n"
        "    assert err is not None, f'expected failure for {label}'\n"
        "print('SUBPROC_INV_CONTROLS_OK')\n"
    )
    assert inv_proc.returncode == 0, inv_proc.stdout + inv_proc.stderr
    assert "SUBPROC_INV_CONTROLS_OK" in inv_proc.stdout


def test_phase1_offline_provider_containment_twins_workers_and_scoped_controls(
    tmp_path: Path,
):
    """Step 7.16 Task 1.4: Pre-dispatch provider/egress blocking, child workers, scoped controls, E6 separation."""
    import inspect
    import shutil
    from types import SimpleNamespace

    from scripts import run_quality_gate as rqg
    from tests import conftest as tests_conftest
    from tests.fixtures.sidecar_twins import FakeTtsCliAdapter
    from tests.live_asset_firewall import (
        OFFLINE_FIREWALL_ACTIVE_ENV,
        consume_firewall_violation_summary,
        expect_firewall_violation,
    )

    consume_firewall_violation_summary()

    # 1. Healthy owned translation twin succeeds with zero violations
    cfg_ok = configparser.ConfigParser(interpolation=None)
    cfg_ok.read_dict(
        {
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(tmp_path / "oc.db"),
            },
            "pipeline": {
                "failover_strategy": "strict",
                "text_provider_chain": "google",
                "lemma_provider_chain": "google",
                "fast_connectivity_check_ips": "",
            },
            "services": {},
        }
    )
    paths_base = {
        "base_dir": tmp_path,
        "results_dir": tmp_path,
        "storage_backend": "sqlite",
        "sqlite_db_path": tmp_path / "oc.db",
        "deep_translator_python": Path(sys.executable),
        "translate_google_script": tmp_path / "translate_google.py",
    }
    with digital_twin_suite(translation_kwargs={"semicolon_split": True}) as twins:
        twins.apply_to_config(cfg_ok)
        ok_res = desk.run_google_translation("Baum", "de", "ru", cfg_ok, paths_base)
        assert str(ok_res)
    assert consume_firewall_violation_summary().total == 0

    # 2. Unavailable twin -> CLI fallback blocked pre-dispatch AND recorded even when fast path catches it
    cfg_off = configparser.ConfigParser(interpolation=None)
    cfg_off.read_dict(
        {
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(tmp_path / "oc.db"),
            },
            "pipeline": {
                "failover_strategy": "strict",
                "text_provider_chain": "google",
                "lemma_provider_chain": "google",
                "fast_connectivity_check_ips": "",
            },
            "services": {"translation_server_url": f"http://127.0.0.1:{OFFLINE_MOCK_PORT}"},
        }
    )
    with pytest.raises(PermissionError, match="translate_google.py"):
        desk.run_google_translation("Baum", "de", "ru", cfg_off, paths_base)
    direct_summary = consume_firewall_violation_summary()
    assert direct_summary.total >= 1
    assert any("translate_google" in s for s in direct_summary.samples)

    desk.translate_lemmas_fast_path(["Haus"], "de", "ru", cfg_off, paths_base, "google")
    caught_summary = consume_firewall_violation_summary()
    assert caught_summary.total >= 1
    assert any("translate_google" in s for s in caught_summary.samples)

    # 3. Direct external network egress blocked pre-dispatch even when caught
    try:
        sock = socket.socket()
        try:
            sock.connect(("8.8.8.8", 53))
        finally:
            sock.close()
    except PermissionError:
        pass
    try:
        urllib.request.urlopen("https://translate.googleapis.com/", timeout=2.0)
    except PermissionError:
        pass
    net_summary = consume_firewall_violation_summary()
    assert net_summary.total >= 2
    assert any("8.8.8.8" in s for s in net_summary.samples)
    assert any("translate.googleapis.com" in s for s in net_summary.samples)

    # 4. Real child Python worker inherits bootstrap firewall and propagates caught violations to parent
    assert os.environ.get(OFFLINE_FIREWALL_ACTIVE_ENV) == "1"
    worker_proc = _run_child_python(
        "import socket, subprocess, sys\n"
        "caught = []\n"
        "for label, fn in (\n"
        "    ('cli', lambda: subprocess.run([sys.executable, 'translate_google.py'], capture_output=True)),\n"
        "    ('net', lambda: socket.socket().connect(('8.8.8.8', 53))),\n"
        "):\n"
        "    try:\n"
        "        fn()\n"
        "    except PermissionError:\n"
        "        caught.append(label)\n"
        "assert caught == ['cli', 'net'], caught\n"
        "print('CHILD_CONTAINMENT_OK')\n"
    )
    assert worker_proc.returncode == 0, worker_proc.stdout + worker_proc.stderr
    assert "CHILD_CONTAINMENT_OK" in worker_proc.stdout
    child_summary = consume_firewall_violation_summary()
    assert child_summary.total >= 2, child_summary
    assert any("translate_google" in s and "child pid=" in s for s in child_summary.samples)
    assert any("8.8.8.8" in s and "child pid=" in s for s in child_summary.samples)

    # 5. Scoped negative control suppresses ONLY matching violation on current thread
    entered = threading.Event()
    done = threading.Event()

    def _other_thread_probe() -> None:
        assert entered.wait(timeout=5.0)
        try:
            sock = socket.socket()
            try:
                sock.connect(("1.1.1.1", 53))
            finally:
                sock.close()
        except PermissionError:
            pass
        finally:
            done.set()

    with expect_firewall_violation(match="translate_google"):
        entered.set()
        t = threading.Thread(target=_other_thread_probe)
        t.start()
        with pytest.raises(PermissionError, match="translate_google.py"):
            subprocess.run([sys.executable, "translate_google.py"], capture_output=True)
        try:
            sock = socket.socket()
            try:
                sock.connect(("8.8.8.8", 53))
            finally:
                sock.close()
        except PermissionError:
            pass
        assert done.wait(timeout=5.0)
        t.join(timeout=5.0)
    scoped_summary = consume_firewall_violation_summary()
    assert not any("translate_google" in s for s in scoped_summary.samples)
    assert any("8.8.8.8" in s for s in scoped_summary.samples)
    assert any("1.1.1.1" in s for s in scoped_summary.samples)

    # 6. Permitted owned tools succeed with zero violations
    assert subprocess.run([sys.executable, "-c", "print('ok')"], capture_output=True, text=True).returncode == 0
    if shutil.which("node"):
        assert subprocess.run(["node", "--version"], capture_output=True, text=True).returncode == 0
    assert subprocess.run(["git", "--version"], capture_output=True, text=True).returncode == 0
    fake_tts = FakeTtsCliAdapter.create(tmp_path)
    assert subprocess.run(
        [sys.executable, str(fake_tts.script_path), "--help"], capture_output=True, text=True
    ).returncode in (0, 2)
    assert consume_firewall_violation_summary().total == 0

    # 7. Production CLI fallback stays intact and E6 opt-in remains strictly separate
    assert "subprocess.run" in inspect.getsource(desk.run_google_translation)
    off_cfg = SimpleNamespace(option=SimpleNamespace(markexpr="integration"), args=["tests/integration"])
    live_mark_cfg = SimpleNamespace(option=SimpleNamespace(markexpr="live"), args=["tests"])
    live_path_cfg = SimpleNamespace(option=SimpleNamespace(markexpr=""), args=["verification/test_live.py"])
    assert tests_conftest._is_explicit_live_e6_run(off_cfg) is False
    assert tests_conftest._is_explicit_live_e6_run(live_mark_cfg) is True
    assert tests_conftest._is_explicit_live_e6_run(live_path_cfg) is True
    sanitized_env = rqg._build_subprocess_env({"KARDENWORT_ALLOW_LIVE_E6": "1"}, clear_live_e6=True)
    assert "KARDENWORT_ALLOW_LIVE_E6" not in sanitized_env


def test_phase1_browser_and_e7_launch_log_isolation_and_env_restoration(tmp_path: Path):
    """Step 7.16 Task 1.5: Unsafe browser/env/junction targets rejected; env/cwd restored after failed launch."""
    from playwright.sync_api import sync_playwright

    from profiling import run_goldens
    from scripts import benchmark_release_interactions as bench
    from scripts import run_quality_gate as rqg
    from tests.live_asset_firewall import (
        LiveAssetPolicy,
        UnsafeTestStorageError,
        prepare_isolated_browser_launch,
        scoped_env_and_cwd,
        validate_test_storage_paths,
    )

    fake_repo = _create_synthetic_protected_repo(tmp_path)
    policy = LiveAssetPolicy.from_repo(fake_repo)
    standin_log = fake_repo / "debug.log"
    owned_log_dir = tmp_path / "owned_logs"
    owned_cwd = tmp_path / "owned_cwd"
    orig_cwd = os.getcwd()
    prev_chrome = os.environ.get("CHROME_LOG_FILE")
    prev_ssl = os.environ.get("SSLKEYLOGFILE")

    # 1. Protected CHROME_LOG_FILE, SSLKEYLOGFILE, and conflicting --log-file flag rejected pre-launch
    for bad_env in (
        {"CHROME_LOG_FILE": str(standin_log)},
        {"SSLKEYLOGFILE": str(standin_log)},
    ):
        with pytest.raises(UnsafeTestStorageError):
            validate_test_storage_paths(policy, env=bad_env)
    with pytest.raises(UnsafeTestStorageError):
        prepare_isolated_browser_launch(
            owned_log_dir,
            owned_cwd,
            policies=policy,
            existing_args=[f"--log-file={standin_log}"],
            base_env={},
        )

    # 2. Owned launch overrides conflicting caller CHROME_LOG_FILE in gate subprocess env builder
    gate_env = rqg._build_subprocess_env({"CHROME_LOG_FILE": str(standin_log)}, log_dir=owned_log_dir)
    assert gate_env["CHROME_LOG_FILE"].startswith(str(owned_log_dir.resolve()))

    # 3. Direct Playwright forced failed launch restores env & cwd cleanly with zero protected log writes
    launch_args, iso_env, chrome_log, cwd_dir = prepare_isolated_browser_launch(
        owned_log_dir,
        owned_cwd,
        policies=policy,
        base_env={"CHROME_LOG_FILE": str(tmp_path / "safe-caller.log"), "SSLKEYLOGFILE": str(tmp_path / "k.log")},
    )
    assert "SSLKEYLOGFILE" not in iso_env
    assert iso_env["CHROME_LOG_FILE"] == str(chrome_log)
    with pytest.raises(Exception):
        with scoped_env_and_cwd({"SSLKEYLOGFILE": None, "CHROME_LOG_FILE": str(chrome_log)}, cwd=cwd_dir):
            with sync_playwright() as p:
                p.chromium.launch(
                    executable_path=str(tmp_path / "missing-browser.exe"),
                    args=launch_args,
                    env=iso_env,
                )
    assert os.getcwd() == orig_cwd
    assert os.environ.get("CHROME_LOG_FILE") == prev_chrome
    assert os.environ.get("SSLKEYLOGFILE") == prev_ssl

    # 4. profiling/run_goldens and scripts/benchmark_release_interactions restore env/cwd on failed launch
    golden_out = tmp_path / "golden_fail"
    runs = run_goldens._discover_golden_runs(Path("tests/fixtures"), ["20260807190100"], [], 1)
    sentinel_chr = str(tmp_path / "sentinel-chrome.log")
    sentinel_ssl = str(tmp_path / "sentinel-ssl.log")
    with scoped_env_and_cwd({"CHROME_LOG_FILE": sentinel_chr, "SSLKEYLOGFILE": sentinel_ssl}):
        rc_g = run_goldens._run_isolated_goldens(
            run_goldens.REPO_ROOT,
            runs,
            desk,
            isolated_dir=str(golden_out),
            dry_run=True,
            protected_root=fake_repo,
            workload_hook=lambda *_: (_ for _ in ()).throw(RuntimeError("forced golden failure")),
        )
        assert rc_g == 1
        assert os.getcwd() == orig_cwd
        assert os.environ.get("CHROME_LOG_FILE") == sentinel_chr
        assert os.environ.get("SSLKEYLOGFILE") == sentinel_ssl

    bench_out = tmp_path / "bench_fail"
    bench_args = bench.build_arg_parser().parse_args(
        ["--sizes", "100", "--samples", "1", "--output", str(bench_out), "--repo-root", str(fake_repo)]
    )
    with scoped_env_and_cwd({"CHROME_LOG_FILE": sentinel_chr, "SSLKEYLOGFILE": sentinel_ssl}):
        rc_b = bench.run_benchmark(
            bench_args,
            repo_root=fake_repo,
            workload_hook=lambda *_: (_ for _ in ()).throw(RuntimeError("forced bench failure")),
        )
        assert rc_b == 1
        assert os.getcwd() == orig_cwd
        assert os.environ.get("CHROME_LOG_FILE") == sentinel_chr
        assert os.environ.get("SSLKEYLOGFILE") == sentinel_ssl

    assert standin_log.read_text(encoding="utf-8") == "synthetic-baseline-log\n"


def test_option_a_firewall_shell_bypass_and_import_state_mapping(tmp_path: Path):
    """Option A F7/B-M3: Active audit hook blocks shell/attached -m/gethostbyname bypasses; corrupt import maps 500."""
    import subprocess
    from tests.live_asset_firewall import expect_firewall_violation

    # 1. Live audit-hook enforcement for shell wrapper, attached -m, and host lookup spoof
    with expect_firewall_violation("blocked external egress tool"):
        with pytest.raises(PermissionError):
            subprocess.Popen(["cmd", "/c", "curl https://example.com"])
    with expect_firewall_violation("offline-disallowed module"):
        with pytest.raises(PermissionError):
            subprocess.Popen([sys.executable, "-mdeep_translator"])
    with expect_firewall_violation("external dns lookup"):
        with pytest.raises(PermissionError):
            socket.gethostbyname("127.evil.com")

    # 2. B-M3: QuerySecurityError(INVALID_STATE) during session import maps to StructuredError(INVALID_STATE)
    import kardenwort_controller as controller
    from kardenwort_db import QuerySecurityError

    with pytest.raises(desk.StructuredError) as state_exc:
        controller.ControllerRequestHandler._handle_import_security_error(
            QuerySecurityError("INVALID_STATE", "corrupt db state"),
            is_explicit_identity=True,
            attempt=0,
            max_attempts=1,
        )
    assert state_exc.value.error_code == desk.ErrorCode.INVALID_STATE

    with pytest.raises(desk.StructuredError) as payload_exc:
        controller.ControllerRequestHandler._handle_import_security_error(
            QuerySecurityError("INVALID_PAYLOAD", "bad client payload"),
            is_explicit_identity=True,
            attempt=0,
            max_attempts=1,
        )
    assert payload_exc.value.error_code == desk.ErrorCode.INVALID_PAYLOAD

    # 3. Step 7.19 Decision 3 (transferred Step 9 Task 3.2): real HTTP boundary across BOTH registered import routes
    token = "opt-a-http-import-tok"
    with _controller_world(tmp_path / "opt_a_http", token=token) as (base_url, _server, adapter, _twins):
        db = adapter.db
        hdrs = {"X-API-Token": token}
        good_tsv = (
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\n"
            "0\t1\tDas Haus.\tHaus\tHaus\thouse\n"
        )
        # Drop words table to induce genuine storage failure -> real HTTP 500 across BOTH aliases
        with db.get_connection() as conn:
            conn.execute("DROP TABLE words;")
        for idx, route in enumerate(("/api/v1/sessions/import-tsv", "/api/v1/admin/sessions/import-tsv"), start=1):
            st_500, _, body_500 = _http_json(
                f"{base_url}{route}",
                method="POST",
                headers=hdrs,
                body={"session_zid": f"2026122339900{idx}", "tsv_content": good_tsv},
            )
            assert st_500 == 500 and body_500["status"] == "error", (route, st_500, body_500)
            st_400, _, body_400 = _http_json(
                f"{base_url}{route}",
                method="POST",
                headers=hdrs,
                body={"session_zid": f"2026122339901{idx}", "tsv_content": good_tsv, "tsv_path": "C:/bad.tsv"},
            )
            assert st_400 == 400 and body_400["error_code"] == "INVALID_PAYLOAD", (route, st_400, body_400)


def test_step717_phase2_admin_db_status_parity_pre_overview_guard_and_producer_work_validation(
    tmp_path: Path, monkeypatch
):
    """Step 7.17 Phase 2 Tasks 2.2-2.4: HTTP 500/409 admin DB parity, pre-overview DB guard, producer validation."""
    from kardenwort_db import KardenwortDB, QuerySecurityError
    import kardenwort_unresolved_work as unresolved

    # 1. Task 2.2: _call_admin_db preserves NOT_FOUND (404), ROW_STALE (409), INVALID_STATE (500), INVALID_PAYLOAD (400)
    for err_key, expected_code in (
        ("NOT_FOUND", desk.ErrorCode.NOT_FOUND),
        ("ROW_STALE", desk.ErrorCode.ROW_STALE),
        ("INVALID_STATE", desk.ErrorCode.INVALID_STATE),
        ("INVALID_PAYLOAD", desk.ErrorCode.INVALID_PAYLOAD),
    ):
        with pytest.raises(desk.StructuredError) as exc_info:
            controller._call_admin_db(
                lambda k=err_key: (_ for _ in ()).throw(QuerySecurityError(k, f"forced {k}"))
            )
        assert exc_info.value.error_code == expected_code, err_key

    # 2. Tasks 2.2 + 2.3 + 2.4 over real loopback HTTP controller & real SQLite DB
    with _controller_world(tmp_path / "p2_ctrl") as (base_url, server, adapter, _twins):
        db: KardenwortDB = adapter.db
        hdrs = {"X-API-Token": TOKEN}
        zid = "20261223101001"
        _seed_session(adapter, zid=zid, slug="p2-check", sentence="Das Haus.", word="Haus", trans="dom")
        pid = db.create_project(title="Phase2 Book", slug="phase2-book")
        assert db.link_session_to_project(pid, zid) is True

        # Task 2.4a: _attach_work_evidence validates produced envelopes fail-fast
        ok_target: dict[str, Any] = {}
        controller._attach_work_evidence(ok_target, server.arbiter, zid)
        assert ok_target["unresolved_work"]["text"]["state"] == "complete"
        assert ok_target["work_coverage"]["available"] is True

        monkeypatch.setattr(
            unresolved,
            "project_sqlite_work_coverage",
            lambda _bundle: {
                "version": 1, "available": True, "truncated": False, "sentences": [], "lemmas": [],
            },
        )
        with pytest.raises(desk.StructuredError) as work_exc:
            controller._attach_work_evidence({}, server.arbiter, zid)
        assert work_exc.value.error_code == desk.ErrorCode.INVALID_STATE
        monkeypatch.undo()

        # Task 2.2: Real-SQLite (zero DB mocks) verification of _write_materialized_bundle_in_tx & _call_admin_db
        # 2a. Live HTTP POST /api/v1/admin/projects with whitespace title raises INVALID_STATE -> HTTP 500
        st_ws, _, body_ws = _http_json(
            f"{base_url}/api/v1/admin/projects",
            method="POST",
            headers=hdrs,
            body={"title": "   "},
        )
        assert st_ws == 500 and body_ws["error_code"] == "INVALID_STATE", (st_ws, body_ws)

        # 2b. Live HTTP POST /api/v1/admin/projects/synthesize reusing existing ZID for non-synthesized session -> 409
        st_stale, _, body_stale = _http_json(
            f"{base_url}/api/v1/admin/projects/synthesize",
            method="POST",
            headers=hdrs,
            body={"project_id": pid, "materialize": True, "session_zid": zid},
        )
        assert st_stale == 409 and body_stale["error_code"] == "ROW_STALE", (st_stale, body_stale)

        # 2c. _write_materialized_bundle_in_tx preserves INVALID_STATE (HTTP 500) when overview_selections OR
        # project_materialization_receipts table is missing on a real SQLite DB (zero DB mocks!)
        import kardenwort_admin_contracts as admin_contracts

        synth_req = admin_contracts.ProjectSynthesisRequest(
            project_id=pid,
            materialize=True,
            requested_session_zid="20261223101091",
            effective_language="de",
            normalized_language="auto",
            enrich_headings=False,
        )
        synth_res = {
            "project_id": pid,
            "project_title": "Phase2 Book",
            "source_text": "Das Haus.",
            "sentences": [{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Dom."}],
            "words": [{
                "sentence_index": 1, "token_order": 0, "quotation": "Haus",
                "lemma": "Haus", "word_destination": "dom",
            }],
            "member_overview_selections": [(1, 0)],
        }
        for missing_tbl, target_z in (
            ("overview_selections", "20261223101091"),
            ("project_materialization_receipts", "20261223101092"),
        ):
            fault_db = KardenwortDB(db_path=tmp_path / f"fault_{missing_tbl}.db")
            fault_db.run_migrations()
            fault_pid = fault_db.create_project(title="Fault Book", slug="fault-book")
            req_i = admin_contracts.ProjectSynthesisRequest(
                project_id=fault_pid,
                materialize=True,
                requested_session_zid=target_z,
                effective_language="de",
                normalized_language="auto",
                enrich_headings=False,
            )
            sess_rec, reb_s, reb_w = controller.ControllerRequestHandler._build_materialized_bundle_records(
                synth_res, target_z, req_i, server.config
            )
            digest = admin_contracts.compute_project_materialization_digest(target_z, fault_pid, "auto", False)
            with fault_db.get_connection() as conn:
                conn.execute(f"DROP TABLE IF EXISTS {missing_tbl};")
            with pytest.raises(desk.StructuredError) as mat_exc:
                with fault_db.get_connection() as conn:
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    controller.ControllerRequestHandler._write_materialized_bundle_in_tx(
                        fault_db, conn, sess_rec, reb_s, reb_w, target_z, req_i, synth_res, digest
                    )
            assert mat_exc.value.error_code == desk.ErrorCode.INVALID_STATE, (missing_tbl, mat_exc.value)
        assert synth_req.project_id == pid

        # Task 2.3: Genuine pre-overview_selections legacy read-only DB succeeds across adapter, download, and synthesis
        with db.get_connection() as conn:
            conn.execute("DROP TABLE IF EXISTS overview_selection_members;")
            conn.execute("DROP TABLE IF EXISTS overview_selections;")
            conn.execute(
                "DELETE FROM _migrations WHERE filename IN ("
                "'20260907042302_overview_selections.sql', "
                "'20261128160500_overview_selections_sentence_index.sql', "
                "'20261226172703_overview_selection_members.sql');"
            )

        ro_adapter = desk.SqliteStorageAdapter(
            config=server.config, resolved_paths=server.resolved_paths, db_path=db.db_path, read_only=True
        )
        assert ro_adapter.get_overview_selection_coords(zid) == set()
        restored = ro_adapter.restore_session(zid, include_overview_selections=True)
        assert restored["overview_selections"] == set() and len(restored["data_rows"]) == 1

        st_syn, _, body_syn = _http_json(
            f"{base_url}/api/v1/admin/projects/synthesize?project_id={pid}",
            method="GET",
            headers=hdrs,
        )
        assert st_syn == 200 and body_syn["status"] == "success" and body_syn["data"]["ok"] is True, (st_syn, body_syn)

        st_tsv, _, raw_tsv = _http_raw(
            f"{base_url}/api/v1/sessions/{zid}/tsv",
            method="GET",
            headers=hdrs,
        )
        assert st_tsv == 200 and "Das Haus." in raw_tsv, (st_tsv, raw_tsv[:200])


def test_step719_g2_whole_session_firewall_lifecycle_and_child_channels(tmp_path: Path):
    """Step 7.19 Tasks 2.3-2.4 (G2): whole-session firewall accounting, child sentinels, and channel health."""
    import json
    import subprocess

    from tests import live_asset_firewall as fw

    repo_root = Path(__file__).resolve().parents[2]
    empty_ini = tmp_path / "empty.ini"
    empty_ini.write_text("[pytest]\n", encoding="utf-8")

    def _run_child_pytest(name: str, test_source: str, extra_args: tuple[str, ...] = ()) -> subprocess.CompletedProcess:
        case_dir = tmp_path / f"g2_{name}"
        case_dir.mkdir(parents=True, exist_ok=True)
        temp_dir = case_dir / "t"
        temp_dir.mkdir(exist_ok=True)
        bt_dir = case_dir / "bt"
        test_file = case_dir / f"test_{name}.py"
        test_file.write_text(test_source, encoding="utf-8")

        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() not in (
                "SSLKEYLOGFILE",
                "KARDENWORT_ALLOW_LIVE_E6",
                "KARDENWORT_RUN_LIVE_E6",
                "PYTEST_ADDOPTS",
                fw.OFFLINE_FIREWALL_ACTIVE_ENV,
                fw.OFFLINE_FIREWALL_LOG_ENV,
                fw.OFFLINE_FIREWALL_ROOT_ENV,
                fw.OFFLINE_FIREWALL_SECRETS_ENV,
            )
        }
        env["TEMP"] = str(temp_dir)
        env["TMP"] = str(temp_dir)
        env["PYTHONPATH"] = str(repo_root)
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "tests.conftest",
            "-c",
            str(empty_ini),
            f"--basetemp={bt_dir}",
            "-q",
            *extra_args,
            str(test_file),
        ]
        return subprocess.run(cmd, cwd=str(repo_root), env=env, capture_output=True, text=True, timeout=90)

    # 1. Clean positive control passes with exit 0
    clean_proc = _run_child_pytest("clean", "def test_ok():\n    assert 1 + 1 == 2\n")
    assert clean_proc.returncode == 0, clean_proc.stdout + clean_proc.stderr

    # 2. Collection, collection-only, session setup, setup, body, inter-test, teardown, worker, late finalizer
    lifecycle_cases: list[tuple[str, str, tuple[str, ...]]] = [
        (
            "collection",
            "from tests.live_asset_firewall import record_firewall_violation\n"
            "record_firewall_violation('sentinel:collection')\n"
            "def test_after_collection():\n"
            "    assert True\n",
            (),
        ),
        (
            "collection_only",
            "from tests.live_asset_firewall import record_firewall_violation\n"
            "record_firewall_violation('sentinel:collection_only')\n"
            "def test_collect_only():\n"
            "    assert True\n",
            ("--collect-only",),
        ),
        (
            "session_setup",
            "import pytest\n"
            "from tests.live_asset_firewall import record_firewall_violation\n"
            "@pytest.fixture(scope='session', autouse=True)\n"
            "def _sess():\n"
            "    record_firewall_violation('sentinel:session_setup')\n"
            "    yield\n"
            "def test_after_sess_setup():\n"
            "    assert True\n",
            (),
        ),
        (
            "setup",
            "import pytest\n"
            "from tests.live_asset_firewall import record_firewall_violation\n"
            "@pytest.fixture\n"
            "def _fn():\n"
            "    record_firewall_violation('sentinel:setup')\n"
            "def test_with_setup(_fn):\n"
            "    assert True\n",
            (),
        ),
        (
            "body",
            "from tests.live_asset_firewall import record_firewall_violation\n"
            "def test_body():\n"
            "    record_firewall_violation('sentinel:body')\n",
            (),
        ),
        (
            "inter_test",
            "import pytest\n"
            "from tests.live_asset_firewall import record_firewall_violation\n"
            "@pytest.fixture(scope='module')\n"
            "def _mod_trigger():\n"
            "    yield\n"
            "    record_firewall_violation('sentinel:inter_test')\n"
            "def test_first(_mod_trigger):\n"
            "    assert True\n"
            "def test_second():\n"
            "    assert True\n",
            (),
        ),
        (
            "teardown",
            "import pytest\n"
            "from tests.live_asset_firewall import record_firewall_violation\n"
            "@pytest.fixture\n"
            "def _td():\n"
            "    yield\n"
            "    record_firewall_violation('sentinel:teardown')\n"
            "def test_with_td(_td):\n"
            "    assert True\n",
            (),
        ),
        (
            "worker",
            "import socket, subprocess, sys\n"
            "def test_worker():\n"
            "    snippet = (\n"
            "        'import socket\\n'\n"
            "        'try:\\n'\n"
            "        ' s=socket.socket(); s.connect((\"8.8.8.8\", 53))\\n'\n"
            "        'except PermissionError: pass'\n"
            "    )\n"
            "    r = subprocess.run([sys.executable, '-c', snippet], capture_output=True, text=True, check=True)\n"
            "    assert r.returncode == 0\n",
            (),
        ),
        (
            "late_finalizer",
            "import pytest\n"
            "from tests.live_asset_firewall import record_firewall_violation\n"
            "@pytest.fixture(scope='session', autouse=True)\n"
            "def _late():\n"
            "    yield\n"
            "    record_firewall_violation('sentinel:late_finalizer')\n"
            "def test_before_late():\n"
            "    assert True\n",
            (),
        ),
    ]
    for label, src, extra in lifecycle_cases:
        proc = _run_child_pytest(label, src, extra)
        combined = proc.stdout + "\n" + proc.stderr
        assert proc.returncode != 0, f"G2 sentinel {label!r} unexpectedly exited 0:\n{combined}"

    # 3. Primary test failure + cleanup error + firewall violation preserves primary and firewall diagnostics
    combo_src = (
        "import pytest\n"
        "from tests.live_asset_firewall import record_firewall_violation\n"
        "@pytest.fixture\n"
        "def _bad_cleanup():\n"
        "    yield\n"
        "    record_firewall_violation('sentinel:cleanup_breach')\n"
        "    raise RuntimeError('CLEANUP_ERROR_SENTINEL')\n"
        "def test_primary_and_cleanup(_bad_cleanup):\n"
        "    raise ValueError('PRIMARY_ERROR_SENTINEL')\n"
    )
    combo_proc = _run_child_pytest("primary_and_cleanup", combo_src)
    combo_out = combo_proc.stdout + "\n" + combo_proc.stderr
    assert combo_proc.returncode != 0
    assert "PRIMARY_ERROR_SENTINEL" in combo_out
    assert "CLEANUP_ERROR_SENTINEL" in combo_out
    assert "sentinel:cleanup_breach" in combo_out

    # 4. Scoped expected control + concurrent unexpected event MUST fail
    conc_src = (
        "import threading\n"
        "from tests.live_asset_firewall import expect_firewall_violation, record_firewall_violation\n"
        "def test_expected_plus_concurrent_unexpected():\n"
        "    done = threading.Event()\n"
        "    def _bg():\n"
        "        try:\n"
        "            record_firewall_violation('sentinel:concurrent_other_thread')\n"
        "        finally:\n"
        "            done.set()\n"
        "    with expect_firewall_violation(match='allowed_probe'):\n"
        "        record_firewall_violation('allowed_probe:suppressed')\n"
        "        record_firewall_violation('sentinel:non_matching_same_thread')\n"
        "        t = threading.Thread(target=_bg)\n"
        "        t.start()\n"
        "        assert done.wait(timeout=5.0)\n"
        "        t.join(timeout=5.0)\n"
    )
    conc_proc = _run_child_pytest("expected_concurrent", conc_src)
    conc_out = conc_proc.stdout + "\n" + conc_proc.stderr
    assert conc_proc.returncode != 0, conc_out
    assert "sentinel:non_matching_same_thread" in conc_out
    assert "sentinel:concurrent_other_thread" in conc_out
    assert "allowed_probe:suppressed" not in conc_out

    # 5. Child channel health: malformed, truncated, unreadable, missing, overflow, missing ack vs valid ack
    fake_repo = _create_synthetic_protected_repo(tmp_path / "g2_chan_repo")
    fake_policy = fw.LiveAssetPolicy.from_repo(fake_repo)

    # 5a. Malformed JSONL record
    malformed_log = tmp_path / "malformed.jsonl"
    with pytest.raises(fw.FirewallViolationError) as exc_mal:
        with fw.checked_firewall_lifetime(fake_repo, policy=fake_policy, violation_log_path=malformed_log):
            malformed_log.write_text("{not-valid-json\n", encoding="utf-8")
    assert "malformed" in str(exc_mal.value).lower()

    # 5b. Truncated / incomplete trailing record (missing newline)
    trunc_log = tmp_path / "truncated.jsonl"
    with pytest.raises(fw.FirewallViolationError) as exc_tr:
        with fw.checked_firewall_lifetime(fake_repo, policy=fake_policy, violation_log_path=trunc_log):
            trunc_log.write_text('{"pid": 123, "message": "partial"', encoding="utf-8")
    assert "truncated" in str(exc_tr.value).lower() or "incomplete" in str(exc_tr.value).lower()

    # 5c. Missing / deleted initialized log channel
    missing_log = tmp_path / "deleted.jsonl"
    with pytest.raises(fw.FirewallViolationError) as exc_miss:
        with fw.checked_firewall_lifetime(fake_repo, policy=fake_policy, violation_log_path=missing_log):
            missing_log.unlink()
    assert "missing" in str(exc_miss.value).lower()

    # 5d. Unreadable log channel (ACL deny RD, restored in finally)
    unreadable_log = tmp_path / "unreadable.jsonl"
    user = os.environ.get("USERNAME", "")
    with pytest.raises(fw.FirewallViolationError) as exc_unr:
        with fw.checked_firewall_lifetime(fake_repo, policy=fake_policy, violation_log_path=unreadable_log):
            ic = subprocess.run(
                ["icacls", str(unreadable_log), "/deny", f"{user}:(RD)"],
                capture_output=True,
                text=True,
            )
            assert ic.returncode == 0, ic.stderr
    subprocess.run(["icacls", str(unreadable_log), "/remove:d", user], capture_output=True, text=True)
    assert "unreadable" in str(exc_unr.value).lower()

    # 5e. Overflow exceeding safe processing budget
    overflow_log = tmp_path / "overflow.jsonl"
    with pytest.raises(fw.FirewallViolationError) as exc_ovf:
        with fw.checked_firewall_lifetime(
            fake_repo, policy=fake_policy, violation_log_path=overflow_log, max_log_read_bytes=128
        ):
            overflow_log.write_text(
                (json.dumps({"pid": 1, "message": "x" * 64}) + "\n") * 5,
                encoding="utf-8",
            )
    assert "budget" in str(exc_ovf.value).lower() or "overflow" in str(exc_ovf.value).lower()

    # 5e-2. Truncated line + overflow budget MUST NOT overshoot file offset or emit a spurious 2nd truncation error
    ovf_tr_log = tmp_path / "overflow_trunc.jsonl"
    ovf_tr_payload = b'{"pid": 1, "message": "' + (b"a" * 100) + b'"}\n'
    with pytest.raises(fw.FirewallViolationError) as exc_ovf_tr:
        with fw.checked_firewall_lifetime(
            fake_repo, policy=fake_policy, violation_log_path=ovf_tr_log, max_log_read_bytes=64
        ):
            ovf_tr_log.write_bytes(ovf_tr_payload)
            with fw._STATE.lock:
                fw._drain_child_violation_log_locked()
                assert fw._STATE.violation_log_offset == len(ovf_tr_payload)
                errs_after_first = list(fw._STATE.channel_errors)
                fw._drain_child_violation_log_locked()
                assert list(fw._STATE.channel_errors) == errs_after_first
    ovf_tr_msg = str(exc_ovf_tr.value).lower()
    assert "budget" in ovf_tr_msg and "truncated" not in ovf_tr_msg

    # 5f. Missing expected child completion acknowledgement vs valid acknowledgement
    ack_log = tmp_path / "ack_missing.jsonl"
    with pytest.raises(fw.FirewallViolationError) as exc_ack:
        with fw.checked_firewall_lifetime(fake_repo, policy=fake_policy, violation_log_path=ack_log):
            fw.register_expected_child_ack("child-token-missing")
    assert "acknowledgement" in str(exc_ack.value).lower() or "ack" in str(exc_ack.value).lower()

    ack_ok_log = tmp_path / "ack_ok.jsonl"
    with fw.checked_firewall_lifetime(fake_repo, policy=fake_policy, violation_log_path=ack_ok_log):
        fw.register_expected_child_ack("child-token-ok")
        ack_ok_log.write_text(
            json.dumps({"kind": "ack", "pid": os.getpid(), "token": "child-token-ok"}) + "\n",
            encoding="utf-8",
        )


def test_step719_parent_protected_inventory_and_quiet_window(tmp_path: Path):
    """Step 7.19 Task 2.6: parent before/after on success/failure/timeout/interrupt, temp roots, clone accounting."""
    import json
    import shutil
    import sqlite3
    import subprocess

    from scripts import run_quality_gate as rqg

    fake_repo = _create_synthetic_protected_repo(tmp_path / "p26_repo")
    (fake_repo / "results" / "sub").mkdir(parents=True, exist_ok=True)
    (fake_repo / "results" / "db.log").write_text("alpha", encoding="utf-8")
    (fake_repo / "results" / "sub" / "existing.txt").write_text("alpha", encoding="utf-8")
    (fake_repo / "favorites" / "existing.txt").write_text("alpha", encoding="utf-8")
    fake_db = fake_repo / "data" / "kardenwort.db"
    c = sqlite3.connect(str(fake_db))
    c.execute("PRAGMA journal_mode=WAL;")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY);")
    c.commit()
    c.close()

    # 1. Clean quiet window on fake_repo succeeds and writes private manifest with separate timings
    man_ok = tmp_path / "manifests" / "ok.json"
    rc_ok, rep_ok = rqg._execute_with_protected_state_guard(
        "canonical",
        lambda: 0,
        compact=True,
        repo_root=fake_repo,
        protected_mode="full",
        manifest_path=man_ok,
    )
    assert rc_ok == 0 and rep_ok["deltas_count"] == 0 and rep_ok["certifying"] is True
    assert rep_ok["outcome_kind"] == "success" and man_ok.is_file()
    persisted_ok = json.loads(man_ok.read_text(encoding="utf-8"))
    assert persisted_ok["final_exit"] == 0 and persisted_ok["pre_snapshot_s"] >= 0.0

    # 2. Induced delta fails across ALL 4 outcomes: success, failure, timeout, interrupted (zero live mutation!)
    def _mutate_nested() -> None:
        (fake_repo / "results" / "sub" / "existing.txt").write_text("bravo", encoding="utf-8")

    def _restore_nested() -> None:
        (fake_repo / "results" / "sub" / "existing.txt").write_text("alpha", encoding="utf-8")

    def _outcome_success() -> int:
        _mutate_nested()
        return 0

    def _outcome_failure() -> int:
        _mutate_nested()
        return 1

    def _outcome_timeout() -> int:
        _mutate_nested()
        raise subprocess.TimeoutExpired(cmd=["pytest"], timeout=5)

    def _outcome_interrupt() -> int:
        _mutate_nested()
        raise KeyboardInterrupt()

    outcome_matrix = [
        ("success", _outcome_success, 1),
        ("failure", _outcome_failure, 1),
        ("timeout", _outcome_timeout, 124),
        ("interrupted", _outcome_interrupt, 130),
    ]
    for expected_kind, fn, expected_rc in outcome_matrix:
        man_path = tmp_path / "manifests" / f"{expected_kind}.json"
        rc, rep = rqg._execute_with_protected_state_guard(
            "E3",
            fn,
            compact=True,
            repo_root=fake_repo,
            protected_mode="full",
            manifest_path=man_path,
        )
        _restore_nested()
        assert rc == expected_rc, (expected_kind, rc, rep)
        assert rep["outcome_kind"] == expected_kind
        assert rep["deltas_count"] >= 1 and rep["certifying"] is False
        assert any(d["key"] == "results_dir" for d in rep["deltas"])
        assert json.loads(man_path.read_text(encoding="utf-8"))["deltas_count"] >= 1

    # 3. Same-size db.log and favorites edits also fail parent guard
    for label, target, expected_key in (
        ("db_log", fake_repo / "results" / "db.log", "db_log"),
        ("favorites", fake_repo / "favorites" / "existing.txt", "favorites_dir"),
    ):
        def _mut_target(p: Path = target) -> int:
            p.write_text("bravo", encoding="utf-8")
            return 0

        rc_m, rep_m = rqg._execute_with_protected_state_guard(
            "E1", _mut_target, compact=True, repo_root=fake_repo, protected_mode="full"
        )
        target.write_text("alpha", encoding="utf-8")
        assert rc_m == 1 and any(d["key"] == expected_key for d in rep_m["deltas"]), (label, rep_m)

    # 4. Track B clone accounting: WAL/SHM observation allowed on mode=ro; db_main edit or replica fails cert
    def _ro_clone_touch_sidecars() -> int:
        ro = sqlite3.connect(f"{fake_db.resolve().as_uri()}?mode=ro", uri=True)
        try:
            ro.execute("SELECT COUNT(*) FROM t;").fetchone()
        finally:
            ro.close()
        return 0

    rc_cl, rep_cl = rqg._execute_with_protected_state_guard(
        "clone",
        _ro_clone_touch_sidecars,
        compact=True,
        repo_root=fake_repo,
        protected_mode="full",
        is_clone=True,
        clone_uses_owned_replica=False,
    )
    assert rc_cl == 0 and rep_cl["clone_accounting"]["db_main_unchanged"] is True
    assert rep_cl["clone_accounting"]["certifies_live_invariance"] is True

    # Owned replica alone NEVER proves live invariance
    rc_rep, rep_rep = rqg._execute_with_protected_state_guard(
        "clone",
        lambda: 0,
        compact=True,
        repo_root=fake_repo,
        protected_mode="full",
        is_clone=True,
        clone_uses_owned_replica=True,
    )
    assert rc_rep == 0 and rep_rep["certifying"] is False
    assert rep_rep["clone_accounting"]["certifies_live_invariance"] is False

    # Non-sidecar edit during clone still fails clone gate
    rc_cl_bad, rep_cl_bad = rqg._execute_with_protected_state_guard(
        "clone",
        _outcome_success,
        compact=True,
        repo_root=fake_repo,
        protected_mode="full",
        is_clone=True,
    )
    _restore_nested()
    assert rc_cl_bad == 1 and rep_cl_bad["deltas_count"] >= 1

    # 5. Checkout tmp/ and external temp roots pass admission + child collection readiness; locked root fails
    repo_root = Path(__file__).resolve().parents[2]
    checkout_tmp = repo_root / "tmp" / f"p26_chk_{os.getpid()}"
    external_tmp = tmp_path / "p26_ext"
    checkout_tmp.mkdir(parents=True, exist_ok=True)
    external_tmp.mkdir(parents=True, exist_ok=True)
    try:
        for label, root_dir in (("checkout_tmp", checkout_tmp), ("external_tmp", external_tmp)):
            test_env = {
                k: v
                for k, v in os.environ.items()
                if k.upper() not in ("SSLKEYLOGFILE", "KARDENWORT_ALLOW_LIVE_E6", "PYTEST_ADDOPTS")
            }
            test_env["TEMP"] = str(root_dir)
            test_env["TMP"] = str(root_dir)
            assert rqg._validate_gate_admission(f"adm:{label}", env=test_env) is None
            col = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-p",
                    "no:cacheprovider",
                    "-c",
                    "pytest-canonical.ini",
                    f"--basetemp={root_dir / 'bt'}",
                    "--collect-only",
                    "-q",
                    "tests/unit/test_grammar_and_validation.py",
                ],
                cwd=str(repo_root),
                env=test_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert col.returncode == 0, (label, col.stdout, col.stderr)

        # Inaccessible child root rejected pre-launch by admission
        locked_root = external_tmp / "locked_temp"
        locked_root.mkdir(exist_ok=True)
        user = os.environ.get("USERNAME", "")
        ic = subprocess.run(["icacls", str(locked_root), "/deny", f"{user}:(RD)"], capture_output=True, text=True)
        assert ic.returncode == 0, ic.stderr
        try:
            adm_bad = rqg._validate_gate_admission(
                "adm:locked", env={"TEMP": str(locked_root), "TMP": str(locked_root)}
            )
            assert adm_bad is not None and not adm_bad.ok
        finally:
            subprocess.run(["icacls", str(locked_root), "/remove:d", user], capture_output=True, text=True)
            if locked_root.exists():
                locked_root.rmdir()
    finally:
        if checkout_tmp.exists():
            shutil.rmtree(checkout_tmp, ignore_errors=True)


# =============================================================================
# Step 7.19 Phase 5 Task 5.8 (G7): Reclassified Boundary/Static Controls
# =============================================================================


def test_secrets_lookup_inline_precedence_fail_fast_and_redaction(tmp_path: Path):
    """Step 7.5 Task 1.1: Inline fixtures win, missing default is empty, explicit missing/malformed fail fast."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # Missing default store returns empty cleanly
    empty_cp = configparser.ConfigParser(interpolation=None)
    assert secrets_store.resolve_secret(empty_cp, "server", "api_key", env={}, home_dir=fake_home) == ""

    # Inline ConfigParser value takes precedence over external secrets.ini
    store_path = secrets_store.ensure_secrets_store(fake_home / ".kardenwort" / "secrets.ini")
    store_path.write_text(
        "[server]\napi_key = ext-server-secret\n[intellifiller]\napi_key = ext-llm-secret\n",
        encoding="utf-8",
    )
    inline_cp = configparser.ConfigParser(interpolation=None)
    inline_cp.read_dict({"server": {"api_key": "inline-fixture-token"}})
    assert (
        secrets_store.resolve_secret(inline_cp, "server", "api_key", env={}, home_dir=fake_home)
        == "inline-fixture-token"
    )
    assert (
        secrets_store.resolve_secret(empty_cp, "server", "api_key", env={}, home_dir=fake_home)
        == "ext-server-secret"
    )

    # Redaction collects inline + external + extra without duplicates
    redacted = secrets_store.collect_redaction_secrets(
        inline_cp,
        extra=("ext-server-secret", "extra-token"),
        env={},
        home_dir=fake_home,
    )
    assert redacted == ("ext-server-secret", "extra-token", "inline-fixture-token", "ext-llm-secret")

    # Missing explicit overrides fail fast
    missing_file = tmp_path / "does-not-exist.ini"
    with pytest.raises(ValueError, match="not found"):
        secrets_store.resolve_secret(
            empty_cp,
            "server",
            "api_key",
            env={"KARDENWORT_SECRETS_FILE": str(missing_file)},
            home_dir=fake_home,
        )
    with pytest.raises(ValueError, match="not found"):
        secrets_store.resolve_secret(
            empty_cp,
            "server",
            "api_key",
            env={"KARDENWORT_HOME": str(tmp_path / "missing-home")},
            home_dir=fake_home,
        )
    bad_cfg_cp = configparser.ConfigParser(interpolation=None)
    bad_cfg_cp.read_dict({"secrets": {"secrets_file": str(missing_file)}})
    with pytest.raises(ValueError, match="not found"):
        secrets_store.resolve_secret(bad_cfg_cp, "server", "api_key", env={}, home_dir=fake_home)

    # Malformed secrets.ini fails fast without leaking secret text in the error message
    raw_secret_marker = "SUPER_SECRET_RAW_TOKEN_9988"
    malformed_path = tmp_path / "malformed.ini"
    malformed_path.write_text(f"not_a_section = {raw_secret_marker}\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        secrets_store.load_secrets_config(
            empty_cp,
            env={"KARDENWORT_SECRETS_FILE": str(malformed_path)},
            home_dir=fake_home,
        )
    assert raw_secret_marker not in str(exc_info.value)


def test_secrets_posix_mode_bitmask_audit(tmp_path: Path, caplog):
    """Step 7.5 Task 1.1: POSIX mode checks flag group/world bits (mode & 0o077) and allow 0o600."""
    target = tmp_path / "secrets.ini"
    target.write_text("[server]\napi_key =\n", encoding="utf-8")

    assert secrets_store.is_unsafe_posix_mode(0o100600) is False
    assert secrets_store.is_unsafe_posix_mode(0o600) is False
    for unsafe_mode in (0o100644, 0o100660, 0o100604, 0o100640, 0o100777):
        assert secrets_store.is_unsafe_posix_mode(unsafe_mode) is True

    assert secrets_store.check_posix_permissions(target, os_name="nt", st_mode=0o100644) is None
    assert secrets_store.check_posix_permissions(target, os_name="posix", st_mode=0o100600) is None

    with caplog.at_level(logging.WARNING, logger=secrets_store.logger.name):
        warn_msg = secrets_store.check_posix_permissions(target, os_name="posix", st_mode=0o100644)
    assert warn_msg is not None and "0o644" in warn_msg
    assert any("0o644" in rec.getMessage() for rec in caplog.records)


def test_secrets_tilde_escape_guard_and_delivery_enrichment_base_dir_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Step 7.6 Task 1.4: Repeated separators after ~ cannot escape home_dir; delivery/enrichment honor base_dir."""
    posix_home = PurePosixPath("/home/alice")
    win_home = PureWindowsPath(r"C:\Users\alice")

    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~//etc/secrets.ini"}, home_dir=posix_home
    ) == PurePosixPath("/home/alice/etc/secrets.ini")
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~///etc/secrets.ini"}, home_dir=posix_home
    ) == PurePosixPath("/home/alice/etc/secrets.ini")
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": r"~\\Windows\secrets.ini"}, home_dir=win_home
    ) == PureWindowsPath(r"C:\Users\alice\Windows\secrets.ini")
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~/\\nested/secrets.ini"}, home_dir=posix_home
    ) == PurePosixPath("/home/alice/nested/secrets.ini")
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~/"}, home_dir=posix_home
    ) == posix_home
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~//"}, home_dir=win_home
    ) == win_home

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    empty_cp = configparser.ConfigParser(interpolation=None)
    for bare_tilde in ("~", "~/", "~//"):
        with pytest.raises(ValueError, match="not a regular file"):
            secrets_store.load_secrets_config(
                empty_cp,
                env={"KARDENWORT_SECRETS_FILE": bare_tilde},
                home_dir=fake_home,
            )

    cfg_dir = tmp_path / "cfg_root"
    cfg_dir.mkdir()
    (cfg_dir / "rel-secrets.ini").write_text(
        "[server]\n"
        "api_key = rel-srv-token\n"
        "[intellifiller]\n"
        "api_key = rel-llm-token\n",
        encoding="utf-8",
    )
    other_cwd = tmp_path / "other_cwd"
    other_cwd.mkdir()
    monkeypatch.delenv("KARDENWORT_SECRETS_FILE", raising=False)
    monkeypatch.delenv("KARDENWORT_HOME", raising=False)
    monkeypatch.chdir(other_cwd)

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "secrets": {"secrets_file": "./rel-secrets.ini"},
            "server": {"host": "127.0.0.1", "port": "18335", "api_key": ""},
            "services": {"intellifiller_server_url": "http://127.0.0.1:8083"},
            "intellifiller": {"model": "demo-model", "api_key": ""},
        }
    )

    stage_req = delivery._build_stage_request(cfg, "20261216204612", {"stage": "done"}, base_dir=cfg_dir)
    assert stage_req.get_header("X-api-token") == "rel-srv-token"
    assert enrichment.provider_options(cfg, base_dir=cfg_dir)["api_key"] == "rel-llm-token"

    seen_api_keys: list[str | None] = []

    def _stub_query(*, rows, api_key=None, **_kwargs):
        seen_api_keys.append(api_key)
        return {
            "status": "success",
            "enriched_rows": [
                {"row_id": row["row_id"], "WordDestination": "дом"} for row in rows
            ],
        }

    batch_patches = enrichment.request_batch(
        [{"row_id": 0, "WordSource": "Haus"}],
        "de_default",
        "de",
        cfg,
        _stub_query,
        base_dir=cfg_dir,
    )
    assert batch_patches == {0: {"WordDestination": "дом"}}

    headers = ["WordSource", "WordDestination", "SentenceSourceIndex", "TokenOrder"]
    rows = [["Haus", "", "1", "0"]]
    selection = reword.RewordSelection(keys=((1, 0),), rows=(0,), visuals=(0,), visual_keys=(((1, 0), 0),))
    _, enriched_rows, _ = enrichment.enrich_rows(
        rows, headers, selection, "de", "de_default", cfg, _stub_query, base_dir=cfg_dir,
    )
    assert enriched_rows[0][1] == "дом"
    assert seen_api_keys == ["rel-llm-token", "rel-llm-token"]

    req_key = enrichment.progressive_request_key(
        [{"row_id": 0, "WordSource": "Haus"}],
        "de_default",
        "de",
        "ru",
        cfg,
        base_dir=cfg_dir,
    )
    assert req_key[0][3] == "rel-llm-token"


def test_split_gap_limit_fail_fast_owner_decision_1a(tmp_path: Path):
    """Step 7.5 Task 1.4 (Decision 1A): Invalid split_gap_limit fails fast; absent/empty defaults to 60."""
    assert desk._coerce_split_gap_limit(None) == 60
    assert desk._coerce_split_gap_limit("") == 60
    assert desk._coerce_split_gap_limit("   ") == 60
    assert desk._coerce_split_gap_limit("0") == 0
    assert desk._coerce_split_gap_limit("15") == 15
    assert desk._coerce_split_gap_limit(42) == 42

    for bad_val in ("abc", "-1", "1.5", -5, True, False, 3.14):
        with pytest.raises(ValueError, match="split_gap_limit"):
            desk._coerce_split_gap_limit(bad_val)

    cp_absent = configparser.ConfigParser(interpolation=None)
    desk._migrate_config(cp_absent)
    assert cp_absent.getint(desk.SEC_SETTINGS, "split_gap_limit") == 60

    cp_empty = configparser.ConfigParser(interpolation=None)
    cp_empty.read_dict({desk.SEC_SETTINGS: {"split_gap_limit": ""}})
    desk._migrate_config(cp_empty)
    assert cp_empty.getint(desk.SEC_SETTINGS, "split_gap_limit") == 60

    for bad_ini in ("abc", "-2", "1.5"):
        cp_bad = configparser.ConfigParser(interpolation=None)
        cp_bad.read_dict({desk.SEC_SETTINGS: {"split_gap_limit": bad_ini}})
        with pytest.raises(ValueError, match="split_gap_limit"):
            desk._migrate_config(cp_bad)

    mapping = tmp_path / "anki-mapping.ini"
    mapping.write_text("", encoding="utf-8")
    ini_file = tmp_path / "bad_gap.ini"
    ini_file.write_text(
        "[settings]\nanki_mapping_file = ./anki-mapping.ini\nsplit_gap_limit = abc\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="split_gap_limit"):
        desk.load_config(ini_file)


def test_run_goldens_cli_mutual_exclusion_and_output_verification(tmp_path: Path):
    """Step 7.8 Task 1.4: Mutually exclusive --isolated/--live-unsafe flags and strict HTML/SQLite golden verifier."""
    import sqlite3
    from profiling import run_goldens

    parser = run_goldens.build_arg_parser()
    assert parser.parse_args([]).live_unsafe is False
    iso_args = parser.parse_args(["--isolated"])
    assert iso_args.isolated is True and iso_args.live_unsafe is False
    live_args = parser.parse_args(["--live-unsafe"])
    assert live_args.live_unsafe is True and live_args.isolated is False
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--isolated", "--live-unsafe"])
    assert exc_info.value.code == 2

    class _SmcStub:
        def get_expected_window_count(self, n: int) -> int:
            return n + 1

    zid = "20261217120001"
    db_path = tmp_path / "golden_check.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE sessions (zid TEXT PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE sentences (session_zid TEXT, sentence_index INTEGER, sentence_destination TEXT)"
        )
        conn.execute("CREATE TABLE words (session_zid TEXT, lemma TEXT, word_destination TEXT)")
        conn.execute("INSERT INTO sessions (zid) VALUES (?)", (zid,))
        conn.execute(
            "INSERT INTO sentences (session_zid, sentence_index, sentence_destination) VALUES (?, 1, 'tr1')",
            (zid,),
        )
        conn.execute(
            "INSERT INTO sentences (session_zid, sentence_index, sentence_destination) VALUES (?, 2, 'tr2')",
            (zid,),
        )
        conn.execute(
            "INSERT INTO words (session_zid, lemma, word_destination) VALUES (?, 'house', 'дом')",
            (zid,),
        )
        conn.commit()
    finally:
        conn.close()

    bootstrap_tag = f'<script id="kardenwort-bootstrap" type="application/json">{{"zid": "{zid}"}}</script>'
    valid_html = f"<!DOCTYPE html><html><body>{bootstrap_tag}<div>{zid}</div></body></html>"
    html_bytes, db_sents, db_words, passed = run_goldens._verify_isolated_golden_output(
        valid_html,
        db_path,
        zid,
        "First sentence.\nSecond sentence.",
        ["s1", "s2"],
        3,
        _SmcStub(),
        spacy_requests=1,
        translation_requests=1,
        expect_text_translations=True,
        expect_word_translations=True,
    )
    assert html_bytes == len(valid_html.encode("utf-8"))
    assert db_sents == 2 and db_words == 1 and passed is True

    # Rejects empty HTML, missing <html>, missing ZID, missing/invalid bootstrap JSON, ZID mismatch
    bad_htmls = (
        "",
        "   ",
        f"<div>{zid}</div>",
        "<html><body>no-id</body></html>",
        f"<html><body><div>{zid}</div></body></html>",
        f'<html><body><script id="kardenwort-bootstrap">{{bad json</script><div>{zid}</div></body></html>',
        (
            '<html><body><script id="kardenwort-bootstrap">'
            f'{{"zid":"99999999999999"}}</script><div>{zid}</div></body></html>'
        ),
    )
    for bad_html in bad_htmls:
        with pytest.raises(AssertionError):
            run_goldens._verify_isolated_golden_output(
                bad_html, db_path, zid, "Hello world.", ["s1", "s2"], 3, _SmcStub()
            )
    # Rejects per-fixture bounds violation, zero twin traffic, window mismatch, missing DB, sentence mismatch
    with pytest.raises(AssertionError, match="outside"):
        run_goldens._verify_isolated_golden_output(
            valid_html,
            db_path,
            zid,
            "Hello world.",
            ["s1", "s2"],
            3,
            _SmcStub(),
            fixture_name="20260807190100-golden.en",
        )
    with pytest.raises(AssertionError, match="SpaCy"):
        run_goldens._verify_isolated_golden_output(
            valid_html, db_path, zid, "Hello world.", ["s1", "s2"], 3, _SmcStub(), spacy_requests=0
        )
    with pytest.raises(AssertionError, match="Translation"):
        run_goldens._verify_isolated_golden_output(
            valid_html,
            db_path,
            zid,
            "Hello world.",
            ["s1", "s2"],
            3,
            _SmcStub(),
            translation_requests=0,
            expect_text_translations=True,
        )
    with pytest.raises(AssertionError):
        run_goldens._verify_isolated_golden_output(
            valid_html, db_path, zid, "Hello world.", ["s1", "s2"], 2, _SmcStub()
        )
    with pytest.raises(AssertionError):
        run_goldens._verify_isolated_golden_output(
            valid_html, tmp_path / "missing.db", zid, "Hello world.", ["s1", "s2"], 3, _SmcStub()
        )
    with pytest.raises(AssertionError):
        run_goldens._verify_isolated_golden_output(
            valid_html, db_path, zid, "Hello world.", ["s1"], 2, _SmcStub()
        )

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE sentences SET sentence_destination = ''")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(AssertionError, match="sentence translations"):
        run_goldens._verify_isolated_golden_output(
            valid_html,
            db_path,
            zid,
            "Hello world.",
            ["s1", "s2"],
            3,
            _SmcStub(),
            expect_text_translations=True,
        )

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM words")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(AssertionError):
        run_goldens._verify_isolated_golden_output(
            valid_html, db_path, zid, "Hello world.", ["s1", "s2"], 3, _SmcStub()
        )


def test_quality_gate_non_silent_skip_failures_and_allow_skip_opt_in(tmp_path: Path):
    """Step 7.8 Task 1.5: Unconfigured holdout, all-skipped E5, missing openspec, and missing clone DB fail."""
    from scripts import run_quality_gate as rqg

    assert rqg.parse_args(["--tier", "holdout"]).allow_skip is False
    assert rqg.parse_args(["--tier", "holdout", "--allow-skip"]).allow_skip is True

    assert rqg._run_holdout(compact=True, allow_skip=False, env={}) == 1
    assert rqg._run_holdout(compact=True, allow_skip=True, env={}) == 0

    missing_db = tmp_path / "missing_live.db"
    assert rqg._run_clone(compact=True, allow_skip=False, live_db_path=missing_db) == 1
    assert rqg._run_clone(compact=True, allow_skip=True, live_db_path=missing_db) == 0

    all_skipped = rqg.StepOutcome("E5", True, 0.5, "10 skipped in 0.50s", details="10 skipped in 0.50s")
    e5_fail = rqg._evaluate_e5_outcome(all_skipped, allow_skip=False)
    assert e5_fail.ok is False and e5_fail.skipped is False
    e5_opt = rqg._evaluate_e5_outcome(all_skipped, allow_skip=True)
    assert e5_opt.ok is True and e5_opt.skipped is True

    # Step 7.13 Task 4.1: partial skips ALSO fail under allow_skip=False across E5, clone, holdout, and E0
    partial_skip = rqg.StepOutcome(
        "clone", True, 0.7, "1 passed, 2 skipped in 0.70s", details="1 passed, 2 skipped in 0.70s"
    )
    partial_fail = rqg._evaluate_skip_sensitive_outcome(partial_skip, allow_skip=False, hint="fix skips")
    assert partial_fail.ok is False and partial_fail.skipped is False
    partial_opt = rqg._evaluate_skip_sensitive_outcome(partial_skip, allow_skip=True, hint="fix skips")
    assert partial_opt.ok is True and partial_opt.skipped is True

    e5_passed = rqg.StepOutcome("E5", True, 1.0, "11 passed in 1.00s", details="11 passed in 1.00s")
    assert rqg._evaluate_e5_outcome(e5_passed, allow_skip=False) == e5_passed

    # Passing _run_subprocess prefers stdout summary over trailing stderr warnings
    assert rqg._select_subprocess_summary(
        "[PASS] isolated goldens (10 fixture(s))",
        "DeprecationWarning: trailing stderr noise",
        ok=True,
        returncode=0,
    ) == "[PASS] isolated goldens (10 fixture(s))"
    assert "fatal stderr" in rqg._select_subprocess_summary("partial stdout", "fatal stderr", ok=False, returncode=1)

    # Auto-discovery of sibling wiki/ when openspec/ exists
    from tests.static import test_docs_and_intent_hygiene as wiki_mod

    vault_like = tmp_path / "vault"
    (vault_like / "openspec").mkdir(parents=True)
    (vault_like / "wiki").mkdir(parents=True)
    (vault_like / "wiki" / "index.md").write_text("---\nokf_version: '0.3'\n---\n", encoding="utf-8")
    assert rqg._discover_wiki_root(vault_like, env={}) == (vault_like / "wiki").resolve()
    assert wiki_mod.resolve_wiki_root(vault_like, env={}) == (vault_like / "wiki").resolve()
    assert wiki_mod.resolve_wiki_root(tmp_path / "no-openspec", env={}) is None

    os_fail = rqg._step_openspec_validate(allow_skip=False, openspec_dir_exists=True, openspec_cmd=None)
    assert os_fail.ok is False and os_fail.skipped is False
    os_opt = rqg._step_openspec_validate(allow_skip=True, openspec_dir_exists=True, openspec_cmd=None)
    assert os_opt.ok is True and os_opt.skipped is True

    assert rqg._resolve_openspec_validate_inputs(
        True, rqg._UNSET, resolve_cmd=lambda: ["openspec"]
    ) == (True, ["openspec"])
    assert rqg._resolve_openspec_validate_inputs(
        True, None, resolve_cmd=lambda: ["openspec"]
    ) == (True, None)


def test_port_allocators_reject_reserved_and_exhausted_ranges(tmp_path: Path):
    """Step 7.9/7.10/7.12: Zero-socket checks for reserved, firewall-protected, exhausted, and mixed twin ports."""
    from http.server import BaseHTTPRequestHandler
    from kardenwort_isolation import OFFLINE_MOCK_PORT
    from profiling import run_goldens
    from tests.browser_test_server import create_browser_test_server
    from tests.fixtures.sidecar_twins import _plan_suite_twin_kwargs
    from tests.live_asset_firewall import LiveAssetPolicy, temporary_firewall_policy

    with pytest.raises(ValueError, match="reserved or protected"):
        create_browser_test_server(BaseHTTPRequestHandler, port=OFFLINE_MOCK_PORT)
    with pytest.raises(ValueError, match="reserved or protected"):
        create_browser_test_server(BaseHTTPRequestHandler, port=28081, excluded_ports={28081})
    with pytest.raises(RuntimeError, match="unblocked ephemeral"):
        create_browser_test_server(BaseHTTPRequestHandler, excluded_ports=range(49152, 65536))
    with pytest.raises(ValueError, match="OFFLINE_MOCK_PORT"):
        run_goldens._bind_isolated_enqueue_server(OFFLINE_MOCK_PORT, frozenset(), "tok")
    with pytest.raises(ValueError, match="live protected port"):
        run_goldens._bind_isolated_enqueue_server(28081, frozenset({28081}), "tok")

    # Step 7.10: create_browser_test_server enforces active firewall protected_ports automatically
    fake_root = tmp_path / "fake-fw-repo"
    fake_root.mkdir()
    (fake_root / "config.ini").write_text(
        "[server]\nport = 18335\n[testing]\nextra_protected_ports = 54321\n",
        encoding="utf-8",
    )
    fake_policy = LiveAssetPolicy.from_repo(fake_root)
    with temporary_firewall_policy(fake_policy):
        with pytest.raises(ValueError, match="reserved or protected"):
            create_browser_test_server(BaseHTTPRequestHandler, port=54321)

    # Step 7.12: mixed ephemeral + explicit twin port planning excludes sibling explicit ports & rejects duplicates
    mixed_plan = _plan_suite_twin_kwargs(
        (
            ("spacy", None, 0),
            ("translation", None, 52101),
            ("intellifiller", None, 0),
            ("ankiconnect", {"port": 52102}, 0),
        ),
        protected_ports=(18335, 8081),
    )
    assert set(mixed_plan["spacy"]["excluded_ports"]) == {18335, 8081, 52101, 52102}
    assert set(mixed_plan["intellifiller"]["excluded_ports"]) == {18335, 8081, 52101, 52102}
    assert mixed_plan["translation"]["port"] == 52101
    assert set(mixed_plan["translation"]["excluded_ports"]) == {18335, 8081, 52102}
    assert mixed_plan["ankiconnect"]["port"] == 52102
    assert set(mixed_plan["ankiconnect"]["excluded_ports"]) == {18335, 8081, 52101}
    with pytest.raises(ValueError, match="collides with twin spacy"):
        _plan_suite_twin_kwargs(
            (
                ("spacy", {"port": 52101}, 0),
                ("translation", None, 52101),
                ("intellifiller", None, 0),
                ("ankiconnect", None, 0),
            ),
            protected_ports=(18335,),
        )


def test_task_1_4_backend_secrets_isolation_and_config_hygiene(tmp_path: Path, monkeypatch):
    """Step 7.13 Task 1.4: blank-line alignment, secrets ~user/explicit, isolation ipaddress/union, backend hygiene."""
    import ast
    import kardenwort_db

    # 1. parse_source_sentences drops blank lines in multi mode even with multi_mode_remove_empty_lines = false
    for decompose in ("false", "true"):
        cp_multi = configparser.ConfigParser(interpolation=None)
        cp_multi.read_dict(
            {
                "settings": {"multi_mode_remove_empty_lines": "false"},
                "sentences_mode": {"multi_mode_decompose": decompose},
            }
        )
        sents, synced_text, _ = desk.parse_source_sentences("A.\n\nB.", "multi", cp_multi)
        assert sents == ["A.", "B."]
        assert synced_text == "A.\nB."

    # 2. kardenwort_secrets rejects ~user/... and marks explicit non-default syntax matching default_path as explicit
    lin_home = PurePosixPath("/home/alice")
    for bad_tilde in ("~bob/secrets.ini", "~alice"):
        cp_tilde = configparser.ConfigParser(interpolation=None)
        cp_tilde.read_dict({"secrets": {"secrets_file": bad_tilde}})
        with pytest.raises(ValueError, match="named-user tilde"):
            secrets_store.resolve_secrets_location(cp_tilde, env={}, home_dir=lin_home)

    cp_abs_default = configparser.ConfigParser(interpolation=None)
    cp_abs_default.read_dict({"secrets": {"secrets_file": "/home/alice/.kardenwort/secrets.ini"}})
    abs_path, abs_explicit = secrets_store.resolve_secrets_location(cp_abs_default, env={}, home_dir=lin_home)
    assert abs_path == PurePosixPath("/home/alice/.kardenwort/secrets.ini")
    assert abs_explicit is True

    missing_explicit_cfg = configparser.ConfigParser(interpolation=None)
    missing_explicit_cfg.read_dict(
        {"secrets": {"secrets_file": str(tmp_path / ".kardenwort" / "secrets.ini")}}
    )
    with pytest.raises(ValueError, match="not found"):
        secrets_store.load_secrets_config(missing_explicit_cfg, env={}, home_dir=tmp_path)

    # 3. kardenwort_isolation ipaddress loopback, schemeless/empty-host rejection, and protected port union
    valid_loopbacks = (
        "localhost",
        "localhost.",
        "127.0.0.1",
        "127.4.5.6",
        "::1",
        "[0:0:0:0:0:0:0:1]",
        "[::ffff:127.0.0.1]",
    )
    for valid_lb in valid_loopbacks:
        assert isolation_cfg._is_loopback_host(valid_lb) is True, valid_lb
    for invalid_lb in ("127.example.com", "[::ffff:192.168.1.1]", "example.com", ""):
        assert isolation_cfg._is_loopback_host(invalid_lb) is False, invalid_lb

    for bad_url in ("127.0.0.1:8081", "localhost:8081", "http://:8081", "http://[]:8081"):
        bad_url_cp = configparser.ConfigParser(interpolation=None)
        bad_url_cp.read_dict({"services": {"spacy_server_url": bad_url}})
        with pytest.raises(ValueError):
            isolation_cfg.derive_protected_ports(bad_url_cp)

    union_cp = configparser.ConfigParser(interpolation=None)
    union_cp.read_dict(
        {
            "server": {"port": "18335"},
            "testing": {"controller_port": "18335"},
        }
    )
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.TestingIsolationConfig.from_config(union_cp, protected_ports={29999})

    # 4. get_deepl_key normalizes str base_dir; run_google_translation does not resolve deepl_key
    dl_cfg = configparser.ConfigParser(interpolation=None)
    dl_cfg.read_dict({"environment": {"deepl_settings_file": "missing-deepl.ini"}})
    assert desk.get_deepl_key(dl_cfg, str(tmp_path)) is None

    deepl_lookups: list[object] = []
    seen_google_kwargs: list[dict[str, object]] = []
    monkeypatch.setattr(desk, "get_deepl_key", lambda *a, **kw: deepl_lookups.append(a) or "SHOULD_NOT_BE_READ")
    ok_google = {"status": "success", "translated_text": "ok", "provider": "google"}
    monkeypatch.setattr(
        desk,
        "query_translation_server",
        lambda *a, **kw: seen_google_kwargs.append(kw) or ok_google,
    )
    g_cfg = configparser.ConfigParser(interpolation=None)
    g_cfg.read_dict({"services": {"translation_server_url": "http://127.0.0.1:18082"}})
    assert str(desk.run_google_translation("Hi", "en", "ru", g_cfg, {"base_dir": str(tmp_path)})) == "ok"
    assert deepl_lookups == []
    assert seen_google_kwargs[0]["deepl_api_key"] is None

    # 5. _fast_path_run_tier3_concurrent collects thread errors via future.result()
    err_exc = desk.TranslationException("rate limited", envelope={"code": "ERR_GOOGLE_RATE_LIMIT"})
    t3_cfg = configparser.ConfigParser(interpolation=None)
    t3_cfg.read_dict({"pipeline": {"failover_strategy": "strict", "lemma_provider_chain": "google"}})
    ctx = desk._LemmaFastPathCtx(
        source="de",
        target="ru",
        config=t3_cfg,
        resolved_paths={},
        zid="20261218201401",
        on_failover=None,
        strategy="strict",
        candidates=["google"],
        active_provider="google",
        prov_tag="live:google",
        visited=set(),
        check_ips=[],
        provider_order=["google"],
        extra_kwargs={},
    )
    monkeypatch.setattr(desk, "_fast_path_try_single_candidate", lambda _c, _l, _p: (False, "", "live:google", err_exc))
    t3_res = desk._fast_path_run_tier3_concurrent(ctx, ["Haus", "Baum"], [])
    assert t3_res.error is err_exc

    # 6. _parse_row_nonneg_int delegates (CC == 1), get_db_logger removed, [secrets] comments cover all 3 sections
    assert desk._parse_row_nonneg_int(["\u00b2"], 0, 7) == 7
    assert desk._parse_row_nonneg_int(["42"], -1, 7) == 7
    assert desk._parse_row_nonneg_int(["42"], 0, 7) == 42
    assert not hasattr(kardenwort_db, "get_db_logger")

    desk_src = Path(desk.__file__).read_text(encoding="utf-8-sig")
    tree = ast.parse(desk_src)
    fn_node = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_parse_row_nonneg_int"
    )
    assert len(fn_node.body) == 1 and isinstance(fn_node.body[0], ast.Return)

    repo_root = Path(desk.__file__).resolve().parent
    for cfg_name in ("config.ini", "config.ini.template"):
        cfg_text = (repo_root / cfg_name).read_text(encoding="utf-8-sig")
        secrets_block = cfg_text.split("[secrets]", 1)[1].split("[services]", 1)[0]
        assert "[server]" in secrets_block and "[deepl]" in secrets_block and "[intellifiller]" in secrets_block


def test_e7_benchmark_and_golden_completeness_scale_cleanup_and_asset_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.14 Tasks 5.1-5.2: Reject missing/invalid metrics, bad scales, incomplete runs and failed cleanup."""
    import math
    import shutil
    import sqlite3

    from profiling import run_goldens
    from scripts import benchmark_release_interactions as bench
    from tests.live_asset_firewall import (
        diff_protected_assets,
        isolate_logging_env,
        snapshot_protected_assets,
    )

    # 1. Non-positive, non-finite, or boolean budget scales fail explicitly.
    valid_min = {
        "browser": [
            {
                "rows": 100,
                "mode": "lookup",
                "python_render_ms": 10.0,
                "page_initialize_ms": 100.0,
                "invariants": {"rows": 100, "no_page_errors": True},
                "operations": {op: {"p95_ms": 5.0} for op in bench.REQUIRED_BROWSER_OPERATIONS},
            },
            {
                "rows": 100,
                "mode": "container",
                "python_render_ms": 12.0,
                "page_initialize_ms": 110.0,
                "invariants": {"rows": 100, "no_page_errors": True},
                "operations": {op: {"p95_ms": 6.0} for op in bench.REQUIRED_BROWSER_OPERATIONS},
            },
        ],
        "storage": [
            {
                "backend": "sqlite",
                "rows": 100,
                "cold": {"p95_ms": 20.0},
                "warm": {"p95_ms": 5.0},
                "two_clients": {"p95_ms": 10.0},
                "eight_clients": {"p95_ms": 15.0},
            },
            {
                "backend": "tsv",
                "rows": 100,
                "cold": {"p95_ms": 25.0},
                "warm": {"p95_ms": 8.0},
                "two_clients": {"p95_ms": 12.0},
                "eight_clients": {"p95_ms": 18.0},
            },
        ],
    }
    assert bench.evaluate_latency_budgets(valid_min, require_complete=True, expected_sizes=[100]) == []
    for bad_scale in (0.0, -1.5, math.nan, math.inf, -math.inf, True):
        with pytest.raises(ValueError, match="budget_scale"):
            bench.evaluate_latency_budgets(valid_min, budget_scale=bad_scale)

    # 2. Missing cases, missing metrics, negative or non-finite durations never default to 0.0.
    empty_violations = bench.evaluate_latency_budgets({"browser": [], "storage": []})
    assert any("missing required browser" in v for v in empty_violations)
    assert any("missing required storage" in v for v in empty_violations)

    missing_metric = {
        "browser": [
            {
                "rows": 100,
                "mode": "lookup",
                "page_initialize_ms": -1.0,
                "operations": {"membership": {"p95_ms": math.nan}},
            }
        ],
        "storage": [{"backend": "sqlite", "rows": 100, "cold": {}, "warm": {"p95_ms": math.inf}}],
    }
    metric_violations = bench.evaluate_latency_budgets(
        missing_metric, require_complete=True, expected_sizes=[100]
    )
    assert any("missing required metric 'python_render_ms'" in v for v in metric_violations)
    assert any("invalid metric 'page_initialize_ms'" in v for v in metric_violations)
    assert any("missing required operation(s)" in v for v in metric_violations)
    assert any("invalid metric 'p95_ms'" in v for v in metric_violations)
    assert any("missing required browser benchmark case: rows=100, mode=container" in v for v in metric_violations)
    assert any("missing required storage benchmark case: backend=tsv, rows=100" in v for v in metric_violations)

    # 3. Golden summary completeness requires all 10 fixtures when unfiltered & rejects invalid elapsed_ms.
    fake_runs = [{"dir": Path("20260807190100-golden.en")}]
    partial_entries = [
        {"fixture": "20260807190100-golden.en", "elapsed_ms": -2.0, "checks_passed": True, "html_bytes": 0}
    ]
    golden_errs = run_goldens._validate_golden_summary_entries(
        fake_runs, partial_entries, require_all_fixtures=True, dry_run=False
    )
    assert any("missing required golden fixture(s)" in e for e in golden_errs)
    assert any("invalid elapsed_ms" in e for e in golden_errs)
    assert any("invalid html_bytes" in e for e in golden_errs)

    # 4. Cleanup verification fails honestly when removal fails instead of ignoring errors.
    victim = tmp_path / "temp-out" / "run-1"
    victim.mkdir(parents=True)
    (victim / "measurements.json").write_text("{}", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(shutil, "rmtree", lambda p: (_ for _ in ()).throw(PermissionError("locked")))
        ok_b, err_b = bench._cleanup_default_temp_dir(victim)
        ok_g, err_g = run_goldens._cleanup_default_temp_dir(victim)
    assert ok_b is False and "PermissionError" in (err_b or "")
    assert ok_g is False and "PermissionError" in (err_g or "")
    assert bench._cleanup_default_temp_dir(victim) == (True, None)
    assert not victim.exists()

    # 5. Logging env isolation clears SSLKEYLOGFILE and redirects CHROME_LOG_FILE to owned directory.
    iso_env, chrome_log = isolate_logging_env(
        tmp_path / "owned-logs", base_env={"SSLKEYLOGFILE": "C:/leaked/tls.log", "OTHER": "1"}
    )
    assert "SSLKEYLOGFILE" not in iso_env
    assert iso_env["CHROME_LOG_FILE"] == str(chrome_log)
    assert chrome_log.parent == (tmp_path / "owned-logs").resolve()

    # 6. Owned reproduction of log-append and SQLite WAL/SHM sidecar observation without touching secrets.
    fake_repo = tmp_path / "owned-repo"
    (fake_repo / "data").mkdir(parents=True)
    (fake_repo / "results").mkdir()
    (fake_repo / "favorites").mkdir()
    (fake_repo / "config.ini").write_text(
        "[storage]\nsqlite_db_path = data/owned.db\n[settings]\nanki_mapping_file = anki-mapping.ini\n",
        encoding="utf-8",
    )
    (fake_repo / "anki-mapping.ini").write_text("[fields]\nWordSource\n", encoding="utf-8")
    (fake_repo / "debug.log").write_text("line1\n", encoding="utf-8")
    owned_db = fake_repo / "data" / "owned.db"
    c = sqlite3.connect(str(owned_db))
    c.execute("PRAGMA journal_mode=WAL;")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY);")
    c.commit()
    c.close()

    snap_before = snapshot_protected_assets(fake_repo)
    assert "secrets" not in " ".join(snap_before.keys())
    # Reproducing 153-byte log append + WAL-mode mode=ro reader sidecar observation on owned copy.
    (fake_repo / "debug.log").write_text("line1\n[owned-repro] appended line\n", encoding="utf-8")
    ro_conn = sqlite3.connect(f"{owned_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        ro_conn.execute("SELECT COUNT(*) FROM t;").fetchone()
        snap_during = snapshot_protected_assets(fake_repo)
    finally:
        ro_conn.close()
    deltas = diff_protected_assets(snap_before, snap_during)
    delta_classes = {d["key"]: d["class"] for d in deltas}
    assert delta_classes.get("debug.log") == "log"
    assert snap_during["db_main"]["sha256"] == snap_before["db_main"]["sha256"]
    assert "db_shm" in delta_classes or "db_wal" in delta_classes


def test_entropy_scanner_and_shared_gate_outcome_accounting_negative_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Step 7.14 Tasks 5.3 & 5.5: Exact entropy identities (>50 items, swaps, stale, scan errors) & mandatory tiers."""
    from scripts import run_quality_gate as rqg

    # 1. Entropy: swapped identity at constant count MUST fail naming BOTH unexpected and stale.
    reviewed = {
        "dupA: a.js, b.js": {"evidence": "caller A", "reason": "distinct contracts"},
        "dupB: a.js, b.js": {"evidence": "caller B", "reason": "distinct contracts"},
    }
    swapped_out = rqg._evaluate_entropy_category(
        "entropy:js_duplicates",
        ["dupA: a.js, b.js", "dupC: a.js, b.js"],
        reviewed,
        elapsed=0.01,
        evidence_ref="scripts/entropy_dispositions.json",
    )
    assert swapped_out.ok is False
    assert "UNEXPECTED: dupC: a.js, b.js" in swapped_out.details
    assert "STALE: dupB: a.js, b.js" in swapped_out.details

    # 2. Entropy: >50 unexpected items MUST ALL appear in compact output (zero 50-item truncation).
    many_items = [f"dup_{i:03d}: a.js, b.js" for i in range(65)]
    many_out = rqg._evaluate_entropy_category(
        "entropy:js_duplicates",
        many_items,
        {},
        elapsed=0.01,
        evidence_ref="scripts/entropy_dispositions.json",
    )
    assert many_out.ok is False
    rqg._print_outcome(many_out, compact=True)
    printed_many = capsys.readouterr().out
    assert "UNEXPECTED: dup_000: a.js, b.js" in printed_many
    assert "UNEXPECTED: dup_064: a.js, b.js" in printed_many

    # 3. Entropy: wildcard or blank evidence/reason dispositions MUST fail explicitly.
    bad_disp = {
        "dup*: a.js, b.js": {"evidence": "x", "reason": "y"},
        "dupEmpty: a.js, b.js": {"evidence": "", "reason": "missing evidence"},
    }
    invalid_out = rqg._evaluate_entropy_category(
        "entropy:js_duplicates",
        [],
        bad_disp,
        elapsed=0.01,
        evidence_ref="scripts/entropy_dispositions.json",
    )
    assert invalid_out.ok is False
    assert "INVALID: wildcard forbidden" in invalid_out.details
    assert "INVALID: disposition 'dupEmpty: a.js, b.js' missing non-empty evidence or reason" in invalid_out.details

    # 4. Entropy: missing JS roots or missing dispositions file produces explicit SCAN_ERROR failure.
    empty_repo = tmp_path / "empty-entropy-repo"
    empty_repo.mkdir()
    assert rqg._run_entropy(compact=True, repo_root=empty_repo, dispositions_path=tmp_path / "nope.json") == 1
    scan_out = capsys.readouterr().out
    assert "SCAN_ERROR:" in scan_out

    # 5. Shared mandatory outcome accounting across E0 static, E1-E5, canonical, clone, holdout.
    for tier in ("pytest:static", "E1", "E2", "E3", "E4", "E5", "canonical:pytest", "clone", "holdout"):
        # Partial skip fails by default; diagnostic --allow-skip marks skipped & non-certifying.
        part = rqg.StepOutcome(tier, True, 0.2, "3 passed, 1 skipped in 0.20s", details="3 passed, 1 skipped in 0.20s")
        assert rqg._evaluate_mandatory_pytest_outcome(part, allow_skip=False, hint="fix").ok is False
        opt = rqg._evaluate_mandatory_pytest_outcome(part, allow_skip=True, hint="fix")
        assert opt.ok is True and opt.skipped is True and "non-certifying" in opt.summary

        # Full skip fails by default.
        full = rqg.StepOutcome(tier, True, 0.2, "4 skipped in 0.20s", details="4 skipped in 0.20s")
        assert rqg._evaluate_mandatory_pytest_outcome(full, allow_skip=False, hint="fix").ok is False

        # Missing/malformed summary ALWAYS fails, even with allow_skip=True.
        malformed = rqg.StepOutcome(tier, True, 0.2, "all good", details="no pytest summary here")
        assert rqg._evaluate_mandatory_pytest_outcome(malformed, allow_skip=False, hint="fix").ok is False
        assert rqg._evaluate_mandatory_pytest_outcome(malformed, allow_skip=True, hint="fix").ok is False

        # Deselected-only (0 passed) ALWAYS fails, even with allow_skip=True.
        desel_zero = rqg.StepOutcome(tier, True, 0.1, "12 deselected in 0.10s", details="12 deselected in 0.10s")
        assert rqg._evaluate_mandatory_pytest_outcome(desel_zero, allow_skip=False, hint="fix").ok is False
        assert rqg._evaluate_mandatory_pytest_outcome(desel_zero, allow_skip=True, hint="fix").ok is False

        # Intentional marker deselection WITH executed passing cases passes cleanly.
        desel_ok = rqg.StepOutcome(
            tier, True, 0.5, "10 passed, 50 deselected in 0.50s", details="10 passed, 50 deselected in 0.50s"
        )
        assert rqg._evaluate_mandatory_pytest_outcome(
            desel_ok, allow_skip=False, hint="fix", expected_deselected=50
        ).ok is True

        # Failing subprocess NEVER erased by allow_skip=True.
        failed_proc = rqg.StepOutcome(
            tier, False, 0.4, "1 failed, 2 skipped in 0.40s", details="FAILED test_x\n1 failed, 2 skipped in 0.40s"
        )
        assert rqg._evaluate_mandatory_pytest_outcome(failed_proc, allow_skip=True, hint="fix").ok is False

    # 6. _dispatch_tier enforces mandatory accounting on E1-E4 and canonical:pytest too.
    import json

    def _fake_tier_subprocess(name, cmd, **kwargs):
        if "--kw-gate-report" not in cmd:
            return rqg.StepOutcome(
                name, True, 0.1, "5 passed, 1 skipped in 0.10s", details="5 passed, 1 skipped in 0.10s"
            )
        report_path = Path(cmd[cmd.index("--kw-gate-report") + 1])
        run_id = cmd[cmd.index("--kw-gate-run-id") + 1]
        mode = cmd[cmd.index("--kw-gate-mode") + 1]
        inv = rqg._load_reviewed_inventory()
        base_name = name.removesuffix(":discover")
        tier_key = {"E1": "unit", "E2": "e2", "E3": "integration", "E4": "e2e"}.get(base_name, "unit")
        selected = list(inv["populations"].get(tier_key, []))
        deselected = list(inv["deselected_by_tier"].get(base_name, []))
        runtime_origin = {
            "python_executable": str(Path(sys.executable).resolve()),
            "python_version": "3.13.0",
            "cwd": str(rqg.REPO_ROOT),
            "repo_root": str(rqg.REPO_ROOT),
        }
        if mode == "collect":
            all_ids = selected + deselected
            payload = {
                "schema_version": 1,
                "run_id": run_id,
                "mode": "collect",
                "finalized": True,
                "started_at": "2026-12-24T00:00:00+00:00",
                "finished_at": "2026-12-24T00:00:00+00:00",
                "session_duration_s": 0.05,
                "exitstatus": 0,
                "runtime_origin": runtime_origin,
                "collection_errors": [],
                "internal_errors": [],
                "collected_files": sorted({nid.split("::", 1)[0] for nid in all_ids}),
                "selected": all_ids,
                "deselected": [],
                "item_markers": inv.get("item_markers", {}),
                "phases": {},
                "summary": {
                    "selected": len(all_ids),
                    "deselected": 0,
                    "passed": 0,
                    "skipped": 0,
                    "failed": 0,
                    "errors": 0,
                    "xfailed": 0,
                    "xpassed": 0,
                },
                "e1_purity_enforced": False,
                "e1_purity_violations": [],
            }
            report_path.write_text(json.dumps(payload), encoding="utf-8")
            return rqg.StepOutcome(name, True, 0.05, f"{len(all_ids)} tests collected", details="")
        phases = {
            nid: {
                "setup": ["passed"],
                "call": ["skipped" if idx == len(selected) - 1 else "passed"],
                "teardown": ["passed"],
            }
            for idx, nid in enumerate(selected)
        }
        n_pass = max(0, len(selected) - 1)
        payload = {
            "schema_version": 1,
            "run_id": run_id,
            "mode": "execute",
            "finalized": True,
            "started_at": "2026-12-24T00:00:00+00:00",
            "finished_at": "2026-12-24T00:00:01+00:00",
            "session_duration_s": 0.1,
            "exitstatus": 0,
            "runtime_origin": runtime_origin,
            "collection_errors": [],
            "internal_errors": [],
            "collected_files": sorted({nid.split("::", 1)[0] for nid in selected + deselected}),
            "selected": selected,
            "deselected": deselected,
            "item_markers": {nid: inv.get("item_markers", {}).get(nid, []) for nid in selected},
            "phases": phases,
            "summary": {
                "selected": len(selected),
                "deselected": len(deselected),
                "passed": n_pass,
                "skipped": 1 if selected else 0,
                "failed": 0,
                "errors": 0,
                "xfailed": 0,
                "xpassed": 0,
            },
            "e1_purity_enforced": base_name == "E1",
            "e1_purity_violations": [],
        }
        report_path.write_text(json.dumps(payload), encoding="utf-8")
        desel_part = f", {len(deselected)} deselected" if deselected else ""
        summary = f"{n_pass} passed, 1 skipped{desel_part} in 0.10s"
        return rqg.StepOutcome(name, True, 0.1, summary, details=summary)

    monkeypatch.setattr(rqg, "_run_subprocess", _fake_tier_subprocess)
    for mandatory_tier in ("E1", "E2", "E3", "E4"):
        assert rqg._dispatch_tier(mandatory_tier, compact=True, allow_skip=False) == 1
        assert rqg._dispatch_tier(mandatory_tier, compact=True, allow_skip=True) == 0

    # 7. E7 rejects diagnostic non-certifying opt-outs even if exit code was 0.
    non_cert_e7 = rqg.StepOutcome(
        "E7:benchmarks",
        True,
        1.0,
        "[PASS] benchmark diagnostic run (non-certifying: --no-enforce-budgets)",
        details="[PASS] benchmark diagnostic run (non-certifying: --no-enforce-budgets)",
    )
    assert rqg._evaluate_e7_step_outcome(non_cert_e7).ok is False

    # 8. Optional linters remain reported separately as skipped without failing E0.
    monkeypatch.setattr(rqg.shutil, "which", lambda tool: None)
    opt_outcomes = rqg._step_optional_modern_linters()
    assert len(opt_outcomes) == 1
    assert opt_outcomes[0].name == "optional:linters" and opt_outcomes[0].ok is True and opt_outcomes[0].skipped is True


def test_narrow_exception_cleanup_and_primary_error_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """Step 7.14 Task 5.4: Narrow cleanup preserves primary errors, re-raises PermissionError & logs bad cfg."""
    import configparser
    import logging
    import os

    import kardenwort_controller as ctrl
    import kardenwort_desk as desk

    # 1. file_lock preserves primary exception even if lock-file removal raises OSError during cleanup.
    target = tmp_path / "locked.tsv"
    target.write_text("x\n", encoding="utf-8")
    real_remove = os.remove

    def _fail_lock_remove(path):
        if str(path).endswith(".lock"):
            raise OSError("simulated locked unlink failure")
        return real_remove(path)

    with monkeypatch.context() as mp:
        mp.setattr(os, "remove", _fail_lock_remove)
        with pytest.raises(RuntimeError, match="primary body error"):
            with desk.file_lock(target):
                raise RuntimeError("primary body error")

    # 2. get_deepl_key propagates PermissionError instead of swallowing it across encoding retries.
    settings_file = tmp_path / "deepl-settings.ini"
    settings_file.write_text("[Security]\nSecretsPath = sec.ini\n", encoding="utf-8")
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict({"environment": {"deepl_settings_file": str(settings_file)}})
    with monkeypatch.context() as mp:
        mp.setattr(
            configparser.ConfigParser,
            "read",
            lambda self, filenames, encoding=None: (_ for _ in ()).throw(PermissionError("firewall blocked secrets")),
        )
        with pytest.raises(PermissionError, match="firewall blocked secrets"):
            desk.get_deepl_key(cfg, tmp_path)

    # 3. ProcessSupervisor.probe_health propagates PermissionError instead of silently returning False.
    sup_cfg = configparser.ConfigParser(interpolation=None)
    sup_cfg.read_dict({"services": {"translation_server_url": "http://127.0.0.1:59123"}})
    sup = ctrl.ProcessSupervisor(sup_cfg, {}, enabled=False)
    try:
        svc = sup.services["translation"]
        with monkeypatch.context() as mp:
            mp.setattr(
                ctrl.urllib.request,
                "urlopen",
                lambda *a, **kw: (_ for _ in ()).throw(PermissionError("firewall blocked port")),
            )
            with pytest.raises(PermissionError, match="firewall blocked port"):
                sup.probe_health(svc, timeout=0.1)
    finally:
        sup.job.close()

    # 4. SentencesModeConfig.from_config logs a warning on malformed config instead of silent pass.
    bad_cfg = configparser.ConfigParser(interpolation=None)
    bad_cfg.read_dict({"sentences_mode": {"enabled": "not-a-boolean"}})
    with caplog.at_level(logging.WARNING, logger="kardenwort_desk"):
        smc = desk.SentencesModeConfig.from_config(bad_cfg)
    assert smc.enabled is False
    assert any("sentences_mode" in rec.getMessage() for rec in caplog.records)

    # 5. TeeLogger.__del__ cleanly handles OSError during finalizer without bare except.
    from profiling import analyze_traces

    class _BadStream:
        closed = False

        def close(self):
            raise OSError("already closed handle")

    tee = analyze_traces.TeeLogger.__new__(analyze_traces.TeeLogger)
    tee.file = _BadStream()
    tee.__del__()


def test_audit_20261220000416_r1_r2_r3_r4_pure_contracts():
    """Audit 20261220000416 (R1-R4): Pure regression controls for 92-col mapping, targets, soft-delete, and typing."""
    import json
    import subprocess
    import kardenwort_admin_contracts as ac
    import kardenwort_tsv_contracts as tc

    # R1: Real tracked 92-column anki-mapping.ini keeps SentenceDestination and SentenceDestination2 distinct
    mapping_path = Path(__file__).resolve().parents[2] / "anki-mapping.ini"
    mapping = desk.load_anki_mapping(mapping_path)
    headers = list(mapping["fields"])
    assert len(headers) == 92
    assert "SentenceDestination" in headers and "SentenceDestination2" in headers
    assert mapping["desk_columns"]["SentenceDestination2"] == "sentence_destination"
    role_fields = desk.get_role_fields(mapping, headers)
    assert role_fields["sentence_destination"] == "SentenceDestination2"
    tc.validate_tsv_headers_and_rows(headers, [[""] * len(headers)], role_fields=role_fields)

    for bad_headers, bad_roles in (
        (["SentenceDestination", "sentencedestination"], {}),
        (["WordSource", "lemma"], {}),
        (["SentenceDestination", "CustomSentDest"], {"sentence_destination": "CustomSentDest"}),
        (["WordSource", "CustomLemma"], {"lemma": "CustomLemma"}),
    ):
        with pytest.raises(tc.TsvContractError) as col_err:
            tc.validate_tsv_headers_and_rows(bad_headers, [[""] * len(bad_headers)], role_fields=bad_roles)
        assert col_err.value.error_code == "INVALID_PAYLOAD"

    # R2: UpdateOperation.targets(work) returns strictly {text, lemmas} with no extra keys
    node_script = (
        "const fs=require('fs'),vm=require('vm'),ctx={window:{},console:console};"
        "vm.runInNewContext(fs.readFileSync('web/js/features/update.js','utf8'),ctx);"
        "const res=ctx.window.UpdateOperation.targets(JSON.parse(process.argv[1]));"
        "process.stdout.write(JSON.stringify({keys:Object.keys(res),value:res}));"
    )
    target_cases = [
        (None, {"text": False, "lemmas": []}),
        (
            {
                "text": {"state": "unknown", "sentence_indices": [1], "buckets": {"unknown": [1]}},
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "unknown"}],
            },
            {"text": False, "lemmas": []},
        ),
        (
            {
                "text": {"state": "failed", "sentence_indices": [1]},
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "Haus"}],
            },
            {
                "text": True,
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "Haus"}],
            },
        ),
    ]
    for work_input, expected_val in target_cases:
        proc = subprocess.run(
            ["node", "-e", node_script, json.dumps(work_input)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        parsed = json.loads(proc.stdout)
        assert parsed["keys"] == ["text", "lemmas"], parsed
        assert parsed["value"] == expected_val, parsed

    # R3: Pure transactional soft-delete planner validates ancestors, cycles, dangling refs, and depth
    healthy = {1: None, 2: 1, 3: 2, 4: None}
    assert ac.plan_and_validate_project_soft_delete(healthy, 1) == (1, 2, 3)
    assert ac.plan_and_validate_project_soft_delete(healthy, 999) == ()

    chain_100 = {i: (None if i == 1 else i - 1) for i in range(1, 102)}
    assert ac.plan_and_validate_project_soft_delete(chain_100, 1) == tuple(range(1, 102))

    chain_101 = {i: (None if i == 1 else i - 1) for i in range(1, 103)}
    for bad_graph, target_id in (
        ({6: 7, 7: 6}, 6),
        ({5: 5}, 5),
        ({6: 7, 7: 6, 8: 7}, 8),
        ({10: 99}, 10),
        (chain_101, 1),
        (chain_101, 102),
    ):
        with pytest.raises(ac.AdminContractError) as sd_err:
            ac.plan_and_validate_project_soft_delete(bad_graph, target_id)
        assert sd_err.value.error_code == "INVALID_STATE"

    # R4: Strict optional string validation and dual query/body filename reconciliation
    assert tc.validate_optional_string_param(None, field_name="x") is None
    assert tc.validate_optional_string_param("  de  ", field_name="x") == "de"
    assert tc.validate_optional_string_param("   ", field_name="x") is None
    for bad_str in (123, True, False, 0, [], {}):
        with pytest.raises(tc.TsvContractError) as str_err:
            tc.validate_optional_string_param(bad_str, field_name="filename")
        assert str_err.value.error_code == "INVALID_PAYLOAD"

    with pytest.raises(tc.TsvContractError) as conflict_err:
        tc.resolve_import_identity(
            query_filename="20261219199901-a.de.tsv",
            body_filename="20261219199902-b.de.tsv",
        )
    assert conflict_err.value.error_code == "INVALID_PAYLOAD"
    assert tc.resolve_import_identity(
        query_filename="20261219199901-a.de.tsv",
        body_filename="20261219199901-b.de.tsv",
    ) == ("20261219199901", True)
    assert tc.resolve_import_identity(
        query_filename="20261219199901-a.de.tsv",
        body_filename="unnumbered.de.tsv",
    ) == ("20261219199901", True)
    for bad_kw in ({"body_filename": 123}, {"filename": True}):
        with pytest.raises(tc.TsvContractError) as kw_err:
            tc.resolve_import_identity(**bad_kw)
        assert kw_err.value.error_code == "INVALID_PAYLOAD"


def test_audit_20261220000416_r5_dead_code_and_strict_utf8_delegation(tmp_path: Path):
    """Audit 20261220000416 R5: Dead TSV helpers removed and strict UTF-8 delegated to tsv_contracts."""
    import ast

    desk_path = Path(__file__).resolve().parents[2] / "kardenwort_desk.py"
    desk_tree = ast.parse(desk_path.read_text(encoding="utf-8-sig"))
    func_names = {
        node.name
        for node in ast.walk(desk_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for dead_name in (
        "_is_translation_sidecar_txt",
        "_resolve_tsv_sentence_index",
        "_build_tsv_sentence_record",
    ):
        assert dead_name not in func_names
        assert not hasattr(desk, dead_name)

    called_attrs = {
        node.func.attr
        for node in ast.walk(desk_tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "validate_companion_source_text" in called_attrs
    assert "decode_strict_utf8" in called_attrs

    bad_txt = tmp_path / "bad.txt"
    bad_txt.write_bytes(b"prefix \xff\xfe")
    with pytest.raises(desk.StructuredError) as txt_err:
        desk._read_validated_companion_source(bad_txt, has_nonempty_sentences=True)
    assert txt_err.value.error_code == desk.ErrorCode.INVALID_STATE
    assert "byte offset" in str(txt_err.value)

    empty_txt = tmp_path / "empty.txt"
    empty_txt.write_bytes(b"   \n")
    with pytest.raises(desk.StructuredError) as empty_err:
        desk._read_validated_companion_source(empty_txt, has_nonempty_sentences=True)
    assert empty_err.value.error_code == desk.ErrorCode.INVALID_STATE

    bad_tsv = tmp_path / "bad.tsv"
    bad_tsv.write_bytes(b"WordSource\n\xff\xfe\n")
    with pytest.raises(desk.StructuredError) as tsv_err:
        desk.TsvStorageAdapter().load_tsv_rows(bad_tsv)
    assert tsv_err.value.error_code == desk.ErrorCode.INVALID_STATE
    assert "byte offset" in str(tsv_err.value)


def test_audit_20261220000416_r6_network_probe_and_script_hygiene(monkeypatch: pytest.MonkeyPatch):
    """Audit 20261220000416 R6: Context-managed sockets, PermissionError propagation, and script hygiene."""
    import ast

    repo_root = Path(__file__).resolve().parents[2]
    events: dict[str, int] = {"entered": 0, "exited": 0}
    behavior: dict[str, BaseException | None] = {"error": None}

    class _FakeSocket:
        def __init__(self, *_args, **_kwargs):
            self.timeout = None

        def __enter__(self):
            events["entered"] += 1
            return self

        def __exit__(self, _exc_type, _exc, _tb):
            events["exited"] += 1
            return False

        def settimeout(self, val):
            self.timeout = val

        def connect(self, _addr):
            err = behavior["error"]
            if err is not None:
                raise err

    monkeypatch.setattr(desk.socket, "socket", _FakeSocket)

    for err, expected in (
        (None, True),
        (OSError("unreachable"), False),
        (ValueError("bad port"), False),
    ):
        events["entered"] = 0
        events["exited"] = 0
        behavior["error"] = err
        assert desk.is_network_online_multi(["127.0.0.1"], port=53, timeout=0.1) is expected
        assert events == {"entered": 1, "exited": 1}

    events["entered"] = 0
    events["exited"] = 0
    behavior["error"] = PermissionError("firewall blocked")
    with pytest.raises(PermissionError, match="firewall blocked"):
        desk.is_network_online_multi(["127.0.0.1"], port=53, timeout=0.1)
    assert events == {"entered": 1, "exited": 1}

    boundary_src = (repo_root / "scripts" / "run_release_boundary_contracts.py").read_text(encoding="utf-8")
    assert "U:/voothi/20240411110510-autohotkey" not in boundary_src
    assert (
        "os.environ.get('KARDENWORT_NATIVE_REPO', str(ROOT.parent / '20240411110510-autohotkey'))"
        in boundary_src
    )

    cleanup_tree = ast.parse(
        (repo_root / "scripts" / "cleanup_blended_translations.py").read_text(encoding="utf-8")
    )
    broad_handlers = [
        node.lineno
        for node in ast.walk(cleanup_tree)
        if isinstance(node, ast.ExceptHandler)
        and (
            node.type is None
            or (isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"))
        )
    ]
    assert broad_handlers == []


def test_phase1_quality_gate_exact_population_and_terminal_report_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Step 7.15 Task 1.5: Reject deselection, xfail, xpass, swaps, dupes, stale reports, env narrowing, timeout."""
    import json
    import sys

    from scripts import run_quality_gate as rqg

    assert hasattr(rqg, "_verify_tier_execution_report")
    assert hasattr(rqg, "_verify_discovered_against_inventory")
    assert hasattr(rqg, "_validate_caller_pytest_env")

    # 1. Direct summary evaluator rejects xfail, xpass, and unexpected deselection even with allow_skip=True
    for bad_summary in (
        "1 passed, 637 xfailed in 0.50s",
        "1 passed, 637 xpassed in 0.50s",
        "1 passed, 637 deselected in 0.50s",
        "10 passed, 49 deselected in 0.50s",
    ):
        outcome = rqg.StepOutcome("E1", True, 0.5, bad_summary, details=bad_summary)
        expected_desel = 50 if "49 deselected" in bad_summary else 0
        assert rqg._evaluate_mandatory_pytest_outcome(
            outcome, allow_skip=False, hint="fix", expected_deselected=expected_desel
        ).ok is False
        assert rqg._evaluate_mandatory_pytest_outcome(
            outcome, allow_skip=True, hint="fix", expected_deselected=expected_desel
        ).ok is False

    ok_desel = rqg.StepOutcome("E1", True, 0.5, "10 passed, 50 deselected in 0.50s", details="10 passed, 50 deselected")
    assert rqg._evaluate_mandatory_pytest_outcome(
        ok_desel, allow_skip=False, hint="fix", expected_deselected=50
    ).ok is True

    # 2. Machine-readable report verifier negative controls
    def _write_report(name: str, payload: dict) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _base_report(run_id: str = "run-ok", selected=None, deselected=None, phases=None, **overrides) -> dict:
        sel = list(selected if selected is not None else ["tests/a.py::test_1", "tests/a.py::test_2"])
        des = list(deselected if deselected is not None else ["tests/b.py::test_clone"])
        ph = (
            phases
            if phases is not None
            else {nid: {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]} for nid in sel}
        )
        n_pass = sum(
            1
            for node_ph in ph.values()
            if node_ph.get("setup") == ["passed"]
            and node_ph.get("call") == ["passed"]
            and node_ph.get("teardown") == ["passed"]
        )
        n_skip = sum(
            1
            for node_ph in ph.values()
            if "skipped" in (node_ph.get("setup") or []) or "skipped" in (node_ph.get("call") or [])
        )
        data = {
            "schema_version": 1,
            "run_id": run_id,
            "mode": "execute",
            "finalized": True,
            "started_at": "2026-12-24T00:00:00+00:00",
            "finished_at": "2026-12-24T00:00:01+00:00",
            "session_duration_s": 0.2,
            "exitstatus": 0,
            "runtime_origin": {
                "python_executable": str(Path(sys.executable).resolve()),
                "python_version": "3.13.0",
                "cwd": str(rqg.REPO_ROOT),
                "repo_root": str(rqg.REPO_ROOT),
            },
            "collection_errors": [],
            "internal_errors": [],
            "collected_files": sorted({nid.split("::", 1)[0] for nid in sel + des}),
            "selected": sel,
            "deselected": des,
            "item_markers": {nid: ["integration"] for nid in sel},
            "phases": ph,
            "summary": {
                "selected": len(sel),
                "deselected": len(des),
                "passed": n_pass,
                "skipped": n_skip,
                "failed": 0,
                "errors": 0,
                "xfailed": 0,
                "xpassed": 0,
            },
            "e1_purity_enforced": False,
            "e1_purity_violations": [],
        }
        data.update(overrides)
        return data

    exp_sel = ["tests/a.py::test_1", "tests/a.py::test_2"]
    exp_desel = ["tests/b.py::test_clone"]
    ok_proc = rqg.StepOutcome(
        "E3", True, 0.2, "2 passed, 1 deselected in 0.20s", details="2 passed, 1 deselected in 0.20s"
    )
    good = rqg._verify_tier_execution_report(
        "E3",
        _write_report("good.json", _base_report()),
        "run-ok",
        exp_sel,
        exp_desel,
        allow_skip=False,
        hint="fix",
        elapsed=0.2,
        proc_outcome=ok_proc,
    )
    assert good.ok is True and good.certifying is True and good.skipped is False

    bad_reports = [
        ("stale_id", _base_report(run_id="old-run"), "run-ok"),
        ("unfinalized", _base_report(finalized=False), "run-ok"),
        ("wrong_mode", _base_report(mode="collect"), "run-ok"),
        ("collection_err", _base_report(collection_errors=["tests/a.py: SyntaxError"]), "run-ok"),
        (
            "unexpected_desel",
            _base_report(
                selected=["tests/a.py::test_1"],
                deselected=["tests/b.py::test_clone", "tests/a.py::test_2"],
                phases={"tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]}},
            ),
            "run-ok",
        ),
        (
            "dup_selected",
            _base_report(selected=["tests/a.py::test_1", "tests/a.py::test_1", "tests/a.py::test_2"]),
            "run-ok",
        ),
        (
            "swapped_id",
            _base_report(
                selected=["tests/a.py::test_1", "tests/a.py::test_other"],
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_other": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                },
            ),
            "run-ok",
        ),
        (
            "xfail_report",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["xfail"], "teardown": ["passed"]},
                }
            ),
            "run-ok",
        ),
        (
            "xpass_report",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["xpass"], "teardown": ["passed"]},
                }
            ),
            "run-ok",
        ),
        (
            "missing_teardown",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["passed"]},
                }
            ),
            "run-ok",
        ),
        (
            "teardown_failed",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["passed"], "teardown": ["failed"]},
                }
            ),
            "run-ok",
        ),
    ]
    for label, payload, expected_id in bad_reports:
        res_strict = rqg._verify_tier_execution_report(
            "E3",
            _write_report(f"{label}.json", payload),
            expected_id,
            exp_sel,
            exp_desel,
            allow_skip=False,
            hint="fix",
            elapsed=0.2,
            proc_outcome=ok_proc,
        )
        res_opt = rqg._verify_tier_execution_report(
            "E3",
            tmp_path / f"{label}.json",
            expected_id,
            exp_sel,
            exp_desel,
            allow_skip=True,
            hint="fix",
            elapsed=0.2,
            proc_outcome=ok_proc,
        )
        assert res_strict.ok is False, f"{label} unexpectedly passed strict"
        assert res_opt.ok is False, f"{label} unexpectedly passed with allow_skip=True"

    # Skip report fails strictly and passes ONLY as non-certifying with allow_skip=True
    skip_proc = rqg.StepOutcome(
        "E3", True, 0.2, "1 passed, 1 skipped, 1 deselected in 0.20s", details="1 passed, 1 skipped, 1 deselected"
    )
    skip_path = _write_report(
        "skip.json",
        _base_report(
            phases={
                "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                "tests/a.py::test_2": {"setup": ["passed"], "call": ["skipped"], "teardown": ["passed"]},
            }
        ),
    )
    assert rqg._verify_tier_execution_report(
        "E3", skip_path, "run-ok", exp_sel, exp_desel, allow_skip=False, hint="fix", elapsed=0.2, proc_outcome=skip_proc
    ).ok is False
    skip_opt = rqg._verify_tier_execution_report(
        "E3", skip_path, "run-ok", exp_sel, exp_desel, allow_skip=True, hint="fix", elapsed=0.2, proc_outcome=skip_proc
    )
    assert skip_opt.ok is True and skip_opt.skipped is True and skip_opt.certifying is False
    assert "non-certifying" in skip_opt.summary

    # 3. Reviewed inventory comparison enforces exact equality (missing, extra, dupes, swaps, re-marked, private paths)
    assert rqg._verify_discovered_against_inventory(
        "E1", ["t::a", "t::b"], ["t::a", "t::c"]
    )[0] is False
    # Superseded Step 7.15 assertion (Step 7.16 echeloned-quality-gate): unreviewed additions must fail.
    ok_add, add_err = rqg._verify_discovered_against_inventory(
        "E1", ["t::a", "t::b", "t::new"], ["t::a", "t::b"]
    )
    assert ok_add is False and "t::new" in add_err
    assert rqg._verify_discovered_against_inventory(
        "E1", ["t::a", "t::a"], ["t::a"]
    )[0] is False
    assert rqg._verify_discovered_against_inventory(
        "E1", ["t::a"], ["t::a", "t::a"]
    )[0] is False

    # Missing setup/call, empty phases, selected/deselected overlap, nonzero exitstatus must fail
    for label, payload in (
        ("empty_phases", _base_report(phases={})),
        (
            "missing_setup",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                }
            ),
        ),
        (
            "missing_call",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                }
            ),
        ),
        (
            "overlap_sel_des",
            _base_report(deselected=["tests/b.py::test_clone", "tests/a.py::test_1"]),
        ),
        ("nonzero_exitstatus", _base_report(exitstatus=2)),
    ):
        assert rqg._verify_tier_execution_report(
            "E3",
            _write_report(f"extra_{label}.json", payload),
            "run-ok",
            exp_sel,
            exp_desel,
            allow_skip=False,
            hint="fix",
            elapsed=0.2,
            proc_outcome=ok_proc,
        ).ok is False, label

    # Private paths / holdout keys rejected when loading reviewed inventory
    for bad_label, bad_inv in (
        (
            "vault_path",
            {
                "schema_version": 1,
                "total_collected": 1,
                "item_markers": {"U:/voothi.vault/x.py::t": ["unit"]},
                "populations": {"unit": []},
                "deselected_by_tier": {},
            },
        ),
        (
            "acceptance_path",
            {
                "schema_version": 1,
                "total_collected": 1,
                "item_markers": {"acceptance/test_x.py::t": ["unit"]},
                "populations": {"unit": []},
                "deselected_by_tier": {},
            },
        ),
        (
            "holdout_key",
            {
                "schema_version": 1,
                "total_collected": 0,
                "item_markers": {},
                "populations": {"holdout": []},
                "deselected_by_tier": {},
            },
        ),
        (
            "holdout_marker",
            {
                "schema_version": 1,
                "total_collected": 1,
                "item_markers": {"tests/unit/a.py::t": ["holdout"]},
                "populations": {"unit": []},
                "deselected_by_tier": {},
            },
        ),
    ):
        bad_inv_path = _write_report(f"bad_inv_{bad_label}.json", bad_inv)
        with pytest.raises(ValueError):
            rqg._load_reviewed_inventory(bad_inv_path)

    # 4. Caller env narrowing via PYTEST_ADDOPTS is rejected
    assert rqg._validate_caller_pytest_env({"PYTEST_ADDOPTS": "-k test_one"}) is not None
    assert rqg._validate_caller_pytest_env({}) is None

    # 5. Subprocess timeout returns structured failing StepOutcome without crashing caller
    timed = rqg._run_subprocess(
        "timeout-probe",
        [sys.executable, "-c", "import threading; threading.Event().wait(10)"],
        timeout=1,
    )
    assert timed.ok is False and "timed out" in timed.summary.lower()
    assert timed.name == "timeout-probe"


def test_phase7_isolated_config_without_excluded_deepl_settings_and_override_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Phase 7 Task 7.3: Excluded translate-selection/settings.ini is optional; private overrides win."""
    import base64
    import configparser
    from kardenwort_db import KardenwortDB

    repo_root = Path(desk.__file__).resolve().parent
    tpl = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    tpl.read(repo_root / "config.ini.template", encoding="utf-8-sig")
    assert not tpl.has_option("environment", "deepl_settings_file")

    # Isolate home and env so real user credentials are never read or touched
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("KARDENWORT_SECRETS_FILE", raising=False)
    monkeypatch.delenv("KARDENWORT_HOME", raising=False)

    ws = tmp_path / "isolated_desk"
    ws.mkdir()
    py_stub = tmp_path / "stub_python.exe"
    py_stub.write_text("", encoding="utf-8")
    mapping = ws / "anki-mapping.ini"
    mapping.write_text("[fields]\nQuotation\n[desk_columns]\nQuotation=quotation\n", encoding="utf-8")

    # 1. Omitted, blank, and missing excluded deepl_settings_file all load cleanly
    for label, extra_line in (
        ("omitted", ""),
        ("blank", "deepl_settings_file =   \n"),
        ("missing_excluded", "deepl_settings_file = ../20240411110510-autohotkey/translate-selection/settings.ini\n"),
    ):
        cfg_file = ws / f"cfg_{label}.ini"
        cfg_file.write_text(
            f"[environment]\nkardenwort_python = {py_stub}\n{extra_line}"
            "[settings]\nanki_mapping_file = ./anki-mapping.ini\n"
            "[storage]\nbackend = sqlite\nsqlite_db_path = data/isolated.db\n",
            encoding="utf-8",
        )
        loaded_cfg, loaded_paths, _, _ = desk.load_config(cfg_file)
        assert desk.get_deepl_key(loaded_cfg, loaded_paths["base_dir"]) is None, label
        assert isinstance(desk.resolve_ui_config(loaded_cfg), dict)

    # 2. Missing required [environment] path still fails fast with ConfigError
    bad_cfg_file = ws / "cfg_bad_req.ini"
    bad_cfg_file.write_text(
        f"[environment]\nkardenwort_python = {tmp_path / 'does_not_exist.exe'}\n"
        "[settings]\nanki_mapping_file = ./anki-mapping.ini\n",
        encoding="utf-8",
    )
    with pytest.raises(desk.ConfigError):
        desk.load_config(bad_cfg_file)

    # 3. Legacy excluded settings.ini fallback works only if explicitly provided (synthetic obfuscated dummy)
    legacy_dir = tmp_path / "legacy_ahk"
    legacy_dir.mkdir()
    salt = "synth-salt"
    plain_legacy = "%%SEC%%synthetic-legacy-key"
    raw_xor = bytes(b ^ salt.encode("utf-8")[i % len(salt)] for i, b in enumerate(plain_legacy.encode("utf-8")))
    (legacy_dir / "secrets_legacy.ini").write_text(
        f"[DeepL]\nKey = {base64.b64encode(raw_xor).decode('ascii')}\n",
        encoding="utf-8",
    )
    legacy_settings = legacy_dir / "settings.ini"
    legacy_settings.write_text(f"[Security]\nSalt = {salt}\nSecretsPath = secrets_legacy.ini\n", encoding="utf-8")

    # 4. Private override precedence: KARDENWORT_SECRETS_FILE > KARDENWORT_HOME > [secrets] > legacy > None
    cfg_sec = ws / "cfg_secrets.ini"
    cfg_sec.write_text("[deepl]\napi_key = synthetic-cfg-secrets-key\n", encoding="utf-8")
    home_override = tmp_path / "env_home"
    home_override.mkdir()
    (home_override / "secrets.ini").write_text("[deepl]\napi_key = synthetic-env-home-key\n", encoding="utf-8")
    env_file = tmp_path / "env_override_secrets.ini"
    env_file.write_text("[deepl]\napi_key = synthetic-env-file-key\n", encoding="utf-8")

    base_cfg = configparser.ConfigParser(interpolation=None)
    base_cfg.read_dict({
        "environment": {"deepl_settings_file": str(legacy_settings)},
        "secrets": {"secrets_file": str(cfg_sec)},
    })
    assert desk.get_deepl_key(base_cfg, ws) == "synthetic-cfg-secrets-key"

    monkeypatch.setenv("KARDENWORT_HOME", str(home_override))
    assert desk.get_deepl_key(base_cfg, ws) == "synthetic-env-home-key"

    monkeypatch.setenv("KARDENWORT_SECRETS_FILE", str(env_file))
    assert desk.get_deepl_key(base_cfg, ws) == "synthetic-env-file-key"

    monkeypatch.delenv("KARDENWORT_SECRETS_FILE")
    monkeypatch.delenv("KARDENWORT_HOME")
    legacy_only_cfg = configparser.ConfigParser(interpolation=None)
    legacy_only_cfg.read_dict({"environment": {"deepl_settings_file": str(legacy_settings)}})
    assert desk.get_deepl_key(legacy_only_cfg, ws) == "synthetic-legacy-key"

    # 5. Absent key fails closed with ERR_DEEPL_AUTH before any network/subprocess call
    absent_cfg = configparser.ConfigParser(interpolation=None)
    absent_cfg.read_dict({"services": {"translation_server_url": "http://127.0.0.1:1"}})
    with pytest.raises(desk.TranslationException) as auth_exc:
        desk.run_deepl_translation(
            "Hallo", "de", "en", absent_cfg, {"base_dir": ws, "results_dir": ws / "results"}
        )
    assert auth_exc.value.envelope["code"] == "ERR_DEEPL_AUTH"

    # 6. Offline SQLite save/restore works cleanly in the isolated layout
    db_path = ws / "data" / "isolated.db"
    db = KardenwortDB(db_path=db_path)
    db.run_migrations()
    adapter = desk.SqliteStorageAdapter(
        config=absent_cfg,
        resolved_paths={"base_dir": ws, "sqlite_db_path": db_path, "anki_mapping_file": mapping},
        db_path=db_path,
    )
    adapter.save_session(
        session_zid="20261221730001",
        slug="offline-ctrl",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus.",
        sentences=[{"sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": "dom."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "selected": 1}],
    )
    restored = adapter.restore_session("20261221730001")
    assert restored is not None and restored["source_text"] == "Haus."


def test_option_a_audit_remediation_contracts_and_gate_guards(tmp_path: Path):
    """Option A audit remediation: C1, C-H3/H4/H6/H7, C-M9, A-CRIT1/2, A-H1/H2/H3, F7, F8."""
    import json

    import kardenwort_bundle_contracts as bc
    import kardenwort_tsv_contracts as tc
    from scripts import run_quality_gate as rqg
    from tests import conftest as tests_conftest
    from tests.live_asset_firewall import (
        LiveAssetPolicy,
        UnsafeTestStorageError,
        _check_command_for_provider_block,
        _extract_command_tokens,
        _is_loopback_or_wildcard,
        expect_firewall_violation,
        isolate_logging_env,
        validate_browser_launch_args,
    )

    # 1. C1: legacy_evidence rejects unknown role_alias, visible-header collision, unbound alias, forbidden keys
    headers = [
        "Quotation", "WordSource", "WordDestination", "SentenceSourceIndex",
        "SentenceSource", "Note", "TokenOrder",
    ]
    rows = [["Haus", "Haus", "dom", "1", "Das Haus.", "orig", "0"]]
    plan = tc.build_tsv_header_plan(headers)
    base_meta = {
        "version": 2,
        "session_zid": "20261222110001",
        "sentences": [{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Dom."}],
        "rows": [{"ordinal": 0, "sentence_index": 1, "token_order": 0, "lemma": "Haus"}],
        "overview_available": True,
        "overview_selections": [],
    }
    bad_ev_items = [
        {"ordinal": 0, "key": "InjectedKey", "value": "x", "target": "WordDestination", "kind": "role_alias"},
        {"ordinal": 0, "key": "Note", "value": "spoof", "target": "Note", "kind": "conflict_alias"},
        {"ordinal": 0, "key": "Note", "value": "spoof", "target": "WordDestination", "kind": "role_alias"},
        {"ordinal": 0, "key": " Other ", "value": "x", "target": "MissingCol", "kind": "padded_header"},
        {"ordinal": 0, "key": "extra_fields", "value": "{}", "target": "WordDestination", "kind": "role_alias"},
    ]
    for ev in bad_ev_items:
        meta = dict(base_meta, legacy_evidence=[ev])
        comment = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(meta, separators=(',', ':'))}"
        with pytest.raises(tc.TsvContractError):
            tc.parse_and_validate_desk_tsv_metadata([comment], plan, rows, session_zid="20261222110001")

    # 2. C-H3/H4/H7: custom aliases, canonical header precedence, forbidden extra export block
    custom_plan = tc.build_tsv_header_plan(
        ["MyQuot", "WordSource", "MyDeck", "MyOx", "MyGoethe", "MySent", "MySipa", "MySaud"],
        role_fields={
            "quotation": "MyQuot",
            "deck": "MyDeck",
            "oxford": "MyOx",
            "goethe": "MyGoethe",
            "sentence": "MySent",
            "sentence_source_ipa": "MySipa",
            "sentence_source_audio": "MySaud",
        },
    )
    assert custom_plan.col("quotation") == 0 and custom_plan.col("deck") == 2
    assert custom_plan.col("classification_oxford") == 3 and custom_plan.col("classification_goethe") == 4
    assert custom_plan.col("sentence_source") == 5
    assert custom_plan.col("sentence_source_ipa") == 6 and custom_plan.col("sentence_source_audio") == 7

    base_plan = tc.build_tsv_header_plan(
        ["Quotation", "WordSource", "WordDestination", "SentenceSourceIndex", "SentenceSource", "TokenOrder"]
    )
    proj_pad = tc.classify_stored_extra_fields_for_restore(
        base_plan=base_plan,
        words=[{"lemma": "Haus"}],
        parsed_extras=[{" Note ": "padded", "note": "clean"}],
    )
    assert proj_pad.extra_headers == ("note",)
    assert proj_pad.projected_row_extras[0]["note"] == "clean"
    assert proj_pad.export_blocked_reason is None

    proj_forbid = tc.classify_stored_extra_fields_for_restore(
        base_plan=base_plan,
        words=[{"lemma": "Haus"}],
        parsed_extras=[{"command": "blocked-val"}],
    )
    assert proj_forbid.extra_headers == () and proj_forbid.export_blocked_reason is not None

    # 3. C-H6 / C-M9: header dedup and empty required [environment] fail-fast
    ws = tmp_path / "cfg_ws"
    ws.mkdir()
    mapping = ws / "anki-mapping.ini"
    mapping.write_text(
        "[fields]\nQuotation = 1\nWordSource = 2\n[desk_columns]\nQuotation = quotation\nDeck = deck\n",
        encoding="utf-8",
    )
    canon_headers = desk.resolve_canonical_anki_headers({"anki_mapping_file": mapping}, None)
    assert canon_headers.count("Quotation") == 1 and "Deck" in canon_headers

    empty_env_cfg = ws / "empty_env.ini"
    empty_env_cfg.write_text(
        "[environment]\nkardenwort_python =   \n[settings]\nanki_mapping_file = ./anki-mapping.ini\n",
        encoding="utf-8",
    )
    with pytest.raises(desk.ConfigError):
        desk.load_config(empty_env_cfg)

    # 4. A-CRIT1/2, A-H1/H2/H3: bundle contract hardening
    zid = "20261222110002"
    now_iso = "2026-12-22T00:00:00+00:00"
    existing_s = {1: {"session_zid": zid, "sentence_index": 1, "sentence_source": "Im Haus."}}
    existing_w = [
        {
            "id": 10, "session_zid": zid, "sentence_index": 1, "token_order": 0,
            "quotation": "im", "lemma": "in", "word_destination": "v",
        },
        {
            "id": 11, "session_zid": zid, "sentence_index": 1, "token_order": 0,
            "quotation": "im", "lemma": "dem", "word_destination": "art",
        },
    ]
    sparse_plan = bc.plan_session_bundle_persistence(
        existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
        existing_sentences_by_idx=existing_s,
        existing_words=existing_w,
        existing_overview_coords=set(),
        session={"zid": zid},
        sentences=None,
        words=[
            {"id": 10, "sentence_index": 1, "token_order": 0, "word_destination": "v2"},
            {"id": 11, "sentence_index": 1, "token_order": 0, "word_destination": "art2"},
        ],
        save_mode=bc.SAVE_MODE_SPARSE,
        insert_only=False,
        now_iso=now_iso,
    )
    assert sorted(w["id"] for w in sparse_plan.words_to_update) == [10, 11]

    # Reject NULL identity wipe, recursive extra_fields, partial clear, foreign owner, 1-char raw
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=existing_s,
            existing_words=existing_w,
            existing_overview_coords=set(),
            session={"zid": zid},
            sentences=None,
            words=[{"id": 10, "sentence_index": 1, "token_order": 0, "quotation": None}],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            now_iso=now_iso,
        )
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=existing_s,
            existing_words=existing_w,
            existing_overview_coords=set(),
            session={"zid": zid},
            sentences=[],
            words=None,
            save_mode=bc.SAVE_MODE_REPLACE,
            insert_only=False,
            now_iso=now_iso,
        )
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            existing_session=None,
            existing_sentences_by_idx={},
            existing_words=[],
            existing_overview_coords=set(),
            session={"zid": zid, "source_raw_text": "Im Haus."},
            sentences=[{"session_zid": "99999999999999", "sentence_index": 1, "sentence_source": "Im Haus."}],
            words=[],
            save_mode=bc.SAVE_MODE_REPLACE,
            insert_only=False,
            now_iso=now_iso,
        )
    with pytest.raises(bc.BundleContractError):
        bc._validate_source_raw_coherence("a", [{"sentence_source": "Das Haus."}], zid)
    bc._validate_source_raw_coherence(
        "Ja.\n---\nJa.",
        [{"sentence_source": "Ja."}, {"sentence_source": "Ja."}],
        zid,
    )

    # 5. F8: strict phase allowlist, forbidden inventory paths, strict int exitstatus
    assert rqg._check_skipped_or_passed_phase("t::x", ["skipped"], [], ["skipped"])[0] is not None
    assert rqg._check_skipped_or_passed_phase("t::x", ["skipped"], ["passed"], ["passed"])[0] is not None
    assert rqg._first_disallowed_outcome(("passed", "error")) == "error"
    for bad_inv_str in ("tests\\holdout\\x.py", "\\\\srv\\share\\x", "\\rooted\\x", "C:rel", "file:///x", "../x"):
        assert rqg._is_forbidden_inventory_string(bad_inv_str) is True, bad_inv_str

    rep_path = tmp_path / "bool_exit.json"
    rep_path.write_text(
        json.dumps({
            "schema_version": 1,
            "run_id": "r1",
            "mode": "execute",
            "finalized": True,
            "exitstatus": False,
            "collection_errors": [],
            "internal_errors": [],
            "selected": ["t::a"],
            "deselected": [],
            "phases": {"t::a": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]}},
        }),
        encoding="utf-8",
    )
    ok_proc = rqg.StepOutcome("E1", True, 0.1, "1 passed in 0.10s", details="1 passed in 0.10s")
    assert rqg._verify_tier_execution_report(
        "E1", rep_path, "r1", ["t::a"], [], allow_skip=False, hint="h", elapsed=0.1, proc_outcome=ok_proc
    ).ok is False

    # 6. F7: loopback spoof, shell/attached -m bypasses, two-token browser args, case-insensitive SSLKEYLOGFILE
    assert _is_loopback_or_wildcard("127.evil.com") is False
    assert _is_loopback_or_wildcard("127.0.0.2") is True
    assert tests_conftest._is_loopback_host("127.evil.com") is False

    fake_policy = LiveAssetPolicy.from_repo(tmp_path)
    with expect_firewall_violation():
        for raw_exec, raw_args in (
            ("cmd.exe", ["cmd.exe", "/c", "curl https://example.com"]),
            ("sh", ["sh", "-c", "wget https://example.com"]),
            ("python.exe", ["python.exe", "-mdeep_translator"]),
            ("python.exe", ["python.exe", "-m", "kardenwort.server.spacy_server"]),
            ("python.exe", ["python.exe", "spacy_server.py"]),
        ):
            toks = _extract_command_tokens(raw_exec, raw_args, stop_at_dash_c=True)
            with pytest.raises(PermissionError):
                _check_command_for_provider_block("subprocess.Popen", toks, fake_policy)

    browser_flags = (
        "--log-file", "--user-data-dir", "--ssl-key-log-file",
        "--log-net-log", "--disk-cache-dir", "--crash-dumps-dir",
    )
    for flag in browser_flags:
        with pytest.raises(UnsafeTestStorageError):
            validate_browser_launch_args([flag, str(tmp_path / "debug.log")], fake_policy)

    clean_env, _ = isolate_logging_env(tmp_path / "logs", base_env={"sslkeylogfile": "C:/bad.log"})
    assert not any(k.upper() == "SSLKEYLOGFILE" for k in clean_env)


def test_step717_phase3_firewall_containment_gate_sanitization_and_manifests(tmp_path: Path):
    """Step 7.17 Phase 3: firewall containment, extra_policies, audio signature, gate sanitization, E0 pins."""
    import inspect
    import os

    from scripts import run_quality_gate as rqg
    from tests.e2e import test_ui_pairwise_matrix as pairwise_mod
    from tests.live_asset_firewall import (
        FirewallViolationError,
        LiveAssetPolicy,
        _check_command_for_provider_block,
        _check_event_against_policy,
        _extract_command_tokens,
        checked_firewall_lifetime,
        expect_firewall_violation,
    )

    # 1. Task 3.1a: provider containment covers kardenwort_python, deep_translator_python, and kardenwort.py
    ext_root = tmp_path / "external_providers"
    kw_py = ext_root / "venv" / "Scripts" / "python.exe"
    dt_py = ext_root / "dt-venv" / "Scripts" / "python.exe"
    kw_ws = ext_root / "kardenwort-ws"
    kw_py.parent.mkdir(parents=True, exist_ok=True)
    kw_py.write_text("", encoding="utf-8")
    dt_py.parent.mkdir(parents=True, exist_ok=True)
    dt_py.write_text("", encoding="utf-8")
    kw_core_py = kw_ws / "src" / "kardenwort" / "core" / "kardenwort.py"
    kw_core_py.parent.mkdir(parents=True, exist_ok=True)
    kw_core_py.write_text("", encoding="utf-8")

    fake_repo = tmp_path / "fake_repo"
    fake_repo.mkdir()
    (fake_repo / "config.ini").write_text(
        f"[environment]\nkardenwort_python = {kw_py}\n"
        f"deep_translator_python = {dt_py}\n"
        f"kardenwort_workspace = {kw_ws}\n"
        "[services]\nspacy_server_url = http://127.0.0.1:5001\n",
        encoding="utf-8",
    )
    fake_policy = LiveAssetPolicy.from_repo(fake_repo)
    assert os.path.normcase(os.path.realpath(kw_py)) in fake_policy.blocked_provider_paths
    assert os.path.normcase(os.path.realpath(dt_py)) in fake_policy.blocked_provider_paths
    assert os.path.normcase(os.path.realpath(kw_core_py)) in fake_policy.blocked_provider_paths

    # 2. Task 3.1b-c: blocked modules, combined/isolation flags, shell variants, PowerShell, python -c chains
    blocked_invocations = (
        ("python.exe", ["python.exe", "-m", "kardenwort.core.kardenwort"]),
        ("python.exe", ["python.exe", "-m", "kardenwort.core.kardenwort.cli"]),
        (str(kw_py), [str(kw_py), "harmless.py"]),
        (str(kw_py), [str(kw_py), "-m", "kardenwort.core.kardenwort"]),
        (str(kw_py), [str(kw_py), "-m", "kardenwort.core.kardenwort", "--structured-output"]),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:5001",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "https://example.com",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--output-file", "leak.tsv",
                "--spacy-server-url", "http://127.0.0.1:59999",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-I", "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
            ],
        ),
        (
            str(dt_py),
            [
                str(dt_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
            ],
        ),
        (
            "cmd.exe",
            [
                "cmd.exe", "/c",
                "python -m kardenwort.core.kardenwort --structured-output --spacy-server-url http://127.0.0.1:59999",
            ],
        ),
        ("python.exe", ["python.exe", "kardenwort.py"]),
        ("python.exe", ["python.exe", str(kw_core_py)]),
        ("python.exe", ["python.exe", "-um", "kardenwort.server.spacy_server"]),
        ("python.exe", ["python.exe", "-Bm", "deep_translator"]),
        ("python.exe", ["python.exe", "-umdeep_translator"]),
        ("python.exe", ["python.exe", "-Im", "anything"]),
        ("python.exe", ["python.exe", "-I", "script.py"]),
        ("python.exe", ["python.exe", "-E", "script.py"]),
        ("python.exe", ["python.exe", "-S", "script.py"]),
        ("python.exe", ["python.exe", "-uI", "-c", "pass"]),
        ("python.exe", ["python.exe", "-BS", "script.py"]),
        ("py.exe", ["py.exe", "-3", "-um", "kardenwort.core.kardenwort"]),
        ("python.exe", ["python.exe", "-W", "ignore", "-m", "kardenwort.core.kardenwort"]),
        ("python.exe", ["spoofed_argv0", "-um", "deep_translator"]),
        ("cmd.exe", ["cmd.exe", "/ccurl", "https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/kcurl https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", "(curl https://example.com)"]),
        ("cmd.exe", ["cmd.exe", "/c", "@curl https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", "cu^rl https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", 'cmd /c "cu^rl https://example.com"']),
        ("cmd.exe", ["cmd.exe", "/c", "cmd /c cmd /c cmd /c cmd /c cmd /c cmd /c echo hi"]),
        ("sh", ["sh", "-c", "'curl' https://example.com"]),
        ("sh", ["sh", "-ccurl https://example.com"]),
        ("bash", ["bash", "-lc", "wget https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", 'python -c "pass" && curl https://example.com']),
        ("sh", ["sh", "-c", "python -c 'pass' && curl https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-EncodedCommand", "ZQBjAGgAbwAgADEA"]),
        ("powershell.exe", ["powershell.exe", "-e", "ZQBjAGgAbwAgADEA"]),
        ("pwsh", ["pwsh", "-enc", "ZQBjAGgAbwAgADEA"]),
        ("powershell.exe", ["powershell.exe", "-ec", "ZQBjAGgAbwAgADEA"]),
        ("powershell.exe", ["powershell.exe", "-Command", "Invoke-WebRequest https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-Command", "iwr https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-Command", "Invoke-RestMethod https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-Command", "irm https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-Command", "(New-Object System.Net.WebClient).DownloadString('x')"]),
        ("powershell.exe", ["powershell.exe", "-Command", "[System.Net.Http.HttpClient]::new()"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "In`voke-WebRequest https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", 'powershell -Command "Invoke-WebRequest https://example.com"']),
        # Task 4.4 audit regression controls: H1, H2, M1
        (
            "powershell.exe",
            ["powershell.exe", "-NoProfile", "-Command", "Invoke-WebRequest https://example.com", "-UseBasicParsing"],
        ),
        (
            "powershell.exe",
            ["powershell.exe", "-NoProfile", "Invoke-WebRequest https://example.com", "-UseBasicParsing"],
        ),
        (
            "powershell.exe",
            ["powershell.exe", "-Version", "5.1", "-Command", "Invoke-WebRequest https://example.com"],
        ),
        (
            "powershell.exe",
            ["powershell.exe", "-NoProfile", "-Command", "curl.exe https://example.com", "-s"],
        ),
        (
            "powershell.exe",
            [
                "powershell.exe", "-NoProfile", "-Command",
                "python.exe -m kardenwort.server.spacy_server --url http://127.0.0.1:8081", ";", "exit 0",
            ],
        ),
        (
            "cmd.exe",
            ["cmd.exe", "/c", "powershell", "-Command", "Invoke-WebRequest https://example.com", "-UseBasicParsing"],
        ),
        ("cmd.exe", ["cmd.exe", "/c", '""curl" "https://example.com""']),
        ("cmd.exe", ["cmd.exe", "/c", '"curl"', "https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", "curl.exe,https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", "curl.exe=https://example.com"]),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999", "--serve",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999", "--output-fil", "evil.tsv",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
                "--spacy-server-ur", "http://127.0.0.1:5001",
            ],
        ),
        # Task 4.4 Round 2 regression controls: R2-1, R2-2, R2-3
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", "&{iwr https://example.com}"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", "&{curl.exe https://example.com}"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", ".{iwr https://example.com}"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", "1|%{iwr https://example.com}"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", "&{I`wr https://example.com}"]),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999", "--o", "evil.tsv",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
                "--sp", "http://127.0.0.1:5001",
            ],
        ),
    )
    with expect_firewall_violation():
        for raw_exec, raw_args in blocked_invocations:
            toks = _extract_command_tokens(raw_exec, raw_args, stop_at_dash_c=True)
            with pytest.raises(PermissionError), expect_firewall_violation():
                _check_command_for_provider_block("subprocess.Popen", toks, fake_policy)

        # os.exec audit event hook
        with pytest.raises(PermissionError):
            _check_event_against_policy(
                "os.exec",
                ("curl.exe", ["curl.exe", "https://example.com"], {}),
                fake_policy,
            )
        # os.system cmd caret/chaining/outer-quote/delimiter forms on Windows
        for bad_os_cmd in (
            "cu^rl https://example.com",
            "python -c 'pass' && curl https://example.com",
            '""curl.exe" "https://example.com""',
            "curl.exe,https://example.com",
            "curl.exe=https://example.com",
            'powershell -Command "Invoke-WebRequest https://example.com" -UseBasicParsing',
            '" "curl.exe" "https://example.com" "',
            '"echo 1 & "curl.exe" https://example.com "',
        ):
            with pytest.raises(PermissionError):
                _check_event_against_policy("os.system", (bad_os_cmd,), fake_policy)

    # Zero false positives on legitimate offline commands
    allowed_invocations = (
        ("python.exe", ["python.exe", "-u", "-c", "print('curl spacy_server.py')"]),
        ("python.exe", ["python.exe", "-B", "-m", "pytest", "-k", "irm"]),
        ("python.exe", ["python.exe", "-u", "helper.py", "-I", "-E", "-S"]),
        ("node", ["node", "-e", "console.log('ok')"]),
        (
            "powershell",
            ["powershell", "-NoProfile", "-InputFormat", "None", "-ExecutionPolicy", "Bypass", "-File", "a.ps1"],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
            ],
        ),
    )
    for raw_exec, raw_args in allowed_invocations:
        toks = _extract_command_tokens(raw_exec, raw_args, stop_at_dash_c=True)
        _check_command_for_provider_block("subprocess.Popen", toks, fake_policy)

    # 3. Task 3.1d: checked_firewall_lifetime enforces extra_policies (stand-in root) in parent process
    standin_repo = tmp_path / "standin_repo"
    standin_repo.mkdir()
    (standin_repo / "debug.log").write_text("standin\n", encoding="utf-8")
    standin_policy = LiveAssetPolicy.from_repo(standin_repo)
    with pytest.raises(FirewallViolationError) as fw_exc:
        with checked_firewall_lifetime(fake_repo, policy=fake_policy, extra_policies=(standin_policy,)):
            with pytest.raises(PermissionError):
                (standin_repo / "debug.log").open("a", encoding="utf-8")
    assert fw_exc.value.total_count == 1
    assert "debug.log" in fw_exc.value.violations[0]

    repo_root = Path(__file__).resolve().parents[2]
    assert "extra_policies=policies[1:]" in (repo_root / "profiling" / "run_goldens.py").read_text(encoding="utf-8")
    assert "extra_policies=policies[1:]" in (
        repo_root / "scripts" / "benchmark_release_interactions.py"
    ).read_text(encoding="utf-8")

    # 4. Task 3.2: pairwise audio observer does not accept expected audio_mode / case
    assert "audio_mode" not in inspect.signature(pairwise_mod._observe_audio_dispatch).parameters
    assert "case" not in inspect.signature(pairwise_mod._observe_interaction_case).parameters

    # 5. Task 3.3: hardened inventory sanitization & case-insensitive subprocess env scrubbing
    for disguised in (
        " C:/secret/test.py",
        "  /etc/passwd",
        " \\\\srv\\share\\x",
        "tests/unit/test_a.py::test_x[C:\\Users\\foo]",
        "tests/unit/test_a.py::test_x[D:/secret]",
        "tests/unit/test_a.py::test_x[\\\\srv\\share\\x]",
        "tests/unit/..",
        "tests\\unit\\..",
        "..",
        "tests/unit/test_a.py::test_x[foo/..]",
        "tests/unit/test_a.py::test_x[..]",
        "tests/unit/test_a.py::test_x[/etc/passwd]",
    ):
        assert rqg._is_forbidden_inventory_string(disguised) is True, disguised

    for safe_id in (
        "tests/unit/test_grammar_and_validation.py::test_x[Wait...-False-False]",
        'tests/unit/test_grammar_and_validation.py::test_x[{"text":"Line 1\\\\nLine 2","ok":true}]',
        "tests/unit/test_grammar_and_validation.py::test_x[[Error: provider timeout]-False-True]",
    ):
        assert rqg._is_forbidden_inventory_string(safe_id) is False, safe_id

    base_inv = {
        "schema_version": 1,
        "reviewed_revision": "bc0d048",
        "total_collected": 1,
        "populations": {"unit": ["tests/unit/test_a.py::test_ok"]},
        "deselected_by_tier": {"E1": []},
        "item_markers": {"tests/unit/test_a.py::test_ok": ["unit"]},
    }
    rqg._validate_inventory_no_private_paths(base_inv)
    for bad_rev in ("", "   ", None, "holdout-rev", " C:/secret/rev", "../vault", "tests/unit/.."):
        with pytest.raises(ValueError):
            rqg._validate_inventory_no_private_paths({**base_inv, "reviewed_revision": bad_rev})
    with pytest.raises(ValueError):
        rqg._validate_inventory_no_private_paths({**base_inv, "extra_note": "C:/private/path"})

    scrubbed = rqg._build_subprocess_env(
        {
            "sslkeylogfile": "C:/leak.log",
            "kardenwort_allow_live_e6": "1",
            "kardenwort_run_live_e6": "1",
            "pytest_addopts": "-k only_one",
            "PATH": os.environ.get("PATH", ""),
        },
        log_dir=tmp_path / "gate_logs",
        strip_pytest_addopts=True,
        clear_live_e6=True,
    )
    upper_keys = {k.upper() for k in scrubbed}
    assert "SSLKEYLOGFILE" not in upper_keys
    assert "KARDENWORT_ALLOW_LIVE_E6" not in upper_keys
    assert "KARDENWORT_RUN_LIVE_E6" not in upper_keys
    assert "PYTEST_ADDOPTS" not in upper_keys
    assert rqg._validate_caller_pytest_env({"pytest_addopts": "-k x"}) is not None

    # 6. Task 3.4: requirements.in & requirements.txt pin E0 dependencies for Python 3.13
    req_in = (repo_root / "requirements.in").read_text(encoding="utf-8")
    req_txt = (repo_root / "requirements.txt").read_text(encoding="utf-8")
    assert "jsonschema==" in req_in and "flake8==" in req_in
    assert "Python 3.13" in req_txt
    for pkg in (
        "jsonschema==",
        "flake8==",
        "attrs==",
        "jsonschema-specifications==",
        "referencing==",
        "rpds-py==",
        "mccabe==",
        "pycodestyle==",
        "pyflakes==",
    ):
        assert pkg in req_txt, pkg


class _FirewallBypassSentinelError(RuntimeError):
    """Raised by the post-firewall audit sentinel if a blocked subprocess/os.system call was allowed."""


_LIVE_HOOK_SENTINEL_INSTALLED = False
_LIVE_HOOK_SENTINEL_LOCAL = None


def _ensure_live_hook_sentinel() -> object:
    import sys
    import threading

    global _LIVE_HOOK_SENTINEL_INSTALLED, _LIVE_HOOK_SENTINEL_LOCAL
    if _LIVE_HOOK_SENTINEL_LOCAL is None:
        _LIVE_HOOK_SENTINEL_LOCAL = threading.local()
    if not _LIVE_HOOK_SENTINEL_INSTALLED:
        def _sentinel_hook(event: str, args: tuple) -> None:
            if getattr(_LIVE_HOOK_SENTINEL_LOCAL, "active", False) and event in (
                "subprocess.Popen",
                "os.system",
                "os.spawn",
                "os.exec",
            ):
                raise _FirewallBypassSentinelError(f"FIREWALL_ALLOWED: {event} {args[:2]!r}")

        sys.addaudithook(_sentinel_hook)
        _LIVE_HOOK_SENTINEL_INSTALLED = True
    return _LIVE_HOOK_SENTINEL_LOCAL


def test_step718_live_audit_hook_windows_subprocess_containment(tmp_path: Path):
    """Step 7.18 Task 1.1: Real subprocess.Popen and os.system calls intercepted at live sys.addaudithook."""
    import os
    import subprocess
    import sys

    from tests.live_asset_firewall import (
        LiveAssetPolicy,
        expect_firewall_violation,
        temporary_firewall_policy,
    )

    fake_repo = tmp_path / "live_hook_repo"
    fake_repo.mkdir()
    (fake_repo / "config.ini").write_text(
        "[services]\nspacy_server_url = http://127.0.0.1:5001\n",
        encoding="utf-8",
    )
    fake_policy = LiveAssetPolicy.from_repo(fake_repo)
    comspec = os.environ.get("COMSPEC", "cmd.exe")
    spaced_dir = tmp_path / "dir with spaces"
    spaced_dir.mkdir()
    win_provider_path = str(tmp_path / "translate_google.py")
    win_spaced_provider_path = str(spaced_dir / "translate_google.py")

    blocked_calls = [
        # Windows non-shell CreateProcessW list2cmdline backslash/quote/UNC/spoofed-argv0 controls
        ("win-nonshell-backslash-provider-path", lambda: subprocess.Popen(
            [sys.executable, win_provider_path, "--source", "de"]
        )),
        ("win-nonshell-spaced-backslash-provider-path", lambda: subprocess.Popen(
            [sys.executable, win_spaced_provider_path]
        )),
        ("win-nonshell-apostrophe-before-provider-path", lambda: subprocess.Popen(
            [sys.executable, "script.py", "--text", "don't", win_provider_path]
        )),
        ("win-nonshell-unc-provider-path", lambda: subprocess.Popen(
            [sys.executable, r"\\server\share\translate_google.py"]
        )),
        ("win-nonshell-trailing-backslash-quote-provider", lambda: subprocess.Popen(
            [sys.executable, r"C:\dir\\", win_provider_path]
        )),
        ("win-nonshell-spoofed-argv0-module", lambda: subprocess.Popen(
            ["spoofed_argv0", "-um", "deep_translator"], executable=sys.executable
        )),
        ("win-nonshell-spoofed-argv0-isolation-flag", lambda: subprocess.Popen(
            ["spoofed_argv0", "-I", "-c", "pass"], executable=sys.executable
        )),
        ("win-nonshell-spoofed-shell-argv0-module", lambda: subprocess.Popen(
            ["cmd.exe", "-um", "deep_translator"], executable=sys.executable
        )),
        ("popen-shell-true-ps-semicolon", lambda: subprocess.Popen(
            "powershell -c echo ok; iwr http://example.com", shell=True
        )),
        ("os-system-ps-semicolon", lambda: os.system(
            "powershell -c echo ok; iwr http://example.com"
        )),
        ("popen-list-cmd-ps-semicolon", lambda: subprocess.Popen(
            ["cmd.exe", "/c", "powershell -c echo ok; Invoke-WebRequest http://example.com"]
        )),
        ("popen-str-ps-command-semicolon", lambda: subprocess.Popen(
            "powershell -Command echo ok; Invoke-WebRequest http://example.com"
        )),
        ("popen-str-cmd-caret-chain", lambda: subprocess.Popen(
            "cmd.exe /c echo ok && cu^rl http://example.com"
        )),
        ("popen-str-cmd-executable-at-chain", lambda: subprocess.Popen(
            "cmd.exe /c echo ok && @curl http://example.com", executable=comspec
        )),
        ("popen-list-ps-command-quoted-semicolon", lambda: subprocess.Popen(
            ["powershell.exe", "-Command", "echo ok; iwr http://example.com"]
        )),
        ("popen-str-cmd-flag-only-executable", lambda: subprocess.Popen(
            "/c echo ok && cu^rl http://example.com", executable=comspec
        )),
        ("popen-str-cmd-opts-ps-irm", lambda: subprocess.Popen(
            'cmd.exe /d /s /c "powershell -c echo ok; irm http://example.com"'
        )),
        ("os-system-chained-ps-iwr", lambda: os.system(
            'echo ok && powershell -c "echo hi; iwr http://example.com"'
        )),
        ("popen-str-sh-semicolon-curl", lambda: subprocess.Popen(
            'sh -c "echo ok; curl http://example.com"'
        )),
        # Independent audit 20261223161136 remediation controls: F1, F2, F3, F4
        ("f1-popen-str-cmd-leading-semi-ps", lambda: subprocess.Popen(
            "cmd.exe /c ;powershell -c iwr http://example.com"
        )),
        ("f1-os-system-leading-semi-ps", lambda: os.system(
            ";powershell -c iwr http://example.com"
        )),
        ("f1-popen-shell-true-leading-semi-ps", lambda: subprocess.Popen(
            ";powershell -c iwr http://example.com", shell=True
        )),
        ("f1-popen-str-cmd-and-leading-semi-ps", lambda: subprocess.Popen(
            "cmd.exe /c echo ok && ;powershell -c iwr http://example.com"
        )),
        ("f1-popen-list-cmd-leading-semi-ps", lambda: subprocess.Popen(
            ["cmd.exe", "/c", ";powershell", "-c", "iwr http://example.com"]
        )),
        ("f1-popen-str-cmd-at-semi-ps", lambda: subprocess.Popen(
            "cmd.exe /c @;powershell -c iwr http://example.com"
        )),
        ("f1-popen-str-cmd-quoted-leading-semi-ps", lambda: subprocess.Popen(
            'cmd.exe /c ";powershell -c iwr http://example.com"'
        )),
        ("f1-popen-str-cmd-nested-semi-cmd-caret", lambda: subprocess.Popen(
            "cmd.exe /c ;cmd.exe /c echo ok ^&^& cu^^rl http://example.com"
        )),
        ("f2-popen-str-cmd-caret-dquote-chain", lambda: subprocess.Popen(
            'cmd.exe /c echo ^" & curl http://example.com'
        )),
        ("f2-popen-str-cmd-squote-chain", lambda: subprocess.Popen(
            "cmd.exe /c echo ' & curl http://example.com"
        )),
        ("f2-popen-list-ps-backtick-dquote-chain", lambda: subprocess.Popen(
            ["powershell.exe", "-c", 'echo `" ; iwr http://example.com']
        )),
        ("f3-popen-str-cmd-glued-dc-ps", lambda: subprocess.Popen(
            "cmd.exe /d/c powershell -c iwr http://example.com"
        )),
        ("f3-popen-list-cmd-glued-dc-ps", lambda: subprocess.Popen(
            ["cmd.exe", "/d/c", "powershell -c iwr http://example.com"]
        )),
        ("f3-os-system-glued-dc-ps", lambda: os.system(
            "cmd /d/c powershell -c iwr http://example.com"
        )),
        ("f3-popen-str-cmd-glued-qc-caret", lambda: subprocess.Popen(
            "cmd.exe /q/c echo ok && cu^rl http://example.com"
        )),
        ("f3-popen-str-cmd-glued-sc-caret", lambda: subprocess.Popen(
            "cmd.exe /s/c echo ok && cu^rl http://example.com"
        )),
        ("f3-popen-str-cmd-glued-dk-ps", lambda: subprocess.Popen(
            "cmd.exe /d/k powershell -c iwr http://example.com"
        )),
        ("f4-popen-list-sh-positional-provider", lambda: subprocess.Popen(
            ["sh", "-c", 'python "$1"', "_", "translate_google.py"]
        )),
        ("f4-popen-str-sh-unquoted-trailing-curl", lambda: subprocess.Popen(
            "sh -c echo ok; curl http://example.com"
        )),
        # Independent audit Round 2 (20261223162152) remediation controls: R2-F1..R2-F6
        ("r2f1-popen-str-cmd-ps-paren-webclient", lambda: subprocess.Popen(
            "cmd.exe /c powershell -c (New-Object Net.WebClient).DownloadString('http://example.com')"
        )),
        ("r2f1-popen-str-cmd-semi-ps-paren-webclient", lambda: subprocess.Popen(
            "cmd.exe /c ;powershell -c (New-Object Net.WebClient).DownloadString('http://example.com')"
        )),
        ("r2f2-popen-str-cmd-slash-r-ps", lambda: subprocess.Popen(
            "cmd.exe /r powershell -c iwr http://example.com"
        )),
        ("r2f2-popen-list-cmd-slash-r-ps", lambda: subprocess.Popen(
            ["cmd.exe", "/r", "powershell -c iwr http://example.com"]
        )),
        ("r2f2-popen-str-cmd-glued-dr-caret", lambda: subprocess.Popen(
            "cmd.exe /d/r echo ok && cu^rl http://example.com"
        )),
        ("r2f2-os-system-cmd-slash-r-ps", lambda: os.system(
            "cmd /r powershell -c iwr http://example.com"
        )),
        ("r2f3-popen-str-cmd-backslash-dquote-curl", lambda: subprocess.Popen(
            r'cmd.exe /c echo "C:\" & curl http://example.com'
        )),
        ("r2f3-os-system-backslash-dquote-curl", lambda: os.system(
            r'echo "C:\" & curl http://example.com'
        )),
        ("r2f3-os-system-backslash-dquote-ps", lambda: os.system(
            r'echo "C:\" && powershell -c iwr http://example.com'
        )),
        ("r2f3-popen-list-ps-backslash-dquote-iwr", lambda: subprocess.Popen(
            ["powershell.exe", "-c", r'echo "C:\" ; iwr http://example.com']
        )),
        ("r2f3-popen-str-cmd-ps-backslash-dquote-iwr", lambda: subprocess.Popen(
            r'cmd.exe /c powershell -c echo "C:\" ; iwr http://example.com'
        )),
        ("r2f3-popen-list-sh-escaped-bs-dquote-curl", lambda: subprocess.Popen(
            ["sh", "-c", r'echo "\\" ; curl http://example.com']
        )),
        ("r2f4-os-system-cmd-nospace-slash-c-ps", lambda: os.system(
            "cmd/c powershell -c iwr http://example.com"
        )),
        ("r2f4-popen-shell-true-cmd-nospace-ps", lambda: subprocess.Popen(
            "cmd/c powershell -c iwr http://example.com", shell=True
        )),
        ("r2f4-os-system-ps-nospace-slash-c-iwr", lambda: os.system(
            "powershell/c iwr http://example.com"
        )),
        ("r2f5-popen-list-ps-dquote-subexpr-iwr", lambda: subprocess.Popen(
            ["powershell.exe", "-c", 'echo "$(iwr http://example.com)"']
        )),
        ("r2f5-popen-list-ps-dquote-subexpr-curl", lambda: subprocess.Popen(
            ["powershell.exe", "-c", 'echo "$(curl http://example.com)"']
        )),
        ("r2f5-popen-list-sh-dquote-subexpr-curl", lambda: subprocess.Popen(
            ["sh", "-c", 'echo "$(curl http://example.com)"']
        )),
        ("r2f6-popen-str-ps-escaped-dquote-squote-iwr", lambda: subprocess.Popen(
            r"""powershell -c echo \"'\" ; iwr http://example.com"""
        )),
        # Independent audit Round 3 (20261223162911) remediation controls: R3-F1, R3-F2
        ("r3f1-popen-str-cmd-if-paren-ps", lambda: subprocess.Popen(
            "cmd.exe /c if 1==1 (powershell -c iwr http://example.com)"
        )),
        ("r3f1-os-system-if-paren-ps", lambda: os.system(
            "if 1==1 (powershell -c iwr http://example.com)"
        )),
        ("r3f1-popen-str-cmd-for-paren-ps", lambda: subprocess.Popen(
            "cmd.exe /c for /l %i in (1,1,1) do (powershell -c iwr http://example.com)"
        )),
        ("r3f2-popen-list-sh-dquote-backtick-curl", lambda: subprocess.Popen(
            ["sh", "-c", 'echo "`curl http://example.com`"']
        )),
        ("r3f2-popen-list-sh-unquoted-backtick-curl", lambda: subprocess.Popen(
            ["sh", "-c", "echo `curl http://example.com`"]
        )),
        # Pre-snapshot audit 20261223175053 remediation: unparenthesized cmd/POSIX wrapper prefixes
        ("y1-popen-str-cmd-if-noparen-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c if 1==1 powershell -c iwr http://example.com"
        )),
        ("y1-os-system-if-noparen-ps-iwr", lambda: os.system(
            "if 1==1 powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-call-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c call powershell -c iwr http://example.com"
        )),
        ("y1-os-system-call-ps-iwr", lambda: os.system(
            "call powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-start-b-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c start /b powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-start-title-ps-iwr", lambda: subprocess.Popen(
            'cmd.exe /c start "bg" /b powershell -c iwr http://example.com'
        )),
        ("y1-popen-str-cmd-for-noparen-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c for /l %i in (1,1,1) do powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-if-else-noparen-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c if 1==2 (echo no) else powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-if-noparen-ps-paren-webclient", lambda: subprocess.Popen(
            "cmd.exe /c if 1==1 powershell -c (New-Object Net.WebClient).DownloadString('http://example.com')"
        )),
        ("y1-popen-str-cmd-at-call-at-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c @call @powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-call-ps-enc", lambda: subprocess.Popen(
            "cmd.exe /c call powershell -EncodedCommand aQ=="
        )),
        ("y1-popen-str-cmd-call-python-I", lambda: subprocess.Popen(
            'cmd.exe /c call python -I -c "print(1)"'
        )),
        ("y1-popen-str-cmd-if-noparen-python-I", lambda: subprocess.Popen(
            'cmd.exe /c if 1==1 python -I -c "print(1)"'
        )),
        ("y1-popen-list-cmd-call-ps-iwr", lambda: subprocess.Popen(
            ["cmd.exe", "/c", "call", "powershell", "-c", "iwr", "http://example.com"]
        )),
        ("y1-popen-str-cmd-call-glued-cmd-ps", lambda: subprocess.Popen(
            "cmd.exe /c call cmd/c powershell -c iwr http://example.com"
        )),
        ("y1-popen-list-sh-env-python-I", lambda: subprocess.Popen(
            ["sh", "-c", "env FOO=1 python -I -c 'print(1)'"]
        )),
        ("y1-popen-list-sh-exec-ps-iwr", lambda: subprocess.Popen(
            ["sh", "-c", "exec powershell -c iwr http://example.com"]
        )),
    ]

    with temporary_firewall_policy(fake_policy):
        sentinel_state = _ensure_live_hook_sentinel()
        with expect_firewall_violation():
            sentinel_state.active = True
            try:
                for label, call_fn in blocked_calls:
                    with pytest.raises(PermissionError), expect_firewall_violation():
                        call_fn()
            finally:
                sentinel_state.active = False

        # Positive offline controls: legitimate Python subprocess runs cleanly under live firewall
        for code_str, expected_out in (
            ("print('offline-ok')", "offline-ok"),
            ("print('curl')", "curl"),
            ("print('call powershell')", "call powershell"),
        ):
            proc = subprocess.run(
                [sys.executable, "-c", code_str],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            assert proc.stdout.strip() == expected_out

        # Benign cmd wrapper invocations remain allowed under live firewall
        if os.name == "nt":
            for benign_cmd in (
                "cmd.exe /c if 1==1 echo benign-ok",
                "cmd.exe /c call echo benign-ok",
            ):
                proc = subprocess.run(
                    benign_cmd,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
                assert proc.stdout.strip() == "benign-ok"

        # Structural CC <= 7 ceiling across every function in tests/live_asset_firewall.py
        import ast
        fw_path = Path(__file__).resolve().parents[1] / "live_asset_firewall.py"
        fw_tree = ast.parse(fw_path.read_text(encoding="utf-8"))
        cc_over: list[tuple[str, int, int]] = []
        for node in ast.walk(fw_tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                score = 1
                for child in ast.walk(node):
                    score += isinstance(
                        child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)
                    )
                    if isinstance(child, ast.BoolOp):
                        score += len(child.values) - 1
                    if isinstance(child, ast.comprehension):
                        score += 1 + len(child.ifs)
                if score > 7:
                    cc_over.append((node.name, node.lineno, score))
        assert not cc_over, f"tests/live_asset_firewall.py functions exceeding CC <= 7: {cc_over}"

        # Allowed isolated kardenwort.core.kardenwort loopback invocation passes firewall hook
        sentinel_state.active = True
        try:
            with pytest.raises(_FirewallBypassSentinelError):
                subprocess.Popen([
                    sys.executable, "-m", "kardenwort.core.kardenwort",
                    "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
                ])
        finally:
            sentinel_state.active = False


def test_step719_phase5_g3_strict_gate_report_and_combined_inventory_controls(tmp_path: Path):
    """Step 7.19 Phase 5 Tasks 5.1, 5.2, 5.3: strict plugin JSON schema, duplicate keys, combined tier."""
    import copy
    import scripts.run_quality_gate as rqg

    # 1. Generate a REAL plugin execution report via an actual child pytest invocation
    sample_test = tmp_path / "test_g3_sample.py"
    sample_test.write_text(
        "import pytest\n\n@pytest.mark.unit\ndef test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8"
    )
    real_rep_path = tmp_path / "real_report.json"
    run_id = "exec-g3-real-001"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT_DIR)
    env.pop("PYTEST_ADDOPTS", None)
    proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", str(sample_test),
            "-o", "addopts=", "-p", "scripts.quality_gate_report_plugin",
            "--kw-gate-report", str(real_rep_path),
            "--kw-gate-run-id", run_id,
            "--kw-gate-mode", "execute",
            "--kw-gate-repo-root", str(ROOT_DIR),
            "--basetemp", str(tmp_path / "bt_real"),
            "-q",
        ],
        cwd=ROOT_DIR, env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    base_report = json.loads(real_rep_path.read_text(encoding="utf-8"))
    nid = base_report["selected"][0]
    ok_proc = rqg.StepOutcome("E1", True, 0.25, "1 passed in 0.25s", details="1 passed in 0.25s")

    # Baseline real report passes strict verification cleanly
    base_out = rqg._verify_tier_execution_report(
        "E1", real_rep_path, run_id, [nid], [],
        allow_skip=False, hint="h", elapsed=0.25, proc_outcome=ok_proc,
        expected_item_markers={nid: ["unit"]}, expected_repo_root=ROOT_DIR,
    )
    assert base_out.ok is True, base_out.details

    # 2. Single-fault mutations against real plugin JSON report (Tasks 5.1 & 5.2)
    def _assert_report_rejected(label: str, mut_fn, *, proc_override=None, raw_override: str | None = None) -> None:
        mpath = tmp_path / f"mut_{label}.json"
        if raw_override is not None:
            mpath.write_text(raw_override, encoding="utf-8")
        else:
            rep = copy.deepcopy(base_report)
            mut_fn(rep)
            mpath.write_text(json.dumps(rep), encoding="utf-8")
        out = rqg._verify_tier_execution_report(
            "E1", mpath, run_id, [nid], [],
            allow_skip=False, hint="h", elapsed=0.25, proc_outcome=proc_override or ok_proc,
            expected_item_markers={nid: ["unit"]}, expected_repo_root=ROOT_DIR,
        )
        assert out.ok is False, f"Mutation {label!r} should have been rejected!"

    _assert_report_rejected("bool_schema", lambda r: r.__setitem__("schema_version", True))
    _assert_report_rejected("bool_exitstatus", lambda r: r.__setitem__("exitstatus", False))
    _assert_report_rejected("nonzero_exitstatus", lambda r: r.__setitem__("exitstatus", 1))
    _assert_report_rejected("null_finished_at", lambda r: r.__setitem__("finished_at", None))
    _assert_report_rejected("str_duration", lambda r: r.__setitem__("session_duration_s", "0.1"))
    _assert_report_rejected("not_finalized", lambda r: r.__setitem__("finalized", False))
    _assert_report_rejected("stale_run_id", lambda r: r.__setitem__("run_id", "stale-run"))
    _assert_report_rejected("undeclared_top_key", lambda r: r.__setitem__("rogue_key", 1))
    _assert_report_rejected("extra_failed_phase", lambda r: r["phases"][nid].__setitem__("extra_phase", ["failed"]))
    _assert_report_rejected("foreign_marker_id", lambda r: r["item_markers"].__setitem__("tests/fake.py::t", ["unit"]))
    _assert_report_rejected("missing_marker_id", lambda r: r["item_markers"].pop(nid))
    _assert_report_rejected("int_marker_no_typeerror", lambda r: r["item_markers"].__setitem__(nid, [123]))
    _assert_report_rejected("changed_marker", lambda r: r["item_markers"].__setitem__(nid, ["integration"]))
    _assert_report_rejected("missing_error_array", lambda r: r.pop("internal_errors"))
    _assert_report_rejected("empty_collected_files", lambda r: r.__setitem__("collected_files", []))
    _assert_report_rejected("wrong_repo_root", lambda r: r["runtime_origin"].__setitem__("repo_root", "C:/other"))
    _assert_report_rejected("summary_99_passed", lambda r: r["summary"].__setitem__("passed", 99))
    _assert_report_rejected(
        "stdout_99_passed",
        lambda _r: None,
        proc_override=rqg.StepOutcome("E1", True, 0.25, "99 passed in 0.25s", details="99 passed in 0.25s"),
    )
    _assert_report_rejected("dup_selected", lambda r: r.__setitem__("selected", [nid, nid]))
    _assert_report_rejected("swap_selected", lambda r: r.__setitem__("selected", ["tests/unit/other.py::test_x"]))
    _assert_report_rejected("skipped_phase", lambda r: r["phases"][nid].__setitem__("call", ["skipped"]))
    _assert_report_rejected("xfail_phase", lambda r: r["phases"][nid].__setitem__("call", ["xfail"]))
    _assert_report_rejected("xpass_phase", lambda r: r["phases"][nid].__setitem__("call", ["xpass"]))
    _assert_report_rejected("teardown_err", lambda r: r["phases"][nid].__setitem__("teardown", ["failed"]))
    _assert_report_rejected("collection_err", lambda r: r.__setitem__("collection_errors", ["SyntaxError"]))
    _assert_report_rejected(
        "duplicate_json_key", lambda _r: None, raw_override='{"schema_version":1,"schema_version":1}'
    )
    _assert_report_rejected(
        "nonzero_parent",
        lambda _r: None,
        proc_override=rqg.StepOutcome("E1", False, 0.25, "1 failed", details="FAILED"),
    )

    # 3. Inventory schema strictness: duplicate JSON keys, bool schema, undeclared nested key rejected
    raw_inv_text = rqg._GATE_INVENTORY_PATH.read_text(encoding="utf-8")
    inv_obj = rqg._load_reviewed_inventory_bytes(raw_inv_text.encode("utf-8"))
    with pytest.raises(ValueError, match="duplicate JSON key"):
        rqg._load_reviewed_inventory_bytes(b'{"schema_version":1,"schema_version":1}')
    bad_bool_inv = copy.deepcopy(inv_obj)
    bad_bool_inv["schema_version"] = True
    with pytest.raises(ValueError):
        rqg._load_reviewed_inventory_bytes(json.dumps(bad_bool_inv).encode("utf-8"))
    bad_nested_inv = copy.deepcopy(inv_obj)
    bad_nested_inv["populations"]["rogue_tier"] = []
    with pytest.raises(ValueError, match="undeclared"):
        rqg._load_reviewed_inventory_bytes(json.dumps(bad_nested_inv).encode("utf-8"))

    # 4. Task 5.3: Consolidated tier registry includes combined (`not ahk and not clone`) & static exclusion parity
    assert "combined" in rqg.TIER_CHOICES
    assert "combined" in rqg._TIER_SPECS
    assert "combined" in rqg._CERTIFYING_FULL_TIERS
    comb_spec = rqg._TIER_SPECS["combined"]
    assert comb_spec.pytest_args[:2] == ("-m", "not ahk and not clone")
    assert comb_spec.selector("tests/unit/a.py::t", frozenset({"unit"})) is True
    assert comb_spec.selector("tests/static/a.py::t", frozenset({"static"})) is True
    assert comb_spec.selector("tests/ahk/a.py::t", frozenset({"ahk"})) is False
    assert comb_spec.selector("tests/integration/a.py::t", frozenset({"integration", "clone"})) is False
    assert rqg._validate_inventory_partitions(rqg._TIER_SPECS["pytest:static"], inv_obj) == []
    assert rqg._validate_inventory_partitions(comb_spec, inv_obj) == []


def test_step719_phase5_g4_private_holdout_baseline_and_e7_certification_controls(tmp_path: Path, capsys):
    """Step 7.19 Phase 5 Tasks 5.4, 5.5, 5.6: private holdout digest baseline & E7 artifact reconciliation."""
    import copy
    import hashlib
    import scripts.benchmark_release_interactions as bench
    import profiling.run_goldens as goldens
    import scripts.run_quality_gate as rqg

    # 1. Task 5.4 (G4): In-tree holdout rejected for certifying mode; synthetic mode tests A+B, A+C, A, edit, removal
    ho_dir = tmp_path / "syn_holdout"
    ho_dir.mkdir(parents=True)
    test_file = ho_dir / "test_private_secret_case.py"
    ab_src = "def test_secret_alpha():\n    assert 1 == 1\n\ndef test_secret_beta():\n    assert 2 == 2\n"
    test_file.write_text(ab_src, encoding="utf-8")
    ab_bytes = test_file.read_bytes()
    ho_inv = {
        "schema_version": 1,
        "reviewed_revision": "syn-rev-1",
        "test_files": {
            "test_private_secret_case.py": {
                "sha256": hashlib.sha256(ab_bytes).hexdigest(),
                "bytes": len(ab_bytes),
            }
        },
        "support_files": {},
        "total_collected": 2,
        "node_ids": [
            "test_private_secret_case.py::test_secret_alpha",
            "test_private_secret_case.py::test_secret_beta",
        ],
        "item_markers": {
            "test_private_secret_case.py::test_secret_alpha": [],
            "test_private_secret_case.py::test_secret_beta": [],
        },
    }
    inv_file = ho_dir / "holdout_inventory.json"
    inv_file.write_text(json.dumps(ho_inv, indent=2), encoding="utf-8")

    env_ho = dict(os.environ)
    env_ho[rqg.HOLDOUT_ENV_VAR] = str(ho_dir)
    env_ho.pop("PYTEST_ADDOPTS", None)

    # In-tree and %TEMP% substitute roots MUST both fail certifying holdout mode (synthetic_fixture_mode=False)
    capsys.readouterr()
    assert rqg._run_holdout(compact=True, env=env_ho, synthetic_fixture_mode=False) == 1
    assert "outside public repository" in capsys.readouterr().out
    env_in_repo = dict(env_ho, **{rqg.HOLDOUT_ENV_VAR: str(ROOT_DIR / "tests")})
    assert rqg._run_holdout(compact=True, env=env_in_repo, synthetic_fixture_mode=False) == 1
    assert "outside public repository" in capsys.readouterr().out

    # Explicit non-certifying fixture mode passes A+B without leaking private IDs or filenames!
    assert rqg._run_holdout(compact=True, env=env_ho, synthetic_fixture_mode=True) == 0
    out_ab = capsys.readouterr().out
    assert "non-certifying" in out_ab
    assert "test_secret_alpha" not in out_ab and "test_private_secret_case" not in out_ab

    # A+C swap, A alone, same-ID assertion edit, and file removal MUST all fail against original baseline!
    for case_label, new_src in (
        ("A+C_swap", "def test_secret_alpha():\n    assert 1 == 1\n\ndef test_secret_gamma():\n    assert 2 == 2\n"),
        ("A_alone", "def test_secret_alpha():\n    assert 1 == 1\n"),
        (
            "same_id_assertion_edit",
            "def test_secret_alpha():\n    assert 1 == 1\n\ndef test_secret_beta():\n    assert 3 == 3\n",
        ),
    ):
        test_file.write_text(new_src, encoding="utf-8")
        assert rqg._run_holdout(compact=True, env=env_ho, synthetic_fixture_mode=True) == 1, case_label
        out_fail = capsys.readouterr().out
        assert "test_secret_alpha" not in out_fail and "test_private_secret_case" not in out_fail

    test_file.unlink()
    assert rqg._run_holdout(compact=True, env=env_ho, synthetic_fixture_mode=True) == 1
    capsys.readouterr()

    # 2. Tasks 5.5 & 5.6 (G5): Benchmark failure sets release_certifying=False; parent rejects stdout-only & faults
    bad_bench_dir = tmp_path / "e7_bad_bench"
    bench_proc = subprocess.run(
        [
            sys.executable, str(ROOT_DIR / "scripts" / "benchmark_release_interactions.py"),
            "--sizes", "10", "--samples", "1", "--budget-scale", "0.000001",
            "--output", str(bad_bench_dir), "--run-id", "bench-neg-1",
        ],
        cwd=ROOT_DIR, capture_output=True, text=True, timeout=120,
    )
    assert bench_proc.returncode == 1
    bad_meas = json.loads((bad_bench_dir / "measurements.json").read_text(encoding="utf-8"))
    assert bad_meas["finalized"] is True and bad_meas["release_certifying"] is False
    assert bad_meas["exit_code"] == 1 and len(bad_meas["budget_violations"]) > 0

    # Stdout-only "[PASS] setup only" without real artifact MUST fail parent E7 evaluation!
    fake_pass = rqg.StepOutcome("E7:benchmarks", True, 0.1, "[PASS] setup only", details="[PASS] setup only")
    assert rqg._evaluate_e7_step_outcome(fake_pass).ok is False
    assert rqg._evaluate_e7_step_outcome(
        fake_pass, artifact_path=bad_bench_dir / "measurements.json", expected_run_id="bench-neg-1"
    ).ok is False

    # Build valid release-profile benchmark artifact and verify single-fault rejections
    def _sample_stats(n: int = 7) -> dict[str, Any]:
        return {"samples_ms": [1.0] * n, "p50_ms": 1.0, "p95_ms": 1.0}

    valid_bench = {
        "schema_version": 1,
        "run_id": "e7-b-ok",
        "head": "deadbeef",
        "finalized": True,
        "exit_code": 0,
        "enforce_budgets": True,
        "release_profile": True,
        "release_certifying": True,
        "sizes": list(bench.RELEASE_BENCH_SIZES),
        "samples": bench.RELEASE_BENCH_SAMPLES,
        "budget_scale": bench.RELEASE_BUDGET_SCALE,
        "budget_violations": [],
        "firewall_violations": [],
        "firewall_violation_total": 0,
        "error": None,
        "browser": [
            {
                "rows": sz,
                "mode": md,
                "python_render_ms": 10.0,
                "page_initialize_ms": 50.0,
                "invariants": {"rows": sz, "no_page_errors": True},
                "operations": {op: _sample_stats(7) for op in bench.REQUIRED_BROWSER_OPERATIONS},
            }
            for sz in bench.RELEASE_BENCH_SIZES
            for md in bench.REQUIRED_BROWSER_MODES
        ],
        "storage": [
            {
                "backend": bk,
                "rows": sz,
                "cold": _sample_stats(1),
                "warm": _sample_stats(7),
                "two_clients": _sample_stats(7),
                "eight_clients": _sample_stats(7),
            }
            for bk in bench.REQUIRED_STORAGE_BACKENDS
            for sz in bench.RELEASE_BENCH_SIZES
        ],
    }
    vb_path = tmp_path / "valid_bench.json"
    vb_path.write_text(json.dumps(valid_bench), encoding="utf-8")
    assert rqg._verify_e7_benchmark_artifact(vb_path, expected_run_id="e7-b-ok", expected_head="deadbeef")[0] is True

    for b_label, b_mut in (
        ("stale_run", lambda d: d.__setitem__("run_id", "stale")),
        ("scaled_profile", lambda d: d.__setitem__("budget_scale", 2.0)),
        ("subset_sizes", lambda d: d.__setitem__("sizes", [100])),
        ("short_samples", lambda d: d["browser"][0]["operations"]["idle"].__setitem__("samples_ms", [1.0, 1.0])),
        ("diag_mode", lambda d: d.__setitem__("enforce_budgets", False)),
        ("budget_breach", lambda d: d["browser"][0]["operations"]["idle"].__setitem__("p95_ms", 99999.0)),
    ):
        m_obj = copy.deepcopy(valid_bench)
        b_mut(m_obj)
        mp = tmp_path / f"b_{b_label}.json"
        mp.write_text(json.dumps(m_obj), encoding="utf-8")
        assert (
            rqg._verify_e7_benchmark_artifact(mp, expected_run_id="e7-b-ok", expected_head="deadbeef")[0] is False
        ), b_label

    # Golden artifact: valid 10 non-dry fixtures passes; dry-run, <10, duplicate, 0 html_bytes, stale run fail
    valid_gold = {
        "schema_version": 1,
        "run_id": "e7-g-ok",
        "finalized": True,
        "status": "pass",
        "checks_passed": True,
        "dry_run": False,
        "release_certifying": True,
        "firewall_violations": [],
        "firewall_violation_total": 0,
        "completeness_errors": [],
        "error": None,
        "runs": [
            {
                "fixture": fx_name,
                "checks_passed": True,
                "dry_run": False,
                "html_bytes": 1024,
                "db_sentence_count": bounds[0],
                "db_word_count": 10,
                "elapsed_ms": 12.5,
            }
            for fx_name, bounds in goldens.GOLDEN_FIXTURE_BOUNDS.items()
        ],
    }
    vg_path = tmp_path / "valid_gold.json"
    vg_path.write_text(json.dumps(valid_gold), encoding="utf-8")
    assert rqg._verify_e7_golden_artifact(vg_path, expected_run_id="e7-g-ok")[0] is True

    for g_label, g_mut in (
        ("dry_run", lambda d: d.__setitem__("dry_run", True)),
        ("subset_9", lambda d: d.__setitem__("runs", d["runs"][:-1])),
        ("duplicate_fixture", lambda d: d["runs"].__setitem__(9, dict(d["runs"][0]))),
        ("zero_html", lambda d: d["runs"][0].__setitem__("html_bytes", 0)),
        ("stale_run", lambda d: d.__setitem__("run_id", "stale")),
    ):
        g_obj = copy.deepcopy(valid_gold)
        g_mut(g_obj)
        gp = tmp_path / f"g_{g_label}.json"
        gp.write_text(json.dumps(g_obj), encoding="utf-8")
        assert rqg._verify_e7_golden_artifact(gp, expected_run_id="e7-g-ok")[0] is False, g_label

    gold_head = "a" * 40
    vg_head_path = tmp_path / "valid_gold_head.json"
    vg_head_path.write_text(json.dumps(dict(valid_gold, head=gold_head)), encoding="utf-8")
    assert rqg._verify_e7_golden_artifact(
        vg_head_path, expected_run_id="e7-g-ok", expected_head=gold_head
    )[0] is True
    assert rqg._verify_e7_golden_artifact(
        vg_head_path, expected_run_id="e7-g-ok", expected_head="b" * 40
    )[0] is False
    assert rqg._verify_e7_golden_artifact(
        vg_path, expected_run_id="e7-g-ok", expected_head=gold_head
    )[0] is False


def test_step719_phase5_e2_budget_e0_parallel_and_g7_e1_purity_enforcement(tmp_path: Path, capsys):
    """Step 7.19 Phase 5 Tasks 5.7 & 5.9: E2 <45s + 12 UCs, E0 all-worker reporting, E1 purity & <15s budget."""
    import scripts.run_quality_gate as rqg

    # 1. Task 5.7: Deterministic E2 <45s wall budget (below/at/above) and 12 smoke UCs check
    smoke_12 = [f"tests/e2e/test_e2e_{idx:02d}_smoke.py::test_smoke_{idx:02d}[chromium]" for idx in range(1, 13)]
    assert rqg._check_e2_wall_budget_and_smoke_ucs(
        "E2", smoke_12, wall_elapsed=44.99, max_wall_seconds=45.0, require_smoke_ucs=True
    ) == []
    assert rqg._check_e2_wall_budget_and_smoke_ucs(
        "E2", smoke_12, wall_elapsed=45.00, max_wall_seconds=45.0, require_smoke_ucs=True
    ) != []
    assert rqg._check_e2_wall_budget_and_smoke_ucs(
        "E2", smoke_12, wall_elapsed=45.50, max_wall_seconds=45.0, require_smoke_ucs=True
    ) != []
    assert rqg._check_e2_wall_budget_and_smoke_ucs(
        "E2", smoke_12[:-1], wall_elapsed=10.0, max_wall_seconds=45.0, require_smoke_ucs=True
    ) != []

    # 2. Task 5.7: Real parallel ThreadPoolExecutor E0 runner reports ALL worker results including multiple failures
    real_parallel_steps = (
        ("flake8:canonical", lambda: rqg.StepOutcome("flake8:canonical", False, 0.2, "fail-1", details="RULE: fail-1")),
        ("node --check", lambda: rqg.StepOutcome("node --check", True, 0.1, "pass-2")),
        ("openspec:validate", lambda: (_ for _ in ()).throw(RuntimeError("boom-3"))),
    )
    for compact_flag in (True, False):
        capsys.readouterr()
        rc_e0 = rqg._run_e0(
            compact=compact_flag,
            compile_fn=lambda: rqg.StepOutcome("py_compile", True, 0.1, "ok"),
            parallel_fn=lambda allow_skip: rqg._run_e0_parallel_checks(
                allow_skip=allow_skip, steps=real_parallel_steps
            ),
            optional_fn=lambda: [],
        )
        assert rc_e0 == 1
        out_e0 = capsys.readouterr().out
        assert "flake8:canonical" in out_e0 and "node --check" in out_e0 and "openspec:validate" in out_e0
        assert "boom-3" in out_e0

    # 3. Task 5.9 (G7): Real runtime E1 purity sentinel rejects direct, helper, fixture, and mock violations
    # while excluding framework bookkeeping (tests/conftest.py autouse setup/teardown + import machinery)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT_DIR)
    env.pop("PYTEST_ADDOPTS", None)

    def _run_e1_child(name: str, code: str) -> tuple[int, dict[str, Any]]:
        tf = tmp_path / f"test_e1_{name}.py"
        tf.write_text(code, encoding="utf-8")
        rep_p = tmp_path / f"rep_e1_{name}.json"
        p = subprocess.run(
            [
                sys.executable, "-m", "pytest", str(tf),
                "-o", "addopts=", "-p", "scripts.quality_gate_report_plugin",
                "--kw-gate-report", str(rep_p),
                "--kw-gate-run-id", f"e1-{name}",
                "--kw-gate-mode", "execute",
                "--kw-gate-repo-root", str(ROOT_DIR),
                "--kw-gate-enforce-e1-purity",
                "--basetemp", str(tmp_path / f"bt_{name}"),
                "-q",
            ],
            cwd=ROOT_DIR, env=env, capture_output=True, text=True, timeout=30,
        )
        return p.returncode, json.loads(rep_p.read_text(encoding="utf-8"))

    rc_pure, rep_pure = _run_e1_child(
        "pure",
        "def test_pure():\n    import json\n    assert json.loads('[1, 2, 3]') == [1, 2, 3]\n",
    )
    assert rc_pure == 0 and rep_pure["e1_purity_enforced"] is True and rep_pure["e1_purity_violations"] == []

    rc_file, rep_file = _run_e1_child(
        "file", f"def test_bad_file():\n    open({str(tmp_path / 'x.txt')!r}, 'w').close()\n"
    )
    assert rc_file != 0 and any("file_io:open" in v["operation"] for v in rep_file["e1_purity_violations"])

    rc_sub, rep_sub = _run_e1_child(
        "subproc",
        "import subprocess, sys\n"
        "def _helper():\n    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n"
        "def test_bad_helper():\n    _helper()\n",
    )
    assert rc_sub != 0 and any("subprocess.Popen" in v["operation"] for v in rep_sub["e1_purity_violations"])

    rc_fix, rep_fix = _run_e1_child("fixture", "def test_bad_fix(tmp_path):\n    assert tmp_path is not None\n")
    assert rc_fix != 0 and any("fixture:tmp_path" in v["operation"] for v in rep_fix["e1_purity_violations"])

    rc_ind_fix, rep_ind_fix = _run_e1_child(
        "indirect_fixture",
        "import pytest\n"
        "@pytest.fixture\n"
        "def sneaky_io():\n"
        f"    open({str(tmp_path / 'sneaky.txt')!r}, 'w').close()\n"
        "    return 1\n"
        "def test_bad_ind_fix(sneaky_io):\n"
        "    assert sneaky_io == 1\n",
    )
    assert rc_ind_fix != 0 and any("file_io:open" in v["operation"] for v in rep_ind_fix["e1_purity_violations"])

    rc_mock, rep_mock = _run_e1_child(
        "mock", "from unittest.mock import MagicMock\ndef test_bad_mock():\n    assert MagicMock() is not None\n"
    )
    assert rc_mock != 0 and any("mock:" in v["operation"] for v in rep_mock["e1_purity_violations"])

    # 4. Task 5.9 (G7): Deterministic E1 <15s monotonic budget (below/at/above + missing timing)
    nid = rep_pure["selected"][0]
    ok_p = rqg.StepOutcome("E1", True, 16.0, "1 passed in 14.99s", details="1 passed in 14.99s")
    for dur_val, exp_ok in ((14.99, True), (15.00, False), (15.01, False), (None, False)):
        bp = tmp_path / f"e1_dur_{dur_val}.json"
        r_copy = dict(rep_pure, session_duration_s=dur_val)
        bp.write_text(json.dumps(r_copy), encoding="utf-8")
        res_out = rqg._verify_tier_execution_report(
            "E1", bp, "e1-pure", [nid], [],
            allow_skip=False, hint="h", elapsed=16.0, proc_outcome=ok_p,
            expected_item_markers={nid: []}, expected_repo_root=ROOT_DIR,
            enforce_e1_purity=True, max_session_seconds=15.0,
        )
        assert res_out.ok is exp_ok, (dur_val, res_out.summary, res_out.details)
        if exp_ok:
            assert "session=14.99s, parent_overhead=1.01s" in res_out.summary


def test_step719_phase7_snapshot_check_candidate_detached_bundle_remote_and_tag_controls(tmp_path: Path):
    """Step 7.19 Phase 7 Tasks 7.1-7.3 & 7.6: Controlled 20/15-repo candidate, bundle, remote, receipt & tag tests."""
    import copy
    import shutil

    from scripts import run_quality_gate as rqg
    from scripts import snapshot_check as sc

    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    # Build a single bare template repo and clone all 20 synthetic repositories + 15 bare origins inside tmp_path
    tpl_work = tmp_path / "_tpl_work"
    tpl_work.mkdir()
    _git(tpl_work, "init", "-b", "main")
    _git(tpl_work, "config", "user.email", "test@example.invalid")
    _git(tpl_work, "config", "user.name", "Test")
    (tpl_work / "README.md").write_text("ok\n", encoding="utf-8")
    _git(tpl_work, "add", "README.md")
    _git(tpl_work, "commit", "-m", "initial")

    repos_root = tmp_path / "repos"
    origins_root = tmp_path / "origins"
    repos_root.mkdir()
    origins_root.mkdir()

    registry: dict[str, Path] = {}
    commits_map: dict[str, tuple[str, str]] = {}
    branches_map: dict[str, str] = {}
    for name in sorted(sc.EXPECTED_REGISTRY_20_NAMES):
        bare = origins_root / f"{name}.git"
        _git(origins_root, "clone", "--bare", str(tpl_work), str(bare))
        work = repos_root / name
        _git(repos_root, "clone", str(bare), str(work))
        _git(work, "config", "user.email", "test@example.invalid")
        _git(work, "config", "user.name", "Test")
        if name == "autohotkey":
            (work / "kardenwort-window").mkdir()
            (work / "kardenwort-window" / "main.ahk").write_text("; ok\n", encoding="utf-8")
            _git(work, "add", "kardenwort-window/main.ahk")
            _git(work, "commit", "-m", "ahk subtree")
            _git(work, "push", "origin", "main")
        registry[name] = work
        commits_map[name] = (_git(work, "rev-parse", "HEAD"), _git(work, "rev-parse", "HEAD^{tree}"))
        branches_map[name] = "main"

    # 1. Task 7.2: AST-only multi-repo-sync.py loader NEVER executes module code
    sync_py = tmp_path / "multi-repo-sync.py"
    reg_literal = "{\n" + "\n".join(f"    {k!r}: {str(v)!r}," for k, v in sorted(registry.items())) + "\n}"
    sync_py.write_text(f"raise SystemExit('MUST_NOT_EXECUTE')\nREPOS = {reg_literal}\n", encoding="utf-8")
    loaded_reg = sc.load_sync_registry_readonly(sync_py)
    assert set(loaded_reg.keys()) == sc.EXPECTED_REGISTRY_20_NAMES

    # Build matching release log
    log_rows = "\n".join(
        f"{n} clean main {commits_map[n][0][:9]} msg -" for n in sorted(sc.EXPECTED_REGISTRY_20_NAMES)
    )
    rel_log_txt = (
        "## Release 20261224061000 (2026-12-24 06:10:00)\n\n"
        f"```text\nREPOSITORY STATUS BRANCH COMMIT MESSAGE TAGS\n{log_rows}\n```\n"
    )

    # Healthy candidate verification succeeds with 0 errors
    cand_ok = sc.verify_candidate_repositories(
        loaded_reg,
        recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES),
        expected_branches=branches_map,
        release_log_text=rel_log_txt,
    )
    assert cand_ok["ok"] is True, cand_ok["errors"]

    # Task 7.2 negative controls: missing path, unreadable status, wrong branch, dirty tree, excluded utility, log drift
    bad_missing = dict(loaded_reg, **{"kardenwort-desk": tmp_path / "does-not-exist"})
    assert any("missing repository path" in e for e in sc.verify_candidate_repositories(bad_missing)["errors"])

    non_git = tmp_path / "non_git_repo"
    non_git.mkdir()
    bad_unreadable = dict(loaded_reg, **{"kardenwort-core": non_git})
    assert any("unreadable git status" in e for e in sc.verify_candidate_repositories(bad_unreadable)["errors"])

    assert any(
        "wrong branch" in e
        for e in sc.verify_candidate_repositories(loaded_reg, expected_branches={"kardenwort-desk": "other"})["errors"]
    )
    assert any(
        "excluded personal utility" in e
        for e in sc.verify_candidate_repositories(
            loaded_reg, recovery_members=[*(sc.EXPECTED_RECOVERY_15_NAMES - {"argo"}), "zid"]
        )["errors"]
    )
    bad_log = rel_log_txt.replace(commits_map["kardenwort-desk"][0][:9], "000000000", 1)
    assert any(
        "history-log predecessor drift" in e
        for e in sc.verify_candidate_repositories(loaded_reg, release_log_text=bad_log)["errors"]
    )

    dirty_probe = registry["kardenwort-desk"] / "untracked_dirty.tmp"
    dirty_probe.write_text("dirty\n", encoding="utf-8")
    try:
        assert any("dirty working tree" in e for e in sc.verify_candidate_repositories(loaded_reg)["errors"])
    finally:
        dirty_probe.unlink()

    # 2. Task 7.1: Orchestration controls (in-tree dir, reused dir, wrong interpreter, unexplained retry, --allow-skip)
    assert rqg.main(["--tier", "snapshot-check", "--allow-skip"]) == 1

    def _stub_stage(name: str, _log_dir: Path) -> dict[str, Any]:
        is_full = name in sc._FULL_SCOPE_CERTIFYING_STAGES
        return {
            "name": name, "ok": True, "certifying": is_full,
            "measured_scope": "full" if is_full else "core",
            "parent_exit": 0, "child_exit": 0, "protected_deltas": 0, "elapsed_s": 0.01,
        }

    # Attempt dir inside a participating source repo MUST fail
    rc_in, res_in = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR, mode="rehearsal", output_dir=registry["vault"] / "bad_inside",
        registry=loaded_reg, stage_runner=_stub_stage, run_bundle_drill=False,
    )
    assert rc_in == 1 and "overlaps" in str(res_in.get("error"))

    # Clean external attempt with full 15/15 real offline bundle restore (zero external/network calls)!
    ext_root = tmp_path / "external_private_evidence"
    attempt_1 = ext_root / "attempt-1"
    rc_1, rec_1 = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR,
        mode="final",
        output_dir=attempt_1,
        registry=loaded_reg,
        stage_runner=_stub_stage,
        expected_python=Path(sys.executable),
        release_log_text=rel_log_txt,
        run_bundle_drill=True,
    )
    assert rc_1 == 0, rec_1["blocking_errors"]
    assert rec_1["finalized"] is True and rec_1["bundle_restore_proof"]["ok"] is True
    assert "remote_head_proof" not in rec_1
    assert (attempt_1 / "owner_15_target_handoff.md").is_file()

    # Reused attempt dir MUST fail
    rc_reuse, res_reuse = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR, mode="rehearsal", output_dir=attempt_1,
        registry=loaded_reg, stage_runner=_stub_stage, run_bundle_drill=False,
    )
    assert rc_reuse == 1 and "reused" in str(res_reuse.get("error"))

    # Wrong interpreter + unexplained retry (attempt-2 without retry_reason) MUST fail
    attempt_2 = ext_root / "attempt-2"
    rc_bad, rec_bad = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR, mode="rehearsal", output_dir=attempt_2,
        registry=loaded_reg, stage_runner=_stub_stage,
        expected_python=tmp_path / "wrong_python.exe",
        run_bundle_drill=False,
    )
    assert rc_bad == 1
    assert any("wrong Python interpreter" in e for e in rec_bad["blocking_errors"])
    assert any("unexplained retry" in e for e in rec_bad["blocking_errors"])
    assert not (attempt_2 / "owner_15_target_handoff.md").exists()

    # Gate admission MUST reject unauthorized PYTEST_ADDOPTS before entering --tier snapshot-check
    prev_addopts = os.environ.get("PYTEST_ADDOPTS")
    os.environ["PYTEST_ADDOPTS"] = "-k bypass"
    try:
        assert rqg.main(["--tier", "snapshot-check"]) == 1
    finally:
        if prev_addopts is None:
            os.environ.pop("PYTEST_ADDOPTS", None)
        else:
            os.environ["PYTEST_ADDOPTS"] = prev_addopts

    # Snapshot stage accounting preserves exact non-zero returncode and rejects duplicate JSON keys in pm_*.json
    dup_pm = tmp_path / "pm_dup.json"
    dup_pm.write_text('{"deltas_count": 1, "deltas_count": 0}', encoding="utf-8")
    assert rqg._load_stage_protected_manifest(dup_pm) == {}
    to_rec = rqg._build_snapshot_stage_record(
        "E1", ["py"], "2026-12-24T00:00:00+00:00", 1.0,
        rqg.StepOutcome("snapshot:E1", False, 1.0, "timeout", returncode=124),
        dup_pm, tmp_path / "e1.log", {},
    )
    assert to_rec["parent_exit"] == 124 and to_rec["child_exit"] == 124 and to_rec["ok"] is False

    # Explained retry succeeds on attempt-3
    attempt_3 = ext_root / "attempt-3"
    rc_exp, rec_exp = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR, mode="rehearsal", output_dir=attempt_3,
        registry=loaded_reg, stage_runner=_stub_stage,
        expected_python=Path(sys.executable),
        retry_reason="recovered after quiet window",
        run_bundle_drill=False,
    )
    assert rc_exp == 0, rec_exp["blocking_errors"]

    # 3. Tasks 7.3 & 7.6: Detached manifest/receipt verification + dry-rehearsal invalidation on later Vault commit
    m_path = attempt_1 / "snapshot_manifest.json"
    r_path = attempt_1 / "snapshot_receipt.json"
    # Promote independent_verdict and eligible_for_final_snapshot on a detached copy for legacy embedded verification
    r_green = tmp_path / "external_private_evidence" / "receipt_green.json"
    r_data = json.loads(r_path.read_text(encoding="utf-8"))
    r_data["independent_verdict"] = "GREEN"
    r_data["eligible_for_final_snapshot"] = True
    r_green.write_text(json.dumps(r_data, indent=2), encoding="utf-8")

    rec_heads_15 = {n: commits_map[n] for n in sc.EXPECTED_RECOVERY_15_NAMES}
    src_roots = list(loaded_reg.values())
    ok_det, errs_det = sc.verify_detached_release_evidence(
        m_path, r_green, current_candidate_heads=rec_heads_15, source_roots=src_roots, expected_mode="final"
    )
    assert ok_det is True and errs_det == [], errs_det

    # Duplicate JSON keys in detached manifest/receipt MUST be rejected fail-fast
    dup_rec_p = ext_root / "receipt_dup_keys.json"
    dup_rec_p.write_text('{"ok": false, "ok": true}', encoding="utf-8")
    ok_dup_r, errs_dup_r = sc.verify_detached_release_evidence(
        m_path, dup_rec_p, current_candidate_heads=rec_heads_15, source_roots=src_roots, expected_mode="final"
    )
    assert ok_dup_r is False and any("duplicate JSON key" in e for e in errs_dup_r)

    # Negative controls: pending slot, interrupted run, partial bundle recovery (14/15), wrong tree, failed stage,
    # receipt ok=False, incomplete ladder, blocking_errors, provisional on final, post-run drift, run_id mismatch
    assert r_data["stages"][5]["name"] == "combined"
    for label, mut_fn in (
        ("pending_slot", lambda d: d.__setitem__("independent_verdict", "pending")),
        ("interrupted", lambda d: d.__setitem__("finalized", False)),
        ("receipt_not_ok", lambda d: d.__setitem__("ok", False)),
        ("incomplete_ladder", lambda d: d.__setitem__("complete_ladder", False)),
        ("blocking_errors", lambda d: d.__setitem__("blocking_errors", ["vault dirty"])),
        ("provisional_final", lambda d: d.__setitem__("provisional", True)),
        ("post_run_drift", lambda d: d.__setitem__("after_candidate_unchanged", False)),
        ("stage_failed", lambda d: d["stages"][3].__setitem__("ok", False)),
        ("stage_bool_exit", lambda d: d["stages"][0].__setitem__("parent_exit", False)),
        ("stage_deltas", lambda d: d["stages"][0].__setitem__("protected_deltas", 1)),
        ("full_stage_not_certifying", lambda d: d["stages"][5].__setitem__("certifying", False)),
        ("full_stage_core_scope", lambda d: d["stages"][5].__setitem__("measured_scope", "core")),
        ("partial_bundle", lambda d: d["bundle_restore_proof"]["results"].pop("argo")),
        (
            "wrong_tree",
            lambda d: d["bundle_restore_proof"]["results"]["kardenwort-desk"].__setitem__(
                "verified_tree_sha", "0" * 40
            ),
        ),
    ):
        mut_d = copy.deepcopy(r_data)
        mut_fn(mut_d)
        mp = ext_root / f"receipt_{label}.json"
        mp.write_text(json.dumps(mut_d, indent=2), encoding="utf-8")
        ok_m, _ = sc.verify_detached_release_evidence(
            m_path, mp, current_candidate_heads=rec_heads_15, source_roots=src_roots, expected_mode="final"
        )
        assert ok_m is False, label

    # Receipt copied inside Vault tree MUST be rejected (final evidence must live outside all 15 histories)
    in_vault_r = registry["vault"] / "leaked_receipt.json"
    shutil.copy2(r_green, in_vault_r)
    try:
        ok_in_v, errs_in_v = sc.verify_detached_release_evidence(
            m_path, in_vault_r, current_candidate_heads=rec_heads_15, source_roots=src_roots, expected_mode="final"
        )
        assert ok_in_v is False and any("inside participating source" in e for e in errs_in_v)
    finally:
        in_vault_r.unlink()

    # Later Vault commit invalidates prior eligibility (Task 7.6)
    (registry["vault"] / "later.md").write_text("later vault commit\n", encoding="utf-8")
    _git(registry["vault"], "add", "later.md")
    _git(registry["vault"], "commit", "-m", "later vault commit")
    new_vault_c = _git(registry["vault"], "rev-parse", "HEAD")
    new_vault_t = _git(registry["vault"], "rev-parse", "HEAD^{tree}")
    later_heads = dict(rec_heads_15, vault=(new_vault_c, new_vault_t))
    ok_later, errs_later = sc.verify_detached_release_evidence(
        m_path, r_green, current_candidate_heads=later_heads, source_roots=src_roots, expected_mode="final"
    )
    assert ok_later is False and any("stale revision/tree for vault" in e for e in errs_later)

    # Strict Vault merge-base --is-ancestor: real ancestor passes; divergent side-branch commit is rejected cleanly!
    cand_anc = sc.verify_candidate_repositories(
        loaded_reg, recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES), release_log_text=rel_log_txt
    )
    assert cand_anc["ok"] is True and cand_anc["errors"] == [], cand_anc["errors"]
    _git(registry["vault"], "checkout", "-b", "side-divergent", commits_map["vault"][0])
    (registry["vault"] / "side.md").write_text("divergent\n", encoding="utf-8")
    _git(registry["vault"], "add", "side.md")
    _git(registry["vault"], "commit", "-m", "divergent side commit")
    side_c = _git(registry["vault"], "rev-parse", "HEAD")
    _git(registry["vault"], "checkout", "main")
    div_log = rel_log_txt.replace(
        f"vault clean main {commits_map['vault'][0][:9]}", f"vault clean main {side_c[:9]}", 1
    )
    cand_div = sc.verify_candidate_repositories(
        loaded_reg, recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES), release_log_text=div_log
    )
    assert cand_div["ok"] is False and any("history-log predecessor drift for vault" in e for e in cand_div["errors"])

    # 4. Task 7.3 & 7.6: Local peeled tag verification (partial or mismatched tag set cannot unlock Step 8!)
    rec_paths_15 = {n: registry[n] for n in sc.EXPECTED_RECOVERY_15_NAMES}
    approved_15 = {n: commits_map[n][0] for n in sc.EXPECTED_RECOVERY_15_NAMES}
    tag_name = "20261224-test-snapshot"
    # Tag only 14/15 locally first (omit vault) -> partial tag set fails!
    for n in sorted(sc.EXPECTED_RECOVERY_15_NAMES - {"vault"}):
        _git(registry[n], "tag", "-a", tag_name, approved_15[n], "-m", "snapshot")
    tag_partial = sc.verify_coordinated_snapshot_tag(tag_name, rec_paths_15, approved_15)
    assert tag_partial["ok"] is False and tag_partial["members_matched"] == 14
    assert tag_partial["step8_unlocked"] is False
    assert any("vault" in line for line in tag_partial["reconciliation_list"])

    # Tag vault locally at WRONG (later) commit -> stale/mismatched tag target fails!
    _git(registry["vault"], "tag", "-a", tag_name, new_vault_c, "-m", "wrong target")
    tag_wrong = sc.verify_coordinated_snapshot_tag(tag_name, rec_paths_15, approved_15)
    assert tag_wrong["ok"] is False and any("vault" in line for line in tag_wrong["reconciliation_list"])

    # Tag all 15 locally on exact approved commit -> 15/15 passes offline with zero network calls!
    tag_exact = "20261224-exact-snapshot"
    for n in sorted(sc.EXPECTED_RECOVERY_15_NAMES):
        _git(registry[n], "tag", "-a", tag_exact, approved_15[n], "-m", "exact snapshot")
    tag_full = sc.verify_coordinated_snapshot_tag(tag_exact, rec_paths_15, approved_15)
    assert tag_full["ok"] is True and tag_full["members_matched"] == 15 and tag_full["step8_unlocked"] is False

    # 5. Windows MAX_PATH (>260 chars) extended-length cleanup helper removes deeply nested trees cleanly
    lp_root = tmp_path / "longpath_cleanup_probe"
    deep_dir = Path(sc._win_extended_path(lp_root))
    for seg in ("a" * 60, "b" * 60, "c" * 60, "d" * 60):
        deep_dir = deep_dir / seg
    os.makedirs(str(deep_dir), exist_ok=True)
    with open(str(deep_dir / "payload.txt"), "w", encoding="utf-8") as fh:
        fh.write("longpath\n")
    sc._rmtree_longpath_safe(lp_root)
    assert not lp_root.exists()


def test_step720_phase3_snapshot_final_fail_closed_verdict_binding_e1_e7_and_manifest_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.20 Phase 3 Tasks 3.1-3.6: B5 final-mode, immutable verdict, E1 sentinel, E7, & manifest guards."""
    import hashlib
    from profiling import run_goldens as goldens
    from scripts import run_quality_gate as rqg
    from scripts import snapshot_check as sc
    from tests.live_asset_firewall import UnsafeTestStorageError

    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    tpl_work = tmp_path / "_tpl"
    tpl_work.mkdir()
    _git(tpl_work, "init", "-b", "main")
    _git(tpl_work, "config", "user.email", "test@example.invalid")
    _git(tpl_work, "config", "user.name", "Test")
    (tpl_work / "README.md").write_text("ok\n", encoding="utf-8")
    _git(tpl_work, "add", "README.md")
    _git(tpl_work, "commit", "-m", "init")

    repos_root = tmp_path / "repos"
    origins_root = tmp_path / "origins"
    repos_root.mkdir()
    origins_root.mkdir()

    registry: dict[str, Path] = {}
    commits_map: dict[str, tuple[str, str]] = {}
    for name in sorted(sc.EXPECTED_REGISTRY_20_NAMES):
        bare = origins_root / f"{name}.git"
        _git(origins_root, "clone", "--bare", str(tpl_work), str(bare))
        work = repos_root / name
        _git(repos_root, "clone", str(bare), str(work))
        _git(work, "config", "user.email", "test@example.invalid")
        _git(work, "config", "user.name", "Test")
        registry[name] = work
        commits_map[name] = (_git(work, "rev-parse", "HEAD"), _git(work, "rev-parse", "HEAD^{tree}"))

    log_rows = "\n".join(
        f"{n} clean main {commits_map[n][0][:9]} msg -" for n in sorted(sc.EXPECTED_REGISTRY_20_NAMES)
    )
    rel_log_txt = (
        "## Release 20261225113000 (2026-12-25 11:30:00)\n\n"
        f"```text\nREPOSITORY STATUS BRANCH COMMIT MESSAGE TAGS\n{log_rows}\n```\n"
    )
    rel_log_file = tmp_path / "ext_release_log.md"
    rel_log_file.write_text(rel_log_txt, encoding="utf-8")
    ext_root = tmp_path / "ext_attempts"

    def _stub_stage(name: str, _log_dir: Path) -> dict[str, Any]:
        is_full = name in sc._FULL_SCOPE_CERTIFYING_STAGES
        return {
            "name": name, "ok": True, "certifying": is_full,
            "measured_scope": "full" if is_full else "core",
            "parent_exit": 0, "child_exit": 0, "protected_deltas": 0, "elapsed_s": 0.01,
        }

    # 1. Task 3.1: mode="final" fails closed on skipped bundle drill, missing log, or subset stages (100% offline)
    final_bad_cases = (
        ("skip_bundle", dict(run_bundle_drill=False, release_log_path=rel_log_file)),
        ("no_release_log", dict(run_bundle_drill=True, release_log_path=None)),
        (
            "subset_stages",
            dict(run_bundle_drill=True, release_log_path=rel_log_file, stages=("E0",)),
        ),
    )
    for label, kw in final_bad_cases:
        out_dir = ext_root / f"bad_{label}"
        rc_f, rec_f = sc.run_snapshot_check_orchestration(
            repo_root=ROOT_DIR,
            mode="final",
            output_dir=out_dir,
            registry=registry,
            stage_runner=_stub_stage,
            expected_python=Path(sys.executable),
            retry_reason=f"negative control {label}",
            **kw,
        )
        assert rc_f == 1 and rec_f["ok"] is False and rec_f["blocking_errors"], label
        assert (out_dir / "snapshot_receipt.json").is_file(), label
        assert not (out_dir / "owner_15_target_handoff.md").exists(), label

    # 2. Task 3.2: Clean final run + immutable external independent_verdict.json + forged SHA / false-eligible blocks
    clean_dir = ext_root / "clean_final"
    rc_ok, rec_ok = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR,
        mode="final",
        output_dir=clean_dir,
        registry=registry,
        stage_runner=_stub_stage,
        expected_python=Path(sys.executable),
        release_log_path=rel_log_file,
        retry_reason="clean final certification test",
        run_bundle_drill=True,
    )
    assert rc_ok == 0 and rec_ok["ok"] is True, rec_ok["blocking_errors"]
    m_path = clean_dir / "snapshot_manifest.json"
    r_path = clean_dir / "snapshot_receipt.json"
    receipt_sha_before = hashlib.sha256(r_path.read_bytes()).hexdigest()
    rec_heads_15 = {n: commits_map[n] for n in sc.EXPECTED_RECOVERY_15_NAMES}
    src_roots = list(registry.values())

    # Without verdict_path, raw receipt (PENDING / eligible=False) MUST fail
    ok_raw, _ = sc.verify_detached_release_evidence(
        m_path, r_path, current_candidate_heads=rec_heads_15, source_roots=src_roots, expected_mode="final"
    )
    assert ok_raw is False

    # Mutating independent_verdict="GREEN" while leaving eligible_for_final_snapshot=False MUST fail
    r_inelig = ext_root / "receipt_ineligible.json"
    r_inelig_obj = json.loads(r_path.read_text(encoding="utf-8"))
    r_inelig_obj["independent_verdict"] = "GREEN"
    r_inelig_obj["eligible_for_final_snapshot"] = False
    r_inelig.write_text(json.dumps(r_inelig_obj, indent=2), encoding="utf-8")
    ok_inel, errs_inel = sc.verify_detached_release_evidence(
        m_path, r_inelig, current_candidate_heads=rec_heads_15, source_roots=src_roots, expected_mode="final"
    )
    assert ok_inel is False and any("eligible_for_final_snapshot" in e for e in errs_inel)

    # Immutable external verdict artifact passes WITHOUT modifying snapshot_receipt.json
    verdict_path = clean_dir / "independent_verdict.json"
    sc.write_independent_verdict_artifact(
        verdict_path,
        manifest_path=m_path,
        receipt_path=r_path,
        verdict="GREEN",
        auditor_evidence_zid="20261225113500",
        source_roots=src_roots,
    )
    assert hashlib.sha256(r_path.read_bytes()).hexdigest() == receipt_sha_before
    ok_v, errs_v = sc.verify_detached_release_evidence(
        m_path,
        r_path,
        current_candidate_heads=rec_heads_15,
        source_roots=src_roots,
        expected_mode="final",
        verdict_path=verdict_path,
    )
    assert ok_v is True and errs_v == [], errs_v

    # Overwriting existing immutable verdict or writing inside a source repo MUST fail
    with pytest.raises(ValueError, match="already exists"):
        sc.write_independent_verdict_artifact(
            verdict_path,
            manifest_path=m_path,
            receipt_path=r_path,
            verdict="GREEN",
            auditor_evidence_zid="20261225113501",
        )
    with pytest.raises(ValueError, match="inside participating source"):
        sc.write_independent_verdict_artifact(
            registry["vault"] / "bad_verdict.json",
            manifest_path=m_path,
            receipt_path=r_path,
            verdict="GREEN",
            auditor_evidence_zid="20261225113501",
            source_roots=src_roots,
        )

    # Forged top-level receipt SHAs, after_candidate_ok=False, missing release_log_predecessor, & tampered verdict fail
    for field_name in ("desk_commit_sha", "desk_tree_sha", "vault_commit_sha", "vault_tree_sha"):
        forged_r = ext_root / f"forged_{field_name}.json"
        forged_obj = json.loads(r_path.read_text(encoding="utf-8"))
        forged_obj[field_name] = "0" * 40
        forged_obj["independent_verdict"] = "GREEN"
        forged_obj["eligible_for_final_snapshot"] = True
        forged_r.write_text(json.dumps(forged_obj, indent=2), encoding="utf-8")
        ok_fg, errs_fg = sc.verify_detached_release_evidence(
            m_path, forged_r, current_candidate_heads=rec_heads_15, source_roots=src_roots, expected_mode="final"
        )
        assert ok_fg is False and any(field_name in e for e in errs_fg), (field_name, errs_fg)

    for m_label, m_mut in (
        ("after_cand_false", lambda d: d.__setitem__("after_candidate_ok", False)),
        ("missing_rel_log", lambda d: d["candidate"].__setitem__("release_log_predecessor", None)),
    ):
        m_bad_p = ext_root / f"manifest_{m_label}.json"
        m_bad_obj = json.loads(m_path.read_text(encoding="utf-8"))
        m_mut(m_bad_obj)
        m_bad_p.write_text(json.dumps(m_bad_obj, indent=2), encoding="utf-8")
        r_rebound = ext_root / f"receipt_{m_label}.json"
        r_re_obj = json.loads(r_path.read_text(encoding="utf-8"))
        r_re_obj["manifest_sha256"] = hashlib.sha256(m_bad_p.read_bytes()).hexdigest()
        r_re_obj["independent_verdict"] = "GREEN"
        r_re_obj["eligible_for_final_snapshot"] = True
        r_rebound.write_text(json.dumps(r_re_obj, indent=2), encoding="utf-8")
        ok_mb, _ = sc.verify_detached_release_evidence(
            m_bad_p, r_rebound, current_candidate_heads=rec_heads_15, source_roots=src_roots, expected_mode="final"
        )
        assert ok_mb is False, m_label

    v_tamper = ext_root / "verdict_tampered.json"
    v_obj = json.loads(verdict_path.read_text(encoding="utf-8"))
    v_obj["receipt_sha256"] = "0" * 64
    v_tamper.write_text(json.dumps(v_obj, indent=2), encoding="utf-8")
    ok_vt, errs_vt = sc.verify_detached_release_evidence(
        m_path, r_path, current_candidate_heads=rec_heads_15, source_roots=src_roots,
        expected_mode="final", verdict_path=v_tamper,
    )
    assert ok_vt is False and any("receipt_sha256" in e for e in errs_vt)

    # 3. Task 3.3: Post-run release_log_path disk re-read catches mid-run tampering; bundle drill validates branch/root
    tamper_log = tmp_path / "midrun_log.md"
    tamper_log.write_text(rel_log_txt, encoding="utf-8")

    def _tampering_stage(name: str, _log_dir: Path) -> dict[str, Any]:
        if name == "E0":
            tamper_log.write_text(
                rel_log_txt.replace(commits_map["kardenwort-desk"][0][:9], "000000000", 1), encoding="utf-8"
            )
        return _stub_stage(name, _log_dir)

    mid_dir = ext_root / "midrun_tamper"
    rc_mid, rec_mid = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR,
        mode="rehearsal",
        output_dir=mid_dir,
        registry=registry,
        stages=("E0",),
        stage_runner=_tampering_stage,
        expected_python=Path(sys.executable),
        release_log_path=tamper_log,
        retry_reason="mid-run release log tamper probe",
        run_bundle_drill=False,
    )
    assert rc_mid == 1 and rec_mid["after_candidate_unchanged"] is False
    assert any("post-run:" in e for e in rec_mid["blocking_errors"])
    assert not (mid_dir / "owner_15_target_handoff.md").exists()

    rec_paths_15 = {n: registry[n] for n in sc.EXPECTED_RECOVERY_15_NAMES}
    drill_bad_root = sc.run_disconnected_bundle_restore_drill(
        rec_paths_15, rec_heads_15, scratch_root=registry["vault"] / "inside_scratch"
    )
    assert drill_bad_root["ok"] is False and any("overlaps" in e for e in drill_bad_root["errors"])
    drill_bad_branch = sc.run_disconnected_bundle_restore_drill(
        rec_paths_15,
        rec_heads_15,
        scratch_root=ext_root,
        expected_branches={
            n: ("wrong-branch" if n == "kardenwort-desk" else "main") for n in sc.EXPECTED_RECOVERY_15_NAMES
        },
    )
    assert drill_bad_branch["ok"] is False and drill_bad_branch["results"]["kardenwort-desk"]["ok"] is False

    # 4. Task 3.4: Runtime _E1PuritySentinel catches .pyc write, integer fd open, and unittest.mock.patch.dict
    e1_probe_dir = tmp_path / "e1_probe"
    e1_probe_dir.mkdir()
    e1_probe_file = e1_probe_dir / "test_e1_probe.py"
    pyc_target = str(e1_probe_dir / "crafted.pyc")
    e1_probe_file.write_text(
        "import os, unittest.mock\n"
        f"def test_pyc_write():\n    with open({pyc_target!r}, 'wb') as fh:\n        fh.write(b'x')\n"
        "def test_fd_open():\n    r_fd, w_fd = os.pipe()\n    try:\n"
        "        with open(r_fd, 'rb', closefd=False):\n            pass\n"
        "    finally:\n        os.close(r_fd)\n        os.close(w_fd)\n"
        "def test_patch_dict():\n    with unittest.mock.patch.dict(os.environ, {'KW_E1_PROBE': '1'}):\n"
        "        assert os.environ['KW_E1_PROBE'] == '1'\n",
        encoding="utf-8",
    )
    e1_rep = tmp_path / "e1_probe_report.json"
    e1_proc = subprocess.run(
        [
            sys.executable, "-m", "pytest", str(e1_probe_file), "-q",
            "-p", "scripts.quality_gate_report_plugin",
            "--kw-gate-report", str(e1_rep),
            "--kw-gate-run-id", "e1-probe-720",
            "--kw-gate-mode", "execute",
            "--kw-gate-enforce-e1-purity",
            "--kw-gate-repo-root", str(ROOT_DIR),
            f"--basetemp={tmp_path / 'e1_bt'}",
        ],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert e1_proc.returncode == 1
    e1_data = json.loads(e1_rep.read_text(encoding="utf-8"))
    v_by_node = {v["nodeid"].split("::")[-1]: v["operation"] for v in e1_data["e1_purity_violations"]}
    assert "test_pyc_write" in v_by_node and "open(mode=w)" in v_by_node["test_pyc_write"]
    assert "test_fd_open" in v_by_node and "open(fd,mode=r)" in v_by_node["test_fd_open"]
    assert "test_patch_dict" in v_by_node and "patch.dict" in v_by_node["test_patch_dict"]

    # 5. Task 3.4: E7 out-of-bounds golden count, missing HEAD fail-closed, cleanup error, manifest safety, & E6 env
    bad_gold = {
        "schema_version": 1, "run_id": "e7-g-bounds", "finalized": True, "status": "pass",
        "checks_passed": True, "dry_run": False, "release_certifying": True,
        "firewall_violations": [], "firewall_violation_total": 0, "completeness_errors": [], "error": None,
        "runs": [
            {
                "fixture": fx_name, "checks_passed": True, "dry_run": False, "html_bytes": 1024,
                "db_sentence_count": (99 if idx == 0 else bounds[0]), "db_word_count": 10, "elapsed_ms": 5.0,
            }
            for idx, (fx_name, bounds) in enumerate(goldens.GOLDEN_FIXTURE_BOUNDS.items())
        ],
    }
    bg_path = tmp_path / "bad_gold_bounds.json"
    bg_path.write_text(json.dumps(bad_gold), encoding="utf-8")
    ok_bg, msg_bg = rqg._verify_e7_golden_artifact(bg_path, expected_run_id="e7-g-bounds")
    assert ok_bg is False and "GOLDEN_FIXTURE_BOUNDS" in msg_bg

    # Missing HEAD fails _run_e7 closed immediately
    monkeypatch.setattr(rqg, "_current_repo_head", lambda: None)
    assert rqg._run_e7(compact=True) == 1
    monkeypatch.undo()

    # E7 default temp cleanup failure is reported explicitly (returns False on non-directory path)
    not_a_dir = tmp_path / "not_a_dir_for_rmtree.txt"
    not_a_dir.write_text("file\n", encoding="utf-8")
    assert rqg._cleanup_e7_temp_dir(not_a_dir, compact=True) is False

    # --protected-manifest rejects protected asset target directly, via junction/symlink, and writes atomically
    with pytest.raises(UnsafeTestStorageError):
        rqg._validate_protected_manifest_path(str(ROOT_DIR / "config.ini"), ROOT_DIR)
    standin_repo = tmp_path / "standin_repo"
    (standin_repo / "results").mkdir(parents=True)
    (standin_repo / "config.ini").write_text("[settings]\nstorage_backend = sqlite\n", encoding="utf-8")
    junc_dir = tmp_path / "junc_to_standin_results"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junc_dir), str(standin_repo / "results")], check=True)
    else:
        os.symlink(standin_repo / "results", junc_dir)
    try:
        with pytest.raises(UnsafeTestStorageError):
            rqg._validate_protected_manifest_path(str(junc_dir / "pm.json"), standin_repo)
    finally:
        if junc_dir.exists() or junc_dir.is_symlink():
            junc_dir.rmdir() if os.name == "nt" else junc_dir.unlink()
    safe_pm = tmp_path / "safe_pm.json"
    assert rqg._validate_protected_manifest_path(str(safe_pm), ROOT_DIR) == safe_pm.resolve()
    rqg._write_private_protected_manifest(safe_pm, {"ok": True})
    assert json.loads(safe_pm.read_text(encoding="utf-8")) == {"ok": True}

    # --tier E6 preserves live opt-in variables (clear_live_e6=False)
    captured_clear_flags: list[bool] = []

    def _capture_sub(name: str, cmd: list[str], **kwargs: Any) -> rqg.StepOutcome:
        captured_clear_flags.append(bool(kwargs.get("clear_live_e6", True)))
        return rqg.StepOutcome(name, True, 0.01, "stubbed", certifying=False)

    monkeypatch.setattr(rqg, "_run_subprocess", _capture_sub)
    assert rqg._run_pytest_tier("E6", ["-q"], compact=True, mandatory_accounting=False) == 0
    assert captured_clear_flags == [False]
    monkeypatch.undo()

    # 6. Task 3.5: README lockfile documentation matches unhashed requirements.txt honestly
    readme_txt = (ROOT_DIR / "README.md").read_text(encoding="utf-8")
    req_txt = (ROOT_DIR / "requirements.txt").read_text(encoding="utf-8")
    assert "--hash=" not in req_txt
    assert "--require-hashes" not in readme_txt and "--generate-hashes" not in readme_txt


def test_step721_phase2_snapshot_bool_int_coercion_final_dirty_vault_and_e7_decomposition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.21 Phase 2 (Items 6-7): JSON bool/int coercion, direct final dirty-vault reject, & E7 helpers."""
    import hashlib
    from scripts import run_quality_gate as rqg
    from scripts import snapshot_check as sc

    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    tpl_work = tmp_path / "_tpl"
    tpl_work.mkdir()
    _git(tpl_work, "init", "-b", "main")
    _git(tpl_work, "config", "user.email", "test@example.invalid")
    _git(tpl_work, "config", "user.name", "Test")
    (tpl_work / "README.md").write_text("ok\n", encoding="utf-8")
    _git(tpl_work, "add", "README.md")
    _git(tpl_work, "commit", "-m", "init")

    repos_root = tmp_path / "repos"
    origins_root = tmp_path / "origins"
    repos_root.mkdir()
    origins_root.mkdir()

    registry: dict[str, Path] = {}
    commits_map: dict[str, tuple[str, str]] = {}
    for name in sorted(sc.EXPECTED_REGISTRY_20_NAMES):
        bare = origins_root / f"{name}.git"
        _git(origins_root, "clone", "--bare", str(tpl_work), str(bare))
        work = repos_root / name
        _git(repos_root, "clone", str(bare), str(work))
        _git(work, "config", "user.email", "test@example.invalid")
        _git(work, "config", "user.name", "Test")
        registry[name] = work
        commits_map[name] = (_git(work, "rev-parse", "HEAD"), _git(work, "rev-parse", "HEAD^{tree}"))

    log_rows = "\n".join(
        f"{n} clean main {commits_map[n][0][:9]} msg -" for n in sorted(sc.EXPECTED_REGISTRY_20_NAMES)
    )
    rel_log_txt = (
        "## Release 20261225150000 (2026-12-25 15:00:00)\n\n"
        f"```text\nREPOSITORY STATUS BRANCH COMMIT MESSAGE TAGS\n{log_rows}\n```\n"
    )
    rel_log_file = tmp_path / "ext_release_log.md"
    rel_log_file.write_text(rel_log_txt, encoding="utf-8")
    ext_root = tmp_path / "ext_attempts"

    stage_calls: list[str] = []

    def _stub_stage(name: str, _log_dir: Path) -> dict[str, Any]:
        stage_calls.append(name)
        is_full = name in sc._FULL_SCOPE_CERTIFYING_STAGES
        return {
            "name": name,
            "ok": True,
            "certifying": is_full,
            "measured_scope": "full" if is_full else "core",
            "parent_exit": 0,
            "child_exit": 0,
            "protected_deltas": 0,
            "elapsed_s": 0.01,
        }

    # 1. Final mode permits ONLY exact root modified multi-repo-sync.md in vault (appended post-commit by sync)
    vault_log_path = registry["vault"] / "multi-repo-sync.md"
    vault_log_path.write_text("# History\n", encoding="utf-8")
    _git(registry["vault"], "add", "multi-repo-sync.md")
    _git(registry["vault"], "commit", "-m", "track release log")
    commits_map["vault"] = (
        _git(registry["vault"], "rev-parse", "HEAD"),
        _git(registry["vault"], "rev-parse", "HEAD^{tree}"),
    )
    log_rows = "\n".join(
        f"{n} clean main {commits_map[n][0][:9]} msg -" for n in sorted(sc.EXPECTED_REGISTRY_20_NAMES)
    )
    rel_log_txt = (
        "## Release 20261225150000 (2026-12-25 15:00:00)\n\n"
        f"```text\nREPOSITORY STATUS BRANCH COMMIT MESSAGE TAGS\n{log_rows}\n```\n"
    )
    rel_log_file.write_text(rel_log_txt, encoding="utf-8")
    vault_log_path.write_text("# History\n\n" + rel_log_txt, encoding="utf-8")

    dirty_log_only_dir = ext_root / "final_dirty_vault_log_only"
    rc_log_only, rec_log_only = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR,
        mode="final",
        output_dir=dirty_log_only_dir,
        registry=registry,
        stage_runner=_stub_stage,
        expected_python=Path(sys.executable),
        release_log_path=vault_log_path,
        allow_dirty_vault_log_only=True,
        run_bundle_drill=True,
    )
    assert rc_log_only == 0 and rec_log_only["ok"] is True, rec_log_only["blocking_errors"]
    assert (dirty_log_only_dir / "owner_15_target_handoff.md").is_file()

    # Any additional dirty/untracked file in vault alongside multi-repo-sync.md MUST fail closed before stages
    stage_calls.clear()
    extra_vault_file = registry["vault"] / "other_dirty.md"
    extra_vault_file.write_text("uncommitted\n", encoding="utf-8")
    try:
        dirty_extra_dir = ext_root / "bad_dirty_vault_plus_extra"
        rc_extra, rec_extra = sc.run_snapshot_check_orchestration(
            repo_root=ROOT_DIR,
            mode="final",
            output_dir=dirty_extra_dir,
            registry=registry,
            stage_runner=_stub_stage,
            expected_python=Path(sys.executable),
            release_log_path=vault_log_path,
            retry_reason="verify vault extra dirty file fails closed",
            allow_dirty_vault_log_only=True,
            run_bundle_drill=True,
        )
    finally:
        if extra_vault_file.exists():
            extra_vault_file.unlink()
    assert rc_extra == 1 and rec_extra["ok"] is False
    assert any("vault: dirty working tree" in e for e in rec_extra["blocking_errors"])
    assert "one or more orchestrated stages failed" not in rec_extra["blocking_errors"]
    assert "not executed" not in rec_extra["blocking_errors"]
    assert rec_extra["bundle_restore_proof"].get("skipped") is True
    assert stage_calls == []
    assert not (dirty_extra_dir / "owner_15_target_handoff.md").exists()
    vault_log_path.write_text("# History\n", encoding="utf-8")

    # 2. Item 7: Clean final run establishes valid baseline; single-field JSON bool/int coercions all fail closed
    clean_dir = ext_root / "clean_final"
    rc_ok, rec_ok = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR,
        mode="final",
        output_dir=clean_dir,
        registry=registry,
        stage_runner=_stub_stage,
        expected_python=Path(sys.executable),
        release_log_path=rel_log_file,
        retry_reason="baseline final run for type coercion controls",
        allow_dirty_vault_log_only=False,
        run_bundle_drill=True,
    )
    assert rc_ok == 0 and rec_ok["ok"] is True, rec_ok["blocking_errors"]
    m_path = clean_dir / "snapshot_manifest.json"
    r_path = clean_dir / "snapshot_receipt.json"
    v_path = clean_dir / "independent_verdict.json"
    rec_heads_15 = {n: commits_map[n] for n in sc.EXPECTED_RECOVERY_15_NAMES}
    src_roots = list(registry.values())

    sc.write_independent_verdict_artifact(
        v_path,
        manifest_path=m_path,
        receipt_path=r_path,
        verdict="GREEN",
        auditor_evidence_zid="20261225150500",
        source_roots=src_roots,
    )
    ok_base, errs_base = sc.verify_detached_release_evidence(
        m_path,
        r_path,
        current_candidate_heads=rec_heads_15,
        source_roots=src_roots,
        expected_mode="final",
        verdict_path=v_path,
    )
    assert ok_base is True and errs_base == [], errs_base

    # 2a. independent_verdict.json schema_version=true fails closed
    v_bool_p = ext_root / "verdict_schema_bool.json"
    v_bool_obj = json.loads(v_path.read_text(encoding="utf-8"))
    v_bool_obj["schema_version"] = True
    v_bool_p.write_text(json.dumps(v_bool_obj, indent=2), encoding="utf-8")
    ok_vb, errs_vb = sc.verify_detached_release_evidence(
        m_path,
        r_path,
        current_candidate_heads=rec_heads_15,
        source_roots=src_roots,
        expected_mode="final",
        verdict_path=v_bool_p,
    )
    assert ok_vb is False and any("schema_version" in e for e in errs_vb), errs_vb

    # 2b. Mutated receipt/manifest bool/int coercions (with rebound SHAs & verdict so ONLY type checks fire)
    def _write_rebound_case(
        label: str,
        *,
        m_mut: Any = None,
        r_mut: Any = None,
    ) -> tuple[bool, list[str]]:
        case_dir = ext_root / f"coerce_{label}"
        case_dir.mkdir(parents=True, exist_ok=True)
        cm_path = case_dir / "snapshot_manifest.json"
        cr_path = case_dir / "snapshot_receipt.json"
        cv_path = case_dir / "independent_verdict.json"
        m_obj = json.loads(m_path.read_text(encoding="utf-8"))
        r_obj = json.loads(r_path.read_text(encoding="utf-8"))
        if m_mut is not None:
            m_mut(m_obj)
        cm_path.write_text(json.dumps(m_obj, indent=2), encoding="utf-8")
        r_obj["manifest_sha256"] = hashlib.sha256(cm_path.read_bytes()).hexdigest()
        if r_mut is not None:
            r_mut(r_obj)
        cr_path.write_text(json.dumps(r_obj, indent=2), encoding="utf-8")
        sc.write_independent_verdict_artifact(
            cv_path,
            manifest_path=cm_path,
            receipt_path=cr_path,
            verdict="GREEN",
            auditor_evidence_zid="20261225150600",
            source_roots=src_roots,
        )
        return sc.verify_detached_release_evidence(
            cm_path,
            cr_path,
            current_candidate_heads=rec_heads_15,
            source_roots=src_roots,
            expected_mode="final",
            verdict_path=cv_path,
        )

    coercion_cases = (
        (
            "bundle_fsck_false",
            None,
            lambda r: r["bundle_restore_proof"]["results"]["kardenwort-desk"].__setitem__("fsck_rc", False),
            "bundle restore",
        ),
        (
            "bundle_ok_int1",
            None,
            lambda r: r["bundle_restore_proof"]["results"]["kardenwort-desk"].__setitem__("ok", 1),
            "bundle restore",
        ),
        ("receipt_finalized_int1", None, lambda r: r.__setitem__("finalized", 1), "unfinalized"),
        ("manifest_finalized_int1", lambda m: m.__setitem__("finalized", 1), None, "unfinalized"),
        ("receipt_provisional_int0", None, lambda r: r.__setitem__("provisional", 0), "provisional"),
        ("manifest_provisional_int0", lambda m: m.__setitem__("provisional", 0), None, "provisional"),
    )
    for label, m_mut, r_mut, expect_substr in coercion_cases:
        ok_c, errs_c = _write_rebound_case(label, m_mut=m_mut, r_mut=r_mut)
        assert ok_c is False and any(expect_substr in e for e in errs_c), (label, errs_c)

    # 3. Item 6: Decomposed _run_e7 helpers preserve directory layout, step commands, and fail-fast short-circuit
    e7_out = tmp_path / "e7_decomp_out"
    assert rqg._resolve_e7_base_dir(e7_out, "deadbeef1234") == e7_out.resolve()
    steps = rqg._build_e7_steps(e7_out, "deadbeef1234")
    assert [s[0] for s in steps] == ["E7:benchmarks", "E7:goldens"]
    assert (e7_out / "benchmarks").is_dir() and (e7_out / "goldens").is_dir()
    assert steps[0][2] == e7_out / "benchmarks" / "measurements.json"
    assert steps[1][2] == e7_out / "goldens" / "isolated_golden_summary.json"

    executed_names: list[str] = []

    def _fail_first_sub(name: str, _cmd: list[str], **_kw: Any) -> rqg.StepOutcome:
        executed_names.append(name)
        return rqg.StepOutcome(name, False, 0.01, "forced failure", certifying=False)

    monkeypatch.setattr(rqg, "_run_subprocess", _fail_first_sub)
    monkeypatch.setattr(
        rqg,
        "_evaluate_e7_step_outcome",
        lambda raw, **_kw: raw,
    )
    assert rqg._execute_e7_steps(steps, head="a" * 40, compact=True) is False
    assert executed_names == ["E7:benchmarks"]

    # 4. Strictly offline: git ls-remote refused fail-fast; pre-stage candidate failure & failed stage skip later work
    with pytest.raises(ValueError, match="Refused"):
        sc._run_readonly_git(registry["kardenwort-desk"], ["ls-remote", "origin", "refs/heads/main"])

    pre_stage_calls: list[str] = []
    dirty_probe = registry["vault"] / "untracked_prestage_probe.tmp"
    dirty_probe.write_text("dirty\n", encoding="utf-8")
    try:
        rc_pre, rec_pre = sc.run_snapshot_check_orchestration(
            repo_root=ROOT_DIR,
            mode="final",
            output_dir=ext_root / "prestage_dirty_failfast",
            registry=registry,
            stage_runner=lambda name, _ld: (pre_stage_calls.append(name) or {"name": name, "ok": True}),
            expected_python=Path(sys.executable),
            release_log_path=rel_log_file,
            retry_reason="verify pre-stage dirty candidate skips all test stages",
            run_bundle_drill=True,
        )
    finally:
        if dirty_probe.exists():
            dirty_probe.unlink()
    assert rc_pre == 1 and rec_pre["ok"] is False and pre_stage_calls == []

    ran_stages: list[str] = []

    def _fail_first_stage(name: str, _ld: Path) -> dict[str, Any]:
        ran_stages.append(name)
        return {"name": name, "ok": False, "parent_exit": 1, "child_exit": 1, "protected_deltas": 0}

    recs_ff, ok_ff = sc._run_orchestrated_stages(("E0", "E1", "combined"), _fail_first_stage, tmp_path)
    assert ok_ff is False and ran_stages == ["E0"] and len(recs_ff) == 1


def test_step722_phase6_f11_mandatory_typed_browser_import_revisions(tmp_path: Path) -> None:
    """Step 7.22 Tasks 6.1-6.2: Browser import requires safe nonnegative int revisions for prefs and view."""
    from kardenwort_client_views import ClientViewAdapter
    from kardenwort_events import EventDispatcher
    from kardenwort_state_runtime import preference_store

    with _controller_world(tmp_path) as (server_url, server, _, _):
        token = server.api_key
        store = preference_store(server.config, server.resolved_paths)
        view_adapter = ClientViewAdapter(store.db)

        zid = "20261225232001"
        store.db.save_session_bundle(
            session={
                "zid": zid, "slug": "f11-import", "source_language": "de",
                "target_language": "ru", "text_mode": "multi", "source_raw_text": "Das Haus.\nDer Baum.",
            },
            sentences=[
                {"session_zid": zid, "sentence_index": 1, "sentence_source": "Das Haus."},
                {"session_zid": zid, "sentence_index": 2, "sentence_source": "Der Baum."},
            ],
            words=[
                {
                    "session_zid": zid, "sentence_index": 1, "token_order": 0,
                    "quotation": "Haus", "lemma": "Haus", "word_destination": "dom",
                },
                {
                    "session_zid": zid, "sentence_index": 2, "token_order": 0,
                    "quotation": "Baum", "lemma": "Baum", "word_destination": "derevo",
                },
            ],
        )

        # Commit baseline preferences (rev 1) and participating view (rev 1)
        r_lang = store.set("default_language", "de")
        r_hl = store.set("highlight_same_lemma", False)
        lang_rev = r_lang["revision"]
        hl_rev = r_hl["revision"]
        client_main = "a" * 32
        view_adapter.set(zid, client_main, 2, [], expected_revision=0)
        view_before = view_adapter.get(zid, client_main)
        assert view_before["revision"] == 1

        def _post_state(path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            st, _, data = _http_json(
                f"{server_url}{path}",
                method="POST",
                body=payload,
                headers={"X-API-Token": token},
            )
            return st, data

        global_q = EventDispatcher.get_instance().register(zid)
        try:
            # 1. Mixed batch with absent/null/bool/str/float/negative/unsafe revisions -> 400, zero effects
            bad_revs: list[Any] = [None, True, False, "1", 1.0, -1, (1 << 53)]
            for idx_b, bad_rev in enumerate(bad_revs):
                cid = f"{idx_b:032x}"
                # Bad preference revision alongside a valid key
                st_p, _ = _post_state(
                    "/api/v1/browser-state/import",
                    {
                        "session_zid": zid,
                        "client_id": cid,
                        "preferences": {"highlight_same_lemma": True, "default_language": "en"},
                        "revisions": {"highlight_same_lemma": hl_rev, "default_language": bad_rev},
                    },
                )
                assert st_p == 400, (bad_rev, st_p)
                # Bad view revision alongside valid preference revision
                st_v, _ = _post_state(
                    "/api/v1/browser-state/import",
                    {
                        "session_zid": zid,
                        "client_id": cid,
                        "preferences": {"highlight_same_lemma": True},
                        "revisions": {"highlight_same_lemma": hl_rev},
                        "view": {"active_card": 1, "active_tokens": [], "expected_revision": bad_rev},
                    },
                )
                assert st_v == 400, (bad_rev, st_v)
                with store.db.get_connection(read_only=True) as conn:
                    row_imp = conn.execute(
                        "SELECT 1 FROM browser_state_imports WHERE client_id=?", (cid,)
                    ).fetchone()
                    assert row_imp is None

            # Absent preference revision & absent view expected_revision -> 400, zero effects
            cid_abs = "b" * 32
            st_abs1, _ = _post_state(
                "/api/v1/browser-state/import",
                {
                    "session_zid": zid,
                    "client_id": cid_abs,
                    "preferences": {"highlight_same_lemma": True, "default_language": "en"},
                    "revisions": {"highlight_same_lemma": hl_rev},
                },
            )
            st_abs2, _ = _post_state(
                "/api/v1/browser-state/import",
                {
                    "session_zid": zid,
                    "client_id": cid_abs,
                    "preferences": {"highlight_same_lemma": True},
                    "revisions": {"highlight_same_lemma": hl_rev},
                    "view": {"active_card": 1, "active_tokens": []},
                },
            )
            assert st_abs1 == 400 and st_abs2 == 400
            assert store.snapshot()["values"]["default_language"] == "de"
            assert store.snapshot()["values"]["highlight_same_lemma"] is False
            assert global_q.empty()

            # 2. Well-typed stale revision (preference or view) -> 409 ROW_STALE with complete current state
            st_c1, pay_c1 = _post_state(
                "/api/v1/browser-state/import",
                {
                    "session_zid": zid,
                    "client_id": client_main,
                    "preferences": {"highlight_same_lemma": True, "default_language": "en"},
                    "revisions": {"highlight_same_lemma": hl_rev, "default_language": 0},
                    "view": {"active_card": 1, "active_tokens": [], "expected_revision": 1},
                },
            )
            assert st_c1 == 409 and pay_c1.get("error_code") == "ROW_STALE", (st_c1, pay_c1)
            cur1 = (pay_c1.get("details") or {}).get("current") or pay_c1.get("current") or {}
            assert cur1["values"]["default_language"] == "de"
            assert cur1["revisions"]["default_language"] == lang_rev
            assert cur1["view"]["active_card"] == 2 and cur1["view"]["revision"] == 1

            st_c2, pay_c2 = _post_state(
                "/api/v1/browser-state/import",
                {
                    "session_zid": zid,
                    "client_id": client_main,
                    "preferences": {"highlight_same_lemma": True},
                    "revisions": {"highlight_same_lemma": hl_rev},
                    "view": {"active_card": 1, "active_tokens": [], "expected_revision": 0},
                },
            )
            assert st_c2 == 409 and pay_c2.get("error_code") == "ROW_STALE", (st_c2, pay_c2)
            assert store.snapshot()["values"]["highlight_same_lemma"] is False
            with store.db.get_connection(read_only=True) as conn:
                row_main = conn.execute(
                    "SELECT 1 FROM browser_state_imports WHERE client_id=?", (client_main,)
                ).fetchone()
                assert row_main is None

            # 3. Positive siblings: new pref rev 0 + expired view rev 0 restarts at rev 1; repeat is no-op
            cid_exp = "c" * 32
            view_adapter.set(zid, cid_exp, 2, [], expected_revision=0)
            with store.db.get_connection() as conn:
                conn.execute(
                    "UPDATE client_view_state SET touched_at = 1 WHERE session_zid=? AND client_id=?",
                    (zid, cid_exp),
                )
            st_ok, pay_ok = _post_state(
                "/api/v1/browser-state/import",
                {
                    "session_zid": zid,
                    "client_id": cid_exp,
                    "preferences": {"filter_selected_only": True},
                    "revisions": {"filter_selected_only": 0},
                    "view": {"active_card": 1, "active_tokens": [], "expected_revision": 0},
                },
            )
            assert st_ok == 200 and pay_ok["data"]["imported"] is True, (st_ok, pay_ok)
            assert store.snapshot()["values"]["filter_selected_only"] is True
            assert view_adapter.get(zid, cid_exp)["revision"] == 1

            # Completed client repeat is no-op
            st_rep, pay_rep = _post_state(
                "/api/v1/browser-state/import",
                {
                    "session_zid": zid,
                    "client_id": cid_exp,
                    "preferences": {"filter_selected_only": False},
                    "revisions": {"filter_selected_only": 0},
                },
            )
            assert st_rep == 200 and pay_rep["data"]["imported"] is False
            assert store.snapshot()["values"]["filter_selected_only"] is True

            # Empty keep-current records completion without mutating user values
            cid_keep = "d" * 32
            st_keep, pay_keep = _post_state(
                "/api/v1/browser-state/import",
                {"session_zid": zid, "client_id": cid_keep, "preferences": {}, "revisions": {}},
            )
            assert st_keep == 200 and pay_keep["data"]["imported"] is True
            assert store.snapshot()["values"]["default_language"] == "de"

            # Unrelated optional-revision commands keep their documented contracts
            st_opt, _ = _post_state("/api/v1/set-language", {"language": "en"})
            assert st_opt == 200 and store.snapshot()["values"]["default_language"] == "en"
        finally:
            EventDispatcher.get_instance().unregister(zid, global_q)


def test_step723_phase8a_sec1_sec2_sec6_w4ab_http_ingress_redaction_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Step 7.23 Phase 8A (SEC-1, SEC-2, SEC-6, SPEC-W4a/b): HTTP ingress, log traversal, redaction & bounds."""
    from kardenwort_desk import ErrorCode, StructuredError
    from kardenwort_state_runtime import preference_store

    with _controller_world(tmp_path) as (server_url, server, _, _):
        token = server.api_key
        cfg = server.config
        paths = server.resolved_paths
        results_dir = Path(paths["results_dir"])
        fav_dir = Path(paths["favorites_output_dir"])
        store = preference_store(cfg, paths)
        zid = "20261226210001"
        store.db.save_session_bundle(
            session={
                "zid": zid, "slug": "sec-ingress", "source_language": "en",
                "target_language": "ru", "text_mode": "single", "source_raw_text": "Cat.",
            },
            sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Cat."}],
            words=[{
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Cat", "lemma": "Cat", "word_destination": "kot", "selected": 0,
            }],
        )

        # Create a host TSV outside results_dir to verify HTTP ingress cannot read/export/mutate it (SEC-1)
        host_dir = tmp_path / "host_outside"
        host_dir.mkdir()
        host_tsv = host_dir / "20261226210002-secret.en.tsv"
        host_content = (
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\tDeskSelected\n"
            "0\t1\tSecret.\tSecret\tSecret\ttajna\t0\n"
        )
        host_tsv.write_text(host_content, encoding="utf-8")
        host_bytes = host_tsv.read_bytes()

        hdrs = {"X-API-Token": token}
        cfg.set("settings", "send_to_anki_after_export", "false")
        cfg.set("settings", "save_to_favorites_on_export", "true")

        # 1. SEC-1 (SQLite backend): HTTP /session/export, /api/v1/export, /session/save reject host .tsv path
        for ep, payload in (
            ("/session/export", {"session_zid": str(host_tsv), "language": "en", "selected_row_ids": [0]}),
            ("/api/v1/export", {"session_zid": str(host_tsv), "language": "en", "selected_row_ids": [0]}),
            (
                "/session/save",
                {
                    "session_zid": str(host_tsv),
                    "language": "en",
                    "deltas": [{
                        "row_id": 0, "sentence_idx": 1, "token_order": 0,
                        "column": "DeskSelected", "value": "1",
                    }],
                },
            ),
        ):
            st, _, body = _http_json(f"{server_url}{ep}", method="POST", headers=hdrs, body=payload)
            assert st == 400 and body.get("error_code") == "INVALID_PAYLOAD", (ep, st, body)
        assert host_tsv.read_bytes() == host_bytes
        assert list(fav_dir.glob("*.tsv")) == []

        # 2. SEC-2: HTTP /session/export & /session/save reject unsafe body["zid"] traversal / absolute / NUL
        for bad_zid in ("../escaped_log", "/tmp/abs_log", "C:\\abs\\log", "a/b", "CON", "bad\x00zid", ""):
            st_e, _, body_e = _http_json(
                f"{server_url}/session/export",
                method="POST",
                headers=hdrs,
                body={"session_zid": zid, "language": "en", "zid": bad_zid, "selected_row_ids": [0]},
            )
            assert st_e == 400 and body_e.get("error_code") == "INVALID_PAYLOAD", ("export", bad_zid, st_e, body_e)
            st_s, _, body_s = _http_json(
                f"{server_url}/session/save",
                method="POST",
                headers=hdrs,
                body={"session_zid": zid, "language": "en", "zid": bad_zid, "deltas": []},
            )
            assert st_s == 400 and body_s.get("error_code") == "INVALID_PAYLOAD", ("save", bad_zid, st_s, body_s)
        assert not (tmp_path / "escaped_log.log").exists()
        assert not (tmp_path / "escaped_log-import.log").exists()

        # Direct run_detached_import & SessionLogger defense-in-depth block traversal, absolute & NUL zids
        for bad_zid in ("../escaped_log", "/tmp/abs_log", "C:\\abs\\log", "a/b", "CON", "bad\x00zid"):
            with pytest.raises(StructuredError) as det_exc:
                desk.run_detached_import(host_tsv, cfg, paths, bad_zid)
            assert det_exc.value.error_code == ErrorCode.INVALID_PAYLOAD, (bad_zid, det_exc.value)
            with pytest.raises(StructuredError) as log_exc:
                desk.SessionLogger(bad_zid, results_dir)
            assert log_exc.value.error_code == ErrorCode.INVALID_PAYLOAD, (bad_zid, log_exc.value)
        assert not (tmp_path / "escaped_log.log").exists()
        assert not (host_dir.parent / "escaped_log-import.log").exists()

        # 3. SEC-1 (TSV backend via SessionArbiter.save_session & core_export allow_path=False)
        tsv_cfg = configparser.ConfigParser()
        tsv_cfg.read_dict({sec: dict(cfg.items(sec)) for sec in cfg.sections()})
        tsv_cfg.set("storage", "backend", "tsv")
        tsv_paths = dict(paths, storage_backend="tsv")
        tsv_arbiter = SessionArbiter(tsv_cfg, tsv_paths)
        with pytest.raises(StructuredError) as tsv_save_exc:
            tsv_arbiter.save_session(
                str(host_tsv),
                [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "1"}],
                language="en",
            )
        assert tsv_save_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        with pytest.raises(StructuredError) as tsv_exp_exc:
            desk.core_export(
                str(host_tsv), [0], tsv_cfg, tsv_paths, language="en", allow_path=False
            )
        assert tsv_exp_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert host_tsv.read_bytes() == host_bytes

        # Valid CLI / direct file-path core_export and core_edit_save still work when allow_path=True
        cli_edit = desk.core_edit_save(
            host_tsv,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "1"}],
            tsv_cfg,
            tsv_paths,
            language="en",
        )
        assert cli_edit["status"] == "success"
        cli_exp = desk.core_export(host_tsv, [0], tsv_cfg, tsv_paths, language="en")
        assert cli_exp["exported_count"] == 1

        # 4. SEC-6: UNC + private staging/metadata redaction, sync importer HTTP output & basename-only logs
        unc_sample = (
            r"Failed on \\filesrv01\private_share\vault\secret.tsv and "
            r"\\?\C:\Users\alice\favorites\_kardenwort_exports\.m\p\abc.kwmeta and "
            r"rel/_kardenwort_exports/detached_import/op_999/temp_import_a.tsv"
        )
        red = controller._redact_unhandled_error(unc_sample)
        assert "filesrv01" not in red and "private_share" not in red, red
        assert "_kardenwort_exports" not in red and "detached_import" not in red and ".kwmeta" not in red, red

        # Fake subprocess.run & subprocess.Popen (never spawning blocked kardenwort_runner.py under firewall)
        def _fake_sync_run(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "IMPORT_OK tsv=" + " ".join(str(x) for x in cmd[1:])
                    + r" unc=\\filesrv01\share\x.tsv"
                ),
                stderr="",
            )

        class _FakeDetachedProc:
            pid = 42424

        monkeypatch.setattr(subprocess, "run", _fake_sync_run)
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _FakeDetachedProc())
        cfg.set("settings", "send_to_anki_after_export", "true")
        cfg.set("settings", "detach_import_on_send", "false")
        try:
            with caplog.at_level(logging.INFO, logger="kardenwort_desk"):
                st_sync, _, body_sync = _http_json(
                    f"{server_url}/session/export",
                    method="POST",
                    headers=hdrs,
                    body={
                        "session_zid": zid,
                        "language": "en",
                        "target_coordinates": [{"sentence_idx": 1, "token_order": 0}],
                    },
                )
                assert st_sync == 200, (st_sync, body_sync)
                out_txt = str(body_sync.get("data", {}).get("output") or "")
                assert "IMPORT_OK" in out_txt, out_txt
                assert "detached_import" not in out_txt and "_kardenwort_exports" not in out_txt, out_txt
                assert "filesrv01" not in out_txt and str(results_dir) not in out_txt, out_txt

                det_log_dir = tmp_path / "det_dir"
                det_log_dir.mkdir()
                det_tsv = det_log_dir / "20261226210005-det.en.tsv"
                det_tsv.write_text(host_content, encoding="utf-8")
                _pid, det_log = desk.run_detached_import(det_tsv, cfg, paths, "20261226210005")
                assert Path(det_log).name == "20261226210005-import.log"

            desk_log_records = [rec.getMessage() for rec in caplog.records if rec.name == "kardenwort_desk"]
            sync_logs = [m for m in desk_log_records if "Running synchronous import" in m]
            assert sync_logs, desk_log_records
            assert all("detached_import" not in m and str(results_dir) not in m for m in sync_logs), sync_logs
            assert all("kardenwort_runner.py" not in m for m in sync_logs), sync_logs
            det_logs = [m for m in desk_log_records if "Launching detached import" in m]
            assert det_logs, desk_log_records
            assert all(str(det_log_dir) not in m and "kardenwort_runner.py" not in m for m in det_logs), det_logs
        finally:
            cfg.set("settings", "send_to_anki_after_export", "false")
            cfg.set("settings", "detach_import_on_send", "true")

        # 5. SPEC-W4a: Oversize HTTP download rejected 500 INVALID_STATE before sending 200 headers
        monkeypatch.setattr(controller, "MAX_IMPORT_TSV_BYTES", 128)
        for dl_ep in (f"/sessions/{zid}/tsv", f"/api/v1/sessions/{zid}/tsv"):
            st_ov, hdrs_ov, body_ov = _http_json(f"{server_url}{dl_ep}", method="GET", headers=hdrs)
            assert st_ov == 500 and body_ov.get("error_code") == "INVALID_STATE", (dl_ep, st_ov, body_ov)
            assert "content-disposition" not in hdrs_ov, hdrs_ov

        # 6. SPEC-W4b: POST /session/save with deltas=[] on soft-deleted (trashed) session -> 409 ROW_STALE
        store.db.soft_delete_sessions_batch_returning([zid])
        st_tr, _, body_tr = _http_json(
            f"{server_url}/session/save",
            method="POST",
            headers=hdrs,
            body={"session_zid": zid, "language": "en", "deltas": []},
        )
        assert st_tr == 409 and body_tr.get("error_code") == "ROW_STALE", (st_tr, body_tr)


def test_step723_phase8c_sec8b1_to_sec8b5_tsv_containment_sibling_routes_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.23 Phase 8C (SEC-8B-1..3, SEC-8B-5, CODE-8B-1): TSV containment, sibling routes, trace/NUL & redaction."""
    import kardenwort_desk as desk

    # 1. SEC-8B-1a & SEC-8B-1b: find_working_tsv blocks language glob traversal and CWD escape by default
    res_dir = tmp_path / "results_8c"
    (res_dir / "20261226000001-x.updates").mkdir(parents=True)
    victim = tmp_path / "victim.tsv"
    victim_text = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\tDeskSelected\n"
        "0\t1\tSecret.\tSecret\tSecret\torig\t0\n"
    )
    victim.write_text(victim_text, encoding="utf-8")

    tsv_adapter = desk.TsvStorageAdapter()
    for bad_lang in ("updates/../../victim", "*", "en*", "e?", "[a-z]", "../victim"):
        assert desk.find_working_tsv(res_dir, "20261226000001", bad_lang, storage_adapter=tsv_adapter) is None, bad_lang

    cwd_dir = tmp_path / "cwd_escape"
    cwd_dir.mkdir()
    cwd_secret = cwd_dir / "20261226000099"
    cwd_secret.write_text(victim_text, encoding="utf-8")
    monkeypatch.chdir(cwd_dir)
    assert desk.find_working_tsv(res_dir, "20261226000099", "en", storage_adapter=tsv_adapter) is None

    # Valid contained working TSV inside results_dir still resolves cleanly
    good_tsv = res_dir / "20261226000001-legit.en.tsv"
    good_tsv.write_text(victim_text, encoding="utf-8")
    assert desk.find_working_tsv(res_dir, "20261226000001", "en", storage_adapter=tsv_adapter) == good_tsv

    # 2. SEC-8B-1 & SEC-8B-2: HTTP ingress (TSV + sibling routes) rejects bad language, path/dash ZID, & bad tsv
    with _controller_world(tmp_path / "ctrl_8c") as (server_url, server, _store, _twins):
        hdrs = {"X-API-Token": server.api_key}
        cfg = server.config
        paths = server.resolved_paths
        ctrl_results = Path(paths["generated_results_dir"])
        (ctrl_results / "20261226000001-x.updates").mkdir(parents=True, exist_ok=True)
        outside_victim = ctrl_results.parent / "victim.tsv"
        outside_victim.write_text(victim_text, encoding="utf-8")

        # Direct core_edit_save / core_export reject bad language before find_working_tsv
        tsv_cfg = configparser.ConfigParser()
        tsv_cfg.read_dict({s: dict(cfg.items(s)) for s in cfg.sections()})
        tsv_cfg.set("storage", "backend", "tsv")
        tsv_paths = dict(paths, storage_backend="tsv")
        for fn_call in (
            lambda: desk.core_edit_save(
                "20261226000001", [], tsv_cfg, tsv_paths, language="updates/../../victim", explicit_session_key=True
            ),
            lambda: desk.core_export(
                "20261226000001", [0], tsv_cfg, tsv_paths, language="updates/../../victim", allow_path=False
            ),
        ):
            with pytest.raises(desk.StructuredError) as lang_err:
                fn_call()
            assert lang_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD

        # HTTP save/export/tag reject glob/traversal language and leading-dash ZIDs
        for ep, body in (
            ("/session/save", {"session_zid": "20261226000001", "language": "updates/../../victim", "deltas": []}),
            ("/session/save", {"session_zid": "--evil", "language": "en", "deltas": []}),
            ("/session/export", {"session_zid": "20261226000001", "language": "*", "selected_row_ids": [0]}),
            ("/api/v1/export", {"session_zid": "20261226000001", "language": "e?", "selected_row_ids": [0]}),
            (
                "/api/v1/tag",
                {
                    "session_zid": "20261226000001",
                    "language": "[a-z]",
                    "row_id": 0,
                    "status": True,
                    "fingerprint": "fp",
                },
            ),
            # SEC-8B-2 sibling routes reject path/dash ZIDs, bad language, bad trace_id, and outside tsv
            ("/session/retext", {"session_zid": "../victim.tsv", "language": "en"}),
            ("/session/retext", {"session_zid": "--evil", "language": "en"}),
            ("/session/retext", {"session_zid": "20261226000001", "language": "updates/../../victim"}),
            ("/session/reword", {"session_zid": str(outside_victim), "language": "en", "row_ids": [0]}),
            ("/session/reword", {"session_zid": "20261226000001", "language": "en*", "row_ids": [0]}),
            ("/session/retry", {"session_zid": "--evil", "language": "en", "row_ids": [0]}),
            ("/session/retry", {"session_zid": "20261226000001", "language": "en", "trace_id": "--inject"}),
            ("/session/progressive/enqueue", {"session_zid": "../victim", "language": "en"}),
            (
                "/session/progressive/enqueue",
                {"session_zid": "20261226000001", "language": "en", "trace_id": "a\nforged"},
            ),
            ("/api/v1/render", {"session_zid": "../victim.tsv", "language": "en"}),
            ("/api/v1/render", {"session_zid": "20261226000001", "language": "en", "tsv": str(outside_victim)}),
            ("/api/v1/render", {"session_zid": "20261226000001", "language": "en", "tsv": "../../victim.tsv"}),
        ):
            st, _, payload = _http_json(f"{server_url}{ep}", method="POST", headers=hdrs, body=body)
            assert st == 400 and payload.get("error_code") == "INVALID_PAYLOAD", (ep, body, st, payload)
        assert outside_victim.read_text(encoding="utf-8") == victim_text

        # 3. SEC-8B-3: trace_id validation & fail-closed NUL parent_dir in log helpers
        for bad_tid in ("--evil", "a\nforged", "a\rforged", "a\x00null"):
            with pytest.raises(desk.StructuredError) as det_err:
                desk.run_detached_import(good_tsv, cfg, paths, "20261226000001", trace_id=bad_tid)
            assert det_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD
            with pytest.raises(desk.StructuredError) as sync_err:
                desk.run_synchronous_import(good_tsv, cfg, paths, zid="20261226000001", trace_id=bad_tid)
            assert sync_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD
            with pytest.raises(desk.StructuredError) as log_init_err:
                desk.SessionLogger("20261226000001", ctrl_results, trace_id=bad_tid)
            assert log_init_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD
            valid_logger = desk.SessionLogger("20261226000001", ctrl_results)
            with pytest.raises(desk.StructuredError) as log_write_err:
                valid_logger.info("hello", trace_id=bad_tid)
            assert log_write_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD

        with pytest.raises(desk.StructuredError) as nul_log_err:
            desk._resolve_contained_log_file(Path(str(ctrl_results) + "\x00bad"), "20261226000001.log", label="log")
        assert nul_log_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD

        # 4. SEC-8B-5 / CODE-8B-1: Live HTTP 200 sync import output preserves URLs & redacts spaced paths & secrets
        zid_ok = "20261226220001"
        _store.db.save_session_bundle(
            session={
                "zid": zid_ok,
                "source_language": "en",
                "target_language": "ru",
                "text_mode": "single",
                "slug": "sync-redaction",
                "source_raw_text": "Cat.",
            },
            sentences=[{"session_zid": zid_ok, "sentence_index": 1, "sentence_source": "Cat."}],
            words=[
                {
                    "session_zid": zid_ok,
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Cat",
                    "lemma": "Cat",
                    "word_destination": "kot",
                    "selected": 1,
                }
            ],
        )

        def _fake_sync_run(cmd, **_kwargs):
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    'IMPORT_OK https://anki.example.org/docs '
                    'http://127.0.0.1:8765/ok '
                    'file="C:\\Users\\John Smith\\secret.tsv" '
                    'unc="\\\\filesrv02\\My Share\\priv.tsv" '
                    r'ext=\\?\C:\Users\alice\x.tsv '
                    f'Authorization: Bearer sync_tok_777 api_key=sync_key_888 raw={server.api_key}'
                ),
                stderr="",
            )

        monkeypatch.setattr(subprocess, "run", _fake_sync_run)
        cfg.set("settings", "send_to_anki_after_export", "true")
        cfg.set("settings", "detach_import_on_send", "false")
        try:
            st_ok, _, body_ok = _http_json(
                f"{server_url}/session/export",
                method="POST",
                headers=hdrs,
                body={
                    "session_zid": zid_ok,
                    "language": "en",
                    "target_coordinates": [{"sentence_idx": 1, "token_order": 0}],
                },
            )
            assert st_ok == 200, (st_ok, body_ok)
            out_txt = str(body_ok.get("data", {}).get("output") or "")
            assert "https://anki.example.org/docs" in out_txt, out_txt
            assert "http://127.0.0.1:8765/ok" in out_txt, out_txt
            for leaked in (
                "John Smith", "filesrv02", "My Share", "\\\\?\\", "sync_tok_777", "sync_key_888", server.api_key
            ):
                assert leaked not in out_txt, (leaked, out_txt)
        finally:
            cfg.set("settings", "send_to_anki_after_export", "false")
            cfg.set("settings", "detach_import_on_send", "true")


def test_step723_phase8e_sec8d1_sec8d2_sec8d4_perf8d1_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.23 Phase 8E (SEC-8D-1, SEC-8D-2, SEC-8D-4, CODE-8D-2, PERF-8D-1): Restore/create/render/perf guards."""
    import kardenwort_desk as desk
    import kardenwort_export_publication as ep

    victim_tsv_text = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\tWordSourceInflectedForm\t"
        "WordDestination\tDeskSelected\n"
        "0\t1\tTopSecret.\tTopSecret\tTopSecret\tsecret_tr\t0\n"
    )

    # 1. SEC-8D-1: TsvStorageAdapter.restore_session blocks traversal, globs, reserved stems, and escapes
    tsv_root = tmp_path / "sec8d1_direct"
    res_dir = tsv_root / "results"
    res_dir.mkdir(parents=True)
    outside_tsv = tsv_root / "secret_victim.tsv"
    outside_tsv.write_text(victim_tsv_text, encoding="utf-8")
    legit_tsv = res_dir / "20261227000001-legit.en.tsv"
    legit_tsv.write_text(victim_tsv_text.replace("TopSecret", "LegitWord"), encoding="utf-8")

    tsv_adapter = desk.TsvStorageAdapter(
        resolved_paths={"results_dir": str(res_dir), "anki_mapping_file": str(ROOT_DIR / "anki-mapping.ini")}
    )
    for bad_zid in ("../secret_victim", "../*", "*", "2026*", "-bad", "CON", "00000000000000", "a/b"):
        with pytest.raises(desk.StructuredError) as r_err:
            tsv_adapter.restore_session(bad_zid, results_dir=res_dir)
        assert r_err.value.error_code == desk.ErrorCode.INVALID_STATE, bad_zid

    restored_ok = tsv_adapter.restore_session("20261227000001", results_dir=res_dir)
    assert restored_ok["data_rows"][0][3] == "LegitWord"
    assert controller._is_contained_session_lock_busy(res_dir, "../secret_victim") is False
    assert controller._is_contained_session_lock_busy(res_dir, "*") is False

    # 2. SEC-8D-1 & SEC-8D-2: Live HTTP routes (/session/status, /session/render, /lookup, /, /api/v1/lookup,
    #    /session/create) + SessionArbiter.create_session + core_lookup/run_lookup_flow/_lookup_persist_sentence_stage
    with _controller_world(tmp_path / "ctrl_8e") as (server_url, server, _store, _twins):
        hdrs = {"X-API-Token": server.api_key}
        cfg = server.config
        paths = server.resolved_paths
        ctrl_results = Path(paths["generated_results_dir"])
        ctrl_results.mkdir(parents=True, exist_ok=True)
        ctrl_outside = ctrl_results.parent / "secret_victim.tsv"
        ctrl_outside.write_text(victim_tsv_text, encoding="utf-8")

        # Unauthenticated browser-nav GET routes must reject traversal session_zid/language/target-lang with 400
        nav_hdrs = {
            "Accept": "text/html",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Site": "none",
        }
        for nav_url in (
            f"{server_url}/session/render?session_zid=../secret_victim",
            f"{server_url}/lookup?session_zid=../secret_victim",
            f"{server_url}/?session_zid=../secret_victim",
            f"{server_url}/lookup?session_zid=../*",
            f"{server_url}/lookup?session_zid=20261227000001&language=../evil",
            f"{server_url}/lookup?session_zid=20261227000001&target-lang=../../pwned",
        ):
            st_nav, _, raw_nav = _http_raw(nav_url, method="GET", headers=nav_hdrs)
            assert st_nav == 400, (nav_url, st_nav, raw_nav[:200])
            assert "TopSecret" not in raw_nav, nav_url

        # Authenticated GET read/lookup routes reject traversal/glob zid, language, and target-lang
        for auth_get in (
            f"{server_url}/session/status?zid=../secret_victim",
            f"{server_url}/session/status?zid=../*",
            f"{server_url}/session/status?zid=-bad",
            f"{server_url}/api/v1/lookup?session_zid=../secret_victim",
            f"{server_url}/api/v1/lookup?session_zid=20261227000001&language=en*",
            f"{server_url}/api/v1/lookup?text=Hello&language=en&target-lang=../../pwned",
            f"{server_url}/lookup?text=Hello&language=en&target-lang=../../pwned",
        ):
            st_g, _, body_g = _http_json(auth_get, method="GET", headers=hdrs)
            assert st_g == 400 and body_g.get("error_code") == "INVALID_PAYLOAD", (auth_get, st_g, body_g)

        # POST /session/create rejects traversal/glob/reserved zid, language, and target_lang
        for bad_create in (
            {"text": "Hello.", "language": "en", "zid": "../../pwned"},
            {"text": "Hello.", "language": "en", "zid": "-bad"},
            {"text": "Hello.", "language": "en", "zid": "CON"},
            {"text": "Hello.", "language": "../evil"},
            {"text": "Hello.", "language": "en*"},
            {"text": "Hello.", "language": "en", "target_lang": "../../pwned"},
            {"text": "Hello.", "language": "en", "target_lang": "CON"},
        ):
            st_c, _, body_c = _http_json(
                f"{server_url}/session/create", method="POST", headers=hdrs, body=bad_create
            )
            assert st_c == 400 and body_c.get("error_code") == "INVALID_PAYLOAD", (bad_create, st_c, body_c)

        # Direct SessionArbiter.create_session, core_lookup, run_lookup_flow, and _lookup_persist_sentence_stage
        with pytest.raises(desk.StructuredError) as arb_err:
            server.arbiter.create_session(text="Hello.", language="en", zid="../pwned", bypass_lang_check=True)
        assert arb_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD

        tsv_cfg = configparser.ConfigParser()
        tsv_cfg.read_dict({s: dict(cfg.items(s)) for s in cfg.sections()})
        tsv_cfg.set("storage", "backend", "tsv")
        tsv_cfg.set("settings", "save_translation_text", "true")
        tsv_paths = dict(paths, storage_backend="tsv")

        for direct_call in (
            lambda: desk.core_lookup(
                "Hello.", "en", target_lang="ru", zid="../pwned", config=tsv_cfg, resolved_paths=tsv_paths,
                goldendict={"format": "html"}, bypass_lang_check=True,
            ),
            lambda: desk.core_lookup(
                "Hello.", "../evil", target_lang="ru", zid="20261227000002", config=tsv_cfg,
                resolved_paths=tsv_paths, goldendict={"format": "html"}, bypass_lang_check=True,
            ),
            lambda: desk.core_lookup(
                "Hello.", "en", target_lang="../../pwned", zid="20261227000002", config=tsv_cfg,
                resolved_paths=tsv_paths, goldendict={"format": "html"}, bypass_lang_check=True,
            ),
            lambda: desk.run_lookup_flow(
                "Hello.", "en", "../../pwned", "html", tsv_cfg, tsv_paths, {"format": "html"}, "20261227000002"
            ),
            lambda: desk._lookup_persist_sentence_stage(
                tsv_adapter, False, "Hello", "single", {0: "PWNED"}, "live:google",
                "../pwned_zid", tsv_cfg, ctrl_results, "hello", "ru",
            ),
            lambda: desk._lookup_persist_sentence_stage(
                tsv_adapter, False, "Hello", "single", {0: "PWNED"}, "live:google",
                "20261227000002", tsv_cfg, ctrl_results, "hello", "../../pwned",
            ),
        ):
            with pytest.raises(desk.StructuredError) as lk_err:
                direct_call()
            assert lk_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD

        assert list(ctrl_results.parent.glob("*.txt")) == []

        # Valid sibling _lookup_persist_sentence_stage writes strictly inside results_dir
        desk._lookup_persist_sentence_stage(
            tsv_adapter, False, "Hello", "single", {0: "Privet"}, "live:google",
            "20261227000002", tsv_cfg, ctrl_results, "hello", "ru",
        )
        ok_txt = ctrl_results / "20261227000002-hello.ru.txt"
        assert ok_txt.exists() and ok_txt.read_text(encoding="utf-8") == "Privet"

        # 3. SEC-8D-4 & CODE-8D-2: _validate_http_render_tsv rejects UNC, drive-relative, DOS stems, & outside
        #    paths lexically BEFORE calling os.lstat / os.path.realpath
        lstat_calls = []
        orig_lstat = ep._lstat_or_missing

        def _spy_lstat(path_arg: Path, *, label: str):
            lstat_calls.append(str(path_arg))
            return orig_lstat(path_arg, label=label)

        monkeypatch.setattr(ep, "_lstat_or_missing", _spy_lstat)
        for bad_tsv in (
            r"\\attacker.invalid\share\leak.tsv",
            "//attacker.invalid/share/leak.tsv",
            "C:rel.tsv",
            "C:",
            "CON",
            "NUL.tsv",
            "sub/PRN.tsv",
            "AUX ",
            "../secret_victim.tsv",
            str(ctrl_outside),
        ):
            with pytest.raises(desk.StructuredError) as tsv_err:
                controller._validate_http_render_tsv(bad_tsv, paths, cfg)
            assert tsv_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD, bad_tsv
        assert lstat_calls == [], lstat_calls

        # Valid regular TSV inside results_dir passes _validate_http_render_tsv
        in_res_tsv = ctrl_results / "20261227000003-ok.en.tsv"
        in_res_tsv.write_text(victim_tsv_text, encoding="utf-8")
        resolved_ok = controller._validate_http_render_tsv(in_res_tsv.name, paths, cfg)
        assert Path(resolved_ok).name == in_res_tsv.name

    # 4. PERF-8D-1: selection-membership.js linear mergeOverlaySection & app.js cached selectionOverlay counts
    node_perf = r"""
const fs = require('fs');
const vm = require('vm');
const ctx = { window: {} };
vm.runInNewContext(fs.readFileSync('web/js/features/selection-membership.js', 'utf8'), ctx);
const sm = ctx.window.SelectionMembership;

const committed = {}, overlay = {};
for (let i = 0; i < 5000; i++) {
  committed['1:' + i] = true;
  committed['1:' + i + ':w' + i] = true;
  overlay['1:' + i] = false;
}
const t0 = Date.now();
const merged5k = sm.mergeOverlaySection(committed, overlay);
const elapsed = Date.now() - t0;

const edge1 = sm.mergeOverlaySection({'1:0': true, '1:0:bei': true, '1:0:der': true}, {'1:0': false, '1:0:bei': true});
const edge2 = sm.mergeOverlaySection({'1:0': true}, {'1:0:der': false});
const edge3 = sm.mergeOverlaySection({'1:0': true}, {'1:0': false, '1:0:der': false});
const appSrc = fs.readFileSync('web/js/app.js', 'utf8');
const hasLazyCache = appSrc.includes('coordCountsCache') && appSrc.includes('buildSelectionCoordCounts(isOv)');
const noPerDeltaRescan = !appSrc.includes('isSharedSelectionCoord(isOv, key)');
process.stdout.write(JSON.stringify({
  elapsed,
  remaining: Object.keys(merged5k).length,
  edge1,
  edge2,
  edge3,
  hasLazyCache,
  noPerDeltaRescan,
}));
"""
    perf_out = json.loads(
        subprocess.run(["node", "-e", node_perf], cwd=ROOT_DIR, check=True, capture_output=True, text=True).stdout
    )
    assert perf_out["elapsed"] < 250, perf_out
    assert perf_out["remaining"] == 0, perf_out
    assert perf_out["edge1"] == {"1:0:bei": True}, perf_out
    assert perf_out["edge2"] == {"1:0": True, "1:0:der": False}, perf_out
    assert perf_out["edge3"] == {}, perf_out
    assert perf_out["hasLazyCache"] is True and perf_out["noPerDeltaRescan"] is True, perf_out


def test_step723_phase8g_sec8f2_sec8f4_sec8f5_render_tsv_ads_cache_companion_and_render_flow_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.23 Phase 8G (SEC-8F-2/4/5): ADS/DOS render TSV, cache/companion cap, and render containment."""
    import stat
    from types import SimpleNamespace
    import kardenwort_desk as desk
    import kardenwort_export_publication as ep

    ws_root = tmp_path / "sec8f_ws"
    res_dir = ws_root / "results"
    fav_dir = ws_root / "favorites"
    res_dir.mkdir(parents=True)
    fav_dir.mkdir(parents=True)

    tsv_body = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
        "WordSource\tWordSourceInflectedForm\tWordDestination\tDeskSelected\n"
        "0\t1\tCat.\tKot.\tCat\tCat\tkot\t0\n"
    )
    legit_tsv = res_dir / "20261227000001-cat.en.tsv"
    legit_tsv.write_text(tsv_body, encoding="utf-8")
    outside_tsv = ws_root / "1-x.en.tsv"
    outside_tsv.write_text(tsv_body.replace("Cat", "Secret"), encoding="utf-8")
    (res_dir / "a-sub").mkdir()

    rp = {
        "results_dir": str(res_dir),
        "generated_results_dir": str(res_dir),
        "favorites_dir": str(fav_dir),
        "kardenwort_workspace": str(ws_root),
        "anki_mapping_file": str(ROOT_DIR / "anki-mapping.ini"),
        "storage_backend": "tsv",
    }

    # 1. SEC-8F-2: Reject NTFS ADS, DOS colon/space-before-dot, control chars, & mixed double-sep with 0 lstat calls
    lstat_calls = []
    lstat_overrides: dict[str, Any] = {}
    orig_lstat = ep._lstat_or_missing

    def _spy_lstat(path_arg: Path, *, label: str):
        norm_key = os.path.normcase(os.path.abspath(str(path_arg)))
        lstat_calls.append(str(path_arg))
        if norm_key in lstat_overrides:
            return lstat_overrides[norm_key]
        return orig_lstat(path_arg, label=label)

    monkeypatch.setattr(ep, "_lstat_or_missing", _spy_lstat)
    for bad_render_tsv in (
        "20261227000001-cat.en.tsv::$DATA",
        "20261227000001-cat.en.tsv:Zone.Identifier",
        f"{legit_tsv}:Zone.Identifier",
        "CON:foo",
        "CON .tsv",
        "NUL .",
        "LPT1 .txt",
        r"\/host\share\leak.tsv",
        r"/\host/share/leak.tsv",
        "20261227000001-cat\x01.en.tsv",
        "20261227000001-cat\n.en.tsv",
        "20261227000001-cat\x7f.en.tsv",
    ):
        with pytest.raises(desk.StructuredError) as r_err:
            controller._validate_http_render_tsv(bad_render_tsv, rp, None)
        assert r_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD, bad_render_tsv
    assert lstat_calls == [], lstat_calls

    assert Path(controller._validate_http_render_tsv(legit_tsv.name, rp, None)).name == legit_tsv.name
    assert Path(controller._validate_http_render_tsv(str(legit_tsv), rp, None)).name == legit_tsv.name

    # 2. SEC-8F-4: get_cached_session, _prepare_lookup_tsv_impl TTL cache, & companion .txt containment + byte cap
    tsv_adapter = desk.TsvStorageAdapter(resolved_paths=rp)
    for bad_slug, bad_lang in (
        ("sub/../../1-x", "en"),
        ("*", "en"),
        ("[a-z]*", "en"),
        ("-flag", "en"),
        ("CON", "en"),
        ("cat", "../evil"),
        ("cat", "en*"),
        ("cat", ""),
    ):
        assert tsv_adapter.get_cached_session(bad_slug, bad_lang, 3600, results_dir=res_dir) is None
    assert tsv_adapter.get_cached_session("cat", "en", 3600, results_dir=res_dir) == legit_tsv

    assert desk._find_contained_prepare_ttl_hit(res_dir, "20261227000099-cat.en.tsv", 3600) == legit_tsv
    assert desk._find_contained_prepare_ttl_hit(res_dir, "20261227000099-sub/../../1-x.en.tsv", 3600) is None
    assert desk._find_contained_prepare_ttl_hit(res_dir, "20261227000099-[a-z].en.tsv", 3600) is None

    # Companion .txt outside allowed_dir, symlink stat, and pre-read byte cap fail closed with INVALID_STATE
    outside_txt = ws_root / "outside.txt"
    outside_txt.write_text("Outside secret.", encoding="utf-8")
    with pytest.raises(desk.StructuredError) as esc_txt_err:
        desk._read_validated_companion_source(outside_txt, has_nonempty_sentences=True, allowed_dir=res_dir)
    assert esc_txt_err.value.error_code == desk.ErrorCode.INVALID_STATE

    comp_txt = res_dir / "20261227000001-cat.en.txt"
    comp_txt.write_text("Cat.", encoding="utf-8")
    restored_ok = tsv_adapter.restore_session("20261227000001", results_dir=res_dir)
    assert restored_ok["source_text"] == "Cat."

    symlink_st = SimpleNamespace(
        st_mode=stat.S_IFLNK | 0o777, st_nlink=1, st_dev=1, st_ino=99, st_size=4, st_mtime_ns=1
    )
    lstat_overrides[os.path.normcase(os.path.abspath(str(comp_txt)))] = symlink_st
    with pytest.raises(desk.StructuredError) as sym_txt_err:
        tsv_adapter.restore_session("20261227000001", results_dir=res_dir)
    assert sym_txt_err.value.error_code == desk.ErrorCode.INVALID_STATE
    lstat_overrides.clear()

    monkeypatch.setattr(desk, "MAX_COMPANION_SOURCE_TXT_BYTES", 32)
    comp_txt.write_text("A" * 64, encoding="utf-8")
    with pytest.raises(desk.StructuredError) as cap_err:
        tsv_adapter.restore_session("20261227000001", results_dir=res_dir)
    assert cap_err.value.error_code == desk.ErrorCode.INVALID_STATE
    comp_txt.write_text("Cat.", encoding="utf-8")

    # 3. SEC-8F-5: _run_render_flow_impl TSV-mode entry validation & contained write/read/unlink paths
    cfg = configparser.ConfigParser()
    cfg["storage"] = {"backend": "tsv"}
    cfg["settings"] = {"default_target_language": "ru", "save_translation_text": "true", "save_source_text": "true"}
    cfg["triggers"] = {
        "run_text_translation": "manual",
        "run_lemma_base_translation": "manual",
        "run_lemma_enrichment": "manual",
    }
    cfg["rendering"] = {"display_mode": "monolithic"}
    cfg["sentences_mode"] = {"enabled": "false"}
    cfg["wordfill"] = {"enabled": "false"}

    for bad_zid, bad_lang, bad_target in (
        ("../pwned_render", "en", "ru"),
        ("-bad", "en", "ru"),
        ("CON", "en", "ru"),
        ("00000000000000", "en", "ru"),
        ("20261227000001", "../evil", "ru"),
        ("20261227000001", "en*", "ru"),
        ("20261227000001", "en", "../../pwned"),
        ("20261227000001", "en", "CON"),
    ):
        cfg.set("settings", "default_target_language", bad_target)
        with pytest.raises(desk.StructuredError) as rf_err:
            desk._run_render_flow_impl(
                "Cat.", bad_lang, bad_zid, "single", cfg, rp, tsv_path=str(legit_tsv), spawn_children=False
            )
        assert rf_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD, (bad_zid, bad_lang, bad_target)
    assert list(ws_root.glob("*pwned*")) == []

    # Valid TSV render writes translation text strictly inside results_dir
    cfg.set("settings", "default_target_language", "ru")
    html_ok = desk._run_render_flow_impl(
        "Cat.", "en", "20261227000001", "single", cfg, rp, tsv_path=str(legit_tsv), spawn_children=False
    )
    assert "Cat" in html_ok
    trans_out = res_dir / "20261227000001-cat.ru.txt"
    assert trans_out.exists() and trans_out.read_text(encoding="utf-8") == "Kot."
    assert desk._resolve_render_read_translation_txt(False, res_dir, "20261227000001", "cat", "ru") == trans_out
    assert desk._resolve_render_read_translation_txt(False, res_dir, "../escape", "cat", "ru") is None


def test_step723_phase8i_sec8h1_sec8h3_render_tsv_private_storage_hardlink_preview_and_render_io_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.23 Phase 8I (SEC-8H-1, SEC-8H-3, SEC-8H-I1/I2): Private storage, hardlink, preview, & render I/O."""
    import configparser
    import os
    import stat
    from types import SimpleNamespace
    import kardenwort_controller as controller
    import kardenwort_desk as desk
    import kardenwort_export_publication as ep

    ws_root = tmp_path / "ws_8i"
    res_dir = ws_root / "results"
    fav_dir = ws_root / "favorites"
    res_dir.mkdir(parents=True)
    fav_dir.mkdir(parents=True)

    m_p = res_dir / "_kardenwort_exports" / ".m" / "p"
    m_p.mkdir(parents=True)
    kwmeta = m_p / "abcd1234.kwmeta"
    kwmeta.write_text("{}", encoding="utf-8")
    det_dir = res_dir / "_kardenwort_exports" / "detached_import" / "op_1_abc"
    det_dir.mkdir(parents=True)
    det_tsv = det_dir / "20261227000001-cat.en.tsv"
    det_tsv.write_text(
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\tWordDestination\tDeskSelected\n"
        "0\t1\tCat.\tCat\tKot\t1\n",
        encoding="utf-8",
    )
    legit_tsv = res_dir / "20261227000001-cat.en.tsv"
    legit_tsv.write_text(
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\tWordDestination\tDeskSelected\n"
        "0\t1\tCat.\tCat\tKot\t1\n",
        encoding="utf-8",
    )
    legit_txt = res_dir / "20261227000001-cat.en.txt"
    legit_txt.write_text("Cat.", encoding="utf-8")
    outside_tsv = ws_root / "outside.tsv"
    outside_tsv.write_text("OUTSIDE", encoding="utf-8")
    hardlinked_tsv = res_dir / "20261227000099-hl.en.tsv"
    os.link(outside_tsv, hardlinked_tsv)

    rp = {
        "results_dir": str(res_dir),
        "generated_results_dir": str(res_dir),
        "favorites_dir": str(fav_dir),
        "kardenwort_workspace": str(ws_root),
        "anki_mapping_file": str(ROOT_DIR / "anki-mapping.ini"),
        "storage_backend": "tsv",
    }

    # 1. SEC-8H-1: Reject private _kardenwort_exports, non-.tsv, trailing dot/space/sep, unsafe parent segs (0 lstats)
    lstat_calls: list[str] = []
    lstat_overrides: dict[str, Any] = {}
    orig_lstat = ep._lstat_or_missing

    def _spy_lstat(path_arg: Path, *, label: str):
        norm_key = os.path.normcase(os.path.abspath(str(path_arg)))
        lstat_calls.append(str(path_arg))
        if norm_key in lstat_overrides:
            return lstat_overrides[norm_key]
        return orig_lstat(path_arg, label=label)

    monkeypatch.setattr(ep, "_lstat_or_missing", _spy_lstat)
    for bad_tsv in (
        str(kwmeta),
        str(det_tsv),
        "_kardenwort_exports/detached_import/op_1_abc/20261227000001-cat.en.tsv",
        "_KARDENWORT_EXPORTS/20261227000001-cat.en.tsv",
        str(legit_txt),
        f"{legit_tsv.name}.",
        f"{legit_tsv.name} ",
        f"{legit_tsv.name}/",
        f"sub./{legit_tsv.name}",
        f"sub /{legit_tsv.name}",
        f"{res_dir}\\sub.\\{legit_tsv.name}",
    ):
        with pytest.raises(desk.StructuredError) as r_err:
            controller._validate_http_render_tsv(bad_tsv, rp, None)
        assert r_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD, bad_tsv
    assert lstat_calls == [], lstat_calls

    # Hardlinked TSV rejected with INVALID_STATE; valid regular TSV inside results_dir accepted
    with pytest.raises(desk.StructuredError) as hl_err:
        controller._validate_http_render_tsv(hardlinked_tsv.name, rp, None)
    assert hl_err.value.error_code == desk.ErrorCode.INVALID_STATE
    assert Path(controller._validate_http_render_tsv(legit_tsv.name, rp, None)).name == legit_tsv.name
    assert Path(controller._validate_http_render_tsv(str(legit_tsv), rp, None)).name == legit_tsv.name

    cfg = configparser.ConfigParser()
    cfg["storage"] = {"backend": "tsv"}
    cfg["settings"] = {"default_target_language": "ru", "save_translation_text": "true", "save_source_text": "true"}
    cfg["triggers"] = {
        "run_text_translation": "manual",
        "run_lemma_base_translation": "manual",
        "run_lemma_enrichment": "manual",
    }
    cfg["rendering"] = {"display_mode": "monolithic"}
    cfg["sentences_mode"] = {"enabled": "false"}
    cfg["wordfill"] = {"enabled": "false"}

    # Defense-in-depth: _run_render_flow_impl refuses TSV-mode writes targeting _kardenwort_exports/
    with pytest.raises(desk.StructuredError) as def_err:
        desk._run_render_flow_impl(
            "Cat.", "en", "20261227000001", "single", cfg, rp, tsv_path=str(det_tsv), spawn_children=False
        )
    assert def_err.value.error_code == desk.ErrorCode.INVALID_STATE
    assert not det_tsv.with_suffix(".txt").exists()

    # 2. SEC-8H-3: read_only_preview=True normalizes read_only=True & writes zero files; hardlink/reparse writes fail
    preloaded = {
        "session_zid": "../escape_preview",
        "headers": ["WordSource", "WordDestination"],
        "data_rows": [["Cat", "Kot"]],
        "comments": [],
    }
    before_tree = set(ws_root.rglob("*"))
    preview_html = desk._run_render_flow_impl(
        "PreviewEscaped!",
        "en",
        "../escape_preview",
        "single",
        cfg,
        rp,
        preloaded_bundle=preloaded,
        read_only_preview=True,
        spawn_children=False,
    )
    assert set(ws_root.rglob("*")) == before_tree
    assert "PreviewEscaped!" in preview_html

    outside_txt = ws_root / "outside_txt.txt"
    outside_txt.write_text("ORIGINAL_OUTSIDE", encoding="utf-8")
    hl_txt = res_dir / "20261227000099-hl.en.txt"
    os.link(outside_txt, hl_txt)
    with pytest.raises(desk.StructuredError) as hl_w1:
        desk._resolve_contained_results_write_path(res_dir, hl_txt.name, label="source text")
    assert hl_w1.value.error_code == desk.ErrorCode.INVALID_STATE
    with pytest.raises(desk.StructuredError) as hl_w2:
        desk._write_validated_render_source_txt(hl_txt, "CLOBBERED", "single", results_dir=res_dir)
    assert hl_w2.value.error_code == desk.ErrorCode.INVALID_STATE
    assert outside_txt.read_text(encoding="utf-8") == "ORIGINAL_OUTSIDE"

    # Missing source_text_path rejects redirected parent dir and results_dir escape before write_text
    missing_txt = res_dir / "20261227000098-missing.en.txt"
    lstat_overrides[os.path.normcase(os.path.abspath(str(res_dir)))] = SimpleNamespace(
        st_mode=stat.S_IFLNK | 0o777, st_nlink=1, st_dev=1, st_ino=55, st_size=0, st_mtime_ns=1
    )
    with pytest.raises(desk.StructuredError) as dir_err:
        desk._write_validated_render_source_txt(missing_txt, "NOPE", "single", results_dir=res_dir)
    assert dir_err.value.error_code == desk.ErrorCode.INVALID_STATE
    assert not missing_txt.exists()
    lstat_overrides.clear()

    with pytest.raises(desk.StructuredError) as esc_err:
        desk._write_validated_render_source_txt(ws_root / "escaped.en.txt", "NOPE", "single", results_dir=res_dir)
    assert esc_err.value.error_code == desk.ErrorCode.INVALID_PAYLOAD
    assert not (ws_root / "escaped.en.txt").exists()

    # 3. SEC-8H-I1 / SEC-8H-I2: fullmatch TTL, bounded translation_text_path, contained updates_dir & sibling TSVs
    assert desk._find_contained_prepare_ttl_hit(res_dir, "20261227000099-cat.en.tsv\n../../evil", 3600) is None
    assert desk._find_contained_prepare_ttl_hit(res_dir, "20261227000099-cat.en.tsv", 3600) == legit_tsv

    trans_txt = res_dir / "20261227000001-cat.ru.txt"
    trans_txt.write_text("Kot.\n", encoding="utf-8")
    assert desk._read_contained_render_translation_lines(trans_txt, res_dir) == ["Kot."]
    monkeypatch.setattr(desk, "MAX_COMPANION_SOURCE_TXT_BYTES", 8)
    trans_txt.write_text("X" * 32, encoding="utf-8")
    with pytest.raises(desk.StructuredError) as trans_cap_err:
        desk._read_contained_render_translation_lines(trans_txt, res_dir)
    assert trans_cap_err.value.error_code == desk.ErrorCode.INVALID_STATE

    updates_dir = res_dir / "20261227000001-cat.en.updates"
    updates_dir.mkdir()
    upd_js = updates_dir / "01.js"
    upd_js.write_text('{"stage": "finished"}', encoding="utf-8")
    monkeypatch.setattr(desk, "MAX_COMPANION_SOURCE_TXT_BYTES", 1024)
    assert desk._has_finished_update_js(updates_dir) is True
    lstat_overrides[os.path.normcase(os.path.abspath(str(updates_dir)))] = SimpleNamespace(
        st_mode=stat.S_IFLNK | 0o777, st_nlink=1, st_dev=1, st_ino=77, st_size=0, st_mtime_ns=1
    )
    assert desk._has_finished_update_js(updates_dir) is False
    lstat_overrides.clear()

    sib_tsv = res_dir / "20261227000002-child.en.tsv"
    sib_tsv.write_text("WordSource\nDog\n", encoding="utf-8")
    # Skips hardlinked 20261227000099-hl.en.tsv and symlinked siblings while keeping real sibling
    assert desk._iter_contained_sibling_tsvs(legit_tsv, "202612270000") == [sib_tsv]
    lstat_overrides[os.path.normcase(os.path.abspath(str(sib_tsv)))] = SimpleNamespace(
        st_mode=stat.S_IFLNK | 0o777, st_nlink=1, st_dev=1, st_ino=78, st_size=12, st_mtime_ns=1
    )
    assert desk._iter_contained_sibling_tsvs(legit_tsv, "202612270000") == []
    lstat_overrides.clear()


def test_step724_history_pure_save_history_transitions_and_invariants() -> None:
    """Step 7.24 Task 4.2: Pure SaveHistory state transitions, 1-to-1 rekeying, NFC/alias, & collision rejection."""
    node_script = r"""
'use strict';
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

function deepFreeze(obj) {
  if (!obj || typeof obj !== 'object') return obj;
  Object.freeze(obj);
  for (const key of Object.keys(obj)) {
    deepFreeze(obj[key]);
  }
  return obj;
}

function plain(val) {
  return JSON.parse(JSON.stringify(val));
}

const delSrc = fs.readFileSync('web/js/features/save-history-deletions.js', 'utf8');
const src = fs.readFileSync('web/js/features/save-history.js', 'utf8');
assert.strictEqual(/\.indexOf\(\s*(?:true|false)\s*\)/.test(src), false, 'No bool-array indexOf in save-history.js');
assert.strictEqual(
  /\.indexOf\(\s*(?:true|false)\s*\)/.test(delSrc),
  false,
  'No bool-array indexOf in save-history-deletions.js'
);
const ctx = { window: {} };
vm.runInNewContext(delSrc, ctx);
vm.runInNewContext(src, ctx);
const sh = ctx.window.SaveHistory;
assert.ok(sh && typeof sh.applySaveAcknowledgement === 'function', 'Missing window.SaveHistory API');

// 1. Core R1: rename Haus -> Heim -> ack -> Undo -> ack -> Redo (frozen inputs unchanged)
const actRename1 = deepFreeze({
  type: 'edit', rowId: 0, tokenOrder: 0, sentenceIdx: 1,
  column: 'WordSource', oldValue: 'Haus', newValue: 'Heim', targetLemma: 'Haus',
});
const ack0 = deepFreeze({});
const ackAfterEdit = deepFreeze(sh.recordIntent(ack0, actRename1, true, true));
assert.strictEqual(Object.keys(ack0).length, 0);
assert.strictEqual(sh.pendingDeltas(ackAfterEdit).length, 1);

const state1 = deepFreeze({ acknowledgedValues: ackAfterEdit, historyStack: [actRename1], historyIndex: 0 });
const snap1 = deepFreeze([
  { row_id: 0, token_order: 0, sentence_idx: 1, column: 'WordSource', target_lemma: 'Haus', value: 'Heim' },
]);
const optsDefault = deepFreeze({ lemmaColName: 'WordSource' });
const res1 = sh.applySaveAcknowledgement(state1, snap1, optsDefault);
assert.deepStrictEqual(plain(res1.pendingDeltas), []);
assert.strictEqual(res1.historyIndex, 0);
assert.strictEqual(res1.historyStack[0].targetLemma, 'Heim');
assert.strictEqual(res1.historyStack[0].oldValue, 'Haus');
assert.strictEqual(res1.historyStack[0].newValue, 'Heim');
assert.ok(res1.acknowledgedValues['1:0:heim:WordSource']);
assert.strictEqual(res1.acknowledgedValues['1:0:haus:WordSource'], undefined);
assert.strictEqual(res1.acknowledgedValues['1:0:heim:WordSource'].delta.target_lemma, 'Heim');

const ackAfterUndo = deepFreeze(
  sh.recordIntent(deepFreeze(res1.acknowledgedValues), res1.historyStack[0], false, false)
);
const undoPending = sh.pendingDeltas(ackAfterUndo);
assert.strictEqual(undoPending.length, 1);
assert.strictEqual(undoPending[0].target_lemma, 'Heim');
assert.strictEqual(undoPending[0].value, 'Haus');

const resUndoSave = sh.applySaveAcknowledgement(
  deepFreeze({ acknowledgedValues: ackAfterUndo, historyStack: res1.historyStack, historyIndex: -1 }),
  deepFreeze(undoPending),
  optsDefault
);
assert.deepStrictEqual(plain(resUndoSave.pendingDeltas), []);
assert.strictEqual(resUndoSave.historyStack[0].targetLemma, 'Haus');
const ackAfterRedo = sh.recordIntent(resUndoSave.acknowledgedValues, resUndoSave.historyStack[0], true, false);
const redoPending = sh.pendingDeltas(ackAfterRedo);
assert.strictEqual(redoPending.length, 1);
assert.strictEqual(redoPending[0].target_lemma, 'Haus');
assert.strictEqual(redoPending[0].value, 'Heim');

// 2. Multi-column, grouped delete indices, both sides of cursor, and unsubmitted pending field survival
const multiState = deepFreeze({
  acknowledgedValues: {
    '1:0:haus:WordSource': {
      value: 'Haus', current: 'Haus',
      delta: { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'Haus', value: 'Heim' },
    },
    '1:0:haus:WordDestination': {
      value: 'дом', current: 'жилище',
      delta: {
        row_id: 0, sentence_idx: 1, token_order: 0,
        column: 'WordDestination', target_lemma: 'Haus', value: 'жилище',
      },
    },
    '1:0:haus:_delete': {
      value: false, current: false,
      delta: { row_id: 0, sentence_idx: 1, token_order: 0, column: '_delete', target_lemma: 'Haus', value: true },
    },
    '2:0:baum:WordSource': {
      value: 'Baum', current: 'Buche',
      delta: { row_id: 0, sentence_idx: 2, token_order: 0, column: 'WordSource', target_lemma: 'Baum', value: 'Buche' },
    },
    '1:0:_delete': {
      value: false, current: true,
      delta: { row_id: 9, sentence_idx: 1, token_order: 0, column: '_delete', value: true },
    },
  },
  historyStack: [
    {
      type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
      column: 'WordDestination', oldValue: 'дом', newValue: 'жилище', targetLemma: 'Haus',
    },
    {
      type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
      column: 'WordSource', oldValue: 'Haus', newValue: 'Heim', targetLemma: 'Haus',
    },
    { type: 'delete', rowIds: [0, 0], sentenceIndices: [1, 2], tokenOrders: [0, 0], targetLemmas: ['Haus', 'Baum'] },
    {
      type: 'edit', rowId: 0, sentenceIdx: 2, tokenOrder: 0,
      column: 'WordSource', oldValue: 'Baum', newValue: 'Buche', targetLemma: 'Baum',
    },
  ],
  historyIndex: 0,
});
const multiRes = sh.applySaveAcknowledgement(multiState, snap1, optsDefault);
// In-flight undo of Haus->Heim (current was 'Haus', value advanced to 'Heim') stays dirty!
assert.strictEqual(multiRes.acknowledgedValues['1:0:heim:WordSource'].value, 'Heim');
assert.strictEqual(multiRes.acknowledgedValues['1:0:heim:WordSource'].current, 'Haus');
assert.strictEqual(sh.hasPendingEdit(multiRes, snap1[0]), true);
// Unsubmitted translation keeps value='дом', current='жилище', moved to 'Heim'
assert.strictEqual(multiRes.acknowledgedValues['1:0:heim:WordDestination'].value, 'дом');
assert.strictEqual(multiRes.acknowledgedValues['1:0:heim:WordDestination'].current, 'жилище');
assert.strictEqual(multiRes.acknowledgedValues['1:0:heim:WordDestination'].delta.target_lemma, 'Heim');
// Qualified delete moved to Heim; unqualified group delete preserved without gaining target_lemma
assert.strictEqual(multiRes.acknowledgedValues['1:0:heim:_delete'].delta.target_lemma, 'Heim');
assert.strictEqual(multiRes.acknowledgedValues['1:0:_delete'].delta.target_lemma, undefined);
// Tab 2 row sharing row_id=0 untouched!
assert.strictEqual(multiRes.acknowledgedValues['2:0:baum:WordSource'].delta.target_lemma, 'Baum');
// Both sides of cursor retargeted; grouped delete updates ONLY index 0 ('Haus'->'Heim'), leaves index 1 ('Baum')
assert.strictEqual(multiRes.historyStack[0].targetLemma, 'Heim');
assert.strictEqual(multiRes.historyStack[1].targetLemma, 'Heim');
assert.deepStrictEqual(plain(multiRes.historyStack[2].targetLemmas), ['Heim', 'Baum']);
assert.strictEqual(multiRes.historyStack[3].targetLemma, 'Baum');
assert.strictEqual(multiRes.historyIndex, 0);

// 3. Overlapping old/new keys: 1-to-1 swap (bei<->der) & chain (bei->tmp, der->bei) on shared coord (1,0)
const swapState = deepFreeze({
  acknowledgedValues: {
    '1:0:bei:WordSource': {
      value: 'bei', current: 'der',
      delta: { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'bei', value: 'der' },
    },
    '1:0:bei:WordDestination': {
      value: 'у', current: 'при',
      delta: {
        row_id: 0, sentence_idx: 1, token_order: 0,
        column: 'WordDestination', target_lemma: 'bei', value: 'при',
      },
    },
    '1:0:der:WordSource': {
      value: 'der', current: 'bei',
      delta: { row_id: 1, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'der', value: 'bei' },
    },
    '1:0:der:WordDestination': {
      value: 'этот', current: 'тот',
      delta: {
        row_id: 1, sentence_idx: 1, token_order: 0,
        column: 'WordDestination', target_lemma: 'der', value: 'тот',
      },
    },
  },
  historyStack: [
    { type: 'delete', rowIds: [0, 1], sentenceIndices: [1, 1], tokenOrders: [0, 0], targetLemmas: ['bei', 'der'] },
  ],
  historyIndex: 0,
});
const swapSnap = deepFreeze([
  { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'bei', value: 'der' },
  { row_id: 1, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'der', value: 'bei' },
]);
const swapRes = sh.applySaveAcknowledgement(swapState, swapSnap, optsDefault);
assert.strictEqual(swapRes.acknowledgedValues['1:0:der:WordDestination'].current, 'при');
assert.strictEqual(swapRes.acknowledgedValues['1:0:bei:WordDestination'].current, 'тот');
assert.deepStrictEqual(plain(swapRes.historyStack[0].targetLemmas), ['der', 'bei']);

const chainSnap = deepFreeze([
  { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'bei', value: 'tmp' },
  { row_id: 1, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'der', value: 'bei' },
]);
const chainRes = sh.applySaveAcknowledgement(swapState, chainSnap, optsDefault);
assert.strictEqual(chainRes.acknowledgedValues['1:0:tmp:WordDestination'].current, 'при');
assert.strictEqual(chainRes.acknowledgedValues['1:0:bei:WordDestination'].current, 'тот');
assert.strictEqual(chainRes.acknowledgedValues['1:0:der:WordDestination'], undefined);
assert.deepStrictEqual(plain(chainRes.historyStack[0].targetLemmas), ['tmp', 'bei']);

// 4. Draft rows, custom lemma alias, NFC/NFD equivalence, case-only display update, prototype keys
const nfdUber = 'U\u0308ber';
const nfcLowerUber = '\u00fcber';
const customState = deepFreeze({
  acknowledgedValues: {
    '1:0:\u00fcber:LemmaAlias': {
      value: nfdUber, current: nfcLowerUber,
      delta: {
        row_id: 0, sentence_idx: 1, token_order: 0,
        column: 'LemmaAlias', target_lemma: nfdUber, value: nfcLowerUber,
      },
    },
    'draft:7:LemmaAlias': {
      value: 'constructor', current: 'toString',
      delta: {
        row_id: 7, sentence_idx: '', token_order: '',
        column: 'LemmaAlias', target_lemma: 'constructor', value: 'toString',
      },
    },
    'draft:8:LemmaAlias': {
      value: 'constructor', current: 'other',
      delta: {
        row_id: 8, sentence_idx: '', token_order: '',
        column: 'LemmaAlias', target_lemma: 'constructor', value: 'other',
      },
    },
  },
  historyStack: [
    {
      type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
      column: 'LemmaAlias', oldValue: nfdUber, newValue: nfcLowerUber, targetLemma: nfdUber,
    },
    {
      type: 'edit', rowId: 7, sentenceIdx: '', tokenOrder: '',
      column: 'LemmaAlias', oldValue: 'constructor', newValue: 'toString', targetLemma: 'constructor',
    },
    {
      type: 'edit', rowId: 8, sentenceIdx: '', tokenOrder: '',
      column: 'LemmaAlias', oldValue: 'constructor', newValue: 'other', targetLemma: 'constructor',
    },
  ],
  historyIndex: 2,
});
const customSnap = deepFreeze([
  { row_id: 0, sentence_idx: 1, token_order: 0, column: 'LemmaAlias', target_lemma: nfdUber, value: nfcLowerUber },
  {
    row_id: 7, sentence_idx: '', token_order: '',
    column: 'LemmaAlias', target_lemma: 'constructor', value: 'toString',
  },
]);
const customRes = sh.applySaveAcknowledgement(customState, customSnap, deepFreeze({ lemmaColName: 'LemmaAlias' }));
assert.strictEqual(Object.keys(customRes.acknowledgedValues).length, 3);
assert.strictEqual(customRes.acknowledgedValues['1:0:\u00fcber:LemmaAlias'].delta.target_lemma, nfcLowerUber);
assert.strictEqual(customRes.acknowledgedValues['1:0:\u00fcber:LemmaAlias'].value, nfcLowerUber);
assert.strictEqual(customRes.acknowledgedValues['draft:7:LemmaAlias'].delta.target_lemma, 'toString');
assert.strictEqual(customRes.acknowledgedValues['draft:8:LemmaAlias'].delta.target_lemma, 'constructor');
assert.strictEqual(customRes.historyStack[0].targetLemma, nfcLowerUber);
assert.strictEqual(customRes.historyStack[1].targetLemma, 'toString');
assert.strictEqual(customRes.historyStack[2].targetLemma, 'constructor');

// 5. Selection-only snapshot never acknowledges text changes
const selOnlyRes = sh.applySaveAcknowledgement(
  state1,
  deepFreeze([
    { row_id: 0, sentence_idx: 1, token_order: 0, column: 'DeskSelected', target_lemma: 'Haus', value: '1' },
  ]),
  optsDefault
);
assert.strictEqual(selOnlyRes.pendingDeltas.length, 1);
assert.strictEqual(selOnlyRes.pendingDeltas[0].value, 'Heim');

// 6. Fail-closed collision & invalid-snapshot checks leave prior state completely intact
const collisionState = deepFreeze({
  acknowledgedValues: {
    '1:0:bei:WordDestination': {
      value: 'у', current: 'при',
      delta: {
        row_id: 0, sentence_idx: 1, token_order: 0,
        column: 'WordDestination', target_lemma: 'bei', value: 'при',
      },
    },
    '1:0:der:WordSource': {
      value: 'der', current: 'der',
      delta: { row_id: 1, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'der', value: 'der' },
    },
  },
  historyStack: [
    {
      type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
      column: 'WordDestination', oldValue: 'у', newValue: 'при', targetLemma: 'bei',
    },
  ],
  historyIndex: 0,
});
assert.throws(
  () => sh.applySaveAcknowledgement(
    collisionState,
    deepFreeze([
      { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'bei', value: 'der' },
    ]),
    optsDefault
  ),
  /collision/i
);
assert.throws(
  () => sh.applySaveAcknowledgement(
    swapState,
    deepFreeze([
      { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'bei', value: 'zu' },
      { row_id: 1, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'der', value: 'zu' },
    ]),
    optsDefault
  ),
  /duplicate|collision/i
);
assert.throws(
  () => sh.applySaveAcknowledgement(
    state1,
    deepFreeze([
      { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'Haus', value: '   ' },
    ]),
    optsDefault
  ),
  /non-empty/i
);

// 7. Phase 5.2: 1-to-1 deletion binding (order-independent), inline vs receipt exclusivity, & stale restore scrub
const delState = deepFreeze({
  acknowledgedValues: {
    '1:0:haus:WordSource': {
      value: 'Haus', current: 'Heim',
      delta: { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'Haus', value: 'Heim' },
    },
    '1:0:haus:_delete': {
      value: false, current: true,
      delta: { row_id: 0, sentence_idx: 1, token_order: 0, column: '_delete', target_lemma: 'Haus', value: true },
    },
    '1:1:apfel:_delete': {
      value: false, current: true,
      delta: { row_id: 1, sentence_idx: 1, token_order: 1, column: '_delete', target_lemma: 'Apfel', value: true },
    },
  },
  historyStack: [
    {
      type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
      column: 'WordSource', oldValue: 'Haus', newValue: 'Heim', targetLemma: 'Haus',
    },
    {
      type: 'delete', rowIds: [0, 1], sentenceIndices: [1, 1],
      tokenOrders: [0, 1], targetLemmas: ['Haus', 'Apfel'],
    },
  ],
  historyIndex: 1,
});
const delSnap = deepFreeze([
  { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'Haus', value: 'Heim' },
  { row_id: 0, sentence_idx: 1, token_order: 0, column: '_delete', target_lemma: 'Haus', value: true },
  { row_id: 1, sentence_idx: 1, token_order: 1, column: '_delete', target_lemma: 'Apfel', value: true },
]);
// Reversed response order + omitted row_id (receipt shape) matches uniquely 1-to-1
const delRespReversed = deepFreeze([
  {
    column: '_delete', sentence_idx: 1, token_order: 1, value: true, target_lemma: 'Apfel',
    restore: [{ id: 12, sentence_index: 1, token_order: 1, lemma: 'Apfel' }],
  },
  {
    column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
    restore: [{ id: 11, sentence_index: 1, token_order: 0, lemma: 'Heim' }],
  },
]);
const inlineRes = sh.applySaveAcknowledgement(
  delState, delSnap, deepFreeze({ lemmaColName: 'WordSource', deletedRows: delRespReversed })
);
assert.strictEqual(inlineRes.acknowledgedValues['1:0:heim:_delete'].delta.restore[0].lemma, 'Heim');
assert.strictEqual(inlineRes.acknowledgedValues['1:0:heim:_delete'].delta.restore_receipt, undefined);
assert.strictEqual(inlineRes.acknowledgedValues['1:1:apfel:_delete'].delta.restore[0].lemma, 'Apfel');

const rcptId = '1735300000-0123456789abcdef0123456789abcdef';
const rcptRes = sh.applySaveAcknowledgement(
  delState, delSnap, deepFreeze({ lemmaColName: 'WordSource', deletedRows: delRespReversed, receiptId: rcptId })
);
assert.strictEqual(rcptRes.acknowledgedValues['1:0:heim:_delete'].delta.restore_receipt, rcptId);
assert.strictEqual(rcptRes.acknowledgedValues['1:0:heim:_delete'].delta.restore, undefined);

// Restoration ack clears restore/restore_receipt so Redo Delete never reuses an old descriptor
const undoDelAck = sh.recordIntent(inlineRes.acknowledgedValues, inlineRes.historyStack[1], false, false);
const undoDelSnap = deepFreeze(sh.pendingDeltas(undoDelAck));
const restoreAck = sh.applySaveAcknowledgement(
  deepFreeze({ acknowledgedValues: undoDelAck, historyStack: inlineRes.historyStack, historyIndex: 0 }),
  undoDelSnap,
  deepFreeze({
    lemmaColName: 'WordSource',
    deletedRows: [
      { column: '_delete', sentence_idx: 1, token_order: 0, value: false, target_lemma: 'Heim', restore: [] },
      { column: '_delete', sentence_idx: 1, token_order: 1, value: false, target_lemma: 'Apfel', restore: [] },
    ],
  })
);
assert.strictEqual(restoreAck.acknowledgedValues['1:0:heim:_delete'].delta.restore, undefined);
assert.strictEqual(restoreAck.acknowledgedValues['1:0:heim:_delete'].delta.restore_receipt, undefined);
const redoDelAck = sh.recordIntent(restoreAck.acknowledgedValues, restoreAck.historyStack[1], true, false);
const redoDelPending = sh.pendingDeltas(redoDelAck);
assert.strictEqual(redoDelPending.length, 2);
assert.strictEqual(redoDelPending[0].restore, undefined);
assert.strictEqual(redoDelPending[0].restore_receipt, undefined);

// 8. Phase 5.2 Migration rule 2: legacy Haus echo accepted ONLY when rename + Delete + single agreeing Heim record
const singleDelState = deepFreeze({
  acknowledgedValues: {
    '1:0:haus:WordSource': delState.acknowledgedValues['1:0:haus:WordSource'],
    '1:0:haus:_delete': delState.acknowledgedValues['1:0:haus:_delete'],
  },
  historyStack: [
    delState.historyStack[0],
    { type: 'delete', rowIds: [0], sentenceIndices: [1], tokenOrders: [0], targetLemmas: ['Haus'] },
  ],
  historyIndex: 1,
});
const singleDelSnap = deepFreeze([delSnap[0], delSnap[1]]);
const legacyOk = sh.applySaveAcknowledgement(
  singleDelState,
  singleDelSnap,
  deepFreeze({
    lemmaColName: 'WordSource',
    receiptId: rcptId,
    deletedRows: [{
      column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Haus',
      restore: [{ id: 11, sentence_index: 1, token_order: 0, lemma: 'Heim' }],
    }],
  })
);
assert.strictEqual(legacyOk.acknowledgedValues['1:0:heim:_delete'].delta.restore_receipt, rcptId);
assert.strictEqual(legacyOk.acknowledgedValues['1:0:heim:_delete'].delta.restore, undefined);

// TSV CLI restore record ({row_id, values}) accepted when target_lemma is Heim, rejected on legacy Haus echo
const tsvOk = sh.applySaveAcknowledgement(
  singleDelState,
  singleDelSnap,
  deepFreeze({
    lemmaColName: 'WordSource',
    deletedRows: [{
      row_id: 0, column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
      restore: [{ row_id: 0, values: ['0', 'Haus', 'Heim', 'дом', '1'] }],
    }],
  })
);
assert.strictEqual(tsvOk.acknowledgedValues['1:0:heim:_delete'].delta.restore[0].values[2], 'Heim');
assert.throws(
  () => sh.applySaveAcknowledgement(
    singleDelState,
    singleDelSnap,
    deepFreeze({
      lemmaColName: 'WordSource',
      deletedRows: [{
        row_id: 0, column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Haus',
        restore: [{ row_id: 0, values: ['0', 'Haus', 'Heim', 'дом', '1'] }],
      }],
    })
  ),
  /mismatch/i
);

// 9. Adverse deletion responses fail closed before mutating frozen state
const badDeletedRowsCases = [
  [], // omitted item
  [delRespReversed[1], delRespReversed[1]], // duplicate item
  [{ column: '_delete', sentence_idx: 1, token_order: 99, value: true, target_lemma: 'Heim',
     restore: [{ sentence_index: 1, token_order: 0, lemma: 'Heim' }] }], // wrong token_order binding
  [{ row_id: 99, column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ sentence_index: 1, token_order: 0, lemma: 'Heim' }] }], // wrong row_id binding
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Fremd',
     restore: [{ sentence_index: 1, token_order: 0, lemma: 'Heim' }] }], // unrelated target spelling
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Haus',
     restore: [{ sentence_index: 1, token_order: 0, lemma: 'Fremd' }] }], // legacy echo with wrong record lemma
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Haus',
     restore: [
       { sentence_index: 1, token_order: 0, lemma: 'Heim' },
       { sentence_index: 1, token_order: 0, lemma: 'Heim' },
     ] }], // >1 record on legacy echo
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{}] }], // empty record missing lemma & values
];
for (const badRows of badDeletedRowsCases) {
  assert.throws(
    () => sh.applySaveAcknowledgement(
      singleDelState,
      singleDelSnap,
      deepFreeze({ lemmaColName: 'WordSource', deletedRows: badRows })
    ),
    /deletion|mismatch|count|ambiguous/i
  );
}
// Unqualified group Delete rejects a returned target_lemma narrowing the group
const unqState = deepFreeze({
  acknowledgedValues: {
    '1:0:_delete': {
      value: false, current: true,
      delta: { row_id: 0, sentence_idx: 1, token_order: 0, column: '_delete', value: true },
    },
  },
  historyStack: [{ type: 'delete', rowIds: [0], sentenceIndices: [1], tokenOrders: [0] }],
  historyIndex: 0,
});
const unqSnap = deepFreeze([{ row_id: 0, sentence_idx: 1, token_order: 0, column: '_delete', value: true }]);
assert.throws(
  () => sh.applySaveAcknowledgement(
    unqState, unqSnap,
    deepFreeze({
      lemmaColName: 'WordSource',
      deletedRows: [{
        column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'bei',
        restore: [{ sentence_index: 1, token_order: 0, lemma: 'bei' }],
      }],
    })
  ),
  /mismatch/i
);
const unqOk = sh.applySaveAcknowledgement(
  unqState, unqSnap,
  deepFreeze({
    lemmaColName: 'WordSource',
    deletedRows: [{
      column: '_delete', sentence_idx: 1, token_order: 0, value: true,
      restore: [
        { sentence_index: 1, token_order: 0, lemma: 'bei' },
        { sentence_index: 1, token_order: 0, lemma: 'der' },
      ],
    }],
  })
);
assert.strictEqual(unqOk.acknowledgedValues['1:0:_delete'].delta.target_lemma, undefined);
assert.strictEqual(unqOk.acknowledgedValues['1:0:_delete'].delta.restore.length, 2);

// 10. Phase 5.3 D4: planSaveBatch splits pending restore before dependent edit/overview selection & scopes follow-up
const mixedPending = deepFreeze([
  { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'Heim', value: 'Haus' },
  { row_id: 0, sentence_idx: 0, target_sentence_idx: 1, token_order: 0, overview: true,
    column: 'DeskSelected', target_lemma: 'Heim', value: '1' },
  { row_id: 0, sentence_idx: 1, token_order: 0, column: '_delete', target_lemma: 'Heim', value: false,
    restore: [{ id: 11, sentence_index: 1, token_order: 0, lemma: 'Heim' }] },
  { row_id: 0, sentence_idx: 2, token_order: 0, column: 'WordDestination', target_lemma: 'Baum', value: 'дуб' },
]);
const splitPlan = sh.planSaveBatch(mixedPending);
assert.strictEqual(splitPlan.hasDeferred, true);
assert.strictEqual(splitPlan.batch.length, 2);
assert.strictEqual(splitPlan.batch[0].column, '_delete');
assert.strictEqual(splitPlan.batch[1].target_lemma, 'Baum');
assert.strictEqual(splitPlan.deferred.length, 2);
// Follow-up scoped to deferredOccs excludes a brand-new unrelated edit on Baum made during Write 1
const afterRestorePending = deepFreeze([
  { row_id: 0, sentence_idx: 1, token_order: 0, column: 'WordSource', target_lemma: 'Heim', value: 'Haus' },
  { row_id: 0, sentence_idx: 2, token_order: 0, column: 'WordSource', target_lemma: 'Baum', value: 'Buche' },
]);
const followUpPlan = sh.planSaveBatch(afterRestorePending, splitPlan.deferredOccs);
assert.strictEqual(followUpPlan.hasDeferred, false);
assert.strictEqual(followUpPlan.batch.length, 1);
assert.strictEqual(followUpPlan.batch[0].target_lemma, 'Heim');
assert.strictEqual(followUpPlan.batch[0].value, 'Haus');
// Ordinary Undo without dependent edit runs in a single batch
const ordUndoPlan = sh.planSaveBatch(deepFreeze([mixedPending[2]]));
assert.strictEqual(ordUndoPlan.hasDeferred, false);
assert.strictEqual(ordUndoPlan.batch.length, 1);

// 11. Phase 5 remediation (CODE-724-C2 / SPEC-724-I2 / SEC-724-I1 / SEC-724-I2):
//     strict SQLite vs TSV restore record shapes, per-record session_zid, & safe key cloning
const c2Session = '20261227070501';
const c2BadQualifiedCases = [
  // SQLite record missing sentence_index / token_order
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ lemma: 'Heim', session_zid: c2Session }] }],
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ sentence_index: 1, lemma: 'Heim', session_zid: c2Session }] }],
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ sentence_index: [1], token_order: 0, lemma: 'Heim', session_zid: c2Session }] }],
  // SQLite record with foreign session_zid inside matching top-level response
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ sentence_index: 1, token_order: 0, lemma: 'Heim', session_zid: '99999999999999' }] }],
  // Legacy Haus echo missing coords or carrying foreign session_zid
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Haus',
     restore: [{ lemma: 'Heim', session_zid: c2Session }] }],
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Haus',
     restore: [{ sentence_index: 1, token_order: 0, lemma: 'Heim', session_zid: '99999999999999' }] }],
  // Malformed TSV records: empty values, missing row_id, negative row_id, non-string cell
  [{ row_id: 0, column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ values: [] }] }],
  [{ row_id: 0, column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ row_id: 0, values: [] }] }],
  [{ row_id: 0, column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ values: ['0', '1', 'Heim'] }] }],
  [{ row_id: 0, column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ row_id: -1, values: ['0', '1', 'Heim'] }] }],
  [{ row_id: 0, column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
     restore: [{ row_id: 0, values: ['0', 123, 'Heim'] }] }],
];
for (const badRows of c2BadQualifiedCases) {
  assert.throws(
    () => sh.applySaveAcknowledgement(
      singleDelState,
      singleDelSnap,
      deepFreeze({ lemmaColName: 'WordSource', sessionZid: c2Session, deletedRows: badRows })
    ),
    /deletion|mismatch|count|ambiguous/i
  );
}
// Unqualified Delete MUST reject empty {}, array [], blank SQLite lemma, foreign session_zid, & empty TSV values
const c2BadUnqCases = [
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, restore: [{}] }],
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, restore: [[]] }],
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true,
     restore: [{ sentence_index: 1, token_order: 0, lemma: '   ', session_zid: c2Session }] }],
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true,
     restore: [{ sentence_index: 1, token_order: 0, lemma: 'bei', session_zid: '99999999999999' }] }],
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, restore: [{ values: [] }] }],
  [{ column: '_delete', sentence_idx: 1, token_order: 0, value: true, restore: [{ row_id: 0, values: [] }] }],
];
for (const badUnq of c2BadUnqCases) {
  assert.throws(
    () => sh.applySaveAcknowledgement(
      unqState,
      unqSnap,
      deepFreeze({ lemmaColName: 'WordSource', sessionZid: c2Session, deletedRows: badUnq })
    ),
    /deletion|mismatch|count|ambiguous/i
  );
}
// Valid unqualified TSV record passes
const unqTsvOk = sh.applySaveAcknowledgement(
  unqState,
  unqSnap,
  deepFreeze({
    lemmaColName: 'WordSource',
    sessionZid: c2Session,
    deletedRows: [{
      row_id: 0, column: '_delete', sentence_idx: 1, token_order: 0, value: true,
      restore: [{ row_id: 0, values: ['0', '1', 'bei', 'у', '1'] }],
    }],
  })
);
assert.strictEqual(unqTsvOk.acknowledgedValues['1:0:_delete'].delta.restore[0].values[2], 'bei');

// SEC-724-I2: safe own-key cloning excludes __proto__/constructor/prototype on parsed JSON restore records
const protoRec = JSON.parse(
  '{"id":11,"sentence_index":1,"token_order":0,"lemma":"Heim","session_zid":"20261227070501",' +
  '"__proto__":{"polluted":true},"constructor":"bad","prototype":"bad"}'
);
const protoRes = sh.applySaveAcknowledgement(
  singleDelState,
  singleDelSnap,
  {
    lemmaColName: 'WordSource',
    sessionZid: c2Session,
    deletedRows: [{
      column: '_delete', sentence_idx: 1, token_order: 0, value: true, target_lemma: 'Heim',
      restore: [protoRec],
    }],
  }
);
const clonedProto = protoRes.acknowledgedValues['1:0:heim:_delete'].delta.restore[0];
assert.strictEqual(clonedProto.lemma, 'Heim');
assert.strictEqual(Object.getPrototypeOf(clonedProto), Object.getPrototypeOf(protoRes));
assert.strictEqual(clonedProto.polluted, undefined);
assert.strictEqual(Object.prototype.hasOwnProperty.call(clonedProto, '__proto__'), false);
assert.strictEqual(Object.prototype.hasOwnProperty.call(clonedProto, 'constructor'), false);
assert.strictEqual(Object.prototype.hasOwnProperty.call(clonedProto, 'prototype'), false);
assert.strictEqual(({}).polluted, undefined);

process.stdout.write(JSON.stringify({ ok: true, checks: 11 }));
"""
    proc = subprocess.run(
        ["node", "-e", node_script],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"Node save-history contract failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert parsed == {"ok": True, "checks": 11}

    # Verify served web/index.html & offline kardenwort_desk.py load both history scripts once before app.js
    index_html = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
    shd_tag = '<script src="/js/features/save-history-deletions.js"></script>'
    sh_tag = '<script src="/js/features/save-history.js"></script>'
    sm_tag = '<script src="/js/features/selection-membership.js"></script>'
    app_tag = '<script src="/js/app.js"></script>'
    assert index_html.count(shd_tag) == 1, "Expected 1 save-history-deletions.js tag in web/index.html"
    assert index_html.count(sh_tag) == 1, "Expected 1 save-history.js tag in web/index.html"
    assert index_html.index(sm_tag) < index_html.index(shd_tag) < index_html.index(sh_tag) < index_html.index(app_tag)

    desk_src = (ROOT_DIR / "kardenwort_desk.py").read_text(encoding="utf-8")
    assert desk_src.count('"features/save-history-deletions.js"') == 1
    assert desk_src.count('"features/save-history.js"') == 1
    assert (
        desk_src.index('"features/selection-membership.js"')
        < desk_src.index('"features/save-history-deletions.js"')
        < desk_src.index('"features/save-history.js"')
        < desk_src.index('"app.js"')
    )


def test_step724_snapshot_r4_worktree_mixed_attempt_rehearsal_and_drift_controls(tmp_path: Path):
    """Step 7.24 Phase 6 (R4): Worktree dirtiness variants, rehearsal-as-final, mixed attempts, and pre-tag drift."""
    from scripts import snapshot_check as sc

    def _git(cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    tpl_work = tmp_path / "_tpl"
    tpl_work.mkdir()
    _git(tpl_work, "init", "-b", "main")
    _git(tpl_work, "config", "user.email", "test@example.invalid")
    _git(tpl_work, "config", "user.name", "Test")
    (tpl_work / "README.md").write_text("ok\n", encoding="utf-8")
    _git(tpl_work, "add", "README.md")
    _git(tpl_work, "commit", "-m", "init")

    repos_root = tmp_path / "repos"
    origins_root = tmp_path / "origins"
    repos_root.mkdir()
    origins_root.mkdir()

    registry: dict[str, Path] = {}
    commits_map: dict[str, tuple[str, str]] = {}
    for name in sorted(sc.EXPECTED_REGISTRY_20_NAMES):
        bare = origins_root / f"{name}.git"
        _git(origins_root, "clone", "--bare", str(tpl_work), str(bare))
        work = repos_root / name
        _git(repos_root, "clone", str(bare), str(work))
        _git(work, "config", "user.email", "test@example.invalid")
        _git(work, "config", "user.name", "Test")
        if name == "vault":
            (work / "multi-repo-sync.md").write_text("# History\n", encoding="utf-8")
            (work / "default" / ".codex").mkdir(parents=True)
            (work / "default" / ".codex" / "config.toml").write_text("k = 'v1'\n", encoding="utf-8")
            (work / "sub").mkdir()
            (work / "sub" / "multi-repo-sync.md").write_text("# Nested\n", encoding="utf-8")
            _git(work, "add", "multi-repo-sync.md", "default/.codex/config.toml", "sub/multi-repo-sync.md")
            _git(work, "commit", "-m", "seed vault layout")
        registry[name] = work
        commits_map[name] = (_git(work, "rev-parse", "HEAD"), _git(work, "rev-parse", "HEAD^{tree}"))

    log_rows = "\n".join(
        f"{n} clean main {commits_map[n][0][:9]} msg -" for n in sorted(sc.EXPECTED_REGISTRY_20_NAMES)
    )
    rel_log_txt = (
        "## Release 20261227160000 (2026-12-27 16:00:00)\n\n"
        f"```text\nREPOSITORY STATUS BRANCH COMMIT MESSAGE TAGS\n{log_rows}\n```\n"
    )
    rel_log_file = tmp_path / "ext_release_log.md"
    rel_log_file.write_text(rel_log_txt, encoding="utf-8")

    vault_dir = registry["vault"]
    root_log = vault_dir / "multi-repo-sync.md"
    settings_file = vault_dir / "default" / ".codex" / "config.toml"
    nested_tracked = vault_dir / "sub" / "multi-repo-sync.md"
    nested_untracked = vault_dir / "nested" / "multi-repo-sync.md"
    untracked_note = vault_dir / "notes" / "draft.md"

    # 1. Cleanliness boundary: root log alone is allowed in final mode, rejected in strict mode;
    #    modified settings file, tracked/untracked nested namesake, and untracked note all fail closed.
    root_log.write_text("# History\n\n" + rel_log_txt, encoding="utf-8")
    cand_log_ok = sc.verify_candidate_repositories(
        registry,
        recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES),
        release_log_text=rel_log_txt,
        allow_dirty_vault_log_only=True,
    )
    assert cand_log_ok["ok"] is True and cand_log_ok["errors"] == [], cand_log_ok["errors"]
    cand_strict_fail = sc.verify_candidate_repositories(
        registry,
        recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES),
        release_log_text=rel_log_txt,
        allow_dirty_vault_log_only=False,
    )
    assert cand_strict_fail["ok"] is False
    assert any("vault: dirty working tree" in e for e in cand_strict_fail["errors"])

    # 1a. Tracked settings file modified alongside root log -> blocked
    settings_file.write_text("k = 'v2'\n", encoding="utf-8")
    cand_settings_and_log = sc.verify_candidate_repositories(
        registry,
        recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES),
        release_log_text=rel_log_txt,
        allow_dirty_vault_log_only=True,
    )
    assert cand_settings_and_log["ok"] is False
    assert any("vault: dirty working tree" in e for e in cand_settings_and_log["errors"])

    # 1b. Tracked settings file modified alone (root log clean) -> blocked
    root_log.write_text("# History\n", encoding="utf-8")
    cand_settings_only = sc.verify_candidate_repositories(
        registry,
        recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES),
        release_log_text=rel_log_txt,
        allow_dirty_vault_log_only=True,
    )
    assert cand_settings_only["ok"] is False
    assert any("vault: dirty working tree" in e for e in cand_settings_only["errors"])
    settings_file.write_text("k = 'v1'\n", encoding="utf-8")

    # 1c. Tracked nested namesake sub/multi-repo-sync.md -> blocked (alone and alongside root log)
    nested_tracked.write_text("# Nested changed\n", encoding="utf-8")
    cand_nested_tracked = sc.verify_candidate_repositories(
        registry,
        recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES),
        release_log_text=rel_log_txt,
        allow_dirty_vault_log_only=True,
    )
    assert cand_nested_tracked["ok"] is False
    assert any("vault: dirty working tree" in e for e in cand_nested_tracked["errors"])
    nested_tracked.write_text("# Nested\n", encoding="utf-8")

    # 1d. Untracked nested namesake nested/multi-repo-sync.md -> blocked
    nested_untracked.parent.mkdir(parents=True, exist_ok=True)
    nested_untracked.write_text("# Fake nested\n", encoding="utf-8")
    try:
        cand_nested_untracked = sc.verify_candidate_repositories(
            registry,
            recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES),
            release_log_text=rel_log_txt,
            allow_dirty_vault_log_only=True,
        )
        assert cand_nested_untracked["ok"] is False
        assert any("vault: dirty working tree" in e for e in cand_nested_untracked["errors"])
    finally:
        nested_untracked.unlink()
        nested_untracked.parent.rmdir()

    # 1e. Untracked note alongside permitted root log -> blocked
    root_log.write_text("# History\n\n" + rel_log_txt, encoding="utf-8")
    untracked_note.parent.mkdir(parents=True, exist_ok=True)
    untracked_note.write_text("scratch note\n", encoding="utf-8")
    try:
        cand_note_and_log = sc.verify_candidate_repositories(
            registry,
            recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES),
            release_log_text=rel_log_txt,
            allow_dirty_vault_log_only=True,
        )
        assert cand_note_and_log["ok"] is False
        assert any("vault: dirty working tree" in e for e in cand_note_and_log["errors"])
    finally:
        untracked_note.unlink()
        untracked_note.parent.rmdir()

    # 2. Rehearsal attempt cannot satisfy final certification even with bound GREEN verdict
    def _stub_stage(name: str, _log_dir: Path) -> dict[str, Any]:
        is_full = name in sc._FULL_SCOPE_CERTIFYING_STAGES
        return {
            "name": name,
            "ok": True,
            "certifying": is_full,
            "measured_scope": "full" if is_full else "core",
            "parent_exit": 0,
            "child_exit": 0,
            "protected_deltas": 0,
            "elapsed_s": 0.01,
        }

    ext_root = tmp_path / "ext_r4"
    reh_dir = ext_root / "rehearsal_att"
    rc_reh, rec_reh = sc.run_snapshot_check_orchestration(
        repo_root=ROOT_DIR,
        mode="rehearsal",
        output_dir=reh_dir,
        registry=registry,
        stage_runner=_stub_stage,
        expected_python=Path(sys.executable),
        release_log_path=rel_log_file,
        allow_dirty_vault_log_only=True,
        run_bundle_drill=True,
    )
    assert rc_reh == 0 and rec_reh["ok"] is True, rec_reh["blocking_errors"]
    reh_m = reh_dir / "snapshot_manifest.json"
    reh_r = reh_dir / "snapshot_receipt.json"
    reh_v = reh_dir / "independent_verdict.json"
    rec_heads_15 = {n: commits_map[n] for n in sc.EXPECTED_RECOVERY_15_NAMES}
    src_roots = list(registry.values())
    sc.write_independent_verdict_artifact(
        reh_v,
        manifest_path=reh_m,
        receipt_path=reh_r,
        verdict="GREEN",
        auditor_evidence_zid="20261227160100",
        source_roots=src_roots,
    )
    ok_reh_self, errs_reh_self = sc.verify_detached_release_evidence(
        reh_m, reh_r, current_candidate_heads=rec_heads_15, source_roots=src_roots,
        expected_mode="rehearsal", verdict_path=reh_v,
    )
    assert ok_reh_self is True and errs_reh_self == [], errs_reh_self
    ok_reh_as_final, errs_reh_as_final = sc.verify_detached_release_evidence(
        reh_m, reh_r, current_candidate_heads=rec_heads_15, source_roots=src_roots,
        expected_mode="final", verdict_path=reh_v,
    )
    assert ok_reh_as_final is False
    assert any("mode mismatch" in e for e in errs_reh_as_final)
    assert any("provisional" in e for e in errs_reh_as_final)

    # 3. Mixed attempts (manifest A + receipt B, or manifest/receipt A + verdict B) fail closed
    fin_a = ext_root / "final_a"
    fin_b = ext_root / "final_b"
    for att_dir, reason, zid in (
        (fin_a, "first clean final attempt", "20261227160200"),
        (fin_b, "second clean final attempt for mixed-attempt control", "20261227160300"),
    ):
        rc_f, rec_f = sc.run_snapshot_check_orchestration(
            repo_root=ROOT_DIR,
            mode="final",
            output_dir=att_dir,
            registry=registry,
            stage_runner=_stub_stage,
            expected_python=Path(sys.executable),
            release_log_path=rel_log_file,
            retry_reason=reason,
            allow_dirty_vault_log_only=True,
            run_bundle_drill=True,
        )
        assert rc_f == 0 and rec_f["ok"] is True, rec_f["blocking_errors"]
        sc.write_independent_verdict_artifact(
            att_dir / "independent_verdict.json",
            manifest_path=att_dir / "snapshot_manifest.json",
            receipt_path=att_dir / "snapshot_receipt.json",
            verdict="GREEN",
            auditor_evidence_zid=zid,
            source_roots=src_roots,
        )
        ok_f, errs_f = sc.verify_detached_release_evidence(
            att_dir / "snapshot_manifest.json",
            att_dir / "snapshot_receipt.json",
            current_candidate_heads=rec_heads_15,
            source_roots=src_roots,
            expected_mode="final",
            verdict_path=att_dir / "independent_verdict.json",
        )
        assert ok_f is True and errs_f == [], errs_f

    ok_mix_mr, errs_mix_mr = sc.verify_detached_release_evidence(
        fin_a / "snapshot_manifest.json",
        fin_b / "snapshot_receipt.json",
        current_candidate_heads=rec_heads_15,
        source_roots=src_roots,
        expected_mode="final",
        verdict_path=fin_b / "independent_verdict.json",
    )
    assert ok_mix_mr is False
    assert any("manifest_sha256" in e for e in errs_mix_mr)
    assert any("run_id" in e for e in errs_mix_mr)

    ok_mix_v, errs_mix_v = sc.verify_detached_release_evidence(
        fin_a / "snapshot_manifest.json",
        fin_a / "snapshot_receipt.json",
        current_candidate_heads=rec_heads_15,
        source_roots=src_roots,
        expected_mode="final",
        verdict_path=fin_b / "independent_verdict.json",
    )
    assert ok_mix_v is False
    assert any("receipt_sha256" in e for e in errs_mix_v)

    # 4. Pre-tag drift in one repo (kardenwort-desk) invalidates candidate, detached evidence, & tag check
    #    even while permitted root multi-repo-sync.md modification is active in vault.
    desk_dir = registry["kardenwort-desk"]
    (desk_dir / "harmless_note.txt").write_text("late change\n", encoding="utf-8")
    _git(desk_dir, "add", "harmless_note.txt")
    _git(desk_dir, "commit", "-m", "late desk commit before tag")
    shifted_desk_c = _git(desk_dir, "rev-parse", "HEAD")
    shifted_desk_t = _git(desk_dir, "rev-parse", "HEAD^{tree}")

    cand_shifted = sc.verify_candidate_repositories(
        registry,
        recovery_members=list(sc.EXPECTED_RECOVERY_15_NAMES),
        release_log_text=rel_log_txt,
        allow_dirty_vault_log_only=True,
    )
    assert cand_shifted["ok"] is False
    assert any("history-log predecessor drift for kardenwort-desk" in e for e in cand_shifted["errors"])

    shifted_heads_15 = dict(rec_heads_15)
    shifted_heads_15["kardenwort-desk"] = (shifted_desk_c, shifted_desk_t)
    ok_drift, errs_drift = sc.verify_detached_release_evidence(
        fin_a / "snapshot_manifest.json",
        fin_a / "snapshot_receipt.json",
        current_candidate_heads=shifted_heads_15,
        source_roots=src_roots,
        expected_mode="final",
        verdict_path=fin_a / "independent_verdict.json",
    )
    assert ok_drift is False
    assert any("desk_commit_sha" in e for e in errs_drift)
    assert any("stale revision/tree for kardenwort-desk" in e for e in errs_drift)

    # Tagging kardenwort-desk at the shifted commit instead of the approved commit fails closed
    rec_paths_15 = {n: registry[n] for n in sc.EXPECTED_RECOVERY_15_NAMES}
    approved_15 = {n: commits_map[n][0] for n in sc.EXPECTED_RECOVERY_15_NAMES}
    drift_tag = "20261227-r4-drift-tag"
    for n in sorted(sc.EXPECTED_RECOVERY_15_NAMES):
        target_sha = shifted_desk_c if n == "kardenwort-desk" else approved_15[n]
        _git(registry[n], "tag", "-a", drift_tag, target_sha, "-m", "r4 drift probe")
    tag_res = sc.verify_coordinated_snapshot_tag(drift_tag, rec_paths_15, approved_15)
    assert tag_res["ok"] is False and tag_res["members_matched"] == 14 and tag_res["step8_unlocked"] is False
    assert any("kardenwort-desk" in line for line in tag_res["reconciliation_list"])


def _run_save_history_node_script(js_body: str) -> dict[str, Any]:
    wrapper = (
        "'use strict';\n"
        "const assert = require('assert');\n"
        "const fs = require('fs');\n"
        "const vm = require('vm');\n"
        "function deepFreeze(obj) {\n"
        "  if (!obj || typeof obj !== 'object') return obj;\n"
        "  Object.freeze(obj);\n"
        "  for (const k of Object.keys(obj)) deepFreeze(obj[k]);\n"
        "  return obj;\n"
        "}\n"
        "function plain(val) { return JSON.parse(JSON.stringify(val)); }\n"
        "const ctx = { window: {} };\n"
        "vm.runInNewContext(fs.readFileSync('web/js/features/save-history-deletions.js', 'utf8'), ctx);\n"
        "vm.runInNewContext(fs.readFileSync('web/js/features/save-history.js', 'utf8'), ctx);\n"
        "const sh = ctx.window.SaveHistory;\n"
        + js_body
    )
    proc = subprocess.run(
        ["node", "-e", wrapper],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"Node SaveHistory contract failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    return json.loads(proc.stdout)


def test_save_admission_f1_ui_pure_history_empty_and_unicode_whitespace() -> None:
    """F1/F7 pure SaveHistory: Empty and Unicode whitespace (including U+FEFF and U+0085) trim/reject consistently."""
    res = _run_save_history_node_script(
        r"""
const base = { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: 'WordSource' };
for (const bad of ['', '   ', '\ufeff', '\u0085', '\u00a0']) {
  assert.strictEqual(sh.normalizeLemma(bad), '', 'normalizeLemma must empty whitespace ' + JSON.stringify(bad));
  assert.throws(
    () => sh.applySaveAcknowledgement(
      { acknowledgedValues: {}, historyStack: [], historyIndex: 0 },
      [Object.assign({}, base, { value: bad })],
      { lemmaColName: 'WordSource' }
    ),
    /non-empty lemma/i,
    'applySaveAcknowledgement must reject ' + JSON.stringify(bad)
  );
}
assert.strictEqual(sh.normalizeLemma('\ufeffHeim'), 'heim');
assert.strictEqual(sh.normalizeLemma('\u0085Heim'), 'heim');
assert.strictEqual(sh.normalizeLemma('\u00a0Heim\u0085'), 'heim');
process.stdout.write(JSON.stringify({ ok: true }));
"""
    )
    assert res == {"ok": True}


def test_save_admission_f3_f5_pure_history_scoped_rejection_transitions() -> None:
    """F3-F5 pure SaveHistory (D6): Scoped rejection preserves prior Undo, later drafts, valid fields & re-entry."""
    res = _run_save_history_node_script(
        r"""
assert.strictEqual(typeof sh.applySaveRejection, 'function', 'SaveHistory.applySaveRejection must exist (D6)');
const opts = deepFreeze({ lemmaColName: 'WordSource' });

// Seed confirmed bei -> neben
const act0 = deepFreeze({
  type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
  column: 'WordSource', oldValue: 'bei', newValue: 'neben', targetLemma: 'bei',
});
const ack0 = sh.recordIntent({}, act0, true, true);
const confirmed = sh.applySaveAcknowledgement(
  { acknowledgedValues: ack0, historyStack: [act0], historyIndex: 0 },
  [{ row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'bei', column: 'WordSource', value: 'neben' }],
  opts
);
assert.deepStrictEqual(plain(confirmed.pendingDeltas), []);

// Case 1 (F5): Isolated rejection of neben -> der reverts to neben and keeps earlier bei -> neben Undo intact
const actDer = deepFreeze({
  type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
  column: 'WordSource', oldValue: 'neben', newValue: 'der', targetLemma: 'neben',
});
const ackDer = sh.recordIntent(confirmed.acknowledgedValues, actDer, true, true);
const snapDer = deepFreeze([
  { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'neben', column: 'WordSource', value: 'der' },
]);
const rejIsolated = sh.applySaveRejection(
  deepFreeze({ acknowledgedValues: ackDer, historyStack: [confirmed.historyStack[0], actDer], historyIndex: 1 }),
  snapDer,
  deepFreeze({ lemmaColName: 'WordSource', submittedHistoryIndex: 1 })
);
assert.deepStrictEqual(plain(rejIsolated.pendingDeltas), []);
assert.strictEqual(rejIsolated.historyStack.length, 1);
assert.strictEqual(rejIsolated.historyIndex, 0);
const undoBei = sh.recordIntent(rejIsolated.acknowledgedValues, rejIsolated.historyStack[0], false, false);
assert.deepStrictEqual(plain(sh.pendingDeltas(undoBei)).map((d) => [d.target_lemma, d.value]), [['neben', 'bei']]);

// Case 2 (F3 + F5): Newer edit nahe arrives before rejection of der -> nahe survives, Undo goes neben -> bei
const actNahe = deepFreeze({
  type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
  column: 'WordSource', oldValue: 'der', newValue: 'nahe', targetLemma: 'neben',
});
const ackNahe = sh.recordIntent(ackDer, actNahe, true, true);
const rejDelayed = sh.applySaveRejection(
  deepFreeze({
    acknowledgedValues: ackNahe,
    historyStack: [confirmed.historyStack[0], actDer, actNahe],
    historyIndex: 2,
  }),
  snapDer,
  deepFreeze({ lemmaColName: 'WordSource', submittedHistoryIndex: 1 })
);
assert.deepStrictEqual(plain(rejDelayed.pendingDeltas).map((d) => [d.target_lemma, d.value]), [['neben', 'nahe']]);
assert.strictEqual(rejDelayed.historyStack.length, 2);
assert.strictEqual(rejDelayed.historyIndex, 1);
assert.strictEqual(rejDelayed.historyStack[1].oldValue, 'neben');
assert.strictEqual(rejDelayed.historyStack[1].newValue, 'nahe');
const undoToNeben = sh.recordIntent(rejDelayed.acknowledgedValues, rejDelayed.historyStack[1], false, false);
assert.deepStrictEqual(plain(sh.pendingDeltas(undoToNeben)), []);
const undoToBei = sh.recordIntent(undoToNeben, rejDelayed.historyStack[0], false, false);
assert.deepStrictEqual(plain(sh.pendingDeltas(undoToBei)).map((d) => [d.target_lemma, d.value]), [['neben', 'bei']]);

// Case 3 (F4): Mixed batch with valid translation + colliding lemma preserves valid translation on lemma rejection
const actTrans = deepFreeze({
  type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
  column: 'WordDestination', oldValue: 'u', newValue: 'valid translation', targetLemma: 'neben',
});
const ackMixed1 = sh.recordIntent(confirmed.acknowledgedValues, actTrans, true, true);
const ackMixed2 = sh.recordIntent(ackMixed1, actDer, true, true);
const snapMixed = deepFreeze([
  {
    row_id: 0, sentence_idx: 1, token_order: 0,
    target_lemma: 'neben', column: 'WordDestination', value: 'valid translation',
  },
  { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'neben', column: 'WordSource', value: 'der' },
]);
const rejMixed = sh.applySaveRejection(
  deepFreeze({
    acknowledgedValues: ackMixed2,
    historyStack: [confirmed.historyStack[0], actTrans, actDer],
    historyIndex: 2,
  }),
  snapMixed,
  deepFreeze({ lemmaColName: 'WordSource', submittedHistoryIndex: 2, rejectedDeltas: [snapMixed[1]] })
);
assert.deepStrictEqual(
  plain(rejMixed.pendingDeltas).map((d) => [d.column, d.value]),
  [['WordDestination', 'valid translation']]
);
assert.strictEqual(rejMixed.historyStack.length, 2);
assert.strictEqual(rejMixed.historyIndex, 1);

// Case 4 (D6 rule 3): Ambiguous multi-item rejection without identified target retains batch for correction
const rejAmbig = sh.applySaveRejection(
  deepFreeze({
    acknowledgedValues: ackMixed2,
    historyStack: [confirmed.historyStack[0], actTrans, actDer],
    historyIndex: 2,
  }),
  snapMixed,
  deepFreeze({ lemmaColName: 'WordSource', submittedHistoryIndex: 2 })
);
assert.strictEqual(rejAmbig.pendingDeltas.length, 2);

// Case 5 (D6 rule 4): Same-value re-entry (neben -> der -> nahe -> der) does not erase newer intent
const actBackDer = deepFreeze({
  type: 'edit', rowId: 0, sentenceIdx: 1, tokenOrder: 0,
  column: 'WordSource', oldValue: 'nahe', newValue: 'der', targetLemma: 'neben',
});
const ackBackDer = sh.recordIntent(ackNahe, actBackDer, true, true);
const rejReentry = sh.applySaveRejection(
  deepFreeze({
    acknowledgedValues: ackBackDer,
    historyStack: [confirmed.historyStack[0], actDer, actNahe, actBackDer],
    historyIndex: 3,
  }),
  snapDer,
  deepFreeze({ lemmaColName: 'WordSource', submittedHistoryIndex: 1 })
);
assert.deepStrictEqual(plain(rejReentry.pendingDeltas).map((d) => [d.target_lemma, d.value]), [['neben', 'der']]);
assert.strictEqual(rejReentry.historyStack.length, 3);

process.stdout.write(JSON.stringify({ ok: true, cases: 5 }));
"""
    )
    assert res == {"ok": True, "cases": 5}


def test_save_admission_f8_pure_history_duplicate_snapshot_control() -> None:
    """F8 pure SaveHistory control: applySaveAcknowledgement already rejects duplicate assignments in a snapshot."""
    res = _run_save_history_node_script(
        r"""
const d1 = { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: 'WordSource', value: 'Heim' };
const d2 = { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: 'WordSource', value: 'Hof' };
assert.throws(
  () => sh.applySaveAcknowledgement(
    { acknowledgedValues: {}, historyStack: [], historyIndex: 0 },
    [d1, d2],
    { lemmaColName: 'WordSource' }
  ),
  /duplicate/i
);
const t1 = { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: 'WordDestination', value: 'a' };
const t2 = { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: 'WordDestination', value: 'b' };
assert.throws(
  () => sh.applySaveAcknowledgement(
    { acknowledgedValues: {}, historyStack: [], historyIndex: 0 },
    [t1, t2],
    { lemmaColName: 'WordSource' }
  ),
  /duplicate/i
);
process.stdout.write(JSON.stringify({ ok: true }));
"""
    )
    assert res == {"ok": True}


def test_save_admission_f9_pure_history_non_string_lemma_rejected() -> None:
    """F9 pure SaveHistory: applySaveAcknowledgement rejects non-string lemma values (boolean, object, number)."""
    res = _run_save_history_node_script(
        r"""
const base = { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: 'WordSource' };
for (const bad of [false, {}, 123, null]) {
  assert.throws(
    () => sh.applySaveAcknowledgement(
      { acknowledgedValues: {}, historyStack: [], historyIndex: 0 },
      [Object.assign({}, base, { value: bad })],
      { lemmaColName: 'WordSource' }
    ),
    /string|lemma/i,
    'applySaveAcknowledgement must reject non-string lemma ' + JSON.stringify(bad)
  );
}
process.stdout.write(JSON.stringify({ ok: true }));
"""
    )
    assert res == {"ok": True}


def test_save_admission_f21_f22_ui_pure_retext_operation_revision_reconciliation() -> None:
    """F22 pure RetextOperation RED: Late V1 reply reconciles to V2 via retext_seq with SSE active OR dropped."""
    js_script = r"""
'use strict';
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const ctx = { window: {} };
vm.runInNewContext(fs.readFileSync('web/js/features/retext.js', 'utf8'), ctx);
const RetextOperation = ctx.window.RetextOperation;
assert.strictEqual(typeof RetextOperation.create, 'function');

async function runCase(deliverForeignSse, supersedeFirstRead) {
  const sessionZid = '20261228164132';
  let sendCalls = 0;
  let readCalls = 0;
  let resolveSend = null;
  const applied = [];

  const op = RetextOperation.create({
    client: 'win1',
    capture: () => ({ session: sessionZid, manifest: [1, 2] }),
    current: (origin) => origin.session === sessionZid,
    project: () => {},
    save: () => Promise.resolve(),
    send: () => {
      sendCalls += 1;
      return new Promise((resolve) => { resolveSend = resolve; });
    },
    apply: (result) => {
      applied.push({ text: result.text, sentences: Object.assign({}, result.sentences) });
    },
    read: () => {
      readCalls += 1;
      if (supersedeFirstRead && readCalls === 1) {
        const err = new Error('Status read superseded by a save or session change');
        err.name = 'StaleStatusRead';
        return Promise.reject(err);
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        data: {
          status: 'success',
          session_zid: sessionZid,
          retext_seq: 2,
          translatedText: 'V2 s1\nV2 s2',
          sentences: [
            { sentence_index: 1, sentence_destination: 'V2 s1', text_provenance: 'live:google' },
            { sentence_index: 2, sentence_destination: 'V2 s2', text_provenance: 'live:google' },
          ],
        },
      });
    },
    recovery: (response, origin) => {
      const data = response.data;
      const map = Object.create(null);
      data.sentences.forEach((s) => { map[s.sentence_index] = s.sentence_destination; });
      return {
        payload: data,
        sentences: RetextOperation.mapping(map, origin.manifest),
        text: RetextOperation.text(data),
      };
    },
    error: (err) => (err && err.message ? err.message : String(err)),
    notify: () => {},
    observe: () => {},
    dismiss: () => {},
  });

  const submitPromise = op.submit();
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(sendCalls, 1, 'Expected initial send');

  if (deliverForeignSse) {
    op.ignoreStream({
      type: 'update',
      stage: 'translated_text',
      status: 'success',
      session_zid: sessionZid,
      retext_request_id: 'win2:1',
      retext_seq: 2,
      translatedText: 'V2 s1\nV2 s2',
      sentences: { '1': 'V2 s1', '2': 'V2 s2' },
    });
  }

  resolveSend({
    ok: true,
    status: 200,
    data: {
      status: 'success',
      session_zid: sessionZid,
      retext_request_id: 'win1:1',
      retext_seq: 1,
      translatedText: 'V1 s1\nV1 s2',
      sentences: { '1': 'V1 s1', '2': 'V1 s2' },
    },
  });

  await submitPromise;
  assert.strictEqual(sendCalls, 1, 'Reconciliation must never dispatch a second translation');
  const minReads = supersedeFirstRead ? 2 : 1;
  assert.ok(readCalls >= minReads, 'Expected authoritative read reconciliation (reads=' + readCalls + ')');
  assert.ok(
    applied.every((entry) => entry.sentences[1] !== 'V1 s1' && entry.sentences[2] !== 'V1 s2'),
    'Late reply must never apply stale V1: ' + JSON.stringify(applied)
  );
  assert.ok(applied.length >= 1, 'Expected reconciled V2 state to be applied');
  const last = applied[applied.length - 1];
  assert.strictEqual(last.sentences[1], 'V2 s1');
  assert.strictEqual(last.sentences[2], 'V2 s2');
}

(async () => {
  await runCase(true, false);
  await runCase(false, false);
  await runCase(true, true);
  process.stdout.write(JSON.stringify({ ok: true, cases: 3 }));
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
    proc = subprocess.run(
        ["node", "-e", js_script],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"Node RetextOperation contract failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert json.loads(proc.stdout) == {"ok": True, "cases": 3}


def test_save_admission_f23_f26_http_tag_fingerprint_and_coordinate_admission(tmp_path: Path) -> None:
    """F23 HTTP RED: /api/v1/tag rejects null/blank/non-string fingerprints, alias conflicts & coordinate mismatches."""
    with _controller_world(tmp_path) as (server_url, server, adapter, _):
        hdrs = {"X-API-Token": server.api_key}
        zid = "20261228164172"
        adapter.save_session(
            session_zid=zid,
            slug="tag-f23",
            source_language="de",
            target_language="ru",
            text_mode="multi",
            source_raw_text="Beim Haus.\nDer Baum.",
            sentences=[
                {
                    "session_zid": zid, "sentence_index": 1,
                    "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
                },
                {
                    "session_zid": zid, "sentence_index": 2,
                    "sentence_source": "Der Baum.", "sentence_destination": "Derevo.",
                },
            ],
            words=[
                {
                    "session_zid": zid, "sentence_index": 1, "token_order": 0,
                    "quotation": "Beim", "inflected_form": "Beim", "lemma": "bei",
                    "pos": "ADP", "word_destination": "pri", "selected": 0,
                },
                {
                    "session_zid": zid, "sentence_index": 1, "token_order": 0,
                    "quotation": "Beim", "inflected_form": "Beim", "lemma": "der",
                    "pos": "DET", "word_destination": "art", "selected": 0,
                },
                {
                    "session_zid": zid, "sentence_index": 2, "token_order": 0,
                    "quotation": "Baum", "inflected_form": "Baum", "lemma": "Baum",
                    "pos": "NOUN", "word_destination": "derevo", "selected": 0,
                },
            ],
        )

        def _words_state() -> list[tuple[int, str, int]]:
            return [
                (w["id"], w["lemma"], int(w["selected"]))
                for w in sorted(adapter.db.get_words_by_session(zid), key=lambda x: x["id"])
            ]

        def _cur_fp() -> str:
            return desk.canonical_sqlite_fingerprint(adapter.restore_session(zid))

        fp0 = _cur_fp()
        base_body = {
            "session_zid": zid,
            "language": "de",
            "row_id": 0,
            "sentence_idx": 1,
            "token_order": 0,
            "status": True,
            "occurrence_targets": [{"sentence_idx": 1, "token_order": 0, "target_lemma": "bei"}],
        }

        # 1. Auth precedence: missing/wrong token returns 403 even on malformed null fingerprint
        st_unauth, _, pay_unauth = _http_json(
            f"{server_url}/api/v1/tag",
            method="POST",
            headers={"X-API-Token": "wrong-token"},
            body={**base_body, "fingerprint": None},
        )
        assert st_unauth == 403 and pay_unauth["error_code"] == "UNAUTHORIZED", (st_unauth, pay_unauth)

        # 2. Valid current fingerprint positive control tags ONLY word 1 ('bei')
        st_ok, _, pay_ok = _http_json(
            f"{server_url}/api/v1/tag",
            method="POST",
            headers=hdrs,
            body={**base_body, "fingerprint": fp0},
        )
        assert st_ok == 200, (st_ok, pay_ok)
        fp1 = pay_ok["data"]["fingerprint"]
        assert isinstance(fp1, str) and fp1 and fp1 != fp0
        assert [s for _, _, s in _words_state()] == [1, 0, 0]

        # Untag back to 0 using valid fp1
        st_clr, _, pay_clr = _http_json(
            f"{server_url}/api/v1/tag",
            method="POST",
            headers=hdrs,
            body={**base_body, "status": False, "fingerprint": fp1},
        )
        assert st_clr == 200, (st_clr, pay_clr)
        fp_before_rename = pay_clr["data"]["fingerprint"]

        # 3. Reuse spelling 'bei' on sibling word 2 (bei -> neben, der -> bei)
        for old_l, new_l, rid in (("bei", "neben", 0), ("der", "bei", 1)):
            st_rn, _, pay_rn = _http_json(
                f"{server_url}/session/save",
                method="POST",
                headers=hdrs,
                body={
                    "session_zid": zid,
                    "language": "de",
                    "deltas": [{
                        "row_id": rid, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": old_l, "column": "WordSource", "value": new_l,
                    }],
                },
            )
            assert st_rn == 200, (st_rn, pay_rn)
        fp_after_rename = _cur_fp()
        assert fp_after_rename != fp_before_rename
        before_bad_tags = _words_state()
        assert [s for _, _, s in before_bad_tags] == [0, 0, 0]

        # Stale fingerprint returns 409 ROW_STALE with zero mutations
        st_stale, _, pay_stale = _http_json(
            f"{server_url}/api/v1/tag",
            method="POST",
            headers=hdrs,
            body={**base_body, "fingerprint": fp_before_rename},
        )
        assert st_stale == 409 and pay_stale["error_code"] == "ROW_STALE", (st_stale, pay_stale)
        assert _words_state() == before_bad_tags

        # 4. Omitted, null, blank, and non-string fingerprint MUST reject with 400 before save_session
        save_calls: list[Any] = []
        orig_save = server.arbiter.save_session

        def _spy_save(*args, **kwargs):
            save_calls.append((args, kwargs))
            return orig_save(*args, **kwargs)

        server.arbiter.save_session = _spy_save
        try:
            invalid_fp_payloads = [
                dict(base_body),
                {**base_body, "fingerprint": None},
                {**base_body, "fingerprint": ""},
                {**base_body, "fingerprint": "   "},
                {**base_body, "fingerprint": 12345},
                {**base_body, "fingerprint": True},
                {**base_body, "fingerprint": {"fp": fp_after_rename}},
                # Legacy expected_fingerprint alias invalid values
                {**base_body, "expected_fingerprint": None},
                {**base_body, "expected_fingerprint": "   "},
                {**base_body, "expected_fingerprint": 99},
                # Conflicting fingerprint + expected_fingerprint pair
                {**base_body, "fingerprint": fp_after_rename, "expected_fingerprint": fp_before_rename},
                # Contradictory top-level sentence_idx vs occurrence_targets[*].sentence_idx
                {**base_body, "sentence_idx": 2, "fingerprint": fp_after_rename},
            ]
            for idx, bad_payload in enumerate(invalid_fp_payloads):
                st_bad, _, pay_bad = _http_json(
                    f"{server_url}/api/v1/tag",
                    method="POST",
                    headers=hdrs,
                    body=bad_payload,
                )
                assert st_bad == 400 and pay_bad.get("error_code") in ("MISSING_FIELD", "INVALID_PAYLOAD"), (
                    f"F23 case {idx} expected 400 before save_session, got {(st_bad, pay_bad)} for {bad_payload}"
                )
                assert _words_state() == before_bad_tags, f"F23 case {idx} mutated storage!"
            assert save_calls == [], f"F23: save_session invoked on malformed Tag payloads: {len(save_calls)}"
        finally:
            server.arbiter.save_session = orig_save

        # 5. Legacy expected_fingerprint alias when fingerprint is omitted succeeds with valid current fp
        st_alias, _, pay_alias = _http_json(
            f"{server_url}/api/v1/tag",
            method="POST",
            headers=hdrs,
            body={**base_body, "expected_fingerprint": fp_after_rename},
        )
        assert st_alias == 200, (st_alias, pay_alias)
        assert [s for _, _, s in _words_state()] == [0, 1, 0]


def test_save_admission_4_2_pure_d5_deletion_bucket_index_parity() -> None:
    """D5 pure SaveHistoryDeletions: per-call coordinate index matches valid & malformed bindings identically."""
    res = _run_save_history_node_script(
        r"""
const shd = ctx.window.SaveHistoryDeletions;
const helpers = {
  normalizeLemma: sh.normalizeLemma,
  deltaIdentity: sh.deltaIdentity,
  occIdentity: sh.occIdentity,
};
const zid = '20261228054456';

function runCase(snapshot, deletedRows, renames) {
  const nextAck = Object.create(null);
  for (const d of snapshot) {
    const occ = sh.occIdentity(d.sentence_idx, d.token_order, d.target_lemma, d.row_id);
    const target = renames[occ] ? Object.assign({}, d, { target_lemma: renames[occ].toDisplay }) : d;
    nextAck[sh.deltaIdentity(target)] = { delta: Object.assign({}, target) };
  }
  shd.bindDeletionResults(snapshot, renames, nextAck, { deletedRows, sessionZid: zid }, helpers);
  return nextAck;
}

// 1. Reversed shared-coordinate collision bucket (5 siblings on (1, 0)) + distinct coords bind 1-to-1
const snap1 = [];
const ret1 = [];
for (let i = 0; i < 12; i++) {
  const s = i < 5 ? 1 : (i - 3);
  const t = 0;
  const lemma = 'sib_' + i;
  snap1.push({ row_id: i, sentence_idx: s, token_order: t, target_lemma: lemma, column: '_delete', value: true });
  ret1.push({
    row_id: i, sentence_idx: s, token_order: t, target_lemma: lemma, column: '_delete', value: true,
    restore: [{ session_zid: zid, sentence_index: s, token_order: t, lemma }],
  });
}
ret1.reverse();
const ack1 = runCase(snap1, ret1, Object.create(null));
for (let i = 0; i < 12; i++) {
  const k = sh.deltaIdentity(snap1[i]);
  assert.strictEqual(ack1[k].delta.restore[0].lemma, 'sib_' + i);
}

// 2. Legacy echo restriction: renamed single-record echo accepted; 2-record legacy echo rejected
const dRen = { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: '_delete', value: true };
const renMap = Object.create(null);
renMap[sh.occIdentity(1, 0, 'Haus', 0)] = { toDisplay: 'Heim', toNorm: sh.normalizeLemma('Heim') };
const echoOk = runCase(
  [dRen],
  [{
    row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: '_delete', value: true,
    restore: [{ session_zid: zid, sentence_index: 1, token_order: 0, lemma: 'Heim' }],
  }],
  renMap
);
assert.strictEqual(
  echoOk[sh.deltaIdentity(Object.assign({}, dRen, { target_lemma: 'Heim' }))].delta.restore[0].lemma,
  'Heim'
);
assert.throws(
  () => runCase(
    [dRen],
    [{
      row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: '_delete', value: true,
      restore: [
        { session_zid: zid, sentence_index: 1, token_order: 0, lemma: 'Heim' },
        { session_zid: zid, sentence_index: 1, token_order: 0, lemma: 'Heim' },
      ],
    }],
    renMap
  ),
  /mismatch/i
);

// 3. Duplicate, ambiguous (omitted row_id), mismatch, foreign session_zid, and malformed object coords rejected
const dupSnap = [
  { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: '_delete', value: true },
  { row_id: 1, sentence_idx: 2, token_order: 0, target_lemma: 'Baum', column: '_delete', value: true },
];
const dupRec = {
  row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: '_delete', value: true,
  restore: [{ session_zid: zid, sentence_index: 1, token_order: 0, lemma: 'Haus' }],
};
assert.throws(
  () => runCase(dupSnap, [dupRec, Object.assign({}, dupRec)], Object.create(null)),
  /Ambiguous or duplicate/
);
const ambSnap = [
  { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: '_delete', value: true },
  { row_id: 1, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: '_delete', value: true },
];
const ambRec = {
  row_id: null, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: '_delete', value: true,
  restore: [{ session_zid: zid, sentence_index: 1, token_order: 0, lemma: 'Haus' }],
};
assert.throws(
  () => runCase(ambSnap, [ambRec, Object.assign({}, ambRec)], Object.create(null)),
  /Ambiguous or duplicate/
);
assert.throws(
  () => runCase(
    [dupSnap[0]],
    [{
      row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Haus', column: '_delete', value: true,
      restore: [{ session_zid: '99999999999999', sentence_index: 1, token_order: 0, lemma: 'Haus' }],
    }],
    Object.create(null)
  ),
  /mismatch/i
);
assert.throws(
  () => runCase(
    [dupSnap[0]],
    [{
      row_id: 0, sentence_idx: { bad: 1 }, token_order: 0, target_lemma: 'Haus',
      column: '_delete', value: true, restore: [],
    }],
    Object.create(null)
  ),
  /mismatch/i
);
// 4. Undo restore (value: false) and prototype-safe key isolation
const undoSnap = [
  { row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'constructor', column: '_delete', value: false },
];
const undoAck = runCase(
  undoSnap,
  [{
    row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'constructor',
    column: '_delete', value: false, restore: [],
  }],
  Object.create(null)
);
assert.strictEqual(undoAck[sh.deltaIdentity(undoSnap[0])].delta.restore, undefined);
process.stdout.write(JSON.stringify({ ok: true }));
"""
    )
    assert res == {"ok": True}
