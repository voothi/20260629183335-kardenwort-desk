import json
from pathlib import Path
import kardenwort_desk
from tests.render_test_support import seed_render_tsv, seed_render_rows
from tests.controller_test_support import controller_world
from tests.toolbar_test_support import with_translation_skeleton, controlled_event_stream_script, component_configuration, component_page as page


def get_desk_page_html(tmp_path, theme="dark", zid="20260826214953", seq_num=None, backend='sqlite'):
    config, resolved_paths, goldendict, wordfill = kardenwort_desk.load_config()
    config.set('storage','backend',backend)
    resolved_paths['storage_backend'] = backend
    tsv_file = tmp_path / f"{zid}-test.de.tsv"
    tsv_content = (
        "# comment\n"
        "Quotation\tWordSource\tWordDestination\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\tDeskSelected\n"
        "Haus\tHaus\tдом\t1\tDas Haus\tДом\t\n"
        "Baum\tBaum\tдерево\t1\tDas Haus\tДом\t\n"
    )
    tsv_file.write_text(tsv_content, encoding="utf-8")
    if backend == 'sqlite':
        seed_render_tsv(config,resolved_paths,tsv_file,zid,"Das Haus und der Baum","de")

    html = kardenwort_desk.run_render_flow(
        text="Das Haus und der Baum",
        language="de",
        zid=zid,
        text_mode="single",
        config=config,
        resolved_paths=resolved_paths,
        theme=theme,
        tsv_path=zid if backend == 'sqlite' else str(tsv_file),
        seq_num=seq_num,
        spawn_children=False
    )
    token = config.get('server','api_key',fallback='')
    return html.replace('<head>', '<head><script>window.API_TOKEN='+json.dumps(token)+';</script>')

def inject_mock_fetch(html):
    mock_script = """<script>
window.__fetches = [];
window.__reloads = 0;
window.onSessionReload = function() {
    window.__reloads = (window.__reloads || 0) + 1;
};
if (window.location) {
    try {
        window.location.reload = function() {
            window.__reloads = (window.__reloads || 0) + 1;
        };
    } catch(e) {}
}
window.fetch = async function(url, options) {
    if (url === '/api/v1/audio/synthesize' || url === '/session/play') {
        window.__audioFetches = window.__audioFetches || [];
        var audioBody = (options && options.body) ? JSON.parse(options.body) : {};
        window.__audioFetches.push({ url: url, options: options, body: audioBody });
        return {
            ok: true,
            status: 200,
            json: async () => ({ ok: true, status: 'playing' })
        };
    }
    var bodyObj = (options && options.body) ? JSON.parse(options.body) : {};
    window.__fetches.push({ url: url, options: options, body: bodyObj });
    if (url === '/session/save') {
        return {
            ok: true,
            status: 200,
            json: async () => ({ ok: true, status: 'success' })
        };
    }
    if (url === '/session/reword') {
        return {
            ok: true,
            status: 200,
            json: async () => ({
                ok: true,
                status: 'success',
                reprocess_started: true,
                rows: {
                    0: {
                        lemma: 'Haus',
                        inflected: 'Haus',
                        trans: 'новое_здание_reworded',
                        ipa: '/haʊs/',
                        morph: '<b>N</b>; Nom, Sg',
                        pos: 'n.',
                        gender: 'n',
                        token_order: '0',
                        sentence_idx: '1',
                        provenance: 'live:intellifiller'
                    }
                },
                row_provenances: {
                    0: 'live:intellifiller',
                    '0': 'live:intellifiller'
                }
            })
        };
    }
    if (url === '/session/retext') {
        return {
            ok: true,
            status: 200,
            json: async () => ({
                ok: true,
                status: 'success',
                retext_started: true,
                translatedText: '<div>Переведенный текст обновлен</div>',
                sentences: {
                    1: 'Переведенный текст обновлен'
                },
                rows: {
                    0: {
                        lemma: 'Haus',
                        inflected: 'Haus',
                        trans: 'дом',
                        ipa: '/haʊs/',
                        morph: '<b>N</b>; Nom, Sg',
                        token_order: '0',
                        sentence_idx: '1'
                    }
                }
            })
        };
    }
    if (url.indexOf('/session/status') !== -1) {
        if (window.__failStatus) {
            throw new Error("Network connection lost");
        }
        return {
            ok: true,
            status: 200,
            json: async () => ({
                ok: true,
                status: 'success',
                rows: {
                    0: {
                        lemma: 'Haus',
                        inflected: 'Haus',
                        trans: 'дом_status_updated',
                        ipa: '/haʊs/',
                        morph: '<b>N</b>; Nom, Sg',
                        token_order: '0',
                        sentence_idx: '1'
                    }
                }
            })
        };
    }
    if (url === '/session/export') {
        return { ok: true, status: 200, json: async () => ({ ok: true, status: 'success', import_complete: true,
            delivery_state: 'import_complete', exported_count: bodyObj.row_ids.length }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
};
</script>"""
    return html.replace("<head>", f"<head>\n{mock_script}")

def test_toolbar_markup_and_styles_rendered(tmp_path):
    html = get_desk_page_html(tmp_path, theme="dark")
    assert 'class="kw-action-toolbar"' in html
    assert '>Save (Ctrl+S)</button>' in html
    assert '>Update</button>' in html
    assert '>Re-text</button>' in html
    assert '>Re-word</button>' in html
    assert '>Send to Anki</button>' in html
    assert '>Hand Tool</button>' in html
    assert '>Delete</button>' in html
    assert 'id="kw-toast-container"' in html
    assert 'min-width: 110px;' in html
    assert 'height: 28px;' in html
    assert 'padding: 4px 12px;' in html
    assert 'padding-bottom: 70px;' in html
    assert 'var(--toolbar-bg, #161b22)' in html
    assert 'background: #30363d;' in html
    assert 'kw-seq-badge' not in html
    assert '.kw-toast' in html
    assert 'word-break: break-word;' in html
    assert '.kw-toast-success' in html
    assert '.kw-toast-warning' in html
    assert '.kw-toast-error' in html
    assert '.kw-toast-info' in html
    # Utilitarian neutral styles - no saturated blue or red in toolbar/modal buttons
    assert '#1f6feb' not in html
    # Modal unified geometry
    assert '.kw-modal-box {' in html
    assert 'min-width: 84px;' in html
    assert 'padding: 4px 14px;' in html
    # Ensure no emojis in toolbar buttons
    for emoji in ['💾', '🔄', '📝', '🔤', '📦', '✋', '🗑️']:
        assert emoji not in html

def test_toolbar_across_themes(tmp_path):
    for idx, theme in enumerate(["dark", "light", "white"]):
        zid = f"2026082621495{idx}"
        html = get_desk_page_html(tmp_path, theme=theme, zid=zid)
        assert f'theme-{theme}' in html
        assert 'id="kw-action-toolbar"' in html
        assert 'id="kw-toast-container"' in html
        assert 'kw-seq-badge' not in html
        if theme in ("light", "white"):
            assert 'background: #ffffff;' in html
            assert 'background: #eaeef2;' in html
        else:
            assert 'var(--toolbar-bg, #161b22)' in html
            assert 'background: #30363d;' in html

def test_save_button_dirty_state_and_rest_dispatch(page, tmp_path):
    html = inject_mock_fetch(get_desk_page_html(tmp_path))
    page.set_content(html)

    # Check save button is initially disabled
    save_btn = page.locator("#kw-btn-save")
    assert save_btn.is_disabled()

    # Edit cell to trigger dirty state
    cell = page.locator("tr[data-row-id='0'] td[data-col='WordDestination']")
    cell.dblclick()
    edit_input = cell.locator("input")
    edit_input.fill("новое_здание")
    page.keyboard.press("Enter")

    # Now Save button should be enabled
    assert not save_btn.is_disabled()
    assert page.evaluate("window.isDirty()") is True

    # Click save button
    save_btn.click()
    page.wait_for_function('window.__fetches.length === 1')

    # Verify fetch payload
    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 1
    assert fetches[0]["url"] == "/session/save"
    assert fetches[0]["body"]["session_zid"] == "20260826214953"
    assert len(fetches[0]["body"]["deltas"]) >= 1

    # Verify clean state restored and toast shown
    assert save_btn.is_disabled()
    assert page.evaluate("window.isDirty()") is False
    toast = page.locator(".kw-toast-success")
    assert toast.is_visible()
    assert "Edits saved successfully" in toast.inner_text()

