"""Phase 2 Playwright, SQLite, and static lint tests for JS hygiene, watchdog bounds, and CSS/UX fixes.

Change: 20261202054458-fix-live-frontend-container-and-ux-bugs (Phase 2)
"""

import json
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
import kardenwort_grammar as grammar
from tests.render_test_support import seed_render_rows
from tests.test_release_audit_regressions import TRANSPORT, audit_html
from tests.test_ui_interactions import extract_desk_js


ROOT = Path(__file__).resolve().parents[1]


def _render_real_desk_html(
    tmp_path,
    *,
    text,
    tsv_header,
    tsv_rows,
    zid="20261203120001",
    progressive=False,
    progressive_timeout_seconds=None,
    server_enabled=True,
    theme="dark",
):
    config, paths, _, _ = desk.load_config()
    db_path = tmp_path / f"{zid}-phase2.db"
    config.set("settings", "default_target_language", "en")
    config.set("storage", "backend", "sqlite")
    config.set("storage", "sqlite_db_path", str(db_path))
    config.set("storage", "fallback_to_tsv", "false")
    config.set("server", "api_key", "test-controller-api-key")
    paths["storage_backend"] = "sqlite"
    paths["sqlite_db_path"] = db_path
    paths["db_path"] = db_path
    config.set("rendering", "theme", theme)
    config.set("rendering", "display_mode", "progressive")
    config.set("rendering", "filter_selected_only", "false")
    config.set("rendering", "highlight_same_lemma", "false")
    config.set("rendering", "auto_save_on_edit", "false")
    config.set("sentences_mode", "enabled", "false")
    config.set("sentences_mode", "delivery_mode", "container")
    config.set("triggers", "run_text_translation", "auto" if progressive else "manual")
    config.set("triggers", "run_lemma_base_translation", "auto" if progressive else "manual")
    config.set("triggers", "run_lemma_enrichment", "manual")
    config.set("pipeline", "progressive_text_translation", "true" if progressive else "false")
    if progressive_timeout_seconds is not None:
        config.set("pipeline", "progressive_timeout_seconds", str(progressive_timeout_seconds))

    headers = tsv_header.split("\t")
    rows = [r.split("\t") for r in tsv_rows]
    seed_render_rows(config, paths, zid, text, "de", headers, rows, text_mode="single")

    return desk.run_render_flow(
        text=text,
        language="de",
        zid=zid,
        text_mode="single",
        config=config,
        resolved_paths=paths,
        theme=theme,
        tsv_path=zid,
        spawn_children=False,
        server_enabled=server_enabled,
        api_token="test-controller-api-key" if server_enabled else "",
    )


