"""Phase 2 reproduction tests for FE-M1..FE-M9 and FE-L1..FE-L6.

Change: 20261208095808-fix-frontend-edits-skeletons-sse-fsm-and-admin-defects (Tasks 2.1, 2.2, 2.3)
"""
import base64
import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.controller_test_support import controller_world  # noqa: F401
from tests.release_projection_support import checked_controller as running_controller  # noqa: F401
from tests.test_admin_persisted_controls import admin_contract  # noqa: F401
from tests.test_phase2_frontend_hygiene_watchdog_ux import _render_real_desk_html
from tests.test_web_action_toolbar import get_desk_page_html
from tests.test_web_language_modal import get_modal_test_page_html

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "web" / "js" / "app.js"
LEMMA_TABLE_JS = ROOT / "web" / "js" / "components" / "LemmaTable.js"
SOURCE_VIEWER_JS = ROOT / "web" / "js" / "components" / "SourceViewer.js"
WORKSPACE_TABS_JS = ROOT / "web" / "js" / "components" / "WorkspaceTabs.js"
MAIN_CSS = ROOT / "web" / "css" / "main.css"
TABLE_CSS = ROOT / "web" / "css" / "table.css"
ADMIN_JS = ROOT / "assets" / "admin.js"
ADMIN_CSS = ROOT / "assets" / "admin.css"


def test_fe_m1_export_status_null_guards_when_optional_nodes_absent(page, tmp_path):
    """FE-M1: Missing export status DOM nodes must not throw TypeError during init, export, or dismiss."""
    html = get_desk_page_html(tmp_path)
    # Strip optional export status banner markup before script init to exercise init-time & runtime null guards
    html = re.sub(
        r'<div[^>]*id="kw-export-status"[^>]*>.*?</div>',
        "",
        html,
        flags=re.DOTALL,
    )
    page_errors = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.set_content(html, wait_until="domcontentloaded")
    assert page_errors == [], f"Init threw with absent export nodes: {page_errors}"
    page.wait_for_function("typeof window.onSendToAnkiClick === 'function'")

    page.locator("#lemma-table tbody tr[data-row-id]").first.click()
    result = page.evaluate(
        """async () => {
            ['kw-export-status', 'kw-export-message', 'kw-export-resend', 'kw-export-dismiss'].forEach((id) => {
                const el = document.getElementById(id);
                if (el) el.remove();
            });
            window.__fetches = [];
            window.fetch = function(url, opts) {
                window.__fetches.push({ url: String(url), method: (opts && opts.method) || 'GET' });
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    json: () => Promise.resolve({ ok: true, status: 'success', exported: 1, message: 'Exported 1 card' })
                });
            };
            await window.onSendToAnkiClick();
            return {
                exportCalls: window.__fetches.filter(f => f.url.includes('/session/export')).length
            };
        }"""
    )

    assert page_errors == [], f"Unexpected page errors with absent export nodes: {page_errors}"
    assert result["exportCalls"] == 1


def test_fe_m2_retry_row_reenables_button_clears_metadata_and_render_row_clears_title(page, tmp_path):
    """FE-M2: retryRow must re-enable button on failure, clear stale metadata, and AppView.renderRow must remove empty titles."""
    html = _render_real_desk_html(
        tmp_path,
        text="Das Haus ist gross.",
        tsv_header="\t".join([
            "Quotation",
            "WordSource",
            "WordSourceInflectedForm",
            "WordSourcePOS",
            "WordSourceClassification",
            "WordDestination",
            "SentenceSourceIndex",
            "SentenceSource",
            "SentenceDestination",
            "DeskSelected",
        ]),
        tsv_rows=[
            "\t".join(["Haus", "Haus", "Haus", "NOUN", "A1", "дом", "1", "Das Haus ist gross.", "Дом большой.", "0"]),
        ],
    )
    page_errors = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.set_content(html, wait_until="domcontentloaded")
    page.wait_for_function(
        "typeof window.retryRow === 'function' && window.AppView && typeof window.AppView.renderRow === 'function'"
    )

    result = page.evaluate(
        """async () => {
            const tr = document.querySelector('#lemma-table tbody tr[data-row-id]');
            const rowId = tr.getAttribute('data-row-id');
            const transTd = tr.querySelector('td.col-translation, td[data-col="WordDestination"]');
            const classTd = tr.querySelector('td.col-classification, td[data-col="WordSourceClassification"]');
            const posTd = tr.querySelector('td.col-pos, td[data-col="WordSourcePOS"]');

            transTd.setAttribute('title', 'Stale failure reason');
            transTd.setAttribute('data-provenance', 'failed:old');
            transTd.setAttribute('data-orig-title', 'Stale failure reason');

            const btn = document.createElement('button');
            btn.textContent = 'Retry';
            transTd.appendChild(btn);

            window.fetch = function() {
                return Promise.resolve({
                    ok: false,
                    status: 500,
                    json: () => Promise.resolve({ ok: false, error: 'boom' })
                });
            };

            const retryPromise = window.retryRow(rowId, btn);
            if (retryPromise && typeof retryPromise.then === 'function') {
                await retryPromise;
            }
            await new Promise(r => requestAnimationFrame(r));

            const afterRetry = {
                disabled: btn.disabled,
                titleAttr: transTd.getAttribute('title'),
                provenanceAttr: transTd.getAttribute('data-provenance'),
            };

            if (classTd) classTd.setAttribute('title', 'Old class tooltip');
            if (posTd) posTd.setAttribute('title', 'Old POS tooltip');
            const clsColName = classTd ? classTd.getAttribute('data-col') : 'WordSourceClassification';
            const clsMap = {};
            if (clsColName) clsMap[clsColName] = '';
            window.AppState.rows[rowId] = Object.assign({}, window.AppState.rows[rowId] || {}, {
                classifications: clsMap,
                WordSourcePOS: '',
                pos: '',
            });
            window.AppView.renderRow(rowId);
            return {
                afterRetry,
                classTitleRemoved: classTd ? !classTd.hasAttribute('title') : null,
                posTitleRemoved: posTd ? !posTd.hasAttribute('title') : null,
            };
        }"""
    )

    assert page_errors == [], f"Unexpected page errors: {page_errors}"
    assert result["afterRetry"]["disabled"] is False, "retryRow left button permanently disabled on failure"
    assert result["afterRetry"]["titleAttr"] is None, f"Stale title not cleared: {result['afterRetry']}"
    assert result["afterRetry"]["provenanceAttr"] is None, f"Stale data-provenance not cleared: {result['afterRetry']}"
    assert result["posTitleRemoved"] is True, "AppView.renderRow did not remove stale POS title"
    if result["classTitleRemoved"] is not None:
        assert result["classTitleRemoved"] is True, "AppView.renderRow did not remove stale classification title"


