"""Phase 2 Red-Green Playwright, DOM, and static lint tests for Step 4.5."""

import configparser
import json
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from tests.render_test_support import seed_render_rows
from tests.test_release_audit_regressions import TRANSPORT
from tests.test_ui_interactions import extract_desk_js


ROOT = Path(__file__).resolve().parents[1]


def _render_sqlite_progressive_html(
    tmp_path,
    *,
    text,
    headers,
    rows,
    zid,
    split_gap_limit=None,
    progressive=False,
    progressive_timeout_seconds=None,
):
    config, paths, _, _ = desk.load_config()
    db_path = tmp_path / f"{zid}.db"
    config.set("settings", "default_language", "de")
    config.set("settings", "default_target_language", "en")
    if split_gap_limit is not None:
        config.set("settings", "split_gap_limit", str(split_gap_limit))
    config.set("storage", "backend", "sqlite")
    config.set("storage", "sqlite_db_path", str(db_path))
    config.set("storage", "fallback_to_tsv", "false")
    config.set("server", "api_key", "test-controller-api-key")
    paths["storage_backend"] = "sqlite"
    paths["sqlite_db_path"] = db_path
    paths["db_path"] = db_path
    config.set("rendering", "theme", "dark")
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

    seed_render_rows(config, paths, zid, text, "de", headers, rows, text_mode="single")
    return desk.run_render_flow(
        text=text,
        language="de",
        zid=zid,
        text_mode="single",
        config=config,
        resolved_paths=paths,
        theme="dark",
        tsv_path=zid,
        spawn_children=False,
        server_enabled=True,
        api_token="test-controller-api-key",
    )


def _strip_js_comments_strings_regexes(src: str) -> str:
    """Replace JS comments, strings, templates, and regex literals with spaces for brace/CC analysis."""
    out = []
    i = 0
    n = len(src)
    prev_sig = ""
    regex_prev = set("(=,:!&|?{};[+-*%~^<>")
    regex_kw = ("return", "typeof", "void", "delete", "throw", "in", "of", "case", "else")

    def _recent_kw(idx: int) -> str:
        j = idx - 1
        while j >= 0 and src[j].isspace():
            j -= 1
        k = j
        while k >= 0 and (src[k].isalnum() or src[k] in "_$"):
            k -= 1
        return src[k + 1 : j + 1]

    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            out.append("  ")
            i += 2
            while i < n and src[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            if i + 1 < n:
                out.append("  ")
                i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(" ")
            i += 1
            while i < n:
                if src[i] == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if src[i] == quote:
                    out.append(" ")
                    i += 1
                    break
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            prev_sig = quote
            continue
        if ch == "/" and (not prev_sig or prev_sig in regex_prev or _recent_kw(i) in regex_kw):
            out.append(" ")
            i += 1
            in_class = False
            while i < n:
                c = src[i]
                if c == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]" and in_class:
                    in_class = False
                elif c == "/" and not in_class:
                    out.append(" ")
                    i += 1
                    while i < n and src[i].isalpha():
                        out.append(" ")
                        i += 1
                    break
                out.append("\n" if c == "\n" else " ")
                i += 1
            prev_sig = "/"
            continue
        out.append(ch)
        if not ch.isspace():
            prev_sig = ch
        i += 1
    return "".join(out)


