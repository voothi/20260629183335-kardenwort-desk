"""Phase 1 Playwright reproduction tests for FE-H1..FE-H5 and H2a.

Change: 20261208095808-fix-frontend-edits-skeletons-sse-fsm-and-admin-defects (Task 1.1)
"""
import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from kardenwort_events import EventDispatcher
from tests.release_projection_support import checked_controller as running_controller  # noqa: F401
from tests.test_container_watchdog_lifecycle import make_container_html
from tests.test_frontend_sse_lifecycle_contracts import _serve_minimal_sse_harness
from tests.test_phase2_frontend_hygiene_watchdog_ux import _render_real_desk_html
from tests.test_progressive_sse_deduplication import (
    TOKEN,
    _cleanup_page_streams,
    _configure_sqlite_world,
    _seed_session,
    subscriber_barrier,  # noqa: F401
)
from tests.test_release_audit_regressions import TRANSPORT
from tests.test_ui_interactions import extract_desk_js


ROOT = Path(__file__).resolve().parents[1]

HEADERS_MULTI = [
    "TokenOrder",
    "Quotation",
    "WordSource",
    "WordSourceInflectedForm",
    "WordSourcePOS",
    "WordDestination",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "DeskSelected",
]


def _seed_multi_sentence_session(server, adapter, zid: str):
    server.config.read_dict(
        {
            "sentences_mode": {"enabled": "true", "delivery_mode": "container"},
            "rendering": {
                "highlight_same_lemma": "false",
                "filter_selected_only": "false",
                "auto_save_on_edit": "false",
            },
            "triggers": {
                "run_text_translation": "manual",
                "run_lemma_base_translation": "manual",
                "run_lemma_enrichment": "manual",
            },
            "settings": {
                "unify_article_pronoun_lemmas": "false",
                "deduplicate_pos_aware": "true",
            },
        }
    )
    s1 = "Das Haus ist groß."
    s2 = "Das Haus ist neu."
    text = f"{s1}\n{s2}"
    rows = [
        ["1", "Haus", "Haus", "Haus", "NOUN", "дом", "1", s1, "Дом большой.", "0"],
        ["2", "groß", "groß", "groß", "ADJ", "большой", "1", s1, "Дом большой.", "0"],
        ["1", "Haus", "Haus", "Haus", "NOUN", "жилище", "2", s2, "Дом новый.", "0"],
        ["2", "neu", "neu", "neu", "ADJ", "новый", "2", s2, "Дом новый.", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        source_language="de",
        target_language="ru",
        source_raw_text=text,
        text_mode="multi",
        headers=HEADERS_MULTI,
        data_rows=rows,
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": s1,
                "sentence_destination": "Дом большой.",
                "sentence_destination2": "Дом большой.",
                "text_provenance": "live:google",
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "sentence_source": s2,
                "sentence_destination": "Дом новый.",
                "sentence_destination2": "Дом новый.",
                "text_provenance": "live:google",
            },
        ],
    )
    return adapter