def test_fe_m3_css_imports_skeleton_tokens_compact_parity_and_focused_row_class(page, tmp_path):
    """FE-M3: No duplicate @import in main.css, text skeleton uses font-size-md/1.6em, compact parity, and .focused-row class."""
    main_css = MAIN_CSS.read_text(encoding="utf-8")
    assert '@import url("variables.css")' not in main_css
    assert '@import url("tokens.css")' not in main_css
    assert '@import url("table.css")' not in main_css

    table_css = TABLE_CSS.read_text(encoding="utf-8")
    block_match = re.search(
        r"#source-container\s+\.skeleton-loader,\s*#translation-container\s+\.skeleton-loader\s*\{([^}]+)\}",
        table_css,
        re.DOTALL,
    )
    assert block_match, "Text-container skeleton rule not found in web/css/table.css"
    block = block_match.group(1)
    assert "var(--font-size-md" in block
    assert "height: 1.6em" in block
    assert "min-height: 1.6em" in block
    assert "line-height: 1.6" in block
    assert "height: 21px" not in block
    assert '[data-theme="compact"] #lemma-table .skeleton-loader' in table_css
    assert ".focused-row" in table_css

    app_js = APP_JS.read_text(encoding="utf-8")
    assert "row.style.outline" not in app_js

    html = get_desk_page_html(tmp_path)
    page.set_content(html, wait_until="domcontentloaded")
    page.wait_for_function("document.querySelectorAll('#lemma-table tbody tr').length > 0")

    page.keyboard.press("ArrowDown")
    focus_state = page.evaluate(
        """() => {
            const focused = document.querySelector('#lemma-table tbody tr.focused-row');
            if (!focused) return { hasClass: false };
            const cs = getComputedStyle(focused);
            return {
                hasClass: focused.classList.contains('focused-row'),
                inlineOutline: focused.style.outline,
                computedOutlineStyle: cs.outlineStyle,
            };
        }"""
    )
    assert focus_state["hasClass"] is True, "Keyboard row focus did not apply .focused-row class"
    assert focus_state["inlineOutline"] == "", f"Inline row.style.outline must not be set: {focus_state}"
    assert focus_state["computedOutlineStyle"] != "none", f"Expected CSS outline on .focused-row: {focus_state}"