def test_static_js_lint_zero_empty_catches_no_deprecated_wheel_and_no_hygiene_regressions():
    """Verify web/js/**/*.js has zero empty or literal-swallowing catch/rejection handlers, zero deprecated wheel listeners, and modular parity."""
    js_files = sorted((ROOT / "web/js").rglob("*.js"))
    assert js_files, "Expected modular JS files under web/js/"

    empty_catches = []
    silent_swallows = []
    deprecated_wheel = []
    literal_swallow_re = re.compile(
        r"^(?:return\s+(?:null|undefined|false|true|\[\]|\{\}|''|\"\"|0)"
        r"|[A-Za-z_$][A-Za-z0-9_$]*\s*=\s*(?:null|undefined|false|true|\[\]|\{\}|''|\"\"|0))\s*;?$"
    )
    for path in js_files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(
            r"(?:\bcatch\s*(?:\([^)]*\))?|\.\s*catch\s*\(\s*(?:function\s*\([^)]*\)|\([^)]*\)\s*=>|\w+\s*=>)|,\s*(?:function\s*\([^)]*\)|\([^)]*\)\s*=>|\w+\s*=>))\s*\{([^{}]*)\}",
            text,
        ):
            cleaned_body = re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", "", m.group(1)).strip()
            line_no = text[: m.start()].count("\n") + 1
            if not cleaned_body:
                empty_catches.append(f"{path.relative_to(ROOT)}:L{line_no}: {m.group(0).strip()}")
            elif (
                not re.search(r"\bconsole\.\w+\b|\bthrow\b", cleaned_body)
                and literal_swallow_re.match(cleaned_body)
            ):
                silent_swallows.append(f"{path.relative_to(ROOT)}:L{line_no}: {m.group(0).strip()}")

        for m in re.finditer(r"['\"](?:mousewheel|DOMMouseScroll)['\"]", text):
            line_no = text[: m.start()].count("\n") + 1
            deprecated_wheel.append(f"{path.relative_to(ROOT)}:L{line_no}: {m.group(0)}")

    assert empty_catches == [], f"Found empty catch/rejection handlers: {empty_catches}"
    assert silent_swallows == [], f"Found silent literal-swallowing catch handlers: {silent_swallows}"
    assert deprecated_wheel == [], f"Found deprecated wheel listeners: {deprecated_wheel}"

    app_js = (ROOT / "web/js/app.js").read_text(encoding="utf-8")
    assert "parseBootstrapJsonOrNull" not in app_js
    assert "backtrackAnchoredTuples" not in app_js
    assert "splitPairingFormWords" not in app_js
    assert "DEFAULT_POS_DISPLAY_ORDER" not in app_js
    assert "posNameMap" not in app_js
    assert 'title="Retrying..."' not in app_js
    assert "? 'cached:sqlite'" not in app_js
    assert '? "cached:sqlite"' not in app_js
    assert '"einer", "eines"' not in app_js
    assert '"partner", "ismus"' not in app_js
    assert '"schaft", "heit"' not in app_js
    assert '"Masculine", "fem"' not in app_js

    lemma_table_js = (ROOT / "web/js/components/LemmaTable.js").read_text(encoding="utf-8")
    assert "isStoredFailureStandalone" not in lemma_table_js
    assert "HTTP\\s+429" not in lemma_table_js
    assert "HTTP 429" not in lemma_table_js
    assert "[Translation Error" not in lemma_table_js

    pairing_js = (ROOT / "web/js/pairing-highlight.js").read_text(encoding="utf-8")
    assert "resolveRowAnchoredTuples" in pairing_js
    assert "reevaluateRowPairingHighlight" in pairing_js

    main_css = (ROOT / "web/css/main.css").read_text(encoding="utf-8")
    assert "padding-bottom: 70px;" not in main_css
    assert "padding-bottom: 95px;" not in main_css


def test_malformed_bootstrap_in_is_lookup_mode_logs_and_fails_fast(page):
    """isLookupMode() must log console.error and throw on malformed #kardenwort-bootstrap JSON."""
    html = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body>
