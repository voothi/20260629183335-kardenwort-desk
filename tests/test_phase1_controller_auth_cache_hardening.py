"""Phase 1 hardening tests for OpenSpec change 20261208095807.

Covers:
  (a) Fail-closed authentication (403 TOKEN_NOT_CONFIGURED) when api_key is
      absent/empty/whitespace across SSE subscriptions, admin/session GETs,
      and Origin: null requests, plus positive controls for bare health/config/queue.
  (b) GoldenDict cross-site no-referrer iframe CSRF rejection, trusted-origin
      positive controls, and empty-api_key consistency.
  (c) HTTP 500 redaction of Bearer tokens, api_key=, X-API-Token, configured
      server.api_key, and local Windows/POSIX paths (in responses and logs);
      exhaustive ERROR_STATUS_MATRIX parity with ErrorCode and error_catalog.json;
      and _state_request 409 conflict envelope contract.
  (d) SessionArbiter revision-guarded cache reconciliation and lock-scoped TSV
      reload/merge for propagate_enrichment_to_siblings,
      propagate_translations_to_siblings, retry_session_rows, and reword_session;
      multi-sentence TokenOrder provenance isolation; concurrent row deletion
      during reword_session; SidecarService lock synchronization; read_only=True
      KardenwortDB on GET routes; dead-import cleanup; and _heartbeat_lemma_worker
      DEBUG logging.
"""
import ast
import configparser
import json
import logging
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import kardenwort_controller as controller
import kardenwort_desk as desk
import kardenwort_db as kdb
from kardenwort_events import EventDispatcher
from kardenwort_state_runtime import preference_store
from tests.test_controller_integration import running_controller  # noqa: F401


REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION_ZID = "20261208100001"
SIBLING_ZID = "20261208100002"

HEADERS = [
    "TokenOrder",
    "Quotation",
    "WordSource",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "WordDestination",
    "WordSourceIPA",
    "WordSourceMorphologyAI",
    "DeskSelected",
]


def _seed_sqlite_session(adapter, zid, rows, *, source_text="Das Haus ist alt.", sentences=None):
    if sentences is None:
        sentences = [{
            "session_zid": zid,
            "sentence_index": 1,
            "sentence_source": source_text,
            "sentence_destination": "The house is old.",
            "sentence_destination2": "The house is old.",
            "text_provenance": "live:test",
        }]
    adapter.save_session(
        session_zid=zid,
        slug=f"sess-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=source_text,
        headers=list(HEADERS),
        data_rows=[list(r) for r in rows],
        sentences=sentences,
    )


def _seed_arbiter_cache(arbiter, zid, rows, *, headers=None, language="de", tsv_path=None, row_provenances=None):
    hdrs = list(headers or HEADERS)
    mapping = desk.load_anki_mapping(arbiter.resolved_paths["anki_mapping_file"])
    roles = desk.get_role_fields(mapping, hdrs)
    with arbiter._lock:
        arbiter.sessions[zid] = {
            "session_zid": zid,
            "language": language,
            "target_lang": "ru",
            "text": "Das Haus ist alt.",
            "text_mode": "single",
            "tsv_path": str(tsv_path) if tsv_path else None,
            "headers": hdrs,
            "data_rows": [list(r) for r in rows],
            "role_fields": dict(roles),
            "row_provenances": dict(row_provenances or {}),
            "fingerprint": "seed-fp",
            "lock": threading.Lock(),
        }
        arbiter._bump_session_revision_locked(zid)


def _set_unconfigured_key(server, mode):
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


def _http_raw(url, *, method="GET", headers=None, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=8)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        raw = resp.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status, hdrs, raw


def _http_json(url, *, method="GET", headers=None, body=None):
    status, hdrs, raw = _http_raw(url, method=method, headers=headers, body=body)
    return status, hdrs, json.loads(raw)


def _make_tsv_arbiter(tmp_path):
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    mapping_path = REPO_ROOT / "anki-mapping.ini"
    cfg = configparser.ConfigParser(interpolation=None)
    cfg["settings"] = {
        "default_language": "de",
        "default_target_language": "ru",
        "storage_backend": "tsv",
        "results_dir": str(results_dir),
    }
    cfg["pipeline"] = {
        "lemma_reprocess_provider": "google",
        "text_reprocess_provider": "google",
    }
    cfg["translation"] = {"lemma_batch_size": "15"}
    cfg["server"] = {"api_key": "tsv-test-secret"}
    resolved_paths = {
        "base_dir": str(tmp_path),
        "results_dir": str(results_dir),
        "anki_mapping_file": str(mapping_path),
        "kardenwort_workspace": str(tmp_path),
    }
    arbiter = controller.SessionArbiter(cfg, resolved_paths)
    return arbiter, results_dir