def test_fe_m4_and_m9_workspace_tabs_dock_class_listener_dedup_and_source_viewer_config(page):
    """FE-M4/FE-M9: Dynamic tab bar gets .kw-workspace-tab-bar, scroll/resize listeners are idempotent, SourceViewer respects __CONFIG__ + strict bool."""
    wt_src = WORKSPACE_TABS_JS.read_text(encoding="utf-8")
    sv_src = SOURCE_VIEWER_JS.read_text(encoding="utf-8")

    page.set_content(
        """<!doctype html><html><body>
        <nav id="workspace-tab-bar" class="kw-tab-bar"></nav>
        <div id="source-container"></div>
        <div id="translation-container"></div>
        <table id="lemma-table"><thead><tr><th>Word</th></tr></thead><tbody></tbody></table>
        </body></html>""",
        wait_until="domcontentloaded",
    )
    wt_result = page.evaluate(
        """(wtSrc) => {
            window.escapeHtml = (s) => String(s || '');
            window.addEvent = (el, ev, fn) => el && el.addEventListener && el.addEventListener(ev, fn);
            window.addClass = (el, cls) => el && el.classList && el.classList.add(cls);
            window.removeClass = (el, cls) => el && el.classList && el.classList.remove(cls);
            window.hasClass = (el, cls) => !!(el && el.classList && el.classList.contains(cls));
            window.TranslationView = { project: () => {} };
            window.applyTextProvenance = () => {};
            window.rebindTableRows = () => {};
            window.rebindTokenSpans = () => {};
            window.buildLcIndex = () => {};
            window.updateBidirectionalHighlights = () => {};
            window.__CONFIG__ = { sentences_mode: { enabled: true, delivery_mode: 'container' } };
            window.AppState = {
                language: 'de',
                bootstrap: { language: 'de', session_zid: '20261209170001' },
                sentenceCards: [
                    { seq_num: 1, sentence_idx: 0, label: '[1]', source_html: 'A. B.', translation_html: '', words: [] },
                    { seq_num: 2, sentence_idx: 1, label: '1', source_html: 'A.', translation_html: '', words: [] },
                ]
            };
            const winResizeAdds = [];
            const origWinAdd = window.addEventListener.bind(window);
            window.addEventListener = function(type, fn, opts) {
                if (type === 'resize') winResizeAdds.push(fn);
                return origWinAdd(type, fn, opts);
            };
            const scrollAdds = [];
            const origProtoAdd = EventTarget.prototype.addEventListener;
            EventTarget.prototype.addEventListener = function(type, fn, opts) {
                if (type === 'scroll' && this && this.id === 'kw-tab-track') scrollAdds.push(fn);
                return origProtoAdd.call(this, type, fn, opts);
            };
            try {
                (new Function(wtSrc))();
                if (window.WorkspaceTabs && typeof window.WorkspaceTabs.init === 'function') {
                    window.WorkspaceTabs.init();
                    window.WorkspaceTabs.init();
                }
            } finally {
                window.addEventListener = origWinAdd;
                EventTarget.prototype.addEventListener = origProtoAdd;
            }
            const dock = document.querySelector('#workspace-tab-bar .kw-tab-dock-top');
            return {
                dockExists: !!dock,
                hasWorkspaceTabBarClass: dock ? dock.classList.contains('kw-workspace-tab-bar') : false,
                resizeCount: winResizeAdds.length,
                scrollCount: scrollAdds.length,
            };
        }""",
        wt_src,
    )
    assert wt_result["dockExists"] is True
    assert wt_result["hasWorkspaceTabBarClass"] is True, f"Dynamic dock missing .kw-workspace-tab-bar: {wt_result}"
    assert wt_result["resizeCount"] == 1, f"Duplicate window resize listeners bound: {wt_result}"
    assert wt_result["scrollCount"] == 1, f"Duplicate track scroll listeners bound: {wt_result}"

    # Verify SourceViewer prioritizes window.__CONFIG__ over AppState.bootstrap.ui_config and parses "false" as false
    page.set_content(
        """<!doctype html><html><body>
        <div id="source-container"><span class="word" data-word="Haus">Haus</span></div>
        </body></html>""",
        wait_until="domcontentloaded",
    )
    sv_result = page.evaluate(
        """(svSrc) => {
            window.__CONFIG__ = { audio_rmb_play: 'false' };
            window.AppState = { bootstrap: { ui_config: { audio_rmb_play: true }, language: 'de' } };
            window.AppStore = { subscribe: () => () => {} };
            let audioTriggered = 0;
            window.playAudio = () => { audioTriggered++; };
            (new Function(svSrc))();
            window.SourceViewer.mount('#source-container');
            const word = document.querySelector('#source-container .word');
            const ev = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, button: 2 });
            word.dispatchEvent(ev);
            return { audioTriggered, defaultPrevented: ev.defaultPrevented };
        }""",
        sv_src,
    )
    assert sv_result["audioTriggered"] == 0, f"SourceViewer treated string 'false' or stale bootstrap as truthy: {sv_result}"


def test_fe_m8_language_modal_uses_textdecoder_and_keeps_modal_open_on_no_error(page, tmp_path):
    """FE-M8: Zero deprecated escape(atob(...)), proper UTF-8 TextDecoder, and onLangNo keeps modal open on HTTP failure."""
    app_js = APP_JS.read_text(encoding="utf-8")
    assert "escape(atob(" not in app_js, "Deprecated escape(atob(...)) must be replaced with TextDecoder"

    mismatch = {
        "is_mismatch": True,
        "detected_language": "de",
        "expected_language": "en",
        "detected_name": "German",
        "expected_name": "English",
        "text": "Das ist ein schönes deutsches Haus.",
        "session_zid": "20260827005722",
    }

    html = get_modal_test_page_html(tmp_path, mismatch_info=mismatch)
    page.set_content(html, wait_until="domcontentloaded")
    expect(page.locator("#kw-lang-modal")).to_be_visible()

    page.evaluate(
        """() => {
            window.__noFetchCount = 0;
            window.fetch = function() {
                window.__noFetchCount++;
                return Promise.resolve({
                    ok: false,
                    status: 500,
                    json: () => Promise.resolve({ ok: false, error: 'Render pipeline failed' })
                });
            };
        }"""
    )
    page.locator("#kw-btn-lang-no").click()
    page.wait_for_function("window.__noFetchCount === 1")
    page.wait_for_function("!document.getElementById('kw-btn-lang-no').disabled")
    assert page.locator("#kw-lang-modal").is_visible(), "onLangNo prematurely hid modal on HTTP 500"

    utf8_html = "<!doctype html><html><body><div id='decoded-check'>Grüße — Привет</div></body></html>"
    html_b64 = base64.b64encode(utf8_html.encode("utf-8")).decode("ascii")
    page.set_content(html, wait_until="domcontentloaded")
    page.evaluate(
        """(b64) => {
            window.__writtenHtml = '';
            document.open = () => {};
            document.write = (s) => { window.__writtenHtml += s; };
            document.close = () => {};
            window.fetch = function(url) {
                if (String(url).includes('/api/v1/set-language')) {
                    return Promise.resolve({
                        ok: true,
                        status: 200,
                        json: () => Promise.resolve({ ok: true, persisted: true, language: 'de', revision: 1 })
                    });
                }
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    json: () => Promise.resolve({ ok: true, html_b64: b64 })
                });
            };
        }""",
        html_b64,
    )
    page.locator("#kw-btn-lang-yes").click()
    page.wait_for_function("window.__writtenHtml.length > 0")
    written = page.evaluate("window.__writtenHtml")
    assert "Grüße — Привет" in written, f"UTF-8 mojibake in decoded html_b64: {written!r}"