def test_fe_h1_saved_inline_edit_persists_across_tab_switch_and_overview_occ_click(
    page, tmp_path, running_controller, subscriber_barrier
):
    """FE-H1: Saved inline edits must survive tab round-trips, Overview data-occ clicks, and active edit tab switches."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zid = "20261209170101"
    _seed_multi_sentence_session(server, adapter, zid)

    page_errors = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.context.set_extra_http_headers({"X-API-Token": server.api_key})

    try:
        page.goto(f"{url}/?session_zid={zid}&seq_num=1", wait_until="domcontentloaded")
        page.wait_for_function("window.__stateReady !== undefined")
        page.evaluate("window.__stateReady")

        # Part A: Edit translation on Sentence 1 card (tab seq 2), save, round-trip to Sentence 2 and back.
        page.evaluate("WorkspaceTabs.switchToTab(2)")
        haus_row_s1 = page.locator('#lemma-table tbody tr[data-row-id]', has_text="Haus").first
        trans_td_s1 = haus_row_s1.locator("td.col-translation")
        trans_td_s1.dblclick()
        editor = trans_td_s1.locator("input.cell-editor")
        editor.fill("edited_house")
        editor.press("Enter")
        assert "dirty" in (trans_td_s1.get_attribute("class") or "")

        page.evaluate("() => window.onSaveClick(false)")
        page.wait_for_function("() => !window.isDirty()")
        assert "dirty" not in (trans_td_s1.get_attribute("class") or "")

        page.evaluate("WorkspaceTabs.switchToTab(3)")
        page.evaluate("WorkspaceTabs.switchToTab(2)")
        haus_trans_after_rt = (
            page.locator('#lemma-table tbody tr[data-row-id]', has_text="Haus")
            .first.locator("td.col-translation .scrollable-cell")
            .inner_text()
            .strip()
        )
        assert haus_trans_after_rt == "edited_house", (
            f"FE-H1: Saved inline edit reverted after tab round-trip: got {haus_trans_after_rt!r}"
        )

        # Part B: Switch to Overview (tab seq 1), click source token for occurrence 1 on data-occ row, then deselect.
        page.evaluate("WorkspaceTabs.switchToTab(1)")
        ov_haus_row = page.locator('#lemma-table tbody tr[data-occ]', has_text="Haus").first
        assert ov_haus_row.count() == 1

        s1_haus_token = page.locator(
            '#source-container .kw-sentence-chunk[data-sentence-idx="1"] span.word[data-lower-clean="haus"]'
        ).first
        s1_haus_token.click()
        ov_trans_selected = ov_haus_row.locator("td.col-translation .scrollable-cell").inner_text().strip()
        assert ov_trans_selected == "edited_house", (
            f"FE-H1: Overview data-occ click reverted saved edit: got {ov_trans_selected!r}"
        )

        # Deselect token -> restoreOccurrenceCell must display updated rolled-up text containing edited_house.
        s1_haus_token.click()
        ov_trans_restored = ov_haus_row.locator("td.col-translation .scrollable-cell").inner_text().strip()
        assert "edited_house" in ov_trans_restored and "дом" not in ov_trans_restored, (
            f"FE-H1: Overview restoreOccurrenceCell reverted to stale data-orig-html: got {ov_trans_restored!r}"
        )

        # Edit directly on Overview while occurrence 1 is selected, save, then deselect & re-select.
        s1_haus_token.click()
        ov_trans_td = ov_haus_row.locator("td.col-translation")
        page.evaluate("() => window.makeEditable(document.querySelector('#lemma-table tbody tr[data-occ] td.col-translation'))")
        ov_editor = ov_trans_td.locator("input.cell-editor")
        ov_editor.fill("overview_edited_house")
        ov_editor.press("Enter")
        page.evaluate("() => window.onSaveClick(false)")
        page.wait_for_function("() => !window.isDirty()")

        s1_haus_token.click()  # deselect
        ov_after_deselect = ov_haus_row.locator("td.col-translation .scrollable-cell").inner_text().strip()
        assert "overview_edited_house" in ov_after_deselect, (
            f"FE-H1: Overview direct edit reverted on deselect: got {ov_after_deselect!r}"
        )
        s1_haus_token.click()  # re-select
        ov_after_reselect = ov_haus_row.locator("td.col-translation .scrollable-cell").inner_text().strip()
        assert ov_after_reselect == "overview_edited_house", (
            f"FE-H1: Overview direct edit reverted on re-select: got {ov_after_reselect!r}"
        )
        s1_haus_token.click()  # clear selection

        # Part C: Active edit must commit cleanly when WorkspaceTabs.switchToTab is invoked directly.
        page.evaluate("WorkspaceTabs.switchToTab(2)")
        lemma_td_s1 = page.locator('#lemma-table tbody tr[data-row-id]', has_text="Haus").first.locator("td.col-lemma")
        lemma_td_s1.dblclick()
        lemma_input = lemma_td_s1.locator("input.cell-editor")
        lemma_input.fill("NeuesHaus")

        # Switch tab WITHOUT pressing Enter or blurring first.
        page.evaluate("WorkspaceTabs.switchToTab(3)")
        assert page.evaluate("window.cancelActiveEdit === null") is True, (
            "FE-H1: switchToTab left dangling active edit closure"
        )
        assert page.evaluate("window.isDirty()") is True, (
            "FE-H1: Active edit was lost instead of committed on switchToTab"
        )
        page.evaluate("WorkspaceTabs.switchToTab(2)")
        lemma_after_return = (
            page.locator('#lemma-table tbody tr[data-row-id]', has_text="NeuesHaus")
            .first.locator("td.col-lemma .scrollable-cell")
            .inner_text()
            .strip()
        )
        assert lemma_after_return == "NeuesHaus"
        assert page_errors == [], f"Unexpected page errors: {page_errors}"
    finally:
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(zid, 0)


def test_h2a_update_recovery_forwards_target_lemma_to_reword(page, tmp_path):
    """H2a: Update recovery must forward target_lemma from unresolved_work into POST /session/reword target_coordinates."""
    html = _render_real_desk_html(
        tmp_path,
        text="Das Haus.",
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=[
            "Haus\tHaus\tHaus\t\t1\t0\t0",
            "Haus\tHäuschen\tHaus\tlittle house\t1\t0\t0",
        ],
        zid="20261209170201",
    )
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))
    page.evaluate(
        """() => {
            window.__rewordPayloads = [];
            let statusCalls = 0;
            window.fetch = function(url, options) {
                const u = String(url);
                if (u.indexOf('/session/status') !== -1) {
                    statusCalls += 1;
                    if (statusCalls === 1) {
                        return Promise.resolve({
                            ok: true,
                            status: 200,
                            json: async () => ({
                                status: 'ok',
                                session_zid: '20261209170201',
                                stage: 'finished',
                                is_finished: true,
                                rows: {},
                                unresolved_work: {
                                    text: { state: 'complete', sentence_indices: [] },
                                    lemmas: [
                                        { sentence_idx: 1, token_order: 0, state: 'missing', target_lemma: 'Haus' }
                                    ]
                                }
                            })
                        });
                    }
                    return Promise.resolve({
                        ok: true,
                        status: 200,
                        json: async () => ({
                            status: 'ok',
                            session_zid: '20261209170201',
                            stage: 'finished',
                            is_finished: true,
                            rows: { '0': { WordDestination: 'house', sentence_idx: 1, token_order: 0, lemma: 'Haus' } },
                            unresolved_work: {
                                text: { state: 'complete', sentence_indices: [] },
                                lemmas: []
                            }
                        })
                    });
                }
                if (u.indexOf('/session/reword') !== -1) {
                    const body = JSON.parse((options && options.body) || '{}');
                    window.__rewordPayloads.push(body);
                    return Promise.resolve({
                        ok: true,
                        status: 200,
                        json: async () => ({
                            ok: true,
                            status: 'success',
                            session_zid: '20261209170201',
                            rows: { '0': { WordDestination: 'house', sentence_idx: 1, token_order: 0, lemma: 'Haus' } }
                        })
                    });
                }
                return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });
            };
            window.__updateDone = false;
            window.onUpdateClick().finally(() => { window.__updateDone = true; });
        }"""
    )
    page.wait_for_function("window.__updateDone === true", timeout=5000)
    payloads = page.evaluate("window.__rewordPayloads")
    assert len(payloads) == 1, f"Expected 1 /session/reword recovery call, got {payloads}"
    coords = payloads[0].get("target_coordinates")
    assert coords == [{"sentence_idx": 1, "token_order": 0, "target_lemma": "Haus"}], (
        f"H2a: target_lemma was dropped from recovery /session/reword payload: {coords}"
    )


def test_fe_h2_terminal_is_finished_preserves_ipa_and_morphology_columns_and_clears_stale_metadata(page, tmp_path):
    """FE-H2: Terminal isFinished cleanup must populate only each cell's semantic column and clean stale metadata atomically."""
    html = _render_real_desk_html(
        tmp_path,
        text="Das Haus und der Baum.",
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tWordSourceIPA\tWordSourceMorphologyAI\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=[
            "Haus\tHaus\tHaus\thouse\t\t\t1\t1\t0",
            "Baum\tBaum\tBaum\t\t\t\t1\t4\t0",
        ],
        zid="20261209170301",
    )
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))
    result = page.evaluate(
        """() => {
            const tr0 = document.querySelector('#lemma-table tbody tr[data-row-id="0"]');
            const tr1 = document.querySelector('#lemma-table tbody tr[data-row-id="1"]');
            const ipaTd0 = tr0.querySelector('td.col-ipa');
            const morphTd0 = tr0.querySelector('td.col-morphology');
            const transTd1 = tr1.querySelector('td.col-translation');

            ipaTd0.setAttribute('title', 'IntelliFiller...');
            ipaTd0.setAttribute('data-provenance', 'stale:prov');
            ipaTd0.setAttribute('data-orig-html', 'stale_ipa');
            ipaTd0.setAttribute('data-orig-title', 'stale_ipa_title');
            ipaTd0.querySelector('.scrollable-cell').innerHTML =
                '<span class="skeleton-loader kw-skeleton-cell" data-pending="true" title="IntelliFiller...">IntelliFiller...</span>';

            morphTd0.setAttribute('title', 'IntelliFiller...');
            morphTd0.setAttribute('data-provenance', 'stale:prov');
            morphTd0.setAttribute('data-orig-html', 'stale_morph');
            morphTd0.setAttribute('data-orig-title', 'stale_morph_title');
            morphTd0.querySelector('.scrollable-cell').innerHTML =
                '<span class="skeleton-loader kw-skeleton-cell" data-pending="true" title="IntelliFiller...">IntelliFiller...</span>';

            transTd1.setAttribute('title', 'Google...');
            transTd1.setAttribute('data-provenance', 'stale:google');
            transTd1.setAttribute('data-orig-html', 'stale_trans');
            transTd1.setAttribute('data-orig-title', 'stale_trans_title');
            const sc1 = transTd1.querySelector('.scrollable-cell');
            sc1.setAttribute('title', 'Google...');
            sc1.setAttribute('data-provenance', 'stale:google');
            sc1.innerHTML =
                '<span class="skeleton-loader kw-skeleton-cell" data-pending="true" title="Google...">Google...</span>';

            window.receiveUpdate({
                stage: 'finished',
                is_finished: true,
                rows: {
                    '0': { trans: 'house', ipa: '/haʊs/', morphology: '', provenance: 'live:google', sentence_idx: 1, token_order: 1 },
                    '1': { trans: '', sentence_idx: 1, token_order: 4 }
                }
            });

            return {
                ipaText: ipaTd0.querySelector('.scrollable-cell').textContent.trim(),
                ipaTitle: ipaTd0.getAttribute('title'),
                ipaProv: ipaTd0.getAttribute('data-provenance'),
                ipaSkels: ipaTd0.querySelectorAll('.skeleton-loader, [data-pending="true"]').length,
                morphText: morphTd0.querySelector('.scrollable-cell').textContent.trim(),
                morphTitle: morphTd0.getAttribute('title'),
                morphProv: morphTd0.getAttribute('data-provenance'),
                morphOrigHtml: morphTd0.getAttribute('data-orig-html'),
                morphOrigTitle: morphTd0.getAttribute('data-orig-title'),
                morphSkels: morphTd0.querySelectorAll('.skeleton-loader, [data-pending="true"]').length,
                trans1Text: sc1.textContent.trim(),
                trans1Title: transTd1.getAttribute('title'),
                trans1Prov: transTd1.getAttribute('data-provenance'),
                trans1OrigHtml: transTd1.getAttribute('data-orig-html'),
                trans1OrigTitle: transTd1.getAttribute('data-orig-title'),
                trans1DivTitle: sc1.getAttribute('title'),
                trans1DivProv: sc1.getAttribute('data-provenance'),
            };
        }"""
    )

    assert result["ipaText"] == "/haʊs/", f"FE-H2: IPA cell overwritten: {result}"
    assert result["ipaTitle"] == "/haʊs/"
    assert result["ipaProv"] is None
    assert result["ipaSkels"] == 0

    assert result["morphText"] == "", f"FE-H2: Morphology cell overwritten with translation: {result}"
    assert result["morphTitle"] is None
    assert result["morphProv"] is None
    assert result["morphOrigHtml"] is None
    assert result["morphOrigTitle"] is None
    assert result["morphSkels"] == 0

    assert result["trans1Text"] == ""
    assert result["trans1Title"] is None
    assert result["trans1Prov"] is None
    assert result["trans1OrigHtml"] is None
    assert result["trans1OrigTitle"] is None
    assert result["trans1DivTitle"] is None
    assert result["trans1DivProv"] is None