def _measure_js_function_complexities(path: Path) -> dict[str, int]:
    cleaned = _strip_js_comments_strings_regexes(path.read_text(encoding="utf-8"))
    results: dict[str, int] = {}
    for idx, match in enumerate(re.finditer(r"\bfunction\s*([A-Za-z0-9_$]*)\s*\([^)]*\)\s*\{", cleaned)):
        name = match.group(1) or f"<anonymous_{idx}>"
        brace_start = match.end() - 1
        depth = 0
        end = brace_start
        while end < len(cleaned):
            if cleaned[end] == "{":
                depth += 1
            elif cleaned[end] == "}":
                depth -= 1
                if depth == 0:
                    break
            end += 1
        body = cleaned[brace_start + 1 : end]
        # Exclude nested function bodies from the outer function's complexity count.
        outer_parts = []
        pos = 0
        for nested in re.finditer(r"\bfunction\b[^{]*\{", body):
            if nested.start() < pos:
                continue
            outer_parts.append(body[pos : nested.start()])
            nd = 0
            nj = nested.end() - 1
            while nj < len(body):
                if body[nj] == "{":
                    nd += 1
                elif body[nj] == "}":
                    nd -= 1
                    if nd == 0:
                        nj += 1
                        break
                nj += 1
            pos = nj
        outer_parts.append(body[pos:])
        outer_body = " ".join(outer_parts)
        cc = 1
        cc += len(re.findall(r"\b(?:if|for|while|case|catch)\b", outer_body))
        cc += outer_body.count("&&") + outer_body.count("||") + outer_body.count("?")
        if name in results:
            name = f"{name}@{match.start()}"
        results[name] = cc
    return results


def test_contraction_inline_edit_undo_redo_isolation_and_ambiguous_delta_failfast(page, tmp_path):
    """Expanded contraction constituents isolate inline edit, Undo/Redo, selection, and delete, and fail fast when un-disambiguated."""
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
    rows = [
        ["0", "Beim", "bei", "Beim", "at", "1", "Beim Spiel.", "0"],
        ["0", "Beim", "der", "Beim", "the", "1", "Beim Spiel.", "0"],
        ["1", "Spiel", "Spiel", "Spiel", "game", "1", "Beim Spiel.", "0"],
    ]
    html = _render_sqlite_progressive_html(
        tmp_path,
        text="Beim Spiel.",
        headers=headers,
        rows=rows,
        zid="20261204210001",
    )
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))

    row_bei = page.locator('#lemma-table tbody tr').filter(
        has=page.locator('td.col-lemma', has_text=re.compile(r"^bei$"))
    )
    row_der = page.locator('#lemma-table tbody tr').filter(
        has=page.locator('td.col-lemma', has_text=re.compile(r"^der$"))
    )
    expect(row_bei).to_have_count(1)
    expect(row_der).to_have_count(1)

    id_bei = row_bei.get_attribute("data-row-id")
    id_der = row_der.get_attribute("data-row-id")
    row_bei = page.locator(f'#lemma-table tbody tr[data-row-id="{id_bei}"]')
    row_der = page.locator(f'#lemma-table tbody tr[data-row-id="{id_der}"]')

    # Sequential inline edits on shared-coordinate constituents
    trans_bei = row_bei.locator('td[data-col="WordDestination"]')
    trans_bei.dblclick()
    trans_bei.locator("input.cell-editor").fill("at-v1")
    trans_bei.locator("input.cell-editor").press("Enter")

    trans_der = row_der.locator('td[data-col="WordDestination"]')
    trans_der.dblclick()
    trans_der.locator("input.cell-editor").fill("the-v1")
    trans_der.locator("input.cell-editor").press("Enter")

    edit_deltas = json.loads(page.evaluate("window.getDeltas()"))
    by_col_lemma = {(d["column"], d.get("target_lemma")): d for d in edit_deltas}
    assert ("WordDestination", "bei") in by_col_lemma
    assert ("WordDestination", "der") in by_col_lemma
    assert by_col_lemma[("WordDestination", "bei")]["value"] == "at-v1"
    assert by_col_lemma[("WordDestination", "der")]["value"] == "the-v1"
    assert page.evaluate(
        """() => window.deltaIdentity({sentence_idx: 1, token_order: 0, column: 'WordDestination', target_lemma: 'bei'})
             !== window.deltaIdentity({sentence_idx: 1, token_order: 0, column: 'WordDestination', target_lemma: 'der'})"""
    )

    # Undo/Redo must remain isolated per constituent (never overwrite sibling)
    page.evaluate("window.undo()")
    expect(trans_bei.locator(".scrollable-cell")).to_have_text("at-v1")
    expect(trans_der.locator(".scrollable-cell")).to_have_text("the")

    page.evaluate("window.undo()")
    expect(trans_bei.locator(".scrollable-cell")).to_have_text("at")
    expect(trans_der.locator(".scrollable-cell")).to_have_text("the")

    page.evaluate("window.redo()")
    expect(trans_bei.locator(".scrollable-cell")).to_have_text("at-v1")
    expect(trans_der.locator(".scrollable-cell")).to_have_text("the")

    page.evaluate("window.redo()")
    expect(trans_bei.locator(".scrollable-cell")).to_have_text("at-v1")
    expect(trans_der.locator(".scrollable-cell")).to_have_text("the-v1")

    # Editing WordSource on "bei" must emit baseline target_lemma="bei" and Undo cleanly
    lem_bei = row_bei.locator('td[data-col="WordSource"]')
    lem_bei.dblclick()
    lem_bei.locator("input.cell-editor").fill("bei-alt")
    lem_bei.locator("input.cell-editor").press("Enter")
    deltas_after_lem = json.loads(page.evaluate("window.getDeltas()"))
    lem_delta = next(d for d in deltas_after_lem if d["column"] == "WordSource")
    assert lem_delta.get("target_lemma") == "bei"
    assert lem_delta["value"] == "bei-alt"
    page.evaluate("window.undo()")
    expect(row_bei.locator('td[data-col="WordSource"] .scrollable-cell')).to_have_text("bei")

    # Selecting BOTH constituents emits two DeskSelected deltas with distinct target_lemma
    page.evaluate(f"window.setSelectedRows(JSON.stringify([{json.dumps(id_bei)}, {json.dumps(id_der)}]))")
    sel_deltas = [d for d in json.loads(page.evaluate("window.getDeltas()")) if d["column"] == "DeskSelected"]
    assert sorted(d.get("target_lemma") for d in sel_deltas) == ["bei", "der"]

    # Deleting BOTH constituents emits two _delete deltas with distinct target_lemma
    page.evaluate("window.deleteSelectedRows()")
    del_deltas = [d for d in json.loads(page.evaluate("window.getDeltas()")) if d["column"] == "_delete"]
    assert sorted(d.get("target_lemma") for d in del_deltas) == ["bei", "der"]

    # resolveOccurrenceDeltaTarget must throw when shared coordinate lacks row_id and unique lemma
    res = page.evaluate(
        """() => {
            const cands = [
                { id: '0', lemma: 'bei' },
                { id: '1', lemma: 'der' },
            ];
            let threw = null;
            try {
                window.resolveOccurrenceDeltaTarget(cands, '99', { row_id: 99, sentence_idx: 1, token_order: 0 });
            } catch (e) {
                threw = e && e.message ? e.message : String(e);
            }
            return {
                threw,
                byLemma: window.resolveOccurrenceDeltaTarget(cands, '99', { target_lemma: 'DER', sentence_idx: 1, token_order: 0 }),
                byId: window.resolveOccurrenceDeltaTarget(cands, '0', { sentence_idx: 1, token_order: 0 }),
                single: window.resolveOccurrenceDeltaTarget([{ id: '7', lemma: 'Haus' }], '99', {}),
            };
        }"""
    )
    assert res["threw"] is not None and "Ambiguous occurrence delta for shared coordinate" in res["threw"]
    assert res["byLemma"] == "1"
    assert res["byId"] == "0"
    assert res["single"] == "7"