def test_fe_m7_and_l6_admin_static_hygiene_contracts():
    """FE-M7 & FE-L6: Static checks for zero empty catches, zero allSessions, guarded DOM/localStorage, sanitized filename, zero inline styles."""
    admin_js = ADMIN_JS.read_text(encoding="utf-8")

    empty_catches = re.findall(r"catch\s*(?:\([^)]*\))?\s*\{\s*\}", admin_js)
    assert empty_catches == [], f"Found {len(empty_catches)} empty catch blocks in assets/admin.js"
    assert "allSessions" not in admin_js, "Unused state.allSessions must be removed from assets/admin.js"
    assert 'style="' not in admin_js, "Inline style=\"...\" attributes must be moved to assets/admin.css classes"
    assert ".style.display" not in admin_js, "Inline .style.display mutations must use .is-hidden class"
    assert ".style.fontSize" not in admin_js, "Inline .style.fontSize mutations must use CSS classes"
    assert re.search(r"try\s*\{[^}]*localStorage\.setItem", admin_js, re.DOTALL), "localStorage.setItem must be guarded in try/catch"
    assert re.search(
        r"getElementById\(['\"]btn-purge-trash['\"]\);\s*if\s*\(", admin_js
    ), "#btn-purge-trash must be null-guarded before addEventListener"
    assert re.search(
        r"getElementById\(['\"]trash-count-badge['\"]\);", admin_js
    ) and "if (badge)" in admin_js


@pytest.mark.parametrize("controller_world", [{"backend": "sqlite", "seed_cache": False}], indirect=True)
def test_fe_m5_m6_m7_admin_runtime_selection_pagination_and_auth_toast_coalescing(admin_contract):
    """FE-M5/FE-M6/FE-M7: Single-row delete prunes selection, out-of-bounds page clamps & reloads, parallel 401s coalesce to 1 toast."""
    page, db = admin_contract

    # --- FE-M5: Single-row delete prunes selectedZids and updates selection UI ---
    page.locator('[data-tab="tab-sessions"]').click()
    expect(page.locator('#sessions-table-body tr[data-zid="20261112080001"]')).to_be_visible()

    page.locator('tr[data-zid="20261112080001"] .session-row-checkbox').click()
    expect(page.locator("#sessions-selected-count")).to_have_text("1 selected")

    page.evaluate("() => { window.showConfirmDialog = () => Promise.resolve(true); }")
    with page.expect_response(lambda r: "/api/v1/admin/sessions/delete" in r.url and r.request.method == "POST"):
        page.locator('tr[data-zid="20261112080001"] .btn-delete-sess').click()

    expect(page.locator('#sessions-table-body tr[data-zid="20261112080001"]')).to_have_count(0)
    assert page.evaluate("window.state.sessionsExplorer.selectedZids.has('20261112080001')") is False
    assert page.evaluate("window.state.sessionsExplorer.selectedZids.size") == 0
    expect(page.locator("#sessions-batch-toolbar")).to_be_hidden()

    # --- FE-M6: Out-of-bounds page > totalPages clamps to Math.max(1, totalPages) and reloads ---
    requests_offsets = []

    def handle_sessions_page(route):
        url = route.request.url
        m = re.search(r"offset=(\d+)", url)
        offset = int(m.group(1)) if m else 0
        requests_offsets.append(offset)
        if offset >= 50:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"sessions": [], "total_count": 1}),
            )
            return
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "sessions": [
                        {
                            "zid": "20261112080002",
                            "slug": "page1-survivor",
                            "source_language": "de",
                            "sentence_count": 1,
                            "word_count": 1,
                            "projects": [],
                        }
                    ],
                    "total_count": 1,
                }
            ),
        )

    page.route(lambda u: "/api/v1/admin/sessions?" in u, handle_sessions_page)
    try:
        page.evaluate("() => { window.state.sessionsExplorer.page = 2; void window.loadSessionsExplorer(true); }")
        expect(page.locator('#sessions-table-body tr[data-zid="20261112080002"]')).to_be_visible()
        assert page.evaluate("window.state.sessionsExplorer.page") == 1
        assert 50 in requests_offsets and 0 in requests_offsets
    finally:
        page.unroute(lambda u: "/api/v1/admin/sessions?" in u)

    # --- FE-M7: Concurrent 401/403 startup requests coalesce into a single auth-error toast ---
    page.route(
        "**/api/v1/admin/test-auth-storm-*",
        lambda route: route.fulfill(status=401, content_type="application/json", body='{"error":"Unauthorized"}'),
    )
    try:
        page.evaluate("document.getElementById('toast-container').innerHTML = ''")
        page.evaluate(
            """async () => {
                await Promise.allSettled([
                    apiFetch('/api/v1/admin/test-auth-storm-1'),
                    apiFetch('/api/v1/admin/test-auth-storm-2'),
                    apiFetch('/api/v1/admin/test-auth-storm-3'),
                    apiFetch('/api/v1/admin/test-auth-storm-4'),
                    apiFetch('/api/v1/admin/test-auth-storm-5'),
                ]);
            }"""
        )
        toast_count = page.locator("#toast-container .toast.error").count()
        assert toast_count == 1, f"Expected 1 coalesced auth error toast, got {toast_count}"
    finally:
        page.unroute("**/api/v1/admin/test-auth-storm-*")