def test_fe_h3_watchdog_timeout_clears_card_pending_flags_and_placeholder_text(page):
    """FE-H3: Watchdog timeout must clear card pending flags and placeholder text so rebindActiveTab never re-injects skeletons."""
    cards = [
        {
            "seq_num": 1,
            "sentence_idx": 0,
            "translated_text": "",
            "words": [
                {
                    "row_id": "0",
                    "token_order": 0,
                    "sentence_idx": 1,
                    "lemma": "Haus",
                    "inflected": "Haus",
                    "translation": "",
                    "ipa": "",
                    "morphology": "",
                    "is_pending": True,
                    "is_ipa_pending": True,
                    "is_morph_pending": True,
                    "pending_provider": "google",
                    "enrich_pending_provider": "intellifiller",
                    "row_html": None,
                }
            ],
        },
        {
            "seq_num": 2,
            "sentence_idx": 1,
            "translated_text": "",
            "words": [
                {
                    "row_id": "0",
                    "token_order": 0,
                    "sentence_idx": 1,
                    "lemma": "Haus",
                    "inflected": "Haus",
                    "translation": "",
                    "ipa": "",
                    "morphology": "",
                    "is_pending": True,
                    "is_ipa_pending": True,
                    "is_morph_pending": True,
                    "pending_provider": "google",
                    "enrich_pending_provider": "intellifiller",
                    "row_html": None,
                }
            ],
        },
        {
            "seq_num": 3,
            "sentence_idx": 2,
            "translated_text": "",
            "words": [
                {
                    "row_id": "1",
                    "token_order": 1,
                    "sentence_idx": 2,
                    "lemma": "Baum",
                    "inflected": "Baum",
                    "translation": "",
                    "ipa": "",
                    "morphology": "",
                    "is_pending": True,
                    "is_ipa_pending": True,
                    "is_morph_pending": True,
                    "pending_provider": "google",
                    "enrich_pending_provider": "intellifiller",
                    "row_html": None,
                }
            ],
        },
    ]
    dom_rows = (
        '<tr data-row-id="0" data-token-order="0" data-sentence-idx="1">'
        '<td class="col-inflected" data-col="WordSourceInflectedForm"><div class="scrollable-cell">Haus</div></td>'
        '<td class="col-lemma" data-col="WordSource"><div class="scrollable-cell">Haus</div></td>'
        '<td class="col-translation" data-col="WordDestination"><div class="scrollable-cell"><span class="skeleton-loader kw-skeleton-cell" data-pending="true" title="Google...">Google...</span></div></td>'
        '<td class="col-ipa" data-col="WordSourceIPA"><div class="scrollable-cell"><span class="skeleton-loader kw-skeleton-cell" data-pending="true" title="IntelliFiller...">IntelliFiller...</span></div></td>'
        '<td class="col-morphology" data-col="WordSourceMorphologyAI"><div class="scrollable-cell"><span class="skeleton-loader kw-skeleton-cell" data-pending="true" title="IntelliFiller...">IntelliFiller...</span></div></td>'
        '</tr>'
    )
    dom_trans = '<span class="skeleton-loader" data-pending="true" title="Google...">Google...</span>'

    page.set_content(make_container_html("20261209170401", cards=cards, dom_rows=dom_rows, dom_trans=dom_trans))
    page.evaluate(
        """() => {
            window.fetch = function(url) {
                return Promise.resolve({
                    ok: true,
                    status: 200,
                    json: async () => ({ status: 'success', data: { stage: 'translating', is_finished: false, worker_status: 'running' } }),
                    text: async () => ''
                });
            };
        }"""
    )
    page.evaluate(extract_desk_js())
    assert page.locator(".skeleton-loader").count() >= 4

    # Advance past hard ceiling and trigger watchdog timeout cleanup.
    page.evaluate(
        """() => {
            const ceiling = (window._kwWatchdog && window._kwWatchdog.hardCeilingMs) || 120000;
            window._kwGetActiveElapsedMs = function() { return ceiling + 5000; };
            window.cleanupOrphanSkeletons();
        }"""
    )
    page.wait_for_function("() => window._kwWatchdogResolved === true", timeout=5000)

    state = page.evaluate(
        """() => {
            if (window.WorkspaceTabs && window.WorkspaceTabs.rebindActiveTab) {
                window.WorkspaceTabs.rebindActiveTab();
            }
            const activeSkels = document.querySelectorAll('.skeleton-loader, [data-pending="true"]').length;
            const tableText = (document.getElementById('lemma-table') || {}).innerText || '';
            const transText = (document.getElementById('translation-container') || {}).innerText || '';
            if (window.WorkspaceTabs && window.WorkspaceTabs.switchToTab) {
                window.WorkspaceTabs.switchToTab(3, true);
            }
            const tab3Skels = document.querySelectorAll('.skeleton-loader, [data-pending="true"]').length;
            const tab3Text = (document.getElementById('lemma-table') || {}).innerText || '';
            const cardsList = (window.WorkspaceTabs && window.WorkspaceTabs.getCards)
                ? window.WorkspaceTabs.getCards()
                : [];
            const anyPendingFlag = cardsList.some(c =>
                (c.words || []).some(w => Boolean(w.is_pending || w.is_ipa_pending || w.is_morph_pending))
            );
            return {
                activeSkels,
                tab3Skels,
                tableText,
                transText,
                tab3Text,
                anyPendingFlag,
                pendingCount: window.countPendingSkeletons ? window.countPendingSkeletons() : -1,
            };
        }"""
    )

    assert state["anyPendingFlag"] is False, f"FE-H3: Card pending flags remained true after timeout: {state}"
    assert state["activeSkels"] == 0, f"FE-H3: rebindActiveTab re-injected skeletons: {state}"
    assert state["tab3Skels"] == 0, f"FE-H3: Sibling tab still rendered skeletons: {state}"
    assert "Google..." not in state["tableText"], f"FE-H3: Literal Google... left in table: {state}"
    assert "Google..." not in state["transText"], f"FE-H3: Literal Google... left in translation: {state}"
    assert "IntelliFiller..." not in state["tab3Text"], f"FE-H3: Literal IntelliFiller... left in sibling tab: {state}"
    assert state["pendingCount"] == 0, f"FE-H3: countPendingSkeletons remained non-zero: {state}"


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_fe_h4_flipped_visual_precedence_rainbow_tokens_mod8_and_zero_reflow(page, tmp_path, theme):
    """FE-H4: .flipped must remain visually unambiguous over highlight/pin states with 0px reflow, CSS rainbow tokens, and mod-8 slots."""
    tokens_css = (ROOT / "web/css/tokens.css").read_text(encoding="utf-8")
    # Verify rainbow pin rules in tokens.css use var(--hl-rainbow-0..7) rather than theme-specific hardcoded hex blocks.
    for slot in range(8):
        assert f"var(--hl-rainbow-{slot}" in tokens_css, f"Missing var(--hl-rainbow-{slot}) in tokens.css"
    assert not re.search(r"\.hl-mvp-pin-[0-7][^{]*\{[^}]*box-shadow:\s*0\s+0\s+0\s+2px\s+#", tokens_css), (
        "FE-H4: tokens.css still has hardcoded hex color on .hl-mvp-pin-0..7 instead of var(--hl-rainbow-*)"
    )

    words_text = "Eins zwei drei vier fünf sechs sieben acht neun zehn elf zwölf."
    html = _render_real_desk_html(
        tmp_path,
        text=words_text,
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=[
            f"{w}\t{w}\t{w}\ttr{idx}\t1\t{idx}\t0"
            for idx, w in enumerate(["Eins", "zwei", "drei", "vier", "fünf", "sechs", "sieben", "acht", "neun", "zehn"])
        ],
        zid=f"2026120917050{'1' if theme == 'dark' else '2'}",
        theme=theme,
    )
    variables_css = (ROOT / "web/css/variables.css").read_text(encoding="utf-8")
    table_css = (ROOT / "web/css/table.css").read_text(encoding="utf-8")
    styled_html = html.replace(
        "</head>",
        f"<style>{variables_css}\n{tokens_css}\n{table_css}</style>\n</head>",
    ).replace("<head>", "<head>" + TRANSPORT)

    page.set_viewport_size({"width": 900, "height": 700})
    page.set_content(styled_html)
    page.wait_for_selector("#source-container span.word")

    metrics = page.evaluate(
        """() => {
            const spans = Array.from(document.querySelectorAll('#source-container span.word'));
            const rects = () => spans.map(el => {
                const r = el.getBoundingClientRect();
                return [r.x, r.y, r.width, r.height];
            });
            const sRef = spans[0];
            const sOrangePin = spans[1];
            const sPurple = spans[2];

            // Capture baseline box geometry before toggling classes.
            const beforeRects = rects();

            // Standalone flipped reference style.
            sRef.className = 'word flipped';
            const refStyle = getComputedStyle(sRef);
            const expected = {
                bg: refStyle.backgroundColor,
                color: refStyle.color,
                boxShadow: refStyle.boxShadow,
            };

            // Selected orange + rainbow pinned + flipped.
            sOrangePin.classList.add('highlight-orange', 'highlight-orange-active', 'hl-mvp-pin', 'hl-mvp-pin-0', 'flipped');
            const orangePinStyle = getComputedStyle(sOrangePin);
            const orangePinActual = {
                bg: orangePinStyle.backgroundColor,
                color: orangePinStyle.color,
                boxShadow: orangePinStyle.boxShadow,
            };

            // Selected purple + flipped.
            sPurple.classList.add('highlight-purple', 'highlight-purple-active', 'flipped');
            const purpleStyle = getComputedStyle(sPurple);
            const purpleActual = {
                bg: purpleStyle.backgroundColor,
                color: purpleStyle.color,
                boxShadow: purpleStyle.boxShadow,
            };

            const afterRects = rects();

            // Hand Tool / text selection mode must still clear flipped highlight cleanly.
            document.body.classList.add('text-selection-mode-active');
            const handToolStyle = getComputedStyle(sOrangePin);
            const handToolBg = handToolStyle.backgroundColor;
            const handToolShadow = handToolStyle.boxShadow;
            document.body.classList.remove('text-selection-mode-active');

            return {
                expected,
                orangePinActual,
                purpleActual,
                beforeRects,
                afterRects,
                handToolBg,
                handToolShadow,
            };
        }"""
    )

    assert metrics["orangePinActual"] == metrics["expected"], (
        f"FE-H4 ({theme}): .flipped masked by .highlight-orange-active/.hl-mvp-pin-0: "
        f"actual={metrics['orangePinActual']} expected={metrics['expected']}"
    )
    assert metrics["purpleActual"] == metrics["expected"], (
        f"FE-H4 ({theme}): .flipped masked by .highlight-purple-active: "
        f"actual={metrics['purpleActual']} expected={metrics['expected']}"
    )
    for idx, (before, after) in enumerate(zip(metrics["beforeRects"], metrics["afterRects"])):
        for axis, (b_val, a_val) in enumerate(zip(before, after)):
            assert abs(a_val - b_val) < 0.01, (
                f"FE-H4 ({theme}): Token {idx} shifted on axis {axis}: {b_val} -> {a_val}"
            )
    assert metrics["handToolBg"] in ("rgba(0, 0, 0, 0)", "transparent")
    assert metrics["handToolShadow"] == "none"

    # Verify mvpN > 8 wraps modulo 8 and leaves zero orphaned classes on clear.
    mod8_html = re.sub(r'data-bookmarks="\d+"', 'data-bookmarks="10"', styled_html)
    mod8_html = re.sub(r'data-rainbow="\d+"', 'data-rainbow="1"', mod8_html)
    mod8_html = re.sub(r'data-enabled="\d+"', 'data-enabled="1"', mod8_html)
    page.set_content(mod8_html)
    page.wait_for_selector("#source-container span.word")
    mod8_res = page.evaluate(
        """() => {
            window.buildLcIndex();
            const spans = Array.from(document.querySelectorAll('#source-container span.word')).slice(0, 10);
            spans.forEach(sp => window.pinTokenToMVP(sp));
            const pinClasses = spans.map(sp =>
                Array.from(sp.classList).filter(c => c.indexOf('hl-mvp-pin-') === 0)
            );
            const invalidClasses = pinClasses.flat().filter(c => {
                const n = Number(c.replace('hl-mvp-pin-', ''));
                return isNaN(n) || n < 0 || n >= 8;
            });
            window.clearMVPBookmarks();
            const remainingAfterClear = Array.from(document.querySelectorAll('[class*="hl-mvp-pin"]')).length;
            return { pinClasses, invalidClasses, remainingAfterClear };
        }"""
    )
    assert mod8_res["invalidClasses"] == [], f"FE-H4: Rainbow pin slot exceeded 0..7: {mod8_res}"
    assert mod8_res["remainingAfterClear"] == 0, f"FE-H4: Orphaned pin classes left after clear: {mod8_res}"