def test_pairing_highlight_module_split_gap_60_and_merged_overview_sync(page, tmp_path):
    """Extracted pairing-highlight.js satisfies CC <= 7, 4-manifest load order, split_gap_limit=60, delimiter parity, and merged Overview sync."""
    pairing_path = ROOT / "web" / "js" / "pairing-highlight.js"
    assert pairing_path.is_file(), "Expected extracted module web/js/pairing-highlight.js"

    # Every function in web/js/pairing-highlight.js must keep CC <= 7
    complexities = _measure_js_function_complexities(pairing_path)
    assert complexities, "Expected named helper functions in web/js/pairing-highlight.js"
    over_limit = {fn: cc for fn, cc in complexities.items() if cc > 7}
    assert over_limit == {}, f"Functions exceeding CC <= 7 in pairing-highlight.js: {over_limit}"

    # All 4 bundle manifests register pairing-highlight.js strictly before app.js
    index_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert index_html.index('<script src="/js/pairing-highlight.js"></script>') < index_html.index('<script src="/js/app.js"></script>')

    desk_py = (ROOT / "kardenwort_desk.py").read_text(encoding="utf-8")
    idx_fn = desk_py.index("def render_declarative_web_shell(")
    snippet = desk_py[idx_fn : idx_fn + 22000]
    manifest_slice = snippet[snippet.index('"translation-validation.js"') :]
    assert manifest_slice.index('"pairing-highlight.js"') < manifest_slice.index('"app.js"')

    style_idx = desk_py.index("def _load_dict_style_block(")
    style_slice = desk_py[style_idx : desk_py.index("def _build_dict_article_document(")]
    assert '"article.css"' in style_slice

    dict_doc_idx = desk_py.index("def _build_dict_article_document(")
    dict_doc_slice = desk_py[dict_doc_idx : dict_doc_idx + 2500]
    assert '"article.js"' in dict_doc_slice
    assert '"app.js"' not in dict_doc_slice
    assert '"pairing-highlight.js"' not in dict_doc_slice

    ui_interactions = (ROOT / "tests" / "test_ui_interactions.py").read_text(encoding="utf-8")
    assert ui_interactions.index('"pairing-highlight.js"') < ui_interactions.index('"app.js"')

    # Long-distance separable verb (25 tokens between "steht" and "auf") under default split_gap_limit=60
    filler = " ".join(f"w{i}" for i in range(25))
    long_sentence = f"Er steht {filler} auf."
    headers = [
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordDestination",
        "SentenceSourceIndex",
        "TokenOrder",
        "DeskSelected",
    ]
    rows = [["steht", "stehen", "steht", "stand", "1", "1", "1"]]
    html_60 = _render_sqlite_progressive_html(
        tmp_path,
        text=long_sentence,
        headers=headers,
        rows=rows,
        zid="20261204210010",
    )
    page.set_content(html_60.replace("<head>", "<head>" + TRANSPORT))
    assert page.evaluate("window.configuredSplitGapLimit()") == 60
    assert page.evaluate(
        """() => ({
            hyphen: window.PairingHighlight.splitPairingFormWords('foo-bar'),
            dot: window.PairingHighlight.splitPairingFormWords('foo.bar'),
            under: window.PairingHighlight.splitPairingFormWords('foo_bar'),
            space: window.PairingHighlight.splitPairingFormWords('steht auf'),
        })"""
    ) == {"hyphen": [], "dot": [], "under": [], "space": ["steht", "auf"]}

    row_steh = page.locator('#lemma-table tbody tr[data-row-id="0"]')
    inf_cell = row_steh.locator('td[data-col="WordSourceInflectedForm"]')
    inf_cell.dblclick()
    inf_cell.locator("input.cell-editor").fill("steht auf")
    inf_cell.locator("input.cell-editor").press("Enter")
    assert "highlight-purple" in (row_steh.get_attribute("class") or "")
    for tok_lc in ("steht", "auf"):
        cls = page.locator(f'#source-container span.word[data-lower-clean="{tok_lc}"]').get_attribute("class") or ""
        assert "highlight-purple" in cls and "highlight-purple-active" in cls

    # Config override split_gap_limit=10 must block 25-token pairing
    html_10 = _render_sqlite_progressive_html(
        tmp_path,
        text=long_sentence,
        headers=headers,
        rows=rows,
        zid="20261204210011",
        split_gap_limit=10,
    )
    page.set_content(html_10.replace("<head>", "<head>" + TRANSPORT))
    assert page.evaluate("window.configuredSplitGapLimit()") == 10
    inf_cell_10 = page.locator('#lemma-table tbody tr[data-row-id="0"] td[data-col="WordSourceInflectedForm"]')
    inf_cell_10.dblclick()
    inf_cell_10.locator("input.cell-editor").fill("steht auf")
    inf_cell_10.locator("input.cell-editor").press("Enter")
    assert "highlight-purple" not in (page.locator('#lemma-table tbody tr[data-row-id="0"]').get_attribute("class") or "")

    # Merged Overview row data-all-row-ids syncs all underlying constituent card words
    merged_sync = page.evaluate(
        """() => {
            const ovCard = {
                index: 0,
                sentence_idx: 0,
                words: [
                    { row_id: 0, lemma: 'gehen', inflected: 'ging', highlight_class: 'highlight-orange', row_html: '<tr>cached</tr>' },
                ],
            };
            const sentCard = {
                index: 1,
                sentence_idx: 1,
                words: [
                    { row_id: 10, lemma: 'gehen', inflected: 'ging', highlight_class: 'highlight-orange', row_html: '<tr>c1</tr>' },
                    { row_id: 11, lemma: 'gehen', inflected: 'ging', highlight_class: 'highlight-orange', row_html: '<tr>c2</tr>' },
                    { row_id: 99, lemma: 'Haus', inflected: 'Haus', highlight_class: 'highlight-orange', row_html: '<tr>keep</tr>' },
                ],
            };
            window.WorkspaceTabs = window.WorkspaceTabs || {};
            window.WorkspaceTabs.getCards = () => [ovCard, sentCard];
            const tr = document.createElement('tr');
            tr.setAttribute('data-row-id', '0');
            tr.setAttribute('data-all-row-ids', '10,11');
            window.PairingHighlight.syncActiveCardWordEdit(window.getRowGroupIds(tr), 'aufgehen', 'ging auf', true, window.getRowGroupIds);
            return {
                ov0: ovCard.words[0],
                c10: sentCard.words[0],
                c11: sentCard.words[1],
                c99: sentCard.words[2],
            };
        }"""
    )
    for k in ("ov0", "c10", "c11"):
        assert merged_sync[k]["lemma"] == "aufgehen"
        assert merged_sync[k]["inflected"] == "ging auf"
        assert merged_sync[k]["highlight_class"] == "highlight-purple"
        assert merged_sync[k]["row_html"] is None
    assert merged_sync["c99"]["lemma"] == "Haus"