# ---------------------------------------------------------------------------
# (a) Fail-closed authentication when api_key is unconfigured & Origin: null
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key_mode", ["empty", "whitespace", "absent"])
def test_unconfigured_api_key_rejects_subscriptions_admin_and_opaque_origin(
    running_controller, key_mode
):
    server_url, server, adapter = running_controller
    _seed_sqlite_session(
        adapter,
        SESSION_ZID,
        [["1", "Haus", "Haus", "1", "Das Haus ist alt.", "house", "house", "", "", "0"]],
    )
    pid = adapter.db.create_project(title="SecretProject", slug="secret-proj")
    adapter.db.link_session_to_project(pid, SESSION_ZID)

    # Register an active SSE stream and active progressive session to verify zero leak
    dispatcher = EventDispatcher.get_instance()
    stream_id = "stream-unconfig-test"
    q = dispatcher.register_stream(stream_id, [SESSION_ZID])
    with server.arbiter.enrichment_queue._lock:
        server.arbiter.enrichment_queue._active_progressive_sessions[SESSION_ZID] = True
    try:
        _set_unconfigured_key(server, key_mode)

        # POST /api/v1/events/subscriptions -> 403 TOKEN_NOT_CONFIGURED
        st, _, payload = _http_json(
            f"{server_url}/api/v1/events/subscriptions",
            method="POST",
            body={"stream_id": stream_id, "sessions": [SESSION_ZID, SIBLING_ZID]},
        )
        assert st == 403, (key_mode, st, payload)
        assert payload.get("error_code") == "TOKEN_NOT_CONFIGURED"

        # GET /api/v1/admin/backup/dump.sql -> 403 TOKEN_NOT_CONFIGURED, no SQL leak
        st, _, raw = _http_raw(f"{server_url}/api/v1/admin/backup/dump.sql")
        assert st == 403, (key_mode, st, raw[:200])
        assert json.loads(raw).get("error_code") == "TOKEN_NOT_CONFIGURED"
        assert "CREATE TABLE" not in raw

        # TSV export aliases -> 403 TOKEN_NOT_CONFIGURED, no row leak
        for tsv_route in (
            f"/api/v1/sessions/{SESSION_ZID}/tsv",
            f"/api/v1/admin/sessions/{SESSION_ZID}/tsv",
            f"/sessions/{SESSION_ZID}/tsv",
        ):
            st, _, raw = _http_raw(f"{server_url}{tsv_route}")
            assert st == 403, (tsv_route, key_mode, st, raw[:200])
            assert json.loads(raw).get("error_code") == "TOKEN_NOT_CONFIGURED"
            assert "Das Haus ist alt." not in raw

        # Sensitive GET endpoints -> 403 TOKEN_NOT_CONFIGURED, no data leak
        sensitive_gets = (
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
            st, _, raw = _http_raw(f"{server_url}{route}")
            assert st == 403, (route, key_mode, st, raw[:200])
            assert json.loads(raw).get("error_code") == "TOKEN_NOT_CONFIGURED", (route, raw)
            assert "SecretProject" not in raw
            assert "Das Haus ist alt." not in raw

        # GET /api/v1/health with Origin: null -> 403 TOKEN_NOT_CONFIGURED
        st, _, payload = _http_json(
            f"{server_url}/api/v1/health",
            headers={"Origin": "null"},
        )
        assert st == 403, (key_mode, st, payload)
        assert payload.get("error_code") == "TOKEN_NOT_CONFIGURED"

        # Positive controls: bare /api/v1/health, /api/v1/config, /api/v1/queue/status
        st_h, _, pay_h = _http_json(f"{server_url}/api/v1/health")
        assert st_h == 200 and pay_h["data"]["ok"] is True

        st_c, _, pay_c = _http_json(f"{server_url}/api/v1/config")
        assert st_c == 200 and pay_c["status"] == "success"

        st_q, _, pay_q = _http_json(f"{server_url}/api/v1/queue/status")
        assert st_q == 200
        assert "active_progressive_sessions" not in pay_q["data"]
    finally:
        dispatcher.unregister_stream(stream_id, q)
        with server.arbiter.enrichment_queue._lock:
            server.arbiter.enrichment_queue._active_progressive_sessions.pop(SESSION_ZID, None)


# ---------------------------------------------------------------------------
# (b) GoldenDict cross-site no-referrer iframe CSRF & empty-key consistency
# ---------------------------------------------------------------------------

def test_goldendict_cross_site_no_referrer_iframe_rejected_and_positive_controls(
    running_controller, monkeypatch
):
    server_url, server, adapter = running_controller
    _seed_sqlite_session(
        adapter,
        SESSION_ZID,
        [["1", "Haus", "Haus", "1", "Das Haus ist alt.", "house", "house", "", "", "0"]],
    )
    lookup_calls = []
    orig_core_lookup = controller.core_lookup

    def spy_lookup(*args, **kwargs):
        lookup_calls.append((args, kwargs))
        return orig_core_lookup(*args, **kwargs)

    monkeypatch.setattr(controller, "core_lookup", spy_lookup)
    with adapter.db.get_connection(read_only=True) as conn:
        before_sessions = {r[0] for r in conn.execute("SELECT zid FROM sessions").fetchall()}

    qt_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) QtWebEngine/6.7.0 Chrome/118.0.0.0 Safari/537.36"
    )
    gd_ng_ua = f"{qt_ua} GoldenDict/WebEngine"
    lookup_path = "/lookup?text=Haus&language=de&view=goldendict"

    # 1. Cross-site no-referrer iframe attacks MUST be rejected (403) with zero side effects
    for bad_headers in (
        {
            "User-Agent": qt_ua,
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
        },
        {
            "User-Agent": gd_ng_ua,
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
        },
        {
            "User-Agent": qt_ua,
            "Origin": server_url,
            "Referer": f"{server_url}{lookup_path}",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
        },
    ):
        st, hdrs, body = _http_raw(f"{server_url}{lookup_path}", headers=bad_headers)
        assert st == 403, (bad_headers, st, body[:200])
        assert hdrs.get("content-security-policy") == "frame-ancestors 'none'"
        assert server.api_key not in body

    assert lookup_calls == []
    with adapter.db.get_connection(read_only=True) as conn:
        after_sessions = {r[0] for r in conn.execute("SELECT zid FROM sessions").fetchall()}
    assert after_sessions == before_sessions

    # 2. Positive controls remain admitted when configured api_key is set
    expected_csp = f"frame-ancestors {controller.ControllerRequestHandler._GOLDENDICT_FRAME_ANCESTORS}"
    for good_headers in (
        {
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
            "Referer": "gdlookup://localhost/",
        },
        {
            "User-Agent": gd_ng_ua,
            "Origin": server_url,
            "Referer": f"{server_url}{lookup_path}",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
        },
        {
            "User-Agent": qt_ua,
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Site": "none",
        },
    ):
        st, hdrs, body = _http_raw(
            f"{server_url}/lookup?text=Das+Haus+ist+alt.&language=de&view=goldendict",
            headers=good_headers,
        )
        assert st == 200, (good_headers, st, body[:200])
        assert hdrs.get("content-security-policy") == expected_csp

    # 3. Empty api_key consistency: GoldenDict iframe request returns 403 TOKEN_NOT_CONFIGURED
    lookup_calls.clear()
    _set_unconfigured_key(server, "empty")
    st_empty, hdrs_empty, raw_empty = _http_raw(
        f"{server_url}{lookup_path}",
        headers={
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
            "Referer": "gdlookup://localhost/",
        },
    )
    assert st_empty == 403, (st_empty, raw_empty[:200])
    assert json.loads(raw_empty).get("error_code") == "TOKEN_NOT_CONFIGURED"
    assert hdrs_empty.get("content-security-policy") == "frame-ancestors 'none'"
    assert lookup_calls == []

    # Same empty-key consistency for session_zid lookup with allow_goldendict_iframe=False
    # vs allow_goldendict_iframe=True; when key is empty and request is not browser document nav
    # on a GoldenDict iframe route, it fails closed with 403.
    st_sess, _, raw_sess = _http_raw(
        f"{server_url}/lookup?session_zid={SESSION_ZID}&language=de&view=goldendict",
        headers={
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
            "Referer": "gdlookup://localhost/",
        },
    )
    assert st_sess == 403


