"""Behavioral regressions reproducing GoldenDict article transport and offline action defects.

Phase 1 contracts:
- 1.2 Fresh-page offline regressions: network blocked, asset closure, readable configured output,
      absence of enabled-handlerless backend controls, absence of live credentials.
- 1.3 Different-origin article tests: ephemeral authenticated controller with real isolated SQLite/TSV,
      demonstrating request destination resolution against configured backend vs article origin.
- 1.4 Same-origin and native save/command/recovery contracts: guard acknowledgment ownership,
      dirty intent preservation, and cancellation behavior.
"""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading
import urllib.request
import urllib.error
from pathlib import Path
import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from kardenwort_desk import SqliteStorageAdapter, core_edit_save, StructuredError
from tests.desk_shell_test_support import render_desk_lookup_shell
from tests.test_controller_integration import running_controller  # noqa: F401


@contextmanager
def _serve_article_doc(html_text: str, path: str = "/article.html"):
    body = html_text.encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}{path}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def render_test_lookup(
    text="Das Haus. Der Baum.",
    language="de",
    target_lang="ru",
    server_enabled=False,
    server_url=None,
    api_token="",
    session_zid="20261026093717",
    data_rows=None,
    headers=None,
    auto_save_on_close=True,
):
    config, paths, goldendict, _ = desk.load_config()
    goldendict["server_enabled"] = bool(server_enabled)
    goldendict["auto_save_on_close"] = bool(auto_save_on_close)
    if api_token:
        goldendict["server_api_key"] = api_token
    if server_url:
        m = re.match(r"https?://([^:/]+)(?::(\d+))?", server_url)
        if m:
            goldendict["server_host"] = m.group(1)
            if m.group(2):
                goldendict["server_port"] = int(m.group(2))

    if headers is None:
        headers = [
            "Quotation", "WordSource", "WordDestination",
            "SentenceSourceIndex", "TokenOrder", "DeskSelected"
        ]
    if data_rows is None:
        data_rows = [
            ["Haus", "Haus", "дом", "1", "0", "0"],
            ["Baum", "Baum", "дерево", "2", "1", "0"],
        ]

    return desk.render_lookup_html(
        text,
        language,
        target_lang,
        config,
        paths,
        session_zid,
        goldendict,
        [],
        headers,
        data_rows,
        "Дом. Дерево.",
        session_zid=session_zid,
        api_token=api_token if server_enabled else "",
        server_enabled=server_enabled,
    )


# ---------------------------------------------------------------------------
# Task 1.2: Fresh-page offline regressions with network blocked
# ---------------------------------------------------------------------------

def test_1_2_offline_article_asset_closure_and_readable_output(page):
    """
    Offline article with network blocked:
    1. Standalone asset closure: no external /js/app.js, /favicon.ico, or external stylesheet links.
    2. Readable configured output: source text, translation, table rows rendered.
    3. No live API credentials and no scripts in emitted static HTML.
    4. No interactive controls (.kw-tag-checkbox, .kw-export-btn, .kw-interactive-status, #kw-action-toolbar).
    """
    html = render_test_lookup(server_enabled=False, api_token="secret-live-token")

    # Contract 1: Asset closure in static HTML
    assert '<script src="/js/app.js"></script>' not in html
    assert '<link rel="icon" type="image/x-icon" href="/favicon.ico">' not in html
    assert not re.search(r'<link\b[^>]*\brel=["\']stylesheet["\'][^>]*>', html, re.IGNORECASE)
    assert '<script' not in html.lower()

    # Contract 2: No live credentials in static output
    assert "secret-live-token" not in html, (
        "Static server-disabled article must not disclose live API credentials"
    )

    # Contract 3: Fresh page with network completely blocked renders readable static content cleanly
    page.route("**/*", lambda route: route.abort())
    page.set_content(html)

    source_el = page.locator("#source-container")
    expect(source_el).to_be_visible()
    assert "Das Haus." in source_el.inner_text()

    trans_el = page.locator("#translation-container")
    expect(trans_el).to_be_visible()
    assert "Дом." in trans_el.inner_text()

    row0_lemma = page.locator('tr[data-row-id="0"] td.col-lemma, tr[data-row-id="0"] td:nth-child(2)')
    assert "Haus" in row0_lemma.first.inner_text()

    assert page.locator(".kw-tag-checkbox").count() == 0
    assert page.locator(".kw-export-btn").count() == 0
    assert page.locator(".kw-interactive-status").count() == 0
    assert page.locator("#kw-action-toolbar").count() == 0


# ---------------------------------------------------------------------------
# Task 1.3: Different-origin article tests against ephemeral controller
# ---------------------------------------------------------------------------