def test_fe_h5_multiplex_sse_forced_reconnect_recovery_isolation_resync_token_and_fallback(
    page, tmp_path, running_controller, subscriber_barrier
):
    """FE-H5: Forced reconnect recovery, per-tab applyEvent isolation, rotated resync_required token, and lock fallback proxy."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    z_leader = "20261209170601"
    z_follower = "20261209170602"
    _seed_session(server, adapter, z_leader, pending=False)
    _seed_session(server, adapter, z_follower, pending=False)

    follower = page.context.new_page()
    fallback_page = page.context.new_page()
    follower_page_errors = []
    follower.on("pageerror", lambda exc: follower_page_errors.append(str(exc)))

    try:
        _serve_minimal_sse_harness(page, url)
        _serve_minimal_sse_harness(follower, url)

        # Install reconcileStreamMembership spies + event capture on both tabs.
        for p in (page, follower):
            p.evaluate(
                """() => {
                    window.__reconcileCalls = [];
                    window.__events = [];
                    window.__throwOnUpdate = false;
                    window.reconcileStreamMembership = function(ctx) {
                        window.__reconcileCalls.push(ctx);
                        return Promise.resolve();
                    };
                    window.receiveUpdate = function(ev) {
                        if (window.__throwOnUpdate) {
                            throw new Error('Synthetic local applyEvent error');
                        }
                        window.__events.push(ev);
                    };
                }"""
            )

        # Connect leader then follower to shared multiplexed stream.
        page.evaluate("([z, u, t]) => window.SSEBridge.connect(z, u, t)", [z_leader, url, TOKEN])
        page.wait_for_function("document.getElementById('sse-status-indicator')?.dataset.status === 'connected'")
        assert page.evaluate("window.SSEBridge.getMultiplexRole()") == "leader"

        follower.evaluate("([z, u, t]) => window.SSEBridge.connect(z, u, t)", [z_follower, url, TOKEN])
        follower.wait_for_function("document.getElementById('sse-status-indicator')?.dataset.status === 'connected'")
        assert follower.evaluate("window.SSEBridge.getMultiplexRole()") == "follower"
        assert subscriber_barrier.wait_for_count(z_leader, lambda n: n == 1) == 1
        assert subscriber_barrier.wait_for_count(z_follower, lambda n: n == 1) == 1

        # Part A: Forced reconnect (follower requests force: true) must trigger committed recovery on BOTH leader & follower.
        page.evaluate("() => { window.__reconcileCalls = []; }")
        follower.evaluate("() => { window.__reconcileCalls = []; }")
        follower.evaluate("() => window.SSEBridge.getActiveSource().reconnectNow(true)")

        page.wait_for_function(
            "() => window.__reconcileCalls.some(c => c && c.refreshStatus === true)",
            timeout=5000,
        )
        follower.wait_for_function(
            "() => window.__reconcileCalls.some(c => c && c.refreshStatus === true)",
            timeout=5000,
        )

        # Part B: Leader applyEvent throw must stay isolated to leader while follower continues receiving live events.
        page.evaluate("() => { window.__throwOnUpdate = true; }")
        dispatcher = EventDispatcher.get_instance()
        dispatcher.publish(z_leader, {"stage": "enrichment", "marker": "leader-throws"})
        page.wait_for_function(
            "() => document.getElementById('sse-status-indicator')?.dataset.status === 'error'",
            timeout=5000,
        )
        assert follower.evaluate("document.getElementById('sse-status-indicator')?.dataset.status") == "connected", (
            "FE-H5: Leader applyEvent exception killed healthy follower tab"
        )
        dispatcher.publish(z_follower, {"stage": "enrichment", "marker": "follower-survives"})
        follower.wait_for_function(
            "() => window.__events.some(e => e.marker === 'follower-survives')",
            timeout=5000,
        )

        # Follower applyEvent throw must stay local without uncaught pageerror and keep leader healthy.
        page.evaluate("() => { window.__throwOnUpdate = false; }")
        follower.evaluate("() => { window.__throwOnUpdate = true; }")
        dispatcher.publish(z_follower, {"stage": "enrichment", "marker": "follower-throws"})
        follower.wait_for_function(
            "() => document.getElementById('sse-status-indicator')?.dataset.status === 'error'",
            timeout=5000,
        )
        assert follower_page_errors == [], f"FE-H5: Follower handler throw escaped uncaught: {follower_page_errors}"
        dispatcher.publish(z_leader, {"stage": "enrichment", "marker": "leader-still-receives"})
        page.wait_for_function(
            "() => window.__events.some(e => e.marker === 'leader-still-receives')",
            timeout=5000,
        )

        # Part C: resync_required must reconnect with rotated live global token (resolveReconnectToken), not stale token.
        _cleanup_page_streams(follower)
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(z_leader, 0)
        subscriber_barrier.flush_closed_peers(z_follower, 0)

        _serve_minimal_sse_harness(fallback_page, url)
        fallback_page.evaluate(
            """([zid, baseUrl]) => {
                window.__seenResyncTokens = [];
                const encoder = new TextEncoder();
                let attempt = 0;
                window.API_TOKEN = 'tok-initial';
                window.fetch = function(u, init) {
                    attempt += 1;
                    const hdrs = (init && init.headers) || {};
                    window.__seenResyncTokens.push(hdrs['X-API-Token'] || '');
                    let sent = false;
                    return Promise.resolve({
                        ok: true,
                        status: 200,
                        headers: new Headers({'Content-Type': 'text/event-stream'}),
                        body: {
                            getReader() {
                                return {
                                    read() {
                                        if (attempt === 1 && !sent) {
                                            sent = true;
                                            window.API_TOKEN = 'tok-rotated';
                                            return Promise.resolve({
                                                done: false,
                                                value: encoder.encode('data: {"type":"resync_required"}\\n\\n')
                                            });
                                        }
                                        return new Promise(() => {});
                                    },
                                    cancel() { return Promise.resolve(); }
                                };
                            }
                        }
                    });
                };
                window.SSEBridge.connect(zid, baseUrl, 'tok-initial');
            }""",
            [z_leader, url],
        )
        fallback_page.wait_for_function("() => window.__seenResyncTokens.length >= 2", timeout=3000)
        resync_tokens = fallback_page.evaluate(
            """() => {
                window.SSEBridge.disconnect();
                return window.__seenResyncTokens;
            }"""
        )
        assert resync_tokens[:2] == ["tok-initial", "tok-rotated"], (
            f"FE-H5: resync_required reused stale token instead of rotated live token: {resync_tokens}"
        )

        # Part D: Lock-rejection fallback proxy must expose flushEarlyMessages & pendingReconnect and execute queued reconnect/messages.
        fallback_meta = fallback_page.evaluate(
            """([zid, baseUrl]) => {
                let rejectLock;
                let busInstance = null;
                const OrigBC = window.BroadcastChannel;
                window.BroadcastChannel = function(name) {
                    const ch = new OrigBC(name);
                    busInstance = ch;
                    return ch;
                };
                navigator.locks.request = function() {
                    return new Promise((_, reject) => { rejectLock = reject; });
                };
                window.__fallbackFetchUrls = [];
                window.fetch = function(u) {
                    window.__fallbackFetchUrls.push(String(u));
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

                const proxy = window.SSEBridge.connect(zid, baseUrl, 'tok-fallback');
                window.__fallbackProxy = proxy;
                const hasFlushMethod = typeof proxy.flushEarlyMessages === 'function';
                const hasPendingProp = 'pendingReconnect' in proxy;

                // Queue an early subscriber message AND a forced reconnect while role === 'electing'.
                if (busInstance && typeof busInstance.onmessage === 'function') {
                    busInstance.onmessage({
                        data: { type: 'subscribe', tabId: 'early-follower-1', sessionZid: '20261209170699' }
                    });
                }
                proxy.reconnectNow(true);
                const pendingBeforeReject = proxy.pendingReconnect;

                rejectLock(new Error('Web Locks unavailable'));
                return { hasFlushMethod, hasPendingProp, pendingBeforeReject };
            }""",
            [z_leader, url],
        )
        fallback_page.wait_for_function(
            "() => window.__fallbackFetchUrls.length >= 1 && window.__fallbackProxy.getRole() === 'leader'",
            timeout=3000,
        )
        fallback_after = fallback_page.evaluate(
            """() => {
                const res = {
                    pendingAfterFallback: window.__fallbackProxy.pendingReconnect,
                    fetchUrls: window.__fallbackFetchUrls.slice(),
                };
                window.SSEBridge.disconnect();
                return res;
            }"""
        )
        fallback_result = {**fallback_meta, **fallback_after}
        assert fallback_result["hasFlushMethod"] is True, f"FE-H5: proxy missing flushEarlyMessages: {fallback_result}"
        assert fallback_result["hasPendingProp"] is True, f"FE-H5: proxy missing pendingReconnect: {fallback_result}"
        assert fallback_result["pendingBeforeReject"] == {"force": True}
        assert fallback_result["pendingAfterFallback"] is None, (
            f"FE-H5: pendingReconnect was not drained on lock fallback: {fallback_result}"
        )
        assert any("20261209170699" in u for u in fallback_result["fetchUrls"]), (
            f"FE-H5: Early subscribe message was dropped on lock fallback: {fallback_result}"
        )
        assert len(fallback_result["fetchUrls"]) >= 2, (
            f"FE-H5: Queued forced pendingReconnect was not executed on lock fallback: {fallback_result}"
        )
    finally:
        for p in (fallback_page, follower, page):
            if not p.is_closed():
                _cleanup_page_streams(p)
                if p is not page:
                    p.close()
        subscriber_barrier.flush_closed_peers(z_leader, 0)
        subscriber_barrier.flush_closed_peers(z_follower, 0)


def test_overview_merged_row_rollup_preserves_siblings_on_ssr_sparse_appstate(
    page, tmp_path, running_controller, subscriber_barrier
):
    """Task 1.1: Editing occurrence #1 in an SSR session with sparse AppState.rows must preserve sibling translation, morphology, and pos on Overview."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zid = "20261210083001"
    server.config.read_dict(
        {
            "sentences_mode": {"enabled": "true", "delivery_mode": "container"},
            "rendering": {
                "highlight_same_lemma": "false",
                "filter_selected_only": "false",
                "auto_save_on_edit": "false",
            },
            "triggers": {
                "run_text_translation": "manual",
                "run_lemma_base_translation": "manual",
                "run_lemma_enrichment": "manual",
            },
            "settings": {
                "unify_article_pronoun_lemmas": "false",
                "deduplicate_pos_aware": "false",
            },
        }
    )
    headers = [
        "TokenOrder",
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordSourcePOS",
        "WordSourceMorphologyAI",
        "WordDestination",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "DeskSelected",
    ]
    s1 = "Das Haus ist groß."
    s2 = "Im Haus wohnt er."
    rows = [
        ["1", "Haus", "Haus", "Haus", "NOUN", "Nom.Sg", "house", "1", s1, "The house is big.", "0"],
        ["1", "Haus", "Haus", "Haus", "NOUN", "Dat.Sg", "home", "2", s2, "He lives at home.", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        source_language="de",
        target_language="en",
        source_raw_text=f"{s1}\n{s2}",
        text_mode="multi",
        headers=headers,
        data_rows=rows,
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": s1,
                "sentence_destination": "The house is big.",
                "sentence_destination2": "The house is big.",
                "text_provenance": "live:google",
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "sentence_source": s2,
                "sentence_destination": "He lives at home.",
                "sentence_destination2": "He lives at home.",
                "text_provenance": "live:google",
            },
        ],
    )

    page_errors = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.context.set_extra_http_headers({"X-API-Token": server.api_key})

    try:
        page.goto(f"{url}/?session_zid={zid}&seq_num=1", wait_until="domcontentloaded")
        page.wait_for_function("window.__stateReady !== undefined")
        page.evaluate("window.__stateReady")

        # Pure helper unit contract: sparse AppState.rows with only occurrence #1 ("10") preserves sibling "20" across translation, morphology, pos.
        helper_res = page.evaluate(
            """() => {
                const wordObj = {
                    row_id: '10',
                    all_row_ids: ['10', '20'],
                    lemma: 'Haus',
                    occurrence_data: {
                        '1': { form: 'Haus', trans: 'house', morph: 'Nom.Sg', pos: 'NOUN' },
                        '5': { form: 'Haus', trans: 'home', morph: 'Dat.Sg', pos: 'PROPN' },
                    },
                    translation: 'house, home',
                    morphology: 'Nom.Sg; Dat.Sg',
                    pos: 'NOUN, PROPN',
                };
                const sparseRows = {
                    '10': { row_id: '10', lemma: 'Haus', trans: 'mansion', morphology: 'Acc.Sg', pos: 'VERB' },
                };
                return {
                    trans: window.resolveMergedOverviewFieldValues(wordObj, sparseRows, 'translation'),
                    morph: window.resolveMergedOverviewFieldValues(wordObj, sparseRows, 'morphology'),
                    pos: window.resolveMergedOverviewFieldValues(wordObj, sparseRows, 'pos'),
                };
            }"""
        )
        assert helper_res == {
            "trans": "mansion, home",
            "morph": "Acc.Sg; Dat.Sg",
            "pos": "VERB, PROPN",
        }, f"resolveMergedOverviewFieldValues truncated siblings: {helper_res}"

        # Simulate SSR finished session where AppState.rows starts empty, then edit occurrence #1 on Sentence 1 and switch to Overview.
        page.evaluate("() => { window.AppState.rows = {}; }")
        page.evaluate("WorkspaceTabs.switchToTab(2)")
        haus_row_s1 = page.locator('#lemma-table tbody tr[data-row-id]', has_text="Haus").first
        trans_td_s1 = haus_row_s1.locator("td.col-translation")
        trans_td_s1.dblclick()
        editor = trans_td_s1.locator("input.cell-editor")
        editor.fill("mansion")
        editor.press("Enter")

        page.evaluate("() => window.onSaveClick(false)")
        page.wait_for_function("() => !window.isDirty()")

        sparse_info = page.evaluate(
            """() => {
                const keys = Object.keys(window.AppState.rows || {});
                const firstRow = keys.length ? window.AppState.rows[keys[0]] : null;
                return { keys, seededLemma: firstRow ? firstRow.lemma : null };
            }"""
        )
        assert len(sparse_info["keys"]) == 1, f"Expected sparse AppState.rows with 1 edited occurrence, got {sparse_info}"
        assert sparse_info["seededLemma"] == "Haus", f"Expected syncCommittedDeltaToAppRows to seed lemma: {sparse_info}"

        # Switch to Overview -> bindCardWordsToTbody must merge sparse AppState.rows with sibling occurrence_data without truncating "home", morphology, or pos.
        page.evaluate("WorkspaceTabs.switchToTab(1)")
        ov_cells = page.evaluate(
            """() => {
                const tr = document.querySelector('#lemma-table tbody tr[data-all-row-ids]');
                return {
                    trans: tr.querySelector('td.col-translation .scrollable-cell').textContent.trim(),
                    morph: tr.querySelector('td.col-morphology .scrollable-cell').textContent.trim(),
                    pos: tr.querySelector('td.col-pos .scrollable-cell').textContent.trim(),
                };
            }"""
        )
        assert ov_cells["trans"] == "mansion, home", f"Overview translation truncated sibling: {ov_cells}"
        assert "Nom.Sg" in ov_cells["morph"] and "Dat.Sg" in ov_cells["morph"], (
            f"Overview morphology truncated sibling: {ov_cells}"
        )
        assert ov_cells["pos"], f"Overview pos unexpectedly cleared: {ov_cells}"
        assert page_errors == [], f"Unexpected page errors: {page_errors}"
    finally:
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(zid, 0)