def test_fe_l1_l2_l3_l5_app_js_hygiene_dedup_and_token_transport(page, tmp_path):
    """FE-L1/FE-L2/FE-L3/FE-L5: No shadowed var redeclarations, canonical helpers exposed, unused constant removed, fetch omits body token while sendBeacon keeps it."""
    app_js = APP_JS.read_text(encoding="utf-8")
    lemma_js = LEMMA_TABLE_JS.read_text(encoding="utf-8")

    assert len(re.findall(r"\bvar\s+sourceSpansArray\b", app_js)) == 1
    assert len(re.findall(r"\bvar\s+transSpansArray\b", app_js)) == 1
    assert len(re.findall(r"\bvar\s+isMvpIndexBuilt\b", app_js)) == 1
    assert len(re.findall(r"window\.formatProviderSkeletonLabel\s*=", app_js)) == 1

    assert "window.findSemanticCell = findSemanticCell" in app_js
    assert "window.findSemanticCell" in lemma_js
    assert "window.sanitizeSpokenText = sanitizeSpokenText" in app_js

    assert "WORKER_STALE_THRESHOLD_SECONDS" not in app_js
    assert "/api/v1/tag" in app_js

    html = get_desk_page_html(tmp_path)
    page.set_content(html, wait_until="domcontentloaded")
    page.wait_for_function("typeof window.onSendToAnkiClick === 'function'")

    page.locator("#lemma-table tbody tr[data-row-id]").first.click()
    res = page.evaluate(
        """async () => {
            window.API_TOKEN = 'phase2-secret-token';
            window.__capturedFetches = [];
            window.fetch = function(url, opts) {
                opts = opts || {};
                let body = null;
                try { body = opts.body ? JSON.parse(opts.body) : null; } catch (e) { body = opts.body; }
                window.__capturedFetches.push({ url: String(url), headers: opts.headers || {}, body });
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    json: () => Promise.resolve({ ok: true, status: 'success', revision: 2, exported: 1 })
                });
            };
            await window.onSendToAnkiClick();
            return { fetches: window.__capturedFetches };
        }"""
    )

    save_calls = [f for f in res["fetches"] if "/session/save" in f["url"]]
    export_calls = [f for f in res["fetches"] if "/session/export" in f["url"]]
    assert len(save_calls) >= 1
    assert len(export_calls) >= 1
    for call in save_calls + export_calls:
        headers_lower = {k.lower(): v for k, v in call["headers"].items()}
        assert headers_lower.get("x-api-token"), f"Missing X-API-Token header on {call['url']}"
        assert "token" not in (call["body"] or {}), f"Redundant body token must be omitted on fetch POST {call['url']}: {call['body']}"

    beacon_idx = app_js.index("sendBeacon(")
    beacon_window = app_js[max(0, beacon_idx - 400):beacon_idx + 120]
    assert "token" in beacon_window, "navigator.sendBeacon must retain token in payload"