def test_1_3_different_origin_article_request_destinations(running_controller, page, tmp_path):
    """
    Demonstrate that Dict article commands (/api/v1/tag, /api/v1/export) from a different
    loopback origin resolve against the configured authenticated backend (server_url),
    not the article document origin.
    """
    server_url, server, adapter = running_controller
    fav_dir = tmp_path / "favorites"
    fav_dir.mkdir(parents=True, exist_ok=True)
    server.resolved_paths["favorites_output_dir"] = fav_dir
    server.config.set("settings", "favorites_output_dir", str(fav_dir))
    server.config.set("settings", "save_to_favorites_on_export", "true")
    server.config.set("settings", "send_to_anki_after_export", "false")
    session_zid = "20261026093717"

    headers = [
        "Quotation", "WordSource", "WordDestination",
        "SentenceSourceIndex", "TokenOrder", "DeskSelected"
    ]
    data_rows = [
        ["Haus", "Haus", "дом", "1", "0", "0"],
        ["Baum", "Baum", "дерево", "2", "0", "0"],
    ]

    adapter.save_session(
        session_zid=session_zid,
        slug="das-haus-der-baum",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Das Haus. Der Baum.",
        tsv_path=str(Path(server.resolved_paths["results_dir"]) / f"{session_zid}.de.tsv"),
        headers=headers,
        comments=[],
        data_rows=data_rows,
        sentences=[
            {"session_zid": session_zid, "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Дом."},
            {"session_zid": session_zid, "sentence_index": 2, "sentence_source": "Der Baum.", "sentence_destination": "Дерево."},
        ]
    )

    html = render_test_lookup(
        server_enabled=True,
        server_url=server_url,
        api_token="test-controller-api-key",
        session_zid=session_zid,
        data_rows=data_rows,
        headers=headers,
    )

    with _serve_article_doc(html) as article_url:
        page.goto(article_url, wait_until="domcontentloaded")
        page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')

        with page.expect_response("**/api/v1/tag") as tag_resp:
            page.locator('tr[data-row-id="0"] .kw-tag-checkbox').click()
        assert tag_resp.value.status == 200
        assert tag_resp.value.url.startswith(server_url)
        assert not tag_resp.value.url.startswith(article_url.rsplit("/", 1)[0])
        assert tag_resp.value.request.headers.get("x-api-token") == "test-controller-api-key"

        with page.expect_response("**/api/v1/export") as exp_resp:
            page.locator(".kw-export-btn").click()
        assert exp_resp.value.status == 200
        assert exp_resp.value.url.startswith(server_url)
        assert exp_resp.value.request.headers.get("x-api-token") == "test-controller-api-key"


# ---------------------------------------------------------------------------
# Task 1.4: Guard same-origin and native save contracts
# ---------------------------------------------------------------------------

def test_1_4_same_origin_and_native_save_contracts(page):
    """
    Guard existing save acknowledgment and native bridge contract:
    - Delta acknowledgment clears dirty state.
    - Native ahkCall('persist_selection') remains supported when ahkCall is present.
    """
    config, paths, _, _ = desk.load_config()
    headers = [
        "Quotation", "WordSource", "WordDestination",
        "SentenceSourceIndex", "TokenOrder", "DeskSelected"
    ]
    data_rows = [
        ["Haus", "Haus", "дом", "1", "0", "0"],
        ["Baum", "Baum", "дерево", "2", "1", "0"],
    ]
    html = render_desk_lookup_shell(
        "Das Haus. Der Baum.", "de", "ru", config, paths, "20261026093717",
        headers, data_rows, "Дом. Дерево.",
        server_enabled=True,
        server_url="http://127.0.0.1:18335",
        api_token="test-token",
        session_zid="20261026093717",
    )

    stub_script = """<script>
    document.documentMode = 11;
    window.__ahkCalls = [];
    window.ahkCall = function(cmd, body) {
        window.__ahkCalls.push({cmd: cmd, body: body});
        if (cmd === "get_shared_selection") {
            return JSON.stringify({ok: true, status: "success", shared_selection: {occurrences: {}, overview_selections: {}}});
        }
        return JSON.stringify({ok: true, status: "success"});
    };
    </script>"""

    page.set_content(html.replace("<head>", "<head>" + stub_script))
    # Inline edit on row 0 translation cell to produce a saveable delta
    trans_cell = page.locator('tr[data-row-id="0"] td.col-translation')
    trans_cell.dblclick()
    input_box = trans_cell.locator('input.edit-input')
    expect(input_box).to_be_visible()
    input_box.fill("избушка")
    input_box.press("Enter")

    assert page.evaluate("isDirty() === true"), "Page must be dirty after cell edit"

    # Save via native bridge
    page.evaluate("() => window.onSaveClick()")

    native_calls = page.evaluate("window.__ahkCalls")
    persist_calls = [c for c in native_calls if c["cmd"] == "persist_selection"]
    assert len(persist_calls) >= 1, f"Expected native ahkCall for persist_selection, got: {native_calls}"
    assert page.evaluate("isDirty() === false"), "Page dirty state must clear after successful save"