def test_async_sentence2_save_updates_live_merged_overview_row_and_lemma_ipa(
    page, tmp_path, running_controller, subscriber_barrier
):
    """Task 1.2: Async save from Sentence 2+ resolving after switching to Overview updates merged Overview <tr> via data-all-row-ids including col-lemma & col-ipa."""
    url, server, adapter = running_controller
    _configure_sqlite_world(server, adapter, tmp_path)
    zid = "20261210083002"
    server.config.read_dict(
        {
            "sentences_mode": {"enabled": "true", "delivery_mode": "container"},
            "rendering": {
                "highlight_same_lemma": "false",
                "filter_selected_only": "false",
                "auto_save_on_edit": "false",
            },
            "triggers": {
                "run_text_translation": "manual",
                "run_lemma_base_translation": "manual",
                "run_lemma_enrichment": "manual",
            },
            "settings": {
                "unify_article_pronoun_lemmas": "false",
                "deduplicate_pos_aware": "true",
            },
        }
    )
    headers = [
        "TokenOrder",
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordSourceIPA",
        "WordSourcePOS",
        "WordDestination",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "DeskSelected",
    ]
    s1 = "Das Haus ist groß."
    s2 = "Das Haus ist neu."
    rows = [
        ["1", "Haus", "Haus", "Haus", "/haʊs/", "NOUN", "house", "1", s1, "House 1.", "0"],
        ["1", "Haus", "Haus", "Haus", "/haʊs/", "NOUN", "home", "2", s2, "House 2.", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        source_language="de",
        target_language="en",
        source_raw_text=f"{s1}\n{s2}",
        text_mode="multi",
        headers=headers,
        data_rows=rows,
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": s1,
                "sentence_destination": "House 1.",
                "sentence_destination2": "House 1.",
                "text_provenance": "live:google",
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "sentence_source": s2,
                "sentence_destination": "House 2.",
                "sentence_destination2": "House 2.",
                "text_provenance": "live:google",
            },
        ],
    )

    page_errors = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.context.set_extra_http_headers({"X-API-Token": server.api_key})

    try:
        page.goto(f"{url}/?session_zid={zid}&seq_num=1", wait_until="domcontentloaded")
        page.wait_for_function("window.__stateReady !== undefined")
        page.evaluate("window.__stateReady")

        # Hold /session/save responses in flight until we explicitly release them after switching to Overview.
        page.evaluate(
            """() => {
                const origFetch = window.fetch.bind(window);
                window.__pendingSaveGates = [];
                window.fetch = function(u, opts) {
                    if (String(u).indexOf('/session/save') !== -1) {
                        const realPromise = origFetch(u, opts);
                        return new Promise((resolve, reject) => {
                            window.__pendingSaveGates.push(() => realPromise.then(resolve, reject));
                        });
                    }
                    return origFetch(u, opts);
                };
            }"""
        )

        # Edit secondary occurrence (Sentence 2, tab seq 3): change translation ("home" -> "cabin") and lemma ("Haus" -> "Heim").
        page.evaluate("WorkspaceTabs.switchToTab(3)")
        s2_row = page.locator('#lemma-table tbody tr[data-row-id]', has_text="Haus").first
        s2_row_id = s2_row.get_attribute("data-row-id")
        trans_td_s2 = s2_row.locator("td.col-translation")
        trans_td_s2.dblclick()
        trans_td_s2.locator("input.cell-editor").fill("cabin")
        trans_td_s2.locator("input.cell-editor").press("Enter")

        lemma_td_s2 = s2_row.locator("td.col-lemma")
        lemma_td_s2.dblclick()
        lemma_td_s2.locator("input.cell-editor").fill("Heim")
        lemma_td_s2.locator("input.cell-editor").press("Enter")

        # Start async save and IMMEDIATELY switch to Overview before /session/save resolves.
        page.evaluate("() => { window.__savePromise = window.onSaveClick(false); }")
        page.wait_for_function("() => window.__pendingSaveGates.length === 1")
        page.evaluate("WorkspaceTabs.switchToTab(1)")

        # Verify Overview row's primary data-row-id != s2_row_id while data-all-row-ids contains s2_row_id.
        ov_ids = page.evaluate(
            """() => {
                const tr = document.querySelector('#lemma-table tbody tr[data-all-row-ids]');
                return { primary: tr.getAttribute('data-row-id'), all: tr.getAttribute('data-all-row-ids') };
            }"""
        )
        assert ov_ids["primary"] != s2_row_id and s2_row_id in ov_ids["all"].split(","), (
            f"Expected secondary row_id {s2_row_id} in data-all-row-ids: {ov_ids}"
        )

        # Now release the in-flight /session/save while viewing Overview!
        page.evaluate("() => { window.__pendingSaveGates.shift()(); }")
        page.wait_for_function("() => !window.isDirty()")

        live_ov = page.evaluate(
            """() => {
                const tr = document.querySelector('#lemma-table tbody tr[data-all-row-ids]');
                const transTd = tr.querySelector('td.col-translation');
                const lemmaTd = tr.querySelector('td.col-lemma');
                const ipaTd = tr.querySelector('td.col-ipa');
                return {
                    transText: transTd.querySelector('.scrollable-cell').textContent.trim(),
                    transOrigHtml: transTd.getAttribute('data-orig-html'),
                    occJson: JSON.parse(tr.getAttribute('data-occ') || '{}'),
                    lemmaText: lemmaTd.querySelector('.scrollable-cell').textContent.trim(),
                    lemmaOrigText: lemmaTd.getAttribute('data-orig-text'),
                    ipaText: ipaTd.querySelector('.scrollable-cell').textContent.trim(),
                };
            }"""
        )
        assert live_ov["transText"] == "house, cabin", f"Live Overview translation did not update: {live_ov}"
        assert live_ov["transOrigHtml"] == "house, cabin", f"Live Overview data-orig-html stale: {live_ov}"
        assert any(v.get("trans") == "cabin" for v in live_ov["occJson"].values()), (
            f"Live Overview data-occ was not synced for Sentence 2: {live_ov}"
        )
        assert live_ov["lemmaText"] == "Heim", f"Live Overview col-lemma textContent stayed stale: {live_ov}"
        assert live_ov["lemmaOrigText"] == "Heim", f"Live Overview col-lemma data-orig-text stayed stale: {live_ov}"

        # Also verify col-ipa live textContent refresh when a Sentence 2 IPA delta acknowledges while viewing Overview.
        ipa_live = page.evaluate(
            """([secRowId]) => {
                // Inject an IPA edit delta targeting secondary occurrence and commit via mocked /session/save ack.
                const tr = document.querySelector('#lemma-table tbody tr[data-all-row-ids]');
                const ipaTd = tr.querySelector('td.col-ipa');
                const origFetch = window.fetch;
                window.fetch = function(u) {
                    if (String(u).indexOf('/session/save') !== -1) {
                        return Promise.resolve({
                            ok: true,
                            status: 200,
                            json: async () => ({ ok: true, status: 'success', revision: 99 })
                        });
                    }
                    return origFetch.apply(this, arguments);
                };
                // Simulate editing IPA on Sentence 2 by switching, marking via makeEditable on Sentence 2 IPA cell, saving, and immediately switching to Overview.
                window.WorkspaceTabs.switchToTab(3);
                const s2Tr = document.querySelector('#lemma-table tbody tr[data-row-id="' + secRowId + '"]');
                const s2IpaTd = s2Tr.querySelector('td.col-ipa');
                window.makeEditable(s2IpaTd);
                const inp = s2IpaTd.querySelector('input.cell-editor');
                inp.value = '/haɪm/';
                inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
                const p = window.onSaveClick(false);
                window.WorkspaceTabs.switchToTab(1);
                return p.then(() => {
                    const ovTr = document.querySelector('#lemma-table tbody tr[data-all-row-ids]');
                    const ovIpaTd = ovTr.querySelector('td.col-ipa');
                    return {
                        ipaText: ovIpaTd.querySelector('.scrollable-cell').textContent.trim(),
                        ipaOrigHtml: ovIpaTd.getAttribute('data-orig-html'),
                        ipaTitle: ovIpaTd.getAttribute('title'),
                    };
                });
            }""",
            [s2_row_id],
        )
        assert ipa_live["ipaText"] == "/haɪm/", f"Live Overview col-ipa textContent stayed stale: {ipa_live}"
        assert ipa_live["ipaOrigHtml"] == "/haɪm/", f"Live Overview col-ipa data-orig-html stale: {ipa_live}"
        assert ipa_live["ipaTitle"] == "/haɪm/", f"Live Overview col-ipa title stale: {ipa_live}"
        assert page_errors == [], f"Unexpected page errors: {page_errors}"
    finally:
        _cleanup_page_streams(page)
        subscriber_barrier.flush_closed_peers(zid, 0)