def test_reword_and_retext_rest_dispatch(page, tmp_path):
    html = inject_mock_fetch(get_desk_page_html(tmp_path))
    page.set_content(html)

    # 1. Click Re-word without selection -> warning toast, no fetch, no reload
    reword_btn = page.locator("#kw-btn-reword")
    reword_btn.click()
    page.wait_for_function("document.querySelector('.kw-toast-warning') !== null")
    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 0
    assert page.evaluate("window.__reloads") == 0
    toast_warn = page.locator(".kw-toast-warning")
    assert toast_warn.is_visible()
    assert "Please select rows to re-word." in toast_warn.inner_text()

    # 2. Select row 0 and click Re-word -> dispatches /session/reword and updates cell in-place
    row0 = page.locator("tr[data-row-id='0']")
    row0.click()
    reword_btn.click()
    page.wait_for_function('window.__fetches.length === 2 && document.querySelector("tr[data-row-id=\'0\'] td.col-translation").textContent.includes(\'_reworded\')')
    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 2
    assert fetches[0]["url"] == "/session/save"
    assert all(d["column"] == "DeskSelected" for d in fetches[0]["body"]["deltas"])
    assert fetches[1]["url"] == "/session/reword"
    assert fetches[1]["body"]["row_ids"] == [0]
    assert fetches[1]["body"]["session_zid"] == "20260826214953"
    assert page.evaluate("window.__reloads") == 0
    cell_trans = page.locator("tr[data-row-id='0'] td[data-col='WordDestination']")
    assert "новое_здание_reworded" in cell_trans.inner_text()
    assert cell_trans.get_attribute("data-provenance") == "live:intellifiller"
    assert cell_trans.get_attribute("title") == "новое_здание_reworded (Translated via IntelliFiller (AI))"
    scroll_div = page.locator("tr[data-row-id='0'] td[data-col='WordDestination'] .scrollable-cell")
    assert scroll_div.get_attribute("data-provenance") == "live:intellifiller"
    assert scroll_div.get_attribute("title") == "новое_здание_reworded (Translated via IntelliFiller (AI))"
    cell_pos = page.locator("tr[data-row-id='0'] td.col-pos")
    assert cell_pos.inner_text() == "n."
    cell_gender = page.locator("tr[data-row-id='0'] td.col-gender")
    assert '<span class="kw-gender kw-gender-n">n</span>' in cell_gender.inner_html()

    # 3. Click Re-text -> dispatches /session/retext and in-place updates translation container without reload
    retext_btn = page.locator("#kw-btn-retext")
    retext_btn.click()
    page.wait_for_function("window.__fetches.length === 3 && !document.getElementById('kw-btn-retext').disabled")
    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 3
    assert fetches[2]["url"] == "/session/retext"
    assert fetches[2]["body"]["session_zid"] == "20260826214953"
    assert page.evaluate("window.__reloads") == 0
    trans_container = page.locator("#translation-container")
    assert "Переведенный текст обновлен" in trans_container.inner_text()

    # 4. Click Update -> dispatches /session/status and in-place updates without reload
    update_btn = page.locator("#kw-btn-update")
    update_btn.click()
    page.wait_for_function("window.__fetches.length === 4 && !document.getElementById('kw-btn-update').disabled")
    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 4
    assert "/session/status" in fetches[3]["url"]
    assert page.evaluate("window.__reloads") == 0
    assert "дом_status_updated" in cell_trans.inner_text()

def test_send_to_anki_rest_dispatch(page, tmp_path):
    html = inject_mock_fetch(get_desk_page_html(tmp_path))
    page.set_content(html)

    export_btn = page.locator("#kw-btn-export")

    # 1. No selection -> warning toast
    export_btn.click()
    page.wait_for_function("document.querySelector('.kw-toast-warning') !== null")
    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 0
    toast_warn = page.locator(".kw-toast-warning")
    assert toast_warn.is_visible()
    assert "Please select rows to export." in toast_warn.inner_text()

    # 2. Select rows 0 and 1 -> dispatches /session/export
    page.locator("tr[data-row-id='0']").click()
    page.locator("tr[data-row-id='1']").click(modifiers=["Control"])
    export_btn.click()
    page.wait_for_function("window.__fetches.length === 2 && !document.getElementById('kw-btn-export').disabled")

    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 2
    assert fetches[0]["url"] == "/session/save"
    assert fetches[1]["url"] == "/session/export"
    assert sorted(fetches[1]["body"]["row_ids"]) == [0, 1]
    assert fetches[1]["body"]["session_zid"] == "20260826214953"

    toast_success = page.locator(".kw-toast-success")
    assert toast_success.is_visible()
    assert "2 cards exported to Anki" in toast_success.inner_text()

def test_hand_tool_and_delete_and_shortcuts(page, tmp_path):
    html = get_desk_page_html(tmp_path)
    page.set_content(html)

    # 1. Hand tool toggle
    hand_btn = page.locator("#kw-btn-hand-tool")
    assert not page.evaluate("document.body.classList.contains('text-selection-mode-active')")
    hand_btn.click()
    assert page.evaluate("document.body.classList.contains('text-selection-mode-active')")
    assert "active" in hand_btn.get_attribute("class")

    hand_btn.click()
    assert not page.evaluate("document.body.classList.contains('text-selection-mode-active')")
    assert "active" not in hand_btn.get_attribute("class")

    # 2. Delete selected rows via Delete button & keyboard
    row0 = page.locator("tr[data-row-id='0']")
    row0.click()
    assert page.evaluate("window.isDirty()") is True
    delete_btn = page.locator("#kw-btn-delete")
    delete_btn.click()
    assert not row0.is_visible()
    assert [d["column"] for d in json.loads(page.evaluate("window.getDeltas()"))] == ["_delete"]
    assert page.evaluate("window.isDirty()") is True

    # 3. Ctrl+Z undo restores row and pre-deletion selection without residual _delete delta
    page.keyboard.press("Control+z")
    assert row0.is_visible()
    assert row0.get_attribute("data-selected") == "1"
    assert page.evaluate("window.getSelectedRowsArray()") == [0]
    assert [d["column"] for d in json.loads(page.evaluate("window.getDeltas()"))] == ["DeskSelected"]
    assert page.evaluate("window.isDirty()") is True

    # 4. Delete key deletes the restored selected row again
    page.keyboard.press("Delete")
    assert not row0.is_visible()
    assert [d["column"] for d in json.loads(page.evaluate("window.getDeltas()"))] == ["_delete"]
    assert page.evaluate("window.isDirty()") is True

    # 5. Undoing delete and toggling off the uncommitted selection returns clean state
    page.keyboard.press("Control+z")
    assert row0.is_visible()
    assert row0.get_attribute("data-selected") == "1"
    row0.click()
    assert row0.get_attribute("data-selected") == "0"
    assert json.loads(page.evaluate("window.getDeltas()")) == []
    assert page.evaluate("window.isDirty()") is False


def test_window_sequence_branding_in_web_view(page, tmp_path):
    # 1. Test with seq_num = 1 (Master window) - clean title, favicon #1, no toolbar badge element
    html_seq1 = get_desk_page_html(tmp_path, zid="20260826235951", seq_num=1)
    page.set_content(html_seq1)
    assert page.title() == "Kardenwort - de (single) - 20260826235951 - Ready"
    favicon = page.locator("link[rel='icon']")
    assert favicon.get_attribute("href") == "/assets/numbers/1.ico"
    assert page.locator("#kw-seq-badge").count() == 0

    # 2. Test with seq_num = 3 (Child window) - clean title, favicon #3, no toolbar badge element
    html_seq3 = get_desk_page_html(tmp_path, zid="20260826235953", seq_num=3)
    page.set_content(html_seq3)
    assert page.title() == "Kardenwort - de (single) - 20260826235953 - Ready"
    assert page.locator("link[rel='icon']").get_attribute("href") == "/assets/numbers/3.ico"
    assert page.locator("#kw-seq-badge").count() == 0

    # 3. Test without seq_num (Default fallback)
    html_default = get_desk_page_html(tmp_path, zid="20260826235950", seq_num=None)
    page.set_content(html_default)
    assert page.title() == "Kardenwort - de (single) - 20260826235950 - Ready"
    assert page.locator("link[rel='icon']").get_attribute("href") == "/assets/numbers/1.ico"
    assert page.locator("#kw-seq-badge").count() == 0