# ---------------------------------------------------------------------------
# (c) HTTP 500 redaction, exhaustive ERROR_STATUS_MATRIX, _state_request 409
# ---------------------------------------------------------------------------

def test_http_500_redacts_secrets_tokens_and_local_paths(running_controller, monkeypatch, caplog):
    server_url, server, _ = running_controller
    configured_key = server.api_key
    secret_msg = (
        f"Unhandled failure Bearer top-bearer-secret-999 "
        f"api_key=param-secret-888 X-API-Token: hdr-secret-777 "
        f"raw_key={configured_key} "
        r"win=C:\Users\Alice Smith\AppData\Local\kardenwort.db "
        "posix=/home/alice/private dir/secret.ini"
    )

    def boom():
        raise RuntimeError(secret_msg)

    monkeypatch.setattr(server.arbiter, "get_queue_status", boom)

    with caplog.at_level(logging.ERROR, logger="kardenwort.desk.controller"):
        st, _, payload = _http_json(
            f"{server_url}/api/v1/queue/status",
            headers={"X-API-Token": configured_key},
        )

    assert st == 500
    assert payload["status"] == "error"
    assert payload["error_code"] == "SERVER_ERROR"

    combined_output = json.dumps(payload) + "\n" + "\n".join(r.getMessage() for r in caplog.records)
    for forbidden in (
        "top-bearer-secret-999",
        "param-secret-888",
        "hdr-secret-777",
        configured_key,
        "Alice Smith",
        "kardenwort.db",
        "/home/alice/private dir/secret.ini",
    ):
        assert forbidden not in combined_output, f"Leaked {forbidden!r} in 500 response/logs: {combined_output}"


def test_error_status_matrix_exhaustive_parity_and_http_mapping(running_controller, monkeypatch):
    catalog = json.loads((REPO_ROOT / "schemas" / "error_catalog.json").read_text(encoding="utf-8"))
    catalog_codes = {entry["code"] for entry in catalog["error_codes"]}
    enum_codes = {member.value for member in desk.ErrorCode}
    matrix_codes = set(controller.ERROR_STATUS_MATRIX.keys())

    assert matrix_codes == enum_codes, (
        f"Missing from ERROR_STATUS_MATRIX: {sorted(enum_codes - matrix_codes)}; "
        f"Extra: {sorted(matrix_codes - enum_codes)}"
    )
    assert matrix_codes == catalog_codes

    # Verify representative non-500 codes return exact HTTP status via controller dispatch
    server_url, server, _ = running_controller
    expected_cases = [
        (desk.ErrorCode.MUTATION_NOT_ALLOWED, 403),
        (desk.ErrorCode.ERR_DECK_NOT_FOUND, 404),
        (desk.ErrorCode.AMBIGUOUS_OCCURRENCE, 409),
        (desk.ErrorCode.ERR_NOTE_TYPE_MISMATCH, 422),
        (desk.ErrorCode.ERR_RATE_LIMIT, 429),
        (desk.ErrorCode.ERR_TRANSLATION_FAILED, 502),
        (desk.ErrorCode.ERR_ANKI_NOT_RUNNING, 503),
        (desk.ErrorCode.ERR_TIMEOUT, 504),
        (desk.ErrorCode.DEPENDENCY_MISSING, 500),
        (desk.ErrorCode.QUERY_FAILED, 500),
    ]
    for code, expected_status in expected_cases:
        monkeypatch.setattr(
            server.arbiter,
            "get_queue_status",
            lambda c=code: (_ for _ in ()).throw(desk.StructuredError(c, f"Simulated {c.value}")),
        )
        st, _, payload = _http_json(
            f"{server_url}/api/v1/queue/status",
            headers={"X-API-Token": server.api_key},
        )
        assert st == expected_status, (code, st, expected_status, payload)
        assert payload["error_code"] == code.value


