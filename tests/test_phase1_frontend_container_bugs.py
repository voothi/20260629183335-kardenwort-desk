"""Phase 1 Red-Green reproductions for 20261202054458-fix-live-frontend-container-and-ux-bugs.

Covers:
1. Task 1.1: Expanded contractions sharing (sentence_idx, token_order) across SQLite
   client-view validation, empty-tbody hydration, delta projection, and browser reload.
2. Task 1.2: Unified JS isUnfinishedTranslationText / isStoredTranslationFailure across
   app.js, LemmaTable.js, WorkspaceTabs.js, and countPendingSkeletons().
3. Task 1.3: SourceViewer.project() / tokenizeSource() / rebindTokenSpans() preservation
   of highlight-purple, highlight-orange, and not-connected classifications + XSS safety.
"""
import copy
import json

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from kardenwort_client_views import ClientViewAdapter
from tests.test_preference_commands import preference_world  # noqa: F401
from tests.test_release_audit_regressions import TRANSPORT, audit_html
from tests.test_release_boundary_contracts import data, post


def _ready(page):
    page.wait_for_function("window.__stateReady !== undefined")
    page.evaluate("window.__stateReady")


def _seed_contraction_session(server, zid, *, language, text, words, sentence_translation):
    adapter = desk.get_storage_adapter(server.config, server.resolved_paths)
    server.arbiter.storage_adapter = adapter
    adapter.db.save_session_bundle(
        session={
            "zid": zid,
            "slug": "contraction-test",
            "source_language": language,
            "target_language": "en",
            "text_mode": "single",
            "source_raw_text": text,
        },
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": text,
                "sentence_destination": sentence_translation,
                "text_provenance": "live:google",
            }
        ],
        words=words,
    )
    return adapter


@pytest.mark.parametrize(
    "zid,language,text,sentence_translation,words",
    [
        (
            "20261203010101",
            "de",
            "Beim Spiel.",
            "At the game.",
            [
                {
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Beim",
                    "inflected_form": "Beim",
                    "lemma": "bei",
                    "pos": "ADP",
                    "word_destination": "",
                    "selected": 0,
                },
                {
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Beim",
                    "inflected_form": "Beim",
                    "lemma": "der",
                    "pos": "ART",
                    "word_destination": "",
                    "selected": 0,
                },
                {
                    "sentence_index": 1,
                    "token_order": 1,
                    "quotation": "Spiel",
                    "inflected_form": "Spiel",
                    "lemma": "Spiel",
                    "pos": "NOUN",
                    "word_destination": "",
                    "selected": 0,
                },
            ],
        ),
        (
            "20261203010102",
            "en",
            "We're ready.",
            "We are ready.",
            [
                {
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "We're",
                    "inflected_form": "We're",
                    "lemma": "we",
                    "pos": "PRON",
                    "word_destination": "",
                    "selected": 0,
                },
                {
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "We're",
                    "inflected_form": "We're",
                    "lemma": "be",
                    "pos": "AUX",
                    "word_destination": "",
                    "selected": 0,
                },
                {
                    "sentence_index": 1,
                    "token_order": 1,
                    "quotation": "ready",
                    "inflected_form": "ready",
                    "lemma": "ready",
                    "pos": "ADJ",
                    "word_destination": "",
                    "selected": 0,
                },
            ],
        ),
    ],
    ids=["de-beim", "en-were"],
)
def test_client_view_accepts_expanded_contraction_sharing_occurrence(
    preference_world, zid, language, text, sentence_translation, words
):
    url, server, _ = preference_world
    adapter = _seed_contraction_session(
        server,
        zid,
        language=language,
        text=text,
        words=words,
        sentence_translation=sentence_translation,
    )
    client_id = "a" * 32
    focus = [{"sentence_idx": 1, "token_order": 0, "visual_idx": 0}]

    status, payload = post(
        url,
        "/api/v1/client-view",
        dict(session_zid=zid, client_id=client_id, active_card=1, active_tokens=focus),
    )
    assert status == 200, payload
    assert data(payload)["active_tokens"] == focus

    read_status, read_payload = post(
        url,
        "/api/v1/client-view",
        dict(session_zid=zid, client_id=client_id),
    )
    assert read_status == 200, read_payload
    assert data(read_payload)["active_tokens"] == focus
    assert data(read_payload)["cleared"] is False

    # Control: genuinely missing coordinate must still return HTTP 400 INVALID_PAYLOAD.
    bad_status, bad_payload = post(
        url,
        "/api/v1/client-view",
        dict(
            session_zid=zid,
            client_id=client_id,
            active_card=1,
            active_tokens=[{"sentence_idx": 1, "token_order": 999}],
        ),
    )
    assert bad_status == 400, bad_payload
    assert data(bad_payload)["error_code"] == "INVALID_PAYLOAD"
    assert ClientViewAdapter(adapter.db).get(zid, client_id)["active_tokens"] == focus