def test_ahk_host_toolbar_suppression(page, tmp_path):
    # 1. Standard web browser mode: toolbar is visible, kw-ahk-native-host is absent
    html = get_desk_page_html(tmp_path, zid="20260826235955", seq_num=1)
    page.set_content(html)
    assert not page.evaluate("document.body.classList.contains('kw-ahk-native-host')")
    assert page.locator("#kw-action-toolbar").is_visible()

    # 2. AutoHotkey ActiveX host mode (window.ahkCall present): toolbar remains visible, host class added
    mock_ahk_script = "<script>window.ahkCall = function(cmd, arg) {};</script>"
    html_ahk = html.replace("<head>", f"<head>\n{mock_ahk_script}")
    page.set_content(html_ahk)
    assert page.evaluate("document.body.classList.contains('kw-ahk-native-host')")
    assert page.locator("#kw-action-toolbar").is_visible()

    # 3. AutoHotkey external host mode (window.external.ahkCall present): toolbar remains visible
    mock_ext_script = "<script>window.external = { ahkCall: function(cmd, arg) {} };</script>"
    html_ext = html.replace("<head>", f"<head>\n{mock_ext_script}")
    page.set_content(html_ext)
    assert page.evaluate("document.body.classList.contains('kw-ahk-native-host')")
    assert page.locator("#kw-action-toolbar").is_visible()

def test_mshtml_activex_environment_without_fetch(page, tmp_path):
    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    # Simulate MSHTML/Trident environment: document.documentMode = 11, window.ActiveXObject defined, window.fetch deleted
    mock_mshtml_env = """<script>
document.documentMode = 11;
window.ActiveXObject = function() {};
delete window.fetch;
delete window.EventSource;
</script>"""
    html = get_desk_page_html(tmp_path, zid="20260827003912", seq_num=2, backend='tsv')
    html_mshtml = html.replace("<head>", f"<head>\n{mock_mshtml_env}")

    page.set_content(html_mshtml)

    # Verify no unhandled JavaScript errors during load/watchdog setup
    assert len(page_errors) == 0

    # Verify toolbar is visible and kw-ahk-native-host class is present
    assert page.evaluate("document.body.classList.contains('kw-ahk-native-host')")
    assert page.locator("#kw-action-toolbar").is_visible()

    # Verify action handlers execute safely with fallback toasts without throwing script errors
    page.evaluate("window.onSaveClick && window.onSaveClick()")
    page.evaluate("window.onRetextClick && window.onRetextClick()")
    page.evaluate("window.onRewordClick && window.onRewordClick()")
    page.evaluate("window.onSendToAnkiClick && window.onSendToAnkiClick()")

    assert len(page_errors) == 0


def test_toolbar_api_token_propagation(page, tmp_path):
    html = inject_mock_fetch(get_desk_page_html(tmp_path))
    # Inject window.API_TOKEN
    token_script = "<script>window.API_TOKEN = 'secret-test-token-42';</script>"
    html_with_token = html.replace("<head>", f"<head>\n{token_script}")
    page.set_content(html_with_token)

    # Verify getApiToken() resolves the token
    resolved_tok = page.evaluate("window.getApiToken()")
    assert resolved_tok == "secret-test-token-42"

    # 1. Test Save
    cell = page.locator("tr[data-row-id='0'] td[data-col='WordDestination']")
    cell.dblclick()
    edit_input = cell.locator("input")
    edit_input.fill("новое_здание")
    page.keyboard.press("Enter")

    save_btn = page.locator("#kw-btn-save")
    save_btn.click()
    page.wait_for_function('window.__fetches.length === 1')

    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 1
    assert fetches[0]["url"] == "/session/save"
    assert fetches[0]["options"]["headers"]["X-API-Token"] == "secret-test-token-42"
    assert fetches[0]["body"]["token"] == "secret-test-token-42"

    # 2. Test Retext
    retext_btn = page.locator("#kw-btn-retext")
    retext_btn.click()
    page.wait_for_function("window.__fetches.length === 2 && !document.getElementById('kw-btn-retext').disabled")

    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 2
    assert fetches[1]["url"] == "/session/retext"
    assert fetches[1]["options"]["headers"]["X-API-Token"] == "secret-test-token-42"
    assert fetches[1]["body"]["token"] == "secret-test-token-42"

    # 3. Test Reword
    page.locator("tr[data-row-id='0']").click()
    reword_btn = page.locator("#kw-btn-reword")
    reword_btn.click()
    page.wait_for_function("window.__fetches.length === 4 && !document.getElementById('kw-btn-reword').disabled")

    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 4
    assert fetches[2]["url"] == "/session/save"
    assert fetches[2]["options"]["headers"]["X-API-Token"] == "secret-test-token-42"
    assert fetches[3]["url"] == "/session/reword"
    assert fetches[3]["options"]["headers"]["X-API-Token"] == "secret-test-token-42"
    assert fetches[3]["body"]["token"] == "secret-test-token-42"

    # 4. Test Export
    export_btn = page.locator("#kw-btn-export")
    export_btn.click()
    page.wait_for_function("window.__fetches.length === 5 && !document.getElementById('kw-btn-export').disabled")

    fetches = page.evaluate("window.__fetches")
    assert len(fetches) == 5
    assert fetches[4]["url"] == "/session/export"
    assert fetches[4]["options"]["headers"]["X-API-Token"] == "secret-test-token-42"
    assert fetches[4]["body"]["token"] == "secret-test-token-42"

def test_toolbar_button_loading_states(page, tmp_path):
    # Inject a delayed mock fetch to observe in-flight loading text & disabled state
    delayed_fetch_script = """<script>
window.__fetchResolve = null;
window.fetch = function(url, options) {
    return new Promise(function(resolve) {
        window.__fetchResolve = function(data) {
            resolve({
                ok: true,
                status: 200,
                json: async () => data
            });
        };
    });
};
</script>"""
    html = get_desk_page_html(tmp_path)
    html = html.replace("<head>", f"<head>\n{delayed_fetch_script}")
    page.set_content(html)

    # 1. Test Reword button loading transition
    page.locator("tr[data-row-id='0']").click()
    reword_btn = page.locator("#kw-btn-reword")
    assert reword_btn.inner_text() == "Re-word"
    assert not reword_btn.is_disabled()

    reword_btn.click()
    page.wait_for_function("window.__fetchResolve !== null")
    page.evaluate("window.__fetchResolve({ok:true,status:'success'})")
    page.wait_for_function("document.getElementById('kw-btn-reword').disabled")
    assert reword_btn.inner_text() == "Rewording..."
    assert reword_btn.is_disabled()

    # Resolve fetch
    page.evaluate("window.__fetchResolve({ ok: true, status: 'success', rows: {} })")
    page.wait_for_function("document.getElementById('kw-btn-reword').textContent === 'Re-word' && !document.getElementById('kw-btn-reword').disabled")
    assert reword_btn.inner_text() == "Re-word"
    assert not reword_btn.is_disabled()

    # 2. Test Retext button loading transition
    retext_btn = page.locator("#kw-btn-retext")
    assert retext_btn.inner_text() == "Re-text"
    retext_btn.click()
    page.wait_for_function("document.getElementById('kw-btn-retext').textContent === 'Retexting...' && document.getElementById('kw-btn-retext').disabled")
    assert retext_btn.inner_text() == "Retexting..."
    assert retext_btn.is_disabled()

    page.evaluate("window.__fetchResolve({ ok: true, status: 'success' })")
    page.wait_for_function("document.getElementById('kw-btn-retext').textContent === 'Re-text' && !document.getElementById('kw-btn-retext').disabled")
    assert retext_btn.inner_text() == "Re-text"
    assert not retext_btn.is_disabled()

    # 3. Test Save button loading transition
    cell = page.locator("tr[data-row-id='0'] td[data-col='WordDestination']")
    cell.dblclick()
    cell.locator("input").fill("neues_wort")
    page.keyboard.press("Enter")

    save_btn = page.locator("#kw-btn-save")
    assert not save_btn.is_disabled()
    save_btn.click()
    page.wait_for_function("document.getElementById('kw-btn-save').textContent === 'Saving...' && document.getElementById('kw-btn-save').disabled")
    assert save_btn.inner_text() == "Saving..."
    assert save_btn.is_disabled()

    page.evaluate("window.__fetchResolve({ ok: true, status: 'success' })")
    page.wait_for_function("document.getElementById('kw-btn-save').textContent === 'Save (Ctrl+S)' && document.getElementById('kw-btn-save').disabled")
    assert save_btn.inner_text() == "Save (Ctrl+S)"
    assert save_btn.is_disabled()  # Clean state after successful save