def test_state_request_409_returns_error_envelope_with_compatible_data(running_controller):
    server_url, server, _ = running_controller
    headers = {"X-API-Token": server.api_key}

    # 1. PreferenceConflict via stale revision on POST /api/v1/config
    st_get, _, snap = _http_json(f"{server_url}/api/v1/config", headers=headers)
    assert st_get == 200
    rev = snap["data"]["preferences"]["revisions"]["filter_selected_only"]
    st_ok, _, _ = _http_json(
        f"{server_url}/api/v1/config",
        method="POST",
        headers=headers,
        body={"filter_selected_only": True, "expected_revision": rev},
    )
    assert st_ok == 200

    st_conf, _, conf_payload = _http_json(
        f"{server_url}/api/v1/config",
        method="POST",
        headers=headers,
        body={"filter_selected_only": False, "expected_revision": rev},
    )
    assert st_conf == 409, conf_payload
    assert conf_payload["status"] == "error"
    assert conf_payload["ok"] is False
    assert conf_payload["error_code"] == "ROW_STALE"
    assert "current" in conf_payload
    assert conf_payload["data"]["ok"] is False
    assert conf_payload["data"]["error_code"] == "ROW_STALE"
    assert "current" in conf_payload["data"]


# ---------------------------------------------------------------------------
# (d) SessionArbiter concurrency, TSV lock-scoped reloads, TokenOrder, row deletion
# ---------------------------------------------------------------------------

def test_propagate_enrichment_to_siblings_preserves_concurrent_save_sqlite_and_tsv(
    running_controller, tmp_path, monkeypatch
):
    # --- SQLite path ---
    _, server, adapter = running_controller
    arbiter = server.arbiter
    init_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus ist alt.", "The house is old.", "", "", "", "0"],
        ["2", "Baum", "Baum", "1", "Das Haus ist alt.", "The house is old.", "tree", "", "", "0"],
    ]
    _seed_sqlite_session(adapter, SIBLING_ZID, init_rows)
    _seed_arbiter_cache(arbiter, SIBLING_ZID, init_rows)

    orig_batch = adapter.batch_update_words
    entered = threading.Event()
    proceed = threading.Event()

    def hooked_batch(*args, **kwargs):
        entered.set()
        assert proceed.wait(timeout=5.0)
        return orig_batch(*args, **kwargs)

    monkeypatch.setattr(adapter, "batch_update_words", hooked_batch)

    errors = []

    def run_prop():
        try:
            arbiter.propagate_enrichment_to_siblings(
                {"Haus": {"WordDestination": "house", "WordSourceIPA": "/haʊs/", "word_provenance": "live:intellifiller"}},
                exclude_session_zid=SESSION_ZID,
                language="de",
            )
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=run_prop)
    t.start()
    assert entered.wait(timeout=5.0)

    # Concurrent save_session marks row 2 (Baum) selected=1
    arbiter.save_session(
        session_zid=SIBLING_ZID,
        deltas=[{"row_id": 1, "token_order": 2, "sentence_idx": 1, "column": "DeskSelected", "value": "1"}],
        language="de",
    )
    proceed.set()
    t.join(timeout=5.0)
    assert not errors, errors

    cached_rows = arbiter.sessions[SIBLING_ZID]["data_rows"]
    cached_headers = arbiter.sessions[SIBLING_ZID]["headers"]
    col_lemma = cached_headers.index("WordSource")
    col_dest = cached_headers.index("WordDestination")
    col_sel = cached_headers.index("DeskSelected")
    by_lemma = {r[col_lemma]: r for r in cached_rows}
    assert by_lemma["Haus"][col_dest] == "house"
    assert by_lemma["Baum"][col_sel] == "1", f"Lost concurrent save in SQLite cache: {cached_rows}"

    # --- TSV path ---
    tsv_arbiter, results_dir = _make_tsv_arbiter(tmp_path)
    tsv_path = results_dir / f"{SIBLING_ZID}.de.tsv"
    desk.save_tsv_rows_safely(tsv_path, ["# kardenwort"], list(HEADERS), [list(r) for r in init_rows])
    _seed_arbiter_cache(tsv_arbiter, SIBLING_ZID, init_rows, tsv_path=tsv_path)

    tsv_entered = threading.Event()
    tsv_proceed = threading.Event()
    orig_find = controller.find_working_tsv

    def hooked_find(*args, **kwargs):
        res = orig_find(*args, **kwargs)
        tsv_entered.set()
        assert tsv_proceed.wait(timeout=5.0)
        return res

    monkeypatch.setattr(controller, "find_working_tsv", hooked_find)

    tsv_errors = []

    def run_tsv_prop():
        try:
            tsv_arbiter.propagate_enrichment_to_siblings(
                {"Haus": {"WordDestination": "house", "WordSourceIPA": "/haʊs/", "word_provenance": "live:intellifiller"}},
                exclude_session_zid=SESSION_ZID,
                language="de",
            )
        except Exception as exc:
            tsv_errors.append(exc)

    t2 = threading.Thread(target=run_tsv_prop)
    t2.start()
    assert tsv_entered.wait(timeout=5.0)

    # Concurrent TSV save updates Baum DeskSelected=1
    tsv_arbiter.save_session(
        session_zid=SIBLING_ZID,
        deltas=[{"row_id": 1, "token_order": 2, "sentence_idx": 1, "column": "DeskSelected", "value": "1"}],
        language="de",
    )
    tsv_proceed.set()
    t2.join(timeout=5.0)
    assert not tsv_errors, tsv_errors

    _, disk_headers, disk_rows = desk.load_tsv_rows(tsv_path)
    d_by_lemma = {r[disk_headers.index("WordSource")]: r for r in disk_rows}
    assert d_by_lemma["Haus"][disk_headers.index("WordDestination")] == "house"
    assert d_by_lemma["Baum"][disk_headers.index("DeskSelected")] == "1", f"Lost concurrent save on TSV disk: {disk_rows}"
    c_rows = tsv_arbiter.sessions[SIBLING_ZID]["data_rows"]
    c_headers = tsv_arbiter.sessions[SIBLING_ZID]["headers"]
    c_by_lemma = {r[c_headers.index("WordSource")]: r for r in c_rows}
    assert c_by_lemma["Baum"][c_headers.index("DeskSelected")] == "1", f"Lost concurrent save in TSV cache: {c_rows}"


