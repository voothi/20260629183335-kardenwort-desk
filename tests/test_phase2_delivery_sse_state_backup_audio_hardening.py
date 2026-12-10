"""Phase 2 hardening tests for OpenSpec change 20261208095807.

Covers:
  (a) IPv6 host bracketing in kardenwort_delivery.deliver_stage and '::'
      wildcard exclusion in controller URL builders (/api/v1/confirm-language
      and /api/v1/spawn-tabs).
  (b) EventDispatcher.publish_global delivery to 0-session multiplexed streams
      and immediate wakeup/termination of superseded SSE loops on register_stream.
  (c) import_browser purging expired (>30d) client_view_state rows before
      write_view while preserving real conflicts against non-expired rows.
  (d) kardenwort_preferences.write_legacy_language INI section scoping
      ([settings]/[ui]) and UTF-8 BOM preservation.
  (e) kardenwort_state_backup non-hardlink TOCTOU elimination via O_CREAT|O_EXCL.
  (f) kardenwort_audio_runtime.release_media handling POSIX PermissionError
      (without winerror) and retrying transient Windows WinError 5 / 32.
"""
import configparser
import errno
import http.client
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import kardenwort_audio_runtime as audio_rt
import kardenwort_client_views as client_views
import kardenwort_controller as controller
import kardenwort_delivery as delivery
import kardenwort_events as events
import kardenwort_preferences as preferences
import kardenwort_state_backup as state_backup
from kardenwort_db import KardenwortDB
from tests.test_controller_integration import running_controller  # noqa: F401


SESSION_ZID = "20261209120001"
HEADERS = [
    "TokenOrder",
    "Quotation",
    "WordSource",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "WordDestination",
    "DeskSelected",
]


def _seed_session(adapter, zid=SESSION_ZID):
    adapter.save_session(
        session_zid=zid,
        slug="phase2-session",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus ist alt.",
        headers=list(HEADERS),
        data_rows=[["0", "Haus", "Haus", "1", "Das Haus ist alt.", "house", "house", "0"]],
        sentences=[{
            "session_zid": zid,
            "sentence_index": 1,
            "sentence_source": "Das Haus ist alt.",
            "sentence_destination": "house",
            "sentence_destination2": "house",
            "text_provenance": "live:test",
        }],
    )


def _http_json(url, *, method="GET", headers=None, body=None):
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
        return resp.status, json.loads(raw)


# ---------------------------------------------------------------------------
# (a) IPv6 stage delivery & controller URL builders
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "configured_host,expected_url",
    [
        ("::1", "http://[::1]:18335/internal/stage"),
        ("[::1]", "http://[::1]:18335/internal/stage"),
        ("::", "http://[::1]:18335/internal/stage"),
        ("[::]", "http://[::1]:18335/internal/stage"),
        ("0.0.0.0", "http://127.0.0.1:18335/internal/stage"),
        ("", "http://127.0.0.1:18335/internal/stage"),
    ],
)
def test_deliver_stage_brackets_ipv6_and_normalizes_wildcards(monkeypatch, configured_host, expected_url):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg["server"] = {"host": configured_host, "port": "18335", "api_key": "stage-tok"}
    dispatcher = events.EventDispatcher()
    dispatcher.controller_owned = False

    captured_urls = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=5):
        # Verify URL is syntactically valid for http.client (raises InvalidURL on unbracketed ::1)
        parsed = urllib.parse.urlsplit(req.full_url)
        conn = http.client.HTTPConnection(parsed.netloc, timeout=1)
        conn.close()
        captured_urls.append(req.full_url)
        return _FakeResp()

    monkeypatch.setattr(delivery.urllib.request, "urlopen", fake_urlopen)

    with delivery.controller_producer():
        delivery.deliver_stage(cfg, SESSION_ZID, {"stage": "source", "status": "success"}, dispatcher)

    assert captured_urls == [expected_url]