def _contraction_bootstrap(url, zid, language, text, constituents):
    first_lem, second_lem, third_tok = constituents
    row_specs = [
        ("0", text.split()[0], first_lem, "0", ""),
        ("1", text.split()[0], second_lem, "0", ""),
        ("2", third_tok, third_tok, "1", ""),
    ]
    words = []
    data_rows = []
    for rid, inflected, lemma, tok_ord, trans in row_specs:
        targets = [{"sentence_idx": 1, "token_order": int(tok_ord)}]
        row_html = (
            f'<tr data-row-id="{rid}" data-token-order="{tok_ord}" data-sentence-idx="1" '
            f'data-occurrence-targets=\'{json.dumps(targets)}\' data-selected="0" class="highlight-orange">'
            f'<td class="editable col-inflected" data-col="WordSourceInflectedForm"><div class="scrollable-cell">{inflected}</div></td>'
            f'<td class="editable col-lemma" data-col="WordSource"><div class="scrollable-cell">{lemma}</div></td>'
            f'<td class="editable col-translation" data-col="WordDestination"><div class="scrollable-cell">{trans}</div></td>'
            f'<td class="col-ipa" data-col="WordSourceIPA"><div class="scrollable-cell"></div></td>'
            f'<td class="col-morphology" data-col="WordSourceMorphologyAI"><div class="scrollable-cell"></div></td>'
            f'<td class="col-pos" data-col="WordSourcePOS"><div class="scrollable-cell"></div></td>'
            f'<td class="col-gender" data-col="WordSourceGender"><div class="scrollable-cell"></div></td>'
            f"</tr>"
        )
        words.append(
            {
                "row_id": rid,
                "token_order": tok_ord,
                "sentence_idx": "1",
                "inflected": inflected,
                "lemma": lemma,
                "translation": trans,
                "selected": "0",
                "highlight_class": "highlight-orange",
                "occurrence_targets": targets,
                "row_html": row_html,
            }
        )
        data_rows.append([tok_ord, inflected, lemma, inflected, trans, "1", text, "0"])

    first_word = text.split()[0]
    first_lc = first_word.lower()
    third_lc = third_tok.lower()
    token_manifest = [
        {
            "text": first_word,
            "is_word": True,
            "visual_idx": 0,
            "source_sentence_idx": 1,
            "lower_clean": first_lc,
            "row_ids": [0, 1],
            "atomic_row_ids": [0, 1],
            "compound_row_ids": [],
            "atomic_id": 0,
            "sentence_idx": 1,
            "token_order": "0",
            "lemma": first_lem,
        },
        {
            "text": third_tok,
            "is_word": True,
            "visual_idx": 1,
            "source_sentence_idx": 1,
            "lower_clean": third_lc,
            "row_ids": [2],
            "atomic_row_ids": [2],
            "compound_row_ids": [],
            "atomic_id": 2,
            "sentence_idx": 1,
            "token_order": "1",
            "lemma": third_tok,
        },
    ]
    source_html = (
        f'<span class="word highlight-orange" data-word="{first_word}" data-word-idx="0" '
        f'data-token-order="0" data-sentence-idx="1" data-lower-clean="{first_lc}">{first_word}</span> '
        f'<span class="word highlight-orange" data-word="{third_tok}" data-word-idx="1" '
        f'data-token-order="1" data-sentence-idx="1" data-lower-clean="{third_lc}">{third_tok}</span>.'
    )
    cards = [
        {
            "index": 0,
            "seq_num": 1,
            "sentence_idx": 0,
            "label": "[1]",
            "source_text": text,
            "translated_text": "Translated.",
            "selected_ids": [],
            "words": copy.deepcopy(words),
        },
        {
            "index": 1,
            "seq_num": 2,
            "sentence_idx": 1,
            "label": "1",
            "source_text": text,
            "translated_text": "Translated.",
            "selected_ids": [],
            "words": copy.deepcopy(words),
        },
    ]
    headers = [
        "TokenOrder",
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordDestination",
        "SentenceSourceIndex",
        "SentenceSource",
        "DeskSelected",
    ]
    bootstrap = {
        "session_zid": zid,
        "zid": zid,
        "language": language,
        "target_language": "en",
        "text_mode": "single",
        "delivery_mode": "container",
        "server_enabled": True,
        "server_url": url,
        "api_token": "test-controller-api-key",
        "source_text": text,
        "sentence_translation": "Translated.",
        "headers": headers,
        "data_rows": data_rows,
        "token_manifest": token_manifest,
        "sentence_cards": cards,
        "session_data": {
            "session_zid": zid,
            "zid": zid,
            "language": language,
            "target_lang": "en",
            "text_mode": "single",
            "server_enabled": True,
            "server_url": url,
            "api_token": "test-controller-api-key",
            "source_text": text,
            "sentence_translation": "Translated.",
            "headers": headers,
            "data_rows": data_rows,
        },
        "ui_config": {
            "state_authority": "sqlite",
            "client_view_enabled": True,
            "highlight_same_lemma": False,
            "filter_selected_only": False,
            "auto_save_on_edit": False,
        },
    }
    table_rows_html = "\n".join(w["row_html"] for w in words)
    return bootstrap, source_html, table_rows_html