def test_toolbar_error_trace_toast_and_state_recovery(page, tmp_path):
    # Inject mock fetch returning rich error payloads
    error_fetch_script = """<script>
window.__errorPayload = null;
window.fetch = async function(url, options) {
    if (url === "/session/save") return {ok:true,status:200,json:async()=>({ok:true})};
    return {
        ok: false,
        status: 500,
        json: async () => window.__errorPayload || {
            ok: false,
            status: 'error',
            error: 'Backend engine failure',
            trace_id: 'tr-test-8899',
            error_trace: 'Traceback (most recent call last):\\n  File "worker.py", line 42\\nException: Backend engine failure'
        }
    };
};
</script>"""
    html = get_desk_page_html(tmp_path)
    html = html.replace("<head>", f"<head>\n{error_fetch_script}")
    page.set_content(html)

    # 1. Trigger Re-word failure and verify error trace toast and button recovery
    page.locator("tr[data-row-id='0']").click()
    reword_btn = page.locator("#kw-btn-reword")
    reword_btn.click()
    page.wait_for_function("document.querySelector('.kw-toast-error') !== null && !document.getElementById('kw-btn-reword').disabled")

    # Button must be restored to enabled state
    assert reword_btn.inner_text() == "Re-word"
    assert not reword_btn.is_disabled()

    # Toast must display message and trace_id
    err_toast = page.locator(".kw-toast-error")
    assert err_toast.is_visible()
    toast_text = err_toast.inner_text()
    assert "Backend engine failure" in toast_text
    assert "[Trace: tr-test-8899]" in toast_text

    # Clicking toast should dismiss it
    err_toast.click()
    page.wait_for_function("document.querySelector('.kw-toast-error') === null")
    assert page.locator(".kw-toast-error").count() == 0


def test_eventsource_auto_closure_on_finished_event(page, tmp_path):
    mock_sse_script = controlled_event_stream_script()
    html = get_desk_page_html(tmp_path)
    html_with_skeleton = with_translation_skeleton(html)
    html_with_skeleton = html_with_skeleton.replace("<head>", f"<head>\n{mock_sse_script}")
    page.set_content(html_with_skeleton)

    page.wait_for_function("window.__sseInstances.length === 1 && window.SSEBridge.getActiveSource().readyState === 1")

    # Verify single shared SSEBridge EventSource was created and is active
    instances = page.evaluate("window.__sseInstances.length")
    assert instances == 1
    # Concurrent polling: watchdog poll timer runs concurrently with shared EventSource
    assert page.evaluate("window._kwSkeletonPollTimer !== null") is True

    # Simulate SSE message with is_finished: true
    page.evaluate("""
        var sse = window.__sseInstances[0];
        sse.send({
                type: "update",
                is_finished: true,
                stage: "finished",
                rows: {
                    0: { lemma: "Haus", inflected: "Haus", trans: "дом", ipa: "/haʊs/", morph: "N", token_order: "0", sentence_idx: "1" }
                }
        });
    """)
    page.wait_for_function("window._kwWatchdogResolved === true && !window._kwSkeletonPollTimer")

    # Watchdog poll timer stopped, while persistent SSEBridge stream stays open for remote sync
    assert page.evaluate("!window._kwSkeletonPollTimer") is True
    assert page.evaluate("window.__sseInstances[0].closed") is False
    assert page.evaluate("window.SSEBridge.getActiveZid() !== null") is True


def test_eventsource_error_fallback_to_watchdog_polling(page, tmp_path):
    mock_sse_error_script = controlled_event_stream_script()
    html = get_desk_page_html(tmp_path)
    html_with_skeleton = with_translation_skeleton(html)
    html_with_skeleton = html_with_skeleton.replace("<head>", f"<head>\n{mock_sse_error_script}")
    page.set_content(html_with_skeleton)

    page.wait_for_function("window.__sseInstances.length === 1 && window.SSEBridge.getActiveSource().readyState === 1")
    page.evaluate("window.__sseInstances[0].fail()")
    page.wait_for_function("window.SSEBridge.getActiveSource().readyState === 0 && window.SSEBridge.hasReconnectTimer()")

    # SSEBridge entered reconnecting state with scheduled backoff retry
    assert page.evaluate("window.SSEBridge.hasReconnectTimer()") is True

    # Watchdog polling remains engaged as fallback
    has_timer = page.evaluate("window._kwSkeletonPollTimer !== null && window._kwSkeletonPollTimer !== undefined")
    assert has_timer is True


def test_visibilitychange_pauses_and_resumes_watchdog_polling(page, tmp_path):
    # Disable EventSource to test watchdog polling directly
    mock_no_sse_script = """<script>
window.EventSource = undefined;
</script>"""
    html = get_desk_page_html(tmp_path)
    html_with_skeleton = with_translation_skeleton(html)
    html_with_skeleton = html_with_skeleton.replace("<head>", f"<head>\n{mock_no_sse_script}")
    page.set_content(html_with_skeleton)

    # Polling is initially active
    assert page.evaluate("window._kwSkeletonPollTimer !== null") is True

    # 1. Simulate tab hidden (user switches tab) -> Polling must pause
    page.evaluate("""
        Object.defineProperty(document, 'hidden', { value: true, configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
    """)
    page.wait_for_function('window._kwSkeletonPollTimer === null')
    assert page.evaluate("window._kwSkeletonPollTimer === null") is True

    # 2. Simulate tab visible (user returns to tab) -> Polling must resume
    page.evaluate("""
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
    """)
    page.wait_for_function('window._kwSkeletonPollTimer !== null')
    assert page.evaluate("window._kwSkeletonPollTimer !== null") is True


def test_button_loading_recovery_timer_timeout(page, tmp_path):
    html = inject_mock_fetch(get_desk_page_html(tmp_path))
    page.set_content(html)

    page.clock.install()

    # Put update button in loading state
    page.evaluate("""
        var btn = document.getElementById('kw-btn-update');
        window.setButtonLoading(btn, true, 'Updating...', 'Update');
    """)

    btn = page.locator("#kw-btn-update")
    assert btn.is_disabled()
    assert btn.inner_text() == "Updating..."
    assert page.evaluate("document.getElementById('kw-btn-update')._recoveryTimer !== null") is True

    # Execute the production recovery timer on a controlled browser clock.
    page.clock.run_for(25000)

    assert not btn.is_disabled()
    assert btn.inner_text() == "Update"
    toast = page.locator(".kw-toast-warning")
    assert toast.is_visible()
    assert "Action timed out. Restored toolbar controls." in toast.inner_text()


def test_button_loading_normal_resolution_clears_timer(page, tmp_path):
    html = inject_mock_fetch(get_desk_page_html(tmp_path))
    page.set_content(html)

    # Put button in loading state
    page.evaluate("""
        var btn = document.getElementById('kw-btn-reword');
        window.setButtonLoading(btn, true, 'Rewording...', 'Re-word');
    """)
    btn = page.locator("#kw-btn-reword")
    assert btn.is_disabled()
    assert page.evaluate("document.getElementById('kw-btn-reword')._recoveryTimer !== null") is True

    # Normal resolution before timeout
    page.evaluate("""
        var btn = document.getElementById('kw-btn-reword');
        window.setButtonLoading(btn, false, '', 'Re-word');
    """)

    assert not btn.is_disabled()
    assert btn.inner_text() == "Re-word"
    assert page.evaluate("document.getElementById('kw-btn-reword')._recoveryTimer === null") is True
    # Ensure no timeout warning toast was created
    toasts = page.locator(".kw-toast-warning")
    assert toasts.count() == 0