def test_hydrate_session_resets_watchdog_resolved_and_rearms_skeletons(page):
    """Task 2.1: Dynamic hydrateSession() resets window._kwWatchdogResolved, renders pending text skeletons, and re-arms watchdog."""
    from tests.test_container_watchdog_lifecycle import make_container_html
    from tests.test_ui_interactions import extract_desk_js

    initial_cards = [
        {
            "seq_num": 1,
            "sentence_idx": 0,
            "translated_text": "Done.",
            "words": [
                {
                    "row_id": "0",
                    "token_order": 0,
                    "sentence_idx": 1,
                    "lemma": "Haus",
                    "inflected": "Haus",
                    "translation": "house",
                    "is_pending": False,
                    "row_html": None,
                }
            ],
        },
        {
            "seq_num": 2,
            "sentence_idx": 1,
            "translated_text": "Done.",
            "words": [
                {
                    "row_id": "0",
                    "token_order": 0,
                    "sentence_idx": 1,
                    "lemma": "Haus",
                    "inflected": "Haus",
                    "translation": "house",
                    "is_pending": False,
                    "row_html": None,
                }
            ],
        },
    ]
    page.set_content(make_container_html("20261210083101", cards=initial_cards, dom_trans="Done."))
    page.evaluate(
        """() => {
            window.fetch = function() {
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    json: async () => ({ status: 'success', data: { stage: 'translating', is_finished: false } }),
                    text: async () => ''
                });
            };
        }"""
    )
    page.evaluate(extract_desk_js())

    res = page.evaluate(
        """() => {
            window._kwWatchdogResolved = true;
            window.AppState.isFinished = true;
            const boot = document.getElementById('kardenwort-bootstrap') || (() => {
                const s = document.createElement('script');
                s.id = 'kardenwort-bootstrap';
                s.type = 'application/json';
                document.body.appendChild(s);
                return s;
            })();
            const nextCards = [
                {
                    seq_num: 1,
                    sentence_idx: 0,
                    label: '[1]',
                    source_text: 'Der Baum.',
                    translated_text: '',
                    words: [{ row_id: '0', token_order: 0, sentence_idx: 1, lemma: 'Baum', inflected: 'Baum', translation: '', is_pending: true, pending_provider: 'google', row_html: null }]
                },
                {
                    seq_num: 2,
                    sentence_idx: 1,
                    label: '1',
                    source_text: 'Der Baum.',
                    translated_text: '',
                    words: [{ row_id: '0', token_order: 0, sentence_idx: 1, lemma: 'Baum', inflected: 'Baum', translation: '', is_pending: true, pending_provider: 'google', row_html: null }]
                }
            ];
            boot.textContent = JSON.stringify({
                session_zid: '20261210083102',
                server_enabled: true,
                language: 'de',
                target_language: 'en',
                text_mode: 'multi',
                is_finished: false,
                ui_config: { text_base_provider: 'google', sentences_mode: { enabled: true, delivery_mode: 'container' } },
                sentence_cards: nextCards,
            });
            const tc = document.getElementById('translation-container');
            if (tc) tc.innerHTML = '';
            const origInitWatchdog = window.initWatchdog;
            let watchdogArmedCount = 0;
            window.initWatchdog = function() {
                watchdogArmedCount += 1;
                return origInitWatchdog.apply(this, arguments);
            };
            try {
                window.hydrateSession(false);
                if (window.WorkspaceTabs && window.WorkspaceTabs.updateActiveTabTranslation) {
                    window.WorkspaceTabs.updateActiveTabTranslation();
                }
            } finally {
                window.initWatchdog = origInitWatchdog;
            }
            const resObj = {
                watchdogResolved: window._kwWatchdogResolved,
                watchdogArmedCount,
                hasTransSkeleton: Boolean(document.querySelector('#translation-container .skeleton-loader, #translation-container [data-pending="true"]')),
                pendingCount: window.countPendingSkeletons ? window.countPendingSkeletons() : -1,
            };
            if (window._kwSkeletonPollTimer) clearInterval(window._kwSkeletonPollTimer);
            if (window._kwWatchdogMaxTimer) clearTimeout(window._kwWatchdogMaxTimer);
            if (window.SSEBridge && window.SSEBridge.disconnect) window.SSEBridge.disconnect();
            return resObj;
        }"""
    )
    assert res["watchdogResolved"] is False, f"hydrateSession() did not reset _kwWatchdogResolved: {res}"
    assert res["hasTransSkeleton"] is True, f"hydrateSession() did not render pending text skeletons: {res}"
    assert res["watchdogArmedCount"] >= 1, f"hydrateSession() did not re-arm watchdog: {res}"
    assert res["pendingCount"] > 0, f"Pending skeleton count remained 0 after re-hydration: {res}"