def test_propagate_translations_to_siblings_preserves_concurrent_save_sqlite_and_tsv(
    running_controller, tmp_path, monkeypatch
):
    _, server, adapter = running_controller
    arbiter = server.arbiter
    init_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus ist alt.", "The house is old.", "", "", "", "0"],
        ["2", "Baum", "Baum", "1", "Das Haus ist alt.", "The house is old.", "tree", "", "", "0"],
    ]
    _seed_sqlite_session(adapter, SIBLING_ZID, init_rows)
    _seed_arbiter_cache(arbiter, SIBLING_ZID, init_rows)

    orig_batch = adapter.batch_update_words
    entered = threading.Event()
    proceed = threading.Event()

    def hooked_batch(*args, **kwargs):
        entered.set()
        assert proceed.wait(timeout=5.0)
        return orig_batch(*args, **kwargs)

    monkeypatch.setattr(adapter, "batch_update_words", hooked_batch)

    errors = []

    def run_prop():
        try:
            arbiter.propagate_translations_to_siblings(
                {"Haus": "house"},
                exclude_session_zid=SESSION_ZID,
                language="de",
                lemma_provenances={"Haus": "live:google"},
            )
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=run_prop)
    t.start()
    assert entered.wait(timeout=5.0)
    arbiter.save_session(
        session_zid=SIBLING_ZID,
        deltas=[{"row_id": 1, "token_order": 2, "sentence_idx": 1, "column": "DeskSelected", "value": "1"}],
        language="de",
    )
    proceed.set()
    t.join(timeout=5.0)
    assert not errors, errors

    cached_rows = arbiter.sessions[SIBLING_ZID]["data_rows"]
    cached_headers = arbiter.sessions[SIBLING_ZID]["headers"]
    by_lemma = {r[cached_headers.index("WordSource")]: r for r in cached_rows}
    assert by_lemma["Haus"][cached_headers.index("WordDestination")] == "house"
    assert by_lemma["Baum"][cached_headers.index("DeskSelected")] == "1"

    # --- TSV path ---
    tsv_arbiter, results_dir = _make_tsv_arbiter(tmp_path)
    tsv_path = results_dir / f"{SIBLING_ZID}.de.tsv"
    desk.save_tsv_rows_safely(tsv_path, ["# kardenwort"], list(HEADERS), [list(r) for r in init_rows])
    _seed_arbiter_cache(tsv_arbiter, SIBLING_ZID, init_rows, tsv_path=tsv_path)

    tsv_entered = threading.Event()
    tsv_proceed = threading.Event()
    orig_find = controller.find_working_tsv

    def hooked_find(*args, **kwargs):
        res = orig_find(*args, **kwargs)
        tsv_entered.set()
        assert tsv_proceed.wait(timeout=5.0)
        return res

    monkeypatch.setattr(controller, "find_working_tsv", hooked_find)
    tsv_errors = []

    def run_tsv_prop():
        try:
            tsv_arbiter.propagate_translations_to_siblings(
                {"Haus": "house"},
                exclude_session_zid=SESSION_ZID,
                language="de",
                lemma_provenances={"Haus": "live:google"},
            )
        except Exception as exc:
            tsv_errors.append(exc)

    t2 = threading.Thread(target=run_tsv_prop)
    t2.start()
    assert tsv_entered.wait(timeout=5.0)
    tsv_arbiter.save_session(
        session_zid=SIBLING_ZID,
        deltas=[{"row_id": 1, "token_order": 2, "sentence_idx": 1, "column": "DeskSelected", "value": "1"}],
        language="de",
    )
    tsv_proceed.set()
    t2.join(timeout=5.0)
    assert not tsv_errors, tsv_errors

    _, disk_headers, disk_rows = desk.load_tsv_rows(tsv_path)
    d_by_lemma = {r[disk_headers.index("WordSource")]: r for r in disk_rows}
    assert d_by_lemma["Haus"][disk_headers.index("WordDestination")] == "house"
    assert d_by_lemma["Baum"][disk_headers.index("DeskSelected")] == "1"


