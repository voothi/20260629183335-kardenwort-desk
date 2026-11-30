"""Phase 1 Playwright reproductions for FE-H9, FE-H10, FE-M2, FE-M3, FE-M4, and FE-L1/L2/L4.

Change: 20261127194156-fix-frontend-state-security-rendering-and-admin (Task 1.2)
Specs:
- specs/unified-web-workspace-tabs/spec.md
- specs/clean-translation-view/spec.md
- specs/static-web-shell/spec.md
- specs/client-sse-bridge/spec.md
"""
from pathlib import Path

from playwright.sync_api import expect

import kardenwort_desk as desk
from tests.release_projection_support import checked_controller as running_controller  # noqa: F401
from tests.test_frontend_sse_lifecycle_contracts import _serve_minimal_sse_harness
from tests.test_progressive_sse_deduplication import (
    TOKEN,
    _cleanup_page_streams,
    _configure_sqlite_world,
    _render_session_html,
    _seed_session,
    subscriber_barrier,  # noqa: F401
)
from tests.test_table_rmb_audio import _captured_requests, _mount_with_device, _render_haus_document


ROOT = Path(__file__).resolve().parents[1]


def _render_multi_word_doc(tmp_path, *, omit_audio_mode_keys=False, container_tabs=False):
    config, paths, _, _ = desk.load_config()
    config.set("storage", "backend", "tsv")
    config.set("server", "api_key", "test-audio-api-key")
    config.set("settings", "default_target_language", "en")
    config.set("sentences_mode", "enabled", "true" if container_tabs else "false")
    if container_tabs:
        config.set("sentences_mode", "delivery_mode", "container")
        config.set("sentences_mode", "web_tab_mode", "container")
    config.set("rendering", "display_mode", "monolithic")
    config.set("audio", "lmb_play", "true")
    config.set("audio", "lmb_source", "lemma")
    config.set("audio", "rmb_play", "true")
    config.set("audio", "rmb_source", "word_translation")
    paths["storage_backend"] = "tsv"
    paths["base_dir"] = tmp_path
    paths["results_dir"] = tmp_path / "results"
    paths["generated_results_dir"] = tmp_path / "results"
    paths["sqlite_db_path"] = tmp_path / "desk.db"

    cols = [
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordDestination",
        "WordSourceIPA",
        "WordSourceMorphologyAI",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "DeskSelected",
    ]
    if container_tabs:
        text = "Haus gut. Buch neu."
        rows = [
            ["Haus", "Haus", "Haus", "house", "", "", "1", "Haus gut.", "House good.", "0"],
            ["Buch", "Buch", "Buch", "book", "", "", "2", "Buch neu.", "Book new.", "0"],
        ]
    else:
        text = "Haus Buch."
        rows = [
            ["Haus", "Haus", "Haus", "house", "", "", "1", "Haus Buch.", "House book.", "0"],
            ["Buch", "Buch", "Buch", "book", "", "", "1", "Haus Buch.", "House book.", "0"],
        ]
    tsv = tmp_path / "20261127210001-haus-buch.de.tsv"
    tsv.write_text(
        "\t".join(cols) + "\n" + "\n".join("\t".join(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    html = desk.run_render_flow(
        text=text,
        language="de",
        zid="20261127210001",
        text_mode="single",
        config=config,
        resolved_paths=paths,
        theme="dark",
        tsv_path=str(tsv),
        wordfill_cfg={"enabled": False},
        spawn_children=False,
    )
    if omit_audio_mode_keys:
        strip_script = """<script>
        (function() {
            var el = document.getElementById('kardenwort-bootstrap');
            if (el) {
                var data = JSON.parse(el.textContent);
                if (data && data.ui_config) {
                    delete data.ui_config.audio_lmb_chain_mode;
                    delete data.ui_config.audio_source_range_mode;
                    delete data.ui_config.audio_table_range_mode;
                    delete data.ui_config.audio_rmb_chain_mode;
                }
                el.textContent = JSON.stringify(data);
            }
            if (window.__CONFIG__) {
                delete window.__CONFIG__.audio_lmb_chain_mode;
                delete window.__CONFIG__.audio_source_range_mode;
                delete window.__CONFIG__.audio_table_range_mode;
                delete window.__CONFIG__.audio_rmb_chain_mode;
            }
        })();
        </script>"""
        marker = "</script>"
        idx = html.find('id="kardenwort-bootstrap"')
        assert idx != -1
        end_tag = html.find(marker, idx)
        html = html[: end_tag + len(marker)] + strip_script + html[end_tag + len(marker) :]
    return html


def test_fe_h9_independent_per_cell_skeleton_diffing(page, tmp_path):
    """FE-H9: Resolving WordDestination, IPA, or Morphology must not drop or freeze other pending cells."""
    html = _render_haus_document(tmp_path)
    _mount_with_device(page, html)

    # Scenario A: Both WordDestination and IPA pending; translation resolves while IPA remains pending.
    res_a = page.evaluate(
        """() => {
            const tbody = document.querySelector('#lemma-table tbody');
            const initial = [{
                row_id: 0, token_order: 0, sentence_idx: 1,
                inflected: 'Haus', lemma: 'Haus', translation: '', ipa: '', morphology: '',
                is_pending: true, pending_provider: 'google',
                is_ipa_pending: true, is_morph_pending: false, enrich_pending_provider: 'intellifiller'
            }];
            window.WorkspaceTabs.bindCardWordsToTbody(tbody, initial, {});
            const afterInit = {
                transSkel: Boolean(tbody.querySelector('td.col-translation .skeleton-loader')),
                ipaSkel: Boolean(tbody.querySelector('td.col-ipa .skeleton-loader')),
            };
            const resolvedTrans = [{
                row_id: 0, token_order: 0, sentence_idx: 1,
                inflected: 'Haus', lemma: 'Haus', translation: 'house', ipa: '', morphology: '',
                is_pending: false, pending_provider: null,
                is_ipa_pending: true, is_morph_pending: false, enrich_pending_provider: 'intellifiller'
            }];
            window.WorkspaceTabs.bindCardWordsToTbody(tbody, resolvedTrans, {});
            return {
                afterInit,
                transText: tbody.querySelector('td.col-translation').textContent.trim(),
                transSkel: Boolean(tbody.querySelector('td.col-translation .skeleton-loader')),
                ipaSkel: Boolean(tbody.querySelector('td.col-ipa .skeleton-loader')),
            };
        }"""
    )
    assert res_a["afterInit"] == {"transSkel": True, "ipaSkel": True}
    assert res_a["transText"] == "house"
    assert res_a["transSkel"] is False
    assert res_a["ipaSkel"] is True

    # Scenario B: Both WordDestination and IPA/Morphology pending; IPA & Morphology resolve while translation stays pending.
    res_b = page.evaluate(
        """() => {
            const tbody = document.querySelector('#lemma-table tbody');
            tbody.innerHTML = '';
            const initial = [{
                row_id: 0, token_order: 0, sentence_idx: 1,
                inflected: 'Haus', lemma: 'Haus', translation: '', ipa: '', morphology: '',
                is_pending: true, pending_provider: 'google',
                is_ipa_pending: true, is_morph_pending: true, enrich_pending_provider: 'intellifiller'
            }];
            window.WorkspaceTabs.bindCardWordsToTbody(tbody, initial, {});
            const resolvedEnrich = [{
                row_id: 0, token_order: 0, sentence_idx: 1,
                inflected: 'Haus', lemma: 'Haus', translation: '', ipa: '/haʊs/', morphology: 'N.Neut.Sg',
                is_pending: true, pending_provider: 'google',
                is_ipa_pending: false, is_morph_pending: false, enrich_pending_provider: null
            }];
            window.WorkspaceTabs.bindCardWordsToTbody(tbody, resolvedEnrich, {});
            return {
                transSkel: Boolean(tbody.querySelector('td.col-translation .skeleton-loader')),
                ipaText: tbody.querySelector('td.col-ipa').textContent.trim(),
                ipaSkel: Boolean(tbody.querySelector('td.col-ipa .skeleton-loader')),
                morphText: tbody.querySelector('td.col-morphology').textContent.trim(),
                morphSkel: Boolean(tbody.querySelector('td.col-morphology .skeleton-loader')),
            };
        }"""
    )
    assert res_b["transSkel"] is True
    assert res_b["ipaText"] == "/haʊs/"
    assert res_b["ipaSkel"] is False
    assert res_b["morphText"] == "N.Neut.Sg"
    assert res_b["morphSkel"] is False


def test_fe_h10_translation_container_rmb_audio_with_app_mounted(page, tmp_path):
    """FE-H10: Right-clicking span.word in #translation-container plays target-language audio even with app.js mounted."""
    html = _render_haus_document(tmp_path, rmb_play=True)
    errors = _mount_with_device(page, html)
    assert page.evaluate("typeof window.__deskHandleMouseUp === 'function'") is True

    word_span = page.locator("#translation-container span.word", has_text="house").first
    expect(word_span).to_be_visible()
    word_span.click(button="right")

    page.wait_for_function("window.requests && window.requests.length >= 1", timeout=2000)
    reqs = _captured_requests(page)
    assert errors == []
    assert len(reqs) == 1
    assert reqs[0]["url"].endswith("/api/v1/audio/synthesize")
    assert reqs[0]["body"] == {"text": "house", "language": "en"}

    # Hand Tool (__selectableTextMode = true) must still suppress RMB audio.
    page.evaluate("window.__selectableTextMode = true; window.requests.length = 0;")
    word_span.click(button="right")
    assert _captured_requests(page) == []


def test_fe_m2_lemma_table_render_preserves_selected_lemmas_purity(page, tmp_path):
    """FE-M2: LemmaTable.render() must never pollute AppState.selectedOccurrences with numeric row IDs."""
    html = _render_haus_document(tmp_path)
    _mount_with_device(page, html)

    result = page.evaluate(
        """() => {
            window.AppState.selectedOccurrences = { '1:0': true };
            const rows = [{
                row_id: 3, token_order: 3, sentence_idx: 1,
                inflected: 'Haus', lemma: 'Haus', translation: 'house'
            }];
            window.LemmaTable.render({ selectedRowIds: ['3'] }, rows);
            const tr = document.querySelector('#lemma-table tbody tr[data-row-id="3"]');
            return {
                selectedOccurrenceKeys: Object.keys(window.AppState.selectedOccurrences),
                rowSelectedAttr: tr ? tr.getAttribute('data-selected') : null,
            };
        }"""
    )
    assert result["rowSelectedAttr"] == "1"
    assert result["selectedOccurrenceKeys"] == ["1:3"]
    assert "3" not in result["selectedOccurrenceKeys"]


def test_fe_m3_cached_row_html_updates_selected_and_filter_hidden_structurally(page, tmp_path):
    """FE-M3: Cached wordObj.row_html must update standalone selected class and data-filter-hidden cleanly."""
    html = _render_haus_document(tmp_path)
    _mount_with_device(page, html)

    result = page.evaluate(
        """() => {
            const tbody = document.querySelector('#lemma-table tbody');
            const cachedSelected = '<tr data-row-id="0" data-token-order="0" data-sentence-idx="1" data-selected="1" data-filter-hidden="0" class="highlight-orange selected"><td class="editable col-inflected"><div class="scrollable-cell">Haus</div></td><td class="editable col-lemma"><div class="scrollable-cell">Haus</div></td><td class="editable col-translation"><div class="scrollable-cell">house</div></td></tr>';
            const word = { row_id: 0, token_order: 0, sentence_idx: 1, lemma: 'Haus', inflected: 'Haus', translation: 'house', row_html: cachedSelected };

            window.WorkspaceTabs.bindCardWordsToTbody(tbody, [word], {}, []);
            const trOff = tbody.querySelector('tr[data-row-id="0"]');
            const offState = {
                hasSelected: trOff.classList.contains('selected'),
                hasKwSelected: trOff.classList.contains('kw-row-selected'),
                dataSelected: trOff.getAttribute('data-selected'),
                dataFilterHidden: trOff.getAttribute('data-filter-hidden'),
            };

            const cachedUnselected = '<tr data-row-id="0" data-token-order="0" data-sentence-idx="1" data-selected="0" data-filter-hidden="1" class="highlight-orange"><td class="editable col-inflected"><div class="scrollable-cell">Haus</div></td><td class="editable col-lemma"><div class="scrollable-cell">Haus</div></td><td class="editable col-translation"><div class="scrollable-cell">house</div></td></tr>';
            const word2 = { row_id: 0, token_order: 0, sentence_idx: 1, lemma: 'Haus', inflected: 'Haus', translation: 'house', row_html: cachedUnselected };
            window.WorkspaceTabs.bindCardWordsToTbody(tbody, [word2], {'0': true}, ['0']);
            const trOn = tbody.querySelector('tr[data-row-id="0"]');
            const onState = {
                hasSelected: trOn.classList.contains('selected'),
                hasKwSelected: trOn.classList.contains('kw-row-selected'),
                dataSelected: trOn.getAttribute('data-selected'),
                dataFilterHidden: trOn.getAttribute('data-filter-hidden'),
            };
            return { offState, onState };
        }"""
    )
    assert result["offState"] == {
        "hasSelected": False,
        "hasKwSelected": False,
        "dataSelected": "0",
        "dataFilterHidden": "1",
    }
    assert result["onState"] == {
        "hasSelected": True,
        "hasKwSelected": True,
        "dataSelected": "1",
        "dataFilterHidden": "0",
    }


def test_fe_m4_sse_reconnect_resolves_rotated_token(
    page, tmp_path, running_controller, subscriber_barrier
):
    """FE-M4a: SSE reconnect(true) must resolve the latest window.API_TOKEN dynamically."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zid = "20261127210002"
    _seed_session(server, adapter, zid, pending=False)

    _serve_minimal_sse_harness(page, url)
    try:
        page.evaluate(
            """([zid, baseUrl, t1]) => {
                window.__sseTokens = [];
                window.API_TOKEN = t1;
                const origFetch = window.fetch;
                window.fetch = function(input, init) {
                    const hdrs = (init && init.headers) || {};
                    window.__sseTokens.push(hdrs['X-API-Token'] || '');
                    return origFetch.apply(this, arguments);
                };
                window.SSEBridge.connect(zid, baseUrl);
            }""",
            [zid, url, server.api_key],
        )
        page.wait_for_function("window.__sseTokens.length === 1", timeout=5000)
        page.wait_for_function(
            "document.getElementById('sse-status-indicator')?.dataset.status === 'connected'",
            timeout=5000,
        )

        rotated = "rotated-sse-token-20261127"
        server.api_key = rotated
        page.evaluate(
            """(t2) => {
                window.API_TOKEN = t2;
                const src = window.SSEBridge.getActiveSource();
                src.readyState = 0;
                if (src.onerror) src.onerror(new Error('Simulated drop'));
                window.SSEBridge.reconnect(true);
            }""",
            rotated,
        )
        page.wait_for_function("window.__sseTokens.length >= 2", timeout=5000)
        assert page.evaluate("window.__sseTokens[window.__sseTokens.length - 1]") == rotated
    finally:
        server.api_key = TOKEN
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(zid, 0)


def test_fe_m4_sse_recovery_mode_resets_and_tag_updated_projects_full_state(
    page, tmp_path, running_controller, subscriber_barrier
):
    """FE-M4b/c: Committed recovery resets recoveryMode to 'membership'; tag_updated projects full selection state."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zid = "20261127210003"
    _seed_session(server, adapter, zid, pending=False)

    html = _render_session_html(server, zid, pending=False)
    route_url = f"{url}/sse-recovery/{zid}"
    status_urls = []
    page.on(
        "request",
        lambda req: status_urls.append(req.url) if "/session/status" in req.url else None,
    )
    page.route(route_url, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
    try:
        page.goto(route_url, wait_until="domcontentloaded")
        page.wait_for_function(
            "document.getElementById('sse-status-indicator')?.dataset.status === 'connected' && window.__stateReady !== undefined",
            timeout=5000,
        )
        page.evaluate("window.__stateReady")

        # Enter committed recovery mode after stream error.
        page.evaluate("window.SSEBridge.getActiveSource().onerror(new Error('Transient drop'))")
        assert page.evaluate("window.SSEBridge.needsCommittedRecovery()") is True

        # Reconcile stream membership -> committed recovery succeeds -> recoveryMode must reset.
        page.evaluate(
            """() => {
                const b = window.SSEBridge;
                return window.reconcileStreamMembership({
                    session: b.getActiveZid(),
                    connectionId: b.getActiveConnectionId(),
                    serverUrl: b.getServerUrl(),
                    refreshStatus: true
                });
            }"""
        )
        assert page.evaluate("window.SSEBridge.needsCommittedRecovery()") is False
        committed_before = sum(1 for u in status_urls if "committed=1" in u)
        assert committed_before >= 1

        # Next reconcileStreamMembership() must NOT force committed=1 again.
        page.evaluate(
            """() => {
                const b = window.SSEBridge;
                return window.reconcileStreamMembership({
                    session: b.getActiveZid(),
                    connectionId: b.getActiveConnectionId(),
                    serverUrl: b.getServerUrl()
                });
            }"""
        )
        assert sum(1 for u in status_urls if "committed=1" in u) == committed_before
    finally:
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(zid, 0)


def test_fe_m4_sse_tag_updated_projects_full_selection_state(
    page, tmp_path, running_controller, subscriber_barrier
):
    """FE-M4c: Incoming tag_updated must synchronize occurrence state, data-selected, cards, and highlights."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zid = "20261127210004"
    _seed_session(server, adapter, zid, pending=False)

    html = _render_session_html(server, zid, pending=False)
    route_url = f"{url}/sse-tag-updated/{zid}"
    page.route(route_url, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
    try:
        page.goto(route_url, wait_until="domcontentloaded")
        page.wait_for_function(
            "document.getElementById('sse-status-indicator')?.dataset.status === 'connected' && window.__stateReady !== undefined",
            timeout=5000,
        )
        page.evaluate("window.__stateReady")

        tag_result = page.evaluate(
            """() => {
                const tr = document.querySelector('#lemma-table tbody tr[data-row-id]');
                const rowId = tr.getAttribute('data-row-id');
                const sentIdx = Number(tr.getAttribute('data-sentence-idx') || 1);
                const tokOrd = Number(tr.getAttribute('data-token-order') || rowId);
                const lemma = (tr.querySelector('td.col-lemma').textContent || '').trim().toLowerCase();
                const cards = window.WorkspaceTabs ? window.WorkspaceTabs.getCards() : [];
                if (cards.length === 0 && window.WorkspaceTabs) {
                    window.WorkspaceTabs.init([{
                        seq_num: 1,
                        sentence_idx: sentIdx,
                        label: '1',
                        words: [{ row_id: Number(rowId), token_order: tokOrd, sentence_idx: sentIdx, lemma: lemma, inflected: lemma, translation: 'house' }],
                        selected_ids: []
                    }]);
                }
                const es = window.SSEBridge.getActiveSource();
                es.onmessage({
                    data: JSON.stringify({
                        type: 'tag_updated',
                        row_id: rowId,
                        sentence_idx: sentIdx,
                        token_order: tokOrd,
                        status: true
                    })
                });
                const refreshedTr = document.querySelector('#lemma-table tbody tr[data-row-id="' + rowId + '"]');
                const activeCard = window.WorkspaceTabs ? window.WorkspaceTabs.getActiveCard() : null;
                const highlightedWords = document.querySelectorAll('#source-container span.word.highlight-orange-active, #source-container span.word.highlight-active, #source-container span.word.active-token');
                const coord = sentIdx + ':' + tokOrd;
                const activeStore = (typeof window.getActiveCardSentenceIdx === 'function' && window.getActiveCardSentenceIdx() === 0)
                    ? window.AppState.overviewSelections
                    : window.AppState.selectedOccurrences;
                return {
                    lemma,
                    rowDataSelected: refreshedTr ? refreshedTr.getAttribute('data-selected') : null,
                    rowHasSelectedClass: Boolean(refreshedTr && (refreshedTr.classList.contains('selected') || refreshedTr.classList.contains('kw-row-selected'))),
                    selectedOccurrenceFlag: Boolean(activeStore && activeStore[coord]),
                    cardHasRowId: Boolean(activeCard && (activeCard.selected_ids || []).map(String).includes(String(rowId))),
                    highlightedCount: highlightedWords.length,
                };
            }"""
        )
        assert tag_result["rowDataSelected"] == "1"
        assert tag_result["rowHasSelectedClass"] is True
        assert tag_result["selectedOccurrenceFlag"] is True
        assert tag_result["cardHasRowId"] is True
        assert tag_result["highlightedCount"] >= 1
    finally:
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(zid, 0)


def test_fe_l1_workspace_tabs_fallback_chip_empty_cell_and_fail_fast_lang(page, tmp_path):
    """FE-L1: default [2] chip fallback, token-styled colspan=8 empty cell (zero inline style), fail-fast getSessionLang."""
    import re
    html = _render_multi_word_doc(tmp_path, container_tabs=True)
    # Strip SSR tab chips so WorkspaceTabs.init() executes the client-side fallback chip builder fresh.
    html = re.sub(
        r'(<div class="kw-tab-track" id="kw-tab-track">).*?(</div>)',
        r"\1\2",
        html,
        flags=re.DOTALL,
    )
    _mount_with_device(page, html)

    chip_res = page.evaluate(
        """() => {
            const track = document.getElementById('kw-tab-track');
            const chips = Array.from(track.querySelectorAll('.kw-tab-chip')).map(el => ({
                seq: el.getAttribute('data-tab-seq'),
                active: el.classList.contains('active'),
            }));
            const mockCards = [
                { seq_num: 1, sentence_idx: 0, label: '[1]', words: [], source_text: 'Haus gut. Buch neu.' },
                { seq_num: 2, sentence_idx: 1, label: '[2]', words: [], source_text: 'Haus gut.' },
            ];
            window.WorkspaceTabs.init(mockCards);
            const emptyCell = document.querySelector('#lemma-table tbody td.kw-empty-cell');
            return {
                chips,
                emptyColspan: emptyCell ? emptyCell.getAttribute('colspan') : null,
                emptyInlineStyle: emptyCell ? emptyCell.getAttribute('style') : 'missing',
            };
        }"""
    )
    chips_by_seq = {c["seq"]: c["active"] for c in chip_res["chips"]}
    assert chips_by_seq == {"1": False, "2": True, "3": False}
    assert chip_res["emptyColspan"] == "8"
    assert chip_res["emptyInlineStyle"] is None

    lang_throws = page.evaluate(
        """() => {
            const langEl = document.getElementById('session-lang');
            const origLangText = langEl ? langEl.textContent : null;
            const bootEl = document.getElementById('kardenwort-bootstrap');
            const origBootText = bootEl ? bootEl.textContent : null;
            const origAppLang = window.AppState && window.AppState.language;
            const origAppBoot = window.AppState && window.AppState.bootstrap;
            const origCfgLang = window.__CONFIG__ && window.__CONFIG__.language;
            const origCfgLang2 = window.__CONFIG__ && window.__CONFIG__.lang;
            try {
                if (langEl) langEl.textContent = '';
                if (bootEl) bootEl.textContent = '{}';
                if (window.AppState) {
                    window.AppState.language = '';
                    window.AppState.lang = '';
                    window.AppState.bootstrap = {};
                }
                if (window.__CONFIG__) {
                    window.__CONFIG__.language = '';
                    window.__CONFIG__.lang = '';
                }
                const tbody = document.querySelector('#lemma-table tbody');
                let bindThrew = false;
                try {
                    window.WorkspaceTabs.bindCardWordsToTbody(tbody, [{
                        row_id: 0, token_order: 0, sentence_idx: 1,
                        inflected: 'Haus', lemma: 'Haus', translation: 'house'
                    }], {});
                } catch (e) {
                    bindThrew = /Missing session language/.test(String(e));
                }
                let titleThrew = false;
                try {
                    window.WorkspaceTabs.projectActiveMetadata();
                } catch (e) {
                    titleThrew = /Missing session language/.test(String(e));
                }
                return { bindThrew, titleThrew };
            } finally {
                if (langEl && origLangText !== null) langEl.textContent = origLangText;
                if (bootEl && origBootText !== null) bootEl.textContent = origBootText;
                if (window.AppState) {
                    window.AppState.language = origAppLang;
                    window.AppState.bootstrap = origAppBoot;
                }
                if (window.__CONFIG__) {
                    window.__CONFIG__.language = origCfgLang;
                    window.__CONFIG__.lang = origCfgLang2;
                }
            }
        }"""
    )
    assert lang_throws["bindThrew"] is True
    assert lang_throws["titleThrew"] is True


def test_fe_l2_translation_view_render_replaces_pending_skeleton(page, tmp_path):
    """FE-L2: TranslationView.render() must replace a pending skeleton when non-empty translated text is provided."""
    html = _render_haus_document(tmp_path)
    _mount_with_device(page, html)

    trans_res = page.evaluate(
        """() => {
            const c = document.getElementById('translation-container');
            c.innerHTML = '<span class="skeleton-loader" data-pending="true">Google...</span>';
            window.TranslationView.render({ translated_text: 'Hello world' });
            return {
                hasSkeleton: Boolean(c.querySelector('.skeleton-loader, [data-pending="true"]')),
                wordCount: c.querySelectorAll('span.word').length,
                text: c.textContent.trim(),
            };
        }"""
    )
    assert trans_res["hasSkeleton"] is False
    assert trans_res["wordCount"] == 2
    assert trans_res["text"] == "Hello world"


def _audio_requests(page):
    return [r for r in _captured_requests(page) if r["url"].endswith("/api/v1/audio/synthesize")]


def test_fe_l4_omitted_audio_config_defaults_match_canonical_spec(page, tmp_path):
    """FE-L4: Omitted audio defaults in app.js must match canonical ('joined', 'all', 'none', 'separate')."""
    html_audio = _render_multi_word_doc(tmp_path, omit_audio_mode_keys=True)
    _mount_with_device(page, html_audio)

    # 1. LMB drag across 2 source words without Ctrl -> joined ("Haus Buch") (source_range_mode='all', lmb_chain_mode='joined').
    w0 = page.locator("#source-container span.word").nth(0)
    w1 = page.locator("#source-container span.word").nth(1)
    b0 = w0.bounding_box()
    b1 = w1.bounding_box()
    page.mouse.move(b0["x"] + b0["width"] / 2, b0["y"] + b0["height"] / 2)
    page.mouse.down(button="left")
    page.mouse.move(b1["x"] + b1["width"] / 2, b1["y"] + b1["height"] / 2)
    page.mouse.up(button="left")

    page.wait_for_function(
        "window.requests && window.requests.some(r => String(r.url).endsWith('/api/v1/audio/synthesize'))",
        timeout=2000,
    )
    assert _audio_requests(page)[0]["body"] == {"text": "Haus Buch", "language": "de"}

    # 2. LMB drag across 2 table rows without Ctrl -> NO audio (table_range_mode='none').
    page.evaluate("window.requests.length = 0;")
    r0 = page.locator('#lemma-table tbody tr[data-row-id="0"]').bounding_box()
    r1 = page.locator('#lemma-table tbody tr[data-row-id="1"]').bounding_box()
    page.mouse.move(r0["x"] + 20, r0["y"] + r0["height"] / 2)
    page.mouse.down(button="left")
    page.mouse.move(r1["x"] + 20, r1["y"] + r1["height"] / 2)
    page.mouse.up(button="left")
    assert _audio_requests(page) == []

    # 3. RMB drag-flip across 2 source words -> separate ("house" then "book") (rmb_chain_mode='separate').
    from tests.test_audio_browser import resolve_audio
    page.evaluate("window.requests.length = 0; window.players.length = 0;")
    w0.hover()
    page.mouse.down(button="right")
    w1.hover()
    page.mouse.up(button="right")

    page.wait_for_function(
        "window.requests && window.requests.some(r => String(r.url).endsWith('/api/v1/audio/synthesize'))",
        timeout=2000,
    )
    assert _audio_requests(page)[0]["body"] == {"text": "house", "language": "en"}
    audio_idx = page.evaluate(
        "window.requests.findIndex(r => String(r.url).endsWith('/api/v1/audio/synthesize'))"
    )
    resolve_audio(page, audio_idx)
    page.wait_for_function("window.players.length === 1", timeout=2000)
    page.evaluate("window.players[0].dispatchEvent(new Event('play')); window.players[0].dispatchEvent(new Event('ended'));")
    page.wait_for_function(
        "window.requests.filter(r => String(r.url).endsWith('/api/v1/audio/synthesize')).length === 2",
        timeout=2000,
    )
    assert _audio_requests(page)[1]["body"] == {"text": "book", "language": "en"}


def test_progressive_ipa_morph_delta_survives_rebind_and_invalidates_skeleton_row_html(page, tmp_path):
    """Progressive IPA/morphology deltas must clear is_ipa_pending/is_morph_pending and invalidate cached row_html skeletons."""
    html = _render_multi_word_doc(tmp_path, container_tabs=True)
    _mount_with_device(page, html)

    res = page.evaluate(
        """() => {
            const card = window.WorkspaceTabs.getActiveCard();
            const word = card.words[0];
            word.translation = '';
            word.ipa = '';
            word.morphology = '';
            word.is_pending = true;
            word.pending_provider = 'google';
            word.is_ipa_pending = true;
            word.is_morph_pending = true;
            word.enrich_pending_provider = 'intellifiller';
            word.row_html = null;
            window.AppState.isFinished = false;
            window.WorkspaceTabs.rebindActiveTab();

            const before = {
                transSkel: Boolean(document.querySelector('#lemma-table tbody td.col-translation .skeleton-loader')),
                ipaSkel: Boolean(document.querySelector('#lemma-table tbody td.col-ipa .skeleton-loader')),
                morphSkel: Boolean(document.querySelector('#lemma-table tbody td.col-morphology .skeleton-loader')),
            };

            const deltaPayload = { stage: 'enriching', rows: {} };
            deltaPayload.rows[String(word.row_id)] = {
                row_id: word.row_id,
                token_order: word.token_order,
                sentence_idx: word.sentence_idx,
                ipa: '/haʊs/',
                morphology: 'N.Neut.Sg',
            };
            window.AppState.applyDeltas(deltaPayload);

            const afterDelta = {
                isIpaPending: Boolean(word.is_ipa_pending),
                isMorphPending: Boolean(word.is_morph_pending),
                transSkel: Boolean(document.querySelector('#lemma-table tbody td.col-translation .skeleton-loader')),
                ipaSkel: Boolean(document.querySelector('#lemma-table tbody td.col-ipa .skeleton-loader')),
                morphSkel: Boolean(document.querySelector('#lemma-table tbody td.col-morphology .skeleton-loader')),
                ipaText: (document.querySelector('#lemma-table tbody td.col-ipa')?.textContent || '').trim(),
                morphText: (document.querySelector('#lemma-table tbody td.col-morphology')?.textContent || '').trim(),
            };

            // Also verify cached row_html with skeletons is invalidated on rebindActiveTab even while is_pending stays true.
            word.row_html = '<tr data-row-id="' + word.row_id + '" data-token-order="' + word.token_order + '" data-sentence-idx="' + word.sentence_idx + '" class="highlight-orange"><td class="col-inflected">Haus</td><td class="col-lemma">Haus</td><td class="col-translation"><span class="skeleton-loader" data-pending="true">Google...</span></td><td class="col-ipa"><span class="skeleton-loader" data-pending="true">IntelliFiller...</span></td><td class="col-morphology"><span class="skeleton-loader" data-pending="true">IntelliFiller...</span></td><td class="col-pos"></td><td class="col-gender"></td></tr>';
            window.WorkspaceTabs.rebindActiveTab();

            const afterCachedRebind = {
                ipaSkel: Boolean(document.querySelector('#lemma-table tbody td.col-ipa .skeleton-loader')),
                morphSkel: Boolean(document.querySelector('#lemma-table tbody td.col-morphology .skeleton-loader')),
                ipaText: (document.querySelector('#lemma-table tbody td.col-ipa')?.textContent || '').trim(),
                morphText: (document.querySelector('#lemma-table tbody td.col-morphology')?.textContent || '').trim(),
            };

            return { before, afterDelta, afterCachedRebind };
        }"""
    )
    assert res["before"] == {"transSkel": True, "ipaSkel": True, "morphSkel": True}
    assert res["afterDelta"] == {
        "isIpaPending": False,
        "isMorphPending": False,
        "transSkel": True,
        "ipaSkel": False,
        "morphSkel": False,
        "ipaText": "/haʊs/",
        "morphText": "N.Neut.Sg",
    }
    assert res["afterCachedRebind"] == {
        "ipaSkel": False,
        "morphSkel": False,
        "ipaText": "/haʊs/",
        "morphText": "N.Neut.Sg",
    }


def test_declarative_workspace_tab_bar_defaults_to_chip_2_and_runtime_lang_fails_fast(page, tmp_path):
    """Bare #workspace-tab-bar and SSR #kw-workspace-tab-bar both default to chip [2]; runtime callsites fail fast on missing lang; docked toolbars use --toolbar-bg."""
    import re

    html = _render_multi_word_doc(tmp_path, container_tabs=True)
    # Replace SSR #kw-workspace-tab-bar with web/index.html's empty declarative #workspace-tab-bar before mount.
    html, replaced = re.subn(
        r'<div class="kw-workspace-tab-bar[^"]*" id="kw-workspace-tab-bar">.*?<span id="sse-status-indicator"[^>]*></span></div>',
        '<nav id="workspace-tab-bar" class="kw-tab-bar"></nav>',
        html,
        count=1,
        flags=re.DOTALL,
    )
    assert replaced == 1
    _mount_with_device(page, html)

    # 1. Bare declarative and SSR shells share the reviewed Sentence 1 chip [2] default.
    chip_res = page.evaluate(
        """() => Array.from(document.querySelectorAll('#workspace-tab-bar .kw-tab-chip')).map(el => ({
            seq: el.getAttribute('data-tab-seq'),
            active: el.classList.contains('active'),
        }))"""
    )
    chips_by_seq = {c["seq"]: c["active"] for c in chip_res}
    assert chips_by_seq == {"1": False, "2": True, "3": False}, (
        f"Bare declarative #workspace-tab-bar did not select Sentence 1 chip [2]: {chips_by_seq}"
    )

    # 2. Runtime callsites (switchToTab, rebindActiveTab, LemmaTable.render) must fail fast when language is missing.
    lang_res = page.evaluate(
        """() => {
            const langEl = document.getElementById('session-lang');
            const origLangText = langEl ? langEl.textContent : null;
            const bootEl = document.getElementById('kardenwort-bootstrap');
            const origBootText = bootEl ? bootEl.textContent : null;
            const origAppLang = window.AppState && window.AppState.language;
            const origAppBoot = window.AppState && window.AppState.bootstrap;
            const origCfgLang = window.__CONFIG__ && window.__CONFIG__.language;
            const origCfgLang2 = window.__CONFIG__ && window.__CONFIG__.lang;
            try {
                if (langEl) langEl.textContent = '';
                if (bootEl) bootEl.textContent = '{}';
                if (window.AppState) {
                    window.AppState.language = '';
                    window.AppState.lang = '';
                    window.AppState.bootstrap = {};
                }
                if (window.__CONFIG__) {
                    window.__CONFIG__.language = '';
                    window.__CONFIG__.lang = '';
                }
                const check = (fn) => {
                    try { fn(); return false; } catch (e) { return /Missing session language/.test(String(e)); }
                };
                return {
                    switchThrew: check(() => window.WorkspaceTabs.switchToTab(2, true)),
                    rebindThrew: check(() => window.WorkspaceTabs.rebindActiveTab()),
                    lemmaTableThrew: check(() => window.LemmaTable.render(
                        { selectedRowIds: [] },
                        [{ row_id: 0, token_order: 0, sentence_idx: 1, inflected: 'Haus', lemma: 'Haus', translation: 'house' }]
                    )),
                };
            } finally {
                if (langEl && origLangText !== null) langEl.textContent = origLangText;
                if (bootEl && origBootText !== null) bootEl.textContent = origBootText;
                if (window.AppState) {
                    window.AppState.language = origAppLang;
                    window.AppState.bootstrap = origAppBoot;
                }
                if (window.__CONFIG__) {
                    window.__CONFIG__.language = origCfgLang;
                    window.__CONFIG__.lang = origCfgLang2;
                }
            }
        }"""
    )
    assert lang_res == {"switchThrew": True, "rebindThrew": True, "lemmaTableThrew": True}, (
        f"Runtime callsites bypassed fail-fast getSessionLang(): {lang_res}"
    )

    # 3. Non-hover light/compact docked tab bar must inherit var(--toolbar-bg, ...).
    dock_bgs = page.evaluate(
        """() => {
            document.body.classList.remove('theme-dark');
            document.body.classList.add('theme-light');
            document.body.style.setProperty('--toolbar-bg', 'rgb(210, 220, 230)');
            const bar = document.createElement('div');
            bar.className = 'kw-workspace-tab-bar kw-tab-dock-top';
            document.body.appendChild(bar);
            const topBg = getComputedStyle(bar).backgroundColor;
            bar.className = 'kw-workspace-tab-bar kw-tab-dock-bottom';
            const bottomBg = getComputedStyle(bar).backgroundColor;
            bar.remove();
            return { topBg, bottomBg };
        }"""
    )
    assert dock_bgs == {"topBg": "rgb(210, 220, 230)", "bottomBg": "rgb(210, 220, 230)"}, (
        f"Docked non-hover light toolbar ignored --toolbar-bg: {dock_bgs}"
    )


def test_sse_bfcache_pageshow_and_native_reconnect_resolve_live_token(
    page, tmp_path, running_controller, subscriber_barrier
):
    """SSEBridge handlePageShow, reconnect(), and scheduleNativeReconnect() must resolve live window.API_TOKEN."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zid = "20261128170201"
    _seed_session(server, adapter, zid, pending=False)

    _serve_minimal_sse_harness(page, url)
    try:
        # Part A: pagehide -> rotate window.API_TOKEN -> pageshow must authenticate with rotated token T2.
        page.evaluate(
            """([zid, baseUrl, t1]) => {
                window.__sseTokens = [];
                window.API_TOKEN = t1;
                const origFetch = window.fetch;
                window.fetch = function(input, init) {
                    const hdrs = (init && init.headers) || {};
                    window.__sseTokens.push(hdrs['X-API-Token'] || '');
                    return origFetch.apply(this, arguments);
                };
                window.SSEBridge.connect(zid, baseUrl);
            }""",
            [zid, url, server.api_key],
        )
        page.wait_for_function("window.__sseTokens.length === 1", timeout=5000)
        page.wait_for_function(
            "document.getElementById('sse-status-indicator')?.dataset.status === 'connected'",
            timeout=5000,
        )

        rotated_bfcache = "rotated-bfcache-token-20261128"
        server.api_key = rotated_bfcache
        page.evaluate(
            """(t2) => {
                window.SSEBridge._onPageHide({ persisted: true });
                window.API_TOKEN = t2;
                window.SSEBridge._onPageShow({ persisted: true });
            }""",
            rotated_bfcache,
        )
        page.wait_for_function("window.__sseTokens.length >= 2", timeout=5000)
        assert page.evaluate("window.__sseTokens[window.__sseTokens.length - 1]") == rotated_bfcache, (
            "handlePageShow pinned stale activeToken instead of resolving live window.API_TOKEN"
        )

        # Part B: Native EventSource reconnect() and scheduleNativeReconnect() must resolve live window.API_TOKEN.
        rotated_native = "rotated-native-token-20261128"
        server.api_key = rotated_native
        page.evaluate(
            """([zid, baseUrl, t3]) => {
                window.SSEBridge.disconnect();
                window.__sseTokens.length = 0;
                window.__nativeInstances = [];
                window.EventSource = function FakeEventSource(u) {
                    this.url = u;
                    this.readyState = 0;
                    this.close = function() { this.readyState = 2; };
                    window.__nativeInstances.push(this);
                };
                window.API_TOKEN = '';
                window.SSEBridge.connect(zid, baseUrl);
                // Native stream drops (readyState=2), scheduling native reconnect; token rotates to t3 before reconnect(true).
                const es = window.__nativeInstances[0];
                es.readyState = 2;
                es.onerror(new Error('Native drop'));
                window.API_TOKEN = t3;
                window.SSEBridge.reconnect(true);
            }""",
            [zid, url, rotated_native],
        )
        page.wait_for_function("window.__sseTokens.length >= 1", timeout=5000)
        assert page.evaluate("window.__sseTokens[window.__sseTokens.length - 1]") == rotated_native, (
            "Native reconnect() pinned stale activeToken instead of resolving live window.API_TOKEN"
        )
    finally:
        server.api_key = TOKEN
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(zid, 0)


def test_translation_view_rmb_audio_respects_string_false_and_config_precedence(page, tmp_path):
    """TranslationView.js must evaluate audio_rmb_play via toBoolFlag with window.__CONFIG__ precedence over bootstrap."""
    html = _render_haus_document(tmp_path, rmb_play=True)
    _mount_with_device(page, html)

    word_span = page.locator("#translation-container span.word", has_text="house").first
    expect(word_span).to_be_visible()

    for disabled_val in ("false", "0", False):
        page.evaluate(
            """(val) => {
                window.requests.length = 0;
                window.__CONFIG__ = Object.assign({}, window.__CONFIG__ || {}, { audio_rmb_play: val });
                if (window.AppState && window.AppState.bootstrap && window.AppState.bootstrap.ui_config) {
                    window.AppState.bootstrap.ui_config.audio_rmb_play = true;
                }
            }""",
            disabled_val,
        )
        word_span.click(button="right")
        assert _audio_requests(page) == [], (
            f"TranslationView RMB audio fired when window.__CONFIG__.audio_rmb_play={disabled_val!r}"
        )