def test_skeleton_stage_tooltips_rendered(controller_world, monkeypatch):
    """Provider tooltip comes from a real pending SQLite worker and provider route."""
    import threading
    from tests.controller_test_support import DeterministicTranslationHandler
    from tests.thread_support import executor_tasks
    from tests.test_structured_enrichment import control_writes, prohibited
    _, server = controller_world
    config, paths = server.config, server.resolved_paths
    config.read_dict({'rendering': {'display_mode': 'progressive'},
        'pipeline': {'progressive_text_translation': 'true'},
        'sentences_mode': {'enabled': 'false'},
        'triggers': {'run_text_translation': 'manual', 'run_lemma_base_translation': 'auto',
                     'run_lemma_enrichment': 'manual'}})
    zid = '20261111202500'
    seed_render_rows(config, paths, zid, 'Hello', 'en',
        ['TokenOrder', 'WordSource', 'WordDestination', 'SentenceSourceIndex', 'SentenceSource'],
        [['0', 'hello', '', '1', 'Hello']])
    entered, release = threading.Event(), threading.Event()
    original = DeterministicTranslationHandler.translate

    def held(handler, *args, **kwargs):
        entered.set()
        assert release.wait(5), 'Tooltip provider gate was not released'
        return original(handler, *args, **kwargs)

    monkeypatch.setattr(DeterministicTranslationHandler, 'translate', held)
    with control_writes() as writes, executor_tasks(monkeypatch):
        try:
            html_out = kardenwort_desk.run_render_flow('Hello', 'en', zid, 'single', config, paths,
                spawn_children=False, wordfill_cfg={'enabled': False})
            assert entered.wait(5), 'Actual tooltip provider route was not executed'
            pending = kardenwort_desk.SqliteStorageAdapter(config, paths).db.get_words_by_session(zid)
            assert not pending[0]['word_destination']
        finally:
            release.set()
    cold = kardenwort_desk.SqliteStorageAdapter(config, paths)
    word = cold.db.get_words_by_session(zid)[0]
    assert word['word_destination'] == 'google: hello'
    assert word['word_provenance'] == 'live:google'
    assert server.translation_service.provider_calls == [('hello', 'en', 'ru')]
    assert prohibited(writes) == []

    assert 'title="Google..."' in html_out
    assert '>Google...<' in html_out


def test_orphan_skeleton_watchdog_cleanup_after_timeout(page, tmp_path):
    mock_no_sse_script = """<script>
window.EventSource = undefined;
</script>"""
    html = get_desk_page_html(tmp_path)
    html_with_skeletons = html.replace(
        '<div class="translation-text" id="translation-container">',
        '<div class="translation-text" id="translation-container"><span class="skeleton-loader" data-pending="true">Loading...</span>'
    ).replace(
        '<td><div class="scrollable-cell">Haus</div></td>',
        '<td><div class="scrollable-cell"><span class="skeleton-loader" data-pending="true" style="width:60px;"></span></div></td>'
    )
    html_with_skeletons = html_with_skeletons.replace("<head>", f"<head>\n{mock_no_sse_script}")
    page.set_content(html_with_skeletons)

    # Skeletons present initially
    assert page.locator(".skeleton-loader").count() >= 1

    # Execute watchdog cleanup directly (simulating 30s timeout trigger)
    page.evaluate("""
        if (window.cleanupOrphanSkeletons) {
            window.cleanupOrphanSkeletons();
        }
    """)

    # Verify all skeleton classes and data-pending attributes removed
    assert page.locator(".skeleton-loader").count() == 0
    assert page.locator("[data-pending='true']").count() == 0

    # Warning toast displayed
    toast = page.locator(".kw-toast-warning")
    assert toast.is_visible()
    assert "Background loading timed out. Restored table editing." in toast.inner_text()


def test_update_button_in_place_hydration_and_fallback_reload(page, tmp_path):
    """
    Verify that clicking Update updates cells in-place when hydrated rows are present,
    and falls back to prompt-free reload on network/server error.
    """
    html = inject_mock_fetch(get_desk_page_html(tmp_path))
    page.set_content(html)

    update_btn = page.locator("#kw-btn-update")
    cell_trans = page.locator("tr[data-row-id='0'] td:nth-child(3)")

    # 1. Successful update with hydrated rows -> updates DOM in-place without reload
    update_btn.click()
    page.wait_for_function('document.querySelector("tr[data-row-id=\'0\'] td.col-translation").textContent.includes(\'_status_updated\')')
    assert page.evaluate("window.__reloads") == 0
    assert "дом_status_updated" in cell_trans.inner_text()
    toast = page.locator(".kw-toast-success")
    assert toast.is_visible()
    assert "Session updated" in toast.inner_text()

    # 2. Simulate network failure on /session/status -> triggers fallback reload
    page.evaluate("window.__failStatus = true;")
    update_btn.click()
    page.wait_for_function('window.__reloads === 1')

    # Asserts that fallback reload was triggered
    assert page.evaluate("window.__reloads") == 1


def test_dirty_state_has_no_beforeunload_prompt(page, tmp_path):
    """
    Verify that dirty state (via row selection / cell edits) does not register
    a window beforeunload event listener or set window.onbeforeunload, allowing
    prompt-free tab closure.
    """
    html = inject_mock_fetch(get_desk_page_html(tmp_path))
    page.set_content(html)

    # Initially onbeforeunload is null
    assert page.evaluate("window.onbeforeunload === null || window.onbeforeunload === undefined") is True

    # Mark document dirty by editing a cell
    cell = page.locator("tr[data-row-id='0'] td[data-col='WordDestination']")
    cell.dblclick()
    edit_input = cell.locator("input")
    edit_input.fill("новое_здание")
    page.keyboard.press("Enter")
    assert page.evaluate("window.isDirty()") is True

    # Confirm onbeforeunload remains unset and dispatching beforeunload produces no confirmation returnValue
    result = page.evaluate("""() => {
        const evt = new Event('beforeunload', { cancelable: true });
        window.dispatchEvent(evt);
        return {
            defaultPrevented: evt.defaultPrevented,
            returnValue: evt.returnValue,
            onbeforeunload: window.onbeforeunload
        };
    }""")
    assert result["defaultPrevented"] is False
    assert result["onbeforeunload"] is None


def test_session_status_client_hydration_multi_sentence_frequency_order(page, tmp_path):
    """
    Verify that client-side hydration via /session/status updates table rows in global
    frequency order across sentence boundaries without sentence-block concatenation.
    """
    html = inject_mock_fetch(get_desk_page_html(tmp_path))
    page.set_content(html)

    # Initial table state: Row 0 is Haus, Row 1 is Baum
    row0_lemma = page.locator("tr[data-row-id='0'] td[data-col='WordSource']")
    row1_lemma = page.locator("tr[data-row-id='1'] td[data-col='WordSource']")
    row0_trans = page.locator("tr[data-row-id='0'] td[data-col='WordDestination']")
    row1_trans = page.locator("tr[data-row-id='1'] td[data-col='WordDestination']")

    assert "Haus" in row0_lemma.inner_text()
    assert "Baum" in row1_lemma.inner_text()
    assert "дом" in row0_trans.inner_text()

    # Override mock fetch for /session/status with multi-sentence globally sorted rows
    page.evaluate("""() => {
        const origFetch = window.fetch;
        window.fetch = async function(url, options) {
            if (url.indexOf('/session/status') !== -1) {
                return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                        ok: true,
                        status: 'success',
                        rows: {
                            0: {
                                lemma: 'Haus',
                                inflected: 'Haus',
                                trans: 'дом_hydrated_s1',
                                ipa: '/haʊs/',
                                morph: '<b>N</b>; Nom, Sg',
                                token_order: '0',
                                sentence_idx: '1'
                            },
                            1: {
                                lemma: 'Baum',
                                inflected: 'Baum',
                                trans: 'дерево_hydrated_s2',
                                ipa: '/baʊm/',
                                morph: '<b>N</b>; Nom, Sg',
                                token_order: '1',
                                sentence_idx: '2'
                            }
                        }
                    })
                };
            }
            return origFetch(url, options);
        };
    }""")

    # Click Update button to trigger /session/status hydration
    update_btn = page.locator("#kw-btn-update")
    update_btn.click()
    page.wait_for_function('document.querySelector("tr[data-row-id=\'0\'] td.col-translation").textContent.includes(\'_hydrated_s1\')')

    # Assert rows remain in global frequency order with updated values
    assert "Haus" in row0_lemma.inner_text()
    assert "дом_hydrated_s1" in row0_trans.inner_text()
    assert "Baum" in row1_lemma.inner_text()
    assert "дерево_hydrated_s2" in row1_trans.inner_text()