def test_retry_session_rows_preserves_concurrent_save_and_multi_sentence_token_order(
    running_controller, tmp_path, monkeypatch
):
    _, server, adapter = running_controller
    arbiter = server.arbiter
    multi_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus.", "The house.", "", "", "", "0"],
        ["1", "Baum", "Baum", "2", "Der Baum.", "The tree.", "tree", "", "", "0"],
    ]
    sentences = [
        {
            "session_zid": SESSION_ZID,
            "sentence_index": 1,
            "sentence_source": "Das Haus.",
            "sentence_destination": "The house.",
            "sentence_destination2": "The house.",
            "text_provenance": "live:test",
        },
        {
            "session_zid": SESSION_ZID,
            "sentence_index": 2,
            "sentence_source": "Der Baum.",
            "sentence_destination": "The tree.",
            "sentence_destination2": "The tree.",
            "text_provenance": "live:test",
        },
    ]
    _seed_sqlite_session(adapter, SESSION_ZID, multi_rows, source_text="Das Haus.\nDer Baum.", sentences=sentences)
    _seed_arbiter_cache(arbiter, SESSION_ZID, multi_rows)

    entered = threading.Event()
    proceed = threading.Event()

    def fake_translate(lemmas, *args, **kwargs):
        entered.set()
        assert proceed.wait(timeout=5.0)
        return {lem: f"tr:{lem}" for lem in lemmas}

    monkeypatch.setattr(controller, "translate_lemmas_fast_path", fake_translate)

    res_holder = {}
    errors = []

    def run_retry():
        try:
            res_holder["res"] = arbiter.retry_session_rows(
                session_zid=SESSION_ZID,
                row_ids=[0],
                language="de",
                target_lang="ru",
            )
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=run_retry)
    t.start()
    assert entered.wait(timeout=5.0)
    # Concurrent save edits row 1 (sentence 2, token_order 1, Baum) DeskSelected=1
    arbiter.save_session(
        session_zid=SESSION_ZID,
        deltas=[{"row_id": 1, "token_order": 1, "sentence_idx": 2, "target_lemma": "Baum", "column": "DeskSelected", "value": "1"}],
        language="de",
    )
    proceed.set()
    t.join(timeout=5.0)
    assert not errors, errors

    # 1. Both retry translation and concurrent save preserved in cache
    cached_rows = arbiter.sessions[SESSION_ZID]["data_rows"]
    cached_headers = arbiter.sessions[SESSION_ZID]["headers"]
    by_lemma = {r[cached_headers.index("WordSource")]: r for r in cached_rows}
    assert by_lemma["Haus"][cached_headers.index("WordDestination")] == "tr:Haus"
    assert by_lemma["Baum"][cached_headers.index("DeskSelected")] == "1", f"Lost concurrent save in retry cache: {cached_rows}"

    # 2. Multi-sentence TokenOrder=1 collision MUST NOT leak provenance onto row index 1
    retried_provs = res_holder["res"]["row_provenances"]
    assert 0 in retried_provs or "0" in retried_provs
    assert 1 not in retried_provs and "1" not in retried_provs, (
        f"Ambiguous TokenOrder=1 provenance leaked onto row index 1: {retried_provs}"
    )

    # --- TSV path lost-update check ---
    tsv_arbiter, results_dir = _make_tsv_arbiter(tmp_path)
    tsv_path = results_dir / f"{SESSION_ZID}.de.tsv"
    desk.save_tsv_rows_safely(tsv_path, ["# kardenwort"], list(HEADERS), [list(r) for r in multi_rows])
    _seed_arbiter_cache(tsv_arbiter, SESSION_ZID, multi_rows, tsv_path=tsv_path)

    entered.clear()
    proceed.clear()
    tsv_errors = []

    def run_tsv_retry():
        try:
            tsv_arbiter.retry_session_rows(
                session_zid=SESSION_ZID,
                row_ids=[0],
                language="de",
                target_lang="ru",
            )
        except Exception as exc:
            tsv_errors.append(exc)

    t2 = threading.Thread(target=run_tsv_retry)
    t2.start()
    assert entered.wait(timeout=5.0)
    tsv_arbiter.save_session(
        session_zid=SESSION_ZID,
        deltas=[{"row_id": 1, "token_order": 1, "sentence_idx": 2, "column": "DeskSelected", "value": "1"}],
        language="de",
    )
    proceed.set()
    t2.join(timeout=5.0)
    assert not tsv_errors, tsv_errors

    _, disk_headers, disk_rows = desk.load_tsv_rows(tsv_path)
    d_by_lemma = {r[disk_headers.index("WordSource")]: r for r in disk_rows}
    assert d_by_lemma["Haus"][disk_headers.index("WordDestination")] == "tr:Haus"
    assert d_by_lemma["Baum"][disk_headers.index("DeskSelected")] == "1", f"Lost concurrent save on TSV retry: {disk_rows}"