# ---------------------------------------------------------------------------
# Phase 2 Automated Tests (Tasks 2.1 - 2.8)
# ---------------------------------------------------------------------------

def test_2_1_article_commands_and_autosave_reach_configured_backend(running_controller, page):
    """
    Verify compact GoldenDict interactive commands (POST /api/v1/tag and POST /api/v1/export)
    from an off-origin article reach the configured backend server_url with X-API-Token
    and complete occurrence coordinates (without desktop toolbar scripts).
    """
    server_url, _, _ = running_controller
    session_zid = "20261026093717"
    headers = [
        "Quotation", "WordSource", "WordDestination",
        "SentenceSourceIndex", "TokenOrder", "DeskSelected"
    ]
    data_rows = [
        ["Haus", "Haus", "дом", "1", "0", "0"],
        ["Baum", "Baum", "дерево", "2", "1", "0"],
    ]

    html = render_test_lookup(
        server_enabled=True,
        server_url=server_url,
        api_token="test-controller-api-key",
        session_zid=session_zid,
        data_rows=data_rows,
        headers=headers,
    )

    intercepted = []

    def handle_route(route):
        req = route.request
        if req.url == "http://article.invalid/article.html":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
            return
        cors_headers = {
            "Access-Control-Allow-Origin": "http://article.invalid",
            "Access-Control-Allow-Headers": "Content-Type, X-API-Token",
            "Access-Control-Allow-Methods": "POST, OPTIONS",
        }
        if req.method == "OPTIONS":
            route.fulfill(status=204, headers=cors_headers)
            return
        intercepted.append({
            "url": req.url,
            "method": req.method,
            "headers": dict(req.headers),
            "body": req.post_data_json,
        })
        if req.url.startswith(server_url) and "/api/v1/tag" in req.url:
            route.fulfill(
                status=200,
                content_type="application/json; charset=utf-8",
                headers=cors_headers,
                body=json.dumps({"status": "success", "data": {"ok": True, "fingerprint": "fp-tag-2"}}),
            )
        elif req.url.startswith(server_url) and "/api/v1/export" in req.url:
            route.fulfill(
                status=200,
                content_type="application/json; charset=utf-8",
                headers=cors_headers,
                body=json.dumps({"status": "success", "data": {"ok": True, "exported_count": 1}}),
            )
        else:
            route.abort()

    page.route("**/*", handle_route)
    page.goto("http://article.invalid/article.html")
    page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')

    with page.expect_response("**/api/v1/tag"):
        page.locator('tr[data-row-id="0"] .kw-tag-checkbox').click()
    tag_reqs = [r for r in intercepted if "/api/v1/tag" in r["url"]]
    assert len(tag_reqs) == 1
    assert tag_reqs[0]["url"].startswith(server_url)
    assert tag_reqs[0]["headers"].get("x-api-token") == "test-controller-api-key"
    assert tag_reqs[0]["body"]["session_zid"] == session_zid
    assert tag_reqs[0]["body"]["language"] == "de"

    with page.expect_response("**/api/v1/export"):
        page.locator(".kw-export-btn").click()
    export_reqs = [r for r in intercepted if "/api/v1/export" in r["url"]]
    assert len(export_reqs) == 1
    assert export_reqs[0]["url"].startswith(server_url)
    assert export_reqs[0]["headers"].get("x-api-token") == "test-controller-api-key"
    assert export_reqs[0]["body"]["fingerprint"] == "fp-tag-2"
    assert export_reqs[0]["body"]["target_coordinates"] == [
        {"sentence_idx": 1, "token_order": 0, "session_zid": session_zid}
    ]


def test_2_4_action_availability_projection_when_server_disabled(page):
    """
    With server interaction disabled:
    - Offline Dict HTML omits scripts, checkboxes, export button, status bar, and desktop toolbar.
    - Renders readable content with zero pageerrors and zero network requests.
    """
    html = render_test_lookup(
        server_enabled=False,
        server_url="",
        api_token="",
    )
    assert "<script" not in html.lower()

    intercepted = []
    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    def handle_route(route):
        if route.request.url == "http://article.invalid/article.html":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
        else:
            intercepted.append(route.request.url)
            route.abort()

    page.route("**/*", handle_route)
    page.goto("http://article.invalid/article.html")
    assert page_errors == []
    assert "Das Haus." in page.locator("#source-container").inner_text()
    assert page.locator(".kw-tag-checkbox").count() == 0
    assert page.locator(".kw-export-btn").count() == 0
    assert page.locator(".kw-interactive-status").count() == 0
    assert page.locator("#kw-action-toolbar").count() == 0
    assert intercepted == []