def test_expanded_contraction_projection_hydration_and_client_view_persistence(
    page, preference_world
):
    url, server, _ = preference_world
    zid_de = "20261203010201"
    _seed_contraction_session(
        server,
        zid_de,
        language="de",
        text="Beim Spiel.",
        sentence_translation="At the game.",
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Beim",
                "inflected_form": "Beim",
                "lemma": "bei",
                "pos": "ADP",
                "word_destination": "",
                "selected": 0,
            },
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Beim",
                "inflected_form": "Beim",
                "lemma": "der",
                "pos": "ART",
                "word_destination": "",
                "selected": 0,
            },
            {
                "sentence_index": 1,
                "token_order": 1,
                "quotation": "Spiel",
                "inflected_form": "Spiel",
                "lemma": "Spiel",
                "pos": "NOUN",
                "word_destination": "",
                "selected": 0,
            },
        ],
    )
    bootstrap, source_html, table_rows_html = _contraction_bootstrap(
        url, zid_de, "de", "Beim Spiel.", ("bei", "der", "Spiel")
    )
    html = desk.render_declarative_web_shell(
        bootstrap,
        source_html=source_html,
        sentence_html="At the game.",
        table_rows_html=table_rows_html,
    )
    pageerrors = []
    page.on("pageerror", lambda err: pageerrors.append(str(err)))
    page.context.set_extra_http_headers({"X-API-Token": server.api_key})
    page.route(url + "/", lambda route: route.fulfill(content_type="text/html", body=html))

    page.goto(url + "/")
    _ready(page)
    page.evaluate("WorkspaceTabs.switchToTab(2)")

    # Both constituent rows sharing (1, 0) plus sibling (1, 1) hydrate and update cleanly.
    page.evaluate(
        """() => window.receiveUpdate({
            stage: 'translated',
            rows: {
                '0': { row_id: 0, sentence_idx: 1, token_order: 0, lemma: 'bei', trans: 'at' },
                '1': { row_id: 1, sentence_idx: 1, token_order: 0, lemma: 'der', trans: 'the' },
                '2': { row_id: 2, sentence_idx: 1, token_order: 1, lemma: 'Spiel', trans: 'game' }
            }
        })"""
    )
    assert pageerrors == []
    expect(
        page.locator('#lemma-table tr[data-row-id="0"] td[data-col="WordDestination"] .scrollable-cell')
    ).to_have_text("at")
    expect(
        page.locator('#lemma-table tr[data-row-id="1"] td[data-col="WordDestination"] .scrollable-cell')
    ).to_have_text("the")
    expect(
        page.locator('#lemma-table tr[data-row-id="2"] td[data-col="WordDestination"] .scrollable-cell')
    ).to_have_text("game")

    # Partial update touching only constituent row 1 must not clobber row 0.
    page.evaluate(
        """() => window.receiveUpdate({
            stage: 'translated',
            rows: {
                '1': { row_id: 1, sentence_idx: 1, token_order: 0, lemma: 'der', trans: 'the (dat)' }
            }
        })"""
    )
    assert pageerrors == []
    expect(
        page.locator('#lemma-table tr[data-row-id="0"] td[data-col="WordDestination"] .scrollable-cell')
    ).to_have_text("at")
    expect(
        page.locator('#lemma-table tr[data-row-id="1"] td[data-col="WordDestination"] .scrollable-cell')
    ).to_have_text("the (dat)")
    assert page.evaluate(
        "() => WorkspaceTabs.getActiveCard().words.map(w => [String(w.row_id), w.lemma, w.translation])"
    ) == [["0", "bei", "at"], ["1", "der", "the (dat)"], ["2", "Spiel", "game"]]

    # Clicking "Beim" token posts /api/v1/client-view -> HTTP 200 and survives reload.
    with page.expect_response(
        lambda r: r.request.method == "POST"
        and "/api/v1/client-view" in r.url
        and "active_card" in (r.request.post_data or "")
    ) as cv_resp:
        page.locator('#source-container span.word[data-lower-clean="beim"]').click()
    assert cv_resp.value.status == 200
    page.evaluate("flushPendingSaves()")

    page.reload()
    _ready(page)
    reloaded = page.evaluate("AppState.activeTokenSelections")
    assert [int(t["visual_idx"]) for t in reloaded] == [0]
    assert pageerrors == []

    # Control: genuine duplicate delta targeting single non-contraction occurrence (1, 1) still throws.
    dup_err = page.evaluate(
        """() => {
            try {
                window.receiveUpdate({
                    stage: 'translated',
                    rows: {
                        '2': { sentence_idx: 1, token_order: 1, trans: 'a' },
                        '99': { sentence_idx: 1, token_order: 1, trans: 'b' }
                    }
                });
                return '';
            } catch (e) {
                return e && e.message ? e.message : String(e);
            }
        }"""
    )
    assert "Duplicate occurrence projection" in dup_err

    # Empty-tbody hydration path + English "we're" contraction check.
    zid_en = "20261203010202"
    boot_en, src_en, _ = _contraction_bootstrap(
        url, zid_en, "en", "We're ready.", ("we", "be", "ready")
    )
    html_en = desk.render_declarative_web_shell(
        boot_en,
        source_html=src_en,
        sentence_html="We are ready.",
        table_rows_html="",
    )
    page.unroute(url + "/")
    page.route(url + "/", lambda route: route.fulfill(content_type="text/html", body=html_en))
    page.goto(url + "/")
    page.wait_for_selector('#lemma-table tbody tr[data-row-id="1"]')
    page.evaluate(
        """() => window.receiveUpdate({
            stage: 'translated',
            rows: {
                '0': { row_id: 0, sentence_idx: 1, token_order: 0, lemma: 'we', trans: 'мы' },
                '1': { row_id: 1, sentence_idx: 1, token_order: 0, lemma: 'be', trans: 'быть' },
                '2': { row_id: 2, sentence_idx: 1, token_order: 1, lemma: 'ready', trans: 'готов' }
            }
        })"""
    )
    expect(
        page.locator('#lemma-table tr[data-row-id="0"] td[data-col="WordDestination"] .scrollable-cell')
    ).to_have_text("мы")
    expect(
        page.locator('#lemma-table tr[data-row-id="1"] td[data-col="WordDestination"] .scrollable-cell')
    ).to_have_text("быть")
    assert pageerrors == []