def test_propagate_enrichment_multi_sentence_token_order_does_not_overwrite_row_index(
    running_controller
):
    _, server, adapter = running_controller
    arbiter = server.arbiter
    multi_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus.", "The house.", "", "", "", "0"],
        ["1", "Baum", "Baum", "2", "Der Baum.", "The tree.", "tree", "", "", "0"],
    ]
    sentences = [
        {"session_zid": SIBLING_ZID, "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "The house.", "sentence_destination2": "The house.", "text_provenance": "live:test"},
        {"session_zid": SIBLING_ZID, "sentence_index": 2, "sentence_source": "Der Baum.", "sentence_destination": "The tree.", "sentence_destination2": "The tree.", "text_provenance": "live:test"},
    ]
    _seed_sqlite_session(adapter, SIBLING_ZID, multi_rows, source_text="Das Haus.\nDer Baum.", sentences=sentences)
    _seed_arbiter_cache(arbiter, SIBLING_ZID, multi_rows, row_provenances={1: "live:original", "1": "live:original"})

    arbiter.propagate_enrichment_to_siblings(
        {"Haus": {"WordDestination": "house", "word_provenance": "live:intellifiller"}},
        exclude_session_zid=SESSION_ZID,
        language="de",
    )
    provs = arbiter.sessions[SIBLING_ZID]["row_provenances"]
    assert provs.get(0) == "live:intellifiller"
    assert provs.get(1) == "live:original", f"Ambiguous TokenOrder=1 overwrote row 1 provenance: {provs}"


def test_reword_session_preserves_concurrent_save_and_handles_concurrent_row_deletion(
    running_controller, monkeypatch
):
    _, server, adapter = running_controller
    arbiter = server.arbiter
    arbiter.config.set("pipeline", "lemma_reprocess_provider", "google")
    init_rows = [
        ["1", "Haus", "Haus", "1", "Das Haus ist alt.", "The house is old.", "old_house", "", "", "0"],
        ["2", "Baum", "Baum", "1", "Das Haus ist alt.", "The house is old.", "old_tree", "", "", "0"],
    ]
    _seed_sqlite_session(adapter, SESSION_ZID, init_rows)
    _seed_arbiter_cache(arbiter, SESSION_ZID, init_rows)

    # Part 1: Concurrent save_session during fast-path reword_session
    entered = threading.Event()
    proceed = threading.Event()

    def slow_translate(lemmas, *args, **kwargs):
        entered.set()
        assert proceed.wait(timeout=5.0)
        return {lem: f"reword:{lem}" for lem in lemmas}

    monkeypatch.setattr(controller, "translate_lemmas_fast_path", slow_translate)
    errors = []

    def run_reword():
        try:
            arbiter.reword_session(session_zid=SESSION_ZID, selected_rows=[0], language="de")
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=run_reword)
    t.start()
    assert entered.wait(timeout=5.0)
    arbiter.save_session(
        session_zid=SESSION_ZID,
        deltas=[{"row_id": 1, "token_order": 2, "sentence_idx": 1, "column": "DeskSelected", "value": "1"}],
        language="de",
    )
    proceed.set()
    t.join(timeout=5.0)
    assert not errors, errors

    cached_rows = arbiter.sessions[SESSION_ZID]["data_rows"]
    cached_headers = arbiter.sessions[SESSION_ZID]["headers"]
    by_lemma = {r[cached_headers.index("WordSource")]: r for r in cached_rows}
    assert by_lemma["Haus"][cached_headers.index("WordDestination")] == "reword:Haus"
    assert by_lemma["Baum"][cached_headers.index("DeskSelected")] == "1", f"Lost concurrent save in reword cache: {cached_rows}"

    # Part 2: Concurrent SQLite row deletion after DB commit during fast-path reword_session
    orig_commit = controller.commit_reword_sqlite

    def commit_then_delete_row2(*args, **kwargs):
        res = orig_commit(*args, **kwargs)
        with adapter.db.transaction() as conn:
            conn.execute("DELETE FROM words WHERE session_zid = ? AND token_order = 2", (SESSION_ZID,))
        return res

    monkeypatch.setattr(controller, "commit_reword_sqlite", commit_then_delete_row2)
    monkeypatch.setattr(controller, "translate_lemmas_fast_path", lambda lemmas, *a, **kw: {lem: f"post:{lem}" for lem in lemmas})
    res_fast = arbiter.reword_session(session_zid=SESSION_ZID, selected_rows=[0, 1], language="de")
    assert res_fast["status"] == "success"
    assert res_fast["affected_count"] == 1
    assert len(res_fast["data_rows"]) == 1

    # Part 3: Concurrent SQLite row deletion during IntelliFiller reword_session
    arbiter.config.set("pipeline", "lemma_reprocess_provider", "intellifiller")
    _seed_sqlite_session(adapter, SIBLING_ZID, init_rows)
    _seed_arbiter_cache(arbiter, SIBLING_ZID, init_rows)

    def fake_enrich_if(*, session_zid, **kwargs):
        with adapter.db.transaction() as conn:
            conn.execute(
                "UPDATE words SET word_destination = ?, word_provenance = ? WHERE session_zid = ? AND token_order = 1",
                ("if_house", "live:intellifiller", session_zid),
            )
            conn.execute("DELETE FROM words WHERE session_zid = ? AND token_order = 2", (session_zid,))
        return True

    monkeypatch.setattr(adapter, "enrich_session_intellifiller", fake_enrich_if)
    res_if = arbiter.reword_session(session_zid=SIBLING_ZID, selected_rows=[0, 1], language="de")
    assert res_if["status"] == "success"
    assert res_if["affected_count"] == 1
    assert len(res_if["data_rows"]) == 1


# ---------------------------------------------------------------------------
# (d) SidecarService lock synchronization, read_only GET DBs, dead imports, heartbeat debug log
# ---------------------------------------------------------------------------

def test_sidecar_service_has_lock_and_concurrent_snapshots_stay_consistent(tmp_path):
    svc = controller.SidecarService("translation", 18082, ["python", "-V"], cwd=tmp_path)
    assert hasattr(svc, "_lock"), "SidecarService must synchronize mutable state with _lock"

    cfg = configparser.ConfigParser(interpolation=None)
    sup = controller.ProcessSupervisor(cfg, {"base_dir": str(tmp_path)}, enabled=False)
    try:
        sup.services = {"translation": svc}
        stop = threading.Event()
        errors = []
        barrier = threading.Barrier(3)

        def writer():
            try:
                barrier.wait(timeout=5.0)
                for i in range(150):
                    if i % 2 == 0:
                        svc.record_health(True, {"providers": {"argos": "ready"}}, float(i))
                    else:
                        svc.record_health(False, None, float(i))
            except Exception as exc:
                errors.append(exc)
            finally:
                stop.set()

        def reader():
            try:
                barrier.wait(timeout=5.0)
                while not stop.is_set():
                    report = sup.get_status_report()
                    status = sup.get_service_status()
                    t_rep = report["translation"]
                    t_stat = status["translation"]
                    if not t_rep["healthy"]:
                        assert "argos" not in t_rep, f"Torn health snapshot: {t_rep}"
                    if not t_stat["healthy"]:
                        assert "argos" not in t_stat, f"Torn status snapshot: {t_stat}"
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5.0)
        assert not errors, errors
    finally:
        sup.job.close()