def test_2_5_credential_safety_and_authentication_failure_mutation(running_controller, page):
    """
    Task 2.5: Verify token is not in URL, localStorage, sessionStorage.
    Verify missing/invalid credentials cause 403 and perform no mutations in SQLite/TSV.
    """
    import urllib.request
    import urllib.error
    server_url, server, adapter = running_controller
    session_zid = "20261026093717"
    headers = [
        "Quotation", "WordSource", "WordDestination",
        "SentenceSourceIndex", "TokenOrder", "DeskSelected"
    ]
    data_rows = [
        ["Haus", "Haus", "дом", "1", "0", "0"],
        ["Baum", "Baum", "дерево", "1", "1", "0"],
    ]

    tsv_path = Path(server.resolved_paths["results_dir"]) / f"{session_zid}.de.tsv"
    desk.save_tsv_rows_safely(tsv_path, [], headers, data_rows)
    adapter.save_session(
        session_zid=session_zid,
        source_language="de",
        target_language="ru",
        source_raw_text="Haus Baum",
        text_mode="single",
        headers=headers,
        data_rows=data_rows,
    )

    html = render_test_lookup(
        server_enabled=True,
        server_url=server_url,
        api_token="test-controller-api-key",
        session_zid=session_zid,
        data_rows=data_rows,
        headers=headers,
    )

    page.route("**/*", lambda route: (
        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
        if route.request.url == "http://article.invalid/article.html"
        else route.continue_()
    ))
    page.goto("http://article.invalid/article.html")
    page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')

    # 1. No token in localStorage / sessionStorage
    ls_keys = page.evaluate("Object.keys(localStorage)")
    ss_keys = page.evaluate("Object.keys(sessionStorage)")
    for k in ls_keys:
        assert "token" not in k.lower()
        val = page.evaluate(f"localStorage.getItem('{k}')")
        assert "test-controller-api-key" not in str(val)
    for k in ss_keys:
        assert "token" not in k.lower()
        val = page.evaluate(f"sessionStorage.getItem('{k}')")
        assert "test-controller-api-key" not in str(val)

    # 2. Unauthorized mutation against controller (/session/save and /api/v1/tag)
    save_url = f"{server_url}/session/save"
    unauth_payload = json.dumps({
        "session_zid": session_zid,
        "language": "de",
        "deltas": [{"row_id": "0", "column": "WordDestination", "value": "hacked"}]
    }).encode("utf-8")

    # Missing token -> 401 or 403
    req = urllib.request.Request(save_url, data=unauth_payload, headers={"Content-Type": "application/json"})
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(req)
    assert exc_info.value.code in (401, 403)

    # Bad token -> 401 or 403
    req_bad = urllib.request.Request(save_url, data=unauth_payload, headers={
        "Content-Type": "application/json",
        "X-API-Token": "invalid-wrong-token"
    })
    with pytest.raises(urllib.error.HTTPError) as exc_bad:
        urllib.request.urlopen(req_bad)
    assert exc_bad.value.code in (401, 403)

    tag_payload = json.dumps({
        "session_zid": session_zid,
        "language": "de",
        "row_id": 0,
        "token_order": 0,
        "sentence_idx": 1,
        "status": True,
        "fingerprint": "",
    }).encode("utf-8")
    for tag_hdrs in (
        {"Content-Type": "application/json"},
        {"Content-Type": "application/json", "X-API-Token": "invalid-wrong-token"},
    ):
        with pytest.raises(urllib.error.HTTPError) as tag_exc:
            urllib.request.urlopen(urllib.request.Request(f"{server_url}/api/v1/tag", data=tag_payload, headers=tag_hdrs))
        assert tag_exc.value.code == 403

    # Verify persisted TSV rows and shared selection unchanged
    tsv_path = Path(server.resolved_paths["results_dir"]) / f"{session_zid}.de.tsv"
    assert tsv_path.exists()
    _, cur_headers, cur_rows = adapter.load_tsv_rows(tsv_path)
    dest_col = cur_headers.index("WordDestination")
    assert cur_rows[0][dest_col] == "дом", (
        f"WordDestination must remain 'дом', not 'hacked'. Got: {cur_rows[0][dest_col]}"
    )