def test_persistent_text_selection_and_dismissal(page, tmp_path):
    html = get_desk_page_html(tmp_path)
    page.set_content(html)

    # 1. Verify CSS selectability in base styles
    source_user_select = page.evaluate("window.getComputedStyle(document.querySelector('.source-text')).userSelect")
    assert source_user_select == "text"
    trans_user_select = page.evaluate("window.getComputedStyle(document.querySelector('.translation-text')).userSelect")
    assert trans_user_select == "text"

    # 2. Text selected during transient Alt-mode persists after Alt key release
    page.keyboard.down("Alt")
    assert page.evaluate("document.body.classList.contains('text-selection-mode-active')") is True

    # Select text in #source-container
    page.evaluate("""() => {
        const source = document.querySelector('#source-container');
        const range = document.createRange();
        range.selectNodeContents(source);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
    }""")
    selected_text = page.evaluate("window.getSelection().toString()")
    assert "Haus" in selected_text

    # Release Alt key - mode deactivated but selection persists
    page.keyboard.up("Alt")
    assert page.evaluate("document.body.classList.contains('text-selection-mode-active')") is False
    persisted_text = page.evaluate("window.getSelection().toString()")
    assert persisted_text == selected_text

    # 3. Dismiss selection using Escape key
    page.keyboard.press("Escape")
    assert page.evaluate("window.getSelection().toString()") == ""

    # 4. Text selected during Hand Tool toggle mode persists after toggling off
    hand_btn = page.locator("#kw-btn-hand-tool")
    hand_btn.click()
    assert page.evaluate("document.body.classList.contains('text-selection-mode-active')") is True

    page.evaluate("""() => {
        const source = document.querySelector('#source-container');
        const range = document.createRange();
        range.selectNodeContents(source);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
    }""")
    assert page.evaluate("window.getSelection().toString()").strip() != ""

    # Toggle Hand Tool off
    hand_btn.click()
    assert page.evaluate("document.body.classList.contains('text-selection-mode-active')") is False
    assert page.evaluate("window.getSelection().toString()").strip() != ""

    # 5. Dismiss selection by clicking on a free container area (padding of .container)
    page.locator(".container").click(position={"x": 5, "y": 5})
    assert page.evaluate("window.getSelection().toString()") == ""


def test_hidden_tab_does_not_fire_watchdog_timeout(page, tmp_path):
    mock_no_sse_script = """<script>
window.EventSource = undefined;
</script>"""
    html = get_desk_page_html(tmp_path)
    html_with_skeletons = html.replace(
        '<div class="translation-text" id="translation-container">',
        '<div class="translation-text" id="translation-container"><span class="skeleton-loader" data-pending="true">Loading...</span>'
    ).replace(
        '<td><div class="scrollable-cell">Haus</div></td>',
        '<td><div class="scrollable-cell"><span class="skeleton-loader" data-pending="true" style="width:60px;"></span></div></td>'
    )
    html_with_skeletons = html_with_skeletons.replace("<head>", f"<head>\n{mock_no_sse_script}")
    page.set_content(html_with_skeletons)

    # 1. Tab is switched to background / hidden
    page.evaluate("""
        Object.defineProperty(document, 'hidden', { value: true, configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
    """)
    page.wait_for_function('window._kwWatchdogMaxTimer === null && window._kwSkeletonPollTimer === null')

    # Watchdog timer is paused/cleared when hidden
    assert page.evaluate("window._kwWatchdogMaxTimer === null") is True
    assert page.evaluate("window._kwSkeletonPollTimer === null") is True

    # Ensure no timeout warning toast was triggered while hidden
    toasts = page.locator(".kw-toast-warning")
    assert toasts.count() == 0

    # Skeleton elements are still intact in background
    assert page.locator(".skeleton-loader").count() >= 1


def test_switching_to_completed_background_tab_hydrates_without_error_toast(page, tmp_path):
    mock_no_sse_script = """<script>
window.EventSource = undefined;
window.fetch = async function(url, options) {
    if (url.indexOf('/session/status') !== -1) {
        return {
            ok: true,
            status: 200,
            json: async () => ({
                status: 'success',
                data: {
                    is_finished: true,
                    stage: 'finished',
                    rows: {
                        "0": { "WordDestination": "дом", "Translation": "Das Haus" }
                    }
                }
            })
        };
    }
    return { ok: true, status: 200, json: async () => ({}) };
};
</script>"""
    html = get_desk_page_html(tmp_path)
    html_with_skeletons = html.replace(
        '<div class="translation-text" id="translation-container">',
        '<div class="translation-text" id="translation-container"><span class="skeleton-loader" data-pending="true">Loading...</span>'
    ).replace(
        '<td><div class="scrollable-cell">Haus</div></td>',
        '<td><div class="scrollable-cell"><span class="skeleton-loader" data-pending="true" style="width:60px;"></span></div></td>'
    )
    html_with_skeletons = html_with_skeletons.replace("<head>", f"<head>\n{mock_no_sse_script}")
    page.set_content(html_with_skeletons)

    # Initial state: hidden tab
    page.evaluate("""
        Object.defineProperty(document, 'hidden', { value: true, configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
    """)
    page.wait_for_function('window._kwSkeletonPollTimer === null')

    # 2. Switch tab to visible -> Visibilitychange probe immediately triggers status sync
    page.evaluate("""
        Object.defineProperty(document, 'hidden', { value: false, configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
    """)
    page.wait_for_function("document.querySelectorAll('.skeleton-loader, [data-pending=true]').length === 0")

    # Skeletons cleared / resolved
    assert page.locator(".skeleton-loader").count() == 0
    assert page.locator("[data-pending='true']").count() == 0

    # No timeout warning toast displayed
    toasts = page.locator(".kw-toast-warning")
    assert toasts.count() == 0


def test_update_button_triggers_active_retranslation_for_unpopulated_fields(page, tmp_path):
    """
    Verifies that clicking the Update button on a page with empty/skeleton fields
    actively dispatches POST /session/retext and POST /session/reword before fetching status.
    """
    mock_script = """<script>
window.__fetches = [];
window.fetch = async function(url, options) {
    var bodyObj = (options && options.body) ? JSON.parse(options.body) : {};
    window.__fetches.push({ url: url, options: options, body: bodyObj });
    if (url === '/session/retext') {
        return {
            ok: true,
            status: 200,
            json: async () => ({
                ok: true,
                status: 'success',
                retext_started: true,
                translatedText: '<div>Переведенный текст</div>',
                sentences: {
                    1: 'Переведенный текст'
                }
            })
        };
    }
    if (url === '/session/reword') {
        return {
            ok: true,
            status: 200,
            json: async () => ({
                ok: true,
                status: 'success',
                reprocess_started: true,
                rows: {
                    0: {
                        lemma: 'Haus',
                        trans: 'дом_активно_обновлен',
                        token_order: '0'
                    }
                }
            })
        };
    }
    if (url.indexOf('/session/status') !== -1) {
        var activeTriggered = window.__fetches.some(f => f.url === '/session/retext' || f.url === '/session/reword');
        if (!activeTriggered) {
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    ok: true,
                    status: 'pending',
                    is_finished: false,
                    translatedText: '',
                    rows: {}
                })
            };
        }
        return {
            ok: true,
            status: 200,
            json: async () => ({
                ok: true,
                status: 'success',
                is_finished: true,
                translatedText: '<div>Переведенный текст</div>',
                rows: {
                    0: {
                        lemma: 'Haus',
                        trans: 'дом_активно_обновлен',
                        token_order: '0'
                    }
                }
            })
        };
    }
    return { ok: true, status: 200, json: async () => ({}) };
};
</script>"""

    html = get_desk_page_html(tmp_path)
    # Insert pending skeletons and mock fetch
    html = html.replace(
        '<div class="translation-text" id="translation-container">',
        '<div class="translation-text skeleton-loader" data-pending="true" id="translation-container">'
    ).replace(
        '>дом<',
        '><span class="skeleton-loader" data-pending="true"></span><'
    )
    html = html.replace("<head>", f"<head>\n{mock_script}")
    page.set_content(html)
    page.wait_for_function("window.__stateReady !== undefined")
    page.evaluate("window.__stateReady")

    # Click Update button
    page.click("#kw-btn-update")
    page.wait_for_function("['/session/retext','/session/reword','/session/status'].every(path => window.__fetches.some(call => call.url.includes(path))) && document.querySelector('.kw-toast-success') !== null")

    # Verify requests sent
    fetches = page.evaluate("window.__fetches")
    urls = [f["url"] for f in fetches]
    assert any("/session/retext" in u for u in urls), f"Expected /session/retext in {urls}"
    assert any("/session/reword" in u for u in urls), f"Expected /session/reword in {urls}"
    assert any("/session/status" in u for u in urls), f"Expected /session/status in {urls}"

    # Toast displayed
    toast = page.locator(".kw-toast-success")
    assert toast.count() >= 1


