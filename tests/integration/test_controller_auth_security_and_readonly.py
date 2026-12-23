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
from pathlib import Path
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
from kardenwort_isolation import OFFLINE_MOCK_PORT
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


def test_quality_gate_subprocess_holdout_partial_skip_deselection_and_compact_failure(tmp_path: Path):
    """Step 7.14 Task 5.5: Real subprocess negative controls for holdout skips, deselection, failures, and compact."""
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
    # 1. Partial skip in real holdout subprocess fails by default and passes as non-certifying only with --allow-skip.
    proc_fail = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg.main(['--tier', 'holdout', '--compact']))\n",
        extra_env={"KARDENWORT_HOLDOUT_ROOT": str(holdout_dir)},
    )
    assert proc_fail.returncode == 1, proc_fail.stdout + proc_fail.stderr
    assert "[FAIL] holdout" in proc_fail.stdout and "skipped tests" in proc_fail.stdout

    proc_opt = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg.main(['--tier', 'holdout', '--compact', '--allow-skip']))\n",
        extra_env={"KARDENWORT_HOLDOUT_ROOT": str(holdout_dir)},
    )
    assert proc_opt.returncode == 0, proc_opt.stdout + proc_opt.stderr
    assert "[SKIP] holdout" in proc_opt.stdout and "non-certifying" in proc_opt.stdout

    # 2. Failing holdout test MUST STILL FAIL even with --allow-skip, emitting compact failure line.
    (holdout_dir / "test_synthetic_holdout.py").write_text(
        "import pytest\n"
        "def test_boom():\n"
        "    assert 1 == 2, 'synthetic compact boom'\n"
        "def test_skipped():\n"
        "    pytest.skip('forced skip')\n",
        encoding="utf-8",
    )
    proc_boom = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg.main(['--tier', 'holdout', '--compact', '--allow-skip']))\n",
        extra_env={"KARDENWORT_HOLDOUT_ROOT": str(holdout_dir)},
    )
    assert proc_boom.returncode == 1, proc_boom.stdout + proc_boom.stderr
    assert "[FAIL] holdout" in proc_boom.stdout
    assert "FAILED " in proc_boom.stdout

    # 3. Empty holdout dir (0 tests executed) fails even with --allow-skip.
    empty_holdout = tmp_path / "empty-holdout"
    empty_holdout.mkdir()
    proc_empty = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg.main(['--tier', 'holdout', '--compact', '--allow-skip']))\n",
        extra_env={"KARDENWORT_HOLDOUT_ROOT": str(empty_holdout)},
    )
    assert proc_empty.returncode == 1, proc_empty.stdout + proc_empty.stderr
    assert "[FAIL] holdout" in proc_empty.stdout


def test_phase1_quality_gate_subprocess_negative_controls(tmp_path: Path):
    """Step 7.15 Task 1.5: Real holdout subprocess rejects xfail, xpass, env narrowing, teardown & collect errors."""
    import sys
    from scripts import run_quality_gate as rqg

    cases = [
        (
            "xfail",
            "import pytest\n"
            "def test_ok():\n    assert True\n"
            "@pytest.mark.xfail(reason='hide fail')\n"
            "def test_xf():\n    assert False\n",
            {},
        ),
        (
            "xpass",
            "import pytest\n"
            "def test_ok():\n    assert True\n"
            "@pytest.mark.xfail(strict=False, reason='unexpected pass')\n"
            "def test_xp():\n    assert True\n",
            {},
        ),
        (
            "env_narrow",
            "def test_ok():\n    assert True\n"
            "def test_other():\n    assert True\n",
            {"PYTEST_ADDOPTS": "-k test_ok"},
        ),
        (
            "teardown_err",
            "import pytest\n"
            "@pytest.fixture\n"
            "def bad_td():\n    yield\n    raise RuntimeError('boom teardown')\n"
            "def test_td(bad_td):\n    assert True\n",
            {},
        ),
        (
            "collect_err",
            "def test_broken(:\n    pass\n",
            {},
        ),
    ]
    for label, source, extra_env in cases:
        case_dir = tmp_path / f"holdout-{label}"
        case_dir.mkdir()
        (case_dir / "test_case.py").write_text(source, encoding="utf-8")
        env = {"KARDENWORT_HOLDOUT_ROOT": str(case_dir), **extra_env}
        proc = _run_child_python(
            "from scripts import run_quality_gate as rqg\n"
            "raise SystemExit(rqg.main(['--tier', 'holdout', '--compact', '--allow-skip']))\n",
            extra_env=env,
        )
        assert proc.returncode == 1, f"{label} should fail: {proc.stdout}\n{proc.stderr}"
        assert "[PASS] holdout" not in proc.stdout, f"{label} emitted certifying PASS: {proc.stdout}"

    # Clean passing holdout certifies without modifying external files or leaving temp report dirs
    clean_dir = tmp_path / "holdout-clean"
    clean_dir.mkdir()
    test_file = clean_dir / "test_clean.py"
    test_src = "def test_a():\n    assert 1 == 1\ndef test_b():\n    assert 2 == 2\n"
    test_file.write_text(test_src, encoding="utf-8")
    owned_tmp = tmp_path / "owned-gate-tmp"
    owned_tmp.mkdir()
    proc_ok = _run_child_python(
        "from scripts import run_quality_gate as rqg\n"
        "raise SystemExit(rqg.main(['--tier', 'holdout', '--compact']))\n",
        extra_env={
            "KARDENWORT_HOLDOUT_ROOT": str(clean_dir),
            "TEMP": str(owned_tmp),
            "TMP": str(owned_tmp),
        },
    )
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    assert "[PASS] holdout" in proc_ok.stdout
    assert test_file.read_text(encoding="utf-8") == test_src
    assert list(owned_tmp.glob("kw-gate-*")) == []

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

        # Task 2.3: Legacy pre-overview_selections read-only DB succeeds across adapter, download, and synthesis
        with db.get_connection() as conn:
            conn.execute("DROP TABLE IF EXISTS overview_selections;")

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