def test_controller_url_builders_exclude_ipv6_wildcard(running_controller, monkeypatch):
    server_url, server, adapter = running_controller
    _seed_session(adapter, SESSION_ZID)
    orig_addr = server.server_address
    spawned = []
    monkeypatch.setattr(controller.webbrowser, "open_new_tab", lambda u: spawned.append(u) or True)

    headers = {"X-API-Token": server.api_key}
    try:
        server.server_address = ("::", server.server_port)

        # 1. /api/v1/spawn-tabs
        st_tabs, resp_tabs = _http_json(
            f"{server_url}/api/v1/spawn-tabs",
            method="POST",
            headers=headers,
            body={"urls": [f"/session/render?session_zid={SESSION_ZID}"]},
        )
        assert st_tabs == 200, resp_tabs
        assert spawned == [f"http://[::1]:{server.server_port}/session/render?session_zid={SESSION_ZID}"]

        # 2. /api/v1/confirm-language
        spawned.clear()
        with controller._DRAFT_SESSIONS_LOCK:
            controller._DRAFT_SESSIONS[SESSION_ZID] = {
                "text": "Das Haus ist alt.",
                "language": "de",
                "target_lang": "ru",
                "text_mode": "single",
                "theme": "dark",
            }
        monkeypatch.setattr(
            controller,
            "run_render_flow",
            lambda **kwargs: f"<html><body data-session-zid='{SESSION_ZID}'>ok</body></html>",
        )
        st_conf, resp_conf = _http_json(
            f"{server_url}/api/v1/confirm-language",
            method="POST",
            headers=headers,
            body={"session_zid": SESSION_ZID, "action": "process", "chosen_source_lang": "de"},
        )
        assert st_conf == 200, resp_conf
        assert len(spawned) == 1
        assert spawned[0].startswith(f"http://[::1]:{server.server_port}/?session_zid={SESSION_ZID}")
        assert "[::]" not in spawned[0]
        assert "127.0.0.1" not in spawned[0]
    finally:
        server.server_address = orig_addr
        with controller._DRAFT_SESSIONS_LOCK:
            controller._DRAFT_SESSIONS.pop(SESSION_ZID, None)


# ---------------------------------------------------------------------------
# (b) EventDispatcher.publish_global on 0-session streams & superseded SSE teardown
# ---------------------------------------------------------------------------

def test_publish_global_delivers_to_zero_session_multiplexed_streams_without_duplicates():
    dispatcher = events.EventDispatcher()
    q_zero = dispatcher.register_stream("stream-zero", [])
    q_emptied = dispatcher.register_stream("stream-emptied", ["Z1"])
    assert dispatcher.update_stream_sessions("stream-emptied", []) is True
    q_multi = dispatcher.register_stream("stream-multi", ["Z1", "Z2"])

    dispatcher.publish_global({"type": "preferences_updated", "preferences": {"values": {"theme": "light"}}})

    for label, q in (("zero", q_zero), ("emptied", q_emptied), ("multi", q_multi)):
        assert q.qsize() == 1, f"{label} expected 1 global event, got {q.qsize()}"
        ev = q.get_nowait()
        assert ev["type"] == "preferences_updated"


def test_register_stream_closes_superseded_queue_even_after_overflow():
    dispatcher = events.EventDispatcher()
    old_q = dispatcher.register_stream("stream-dup", ["Z1"])
    for idx in range(1005):
        dispatcher.publish("Z1", {"seq": idx})
    assert old_q.qsize() == 1  # resync_required gap marker

    new_q = dispatcher.register_stream("stream-dup", ["Z1"])
    assert new_q is not old_q
    assert old_q.get_nowait() is events.STREAM_CLOSED