<script id="kardenwort-bootstrap" type="application/json">{}</script>
<script id="session-data" type="application/json">{}</script>
</body>
</html>"""
    console_errors = []
    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
    page.set_content(html)
    page.evaluate(extract_desk_js())

    err_msg = page.evaluate(
        """() => {
            document.getElementById('kardenwort-bootstrap').textContent = '{broken';
            try {
                window.isLookupMode();
                return null;
            } catch (e) {
                return e && e.message ? e.message : String(e);
            }
        }"""
    )
    assert err_msg is not None
    assert "Malformed #kardenwort-bootstrap JSON" in err_msg
    assert any("kardenwort-bootstrap" in msg for msg in console_errors), console_errors


def test_no_synthetic_cached_sqlite_and_no_retrying_skeleton_title(page, tmp_path):
    """AppView.renderRow omits synthetic 'cached:sqlite' and retryRow omits title='Retrying...'."""
    html = audit_html(tmp_path)
    html = html.replace("<head>", "<head>" + TRANSPORT)
    page.set_content(html)

    row0_render = page.evaluate(
        """() => {
            const td = document.querySelector('#lemma-table tbody tr[data-row-id="0"] td[data-col="WordDestination"]');
            const sc = td.querySelector('.scrollable-cell');
            td.removeAttribute('data-provenance');
            td.removeAttribute('title');
            if (sc) {
                sc.removeAttribute('data-provenance');
                sc.removeAttribute('title');
            }
            window.AppState.rows['0'] = { row_id: 0, token_order: 0, sentence_idx: 1, trans: 'home' };
            window.AppView.renderRow('0', 'finished');
            return {
                text: sc ? sc.textContent : td.textContent,
                tdProv: td.getAttribute('data-provenance'),
                tdTitle: td.getAttribute('title'),
                scProv: sc ? sc.getAttribute('data-provenance') : null,
                scTitle: sc ? sc.getAttribute('title') : null,
            };
        }"""
    )
    assert row0_render["text"] == "home"
    assert row0_render["tdProv"] is None
    assert row0_render["scProv"] is None
    assert "Loaded from session cache (SQLite)" not in str(row0_render["tdTitle"] or "")

    # Keep /session/retry pending so we inspect the live loading skeleton in DOM.
    retry_dom = page.evaluate(
        """() => {
            window.fetch = function(url) {
                if (String(url).indexOf('/session/retry') !== -1) {
                    return new Promise(() => {});
                }
                return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });
            };
            window.retryRow('0');
            const sk = document.querySelector('#lemma-table tbody tr[data-row-id="0"] td[data-col="WordDestination"] .skeleton-loader[data-pending="true"]');
            return {
                hasSkeleton: Boolean(sk),
                title: sk ? sk.getAttribute('title') : null,
            };
        }"""
    )
    assert retry_dom["hasSkeleton"] is True
    assert retry_dom["title"] != "Retrying..."


def test_pos_and_grammar_delegate_strictly_to_injected_config(page, tmp_path):
    """Grammar tooltips and occurrence POS names delegate strictly to window.__CONFIG__.grammar without fallback dicts."""
    html = _render_real_desk_html(
        tmp_path,
        text="der Freundschaft",
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tWordSourcePOS\tWordSourceGender\tSentenceSourceIndex\tTokenOrder\tDeskSelected\tocc",
        tsv_rows=[
            'der\tder\tder\tthe\tprep., art.\tm.\t1\t0\t0\t{"0":{"form":"der","pos":"prep.","trans":"of"}}',
        ],
    )
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))

    # 1. Parity with backend canonical grammar contract when injected.
    assert page.evaluate("window.formatLemmaTooltip('Student', 'm.', 'de', 'NOUN')") == grammar.format_lemma_article_tooltip("Student", "m.", "de", "NOUN")
    assert page.evaluate("window.formatPosTooltip('prep.')") == grammar.format_pos_tooltip("prep.")
    assert page.evaluate("window.formatGenderTooltip('f.', 'Freundschaft')") == grammar.format_gender_tooltip("f.", "Freundschaft")
    assert page.evaluate("window.detectGermanGenderSuffix('Freundschaft', 'f')") == "-schaft"

    # 2. Mutating window.__CONFIG__.grammar updates applyOccurrenceRow POS tooltip (no private posNameMap).
    custom_occ_title = page.evaluate(
        """() => {
            window.__CONFIG__.grammar.pos_full_name_map['prep.'] = 'CustomPrepLabel';
            const tr = document.querySelector('#lemma-table tbody tr[data-row-id="0"]');
            const derSpan = document.querySelector('#source-container span.word[data-lower-clean="der"]');
            const vIdx = derSpan ? derSpan.getAttribute('data-word-idx') : '0';
            tr.setAttribute('data-occ', JSON.stringify({ [vIdx]: { form: 'der', pos: 'prep.', trans: 'of' } }));
            window.AppState.activeTokenSelections = [{ visual_idx: Number(vIdx), sentence_idx: 1, token_order: 0 }];
            window.updateBidirectionalHighlights();
            return tr.querySelector('td.col-pos').getAttribute('title');
        }"""
    )
    assert custom_occ_title == "CustomPrepLabel"

    # 3. Clearing injected grammar leaves zero private hardcoded fallback dicts behind.
    without_grammar = page.evaluate(
        """() => {
            window.__CONFIG__.grammar = null;
            window.__CONFIG__.pos_display_order = null;
            if (window.AppState && window.AppState.bootstrap) {
                window.AppState.bootstrap.ui_config = null;
                window.AppState.bootstrap.grammar = null;
                window.AppState.bootstrap.pos_display_order = null;
            }
            return {
                suffix: window.detectGermanGenderSuffix('Freundschaft', 'f'),
                gender: window.formatGenderTooltip('m', 'Student'),
                pos: window.formatPosTooltip('prep.'),
                lemma: window.formatLemmaTooltip('Student', 'm', 'de', 'NOUN'),
            };
        }"""
    )
    assert without_grammar == {"suffix": None, "gender": "", "pos": "prep.", "lemma": "der Student"}


@pytest.mark.parametrize("timeout_sec", [12, 25])
def test_progressive_timeout_seconds_wired_via_bootstrap_and_bounded_by_hard_ceiling(
    page, tmp_path, monkeypatch, timeout_sec
):
    """Watchdog reads progressive_timeout_seconds from #kardenwort-bootstrap and bounds +15s extensions by hardCeilingMs."""
    monkeypatch.setattr(desk, "run_progressive_worker_async", lambda *a, **k: None)

    html = _render_real_desk_html(
        tmp_path,
        text="Das Haus.",
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=["Haus\tHaus\tHaus\t\t1\t1\t0"],
        zid=f"202612031201{timeout_sec:02d}",
        progressive=True,
        progressive_timeout_seconds=timeout_sec,
    )

    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))
    page.evaluate(
        """() => {
            window.fetch = function(url) {
                if (String(url).indexOf('/session/status') !== -1) {
                    return Promise.resolve({
                        ok: true,
                        status: 200,
                        json: async () => ({
                            status: 'success',
                            data: {
                                stage: 'translating',
                                is_finished: false,
                                worker_status: 'running',
                            }
                        })
                    });
                }
                return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });
            };
        }"""
    )

    expected_base = timeout_sec * 1000
    expected_ceiling = expected_base + 60000

    boot_cfg = page.evaluate(
        """() => ({
            boot: JSON.parse(document.getElementById('kardenwort-bootstrap').textContent),
            cfg: window.__CONFIG__,
            watchdog: window._kwWatchdog,
            maxBudget: window._kwWatchdogMaxBudgetMs,
            legacyCeilingGlobal: window._kwWatchdogHardCeilingMs === undefined ? null : window._kwWatchdogHardCeilingMs,
            skeletons: document.querySelectorAll('.skeleton-loader').length,
        })"""
    )
    assert boot_cfg["boot"]["progressive_timeout_seconds"] == timeout_sec
    assert boot_cfg["cfg"]["progressive_timeout_seconds"] == timeout_sec
    assert boot_cfg["watchdog"]["baseBudgetMs"] == expected_base
    assert boot_cfg["watchdog"]["maxBudgetMs"] == expected_base
    assert boot_cfg["maxBudget"] == expected_base
    assert boot_cfg["watchdog"]["hardCeilingMs"] == expected_ceiling
    assert boot_cfg["legacyCeilingGlobal"] is None
    assert boot_cfg["skeletons"] >= 1

    # Four busy extensions (+15s each) must extend monotonically up to hardCeilingMs (base + 60s).
    for step in range(1, 5):
        simulated_elapsed = expected_base + (step - 1) * 15000
        expected_next = min(expected_ceiling, expected_base + step * 15000)
        page.evaluate(
            f"""() => {{
                window._kwGetActiveElapsedMs = function() {{ return {simulated_elapsed}; }};
                window.cleanupOrphanSkeletons();
            }}"""
        )
        page.wait_for_function(
            f"() => window._kwWatchdogMaxBudgetMs === {expected_next}",
            timeout=3000,
        )
        assert page.evaluate("window._kwWatchdog.extensionsUsed") == step
        assert page.locator(".skeleton-loader").count() >= 1

    # Once elapsed >= hardCeilingMs, even another isBusy response settles deterministically.
    page.evaluate(
        f"""() => {{
            window._kwGetActiveElapsedMs = function() {{ return {expected_ceiling}; }};
            window.cleanupOrphanSkeletons();
        }}"""
    )
    page.wait_for_function("() => document.querySelectorAll('.skeleton-loader').length === 0", timeout=3000)
    settled = page.evaluate(
        """() => ({
            maxBudget: window._kwWatchdogMaxBudgetMs,
            watchdog: window._kwWatchdog,
            pollTimer: window._kwSkeletonPollTimer,
            resolvedFlag: window._kwWatchdogResolved,
            toast: (document.getElementById('kw-toast-container') || {}).innerText || '',
            retryingTitleCount: document.querySelectorAll('[title="Retrying..."]').length,
            cachedSqliteCount: document.querySelectorAll('[data-provenance="cached:sqlite"]').length,
        })"""
    )
    assert settled["maxBudget"] == expected_ceiling
    assert settled["watchdog"]["maxBudgetMs"] == expected_ceiling
    assert settled["watchdog"]["resolved"] is True
    assert settled["resolvedFlag"] is True
    assert settled["pollTimer"] is None
    assert "Background loading timed out" in settled["toast"]
    assert settled["retryingTitleCount"] == 0
    assert settled["cachedSqliteCount"] == 0


