"""Phase 1 reproductions for CTRL-H3 (browser-state import ClientViewConflict envelope
+ Playwright dialog freeze) and CTRL-H7 (QueryExecutionError / sqlite3.Error misclassified as 404).
"""
import json
import re
import sqlite3
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from playwright.sync_api import expect

import kardenwort_controller as controller
import kardenwort_desk as desk
from kardenwort_db import KardenwortDB, QueryExecutionError
from kardenwort_state_http import config_snapshot
from scripts.benchmark_release_interactions import ZID as BROWSER_ZID
from tests.controller_test_support import (
    DeterministicTranslationHandler,
    controller_lifetime,
    translation_service,
)
from tests.test_preference_commands import preference_world  # noqa: F401
from tests.test_release_boundary_contracts import data, post
from tests.test_sqlite_state_browser import ready, sqlite_page  # noqa: F401


TOKEN = "test-controller-api-key"
STATE_ZID = "20261128081001"


def _http_get(url, path, *, token=TOKEN):
    headers = {}
    if token is not None:
        headers["X-API-Token"] = token
    req = Request(url + path, headers=headers, method="GET")
    try:
        resp = urlopen(req, timeout=10)
    except HTTPError as err:
        resp = err
    with resp:
        raw = resp.read().decode("utf-8", errors="replace")
        ctype = resp.headers.get("Content-Type", "")
        parsed = json.loads(raw) if "application/json" in ctype and raw else raw
        return resp.status, parsed


def _snapshot(url):
    with urlopen(url + "/api/v1/config", timeout=5) as response:
        return data(json.load(response))["preferences"]


def _seed_state_session(server, zid=STATE_ZID):
    adapter = desk.get_storage_adapter(server.config, server.resolved_paths)
    adapter.save_session(
        session_zid=zid,
        source_language="de",
        source_raw_text="Haus.",
        headers=["WordSource", "TokenOrder", "SentenceSourceIndex"],
        data_rows=[["Haus", "0", "1"]],
    )
    return adapter


def test_ctrl_h3_browser_import_client_view_conflict_returns_full_envelope(preference_world):
    """CTRL-H3: ClientViewConflict during POST /api/v1/browser-state/import must return
    HTTP 409 with current={values, revisions, view} so sqlite-state.js can reconcile cleanly.
    """
    url, server, _path = preference_world
    _seed_state_session(server, STATE_ZID)
    initial = _snapshot(url)
    client_id = "c" * 32

    st_view, _ = post(
        url,
        "/api/v1/client-view",
        {
            "session_zid": STATE_ZID,
            "client_id": client_id,
            "active_card": 1,
            "active_tokens": [{"sentence_idx": 1, "token_order": 0}],
        },
    )
    assert st_view == 200

    status, conflict = post(
        url,
        "/api/v1/browser-state/import",
        {
            "session_zid": STATE_ZID,
            "client_id": client_id,
            "preferences": {"filter_selected_only": True},
            "revisions": initial["revisions"],
            "view": {
                "active_card": 2,
                "active_tokens": [{"sentence_idx": 1, "token_order": 0}],
                "expected_revision": 0,
            },
        },
    )
    assert status == 409, conflict
    payload = data(conflict)
    assert payload.get("error_code") == "ROW_STALE", conflict
    current = payload.get("current") or {}
    assert isinstance(current.get("values"), dict), f"Missing current.values on ClientViewConflict: {current}"
    assert isinstance(current.get("revisions"), dict), f"Missing current.revisions on ClientViewConflict: {current}"
    assert isinstance(current.get("view"), dict), f"Missing current.view on ClientViewConflict: {current}"
    assert current["values"]["filter_selected_only"] is False
    assert isinstance(current["revisions"]["filter_selected_only"], int)
    assert current["view"]["revision"] == 1