def test_reword_pos_and_gender_badge_mutation(page, tmp_path):
    mock_script = """<script>
window.__fetches = [];
window.__reloads = 0;
window.fetch = async (url, options) => {
    var bodyObj = (options && options.body) ? JSON.parse(options.body) : {};
    if (url === '/session/save') return {ok:true,status:200,json:async()=>({ok:true})};
    window.__fetches.push({ url: url, options: options, body: bodyObj });
    if (url === '/session/reword') {
        var rowIds = bodyObj.row_ids || [];
        var rowsData = {};
        if (rowIds.indexOf(0) !== -1) {
            rowsData[0] = {
                lemma: 'Arbeit',
                pos: 'n.',
                gender: 'f',
                token_order: '0'
            };
        }
        if (rowIds.indexOf(1) !== -1) {
            rowsData[1] = {
                lemma: 'arbeiten',
                pos: 'v.',
                gender: '',
                token_order: '1'
            };
        }
        return {
            ok: true,
            status: 200,
            json: async () => ({
                ok: true,
                status: 'success',
                reprocess_started: true,
                rows: rowsData
            })
        };
    }
    return { ok: true, status: 200, json: async () => ({}) };
};
</script>"""

    html = get_desk_page_html(tmp_path)
    html = html.replace("<head>", f"<head>\n{mock_script}")
    page.set_content(html)

    # 1. Select row 0 and reword -> updates POS to n. and Gender to feminine badge
    row0 = page.locator("tr[data-row-id='0']")
    row0.click()
    page.click("#kw-btn-reword")
    page.wait_for_function('document.querySelector("tr[data-row-id=\'0\'] td.col-gender .kw-gender-f") !== null')

    cell_pos0 = page.locator("tr[data-row-id='0'] td.col-pos")
    assert cell_pos0.inner_text() == "n."
    cell_gender0 = page.locator("tr[data-row-id='0'] td.col-gender")
    assert '<span class="kw-gender kw-gender-f">f</span>' in cell_gender0.inner_html()

    # 2. Select row 1 and reword -> updates POS to v. and clears gender badge
    row1 = page.locator("tr[data-row-id='1']")
    row1.click()
    page.click("#kw-btn-reword")
    page.wait_for_function('document.querySelector("tr[data-row-id=\'1\'] td.col-pos").textContent === \'v.\'')

    cell_pos1 = page.locator("tr[data-row-id='1'] td.col-pos")
    assert cell_pos1.inner_text() == "v."
    cell_gender1 = page.locator("tr[data-row-id='1'] td.col-gender")
    assert cell_gender1.inner_text() == ""
    assert '<span class="kw-gender' not in cell_gender1.inner_html()


def get_3row_desk_page_html(tmp_path, zid="20260913021333"):
    config, resolved_paths, goldendict, wordfill = kardenwort_desk.load_config()
    tsv_file = tmp_path / f"{zid}-3rows.de.tsv"
    tsv_content = (
        "# comment\n"
        "Quotation\tWordSource\tWordDestination\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\tDeskSelected\n"
        "Haus\tHaus\tдом\t1\tDas Haus\tДом\t\n"
        "Baum\tBaum\tдерево\t1\tDas Haus\tДом\t\n"
        "Garten\tGarten\tсад\t1\tDas Haus\tДом\t\n"
    )
    tsv_file.write_text(tsv_content, encoding="utf-8")
    seed_render_tsv(config,resolved_paths,tsv_file,zid,'Haus Baum Garten','de')

    html = kardenwort_desk.run_render_flow(
        text="Haus Baum Garten",
        language="de",
        zid=zid,
        text_mode="single",
        config=config,
        resolved_paths=resolved_paths,
        theme="dark",
        tsv_path=zid,
        spawn_children=False
    )
    return html.replace('<head>', '<head><script>window.API_TOKEN='+json.dumps(config.get('server','api_key'))+';</script>')


def test_table_row_single_click_toggles_selection(page, tmp_path):
    html = get_3row_desk_page_html(tmp_path)
    page.set_content(html)

    row0 = page.locator("tr[data-row-id='0']")
    row1 = page.locator("tr[data-row-id='1']")
    row2 = page.locator("tr[data-row-id='2']")

    # Click row 0 -> row 0 selected
    row0.click()
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "0"
    assert row2.get_attribute("data-selected") == "0"

    # Click row 1 -> row 1 toggled on, row 0 remains selected
    row1.click()
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "1"
    assert row2.get_attribute("data-selected") == "0"

    # Click row 0 again -> row 0 toggled off, row 1 remains selected
    row0.click()
    assert row0.get_attribute("data-selected") == "0"
    assert row1.get_attribute("data-selected") == "1"
    assert row2.get_attribute("data-selected") == "0"


def test_table_row_ctrl_click_toggles_multi_selection(page, tmp_path):
    html = get_3row_desk_page_html(tmp_path)
    page.set_content(html)

    row0 = page.locator("tr[data-row-id='0']")
    row1 = page.locator("tr[data-row-id='1']")
    row2 = page.locator("tr[data-row-id='2']")

    # Click row 0
    row0.click()
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "0"

    # Ctrl+click row 1 -> both row 0 and row 1 are selected
    row1.click(modifiers=["Control"])
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "1"
    assert row2.get_attribute("data-selected") == "0"

    # Ctrl+click row 2 -> all three rows selected
    row2.click(modifiers=["Control"])
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "1"
    assert row2.get_attribute("data-selected") == "1"

    # Ctrl+click row 1 -> row 1 toggled off, row 0 and 2 remain selected
    row1.click(modifiers=["Control"])
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "0"
    assert row2.get_attribute("data-selected") == "1"


def test_table_row_shift_click_range_selection(page, tmp_path):
    html = get_3row_desk_page_html(tmp_path)
    page.set_content(html)

    row0 = page.locator("tr[data-row-id='0']")
    row1 = page.locator("tr[data-row-id='1']")
    row2 = page.locator("tr[data-row-id='2']")

    # Click row 0
    row0.click()
    assert row0.get_attribute("data-selected") == "1"

    # Shift+click row 2 -> range 0..2 selected
    row2.click(modifiers=["Shift"])
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "1"
    assert row2.get_attribute("data-selected") == "1"

    # Click row 0 -> toggles row 0 off, rows 1 and 2 remain selected
    row0.click()
    assert row0.get_attribute("data-selected") == "0"
    assert row1.get_attribute("data-selected") == "1"
    assert row2.get_attribute("data-selected") == "1"