def test_alt_text_selection_mode_sets_cursor_text_on_words_and_editable_cells(page, tmp_path):
    """Holding AltLeft sets cursor: text on both span.word tokens and td.editable cells."""
    html = audit_html(tmp_path)
    # Inline CSS directly because audit_html uses page.set_content (no HTTP server).
    variables_css = (ROOT / "web/css/variables.css").read_text(encoding="utf-8")
    tokens_css = (ROOT / "web/css/tokens.css").read_text(encoding="utf-8")
    table_css = (ROOT / "web/css/table.css").read_text(encoding="utf-8")
    styled_html = html.replace(
        "</head>",
        f"<style>{variables_css}\n{tokens_css}\n{table_css}</style>\n</head>",
    ).replace("<head>", "<head>" + TRANSPORT)
    page.set_content(styled_html)

    def read_cursors():
        return page.evaluate(
            """() => {
                const wMapped = document.querySelector('#source-container span.word.highlight-orange');
                const wUnmapped = document.querySelector('#source-container span.word.not-connected');
                const td = document.querySelector('#lemma-table td.editable');
                const sc = td ? td.querySelector('.scrollable-cell') : null;
                return {
                    altActive: document.body.classList.contains('text-selection-mode-active'),
                    mappedWordCursor: wMapped ? getComputedStyle(wMapped).cursor : null,
                    unmappedWordCursor: wUnmapped ? getComputedStyle(wUnmapped).cursor : null,
                    tdCursor: td ? getComputedStyle(td).cursor : null,
                    scCursor: sc ? getComputedStyle(sc).cursor : null,
                };
            }"""
        )

    before = read_cursors()
    assert before == {
        "altActive": False,
        "mappedWordCursor": "pointer",
        "unmappedWordCursor": "default",
        "tdCursor": "pointer",
        "scCursor": "pointer",
    }

    page.keyboard.down("AltLeft")
    try:
        during = read_cursors()
        assert during == {
            "altActive": True,
            "mappedWordCursor": "text",
            "unmappedWordCursor": "text",
            "tdCursor": "text",
            "scCursor": "text",
        }
    finally:
        page.keyboard.up("AltLeft")

    after = read_cursors()
    assert after == before