def test_ctrl_h3_playwright_client_view_conflict_does_not_freeze_import_dialog(sqlite_page):
    """CTRL-H3: Stale view.expected_revision during legacy import must not throw TypeError or
    permanently disable dialog buttons; user must be able to retry and complete import.
    """
    page, url, server, _adapter, _path = sqlite_page
    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    page.add_init_script(
        f"""
        localStorage.setItem('kw_filter_selected_only', 'true');
        sessionStorage.setItem('kw_active_card_{BROWSER_ZID}', '2');
        """
    )
    page.goto(url + "/")
    dialog = page.get_by_test_id("legacy-state-import")
    expect(dialog).to_be_visible()

    match = re.search(r"kw-client=([0-9a-f]{32})", page.url)
    assert match, f"Expected kw-client slot in URL hash, got {page.url}"
    client_id = match.group(1)

    # Advance client_view revision from 0 -> 1 behind the open modal while preferences stay unchanged.
    st_view, view_res = post(
        url,
        "/api/v1/client-view",
        {
            "session_zid": BROWSER_ZID,
            "client_id": client_id,
            "active_card": 1,
            "active_tokens": [],
        },
    )
    assert st_view == 200, view_res

    import_btn = dialog.get_by_role("button", name="Import browser settings")
    keep_btn = dialog.get_by_role("button", name="Keep database settings")

    with page.expect_response("**/api/v1/browser-state/import") as resp_info:
        import_btn.click()
    assert resp_info.value.status == 409

    expect(dialog).to_contain_text("Import not saved")
    assert page_errors == [], f"Uncaught pageerror during ClientViewConflict import recovery: {page_errors}"
    expect(import_btn).to_be_enabled()
    expect(keep_btn).to_be_enabled()

    # Second click must retry with refreshed view.expected_revision=1 and commit cleanly.
    with page.expect_response("**/api/v1/browser-state/import") as retry_info:
        import_btn.click()
    assert retry_info.value.status == 200
    ready(page)
    expect(page.get_by_test_id("legacy-state-import")).to_have_count(0)
    assert config_snapshot(server, {})["preferences"]["values"]["filter_selected_only"] is True


@pytest.mark.parametrize(
    "path,target",
    [
        ("/session/render?session_zid=20261128081099", "restore_query_error"),
        ("/session/render?project_id=1", "project_query_error"),
        ("/api/v1/lookup?session_zid=20261128081099", "restore_query_error"),
        ("/api/v1/lookup?project_id=1", "project_query_error"),
        ("/session/status?zid=20261128081099", "status_sqlite_error"),
        ("/session/status?zid=20261128081099", "status_query_error"),
    ],
)
def test_ctrl_h7_storage_errors_return_500_configuration_error(tmp_path, monkeypatch, path, target):
    """CTRL-H7: QueryExecutionError and sqlite3.Error on /session/render, /api/v1/lookup,
    and cold /session/status must return HTTP 500 CONFIGURATION_ERROR instead of 404 NOT_FOUND.
    """
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, server):
            db = KardenwortDB(config=server.config, resolved_paths=server.resolved_paths)
            db.run_migrations()

            if target == "restore_query_error":
                monkeypatch.setattr(
                    desk.SqliteStorageAdapter,
                    "restore_session",
                    lambda *args, **kwargs: (_ for _ in ()).throw(
                        QueryExecutionError("QUERY_ERROR", "simulated sqlite query execution failure")
                    ),
                )
            elif target == "project_query_error":
                monkeypatch.setattr(
                    controller,
                    "synthesize_project_materials",
                    lambda *args, **kwargs: (_ for _ in ()).throw(
                        QueryExecutionError("QUERY_ERROR", "simulated project query execution failure")
                    ),
                )
            elif target == "status_sqlite_error":
                monkeypatch.setattr(
                    desk.SqliteStorageAdapter,
                    "restore_session",
                    lambda *args, **kwargs: (_ for _ in ()).throw(
                        sqlite3.DatabaseError("database disk image is malformed")
                    ),
                )
            elif target == "status_query_error":
                monkeypatch.setattr(
                    desk.SqliteStorageAdapter,
                    "restore_session",
                    lambda *args, **kwargs: (_ for _ in ()).throw(
                        QueryExecutionError("QUERY_ERROR", "simulated cold status query failure")
                    ),
                )

            status, body = _http_get(url, path)
            assert status == 500, f"Expected 500 CONFIGURATION_ERROR for {path} ({target}), got {status}: {body}"
            assert isinstance(body, dict) and body.get("error_code") == "CONFIGURATION_ERROR", body


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: sqlite3.DatabaseError("database disk image is malformed"),
        lambda: QueryExecutionError("QUERY_ERROR", "simulated sqlite query execution failure"),
    ],
)
def test_session_tsv_export_storage_errors_return_500_configuration_error(tmp_path, monkeypatch, exc_factory):
    """GET /session/<zid>.tsv must map sqlite3.Error and QueryExecutionError to 500 CONFIGURATION_ERROR."""
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator, backend="sqlite") as (url, server):
            db = KardenwortDB(config=server.config, resolved_paths=server.resolved_paths)
            db.run_migrations()

            monkeypatch.setattr(
                desk.SqliteStorageAdapter,
                "restore_session",
                lambda *args, **kwargs: (_ for _ in ()).throw(exc_factory()),
            )

            status, body = _http_get(url, "/sessions/20261128081099/tsv")
            assert status == 500, f"Expected 500 CONFIGURATION_ERROR on /sessions/<zid>/tsv, got {status}: {body}"
            assert isinstance(body, dict) and body.get("error_code") == "CONFIGURATION_ERROR", body