def test_get_routes_construct_kardenwort_db_read_only(running_controller, monkeypatch):
    server_url, server, adapter = running_controller
    _seed_sqlite_session(
        adapter,
        SESSION_ZID,
        [["1", "Haus", "Haus", "1", "Das Haus ist alt.", "house", "house", "", "", "0"]],
    )
    headers = {"X-API-Token": server.api_key}

    init_calls = []
    orig_init = kdb.KardenwortDB.__init__

    def spy_init(self, *args, **kwargs):
        init_calls.append(kwargs.get("read_only", False))
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(kdb.KardenwortDB, "__init__", spy_init)

    get_routes = (
        "/api/v1/health",
        f"/api/v1/sessions/{SESSION_ZID}/worker_status",
        "/api/v1/admin/projects",
        "/api/v1/admin/sessions",
        f"/api/v1/sessions/{SESSION_ZID}/tsv",
        "/api/v1/admin/trash",
        "/api/v1/admin/backup/dump.sql",
        "/api/v1/admin/telemetry",
    )
    for route in get_routes:
        init_calls.clear()
        st, _, _ = _http_raw(f"{server_url}{route}", headers=headers)
        assert st == 200, (route, st)
        assert init_calls, f"Expected KardenwortDB construction on GET {route}"
        assert all(ro is True for ro in init_calls), (
            f"GET {route} constructed KardenwortDB without read_only=True: {init_calls}"
        )


def test_dead_imports_removed_from_controller_and_state_runtime():
    dead_controller_names = {
        "configparser",
        "socket",
        "Union",
        "SEC_UI",
        "file_lock",
        "resolve_occurrence_rows",
        "query_spacy_server",
        "query_translation_server",
        "tokenize_text_with_fallback",
        "extract_zid",
        "resolve_project_deck_path",
        "SessionLogger",
        "persist_default_language",
        "persist_config_value",
    }

    def top_level_imported_names(path: Path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    names.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    names.add(alias.asname or alias.name)
        return names

    ctrl_imports = top_level_imported_names(REPO_ROOT / "kardenwort_controller.py")
    remaining = dead_controller_names & ctrl_imports
    assert not remaining, f"Dead top-level imports remain in kardenwort_controller.py: {sorted(remaining)}"

    state_imports = top_level_imported_names(REPO_ROOT / "kardenwort_state_runtime.py")
    assert "urlparse" not in state_imports, "Dead import urlparse remains in kardenwort_state_runtime.py"


def test_heartbeat_lemma_worker_logs_debug_on_failure(caplog):
    class FailingDB:
        def update_worker_heartbeat(self, session_zid, heartbeat_at=None):
            raise sqlite3.OperationalError("database is locked")

    class StubAdapter:
        db = FailingDB()

    with caplog.at_level(logging.DEBUG, logger="kardenwort.desk.controller"):
        controller.EnrichmentQueue._heartbeat_lemma_worker(StubAdapter(), SESSION_ZID, True)

    debug_messages = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any(SESSION_ZID in msg and "database is locked" in msg for msg in debug_messages), debug_messages


def test_phase1_new_and_modified_helpers_respect_cc_ceiling():
    def _cc(node):
        score = 1
        for child in ast.walk(node):
            if isinstance(
                child,
                (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.IfExp, ast.comprehension),
            ):
                score += 1
            elif isinstance(child, ast.BoolOp):
                score += len(child.values) - 1
        return score

    tree = ast.parse((REPO_ROOT / "kardenwort_controller.py").read_text(encoding="utf-8"))
    targets = {
        "_controller_error_secrets",
        "_redact_unhandled_error",
        "_has_trusted_cross_site_goldendict_referer",
        "_has_valid_goldendict_iframe_proof",
        "_send_state_conflict_json",
        "_state_request",
        "record_health",
        "reset_failures",
        "mark_started",
        "managed_process",
        "reuse_if_healthy",
        "increment_restart",
        "record_failure_if_past_grace",
        "_extract_argos_status",
        "snapshot_status",
        "_apply_cache_provenances_locked",
        "_reload_sqlite_session_rows",
        "_reload_tsv_session_rows",
        "_reload_authoritative_session_rows",
        "_store_session_cache_if_revision",
        "_publish_revision_guarded_cache",
        "_resolve_role_col",
        "_ensure_header_column",
        "_pad_row_to_col",
        "_apply_enrichment_fields_to_row",
        "_apply_enrichment_to_disk_rows",
        "_merge_enrichment_tsv_locked",
        "_apply_translation_to_row",
        "_apply_translations_to_disk_rows",
        "_merge_translations_tsv_locked",
        "_apply_retry_map_to_disk_rows",
        "_merge_retry_tsv_locked",
        "_merge_reword_classification_tsv_locked",
        "_remap_surviving_selection",
        "_sanitize_reconciled_row",
        "_reconcile_sqlite_drifted_rows",
        "_reconcile_post_commit_reword_rows",
        "_try_store_progressive_reword",
        "_commit_reconciled_progressive_reword",
        "_cache_progressive_reword_state",
        "_cache_reword_session_state",
        "_store_reword_session_locked",
    }
    scores = {
        node.name: _cc(node)
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in targets
    }
    assert set(scores) == targets, f"Missing targets: {sorted(targets - set(scores))}"
    violators = {name: val for name, val in scores.items() if val > 7}
    assert not violators, f"Helpers exceeding CC <= 7: {violators}"