def test_on_lang_yes_keeps_modal_open_on_failure_and_clears_error_on_retry(page, tmp_path):
    """Task 2.2: onLangYes keeps modal open with .kw-lang-modal-error on non-OK/network failure and setLangModalLoading(true) clears prior error on retry."""
    mismatch = {
        "is_mismatch": True,
        "detected_language": "de",
        "expected_language": "en",
        "detected_name": "German",
        "expected_name": "English",
        "text": "Das ist ein deutsches Haus.",
        "session_zid": "20261210083201",
    }
    html = get_modal_test_page_html(tmp_path, mismatch_info=mismatch)
    page.set_content(html, wait_until="domcontentloaded")
    expect(page.locator("#kw-lang-modal")).to_be_visible()

    page.evaluate(
        """() => {
            window.__renderAttempts = 0;
            window.__releaseSecondRender = null;
            window.fetch = function(url) {
                const u = String(url);
                if (u.includes('/api/v1/set-language')) {
                    return Promise.resolve({
                        ok: true,
                        status: 200,
                        json: () => Promise.resolve({ ok: true, persisted: true, language: 'de', revision: 1 })
                    });
                }
                window.__renderAttempts += 1;
                if (window.__renderAttempts === 1) {
                    return Promise.resolve({
                        ok: false,
                        status: 500,
                        json: () => Promise.resolve({ ok: false, error: 'Render pipeline failed on Yes' })
                    });
                }
                return new Promise((resolve) => {
                    window.__releaseSecondRender = () => resolve({
                        ok: true,
                        status: 200,
                        json: () => Promise.resolve({ ok: true, html: '<!doctype html><html><body>ok</body></html>' })
                    });
                });
            };
        }"""
    )

    page.locator("#kw-btn-lang-yes").click()
    page.wait_for_function("window.__renderAttempts === 1 && !document.getElementById('kw-btn-lang-yes').disabled")
    assert page.locator("#kw-lang-modal").is_visible(), "onLangYes prematurely hid modal on HTTP 500"
    err_locator = page.locator("#kw-lang-modal-body .kw-lang-modal-error")
    expect(err_locator).to_be_visible()
    assert "Render pipeline failed on Yes" in err_locator.inner_text()

    # Clicking retry enters setLangModalLoading(true) and must clear the prior .kw-lang-modal-error immediately.
    page.locator("#kw-btn-lang-yes").click()
    page.wait_for_function("document.getElementById('kw-btn-lang-yes').disabled === true")
    assert page.locator("#kw-lang-modal-body .kw-lang-modal-error").count() == 0, (
        "setLangModalLoading(true) did not clear prior .kw-lang-modal-error on retry"
    )


def test_standalone_source_text_flipped_hover_precedence_zero_reflow(page, tmp_path):
    """Task 2.3: .source-text span.word.flipped overrides hover orange/purple/pin highlights without #source-container with 0px reflow."""
    variables_css = (ROOT / "web/css/variables.css").read_text(encoding="utf-8")
    tokens_css = (ROOT / "web/css/tokens.css").read_text(encoding="utf-8")
    doc = f"""<!doctype html>
    <html><head><style>{variables_css}\n{tokens_css}</style></head>
    <body class="theme-dark">
      <div class="source-text">
        <span id="w-ref" class="word flipped">Eins</span>
        <span id="w-orange" class="word highlight-orange-active flipped">Zwei</span>
        <span id="w-purple" class="word highlight-purple-active hl-mvp-pin hl-mvp-pin-0 flipped">Drei</span>
        <span id="w-tail" class="word">Vier</span>
      </div>
    </body></html>"""
    page.set_viewport_size({"width": 800, "height": 400})
    page.set_content(doc, wait_until="domcontentloaded")

    before_rects = page.evaluate(
        """() => Array.from(document.querySelectorAll('.source-text span.word')).map(el => {
            const r = el.getBoundingClientRect();
            return [r.x, r.y, r.width, r.height];
        })"""
    )
    expected = page.evaluate(
        """() => {
            const cs = getComputedStyle(document.getElementById('w-ref'));
            return { bg: cs.backgroundColor, color: cs.color, boxShadow: cs.boxShadow };
        }"""
    )

    page.locator("#w-orange").hover()
    orange_hover = page.evaluate(
        """() => {
            const cs = getComputedStyle(document.getElementById('w-orange'));
            return { bg: cs.backgroundColor, color: cs.color, boxShadow: cs.boxShadow };
        }"""
    )
    assert orange_hover == expected, (
        f"Standalone .source-text orange hover beat .flipped: actual={orange_hover} expected={expected}"
    )

    page.locator("#w-purple").hover()
    purple_hover = page.evaluate(
        """() => {
            const cs = getComputedStyle(document.getElementById('w-purple'));
            return { bg: cs.backgroundColor, color: cs.color, boxShadow: cs.boxShadow };
        }"""
    )
    assert purple_hover == expected, (
        f"Standalone .source-text purple/pin hover beat .flipped: actual={purple_hover} expected={expected}"
    )

    after_rects = page.evaluate(
        """() => Array.from(document.querySelectorAll('.source-text span.word')).map(el => {
            const r = el.getBoundingClientRect();
            return [r.x, r.y, r.width, r.height];
        })"""
    )
    for idx, (before, after) in enumerate(zip(before_rects, after_rects)):
        for axis, (b_val, a_val) in enumerate(zip(before, after)):
            assert abs(a_val - b_val) < 0.01, f"Token {idx} shifted on axis {axis}: {b_val} -> {a_val}"

    # Hand Tool mode must still clear highlights in standalone .source-text container.
    hand_tool = page.evaluate(
        """() => {
            document.body.classList.add('text-selection-mode-active');
            const cs = getComputedStyle(document.getElementById('w-orange'));
            const out = { bg: cs.backgroundColor, shadow: cs.boxShadow };
            document.body.classList.remove('text-selection-mode-active');
            return out;
        }"""
    )
    assert hand_tool["bg"] in ("rgba(0, 0, 0, 0)", "transparent")
    assert hand_tool["shadow"] == "none"