def test_normalize_shared_membership_preserves_three_part_constituent_keys(page, tmp_path):
    """Task 1.3: normalizeSharedMembership preserves 's:t:lemma' constituent keys without overwriting '1:2:zu' with '1:2:dem'."""
    html = _render_real_desk_html(
        tmp_path,
        text="Ich gehe zum Haus.",
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=[
            "zum\tzu\tzum\tto\t1\t2\t0",
            "zum\tdem\tzum\tthe\t1\t2\t0",
            "Haus\tHaus\tHaus\thouse\t1\t3\t0",
        ],
        zid="20261210083003",
    )
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))
    result = page.evaluate(
        """() => {
            const payload = {
                occurrences: {
                    '1:2:zu': { sentence_index: 1, token_order: 2, lemma: 'zu', target_lemma: 'zu', pos: 'ADP', selected: true },
                    '1:2:dem': { sentence_index: 1, token_order: 2, lemma: 'dem', target_lemma: 'dem', pos: 'DET', selected: false },
                    '1:3': { sentence_index: 1, token_order: 3, lemma: 'haus', pos: 'NOUN', selected: true },
                },
                overview_selections: {},
            };
            const normalized = window.normalizeSharedMembership(payload);
            window.applySharedSelection(payload);
            const rows = Array.from(document.querySelectorAll('#lemma-table tbody tr[data-row-id]'));
            const rowStates = {};
            rows.forEach(tr => {
                const lem = tr.querySelector('td.col-lemma .scrollable-cell').textContent.trim().toLowerCase();
                rowStates[lem] = tr.classList.contains('selected');
            });
            return {
                normalizedOcc: normalized.occurrences,
                stateOcc: Object.assign({}, window.AppState.selectedOccurrences),
                rowStates,
            };
        }"""
    )
    assert result["normalizedOcc"] == {
        "1:2:zu": True,
        "1:2:dem": False,
        "1:3": True,
    }, f"normalizeSharedMembership collapsed shared keys: {result}"
    assert result["rowStates"]["zu"] is True, f"Shared constituent 'zu' lost selection: {result}"
    assert result["rowStates"]["dem"] is False, f"Shared constituent 'dem' incorrectly selected: {result}"
    assert result["rowStates"]["haus"] is True, f"Single-lemma '1:3' selection broken: {result}"
    assert result["stateOcc"].get("1:2:zu") is True and not result["stateOcc"].get("1:2:dem")
    assert result["stateOcc"].get("1:3") is True