@pytest.mark.parametrize(
    "text,expected_unfinished",
    [
        ("[FAILED]", True),
        ("[FAILED] Retry", True),
        ("[Error: upstream]", True),
        ("[Translation Error: quota exceeded]", True),
        ("HTTP 429 Too Many Requests", True),
        ("  HTTP 429 Too Many Requests  ", True),
        ("Error calling Gemini API: HTTP 429 Too Many Requests", True),
        ("Error calling provider: HTTP 429", True),
        ("house", False),
        ("HTTP", False),
        ("429", False),
        ("HTTP 429", False),
        ("HTTP 429 error code", False),
        ("See HTTP 429 Too Many Requests in the manual", False),
        ("The server reports HTTP 429 Too Many Requests under load.", False),
        ("Error calling a friend", False),
        ("HTTP 404 Not Found", False),
    ],
)
def test_unified_unfinished_translation_classifier_parity(page, tmp_path, text, expected_unfinished):
    html = audit_html(tmp_path, container=True)
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))
    page.wait_for_function("typeof window.toggleRowSelection === 'function'")

    # 1. Canonical helper + LemmaTable.renderRows + real app.js RMB audio pipeline
    res = page.evaluate(
        """([rawText]) => {
            window.__requests = [];
            window.__CONFIG__.audio_rmb_play = true;
            window.__CONFIG__.audio_rmb_source = 'word_translation';
            AppState.target_lang = 'en';
            if (AppState.bootstrap) AppState.bootstrap.target_language = 'en';

            const cell = document.createElement('td');
            cell.className = 'col-translation';
            cell.textContent = rawText;

            const canonicalHelper = typeof window.isStoredTranslationFailure === 'function'
                ? window.isStoredTranslationFailure(rawText)
                : null;
            const appTextFn = typeof window.isUnfinishedTranslationText === 'function'
                ? window.isUnfinishedTranslationText(cell, rawText)
                : null;

            LemmaTable.renderRows({
                headers: ['WordSource', 'WordDestination', 'TokenOrder', 'SentenceSourceIndex'],
                data_rows: [['Haus', rawText, '0', '1']]
            });
            const renderedCell = document.querySelector('#lemma-table tbody tr td[data-col="WordDestination"] .scrollable-cell');
            const lemmaCellText = renderedCell ? renderedCell.textContent : '';
            return { canonicalHelper, appTextFn, lemmaCellText };
        }""",
        [text],
    )
    page.locator("#lemma-table tbody tr").first.click(button="right")
    spoken_requests = page.evaluate(
        "() => window.__requests.filter(r => r.url.includes('/api/v1/audio/synthesize'))"
    )
    assert res["canonicalHelper"] is expected_unfinished
    assert res["appTextFn"] is expected_unfinished
    if expected_unfinished:
        assert res["lemmaCellText"] == ""
        assert spoken_requests == []
    else:
        assert res["lemmaCellText"] == text
        # Standalone numeric tokens ("429") are intentionally stripped by sanitizeSpokenText().
        if text == "429":
            assert spoken_requests == []
        else:
            assert len(spoken_requests) == 1
            assert spoken_requests[0]["body"]["language"] == "en"

    # 2. WorkspaceTabs.js + countPendingSkeletons() parity
    wt_res = page.evaluate(
        """([rawText]) => {
            AppState.isFinished = false;
            AppState.stage = 'translating';
            AppState.textTranslationFailed = false;
            AppState.textTranslationStatus = null;
            AppState.rows = {};
            const cards = [
                {
                    seq_num: 1,
                    sentence_idx: 0,
                    translated_text: 'Ready sentence.',
                    words: [{
                        row_id: '0',
                        token_order: '0',
                        sentence_idx: '1',
                        lemma: 'Haus',
                        translation: rawText,
                        selected: '0',
                        highlight_class: 'highlight-orange',
                        row_html: null
                    }]
                },
                {
                    seq_num: 2,
                    sentence_idx: 1,
                    translated_text: rawText,
                    words: [{
                        row_id: '0',
                        token_order: '0',
                        sentence_idx: '1',
                        lemma: 'Haus',
                        translation: rawText,
                        selected: '0',
                        highlight_class: 'highlight-orange',
                        row_html: null
                    }]
                }
            ];
            WorkspaceTabs.init(cards);
            WorkspaceTabs.switchToTab(1, true);
            const pendingCountOnOverview = window.countPendingSkeletons();
            const td = document.querySelector('#lemma-table tbody tr td[data-col="WordDestination"]');
            const hasSkeleton = Boolean(td && td.querySelector('.skeleton-loader'));
            const cellText = td ? (td.textContent || '').trim() : '';
            const transHtml = WorkspaceTabs.getTranslationHtml(rawText);
            return { pendingCountOnOverview, hasSkeleton, cellText, transHtml };
        }""",
        [text],
    )
    if expected_unfinished:
        assert wt_res["hasSkeleton"] is True
        assert "skeleton-loader" in wt_res["transHtml"]
        assert wt_res["pendingCountOnOverview"] >= 2
    else:
        assert wt_res["hasSkeleton"] is False
        assert wt_res["cellText"] == text
        assert "skeleton-loader" not in wt_res["transHtml"]
        assert wt_res["pendingCountOnOverview"] == 0