def test_table_row_drag_deadzone_and_range_drag(page, tmp_path):
    html = get_3row_desk_page_html(tmp_path)
    page.set_content(html)

    row0 = page.locator("tr[data-row-id='0']")
    row1 = page.locator("tr[data-row-id='1']")

    # Evaluate mouse drag with small jitter (< 5px)
    page.evaluate("""() => {
        var r0 = document.querySelector("tr[data-row-id='0']");
        var r1 = document.querySelector("tr[data-row-id='1']");

        // Dispatch mousedown on row 0 at clientX=100, clientY=100
        var md = new MouseEvent('mousedown', { bubbles: true, cancelable: true, button: 0, clientX: 100, clientY: 100 });
        r0.dispatchEvent(md);

        // Dispatch mouseover on row 1 with jitter only 2px away (clientX=101, clientY=101, dist ~ 1.41px < 5px)
        var moSmall = new MouseEvent('mouseover', { bubbles: true, cancelable: true, buttons: 1, clientX: 101, clientY: 101 });
        r1.dispatchEvent(moSmall);
    }""")
    # Jitter < 5px must not have triggered drag selection on row 1
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "0"

    # Now dispatch mouseover with movement >= 5px
    page.evaluate("""() => {
        var r1 = document.querySelector("tr[data-row-id='1']");
        var moBig = new MouseEvent('mouseover', { bubbles: true, cancelable: true, buttons: 1, clientX: 110, clientY: 110 });
        r1.dispatchEvent(moBig);

        var mu = new MouseEvent('mouseup', { bubbles: true, cancelable: true, button: 0 });
        document.dispatchEvent(mu);
    }""")
    # Movement >= 5px engages drag selection -> both row 0 and row 1 selected
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "1"


def test_reword_with_frequency_shift_does_not_mutate_neighboring_rows(page, tmp_path):
    """
    Regression test (20260913025000): In the Web UI, selecting row 0 and clicking
    Re-word must update row 0 and must not mutate adjacent row 1.
    """
    mock_script = """<script>
window.__fetches = [];
window.fetch = async (url, options) => {
    var bodyObj = (options && options.body) ? JSON.parse(options.body) : {};
    if (url === '/session/save') return {ok:true,status:200,json:async()=>({ok:true})};
    window.__fetches.push({ url: url, options: options, body: bodyObj });
    if (url === '/session/reword') {
        return {
            ok: true,
            status: 200,
            json: async () => ({
                ok: true,
                status: 'success',
                reprocess_started: true,
                rows: {
                    0: {
                        lemma: 'Haus',
                        trans: 'здание_reworded',
                        pos: 'n.',
                        gender: 'n',
                        token_order: '0'
                    },
                    1: {
                        lemma: 'Baum',
                        trans: 'дерево',
                        pos: 'n.',
                        gender: 'm',
                        token_order: '1'
                    }
                }
            })
        };
    }
    return { ok: true, status: 200, json: async () => ({}) };
};
</script>"""

    html = get_desk_page_html(tmp_path, zid="20260913025000")
    html = html.replace("<head>", f"<head>\n{mock_script}")
    page.set_content(html)

    row0 = page.locator("tr[data-row-id='0']")
    row1 = page.locator("tr[data-row-id='1']")

    # Click row 0 to select it
    row0.click()
    assert row0.get_attribute("data-selected") == "1"
    assert row1.get_attribute("data-selected") == "0"

    # Click Re-word button
    page.click("#kw-btn-reword")
    page.wait_for_function('document.querySelector("tr[data-row-id=\'0\'] td.col-translation").textContent.includes(\'_reworded\')')

    # Verify row 0 received the updated translation
    cell0_trans = page.locator("tr[data-row-id='0'] td.col-translation")
    assert "здание_reworded" in cell0_trans.inner_text()

    # Verify row 1 ('Baum' -> 'дерево') remained completely untouched
    cell1_trans = page.locator("tr[data-row-id='1'] td.col-translation")
    assert "дерево" in cell1_trans.inner_text()


def test_window_config_injection_in_render_flow(tmp_path):
    """
    Verify window.__CONFIG__ and <script id="ui-config"> are injected during run_render_flow.
    """
    from kardenwort_desk import run_render_flow, load_config, SEC_UI

    cp, resolved_paths, _, _ = load_config()
    if not cp.has_section(SEC_UI):
        cp.add_section(SEC_UI)
    cp.set(SEC_UI, 'auto_save_on_edit', 'true')
    cp.set(SEC_UI, 'auto_save_on_close', 'true')
    cp.set(SEC_UI, 'theme', 'dark')

    seed_render_rows(cp,resolved_paths,'20260921223000','Haus','de',
        ['Quotation','WordSource','WordDestination','SentenceSourceIndex','SentenceSource','SentenceDestination'],
        [['Haus','Haus','дом','1','Haus','Дом']])

    html_out = run_render_flow(
        text="Haus",
        language="de",
        zid="20260921223000",
        text_mode="single",
        config=cp,
        resolved_paths=resolved_paths,
        spawn_children=False,
    )

    assert '<script id="ui-config" type="application/json">' in html_out
    assert 'window.__CONFIG__ = {"auto_save_on_edit": true, "auto_save_on_close": true' in html_out


def test_web_auto_save_on_edit(page, tmp_path):
    """
    Verify editing a cell with auto_save_on_edit=true triggers debounced /session/save fetch.
    """
    mock_script = """<script>
window.__fetches = [];
window.fetch = async (url, options) => {
    var bodyObj = (options && options.body) ? JSON.parse(options.body) : {};
    window.__fetches.push({ url: url, options: options, body: bodyObj });
    if (url === '/session/save') {
        return {
            ok: true,
            status: 200,
            json: async () => ({ ok: true, status: 'success' })
        };
    }
    return { ok: true, status: 200, json: async () => ({}) };
};
</script>"""

    html = get_desk_page_html(tmp_path, zid="20260921223001")
    html = html.replace("<head>", f"<head>{mock_script}")
    html = html.replace('"auto_save_on_edit": false', '"auto_save_on_edit": true')

    page.set_content(html)

    # Double click cell to edit
    cell = page.locator("tr[data-row-id='0'] td[data-col='WordDestination']")
    cell.dblclick()
    edit_input = cell.locator("input")
    edit_input.fill("домик_autosave")
    page.keyboard.press("Enter")

    # Await the debounced auto-save request.
    page.wait_for_function("window.__fetches.some(call => call.url === '/session/save')")

    # Verify fetch('/session/save') was called with deltas
    fetches = page.evaluate("() => window.__fetches")
    save_fetches = [f for f in fetches if f["url"] == "/session/save"]
    assert len(save_fetches) >= 1
    assert save_fetches[0]["body"]["deltas"][0]["value"] == "домик_autosave"


def test_web_auto_save_on_close_silent(page, tmp_path):
    """
    Verify pagehide triggers silent background /session/save fetch with keepalive=true.
    """
    mock_script = """<script>
window.__fetches = [];
window.fetch = async (url, options) => {
    var bodyObj = (options && options.body) ? JSON.parse(options.body) : {};
    window.__fetches.push({ url: url, options: options, body: bodyObj });
    if (url === '/session/save') {
        return {
            ok: true,
            status: 200,
            json: async () => ({ ok: true, status: 'success' })
        };
    }
    return { ok: true, status: 200, json: async () => ({}) };
};
</script>"""

    html = get_desk_page_html(tmp_path, zid="20260921223002")
    html = html.replace("<head>", f"<head>{mock_script}")

    page.set_content(html)

    # Double click cell to make it dirty
    cell = page.locator("tr[data-row-id='0'] td[data-col='WordDestination']")
    cell.dblclick()
    edit_input = cell.locator("input")
    edit_input.fill("жилище_onclose")
    page.keyboard.press("Enter")

    # auto_save_on_edit is false, so no save fetch has occurred yet
    fetches_before = page.evaluate("() => window.__fetches")
    assert not any(f["url"] == "/session/save" for f in fetches_before)

    # Dispatch pagehide event (simulating tab closure or navigation)
    page.evaluate("() => window.dispatchEvent(new Event('pagehide'))")

    # Verify silent background fetch('/session/save') was issued with keepalive=true
    fetches_after = page.evaluate("() => window.__fetches")
    save_fetches = [f for f in fetches_after if f["url"] == "/session/save"]
    assert len(save_fetches) == 1
    assert save_fetches[0]["options"]["keepalive"] is True
    assert save_fetches[0]["body"]["deltas"][0]["value"] == "жилище_onclose"