def test_strip_skeleton_placeholder_node_preserves_td_and_scrollable_cell(page, tmp_path):
    """Task 1.4: stripSkeletonPlaceholderNode must strip data-pending and nested placeholder spans without deleting <td> or .scrollable-cell."""
    html = _render_real_desk_html(
        tmp_path,
        text="Das Haus.",
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tWordSourceIPA\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=["Haus\tHaus\tHaus\t\t\t1\t1\t0"],
        zid="20261210083004",
    )
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))
    result = page.evaluate(
        """() => {
            const tr = document.querySelector('#lemma-table tbody tr[data-row-id="0"]');
            const transTd = tr.querySelector('td.col-translation');
            const ipaTd = tr.querySelector('td.col-ipa');
            const ipaScroll = ipaTd.querySelector('.scrollable-cell');

            // Case 1: <td> itself carries data-pending="true" and has nested .skeleton-loader span
            transTd.setAttribute('data-pending', 'true');
            transTd.setAttribute('title', 'Google...');
            transTd.setAttribute('data-provenance', 'stale:google');
            transTd.querySelector('.scrollable-cell').innerHTML =
                '<span class="skeleton-loader kw-skeleton-cell" data-pending="true">Google...</span>';

            // Case 2: .scrollable-cell carries data-pending="true"
            ipaScroll.setAttribute('data-pending', 'true');
            ipaScroll.setAttribute('title', 'IntelliFiller...');
            ipaScroll.innerHTML =
                '<span class="skeleton-loader kw-skeleton-cell" data-pending="true">IntelliFiller...</span>';

            window.stripSkeletonPlaceholderNode(transTd);
            window.stripSkeletonPlaceholderNode(ipaScroll);

            return {
                transTdAttached: tr.contains(transTd),
                transTdPending: transTd.getAttribute('data-pending'),
                transTdTitle: transTd.getAttribute('title'),
                transTdSkels: transTd.querySelectorAll('.skeleton-loader, [data-pending="true"]').length,
                transScrollAttached: transTd.contains(transTd.querySelector('.scrollable-cell')),
                ipaTdAttached: tr.contains(ipaTd),
                ipaScrollAttached: ipaTd.contains(ipaScroll),
                ipaScrollPending: ipaScroll.getAttribute('data-pending'),
                ipaScrollTitle: ipaScroll.getAttribute('title'),
                ipaSkels: ipaTd.querySelectorAll('.skeleton-loader, [data-pending="true"]').length,
            };
        }"""
    )
    assert result["transTdAttached"] is True, f"stripSkeletonPlaceholderNode removed <td> from <tr>: {result}"
    assert result["transScrollAttached"] is True, f"stripSkeletonPlaceholderNode removed .scrollable-cell: {result}"
    assert result["transTdPending"] is None
    assert result["transTdTitle"] is None
    assert result["transTdSkels"] == 0
    assert result["ipaTdAttached"] is True
    assert result["ipaScrollAttached"] is True, f"stripSkeletonPlaceholderNode removed .scrollable-cell: {result}"
    assert result["ipaScrollPending"] is None
    assert result["ipaScrollTitle"] is None
    assert result["ipaSkels"] == 0