def test_inline_edit_wordsource_and_inflected_reevaluates_orange_purple_pairing(page, tmp_path):
    """Inline edits to WordSourceInflectedForm and WordSource dynamically re-evaluate highlight-orange vs highlight-purple and Undo."""
    # Case A: Orange -> Purple -> Undo back to Orange
    html_a = _render_real_desk_html(
        tmp_path,
        text="Er steht jeden Tag früh auf.",
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tWordSourcePOS\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=["steht\tstehen\tsteht\tstand\tv.\t1\t1\t1"],
        zid="20261203120201",
    )
    page.set_content(html_a.replace("<head>", "<head>" + TRANSPORT))
    row0 = page.locator('#lemma-table tbody tr[data-row-id="0"]')
    steht_span = page.locator('#source-container span.word[data-lower-clean="steht"]')
    auf_span = page.locator('#source-container span.word[data-lower-clean="auf"]')

    assert "highlight-orange" in (row0.get_attribute("class") or "")
    assert "highlight-purple" not in (row0.get_attribute("class") or "")
    assert "not-connected" in (auf_span.get_attribute("class") or "")

    inf_cell = row0.locator('td[data-col="WordSourceInflectedForm"]')
    inf_cell.dblclick()
    inf_cell.locator("input.cell-editor").fill("steht auf")
    inf_cell.locator("input.cell-editor").press("Enter")

    assert "highlight-purple" in (row0.get_attribute("class") or "")
    assert "highlight-orange" not in (row0.get_attribute("class") or "")
    for sp in (steht_span, auf_span):
        cls = sp.get_attribute("class") or ""
        assert "highlight-purple" in cls, cls
        assert "highlight-purple-active" in cls, cls
        assert "not-connected" not in cls, cls

    # Undo must restore highlight-orange / not-connected cleanly
    page.evaluate("window.undo()")
    assert "highlight-orange" in (row0.get_attribute("class") or "")
    assert "highlight-purple" not in (row0.get_attribute("class") or "")
    steht_cls_undo = steht_span.get_attribute("class") or ""
    auf_cls_undo = auf_span.get_attribute("class") or ""
    assert "highlight-orange" in steht_cls_undo and "highlight-orange-active" in steht_cls_undo
    assert "not-connected" in auf_cls_undo and "highlight-purple-active" not in auf_cls_undo

    # Case B: Purple -> Orange without touching unrelated homograph preposition
    html_b = _render_real_desk_html(
        tmp_path,
        text="Er passt sich an den Alltag an.",
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tWordSourcePOS\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=[
            "passt an\tanpassen\tpasst an\tadapt\tv.\t1\t1\t1",
            "an\tan\tan\tto\tprep.\t1\t3\t0",
        ],
        zid="20261203120202",
    )
    page.set_content(html_b.replace("<head>", "<head>" + TRANSPORT))
    row0_b = page.locator('#lemma-table tbody tr', has_text='anpassen')
    row1_b = page.locator('#lemma-table tbody tr', has_text='prep.')
    passt_span = page.locator('#source-container span.word[data-lower-clean="passt"]')
    an_prep = page.locator('#source-container span.word[data-lower-clean="an"]').nth(0)
    an_part = page.locator('#source-container span.word[data-lower-clean="an"]').nth(1)

    assert "highlight-purple" in (row0_b.get_attribute("class") or "")
    assert "highlight-purple" in (an_part.get_attribute("class") or "")
    assert "highlight-orange" in (an_prep.get_attribute("class") or "")

    inf_cell_b = row0_b.locator('td[data-col="WordSourceInflectedForm"]')
    inf_cell_b.dblclick()
    inf_cell_b.locator("input.cell-editor").fill("passt")
    inf_cell_b.locator("input.cell-editor").press("Enter")

    assert "highlight-orange" in (row0_b.get_attribute("class") or "")
    assert "highlight-purple" not in (row0_b.get_attribute("class") or "")
    passt_cls_b = passt_span.get_attribute("class") or ""
    assert "highlight-orange" in passt_cls_b and "highlight-orange-active" in passt_cls_b
    part_cls_b = an_part.get_attribute("class") or ""
    assert "highlight-purple" not in part_cls_b and "highlight-purple-active" not in part_cls_b
    assert "highlight-orange" in (an_prep.get_attribute("class") or "")
    assert "highlight-orange" in (row1_b.get_attribute("class") or "")

    # Case C: Editing WordSource when WordSourceInflectedForm is empty
    html_c = _render_real_desk_html(
        tmp_path,
        text="He went in spite of rain.",
        tsv_header="Quotation\tWordSource\tWordSourceInflectedForm\tWordDestination\tWordSourcePOS\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=["spite\tspite\t\tdespite\tprep.\t1\t3\t1"],
        zid="20261203120203",
    )
    page.set_content(html_c.replace("<head>", "<head>" + TRANSPORT))
    row0_c = page.locator('#lemma-table tbody tr[data-row-id="0"]')
    lem_cell_c = row0_c.locator('td[data-col="WordSource"]')
    lem_cell_c.dblclick()
    lem_cell_c.locator("input.cell-editor").fill("in spite of")
    lem_cell_c.locator("input.cell-editor").press("Enter")

    assert "highlight-purple" in (row0_c.get_attribute("class") or "")
    for token_lc in ("in", "spite", "of"):
        cls = page.locator(f'#source-container span.word[data-lower-clean="{token_lc}"]').get_attribute("class") or ""
        assert "highlight-purple" in cls and "highlight-purple-active" in cls, (token_lc, cls)