def test_lemma_table_fails_fast_without_translation_validation(page):
    """LemmaTable.js must throw explicitly instead of falling back when translation-validation.js is not loaded."""
    page.set_content(
        """<!DOCTYPE html><html><body>
        <table id="lemma-table"><tbody>
          <tr data-row-id="0">
            <td class="col-inflected" data-col="WordSourceInflectedForm">Haus</td>
            <td class="col-lemma" data-col="WordSource">Haus</td>
            <td class="col-translation" data-col="WordDestination">[FAILED]</td>
          </tr>
        </tbody></table>
        <script id="session-lang" type="text/plain">de</script>
        <script id="session-target-lang" type="text/plain">en</script>
        </body></html>"""
    )
    page.add_script_tag(path=str(ROOT / "web" / "js" / "components" / "LemmaTable.js"))

    render_err = page.evaluate(
        """() => {
            window.LemmaTable.mount('#lemma-table');
            try {
                window.LemmaTable.renderRows({
                    headers: ['WordSource', 'WordDestination'],
                    data_rows: [['Haus', '[FAILED]']],
                    selected_ids: [],
                });
                return null;
            } catch (e) {
                return e && e.message ? e.message : String(e);
            }
        }"""
    )
    assert render_err is not None and "translation-validation.js" in render_err

    pageerrors = []
    page.on("pageerror", lambda err: pageerrors.append(str(err)))
    page.evaluate(
        """() => {
            window.__CONFIG__ = { audio_rmb_play: true, audio_rmb_source: 'word_translation' };
            window.playAudio = () => {};
        }"""
    )
    page.locator('#lemma-table tbody tr[data-row-id="0"]').click(button="right")
    assert any("translation-validation.js" in err for err in pageerrors), pageerrors