def test_http_sse_reconnect_terminates_superseded_stream_loop_promptly(running_controller):
    server_url, server, adapter = running_controller
    _seed_session(adapter, SESSION_ZID)
    parsed = urllib.parse.urlsplit(server_url)

    conn1 = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    conn2 = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    eof_event = threading.Event()
    remainder = []
    try:
        path = f"/events?stream_id=reconnect-stream&sessions={SESSION_ZID}"
        conn1.request("GET", path, headers={"X-API-Token": server.api_key})
        resp1 = conn1.getresponse()
        assert resp1.status == 200
        first_line = resp1.fp.readline().decode("utf-8")
        assert '"type": "connected"' in first_line
        resp1.fp.readline()  # blank line after connected event

        def drain_first():
            try:
                remainder.append(resp1.read())
            finally:
                eof_event.set()

        reader = threading.Thread(target=drain_first, daemon=True)
        reader.start()

        # Reconnect with the same stream_id -> must close the superseded SSE loop immediately
        conn2.request("GET", path, headers={"X-API-Token": server.api_key})
        resp2 = conn2.getresponse()
        assert resp2.status == 200
        second_line = resp2.fp.readline().decode("utf-8")
        assert '"type": "connected"' in second_line

        assert eof_event.wait(timeout=2.0), "Superseded SSE stream loop did not terminate promptly"
        assert b": ping" not in b"".join(remainder)
    finally:
        conn1.close()
        conn2.close()


# ---------------------------------------------------------------------------
# (c) import_browser purging expired (>30d) client_view_state rows
# ---------------------------------------------------------------------------

def test_import_browser_purges_expired_client_view_and_preserves_fresh_conflict(running_controller):
    server_url, server, adapter = running_controller
    _seed_session(adapter, SESSION_ZID)
    headers = {"X-API-Token": server.api_key}

    expired_client = "e" * 32
    fresh_client = "f" * 32
    now = int(time.time())
    with adapter.db.get_connection() as conn:
        conn.execute(
            "INSERT INTO client_view_state(session_zid, client_id, active_card, active_tokens, revision, touched_at) "
            "VALUES (?, ?, 3, '[]', 5, ?)",
            (SESSION_ZID, expired_client, now - client_views.RETENTION_SECONDS - 60),
        )
        conn.execute(
            "INSERT INTO client_view_state(session_zid, client_id, active_card, active_tokens, revision, touched_at) "
            "VALUES (?, ?, 3, '[]', 5, ?)",
            (SESSION_ZID, fresh_client, now - 60),
        )

    # 1. Expired row (>30d) must be purged before write_view -> succeeds at revision 1
    st_exp, resp_exp = _http_json(
        f"{server_url}/api/v1/browser-state/import",
        method="POST",
        headers=headers,
        body={
            "client_id": expired_client,
            "session_zid": SESSION_ZID,
            "preferences": {},
            "revisions": {},
            "view": {
                "active_card": 2,
                "active_tokens": [{"sentence_idx": 1, "token_order": 0}],
                "expected_revision": 0,
            },
        },
    )
    assert st_exp == 200, resp_exp
    assert resp_exp["data"]["imported"] is True
    with adapter.db.get_connection(read_only=True) as conn:
        row = conn.execute(
            "SELECT active_card, revision FROM client_view_state WHERE session_zid=? AND client_id=?",
            (SESSION_ZID, expired_client),
        ).fetchone()
    assert row is not None and row["active_card"] == 2 and row["revision"] == 1

    # 2. Positive control: fresh row with revision 5 still conflicts on expected_revision=0
    st_fresh, resp_fresh = _http_json(
        f"{server_url}/api/v1/browser-state/import",
        method="POST",
        headers=headers,
        body={
            "client_id": fresh_client,
            "session_zid": SESSION_ZID,
            "preferences": {},
            "revisions": {},
            "view": {
                "active_card": 2,
                "active_tokens": [{"sentence_idx": 1, "token_order": 0}],
                "expected_revision": 0,
            },
        },
    )
    assert st_fresh == 409, resp_fresh
    assert resp_fresh["error_code"] == "ROW_STALE"


# ---------------------------------------------------------------------------
# (d) write_legacy_language section scoping & UTF-8 BOM preservation
# ---------------------------------------------------------------------------