def test_source_viewer_project_preserves_token_classifications_and_blocks_xss(page, tmp_path):
    html = audit_html(tmp_path, container=False)
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))
    page.wait_for_function("typeof window.SourceViewer === 'object'")

    # Case A: Re-render over existing classified spans preserves purple, orange, and not-connected.
    case_a = page.evaluate(
        """() => {
            const sc = document.getElementById('source-container');
            sc.innerHTML = [
                '<span class="word not-connected" data-word="Er" data-word-idx="0" data-token-order="0" data-sentence-idx="1" data-lower-clean="er">Er</span> ',
                '<span class="word highlight-purple" data-word="passt" data-word-idx="1" data-token-order="1" data-sentence-idx="1" data-lower-clean="passt">passt</span> ',
                '<span class="word highlight-orange" data-word="an" data-word-idx="2" data-token-order="2" data-sentence-idx="1" data-lower-clean="an">an</span> ',
                '<span class="word not-connected" data-word="Alltag" data-word-idx="3" data-token-order="3" data-sentence-idx="1" data-lower-clean="alltag">Alltag</span> ',
                '<span class="word highlight-purple" data-word="an" data-word-idx="4" data-token-order="4" data-sentence-idx="1" data-lower-clean="an">an</span>.'
            ].join('');
            window.SourceViewer.project(
                { sourceText: 'Er passt an neuen Alltag an.' },
                { payload: { sourceText: 'Er passt an neuen Alltag an.' } }
            );
            return Array.from(sc.querySelectorAll('span.word')).map(s => ({
                word: s.textContent,
                cls: Array.from(s.classList),
                idx: s.getAttribute('data-word-idx')
            }));
        }"""
    )
    assert [
        ("highlight-purple" in item["cls"], "highlight-orange" in item["cls"], "not-connected" in item["cls"])
        for item in case_a
    ] == [
        (False, False, True),   # Er -> not-connected
        (True, False, False),   # passt -> highlight-purple
        (False, True, False),   # first an -> highlight-orange
        (False, False, True),   # neuen -> not-connected (via manifest/fallback)
        (False, False, True),   # Alltag -> not-connected
        (True, False, False),   # terminal an -> highlight-purple
    ]

    # Case B: Pending skeleton resolution recovers classes from #token-map.
    case_b = page.evaluate(
        """() => {
            const manifest = [
                { text: 'Er', is_word: true, visual_idx: 0, lower_clean: 'er', source_sentence_idx: 1, row_ids: [] },
                { text: 'passt', is_word: true, visual_idx: 1, lower_clean: 'passt', source_sentence_idx: 1, row_ids: [0], bound_visual_idxs_by_row: { '0': [1, 4] } },
                { text: 'an', is_word: true, visual_idx: 2, lower_clean: 'an', source_sentence_idx: 1, row_ids: [1], bound_visual_idxs_by_row: { '1': [2] } },
                { text: 'Alltag', is_word: true, visual_idx: 3, lower_clean: 'alltag', source_sentence_idx: 1, row_ids: [] },
                { text: 'an', is_word: true, visual_idx: 4, lower_clean: 'an', source_sentence_idx: 1, row_ids: [0], bound_visual_idxs_by_row: { '0': [1, 4] } }
            ];
            document.getElementById('token-map').textContent = JSON.stringify(manifest);
            const sc = document.getElementById('source-container');
            sc.classList.add('skeleton-loader');
            sc.setAttribute('data-pending', 'true');
            sc.innerHTML = '<span class="skeleton-loader" data-pending="true">Loading...</span>';
            window.SourceViewer.project({ sourceText: 'Er passt an Alltag an.' }, { payload: {} });
            return Array.from(sc.querySelectorAll('span.word')).map(s => ({
                word: s.textContent,
                cls: Array.from(s.classList),
                idx: s.getAttribute('data-word-idx')
            }));
        }"""
    )
    assert [
        ("highlight-purple" in item["cls"], "highlight-orange" in item["cls"], "not-connected" in item["cls"])
        for item in case_b
    ] == [
        (False, False, True),
        (True, False, False),
        (False, True, False),
        (False, False, True),
        (True, False, False),
    ]

    # Case C: Untrusted HTML/XSS payload remains safely escaped and never executes.
    case_c = page.evaluate(
        """() => {
            window.__xssP1 = 0;
            window.SourceViewer.project(
                { sourceText: 'passt <img src=x onerror="window.__xssP1=1"> an' },
                { payload: { sourceText: 'passt <img src=x onerror="window.__xssP1=1"> an' } }
            );
            const sc = document.getElementById('source-container');
            return {
                xss: window.__xssP1,
                imgs: sc.querySelectorAll('img').length,
                text: sc.textContent
            };
        }"""
    )
    assert case_c["xss"] == 0
    assert case_c["imgs"] == 0
    assert '<img src=x onerror=' in case_c["text"]