def test_watchdog_bootstrap_and_apply_occurrence_row_malformed_json_fail_fast(page, tmp_path, monkeypatch):
    """initWatchdog() on malformed #kardenwort-bootstrap and applyOccurrenceRow on malformed data-occ log console.error and throw."""
    monkeypatch.setattr(desk, "run_progressive_worker_async", lambda *a, **k: None)
    html = _render_sqlite_progressive_html(
        tmp_path,
        text="Das Haus.",
        headers=["Quotation", "WordSource", "WordSourceInflectedForm", "WordDestination", "SentenceSourceIndex", "TokenOrder", "DeskSelected", "occ"],
        rows=[["Haus", "Haus", "Haus", "", "1", "0", "0", '{"0":{"form":"Haus","trans":"house"}}']],
        zid="20261204210020",
        progressive=True,
        progressive_timeout_seconds=12,
    )
    console_errors = []
    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))

    boot_err = page.evaluate(
        """() => {
            if (window.__CONFIG__) delete window.__CONFIG__.progressive_timeout_seconds;
            if (window.AppState) window.AppState.bootstrap = null;
            document.getElementById('kardenwort-bootstrap').textContent = '{broken';
            try {
                window.initWatchdog();
                return null;
            } catch (e) {
                return e && e.message ? e.message : String(e);
            }
        }"""
    )
    assert boot_err is not None and "Malformed #kardenwort-bootstrap JSON" in boot_err
    assert any("kardenwort-bootstrap" in msg for msg in console_errors), console_errors

    console_errors.clear()
    occ_err = page.evaluate(
        """() => {
            const tr = document.querySelector('#lemma-table tbody tr[data-row-id="0"]');
            tr.setAttribute('data-occ', '{bad-json');
            try {
                window.applyOccurrenceRow(tr);
                return null;
            } catch (e) {
                return { name: e && e.name, message: e && e.message ? e.message : String(e) };
            }
        }"""
    )
    assert occ_err is not None and occ_err["name"] == "SyntaxError"
    assert any("data-occ" in msg for msg in console_errors), console_errors