def test_write_legacy_language_scopes_sections_and_preserves_utf8_bom(tmp_path):
    bom = b"\xef\xbb\xbf"
    cfg_path = tmp_path / "config.ini"

    # 1. Preserves BOM, updates [settings], does NOT mutate [custom]
    original = (
        "[settings]\n"
        "default_language = de\n"
        "\n"
        "[custom]\n"
        "default_language = fr\n"
    )
    cfg_path.write_bytes(bom + original.encode("utf-8"))
    assert preferences.write_legacy_language("en", tmp_path) is True
    updated_bytes = cfg_path.read_bytes()
    assert updated_bytes.startswith(bom), "UTF-8 BOM must be preserved"
    updated_text = updated_bytes.decode("utf-8-sig")
    assert "[settings]\ndefault_language = en\n" in updated_text
    assert "[custom]\ndefault_language = fr\n" in updated_text

    # 2. Key only in unrelated section -> returns False and leaves bytes untouched
    unrelated = bom + b"[custom]\ndefault_language = fr\n"
    cfg_path.write_bytes(unrelated)
    assert preferences.write_legacy_language("en", tmp_path) is False
    assert cfg_path.read_bytes() == unrelated

    # 3. Key in [ui] (absent in [settings]) -> updates [ui], preserves BOM and [custom]
    ui_ini = "[ui]\ndefault_language = de\n\n[custom]\ndefault_language = fr\n"
    cfg_path.write_bytes(bom + ui_ini.encode("utf-8"))
    assert preferences.write_legacy_language("en", tmp_path) is True
    ui_bytes = cfg_path.read_bytes()
    assert ui_bytes.startswith(bom)
    assert "[ui]\ndefault_language = en\n" in ui_bytes.decode("utf-8-sig")
    assert "[custom]\ndefault_language = fr\n" in ui_bytes.decode("utf-8-sig")

    # 4. Rejects newline injection
    with pytest.raises(ValueError):
        preferences.write_legacy_language("en\n[evil]", tmp_path)


# ---------------------------------------------------------------------------
# (e) kardenwort_state_backup non-hardlink TOCTOU elimination
# ---------------------------------------------------------------------------