def test_shift_wheel_scrolls_scrollable_cell_via_standard_wheel_event(page, tmp_path):
    """Dispatching standard WheelEvent('wheel') with shiftKey scrolls overflowing .scrollable-cell and prevents default."""
    html = _render_real_desk_html(
        tmp_path,
        text="Donaudampfschifffahrtsgesellschaftskapitän",
        tsv_header="Quotation\tWordSource\tWordDestination\tSentenceSourceIndex\tTokenOrder\tDeskSelected",
        tsv_rows=[
            "Donaudampfschifffahrtsgesellschaftskapitän\tDonaudampfschifffahrtsgesellschaftskapitän\tDanube_steamboat_shipping_company_captain_very_long_translation_string_for_overflow\t1\t0\t0"
        ],
        zid="20261203120301",
    )
    table_css = (ROOT / "web/css/table.css").read_text(encoding="utf-8")
    page.set_content(
        html.replace("</head>", f"<style>{table_css}\n.test-narrow {{ width: 60px !important; max-width: 60px !important; }}</style></head>")
        .replace("<head>", "<head>" + TRANSPORT)
    )

    res = page.evaluate(
        """() => {
            const sc = document.querySelector('#lemma-table tbody tr[data-row-id="0"] td[data-col="WordDestination"] .scrollable-cell');
            sc.classList.add('test-narrow');
            sc.scrollLeft = 0;
            const before = sc.scrollLeft;
            const maxScroll = sc.scrollWidth - sc.clientWidth;
            const ev = new WheelEvent('wheel', { deltaY: 120, shiftKey: true, cancelable: true, bubbles: true });
            sc.dispatchEvent(ev);
            return {
                maxScroll,
                before,
                after: sc.scrollLeft,
                defaultPrevented: ev.defaultPrevented,
            };
        }"""
    )
    assert res["maxScroll"] > 0
    assert res["defaultPrevented"] is True
    assert res["after"] > res["before"]