def test_action_toolbar_resize_observer_updates_css_height_without_window_resize(page, tmp_path):
    """Dynamic height changes inside #kw-action-toolbar update --kw-action-toolbar-height via ResizeObserver without window.resize."""
    html = _render_sqlite_progressive_html(
        tmp_path,
        text="Das Haus.",
        headers=["Quotation", "WordSource", "WordSourceInflectedForm", "WordDestination", "SentenceSourceIndex", "TokenOrder", "DeskSelected"],
        rows=[["Haus", "Haus", "Haus", "house", "1", "0", "0"]],
        zid="20261204210030",
    )
    page.set_viewport_size({"width": 1024, "height": 800})
    page.set_content(html.replace("<head>", "<head>" + TRANSPORT))

    before = page.evaluate(
        """() => {
            const tb = document.getElementById('kw-action-toolbar');
            const initialVar = document.documentElement.style.getPropertyValue('--kw-action-toolbar-height');
            const obs1 = window._kwActionToolbarResizeObserver;
            window.syncActionToolbarHeight();
            const obs2 = window._kwActionToolbarResizeObserver;
            return {
                initialVar,
                rectHeight: Math.ceil(tb.getBoundingClientRect().height),
                hasObserver: Boolean(obs1),
                idempotent: obs1 === obs2,
            };
        }"""
    )
    assert before["hasObserver"] is True
    assert before["idempotent"] is True

    # Expand toolbar height without firing window.resize
    page.evaluate(
        """() => {
            const tb = document.getElementById('kw-action-toolbar');
            const spacer = document.createElement('div');
            spacer.id = 'test-toolbar-tall-row';
            spacer.style.flexBasis = '100%';
            spacer.style.height = '60px';
            tb.appendChild(spacer);
        }"""
    )
    expected_min = max(50, before["rectHeight"] + 50)
    page.wait_for_function(
        f"() => parseInt(document.documentElement.style.getPropertyValue('--kw-action-toolbar-height') || '0', 10) >= {expected_min}",
        timeout=3000,
    )
    updated_var = page.evaluate("document.documentElement.style.getPropertyValue('--kw-action-toolbar-height')")
    measured_px = page.evaluate("Math.max(50, Math.ceil(document.getElementById('kw-action-toolbar').getBoundingClientRect().height))")
    assert updated_var == f"{measured_px}px"

    main_css = (ROOT / "web" / "css" / "main.css").read_text(encoding="utf-8")
    assert "padding-bottom: 70px;" not in main_css
    assert "padding-bottom: 95px;" not in main_css