def _make_pre_ddl_db(tmp_path, name):
    db_path = tmp_path / f"{name}.db"
    db = KardenwortDB(db_path=db_path)
    with db.get_connection() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS _migrations (filename TEXT PRIMARY KEY, applied_at TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS sessions (zid TEXT PRIMARY KEY, slug TEXT)")
        conn.execute("INSERT OR REPLACE INTO sessions(zid, slug) VALUES ('z1', 's1')")
    return db


def test_backup_non_hardlink_fallback_eliminates_toctou_race(tmp_path, monkeypatch):
    # Case 1: Concurrent writer creates corrupt target in the exact TOCTOU window
    # after any target.exists() check and right before atomic fallback promotion.
    db1 = _make_pre_ddl_db(tmp_path, "race_corrupt")
    target1 = db1.db_path.with_name(db1.db_path.name + ".before-preferences.sqlite")
    lock1 = target1.with_name(target1.name + ".lock")
    corrupt_bytes = b"raced-foreign-corrupt-backup"
    orig_open = state_backup.os.open
    orig_rename = state_backup.os.rename
    orig_replace = state_backup.os.replace
    exclusive_flags_seen = []

    def raced_open(path, flags, *args, **kwargs):
        if str(path) == str(lock1):
            exclusive_flags_seen.append(flags)
        return orig_open(path, flags, *args, **kwargs)

    def raced_rename(src, dst):
        if str(dst) == str(target1) and not target1.exists():
            target1.write_bytes(corrupt_bytes)
        return orig_rename(src, dst)

    def raced_replace(src, dst):
        if str(dst) == str(target1) and not target1.exists():
            target1.write_bytes(corrupt_bytes)
        return orig_replace(src, dst)

    monkeypatch.setattr(state_backup.os, "link", lambda s, d: (_ for _ in ()).throw(OSError(errno.EXDEV, "cross-device")))
    monkeypatch.setattr(state_backup.os, "open", raced_open)
    monkeypatch.setattr(state_backup.os, "rename", raced_rename)
    monkeypatch.setattr(state_backup.os, "replace", raced_replace)
    with pytest.raises(sqlite3.DatabaseError):
        state_backup.backup_preference_migration(db1, state_backup.MIGRATION)
    assert target1.read_bytes() == corrupt_bytes, "Non-hardlink fallback must never overwrite raced target"
    assert exclusive_flags_seen and all((f & state_backup.os.O_CREAT) and (f & state_backup.os.O_EXCL) for f in exclusive_flags_seen)
    assert not lock1.exists()
    assert not list(tmp_path.glob("race_corrupt.db.before-preferences.sqlite.*.tmp"))

    # Case 2: Valid backup created concurrently right before promotion
    db2 = _make_pre_ddl_db(tmp_path, "race_valid")
    target2 = db2.db_path.with_name(db2.db_path.name + ".before-preferences.sqlite")
    lock2 = target2.with_name(target2.name + ".lock")

    def raced_valid_rename(src, dst):
        if str(dst) == str(target2) and not target2.exists():
            with sqlite3.connect(db2.db_path) as src_conn, sqlite3.connect(target2) as dst_conn:
                src_conn.backup(dst_conn)
        return orig_rename(src, dst)

    monkeypatch.setattr(state_backup.os, "open", orig_open)
    monkeypatch.setattr(state_backup.os, "rename", raced_valid_rename)
    monkeypatch.setattr(state_backup.os, "replace", orig_replace)
    out2 = state_backup.backup_preference_migration(db2, state_backup.MIGRATION)
    assert out2 == target2 and target2.is_file()
    assert not lock2.exists()
    assert not list(tmp_path.glob("race_valid.db.before-preferences.sqlite.*.tmp"))

    # Case 3: Clean EXDEV fallback promotes atomically via sibling temp + lock and cleans up staging
    db3 = _make_pre_ddl_db(tmp_path, "clean_exdev")
    target3 = db3.db_path.with_name(db3.db_path.name + ".before-preferences.sqlite")
    monkeypatch.setattr(state_backup.os, "rename", orig_rename)
    out3 = state_backup.backup_preference_migration(db3, state_backup.MIGRATION)
    assert out3 == target3 and target3.is_file()
    assert not target3.with_name(target3.name + ".lock").exists()
    assert not list(tmp_path.glob("clean_exdev.db.before-preferences.sqlite.*.tmp"))


# ---------------------------------------------------------------------------
# (f) kardenwort_audio_runtime.release_media POSIX PermissionError & WinError 5
# ---------------------------------------------------------------------------

class _PosixPermissionError(PermissionError):
    """Simulates POSIX PermissionError where .winerror attribute does not exist."""

    def __getattribute__(self, name):
        if name == "winerror":
            raise AttributeError("'PermissionError' object has no attribute 'winerror'")
        return super().__getattribute__(name)


def test_release_media_handles_posix_permission_error_and_retries_winerror_5_and_32():
    # 1. POSIX PermissionError without winerror must raise PermissionError cleanly (never AttributeError)
    posix_attempts = 0

    class _PosixOwner:
        def cleanup(self):
            nonlocal posix_attempts
            posix_attempts += 1
            raise _PosixPermissionError(errno.EACCES, "Permission denied")

    with pytest.raises(PermissionError):
        audio_rt.release_media(_PosixOwner())
    assert posix_attempts == 1

    # 2. Windows WinError 5 (ERROR_ACCESS_DENIED) and WinError 32 (ERROR_SHARING_VIOLATION) retry cleanly
    for winerr in (5, 32):
        attempts = 0

        class _TransientOwner:
            def cleanup(self):
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise PermissionError(errno.EACCES, f"Transient WinError {winerr}", None, winerr)

        audio_rt.release_media(_TransientOwner())
        assert attempts == 3, (winerr, attempts)

    # 3. Non-retryable WinError fails immediately without spinning
    non_retry_attempts = 0

    class _FatalOwner:
        def cleanup(self):
            nonlocal non_retry_attempts
            non_retry_attempts += 1
            raise PermissionError(errno.EACCES, "Write protected", None, 19)

    with pytest.raises(PermissionError):
        audio_rt.release_media(_FatalOwner())
    assert non_retry_attempts == 1