def test_action_toolbar_wraps_cleanly_at_narrow_viewport_without_clipping(page, tmp_path):
    """Action toolbar wraps buttons onto multiple rows at 480px width without horizontal clipping."""
    html = audit_html(tmp_path)
    variables_css = (ROOT / "web/css/variables.css").read_text(encoding="utf-8")
    tokens_css = (ROOT / "web/css/tokens.css").read_text(encoding="utf-8")
    table_css = (ROOT / "web/css/table.css").read_text(encoding="utf-8")
    page.set_viewport_size({"width": 480, "height": 800})
    page.set_content(
        html.replace("</head>", f"<style>{variables_css}\n{tokens_css}\n{table_css}</style></head>")
        .replace("<head>", "<head>" + TRANSPORT)
    )

    layout = page.evaluate(
        """() => {
            const tb = document.getElementById('kw-action-toolbar');
            const cs = getComputedStyle(tb);
            const buttons = Array.from(tb.querySelectorAll('button')).map(btn => {
                const r = btn.getBoundingClientRect();
                return { id: btn.id, x: r.x, y: r.y, right: r.right, width: r.width };
            });
            return { flexWrap: cs.flexWrap, buttons };
        }"""
    )
    assert layout["flexWrap"] == "wrap"
    row_tops = {round(b["y"], 1) for b in layout["buttons"]}
    assert len(row_tops) >= 2, f"Expected wrapped toolbar rows at 480px, got {layout['buttons']}"
    for b in layout["buttons"]:
        assert b["x"] >= 0, f"Button clipped left: {b}"
        assert b["right"] <= 480.5, f"Button clipped right: {b}"