def test_sse_electing_flush_guard_and_single_fetch_become_leader(page, tmp_path, running_controller):
    """Task 2.4: proxy.flushEarlyMessages() no-ops while electing, and becomeLeader() with pendingReconnect.force opens a single fetch with zero aborted fetch."""
    from tests.test_frontend_sse_lifecycle_contracts import _serve_minimal_sse_harness

    url, _server, _adapter = running_controller
    _serve_minimal_sse_harness(page, url)

    res = page.evaluate(
        """([baseUrl]) => {
            let resolveLock;
            let busInstance = null;
            const OrigBC = window.BroadcastChannel;
            window.BroadcastChannel = function(name) {
                const ch = new OrigBC(name);
                busInstance = ch;
                return ch;
            };
            navigator.locks.request = function(_name, _opts, cb) {
                return new Promise((resolve) => {
                    resolveLock = () => resolve(cb({ name: 'test-lock' }));
                });
            };
            const fetchLog = [];
            window.fetch = function(u, opts) {
                const entry = { url: String(u), aborted: false };
                if (opts && opts.signal) {
                    opts.signal.addEventListener('abort', () => { entry.aborted = true; });
                }
                fetchLog.push(entry);
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    headers: new Headers({'Content-Type': 'text/event-stream'}),
                    body: {
                        getReader() {
                            return {
                                read() { return new Promise(() => {}); },
                                cancel() { return Promise.resolve(); }
                            };
                        }
                    }
                });
            };

            const proxy = window.SSEBridge.connect('20261210083301', baseUrl, 'tok-leader');
            const roleBefore = proxy.getRole();
            if (busInstance && typeof busInstance.onmessage === 'function') {
                busInstance.onmessage({
                    data: { type: 'subscribe', tabId: 'early-f1', sessionZid: '20261210083399' }
                });
            }
            // Must no-op while role === 'electing' (must NOT discard early messages).
            proxy.flushEarlyMessages();
            proxy.reconnectNow(true);
            const pendingBefore = proxy.pendingReconnect;

            // Now grant Web Lock -> becomeLeader() runs.
            resolveLock();

            return Promise.resolve().then(() => Promise.resolve()).then(() => {
                const out = {
                    roleBefore,
                    roleAfter: proxy.getRole(),
                    pendingBefore,
                    pendingAfter: proxy.pendingReconnect,
                    recoveryMode: proxy.recoveryMode,
                    fetchCount: fetchLog.length,
                    fetchUrls: fetchLog.map(f => f.url),
                    abortedCount: fetchLog.filter(f => f.aborted).length,
                };
                window.SSEBridge.disconnect();
                return out;
            });
        }""",
        [url],
    )
    assert res["roleBefore"] == "electing"
    assert res["roleAfter"] == "leader"
    assert res["pendingBefore"] == {"force": True}
    assert res["pendingAfter"] is None
    assert res["recoveryMode"] == "committed"
    assert res["fetchCount"] == 1, f"becomeLeader() started redundant fetches instead of 1: {res}"
    assert res["abortedCount"] == 0, f"becomeLeader() aborted an initial fetch: {res}"
    assert "20261210083399" in res["fetchUrls"][0], (
        f"flushEarlyMessages() during electing discarded queued subscriber before leader promotion: {res}"
    )


@pytest.mark.parametrize("controller_world", [{"backend": "sqlite", "seed_cache": False}], indirect=True)
def test_admin_auth_toast_recovers_after_dismissal_and_user_action(admin_contract):
    """Task 2.5: Admin authErrorToastShown resets after toast dismissal and on subsequent user-initiated actions."""
    page, _db = admin_contract

    page.route(
        "**/api/v1/admin/test-auth-recover-*",
        lambda route: route.fulfill(status=403, content_type="application/json", body='{"error":"Forbidden"}'),
    )
    page.route(
        "**/api/v1/admin/projects",
        lambda route: route.fulfill(status=403, content_type="application/json", body='{"error":"Forbidden"}'),
    )
    try:
        page.evaluate("document.getElementById('toast-container').innerHTML = ''")
        page.evaluate(
            """async () => {
                await Promise.allSettled([
                    apiFetch('/api/v1/admin/test-auth-recover-1'),
                    apiFetch('/api/v1/admin/test-auth-recover-2'),
                    apiFetch('/api/v1/admin/test-auth-recover-3'),
                ]);
            }"""
        )
        assert page.locator("#toast-container .toast.error").count() == 1

        # Click the auth toast to dismiss it -> next unauthenticated action must surface a fresh toast.
        page.locator("#toast-container .toast.error").first.click()
        assert page.locator("#toast-container .toast.error").count() == 0

        page.evaluate(
            """async () => {
                await Promise.allSettled([apiFetch('/api/v1/admin/test-auth-recover-4')]);
            }"""
        )
        assert page.locator("#toast-container .toast.error").count() == 1, (
            "Auth error toast did not resurface after dismissal"
        )

        # User-initiated button click while a previous toast is visible must also allow a fresh auth error toast.
        with page.expect_response(lambda r: "/api/v1/admin/projects" in r.url):
            page.locator("#btn-refresh-tree").click()
        expect(page.locator("#toast-container .toast.error")).to_have_count(2)
    finally:
        page.unroute("**/api/v1/admin/test-auth-recover-*")
        page.unroute("**/api/v1/admin/projects")
