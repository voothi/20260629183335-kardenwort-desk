"""Phase 2 regression contracts for the restored GoldenDict compact article.

Covers Task 2.1 scenarios:
1. Snapshot `20261013101000-snapshot-desk` (`56f8696`) parity across `compact`, `dark`,
   `light`, `white`, and `disable_css=true` without desktop chrome.
2. Root-scoped host CSS isolation (`.kw-lookup-container` selector discipline + styled host).
3. Bounded `.kw-tag-header` / `.kw-tag-control` width (~36-40px) and zero row height reflow.
4. Genuinely static offline HTML (`server_enabled=False`) and explicit empty-token authority.
5. Multi-article isolation on a single host page (no global ID or credential collisions).
6. Real SQLite checkbox tagging (`POST /api/v1/tag`), consecutive fingerprint chaining,
   opaque `Origin: null`, merged `all_row_ids` multi-occurrence atomic commit & rollback,
   and `400 INVALID_PAYLOAD` validation on malformed `occurrence_targets`.
7. `Export to Anki` barriers awaiting in-flight tag mutations and cancelling on tag failure.
8. Error handling (`403`, `409 ROW_STALE`, `409 ROW_BUSY`, 502 non-JSON, offline abort) with
   inline `.kw-interactive-status`, clean revert, zero retries, and zero `pageerror`s.
9. Static JS syntax check (`node --check`), CSS/JS hygiene, and `CC <= 7` ceiling.
"""

from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler
import ast
import configparser
import csv
import inspect
import json
import logging
from pathlib import Path
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from tests.browser_test_server import create_browser_test_server
from tests.desk_shell_test_support import extract_dict_article_config
from tests.test_controller_integration import running_controller  # noqa: F401
from tests.test_intent_architecture import complexity, functions
from tests.test_post_step4_frontend_contraction_and_hygiene import _measure_js_function_complexities
from tests.test_release_boundary_contracts import TOKEN, wait_for_held


ROOT = Path(__file__).resolve().parents[1]

HEADERS = [
    "Quotation",
    "WordSource",
    "WordSourceInflectedForm",
    "WordDestination",
    "WordSourceIPA",
    "WordSourceMorphologyAI",
    "WordSourcePOS",
    "WordSourceGender",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "TokenOrder",
    "DeskSelected",
]


@contextmanager
def _serve_host_html(html_text: str, path: str = "/host.html"):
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

    httpd = create_browser_test_server(Handler)
    httpd.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}{path}"
    finally:
        httpd.server_close()


def _render_dict_html(
    *,
    text="Das Haus. Der Baum.",
    language="de",
    target_lang="ru",
    theme="compact",
    disable_css=False,
    server_enabled=True,
    server_port=18335,
    api_token=TOKEN,
    session_zid="20261206090001",
    fingerprint="fp-initial",
    sections=None,
    lemma_columns=None,
    headers=None,
    data_rows=None,
    sentence_translation="Дом. Дерево.",
    headings=None,
    config=None,
    resolved_paths=None,
):
    if config is None or resolved_paths is None:
        cfg, paths, gd, _ = desk.load_config(ROOT / "config.ini")
    else:
        cfg, paths = config, resolved_paths
        _, _, gd, _ = desk.load_config(ROOT / "config.ini")
    gd = dict(gd)
    gd["theme"] = theme
    gd["disable_css"] = disable_css
    gd["sections"] = sections or ["source", "translation", "lemmas"]
    gd["lemma_columns"] = lemma_columns or [
        "inflected", "lemma", "translation", "ipa", "morphology", "pos", "gender"
    ]
    if headings:
        gd.update(headings)
    gd["server_enabled"] = bool(server_enabled)
    gd["server_host"] = "127.0.0.1"
    gd["server_port"] = server_port
    if api_token:
        gd["server_api_key"] = api_token
    if headers is None:
        headers = HEADERS
    if data_rows is None:
        data_rows = [
            ["Haus", "Haus", "Haus", "дом", "/haʊs/", "Substantiv", "n.", "n", "1", "Das Haus.", "Дом.", "0", "0"],
            ["Baum", "Baum", "Baum", "дерево", "/baʊm/", "Substantiv", "n.", "m", "2", "Der Baum.", "Дерево.", "0", "0"],
        ]
    return desk.render_lookup_html(
        text,
        language,
        target_lang,
        cfg,
        paths,
        session_zid,
        gd,
        [],
        headers,
        data_rows,
        sentence_translation,
        session_zid=session_zid,
        api_token=api_token,
        server_enabled=server_enabled,
        fingerprint=fingerprint,
    )


def _post_json(url: str, body: dict, headers: dict | None = None):
    data = json.dumps(body).encode("utf-8")
    req_hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=req_hdrs, method="POST")
    try:
        resp = urllib.request.urlopen(req, timeout=10)
    except urllib.error.HTTPError as err:
        resp = err
    with resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw)


def _configure_export_world(server, adapter, tmp_path):
    fav_dir = tmp_path / "favorites"
    fav_dir.mkdir(parents=True, exist_ok=True)
    server.resolved_paths["favorites_output_dir"] = fav_dir
    server.resolved_paths["kardenwort_workspace"] = tmp_path
    adapter.resolved_paths["favorites_output_dir"] = fav_dir
    adapter.resolved_paths["kardenwort_workspace"] = tmp_path
    server.config.read_dict({
        "settings": {
            "default_language": "de",
            "default_target_language": "ru",
            "favorites_output_dir": str(fav_dir),
            "favorites_prefix": "",
            "save_to_favorites_on_export": "true",
            "send_to_anki_after_export": "false",
            "export_selection_mode": "selected",
        },
        "wordfill": {"enabled": "false"},
        "server": {"api_key": TOKEN, "enabled": "true"},
    })
    server.arbiter.config = server.config
    server.arbiter.resolved_paths = server.resolved_paths
    if isinstance(server.goldendict, dict):
        server.goldendict["server_port"] = server.server_port
    return fav_dir


def _extract_body_and_script(doc_html: str):
    body_match = re.search(
        r'<body[^>]*>\s*(<div class="kw-lookup-container.*?</div>)\s*(<script class="kw-article-script">.*?</script>)',
        doc_html,
        flags=re.DOTALL,
    )
    assert body_match is not None, "Expected .kw-lookup-container and .kw-article-script"
    return body_match.group(1), body_match.group(2)


def _read_exported_tsv(fav_dir: Path):
    files = list(fav_dir.glob("*.tsv"))
    assert len(files) == 1, f"Expected 1 exported TSV in {fav_dir}, got {files}"
    lines = [line for line in files[0].read_text(encoding="utf-8").splitlines() if not line.startswith("#")]
    return list(csv.DictReader(lines, delimiter="\t"))


# ---------------------------------------------------------------------------
# 1. Snapshot 56f8696 Structural & Visual Parity
# ---------------------------------------------------------------------------


def test_snapshot_56f8696_structural_and_visual_parity(page):
    git_snap = subprocess.run(
        ["git", "show", "56f8696:kardenwort_desk.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert git_snap.returncode == 0, git_snap.stderr
    snap_src = git_snap.stdout
    snap_slice = snap_src[snap_src.index("def _render_lookup_html_impl(") : snap_src.index("def render_lookup_text(")]
    for token in (
        ".kw-lookup-container", ".kw-lemmas-table", ".kw-tag-header", ".kw-tag-control",
        ".kw-tag-checkbox", ".kw-actions-bar", ".kw-export-btn", ".kw-interactive-status",
        "#0d0f12", "#161a22", "#f6f8fa",
    ):
        assert token in snap_slice, f"Missing expected snapshot token {token} in 56f8696"

    expected_styles = {
        "compact": {"bg": "rgba(0, 0, 0, 0)", "color": "rgb(0, 0, 0)"},
        "dark": {"bg": "rgb(13, 15, 18)", "color": "rgb(227, 230, 235)", "card": "rgb(22, 26, 34)"},
        "light": {"bg": "rgb(246, 248, 250)", "color": "rgb(36, 41, 47)", "card": "rgb(255, 255, 255)"},
        "white": {"bg": "rgb(255, 255, 255)", "color": "rgb(36, 41, 47)", "card": "rgb(255, 255, 255)"},
    }

    page.set_viewport_size({"width": 1280, "height": 800})
    desktop_markers = (
        "kw-action-toolbar", "workspace-tab-bar", "WorkspaceTabs", "LemmaTable",
        "SSEBridge", "kardenwort-bootstrap", 'id="session-data"', 'id="session-lang"',
        "window.__CONFIG__", "window.AppState", 'id="modular-css"',
    )

    for theme, expected in expected_styles.items():
        html = _render_dict_html(
            theme=theme,
            disable_css=False,
            headings={
                "heading_source": "Custom Source Heading",
                "heading_translation": "Custom Translation Heading",
                "heading_lemmas": "Custom Lemmas Heading",
            },
        )
        for marker in desktop_markers:
            assert marker not in html, f"[{theme}] Desktop chrome marker leaked into Dict article: {marker}"
        assert not re.search(r'<link\b[^>]*rel=["\']stylesheet["\']', html, re.IGNORECASE)
        assert "<h3>Custom Source Heading</h3>" in html
        assert "<h3>Custom Translation Heading</h3>" in html
        assert "<h3>Custom Lemmas Heading</h3>" in html
        assert 'title="' in html

        errors = []
        page.on("pageerror", lambda err, buf=errors: buf.append(str(err)))
        page.set_content(html, wait_until="domcontentloaded")
        container = page.locator(".kw-lookup-container")
        expect(container).to_have_attribute("data-kw-theme", theme)
        styles = container.evaluate("""el => {
            const cs = getComputedStyle(el);
            const sec = el.querySelector('.kw-section');
            return {
                bg: cs.backgroundColor,
                color: cs.color,
                cardBg: sec ? getComputedStyle(sec).backgroundColor : null,
            };
        }""")
        assert styles["bg"] == expected["bg"], (theme, styles)
        assert styles["color"] == expected["color"], (theme, styles)
        if "card" in expected:
            assert styles["cardBg"] == expected["card"], (theme, styles)
        assert errors == []

    no_css_html = _render_dict_html(theme="dark", disable_css=True)
    assert "<style" not in no_css_html.lower()
    assert "<link" not in no_css_html.lower()
    assert ".kw-lookup-container" in no_css_html


# ---------------------------------------------------------------------------
# 2. Root-Scoped Host CSS Isolation
# ---------------------------------------------------------------------------


def _extract_css_selectors(css_text: str):
    stripped = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    selector_headers = re.sub(r"\{[^{}]*\}", "\n", stripped)
    return [
        sel.strip()
        for block in selector_headers.splitlines()
        for sel in block.split(",")
        if sel.strip()
    ]


def test_host_css_isolation_and_selector_scoping(page):
    css_text = (ROOT / "web" / "dict" / "article.css").read_text(encoding="utf-8")
    selectors = _extract_css_selectors(css_text)
    assert len(selectors) >= 40
    unscoped = [s for s in selectors if not s.startswith(".kw-lookup-container")]
    assert unscoped == [], f"Found unscoped CSS selectors in article.css: {unscoped}"

    doc_css_text = (ROOT / "web" / "dict" / "document.css").read_text(encoding="utf-8")
    doc_selectors = _extract_css_selectors(doc_css_text)
    assert len(doc_selectors) >= 8
    doc_prefix = 'html:has(> head > meta[name="kw-dict-document"])'
    unscoped_doc = [s for s in doc_selectors if not s.startswith(doc_prefix)]
    assert unscoped_doc == [], f"Found unscoped CSS selectors in document.css: {unscoped_doc}"

    for theme in ("compact", "dark", "light", "white"):
        article_html = _render_dict_html(theme=theme, server_enabled=False)
        doc_style_match = re.search(r'<style class="kw-dict-document-style">(.*?)</style>', article_html, flags=re.DOTALL)
        style_match = re.search(r'<style class="kw-dict-article-style">(.*?)</style>', article_html, flags=re.DOTALL)
        div_match = re.search(r'<body[^>]*>\s*(<div class="kw-lookup-container.*?</div>)\s*</body>', article_html, flags=re.DOTALL)
        assert doc_style_match and style_match and div_match
        injected_styles = (
            f"<style class='kw-dict-document-style'>{doc_style_match.group(1)}</style>"
            f"<style class='kw-dict-article-style'>{style_match.group(1)}</style>"
        )
        host_doc = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'><style>"
            "body { margin: 8px; font-family: Georgia, serif; font-size: 19px; color: rgb(17, 34, 51); background-color: rgb(250, 240, 230); }"
            "</style>"
            f"{injected_styles}"
            "</head><body>"
            "<p id='host-para'>Host GoldenDict Paragraph</p>"
            f"{div_match.group(1)}"
            "</body></html>"
        )
        page.set_content(host_doc, wait_until="domcontentloaded")
        host_styles = page.evaluate("""() => {
            const b = getComputedStyle(document.body);
            const p = getComputedStyle(document.getElementById('host-para'));
            const c = getComputedStyle(document.querySelector('.kw-lookup-container'));
            return {
                htmlBg: getComputedStyle(document.documentElement).backgroundColor,
                bodyMargin: b.margin,
                bodyFont: b.fontFamily, bodySize: b.fontSize, bodyColor: b.color, bodyBg: b.backgroundColor,
                paraFont: p.fontFamily, paraSize: p.fontSize, paraColor: p.color,
                containerFont: c.fontFamily, containerSize: c.fontSize,
            };
        }""")
        assert host_styles["htmlBg"] == "rgba(0, 0, 0, 0)"
        assert host_styles["bodyMargin"] == "8px"
        assert "Georgia" in host_styles["bodyFont"]
        assert host_styles["bodySize"] == "19px"
        assert host_styles["bodyColor"] == "rgb(17, 34, 51)"
        assert host_styles["bodyBg"] == "rgb(250, 240, 230)"
        assert "Georgia" in host_styles["paraFont"]
        assert host_styles["paraSize"] == "19px"
        assert host_styles["paraColor"] == "rgb(17, 34, 51)"
        if theme == "compact":
            assert "Georgia" in host_styles["containerFont"]
            assert host_styles["containerSize"] == "19px"

        adversarial_host_doc = host_doc.replace("<body>", f"<body class='theme-{theme}'>", 1)
        page.set_content(adversarial_host_doc, wait_until="domcontentloaded")
        adv_styles = page.evaluate("""() => ({
            htmlBg: getComputedStyle(document.documentElement).backgroundColor,
            bodyMargin: getComputedStyle(document.body).margin,
            bodyBg: getComputedStyle(document.body).backgroundColor,
        })""")
        assert adv_styles == {
            "htmlBg": "rgba(0, 0, 0, 0)",
            "bodyMargin": "8px",
            "bodyBg": "rgb(250, 240, 230)",
        }, (theme, adv_styles)


def test_standalone_document_viewport_canvas_and_zero_white_margin(page, tmp_path):
    page.set_viewport_size({"width": 1280, "height": 800})
    expected_canvas = {
        "dark": {"bg": "rgb(13, 15, 18)", "color": "rgb(227, 230, 235)", "scheme": "dark"},
        "light": {"bg": "rgb(246, 248, 250)", "color": "rgb(36, 41, 47)", "scheme": "light"},
        "white": {"bg": "rgb(255, 255, 255)", "color": "rgb(36, 41, 47)", "scheme": "light"},
        "compact": {"bg": "rgba(0, 0, 0, 0)"},
    }
    for theme, expected in expected_canvas.items():
        article_html = _render_dict_html(theme=theme, disable_css=False, server_enabled=False)
        page.set_content(article_html, wait_until="domcontentloaded")
        metrics = page.evaluate("""() => {
            const htmlCs = getComputedStyle(document.documentElement);
            const bodyCs = getComputedStyle(document.body);
            const rect = document.querySelector('.kw-lookup-container').getBoundingClientRect();
            return {
                htmlMargin: htmlCs.margin,
                htmlBg: htmlCs.backgroundColor,
                htmlScheme: htmlCs.colorScheme,
                bodyMargin: bodyCs.margin,
                bodyPadding: bodyCs.padding,
                bodyBg: bodyCs.backgroundColor,
                bodyColor: bodyCs.color,
                bodyScheme: bodyCs.colorScheme,
                containerTop: rect.top,
            };
        }""")
        assert metrics["htmlMargin"] == "0px", (theme, metrics)
        assert metrics["bodyMargin"] == "0px", (theme, metrics)
        assert metrics["bodyPadding"] == "0px", (theme, metrics)
        assert metrics["containerTop"] == 0, (theme, metrics)
        assert metrics["htmlBg"] == expected["bg"], (theme, metrics)
        assert metrics["bodyBg"] == expected["bg"], (theme, metrics)
        if "color" in expected:
            assert metrics["bodyColor"] == expected["color"], (theme, metrics)
        if "scheme" in expected:
            assert metrics["htmlScheme"] == expected["scheme"], (theme, metrics)
            assert metrics["bodyScheme"] == expected["scheme"], (theme, metrics)

    web_copy = tmp_path / "web"
    shutil.copytree(ROOT / "web", web_copy)
    (web_copy / "dict" / "document.css").unlink()
    with pytest.raises(FileNotFoundError, match=r"document\.css"):
        desk._build_dict_article_document(
            "<div></div>",
            safe_theme="dark",
            disable_css=False,
            is_interactive=False,
            article_id="",
            article_config=None,
            web_dir=web_copy,
        )


# ---------------------------------------------------------------------------
# 3. Bounded Selection Column Geometry & Zero Reflow
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("theme", ["compact", "dark", "light", "white"])
def test_bounded_selection_column_width_and_zero_reflow(page, theme):
    page.set_viewport_size({"width": 1280, "height": 800})
    html = _render_dict_html(theme=theme, server_enabled=True, api_token=TOKEN)

    def handle_tag(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"status": "success", "data": {"ok": True, "fingerprint": "fp-next"}}),
        )

    page.route("**/api/v1/tag", handle_tag)
    page.set_content(html, wait_until="domcontentloaded")
    page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')

    widths = page.evaluate("""() => ({
        th: document.querySelector('th.kw-tag-header').getBoundingClientRect().width,
        tds: Array.from(document.querySelectorAll('td.kw-tag-control')).map(td => td.getBoundingClientRect().width),
    })""")
    assert 36.0 <= widths["th"] <= 40.0, (theme, widths)
    assert widths["tds"] and all(36.0 <= w <= 40.0 for w in widths["tds"]), (theme, widths)

    measure_rows = """() => Array.from(document.querySelectorAll('.kw-lemmas-table tbody tr')).map(tr => {
        const r = tr.getBoundingClientRect();
        return {top: r.top, height: r.height};
    })"""
    before = page.evaluate(measure_rows)
    row0 = page.locator('.kw-lemmas-table tbody tr').first
    row0.locator(".kw-tag-checkbox").click()
    expect(row0).to_have_class(re.compile(r"\bkw-row-selected\b"))
    after = page.evaluate(measure_rows)
    assert len(before) == len(after) == 2
    for b, a in zip(before, after):
        assert abs(a["top"] - b["top"]) < 0.5, (theme, before, after)
        assert abs(a["height"] - b["height"]) < 0.5, (theme, before, after)


# ---------------------------------------------------------------------------
# 4. Offline Static Output & Explicit Empty-Token Authority
# ---------------------------------------------------------------------------


def test_offline_static_output_and_explicit_empty_token_authority(page):
    offline_html = _render_dict_html(server_enabled=False, api_token="live-secret-token")
    assert "<script" not in offline_html.lower()
    assert "live-secret-token" not in offline_html

    cfg, paths, gd, _ = desk.load_config(ROOT / "config.ini")
    gd = dict(gd)
    gd["server_enabled"] = False
    gd["server_api_key"] = "gd-secret-key"
    gd["sections"] = ["source", "translation", "lemmas"]
    gd["lemma_columns"] = ["lemma", "translation"]
    static_doc = desk.render_lookup_html(
        "Das Haus.", "de", "ru", cfg, paths, "20261206090002", gd,
        [], ["WordSource", "WordDestination"], [["Haus", "дом"]], "Дом.",
        session_zid="20261206090002", api_token="live-secret-token", server_enabled=False,
    )
    assert "<script" not in static_doc.lower()
    assert "live-secret-token" not in static_doc
    assert "gd-secret-key" not in static_doc

    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.route("**/*", lambda route: route.abort())
    page.set_content(static_doc, wait_until="domcontentloaded")
    assert errors == []
    assert "Das Haus." in page.locator("#source-container").inner_text()
    assert "Дом." in page.locator("#translation-container").inner_text()
    assert "Haus" in page.locator(".kw-lemmas-table").inner_text()
    assert page.locator(".kw-tag-checkbox").count() == 0
    assert page.locator(".kw-export-btn").count() == 0
    assert page.locator(".kw-interactive-status").count() == 0
    assert page.locator(".kw-actions-bar").count() == 0
    assert page.locator("#kw-action-toolbar").count() == 0

    gd_online = dict(gd)
    gd_online["server_enabled"] = True
    empty_tok_doc = desk.render_lookup_html(
        "Das Haus.", "de", "ru", cfg, paths, "20261206090003", gd_online,
        [], ["WordSource", "WordDestination"], [["Haus", "дом"]], "Дом.",
        session_zid="20261206090003", api_token="", server_enabled=True,
    )
    assert "gd-secret-key" not in empty_tok_doc
    assert extract_dict_article_config(empty_tok_doc).get("api_token") == ""


# ---------------------------------------------------------------------------
# 5. Multi-Article Isolation on a Single Host Page
# ---------------------------------------------------------------------------


def test_multi_article_isolation_on_single_host_page(page, running_controller):
    _, server, adapter = running_controller
    zid_a = "20261206090011"
    zid_b = "20261206090012"
    for zid, tok_word in ((zid_a, "Haus"), (zid_b, "Baum")):
        adapter.save_session(
            session_zid=zid, slug=f"multi-{zid}", source_language="de", target_language="ru",
            text_mode="single", source_raw_text=f"Das {tok_word}.",
            headers=HEADERS,
            data_rows=[[tok_word, tok_word, tok_word, "word", "", "", "n.", "n", "1", f"Das {tok_word}.", "T.", "0", "0"]],
            sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": f"Das {tok_word}.", "sentence_destination": "T."}],
        )

    fp_a = desk.compute_content_fingerprint(adapter.restore_session(zid_a)["data_rows"])
    fp_b = desk.compute_content_fingerprint(adapter.restore_session(zid_b)["data_rows"])
    doc_a = _render_dict_html(
        server_enabled=True, server_port=server.server_port, api_token=server.api_key,
        session_zid=zid_a, fingerprint=fp_a,
        data_rows=adapter.restore_session(zid_a)["data_rows"],
        config=server.config, resolved_paths=server.resolved_paths,
    )
    doc_b = _render_dict_html(
        server_enabled=True, server_port=server.server_port, api_token="wrong-token-b",
        session_zid=zid_b, fingerprint=fp_b,
        data_rows=adapter.restore_session(zid_b)["data_rows"],
        config=server.config, resolved_paths=server.resolved_paths,
    )
    style_match = re.search(r'<style class="kw-dict-article-style">.*?</style>', doc_a, flags=re.DOTALL)
    assert style_match is not None
    div_a, script_a = _extract_body_and_script(doc_a)
    div_b, script_b = _extract_body_and_script(doc_b)

    host_html = (
        f"<!DOCTYPE html><html><head><meta charset='utf-8'>{style_match.group(0)}</head>"
        f"<body class='gd-host'>{div_a}\n<hr>\n{div_b}\n{script_a}\n{script_b}</body></html>"
    )

    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    with _serve_host_html(host_html) as host_url:
        page.goto(host_url, wait_until="domcontentloaded")
        roots = page.locator(".kw-lookup-container[data-kw-article-id]")
        expect(roots).to_have_count(2)
        root_a = roots.nth(0)
        root_b = roots.nth(1)
        expect(root_a).to_have_attribute("data-kw-article-bound", "1")
        expect(root_b).to_have_attribute("data-kw-article-bound", "1")
        assert root_a.get_attribute("data-kw-article-id") != root_b.get_attribute("data-kw-article-id")

        with page.expect_response("**/api/v1/tag") as tag_a:
            root_a.locator(".kw-tag-checkbox").first.click()
        assert tag_a.value.status == 200
        expect(root_a.locator(".kw-tag-checkbox").first).to_be_checked()
        expect(root_a.locator(".kw-interactive-status")).to_contain_text("Saved")
        expect(root_b.locator(".kw-tag-checkbox").first).not_to_be_checked()
        assert root_b.locator(".kw-interactive-status").inner_text().strip() == ""
        assert adapter.db.get_words_by_session(zid_a)[0]["selected"] == 1
        assert adapter.db.get_words_by_session(zid_b)[0]["selected"] == 0

        with page.expect_response("**/api/v1/tag") as tag_b:
            root_b.locator(".kw-tag-checkbox").first.click()
        assert tag_b.value.status == 403
        expect(root_b.locator(".kw-tag-checkbox").first).not_to_be_checked()
        expect(root_b.locator(".kw-interactive-status")).to_contain_text("Unauthorized (403)")
        expect(root_a.locator(".kw-tag-checkbox").first).to_be_checked()
        assert adapter.db.get_words_by_session(zid_a)[0]["selected"] == 1
        assert adapter.db.get_words_by_session(zid_b)[0]["selected"] == 0
        assert page_errors == []


# ---------------------------------------------------------------------------
# 6. Real SQLite Tagging, Fingerprint Chaining, Origin: null, Merged Rows
# ---------------------------------------------------------------------------


def test_real_sqlite_checkbox_tagging_fingerprint_origin_null_and_merged_targets(page, running_controller):
    url, server, adapter = running_controller
    zid = "20261206090021"
    rows = [
        ["Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", "Das Haus.", "Дом.", "0", "0"],
        ["Baum", "Baum", "Baum", "дерево", "", "", "n.", "m", "2", "Der Baum.", "Дерево.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid, slug="tag-coords", source_language="de", target_language="ru",
        text_mode="multi", source_raw_text="Das Haus.\nDer Baum.",
        headers=HEADERS, data_rows=rows,
        sentences=[
            {"session_zid": zid, "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Дом."},
            {"session_zid": zid, "sentence_index": 2, "sentence_source": "Der Baum.", "sentence_destination": "Дерево."},
        ],
    )
    fp0 = desk.compute_content_fingerprint(adapter.restore_session(zid)["data_rows"])
    doc = _render_dict_html(
        text="Das Haus.\nDer Baum.",
        server_enabled=True, server_port=server.server_port, api_token=server.api_key,
        session_zid=zid, fingerprint=fp0, data_rows=rows,
        config=server.config, resolved_paths=server.resolved_paths,
    )

    with _serve_host_html(doc) as host_url:
        page.goto(host_url, wait_until="domcontentloaded")
        page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
        cb_baum = page.locator('.kw-lemmas-table tbody tr', has_text="Baum").locator(".kw-tag-checkbox")

        with page.expect_response("**/api/v1/tag") as first_tag:
            cb_baum.click()
        assert first_tag.value.status == 200
        fp1 = first_tag.value.json()["data"]["fingerprint"]
        assert fp1 and fp1 != fp0
        expect(cb_baum).to_be_checked()
        words1 = {(w["sentence_index"], w["token_order"]): w["selected"] for w in adapter.db.get_words_by_session(zid)}
        assert words1 == {(1, 0): 0, (2, 0): 1}

        with page.expect_response("**/api/v1/tag") as second_tag:
            cb_baum.click()
        assert second_tag.value.status == 200
        assert second_tag.value.request.post_data_json["fingerprint"] == fp1
        expect(cb_baum).not_to_be_checked()
        words2 = {(w["sentence_index"], w["token_order"]): w["selected"] for w in adapter.db.get_words_by_session(zid)}
        assert words2 == {(1, 0): 0, (2, 0): 0}

    # Opaque Origin: null (QtWebEngine / page.set_content)
    restored = adapter.restore_session(zid)
    opaque_doc = _render_dict_html(
        text="Das Haus.\nDer Baum.",
        server_enabled=True, server_port=server.server_port, api_token=server.api_key,
        session_zid=zid,
        fingerprint=desk.compute_content_fingerprint(restored["data_rows"]),
        data_rows=restored["data_rows"], headers=restored["headers"],
        config=server.config, resolved_paths=server.resolved_paths,
    )
    page.set_content(opaque_doc, wait_until="domcontentloaded")
    page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
    with page.expect_response("**/api/v1/tag") as opaque_tag:
        page.locator('.kw-lemmas-table tbody tr', has_text="Baum").locator(".kw-tag-checkbox").click()
    assert opaque_tag.value.status == 200
    assert {(w["sentence_index"], w["token_order"]): w["selected"] for w in adapter.db.get_words_by_session(zid)} == {
        (1, 0): 0,
        (2, 0): 1,
    }

    # Merged row all_row_ids multi-occurrence atomic commit & rollback
    zid_m = "20261206090022"
    m_headers = HEADERS + ["all_row_ids"]
    m_rows_db = [
        ["Baum", "Baum", "Baum", "дерево1", "", "", "n.", "m", "1", "Baum eins.", "Д1.", "1", "0", "0,1"],
        ["Baum", "Baum", "Baum", "дерево2", "", "", "n.", "m", "2", "Baum zwei.", "Д2.", "0", "0", ""],
    ]
    adapter.save_session(
        session_zid=zid_m, slug="merged-tag", source_language="de", target_language="ru",
        text_mode="multi", source_raw_text="Baum eins.\nBaum zwei.",
        headers=HEADERS, data_rows=[r[:-1] for r in m_rows_db],
        sentences=[
            {"session_zid": zid_m, "sentence_index": 1, "sentence_source": "Baum eins.", "sentence_destination": "Д1."},
            {"session_zid": zid_m, "sentence_index": 2, "sentence_source": "Baum zwei.", "sentence_destination": "Д2."},
        ],
    )
    m_fp = desk.compute_content_fingerprint(adapter.restore_session(zid_m)["data_rows"])
    m_doc = _render_dict_html(
        text="Baum eins.\nBaum zwei.",
        server_enabled=True, server_port=server.server_port, api_token=server.api_key,
        session_zid=zid_m, fingerprint=m_fp, headers=m_headers, data_rows=m_rows_db,
        config=server.config, resolved_paths=server.resolved_paths,
    )
    with _serve_host_html(m_doc) as m_url:
        page.goto(m_url, wait_until="domcontentloaded")
        page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
        cb_merged = page.locator('tr[data-row-id="0"] .kw-tag-checkbox')
        row_targets = json.loads(cb_merged.get_attribute("data-occurrence-targets") or "[]")
        assert {(t["sentence_idx"], t["token_order"]) for t in row_targets} == {(1, 1), (2, 0)}

        with page.expect_response("**/api/v1/tag") as m_tag:
            cb_merged.click()
        assert m_tag.value.status == 200
        sent_targets = {(t["sentence_idx"], t["token_order"]) for t in m_tag.value.request.post_data_json["occurrence_targets"]}
        assert sent_targets == {(1, 1), (2, 0)}
        assert {(w["sentence_index"], w["token_order"]): w["selected"] for w in adapter.db.get_words_by_session(zid_m)} == {
            (1, 1): 1,
            (2, 0): 1,
        }

    # Atomic rollback when second target does not exist (404)
    fresh_fp = desk.compute_content_fingerprint(adapter.restore_session(zid_m)["data_rows"])
    rollback_status, _ = _post_json(
        url + "/api/v1/tag",
        {
            "session_zid": zid_m,
            "language": "de",
            "row_id": 0,
            "token_order": 1,
            "sentence_idx": 1,
            "status": False,
            "fingerprint": fresh_fp,
            "occurrence_targets": [
                {"sentence_idx": 1, "token_order": 1},
                {"sentence_idx": 99, "token_order": 0},
            ],
        },
        headers={"X-API-Token": server.api_key},
    )
    assert rollback_status == 404
    assert {(w["sentence_index"], w["token_order"]): w["selected"] for w in adapter.db.get_words_by_session(zid_m)} == {
        (1, 1): 1,
        (2, 0): 1,
    }

    # 400 INVALID_PAYLOAD on malformed occurrence_targets
    for bad_targets in ("bad", [{"sentence_idx": 0, "token_order": 0}], [{"sentence_idx": 1, "token_order": -1}]):
        bad_status, bad_body = _post_json(
            url + "/api/v1/tag",
            {
                "session_zid": zid_m,
                "language": "de",
                "row_id": 0,
                "token_order": 1,
                "sentence_idx": 1,
                "status": False,
                "fingerprint": fresh_fp,
                "occurrence_targets": bad_targets,
            },
            headers={"X-API-Token": server.api_key},
        )
        assert bad_status == 400
        assert bad_body.get("error_code") == "INVALID_PAYLOAD"


# ---------------------------------------------------------------------------
# 7. Export to Anki Barrier & Cancel on Tag Failure
# ---------------------------------------------------------------------------


def test_export_to_anki_awaits_inflight_tag_and_cancels_on_tag_error(page, tmp_path, running_controller):
    _, server, adapter = running_controller
    fav_dir = _configure_export_world(server, adapter, tmp_path)
    zid = "20261206090031"
    rows = [
        ["Zebra", "Zebra", "Zebra", "зебра", "", "", "n.", "f", "1", "Zebra.", "Зебра.", "0", "0"],
        ["Alpha", "Alpha", "Alpha", "альфа", "", "", "n.", "f", "2", "Alpha.", "Альфа.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid, slug="export-barrier", source_language="de", target_language="ru",
        text_mode="multi", source_raw_text="Zebra.\nAlpha.",
        headers=HEADERS, data_rows=rows,
        sentences=[
            {"session_zid": zid, "sentence_index": 1, "sentence_source": "Zebra.", "sentence_destination": "Зебра."},
            {"session_zid": zid, "sentence_index": 2, "sentence_source": "Alpha.", "sentence_destination": "Альфа."},
        ],
    )
    fp0 = desk.compute_content_fingerprint(adapter.restore_session(zid)["data_rows"])
    doc = _render_dict_html(
        text="Zebra.\nAlpha.",
        server_enabled=True, server_port=server.server_port, api_token=server.api_key,
        session_zid=zid, fingerprint=fp0, data_rows=rows,
        config=server.config, resolved_paths=server.resolved_paths,
    )

    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    # Sub-case 1: Export waits for held /api/v1/tag and sends the updated fingerprint
    held_routes = []
    export_payloads = []

    def hold_tag(route):
        held_routes.append(route)

    def capture_export(route):
        export_payloads.append(route.request.post_data_json)
        resp = route.fetch()
        route.fulfill(response=resp)

    page.route("**/api/v1/tag", hold_tag)
    page.route("**/api/v1/export", capture_export)

    with _serve_host_html(doc) as host_url:
        page.goto(host_url, wait_until="domcontentloaded")
        page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')

        cb_alpha = page.locator('.kw-lemmas-table tbody tr', has_text="Alpha").locator(".kw-tag-checkbox")
        btn = page.locator(".kw-export-btn")
        status = page.locator(".kw-interactive-status")

        cb_alpha.click()
        wait_for_held(page, held_routes, 1)
        btn.click()
        expect(btn).to_be_disabled()
        expect(status).to_contain_text("Saving selection...")
        assert export_payloads == []

        with page.expect_response("**/api/v1/export") as exp_resp:
            held = held_routes.pop()
            real_tag_resp = held.fetch()
            assert real_tag_resp.status == 200
            updated_fp = real_tag_resp.json()["data"]["fingerprint"]
            held.fulfill(response=real_tag_resp)

        assert exp_resp.value.status == 200
        expect(btn).to_be_enabled()
        expect(status).to_contain_text("Exported 1 card")
        assert len(export_payloads) == 1
        assert export_payloads[0]["fingerprint"] == updated_fp
        assert export_payloads[0]["target_coordinates"] == [
            {"sentence_idx": 2, "token_order": 0, "session_zid": zid}
        ]
        exported_tsv = _read_exported_tsv(fav_dir)
        assert [r["WordSource"] for r in exported_tsv] == ["Alpha"]

    page.unroute("**/api/v1/tag")
    page.unroute("**/api/v1/export")

    # Sub-case 2: Export cancels cleanly when in-flight /api/v1/tag fails with 409 ROW_STALE
    adapter.db.batch_update_words(zid, [{"sentence_index": 2, "token_order": 0, "updates": {"selected": 0}}])
    restored2 = adapter.restore_session(zid)
    doc2 = _render_dict_html(
        text="Zebra.\nAlpha.",
        server_enabled=True, server_port=server.server_port, api_token=server.api_key,
        session_zid=zid, fingerprint=desk.compute_content_fingerprint(restored2["data_rows"]),
        data_rows=restored2["data_rows"], headers=restored2["headers"],
        config=server.config, resolved_paths=server.resolved_paths,
    )

    held_fail = []
    export_calls_2 = []
    page.route("**/api/v1/tag", lambda route: held_fail.append(route))
    page.route("**/api/v1/export", lambda route: (export_calls_2.append(route.request.url), route.abort("failed")))

    with _serve_host_html(doc2) as host_url2:
        page.goto(host_url2, wait_until="domcontentloaded")
        page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')

        row_alpha = page.locator('.kw-lemmas-table tbody tr', has_text="Alpha")
        cb_alpha2 = row_alpha.locator(".kw-tag-checkbox")
        btn2 = page.locator(".kw-export-btn")
        status2 = page.locator(".kw-interactive-status")

        cb_alpha2.click()
        wait_for_held(page, held_fail, 1)
        btn2.click()
        expect(btn2).to_be_disabled()

        held_fail.pop().fulfill(
            status=409,
            content_type="application/json",
            body=json.dumps({"status": "error", "error_code": "ROW_STALE", "message": "Stale fingerprint"}),
        )
        expect(btn2).to_be_enabled()
        expect(cb_alpha2).not_to_be_checked()
        expect(row_alpha).not_to_have_class(re.compile(r"\bkw-row-selected\b"))
        expect(status2).to_contain_text("Export cancelled:")
        expect(status2).to_contain_text("409 ROW_STALE")
        assert export_calls_2 == []

    page.unroute("**/api/v1/tag")
    page.unroute("**/api/v1/export")
    assert page_errors == []


# ---------------------------------------------------------------------------
# 8. Error Handling: Inline Status, Clean Revert, Zero Retries, Zero Pageerrors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name,status_code,body_payload,expected_text,abort_network",
    [
        ("403_unauth", 403, {"status": "error", "error_code": "UNAUTHORIZED", "message": "Forbidden"}, "Unauthorized (403)", False),
        ("409_stale", 409, {"status": "error", "error_code": "ROW_STALE", "message": "Stale"}, "409 ROW_STALE", False),
        ("409_busy", 409, {"status": "error", "error_code": "ROW_BUSY", "message": "Busy"}, "409 ROW_BUSY", False),
        ("502_non_json", 502, "Bad Gateway HTML", "Error updating tag (HTTP 502)", False),
        ("offline_abort", 0, None, "Offline (tag failed)", True),
    ],
)
def test_error_handling_inline_status_and_clean_revert(page, case_name, status_code, body_payload, expected_text, abort_network):
    html = _render_dict_html(server_enabled=True, api_token=TOKEN)
    calls = []

    def handle_tag(route):
        calls.append(route.request.url)
        if abort_network:
            route.abort("failed")
        elif isinstance(body_payload, str):
            route.fulfill(status=status_code, content_type="text/html", body=body_payload)
        else:
            route.fulfill(status=status_code, content_type="application/json", body=json.dumps(body_payload))

    page_errors = []
    reloads = {"count": 0}
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    page.route("**/api/v1/tag", handle_tag)
    page.set_content(html, wait_until="domcontentloaded")
    page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
    page.evaluate("() => { window.addEventListener('beforeunload', () => { window.__unloaded = true; }); }")

    row0 = page.locator('tr[data-row-id="0"]')
    cb0 = row0.locator(".kw-tag-checkbox")
    status = page.locator(".kw-interactive-status")

    cb0.click()
    expect(status).to_have_class(re.compile(r"\bis-visible\b"))
    expect(status).to_have_class(re.compile(r"\bis-error\b"))
    expect(status).to_contain_text(expected_text)
    expect(cb0).not_to_be_checked()
    expect(row0).not_to_have_class(re.compile(r"\bkw-row-selected\b"))
    assert row0.get_attribute("data-selected") == "0"
    assert len(calls) == 1, f"[{case_name}] expected zero retries, got {len(calls)}"
    assert not page.evaluate("() => Boolean(window.__unloaded)")
    assert reloads["count"] == 0
    assert page_errors == []


# ---------------------------------------------------------------------------
# 9. Static JS Syntax Check, Asset Hygiene & Complexity Ceiling (CC <= 7)
# ---------------------------------------------------------------------------


def test_dict_assets_static_hygiene_and_complexity_ceiling():
    node_exe = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
    assert Path(node_exe).exists(), "Node.js is required for article.js syntax verification"
    article_js = ROOT / "web" / "dict" / "article.js"
    syntax = subprocess.run([node_exe, "--check", str(article_js)], capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr or syntax.stdout

    js_text = article_js.read_text(encoding="utf-8")
    for forbidden in ("document.getElementById", "window.AppState", "window.__CONFIG__", "localStorage", "sessionStorage"):
        assert forbidden not in js_text, f"Forbidden global/storage primitive in article.js: {forbidden}"
    assert not re.search(r"catch\s*\([^)]*\)\s*\{\s*\}", js_text), "Empty catch block in article.js"

    js_cc = _measure_js_function_complexities(article_js)
    over_js = {fn: cc for fn, cc in js_cc.items() if cc > 7}
    assert over_js == {}, f"article.js functions exceeding CC <= 7: {over_js}"

    desk_tree = ast.parse((ROOT / "kardenwort_desk.py").read_text(encoding="utf-8"))
    desk_targets = {
        "_next_dict_article_id",
        "_coalesce_lookup_text",
        "_resolve_lookup_role_fields",
        "_resolve_lookup_server_url",
        "_resolve_lookup_server_settings",
        "_build_dict_article_config",
        "_build_dict_article_document",
        "_render_lookup_html_impl",
    }
    desk_cc = {node.name: complexity(node) for node in functions(desk_tree) if node.name in desk_targets}
    assert set(desk_cc) == desk_targets
    assert max(desk_cc.values()) <= 7, desk_cc

    ctrl_tree = ast.parse((ROOT / "kardenwort_controller.py").read_text(encoding="utf-8"))
    ctrl_targets = {
        "_optional_target_lemma",
        "_parse_tag_occurrence_target",
        "_parse_tag_occurrence_targets",
        "_build_tag_deltas",
        "_send_cors_headers",
        "_is_loopback_host",
        "_is_goldendict_article_origin",
        "_origin_allowed",
        "_requires_origin_token",
        "_validate_request_origin",
        "_is_own_controller_origin",
        "_is_goldendict_iframe_origin_or_referer",
        "_is_goldendict_client_identity",
        "_has_valid_goldendict_fetch_metadata",
        "_is_goldendict_website_lookup",
        "_send_credential_html",
    }
    ctrl_cc = {node.name: complexity(node) for node in functions(ctrl_tree) if node.name in ctrl_targets}
    assert set(ctrl_cc) == ctrl_targets
    assert max(ctrl_cc.values()) <= 7, ctrl_cc


def _http_call(server, method: str, path: str, *, headers: dict | None = None, body: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        raw_body = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = dict(headers or {})
        if body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        raw_resp = resp.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, raw_resp
    finally:
        conn.close()


def test_goldendict_gdlookup_origin_cors_preflight_tagging_and_credential_boundary(running_controller):
    _, server, adapter = running_controller
    zid = "20261206152001"
    rows = [
        ["Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", "Das Haus.", "Дом.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug="gd-origin-test",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        headers=HEADERS,
        data_rows=rows,
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Дом."}],
    )
    fp0 = desk.compute_content_fingerprint(adapter.restore_session(zid)["data_rows"])
    gd_origin = "gdlookup://localhost"

    # 1. Preflight OPTIONS for /api/v1/tag and /api/v1/export with gdlookup://localhost + PNA
    for api_path in ("/api/v1/tag", "/api/v1/export"):
        st_opt, hdrs_opt, _ = _http_call(
            server,
            "OPTIONS",
            api_path,
            headers={
                "Origin": gd_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-api-token",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        assert st_opt == 204
        assert hdrs_opt.get("access-control-allow-origin") == gd_origin
        assert hdrs_opt.get("access-control-allow-private-network") == "true"

    tag_payload = {
        "session_zid": zid,
        "language": "de",
        "row_id": 0,
        "token_order": 0,
        "sentence_idx": 1,
        "status": True,
        "fingerprint": fp0,
    }

    # 2. Unauthenticated POST /api/v1/tag from gdlookup://localhost rejects 403 and mutates nothing
    st_no_tok, _, body_no_tok = _http_call(
        server,
        "POST",
        "/api/v1/tag",
        headers={"Origin": gd_origin},
        body=tag_payload,
    )
    assert st_no_tok == 403
    assert json.loads(body_no_tok)["error_code"] == "UNAUTHORIZED"
    assert [w["selected"] for w in adapter.db.get_words_by_session(zid)] == [0]

    # 3. Authenticated POST /api/v1/tag from gdlookup://localhost persists selection and reflects ACAO
    st_ok, hdrs_ok, body_ok = _http_call(
        server,
        "POST",
        "/api/v1/tag",
        headers={"Origin": gd_origin, "X-API-Token": server.api_key},
        body=tag_payload,
    )
    assert st_ok == 200
    assert hdrs_ok.get("access-control-allow-origin") == gd_origin
    fp1 = json.loads(body_ok)["data"]["fingerprint"]
    assert fp1 and fp1 != fp0
    assert [w["selected"] for w in adapter.db.get_words_by_session(zid)] == [1]

    # 4. Non-loopback GoldenDict scheme origin is rejected cleanly
    st_evil, hdrs_evil, _ = _http_call(
        server,
        "OPTIONS",
        "/api/v1/tag",
        headers={"Origin": "gdlookup://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert st_evil == 403
    assert "access-control-allow-origin" not in hdrs_evil

    # 5. Credential-bearing GET /api/v1/lookup without token rejects 403 without key or ACAO
    st_lkp, hdrs_lkp, body_lkp = _http_call(
        server,
        "GET",
        f"/api/v1/lookup?session_zid={zid}&language=de",
        headers={"Origin": gd_origin},
    )
    assert st_lkp == 403
    assert server.api_key not in body_lkp
    assert "access-control-allow-origin" not in hdrs_lkp

    # 6. OPTIONS preflight on credential-bearing /api/v1/lookup must NOT reflect gdlookup://localhost
    st_lkp_opt, hdrs_lkp_opt, _ = _http_call(
        server,
        "OPTIONS",
        f"/api/v1/lookup?session_zid={zid}&language=de",
        headers={"Origin": gd_origin, "Access-Control-Request-Method": "GET"},
    )
    assert st_lkp_opt == 204
    assert "access-control-allow-origin" not in hdrs_lkp_opt

    # 7. GoldenDict-ng Website iframe scheme origin (iframe-http://127.0.0.1:<port>) preflight & token auth
    iframe_origin = f"iframe-http://127.0.0.1:{server.server_port}"
    st_if_opt, hdrs_if_opt, _ = _http_call(
        server,
        "OPTIONS",
        "/api/v1/tag",
        headers={
            "Origin": iframe_origin,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-api-token",
            "Access-Control-Request-Private-Network": "true",
        },
    )
    assert st_if_opt == 204
    assert hdrs_if_opt.get("access-control-allow-origin") == iframe_origin
    assert hdrs_if_opt.get("access-control-allow-private-network") == "true"

    untag_payload = dict(tag_payload, status=False, fingerprint=fp1)
    st_if_no_tok, _, body_if_no_tok = _http_call(
        server,
        "POST",
        "/api/v1/tag",
        headers={"Origin": iframe_origin},
        body=untag_payload,
    )
    assert st_if_no_tok == 403
    assert json.loads(body_if_no_tok)["error_code"] == "UNAUTHORIZED"
    assert [w["selected"] for w in adapter.db.get_words_by_session(zid)] == [1]

    st_if_ok, hdrs_if_ok, _ = _http_call(
        server,
        "POST",
        "/api/v1/tag",
        headers={"Origin": iframe_origin, "X-API-Token": server.api_key},
        body=untag_payload,
    )
    assert st_if_ok == 200
    assert hdrs_if_ok.get("access-control-allow-origin") == iframe_origin
    assert [w["selected"] for w in adapter.db.get_words_by_session(zid)] == [0]

    st_if_evil, hdrs_if_evil, _ = _http_call(
        server,
        "OPTIONS",
        "/api/v1/tag",
        headers={"Origin": "iframe-http://evil.example", "Access-Control-Request-Method": "POST"},
    )
    assert st_if_evil == 403
    assert "access-control-allow-origin" not in hdrs_if_evil


def test_goldendict_website_iframe_lookup_allows_interactive_tagging_and_blocks_web_iframes(page, running_controller):
    url, server, adapter = running_controller
    zid = "20261206155601"
    source_text = "Das Haus."
    rows = [
        ["Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", "Das Haus.", "Дом.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug=desk.generate_slug(source_text),
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=source_text,
        headers=HEADERS,
        data_rows=rows,
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": source_text, "sentence_destination": "Дом."}],
    )
    lookup_path = "/lookup?text=Das+Haus.&language=de&target-lang=ru&theme=dark&bypass-lang-check=true"
    expected_csp = "frame-ancestors gdlookup: gdprg: gdweb: gdau: gdobj: bres: qrc: iframe-http: iframe-https:"
    qt_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) QtWebEngine/6.7.0 Chrome/118.0.0.0 Safari/537.36"
    )

    # 1. GoldenDict Website iframe with Referer: gdlookup://localhost/ is admitted with narrow CSP
    st_ref, hdrs_ref, body_ref = _http_call(
        server,
        "GET",
        lookup_path,
        headers={
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
            "Referer": "gdlookup://localhost/",
        },
    )
    assert st_ref == 200
    assert hdrs_ref.get("content-security-policy") == expected_csp
    assert hdrs_ref.get("cache-control") == "no-store"
    assert hdrs_ref.get("referrer-policy") == "no-referrer"
    assert "kw-theme-dark" in body_ref
    cfg_ref = extract_dict_article_config(body_ref)
    assert cfg_ref.get("api_token") == server.api_key
    assert cfg_ref.get("server_url") == f"http://127.0.0.1:{server.server_port}"

    # 2. Bare QtWebEngine User-Agent cross-site iframe without Referer is rejected (403)
    st_ua, hdrs_ua, body_ua = _http_call(
        server,
        "GET",
        lookup_path,
        headers={
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
            "User-Agent": qt_ua,
        },
    )
    assert st_ua == 403
    assert hdrs_ua.get("content-security-policy") == "frame-ancestors 'none'"
    assert server.api_key not in body_ua

    # 2b. GoldenDict-ng WebUrlRequestInterceptor rewrites Origin/Referer to own controller URL and sets GoldenDict/WebEngine UA
    gd_ng_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) QtWebEngine/6.7.0 Chrome/118.0.0.0 Safari/537.36 GoldenDict/WebEngine"
    )
    st_gd_ng, hdrs_gd_ng, body_gd_ng = _http_call(
        server,
        "GET",
        lookup_path,
        headers={
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
            "Origin": url,
            "Referer": f"{url}{lookup_path}",
            "User-Agent": gd_ng_ua,
        },
    )
    assert st_gd_ng == 200
    assert hdrs_gd_ng.get("content-security-policy") == expected_csp
    assert hdrs_gd_ng.get("referrer-policy") == "no-referrer"
    assert "kw-theme-dark" in body_gd_ng
    assert extract_dict_article_config(body_gd_ng).get("api_token") == server.api_key

    # 3. End-to-end Playwright click-selection against the live /lookup Website response
    gd_ctx = page.context.browser.new_context(user_agent=qt_ua)
    try:
        gd_page = gd_ctx.new_page()
        gd_page.goto(f"{url}{lookup_path}", wait_until="domcontentloaded")
        gd_page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
        cb = gd_page.locator('.kw-lemmas-table tbody tr', has_text="Haus").locator(".kw-tag-checkbox")
        row = gd_page.locator('.kw-lemmas-table tbody tr', has_text="Haus")
        with gd_page.expect_response("**/api/v1/tag") as tag_resp:
            cb.click()
        assert tag_resp.value.status == 200
        assert tag_resp.value.request.headers.get("referer") == f"{url}{lookup_path}"
        expect(cb).to_be_checked()
        expect(row).to_have_class(re.compile(r"\bkw-row-selected\b"))
        assert [w["selected"] for w in adapter.db.get_words_by_session(zid)] == [1]
    finally:
        gd_ctx.close()

    # 4. Negative controls: web iframes, Chrome UA, bare Mozilla/5.0, non-lookup routes, and cross-port origins remain blocked (403)
    chrome_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36"
    for neg_path, neg_headers in (
        (
            lookup_path,
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "Referer": "https://evil.example/",
                "User-Agent": chrome_ua,
            },
        ),
        (
            lookup_path,
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "Referer": "https://evil.example/",
                "User-Agent": gd_ng_ua,
            },
        ),
        (
            lookup_path,
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "same-site",
                "Origin": "http://127.0.0.1:59998",
                "Referer": "http://127.0.0.1:59998/",
                "User-Agent": gd_ng_ua,
            },
        ),
        (
            lookup_path,
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "User-Agent": chrome_ua,
            },
        ),
        (
            lookup_path,
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "Origin": url,
                "Referer": f"{url}{lookup_path}",
                "User-Agent": chrome_ua,
            },
        ),
        (
            lookup_path,
            {"User-Agent": "Mozilla/5.0"},
        ),
        (
            lookup_path,
            {"User-Agent": "Python-urllib/3.12"},
        ),
        (
            f"/session/render?session_zid={zid}",
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "Origin": url,
                "Referer": f"{url}/session/render?session_zid={zid}",
                "User-Agent": gd_ng_ua,
            },
        ),
        (
            f"/api/v1/lookup?session_zid={zid}&language=de",
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "Origin": url,
                "Referer": f"{url}/api/v1/lookup?session_zid={zid}&language=de",
                "User-Agent": gd_ng_ua,
            },
        ),
        (
            "/admin",
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "Origin": url,
                "Referer": f"{url}/admin",
                "User-Agent": gd_ng_ua,
            },
        ),
    ):
        st_neg, hdrs_neg, body_neg = _http_call(server, "GET", neg_path, headers=neg_headers)
        assert st_neg == 403, (neg_path, neg_headers, st_neg)
        assert hdrs_neg.get("content-security-policy") == "frame-ancestors 'none'"
        assert server.api_key not in body_neg

    # 5. Blank server key must still reject effectful /lookup GET with TOKEN_NOT_CONFIGURED
    saved_key = server.api_key
    server.api_key = ""
    try:
        for blank_headers in (
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "Referer": "gdlookup://localhost/",
                "User-Agent": qt_ua,
            },
            {
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
                "Origin": url,
                "Referer": f"{url}{lookup_path}",
                "User-Agent": gd_ng_ua,
            },
        ):
            st_blank, hdrs_blank, body_blank = _http_call(
                server,
                "GET",
                lookup_path,
                headers=blank_headers,
            )
            assert st_blank == 403
            assert hdrs_blank.get("content-security-policy") == "frame-ancestors 'none'"
            assert json.loads(body_blank)["error_code"] == "TOKEN_NOT_CONFIGURED"
    finally:
        server.api_key = saved_key


# ---------------------------------------------------------------------------
# 10. Hardening Regression Contracts (20261206223857)
# ---------------------------------------------------------------------------


def test_goldendict_website_admission_rejects_bare_ua_and_session_project_routes(running_controller):
    from kardenwort_db import KardenwortDB

    url, server, adapter = running_controller
    zid = "20261206231001"
    source_text = "Das Haus."
    rows = [
        ["Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", source_text, "Дом.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug=desk.generate_slug(source_text),
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=source_text,
        headers=HEADERS,
        data_rows=rows,
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": source_text, "sentence_destination": "Дом."}],
    )
    db = KardenwortDB(config=server.config, resolved_paths=server.resolved_paths)
    pid = db.create_project("GD Auth Hardening Project")
    db.link_session_to_project(pid, zid, order_index=0)

    qt_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) QtWebEngine/6.7.0 Chrome/118.0.0.0 Safari/537.36"
    )
    gd_ng_ua = f"{qt_ua} GoldenDict/WebEngine"
    text_lookup_path = "/lookup?text=Das+Haus.&language=de&target-lang=ru&bypass-lang-check=true"
    expected_csp = "frame-ancestors gdlookup: gdprg: gdweb: gdau: gdobj: bres: qrc: iframe-http: iframe-https:"

    blocked_cases = (
        # Bare QtWebEngine / GoldenDict User-Agent without Fetch Metadata or GoldenDict Referer
        (text_lookup_path, {"User-Agent": qt_ua}),
        (text_lookup_path, {"User-Agent": gd_ng_ua, "Origin": url, "Referer": f"{url}{text_lookup_path}"}),
        # GoldenDict-scheme Referer paired with hostile non-navigate Fetch Metadata
        (
            text_lookup_path,
            {
                "Referer": "gdlookup://localhost/",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Site": "cross-site",
            },
        ),
        # Session and project aliases on /lookup must never receive GoldenDict iframe bypass admission
        (
            f"/lookup?session_zid={zid}",
            {
                "User-Agent": gd_ng_ua,
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
            },
        ),
        (
            f"/lookup?zid={zid}",
            {"Referer": "gdlookup://localhost/"},
        ),
        (
            f"/lookup?session_zid={zid}&text=Das+Haus.&language=de",
            {
                "User-Agent": gd_ng_ua,
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
            },
        ),
        (
            f"/lookup?project_id={pid}",
            {
                "User-Agent": gd_ng_ua,
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
            },
        ),
        (
            f"/lookup?project={pid}",
            {
                "Referer": "gdlookup://localhost/",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "iframe",
                "Sec-Fetch-Site": "cross-site",
            },
        ),
    )

    for neg_path, neg_headers in blocked_cases:
        st, hdrs, body = _http_call(server, "GET", neg_path, headers=neg_headers)
        assert st == 403, (neg_path, neg_headers, st, body[:200])
        assert hdrs.get("content-security-policy") == "frame-ancestors 'none'"
        assert server.api_key not in body

    # Legacy gdlookup:// Referer without Fetch Metadata remains admitted for text-only /lookup
    st_legacy, hdrs_legacy, body_legacy = _http_call(
        server,
        "GET",
        text_lookup_path,
        headers={"Referer": "gdlookup://localhost/"},
    )
    assert st_legacy == 200
    assert hdrs_legacy.get("content-security-policy") == expected_csp
    assert extract_dict_article_config(body_legacy).get("api_token") == server.api_key


def test_shared_coordinate_composite_words_tag_and_export_with_target_lemma(page, tmp_path, running_controller):
    _, server, adapter = running_controller
    fav_dir = _configure_export_world(server, adapter, tmp_path)
    zid = "20261206231002"
    sent = "hover-highlight text."
    rows = [
        ["hover-highlight", "hover-highlight", "hover-highlight", "подсветка", "", "", "n.", "f", "1", sent, "подсветка.", "0", "0"],
        ["hover-highlight", "hover", "hover-highlight", "наведение", "", "", "n.", "n", "1", sent, "подсветка.", "0", "0"],
        ["text", "text", "text", "текст", "", "", "n.", "m", "1", sent, "подсветка.", "1", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug="shared-coords",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=sent,
        headers=HEADERS,
        data_rows=rows,
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": sent, "sentence_destination": "подсветка."}],
    )

    occ = desk.lookup_occurrence_targets(HEADERS, rows, {})
    assert occ[id(rows[0])] == [{"sentence_idx": 1, "token_order": 0, "target_lemma": "hover-highlight"}]
    assert occ[id(rows[1])] == [{"sentence_idx": 1, "token_order": 0, "target_lemma": "hover"}]
    assert occ[id(rows[2])] == [{"sentence_idx": 1, "token_order": 1}]

    st_html, _, doc = _http_call(
        server,
        "GET",
        f"/?session_zid={zid}&view=goldendict",
        headers={"X-API-Token": server.api_key},
    )
    assert st_html == 200

    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))
    tag_payloads = []
    export_payloads = []

    def handle_tag(route):
        tag_payloads.append(route.request.post_data_json)
        resp = route.fetch()
        route.fulfill(response=resp)

    def handle_export(route):
        export_payloads.append(route.request.post_data_json)
        resp = route.fetch()
        route.fulfill(response=resp)

    page.route("**/api/v1/tag", handle_tag)
    page.route("**/api/v1/export", handle_export)

    try:
        with _serve_host_html(doc) as host_url:
            page.goto(host_url, wait_until="domcontentloaded")
            page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')

            row_hover = page.locator(".kw-lemmas-table tbody tr").filter(
                has=page.locator("td.col-lemma", has_text=re.compile(r"^hover$"))
            )
            row_text = page.locator(".kw-lemmas-table tbody tr").filter(
                has=page.locator("td.col-lemma", has_text=re.compile(r"^text$"))
            )
            btn = page.locator(".kw-export-btn")
            status = page.locator(".kw-interactive-status")

            with page.expect_response("**/api/v1/tag") as tag_resp_1:
                row_hover.locator(".kw-tag-checkbox").click()
            assert tag_resp_1.value.status == 200
            assert tag_payloads[0]["occurrence_targets"] == [
                {"sentence_idx": 1, "token_order": 0, "target_lemma": "hover"}
            ]
            assert {w["lemma"]: w["selected"] for w in adapter.db.get_words_by_session(zid)} == {
                "hover-highlight": 0,
                "hover": 1,
                "text": 0,
            }

            with page.expect_response("**/api/v1/tag") as tag_resp_2:
                row_text.locator(".kw-tag-checkbox").click()
            assert tag_resp_2.value.status == 200
            assert tag_payloads[1]["occurrence_targets"] == [{"sentence_idx": 1, "token_order": 1}]

            with page.expect_response("**/api/v1/export") as exp_resp:
                btn.click()
            assert exp_resp.value.status == 200
            expect(status).to_contain_text("Exported 2 cards")

            coords = export_payloads[0]["target_coordinates"]
            assert len(coords) == 2
            assert {"sentence_idx": 1, "token_order": 0, "session_zid": zid, "target_lemma": "hover"} in coords
            assert {"sentence_idx": 1, "token_order": 1, "session_zid": zid} in coords

            exported_words = {r["WordSource"] for r in _read_exported_tsv(fav_dir)}
            assert exported_words == {"hover", "text"}
    finally:
        page.unroute("**/api/v1/tag")
        page.unroute("**/api/v1/export")

    assert page_errors == []


def test_live_bound_port_across_all_six_routes_ipv6_and_strict_query_flags(running_controller):
    from kardenwort_db import KardenwortDB

    _, server, adapter = running_controller
    assert server.server_port != 18335
    server.goldendict["server_port"] = 18335
    server.goldendict["heading_source"] = "__default__"
    server.goldendict["sections"] = ["source", "translation", "lemmas"]

    zid = "20261206231003"
    source_text = "Das Haus."
    rows = [
        ["Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", source_text, "Дом.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug=desk.generate_slug(source_text),
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=source_text,
        headers=HEADERS,
        data_rows=rows,
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": source_text, "sentence_destination": "Дом."}],
    )
    db = KardenwortDB(config=server.config, resolved_paths=server.resolved_paths)
    pid = db.create_project("Live Port Six Routes Project")
    db.link_session_to_project(pid, zid, order_index=0)

    expected_url = f"http://127.0.0.1:{server.server_port}"
    routes = (
        (f"/?project_id={pid}&view=goldendict", False),
        (f"/?session_zid={zid}&view=goldendict", False),
        ("/lookup?text=Das+Haus.&language=de&target-lang=ru&bypass-lang-check=true", False),
        (f"/api/v1/lookup?project_id={pid}", True),
        (f"/api/v1/lookup?session_zid={zid}&language=de", True),
        ("/api/v1/lookup?text=Das+Haus.&language=de&target-lang=ru&bypass-lang-check=true", True),
    )
    for route_path, is_json in routes:
        st, _, raw = _http_call(server, "GET", route_path, headers={"X-API-Token": server.api_key})
        assert st == 200, (route_path, st, raw[:200])
        html_doc = json.loads(raw)["data"]["html"] if is_json else raw
        assert extract_dict_article_config(html_doc)["server_url"] == expected_url, route_path

    # IPv6 host bracketing
    assert desk._resolve_lookup_server_url({"server_host": "::1", "server_port": server.server_port}) == f"http://[::1]:{server.server_port}"
    assert desk._resolve_lookup_server_url({"server_host": "[::1]", "server_port": server.server_port}) == f"http://[::1]:{server.server_port}"
    assert desk._resolve_lookup_server_url({"server_host": "2001:db8::1", "server_port": 19090}) == "http://[2001:db8::1]:19090"
    assert desk._resolve_lookup_server_url({"server_host": "127.0.0.1", "server_port": 19090}) == "http://127.0.0.1:19090"

    # Strict boolean query flag parsing across /lookup and /api/v1/lookup
    base_q = "text=Das+Haus.&language=de&target-lang=ru&bypass-lang-check=true"
    for route_prefix, is_json in (("/lookup", False), ("/api/v1/lookup", True)):
        for false_flags in ("disable-css=false&no-headings=false", "disable-css=0&no-headings=0"):
            st, _, raw = _http_call(server, "GET", f"{route_prefix}?{base_q}&{false_flags}", headers={"X-API-Token": server.api_key})
            assert st == 200
            html_doc = json.loads(raw)["data"]["html"] if is_json else raw
            assert '<style class="kw-dict-article-style">' in html_doc
            assert "<h3>Source Text</h3>" in html_doc

        for true_flags in ("disable-css=true&no-headings=true", "disable-css&no-headings"):
            st, _, raw = _http_call(server, "GET", f"{route_prefix}?{base_q}&{true_flags}", headers={"X-API-Token": server.api_key})
            assert st == 200
            html_doc = json.loads(raw)["data"]["html"] if is_json else raw
            assert '<style class="kw-dict-article-style">' not in html_doc
            assert '<style class="kw-dict-document-style">' not in html_doc
            assert "<h3>" not in html_doc


def test_project_dict_preview_omits_controls_script_and_token_keeping_inert_metadata(page, running_controller):
    from kardenwort_db import KardenwortDB

    _, server, adapter = running_controller
    zid = "20261206231004"
    source_text = "Das Haus."
    rows = [
        ["Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", source_text, "Дом.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug=desk.generate_slug(source_text),
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=source_text,
        headers=HEADERS,
        data_rows=rows,
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": source_text, "sentence_destination": "Дом."}],
    )
    db = KardenwortDB(config=server.config, resolved_paths=server.resolved_paths)
    pid = db.create_project("Read-Only Dict Preview Project")
    db.link_session_to_project(pid, zid, order_index=0)

    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    for route_path, is_json in (
        (f"/?project_id={pid}&view=goldendict", False),
        (f"/api/v1/lookup?project_id={pid}", True),
    ):
        st, _, raw = _http_call(server, "GET", route_path, headers={"X-API-Token": server.api_key})
        assert st == 200, (route_path, st)
        html_doc = json.loads(raw)["data"]["html"] if is_json else raw
        assert server.api_key not in html_doc
        assert "kw-article-script" not in html_doc

        cfg = extract_dict_article_config(html_doc)
        assert cfg.get("read_only_preview") is True
        assert cfg.get("api_token") == ""
        assert cfg.get("language") == "de"
        assert cfg.get("server_url") == f"http://127.0.0.1:{server.server_port}"

        page.set_content(html_doc, wait_until="domcontentloaded")
        assert page.locator('.kw-lookup-container[data-kw-read-only-preview="1"]').count() == 1
        for forbidden_selector in (
            ".kw-tag-header",
            ".kw-tag-checkbox",
            ".kw-actions-bar",
            ".kw-export-btn",
            ".kw-interactive-status",
            "script.kw-article-script",
        ):
            assert page.locator(forbidden_selector).count() == 0, (route_path, forbidden_selector)
        assert page.locator(".kw-lemmas-table tbody tr").count() >= 1

    assert page_errors == []


def test_rapid_checkbox_during_pending_export_and_queued_tag_error_banner_preservation(page, tmp_path, running_controller):
    _, server, adapter = running_controller
    fav_dir = _configure_export_world(server, adapter, tmp_path)
    zid = "20261206231005"
    rows = [
        ["Zebra", "Zebra", "Zebra", "зебра", "", "", "n.", "f", "1", "Zebra.", "Зебра.", "0", "0"],
        ["Alpha", "Alpha", "Alpha", "альфа", "", "", "n.", "f", "2", "Alpha.", "Альфа.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug="rapid-barrier",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Zebra.\nAlpha.",
        headers=HEADERS,
        data_rows=rows,
        sentences=[
            {"session_zid": zid, "sentence_index": 1, "sentence_source": "Zebra.", "sentence_destination": "Зебра."},
            {"session_zid": zid, "sentence_index": 2, "sentence_source": "Alpha.", "sentence_destination": "Альфа."},
        ],
    )
    fp0 = desk.compute_content_fingerprint(adapter.restore_session(zid)["data_rows"])
    doc = _render_dict_html(
        text="Zebra.\nAlpha.",
        server_enabled=True,
        server_port=server.server_port,
        api_token=server.api_key,
        session_zid=zid,
        fingerprint=fp0,
        data_rows=rows,
        config=server.config,
        resolved_paths=server.resolved_paths,
    )

    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    # Sub-case 1: Rapid second checkbox toggle while first tag + export are pending drains queue before export
    held_tags = []
    export_payloads = []
    page.route("**/api/v1/tag", lambda route: held_tags.append(route))

    def forward_export(route):
        export_payloads.append(route.request.post_data_json)
        resp = route.fetch()
        route.fulfill(response=resp)

    page.route("**/api/v1/export", forward_export)

    try:
        with _serve_host_html(doc) as host_url:
            page.goto(host_url, wait_until="domcontentloaded")
            page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')

            cb_zebra = page.locator(".kw-lemmas-table tbody tr", has_text="Zebra").locator(".kw-tag-checkbox")
            cb_alpha = page.locator(".kw-lemmas-table tbody tr", has_text="Alpha").locator(".kw-tag-checkbox")
            btn = page.locator(".kw-export-btn")
            status = page.locator(".kw-interactive-status")

            cb_zebra.click()
            wait_for_held(page, held_tags, 1)
            btn.click()
            expect(btn).to_be_disabled()
            assert export_payloads == []

            # Toggle second checkbox while Zebra + Export are both pending
            cb_alpha.click()

            # Release Zebra -> Alpha must execute before export runs
            held0 = held_tags.pop(0)
            resp0 = held0.fetch()
            assert resp0.status == 200
            held0.fulfill(response=resp0)

            wait_for_held(page, held_tags, 1)
            assert export_payloads == []
            expect(btn).to_be_disabled()

            with page.expect_response("**/api/v1/export") as exp_resp:
                held1 = held_tags.pop(0)
                resp1 = held1.fetch()
                assert resp1.status == 200
                fp2 = resp1.json()["data"]["fingerprint"]
                held1.fulfill(response=resp1)

            assert exp_resp.value.status == 200
            expect(btn).to_be_enabled()
            expect(status).to_contain_text("Exported 2 cards")
            assert len(export_payloads) == 1
            assert export_payloads[0]["fingerprint"] == fp2
            assert len(export_payloads[0]["target_coordinates"]) == 2
            assert {r["WordSource"] for r in _read_exported_tsv(fav_dir)} == {"Zebra", "Alpha"}
    finally:
        page.unroute("**/api/v1/tag")
        page.unroute("**/api/v1/export")

    # Sub-case 2: Failed tag followed by succeeded queued tag preserves error banner visibility
    adapter.db.batch_update_words(
        zid,
        [
            {"sentence_index": 1, "token_order": 0, "updates": {"selected": 0}},
            {"sentence_index": 2, "token_order": 0, "updates": {"selected": 0}},
        ],
    )
    restored2 = adapter.restore_session(zid)
    doc2 = _render_dict_html(
        text="Zebra.\nAlpha.",
        server_enabled=True,
        server_port=server.server_port,
        api_token=server.api_key,
        session_zid=zid,
        fingerprint=desk.compute_content_fingerprint(restored2["data_rows"]),
        data_rows=restored2["data_rows"],
        headers=restored2["headers"],
        config=server.config,
        resolved_paths=server.resolved_paths,
    )

    held_tags_2 = []
    page.route("**/api/v1/tag", lambda route: held_tags_2.append(route))

    try:
        with _serve_host_html(doc2) as host_url2:
            page.goto(host_url2, wait_until="domcontentloaded")
            page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')

            cb_zebra2 = page.locator(".kw-lemmas-table tbody tr", has_text="Zebra").locator(".kw-tag-checkbox")
            cb_alpha2 = page.locator(".kw-lemmas-table tbody tr", has_text="Alpha").locator(".kw-tag-checkbox")
            status2 = page.locator(".kw-interactive-status")

            cb_zebra2.click()
            wait_for_held(page, held_tags_2, 1)
            cb_alpha2.click()

            held_tags_2.pop(0).fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps({"status": "error", "error_code": "ROW_STALE", "message": "Stale fingerprint"}),
            )

            wait_for_held(page, held_tags_2, 1)
            resp_ok = held_tags_2[0].fetch()
            assert resp_ok.status == 200
            held_tags_2.pop(0).fulfill(response=resp_ok)

            expect(cb_alpha2).to_be_checked()
            expect(cb_zebra2).not_to_be_checked()
            expect(status2).to_have_class(re.compile(r"\bis-visible\b"))
            expect(status2).to_have_class(re.compile(r"\bis-error\b"))
            expect(status2).to_contain_text("409 ROW_STALE")
            assert "Saved" not in status2.inner_text()
            assert {w["lemma"]: w["selected"] for w in adapter.db.get_words_by_session(zid)} == {
                "Zebra": 0,
                "Alpha": 1,
            }
    finally:
        page.unroute("**/api/v1/tag")

    assert page_errors == []


def test_classification_columns_core_lookup_provenance_combined_parity_and_helper_cc(tmp_path, caplog, monkeypatch):
    from kardenwort_db import KardenwortDB

    # 1. Classification columns in render_section and parse_columns_list without unknown-token warnings
    with caplog.at_level(logging.WARNING):
        sec_html = desk.render_section(
            "lemmas",
            {
                "text": "Haus.",
                "headers": ["WordSource", "ClassificationOxford", "ClassificationGoethe"],
                "data_rows": [["Haus", "3k:A1", "B1"]],
                "column_tokens": ["lemma", "cefr", "oxford", "goethe"],
                "headings": {},
                "role_fields": {},
                "server_enabled": False,
                "occurrence_targets": {},
            },
        )
    assert '<th class="col-classification">CEFR</th>' in sec_html
    assert "3k:A1" in sec_html and "B1" in sec_html
    assert 'title="' in sec_html
    assert "Unknown lemma_columns token" not in caplog.text
    assert desk.parse_columns_list(
        "lemma,pos,gender,cefr,oxford,goethe,cambridge,classification",
        list(desk._LOOKUP_VALID_COLUMN_TOKENS),
    ) == ["lemma", "pos", "gender", "cefr", "oxford", "goethe", "cambridge", "classification"]

    # 2. Accurate core_lookup text_provenance from LookupResultTuple / SQLite / text_provider_chain
    db_path = tmp_path / "lookup_prov.db"
    KardenwortDB(db_path).run_migrations()
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text("[fields]\nWordSource=\nWordDestination=\n", encoding="utf-8")

    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "settings": {
            "default_language": "de",
            "default_target_language": "ru",
            "anki_mapping_file": str(mapping_path),
        },
        "storage": {"backend": "sqlite", "sqlite_path": str(db_path)},
        "pipeline": {"text_provider_chain": "deepl, google"},
        "languages": {"de_prompt": "de_prompt"},
        "environment": {"kardenwort_workspace": str(tmp_path)},
    })
    paths = {
        "kardenwort_workspace": tmp_path,
        "storage_backend": "sqlite",
        "sqlite_db_path": db_path,
        "results_dir": tmp_path,
        "anki_mapping_file": str(mapping_path),
    }
    adapter = desk.SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=str(db_path))
    z1 = "20261206231010"
    z2 = "20261206231011"
    adapter.save_session(
        session_zid=z1,
        slug="prov-persisted",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus.",
        headers=["WordSource", "WordDestination"],
        data_rows=[["Haus", "дом"]],
        sentences=[{"session_zid": z1, "sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": "Дом.", "text_provenance": "live:argos"}],
    )
    adapter.save_session(
        session_zid=z2,
        slug="prov-chain",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Baum.",
        headers=["WordSource", "WordDestination"],
        data_rows=[["Baum", "дерево"]],
        sentences=[{"session_zid": z2, "sentence_index": 1, "sentence_source": "Baum.", "sentence_destination": "Дерево.", "text_provenance": None}],
    )
    gd_base = {
        "format": "html",
        "sections": ["source", "translation", "lemmas"],
        "lemma_columns": ["lemma", "translation"],
        "server_enabled": False,
        "run_intellifiller": False,
    }

    monkeypatch.setattr(
        desk,
        "run_lookup_flow",
        lambda *a, **kw: desk.LookupResultTuple([], ["WordSource", "WordDestination"], [["Haus", "дом"]], "Дом.", z1, text_provenance="live:deepl"),
    )
    res_direct = desk.core_lookup("Haus.", "de", "ru", config=cfg, resolved_paths=paths, goldendict=gd_base, zid=z1, bypass_lang_check=True)
    assert res_direct["text_provenance"] == "live:deepl" and res_direct["textProvenance"] == "live:deepl"

    monkeypatch.setattr(
        desk,
        "run_lookup_flow",
        lambda *a, **kw: desk.LookupResultTuple([], ["WordSource", "WordDestination"], [["Haus", "дом"]], "Дом.", z1, text_provenance=None),
    )
    res_persisted = desk.core_lookup("Haus.", "de", "ru", config=cfg, resolved_paths=paths, goldendict=gd_base, zid=z1, bypass_lang_check=True)
    assert res_persisted["text_provenance"] == "live:argos" and res_persisted["textProvenance"] == "live:argos"

    monkeypatch.setattr(
        desk,
        "run_lookup_flow",
        lambda *a, **kw: desk.LookupResultTuple([], ["WordSource", "WordDestination"], [["Baum", "дерево"]], "Дерево.", z2, text_provenance=None),
    )
    res_chain = desk.core_lookup("Baum.", "de", "ru", config=cfg, resolved_paths=paths, goldendict=gd_base, zid=z2, bypass_lang_check=True)
    assert res_chain["text_provenance"] == "live:deepl" and res_chain["textProvenance"] == "live:deepl"

    # 3. render_lookup_combined server_enabled=None default parity
    sig = inspect.signature(desk.render_lookup_combined)
    assert sig.parameters["server_enabled"].default is None
    gd_combined = dict(gd_base, server_enabled=True, server_port=19100)
    combined_raw = desk.render_lookup_combined(
        "Haus.",
        "de",
        "ru",
        cfg,
        paths,
        z1,
        gd_combined,
        [],
        ["WordSource", "WordDestination", "SentenceSourceIndex", "TokenOrder"],
        [["Haus", "дом", "1", "0"]],
        "Дом.",
        session_zid=z1,
        api_token=TOKEN,
        fingerprint="fp-comb",
    )
    combined_payload = json.loads(combined_raw)
    assert extract_dict_article_config(combined_payload["html"])["session_zid"] == z1
    assert "kw-tag-checkbox" in combined_payload["html"].split("<body", 1)[1]

    # 4. Narrowed warning logging in _attach_sqlite_manifest_token_order
    caplog.clear()
    missing_db = tmp_path / "missing_manifest.db"
    err_cfg = configparser.ConfigParser()
    err_cfg.read_dict({"storage": {"backend": "sqlite", "sqlite_path": str(missing_db)}})
    with caplog.at_level(logging.WARNING):
        out_hdrs, out_rows = desk._attach_sqlite_manifest_token_order(
            ["WordSource"],
            [["Haus"]],
            "20261206231099",
            err_cfg,
            {"storage_backend": "sqlite", "sqlite_db_path": missing_db},
        )
    assert out_hdrs == ["WordSource"] and out_rows == [["Haus"]]
    assert "Could not attach SQLite manifest TokenOrder" in caplog.text

    # 5. CC <= 7 ceiling on all new and modified Python and JS helpers
    ctrl_tree = ast.parse((ROOT / "kardenwort_controller.py").read_text(encoding="utf-8"))
    new_ctrl_targets = {
        "_parse_query_flag",
        "_bound_server_port",
        "_lookup_goldendict_options",
        "_is_goldendict_text_lookup_query",
        "_resolve_lookup_query",
        "_has_valid_goldendict_fetch_metadata",
        "_has_valid_goldendict_iframe_proof",
        "_is_goldendict_website_lookup",
    }
    ctrl_cc = {node.name: complexity(node) for node in functions(ctrl_tree) if node.name in new_ctrl_targets}
    assert set(ctrl_cc) == new_ctrl_targets
    assert max(ctrl_cc.values()) <= 7, ctrl_cc

    desk_tree = ast.parse((ROOT / "kardenwort_desk.py").read_text(encoding="utf-8"))
    new_desk_targets = {
        "_format_lookup_http_host",
        "_resolve_lookup_server_url",
        "_str_or_empty",
        "_load_dict_style_block",
        "_resolve_lookup_server_settings",
        "_build_dict_article_config",
        "_build_dict_article_document",
        "_render_lookup_html_impl",
        "_lookup_row_lemma",
        "lookup_row_occurrence",
        "_disambiguate_shared_occurrence_targets",
        "lookup_occurrence_targets",
        "_resolve_lookup_column_field",
        "_lookup_column_token_map",
        "_sentence_provenance_value",
        "_extract_restored_text_provenance",
        "_resolve_lookup_text_provenance",
        "_needs_sqlite_manifest_token_order",
        "_attach_sqlite_manifest_token_order",
    }
    desk_cc = {node.name: complexity(node) for node in functions(desk_tree) if node.name in new_desk_targets}
    assert set(desk_cc) == new_desk_targets
    assert max(desk_cc.values()) <= 7, desk_cc

    js_cc = _measure_js_function_complexities(ROOT / "web" / "dict" / "article.js")
    assert {"beginTagBatchIfIdle", "finishOrDispatchExport", "drainTagQueueAndExport"}.issubset(js_cc)
    assert max(js_cc.values()) <= 7, js_cc


def _http_call_host(host: str, port: int, method: str, path: str, *, headers: dict | None = None, body: dict | None = None):
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        raw_body = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = dict(headers or {})
        if body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        raw_resp = resp.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, raw_resp
    finally:
        conn.close()


def test_german_cefr_classification_strict_cambridge_and_default_format_config(tmp_path, caplog):
    mapping = desk.load_anki_mapping(ROOT / "anki-mapping.ini")
    headers = list(desk.CANONICAL_ANKI_92_HEADERS)
    role_fields = desk.get_role_fields(mapping, headers)
    assert role_fields.get("oxford") == "ClassificationOxford"
    assert role_fields.get("goethe") == "ClassificationGoethe"
    assert "cambridge" not in role_fields

    idx_lemma = headers.index("WordSource")
    idx_dest = headers.index("WordDestination")
    idx_ox = headers.index("ClassificationOxford")
    idx_go = headers.index("ClassificationGoethe")

    de_row = [""] * len(headers)
    de_row[idx_lemma] = "Haus"
    de_row[idx_dest] = "дом"
    de_row[idx_ox] = ""
    de_row[idx_go] = "B1"

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        sec_de = desk.render_section(
            "lemmas",
            {
                "text": "Haus.",
                "language": "de",
                "headers": headers,
                "data_rows": [de_row],
                "column_tokens": ["lemma", "cefr", "classification", "cambridge"],
                "headings": {},
                "role_fields": role_fields,
                "server_enabled": False,
                "occurrence_targets": {},
            },
        )
    assert sec_de.count('<th class="col-classification">CEFR</th>') == 2
    assert sec_de.count('<td class="col-classification" title="Goethe: B1">B1</td>') == 2
    assert "Cefr:" not in sec_de
    assert "Classification:" not in sec_de
    assert "Unknown lemma_columns token: cambridge" in caplog.text

    txt_de = desk.render_lookup_text(
        "Haus.",
        "de",
        "ru",
        None,
        {"anki_mapping_file": str(ROOT / "anki-mapping.ini")},
        "20261207000001",
        {"sections": ["lemmas"], "lemma_columns": ["lemma", "cefr", "cambridge"]},
        [],
        headers,
        [de_row],
        "Дом.",
    )
    assert txt_de == "Haus\tB1"

    en_row = [""] * len(headers)
    en_row[idx_lemma] = "house"
    en_row[idx_dest] = "дом"
    en_row[idx_ox] = "3k:A1"
    en_row[idx_go] = ""
    sec_en = desk.render_section(
        "lemmas",
        {
            "text": "house",
            "language": "en",
            "headers": headers,
            "data_rows": [en_row],
            "column_tokens": ["lemma", "oxford", "cambridge", "cefr"],
            "headings": {},
            "role_fields": role_fields,
            "server_enabled": False,
            "occurrence_targets": {},
        },
    )
    assert sec_en.count('<th class="col-classification">CEFR</th>') == 2
    assert sec_en.count("3k:A1") == 2
    assert sec_en.count('title="3k: A1"') == 2

    # Data-aware fallback: English row with empty Oxford and populated Goethe picks Goethe;
    # all-empty rows resolve language-preferred header order.
    en_go_only = [""] * len(headers)
    en_go_only[idx_lemma] = "Haus"
    en_go_only[idx_go] = "B1"
    sec_en_go = desk.render_section(
        "lemmas",
        {
            "text": "Haus",
            "language": "en",
            "headers": headers,
            "data_rows": [en_go_only],
            "column_tokens": ["lemma", "cefr"],
            "headings": {},
            "role_fields": role_fields,
            "server_enabled": False,
            "occurrence_targets": {},
        },
    )
    assert '<td class="col-classification" title="Goethe: B1">B1</td>' in sec_en_go

    empty_row = [""] * len(headers)
    empty_row[idx_lemma] = "Haus"
    assert desk._lookup_column_token_map(headers, role_fields, language="de", data_rows=[empty_row])["cefr"] == "ClassificationGoethe"
    assert desk._lookup_column_token_map(headers, role_fields, language="en", data_rows=[empty_row])["cefr"] == "ClassificationOxford"

    # load_config() honors [goldendict] default_format ahead of legacy format alias
    for idx_cfg, (gd_body, expected_fmt) in enumerate((
        ("default_format = text\n", "text"),
        ("default_format = combined\nformat = html\n", "combined"),
        ("format = text\n", "text"),
        ("default_format =\nformat = combined\n", "combined"),
    )):
        ini_path = tmp_path / f"cfg_{idx_cfg}.ini"
        ini_path.write_text(
            f"[settings]\ndefault_target_language = ru\nanki_mapping_file = {(ROOT / 'anki-mapping.ini').as_posix()}\n[goldendict]\n{gd_body}",
            encoding="utf-8",
        )
        _, _, loaded_gd, _ = desk.load_config(ini_path)
        assert loaded_gd["format"] == expected_fmt, (gd_body, loaded_gd["format"])


def test_ipv6_controller_bind_and_live_bound_server_host_propagation(tmp_path):
    import socket
    from types import SimpleNamespace
    import kardenwort_controller as controller
    import kardenwort_controller_lifetime as ctrl_lifetime
    from kardenwort_db import KardenwortDB
    from kardenwort_state_runtime import refresh_preferences

    assert ctrl_lifetime._server_address_family(("::1", 0)) == socket.AF_INET6
    assert ctrl_lifetime._server_address_family(("[::1]", 18335)) == socket.AF_INET6
    assert ctrl_lifetime._server_address_family(("127.0.0.1", 0)) == socket.AF_INET
    assert ctrl_lifetime._server_address_family(("localhost", 0)) == socket.AF_INET
    assert ctrl_lifetime._server_address_family(None) == socket.AF_INET
    assert ctrl_lifetime._server_address_family(()) == socket.AF_INET

    cfg, paths, gd, _ = desk.load_config(ROOT / "config.ini")
    db_file = tmp_path / "ipv6_ctrl.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    cfg.set("storage", "backend", "sqlite")
    cfg.set("storage", "sqlite_path", str(db_file))
    cfg.set("server", "api_key", TOKEN)
    paths["storage_backend"] = "sqlite"
    paths["sqlite_db_path"] = db_file
    paths["results_dir"] = results_dir

    adapter = desk.SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=str(db_file))
    zid = "20261207010001"
    source_text = "Das Haus."
    rows = [["Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", source_text, "Дом.", "0", "0"]]
    adapter.save_session(
        session_zid=zid,
        slug=desk.generate_slug(source_text),
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=source_text,
        headers=HEADERS,
        data_rows=rows,
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": source_text, "sentence_destination": "Дом."}],
    )
    db = KardenwortDB(config=cfg, resolved_paths=paths)
    pid = db.create_project("IPv6 Live Bound Host Project")
    db.link_session_to_project(pid, zid, order_index=0)

    server = ctrl_lifetime.ControllerHTTPServer(("::1", 0), controller.ControllerRequestHandler)
    assert server.address_family == socket.AF_INET6
    assert server.allow_reuse_address is False
    assert server.server_address[0] == "::1"

    with controller._controller_runtime(server):
        server.disable_nagle_algorithm = True
        server.config = cfg
        server.resolved_paths = paths
        server.goldendict = dict(
            gd,
            server_host="127.0.0.1",
            server_port=18335,
            heading_source="__default__",
            sections=["source", "translation", "lemmas"],
        )
        server.api_key = TOKEN
        server.seq_counter = 0
        server.seq_lock = threading.Lock()
        server.start_time = 0.0
        server.arbiter = controller.SessionArbiter(cfg, paths)
        server.arbiter.goldendict = server.goldendict
        server.arbiter.storage_adapter = adapter
        server.supervisor = controller.ProcessSupervisor(cfg, paths, enabled=False)
        refresh_preferences(cfg, paths)
        server.ui_cfg = desk.resolve_ui_config(cfg)

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            expected_url = f"http://[::1]:{server.server_port}"
            routes = (
                (f"/?project_id={pid}&view=goldendict", False),
                (f"/?session_zid={zid}&view=goldendict", False),
                ("/lookup?text=Das+Haus.&language=de&target-lang=ru&bypass-lang-check=true", False),
                (f"/api/v1/lookup?project_id={pid}", True),
                (f"/api/v1/lookup?session_zid={zid}&language=de", True),
                ("/api/v1/lookup?text=Das+Haus.&language=de&target-lang=ru&bypass-lang-check=true", True),
            )
            for route_path, is_json in routes:
                st, _, raw = _http_call_host("::1", server.server_port, "GET", route_path, headers={"X-API-Token": TOKEN})
                assert st == 200, (route_path, st, raw[:200])
                html_doc = json.loads(raw)["data"]["html"] if is_json else raw
                assert extract_dict_article_config(html_doc)["server_url"] == expected_url, route_path
        finally:
            server.shutdown()
            thread.join(timeout=5)

    fake_handler = controller.ControllerRequestHandler.__new__(controller.ControllerRequestHandler)
    fake_handler.server = SimpleNamespace(
        server_address=("localhost", 19456),
        server_port=19456,
        goldendict={"server_host": "127.0.0.1", "server_port": 18335},
    )
    opts_localhost = fake_handler._lookup_goldendict_options()
    assert opts_localhost["server_host"] == "localhost"
    assert desk._resolve_lookup_server_url(opts_localhost) == "http://localhost:19456"

    fake_handler.server = SimpleNamespace(
        server_address=("0.0.0.0", 19456),
        server_port=19456,
        goldendict={"server_host": "localhost", "server_port": 18335},
    )
    assert fake_handler._bound_server_host() == "localhost"
    fake_handler.server = SimpleNamespace(
        server_address=("0.0.0.0", 19456),
        server_port=19456,
        goldendict={},
    )
    assert fake_handler._bound_server_host() == "127.0.0.1"

    for ipv6_wildcard in ("::", "[::]"):
        fake_handler.server = SimpleNamespace(
            server_address=(ipv6_wildcard, 19456),
            server_port=19456,
            goldendict={"server_host": "127.0.0.1", "server_port": 18335},
        )
        assert fake_handler._bound_server_host() == "::1"
        fake_handler.server = SimpleNamespace(
            server_address=(ipv6_wildcard, 19456),
            server_port=19456,
            goldendict={},
        )
        assert fake_handler._bound_server_host() == "::1"


def test_goldendict_cross_site_document_rejection_and_disable_css_false_override(running_controller, monkeypatch):
    import kardenwort_controller as controller

    _, server, adapter = running_controller
    assert not hasattr(controller, "sort_rows_by_frequency")

    zid = "20261207010002"
    source_text = "Das Haus."
    rows = [["Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", source_text, "Дом.", "0", "0"]]
    adapter.save_session(
        session_zid=zid,
        slug=desk.generate_slug(source_text),
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text=source_text,
        headers=HEADERS,
        data_rows=rows,
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": source_text, "sentence_destination": "Дом."}],
    )

    lookup_path = "/lookup?text=Das+Haus.&language=de&target-lang=ru&bypass-lang-check=true"
    expected_csp = "frame-ancestors gdlookup: gdprg: gdweb: gdau: gdobj: bres: qrc: iframe-http: iframe-https:"
    qt_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) QtWebEngine/6.7.0 Chrome/118.0.0.0 Safari/537.36"
    )

    # 1. Cross-site top-level Sec-Fetch-Dest: document navigations reject 403 even with QtWebEngine UA
    for extra_hdrs in ({}, {"Referer": "gdlookup://localhost/"}):
        hdrs = {
            "User-Agent": qt_ua,
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Site": "cross-site",
            **extra_hdrs,
        }
        st, resp_hdrs, body = _http_call(server, "GET", lookup_path, headers=hdrs)
        assert st == 403, (extra_hdrs, st, body[:200])
        assert resp_hdrs.get("content-security-policy") == "frame-ancestors 'none'"
        assert server.api_key not in body

    # 2. Positive controls: iframe/cross-site (with trusted GoldenDict Referer), document/none, and document/same-origin remain admitted
    for dest, site, extra_hdrs in (
        ("iframe", "cross-site", {"Referer": "gdlookup://localhost/"}),
        ("document", "none", {}),
        ("document", "same-origin", {}),
    ):
        st, resp_hdrs, body = _http_call(
            server,
            "GET",
            lookup_path,
            headers={
                "User-Agent": qt_ua,
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": dest,
                "Sec-Fetch-Site": site,
                **extra_hdrs,
            },
        )
        assert st == 200, (dest, site, st)
        assert resp_hdrs.get("content-security-policy") == expected_csp
        assert extract_dict_article_config(body).get("api_token") == server.api_key

    # 2b. Negative control: cross-site no-referrer iframe with bare QtWebEngine UA rejects 403
    st_nr, hdrs_nr, body_nr = _http_call(
        server,
        "GET",
        lookup_path,
        headers={
            "User-Agent": qt_ua,
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "iframe",
            "Sec-Fetch-Site": "cross-site",
        },
    )
    assert st_nr == 403
    assert hdrs_nr.get("content-security-policy") == "frame-ancestors 'none'"
    assert server.api_key not in body_nr

    # 3. Single sort_rows_by_frequency execution per session Dict lookup request
    sort_calls = []
    orig_sort = desk.sort_rows_by_frequency

    def counting_sort(*args, **kwargs):
        sort_calls.append(1)
        return orig_sort(*args, **kwargs)

    monkeypatch.setattr(desk, "sort_rows_by_frequency", counting_sort)
    for route_path in (f"/?session_zid={zid}&view=goldendict", f"/api/v1/lookup?session_zid={zid}&language=de"):
        sort_calls.clear()
        st, _, _ = _http_call(server, "GET", route_path, headers={"X-API-Token": server.api_key})
        assert st == 200
        assert len(sort_calls) == 1, (route_path, len(sort_calls))

    # 4. ?disable-css=false / 0 overrides [goldendict] disable_css = true without breaking CLI default
    monkeypatch.setitem(server.goldendict, "disable_css", True)
    base_q = "text=Das+Haus.&language=de&target-lang=ru&bypass-lang-check=true"
    for route_prefix, is_json in (("/lookup", False), ("/api/v1/lookup", True)):
        st_def, _, raw_def = _http_call(server, "GET", f"{route_prefix}?{base_q}", headers={"X-API-Token": server.api_key})
        assert st_def == 200
        html_def = json.loads(raw_def)["data"]["html"] if is_json else raw_def
        assert '<style class="kw-dict-article-style">' not in html_def
        assert '<style class="kw-dict-document-style">' not in html_def

        for flag_val in ("false", "0"):
            st_ov, _, raw_ov = _http_call(
                server,
                "GET",
                f"{route_prefix}?{base_q}&disable-css={flag_val}",
                headers={"X-API-Token": server.api_key},
            )
            assert st_ov == 200
            html_ov = json.loads(raw_ov)["data"]["html"] if is_json else raw_ov
            assert '<style class="kw-dict-article-style">' in html_ov
            assert '<style class="kw-dict-document-style">' in html_ov

    assert server.goldendict["disable_css"] is True
    cli_res = desk.core_lookup(
        text=source_text,
        language="de",
        target_lang="ru",
        disable_css=False,
        config=server.config,
        resolved_paths=server.resolved_paths,
        goldendict=dict(server.goldendict),
        bypass_lang_check=True,
    )
    assert '<style class="kw-dict-article-style">' not in cli_res["html"]

    # 5. Unified _parse_query_flag handling for bypass-lang-check and force-language
    seen_bypass = []
    monkeypatch.setattr(
        controller,
        "core_lookup",
        lambda *args, **kwargs: (seen_bypass.append(kwargs.get("bypass_lang_check")), {"html": "<html></html>"})[1],
    )
    for flag_query, expected_flag in (
        ("bypass-lang-check=yes", True),
        ("force-language=on", True),
        ("bypass-lang-check=false", False),
    ):
        seen_bypass.clear()
        st_f, _, _ = _http_call(
            server,
            "GET",
            f"/lookup?text=Das+Haus.&language=de&{flag_query}",
            headers={"X-API-Token": server.api_key},
        )
        assert st_f == 200
        assert seen_bypass == [expected_flag], (flag_query, seen_bypass)


def test_article_js_hygiene_midbatch_retry_export_error_preview_skip_and_polish_cc(page, tmp_path, running_controller):
    import kardenwort_controller as controller

    article_js_path = ROOT / "web" / "dict" / "article.js"
    article_js_src = article_js_path.read_text(encoding="utf-8")
    assert "hadTagError" not in article_js_src
    node_chk = subprocess.run(["node", "--check", str(article_js_path)], capture_output=True, text=True, check=False)
    assert node_chk.returncode == 0, node_chk.stderr

    _, server, adapter = running_controller
    fav_dir = _configure_export_world(server, adapter, tmp_path)

    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    # 1. Full mid-batch failed-checkbox retry recovery clears lastTagError once retried box succeeds
    zid1 = "20261207010003"
    rows1 = [
        ["Zebra", "Zebra", "Zebra", "зебра", "", "", "n.", "f", "1", "Zebra.", "Зебра.", "0", "0"],
        ["Alpha", "Alpha", "Alpha", "альфа", "", "", "n.", "f", "2", "Alpha.", "Альфа.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid1,
        slug="retry-full-recovery",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Zebra.\nAlpha.",
        headers=HEADERS,
        data_rows=rows1,
        sentences=[
            {"session_zid": zid1, "sentence_index": 1, "sentence_source": "Zebra.", "sentence_destination": "Зебра."},
            {"session_zid": zid1, "sentence_index": 2, "sentence_source": "Alpha.", "sentence_destination": "Альфа."},
        ],
    )
    doc1 = _render_dict_html(
        text="Zebra.\nAlpha.",
        server_enabled=True,
        server_port=server.server_port,
        api_token=server.api_key,
        session_zid=zid1,
        fingerprint=desk.compute_content_fingerprint(adapter.restore_session(zid1)["data_rows"]),
        data_rows=rows1,
        config=server.config,
        resolved_paths=server.resolved_paths,
    )
    held1 = []
    page.route("**/api/v1/tag", lambda route: held1.append(route))
    try:
        with _serve_host_html(doc1) as host_url1:
            page.goto(host_url1, wait_until="domcontentloaded")
            page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
            cb_zebra1 = page.locator(".kw-lemmas-table tbody tr", has_text="Zebra").locator(".kw-tag-checkbox")
            cb_alpha1 = page.locator(".kw-lemmas-table tbody tr", has_text="Alpha").locator(".kw-tag-checkbox")
            status1 = page.locator(".kw-interactive-status")

            cb_zebra1.click()
            wait_for_held(page, held1, 1)
            cb_alpha1.click()

            held1.pop(0).fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps({"status": "error", "error_code": "ROW_BUSY", "message": "Busy"}),
            )
            wait_for_held(page, held1, 1)
            expect(cb_zebra1).not_to_be_checked()
            expect(status1).to_contain_text("409 ROW_BUSY")

            # Retry failed Zebra mid-batch while Alpha is still in flight
            cb_zebra1.click()

            resp_a1 = held1[0].fetch()
            assert resp_a1.status == 200
            held1.pop(0).fulfill(response=resp_a1)

            wait_for_held(page, held1, 1)
            expect(status1).to_have_class(re.compile(r"\bis-error\b"))
            assert "Saved" not in status1.inner_text()

            resp_z1 = held1[0].fetch()
            assert resp_z1.status == 200
            held1.pop(0).fulfill(response=resp_z1)

            expect(cb_zebra1).to_be_checked()
            expect(cb_alpha1).to_be_checked()
            expect(status1).to_have_class(re.compile(r"\bis-success\b"))
            expect(status1).to_contain_text("Saved")
            assert {w["lemma"]: w["selected"] for w in adapter.db.get_words_by_session(zid1)} == {"Zebra": 1, "Alpha": 1}
    finally:
        page.unroute("**/api/v1/tag")

    # 2. Partial mid-batch retry preserves error banner when an un-retried failed sibling remains
    zid2 = "20261207010004"
    rows2 = [
        ["Zebra", "Zebra", "Zebra", "зебра", "", "", "n.", "f", "1", "Zebra.", "Зебра.", "0", "0"],
        ["Beta", "Beta", "Beta", "бета", "", "", "n.", "f", "2", "Beta.", "Бета.", "0", "0"],
        ["Alpha", "Alpha", "Alpha", "альфа", "", "", "n.", "f", "3", "Alpha.", "Альфа.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid2,
        slug="retry-partial-preserves-error",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Zebra.\nBeta.\nAlpha.",
        headers=HEADERS,
        data_rows=rows2,
        sentences=[
            {"session_zid": zid2, "sentence_index": 1, "sentence_source": "Zebra.", "sentence_destination": "Зебра."},
            {"session_zid": zid2, "sentence_index": 2, "sentence_source": "Beta.", "sentence_destination": "Бета."},
            {"session_zid": zid2, "sentence_index": 3, "sentence_source": "Alpha.", "sentence_destination": "Альфа."},
        ],
    )
    doc2 = _render_dict_html(
        text="Zebra.\nBeta.\nAlpha.",
        server_enabled=True,
        server_port=server.server_port,
        api_token=server.api_key,
        session_zid=zid2,
        fingerprint=desk.compute_content_fingerprint(adapter.restore_session(zid2)["data_rows"]),
        data_rows=rows2,
        config=server.config,
        resolved_paths=server.resolved_paths,
    )
    held2 = []
    page.route("**/api/v1/tag", lambda route: held2.append(route))
    try:
        with _serve_host_html(doc2) as host_url2:
            page.goto(host_url2, wait_until="domcontentloaded")
            page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
            cb_zebra2 = page.locator(".kw-lemmas-table tbody tr", has_text="Zebra").locator(".kw-tag-checkbox")
            cb_beta2 = page.locator(".kw-lemmas-table tbody tr", has_text="Beta").locator(".kw-tag-checkbox")
            cb_alpha2 = page.locator(".kw-lemmas-table tbody tr", has_text="Alpha").locator(".kw-tag-checkbox")
            status2 = page.locator(".kw-interactive-status")

            cb_zebra2.click()
            wait_for_held(page, held2, 1)
            cb_beta2.click()
            cb_alpha2.click()

            held2.pop(0).fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps({"status": "error", "error_code": "ROW_BUSY", "message": "Busy"}),
            )
            wait_for_held(page, held2, 1)
            held2.pop(0).fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps({"status": "error", "error_code": "ROW_STALE", "message": "Stale"}),
            )
            wait_for_held(page, held2, 1)
            expect(cb_zebra2).not_to_be_checked()
            expect(cb_beta2).not_to_be_checked()
            expect(status2).to_contain_text("409 ROW_STALE")

            # Retry only Zebra while Beta remains un-retried and Alpha is in flight
            cb_zebra2.click()

            resp_a2 = held2[0].fetch()
            assert resp_a2.status == 200
            held2.pop(0).fulfill(response=resp_a2)

            wait_for_held(page, held2, 1)
            resp_z2 = held2[0].fetch()
            assert resp_z2.status == 200
            held2.pop(0).fulfill(response=resp_z2)

            expect(cb_zebra2).to_be_checked()
            expect(cb_alpha2).to_be_checked()
            expect(cb_beta2).not_to_be_checked()
            expect(status2).to_have_class(re.compile(r"\bis-visible\b"))
            expect(status2).to_have_class(re.compile(r"\bis-error\b"))
            expect(status2).to_contain_text("409 ROW_STALE")
            assert "Saved" not in status2.inner_text()
            assert {w["lemma"]: w["selected"] for w in adapter.db.get_words_by_session(zid2)} == {
                "Zebra": 1,
                "Beta": 0,
                "Alpha": 1,
            }
    finally:
        page.unroute("**/api/v1/tag")

    # 3. Post-export queued tag cannot overwrite "Export failed: ..." with "Saved"
    zid3 = "20261207010005"
    rows3 = [
        ["Zebra", "Zebra", "Zebra", "зебра", "", "", "n.", "f", "1", "Zebra.", "Зебра.", "0", "1"],
        ["Alpha", "Alpha", "Alpha", "альфа", "", "", "n.", "f", "2", "Alpha.", "Альфа.", "0", "0"],
    ]
    adapter.save_session(
        session_zid=zid3,
        slug="export-error-sticky",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Zebra.\nAlpha.",
        headers=HEADERS,
        data_rows=rows3,
        sentences=[
            {"session_zid": zid3, "sentence_index": 1, "sentence_source": "Zebra.", "sentence_destination": "Зебра."},
            {"session_zid": zid3, "sentence_index": 2, "sentence_source": "Alpha.", "sentence_destination": "Альфа."},
        ],
    )
    doc3 = _render_dict_html(
        text="Zebra.\nAlpha.",
        server_enabled=True,
        server_port=server.server_port,
        api_token=server.api_key,
        session_zid=zid3,
        fingerprint=desk.compute_content_fingerprint(adapter.restore_session(zid3)["data_rows"]),
        data_rows=rows3,
        config=server.config,
        resolved_paths=server.resolved_paths,
    )
    held_exp3 = []
    held_tag3 = []
    page.route("**/api/v1/export", lambda route: held_exp3.append(route))
    page.route("**/api/v1/tag", lambda route: held_tag3.append(route))
    try:
        with _serve_host_html(doc3) as host_url3:
            page.goto(host_url3, wait_until="domcontentloaded")
            page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
            cb_alpha3 = page.locator(".kw-lemmas-table tbody tr", has_text="Alpha").locator(".kw-tag-checkbox")
            btn3 = page.locator(".kw-export-btn")
            status3 = page.locator(".kw-interactive-status")

            btn3.click()
            wait_for_held(page, held_exp3, 1)
            cb_alpha3.click()

            held_exp3.pop(0).fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"status": "error", "error_code": "EXPORT_ERR", "message": "Anki unavailable"}),
            )
            wait_for_held(page, held_tag3, 1)
            with page.expect_response("**/api/v1/tag") as tag_ok3:
                resp_t3 = held_tag3[0].fetch()
                assert resp_t3.status == 200
                held_tag3.pop(0).fulfill(response=resp_t3)
            assert tag_ok3.value.status == 200
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

            expect(cb_alpha3).to_be_checked()
            expect(btn3).to_be_enabled()
            expect(status3).to_have_class(re.compile(r"\bis-visible\b"))
            expect(status3).to_have_class(re.compile(r"\bis-error\b"))
            expect(status3).to_contain_text("Export failed: Anki unavailable")
            assert "Saved" not in status3.inner_text()
            assert {w["lemma"]: w["selected"] for w in adapter.db.get_words_by_session(zid3)} == {"Zebra": 1, "Alpha": 1}

            btn3.click()
            wait_for_held(page, held_exp3, 1)
            resp_e3 = held_exp3[0].fetch()
            assert resp_e3.status == 200
            held_exp3.pop(0).fulfill(response=resp_e3)
            expect(status3).to_have_class(re.compile(r"\bis-success\b"))
            expect(status3).to_contain_text("Exported 2 cards")
            assert {r["WordSource"] for r in _read_exported_tsv(fav_dir)} == {"Zebra", "Alpha"}
    finally:
        page.unroute("**/api/v1/export")
        page.unroute("**/api/v1/tag")

    # 4. Co-hosted read-only preview roots (via attribute or JSON config) are skipped by initAllArticles()
    live_cfg = json.dumps({"article_id": "art-live", "server_url": f"http://127.0.0.1:{server.server_port}", "session_zid": zid1, "api_token": server.api_key, "language": "de"})
    prev_attr_cfg = json.dumps({"article_id": "art-prev-attr", "server_url": f"http://127.0.0.1:{server.server_port}", "session_zid": zid1, "api_token": "", "language": "de", "read_only_preview": True})
    prev_json_cfg = json.dumps({"article_id": "art-prev-cfg", "server_url": f"http://127.0.0.1:{server.server_port}", "session_zid": zid1, "api_token": "", "language": "de", "read_only_preview": True})
    cohost_html = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'></head><body>"
        f'<div id="art-live" class="kw-lookup-container" data-kw-article-id="art-live"><script type="application/json" class="kw-article-config">{live_cfg}</script></div>'
        f'<div id="art-prev-attr" class="kw-lookup-container" data-kw-read-only-preview="1" data-kw-article-id="art-prev-attr"><script type="application/json" class="kw-article-config">{prev_attr_cfg}</script></div>'
        f'<div id="art-prev-cfg" class="kw-lookup-container" data-kw-article-id="art-prev-cfg"><script type="application/json" class="kw-article-config">{prev_json_cfg}</script></div>'
        f"<script>{article_js_src}</script></body></html>"
    )
    with _serve_host_html(cohost_html) as host_url4:
        page.goto(host_url4, wait_until="domcontentloaded")
        page.wait_for_selector('#art-live[data-kw-article-bound="1"]', state="attached")
        assert page.locator("#art-prev-attr").get_attribute("data-kw-article-bound") is None
        assert page.locator("#art-prev-cfg").get_attribute("data-kw-article-bound") is None

    assert page_errors == []

    # 5. AST CC <= 7 enforcement on all new and modified Python and JS helpers
    desk_tree = ast.parse((ROOT / "kardenwort_desk.py").read_text(encoding="utf-8"))
    desk_polish = {
        "_classification_column_candidates",
        "_column_has_data",
        "_first_populated_column",
        "_resolve_generic_classification_field",
        "_lookup_column_token_map",
    }
    desk_cc = {node.name: complexity(node) for node in functions(desk_tree) if node.name in desk_polish}
    assert set(desk_cc) == desk_polish
    assert max(desk_cc.values()) <= 7, desk_cc

    lifetime_tree = ast.parse((ROOT / "kardenwort_controller_lifetime.py").read_text(encoding="utf-8"))
    lifetime_cc = {node.name: complexity(node) for node in functions(lifetime_tree)}
    assert "_server_address_family" in lifetime_cc
    assert max(lifetime_cc.values()) <= 7, lifetime_cc

    ctrl_tree = ast.parse((ROOT / "kardenwort_controller.py").read_text(encoding="utf-8"))
    ctrl_polish = {
        "_parse_optional_query_flag",
        "_parse_query_flag",
        "_bound_server_host",
        "_bound_server_port",
        "_lookup_goldendict_options",
        "_has_valid_goldendict_fetch_metadata",
    }
    ctrl_cc = {node.name: complexity(node) for node in functions(ctrl_tree) if node.name in ctrl_polish}
    assert set(ctrl_cc) == ctrl_polish
    assert max(ctrl_cc.values()) <= 7, ctrl_cc

    js_cc = _measure_js_function_complexities(article_js_path)
    expected_js = {
        "recordFailedCheckbox",
        "clearRetriedCheckbox",
        "canShowTagStatus",
        "failExport",
        "beginExportAttempt",
        "isReadOnlyPreviewRoot",
        "bindArticleControls",
    }
    assert expected_js.issubset(js_cc), sorted(expected_js - set(js_cc))
    assert max(js_cc.values()) <= 7, js_cc


def test_custom_role_classification_tooltip_normalization_none_cell_coercion_and_safe_ports(tmp_path):
    from tests.test_goldendict_article_transport_regressions import _serve_article_doc

    # (a) Custom anki-mapping.ini role columns (CustomGoethe=goethe, CustomOxford=oxford)
    mapping_path = tmp_path / "custom-anki-mapping.ini"
    mapping_path.write_text(
        "[fields]\nWordSource\nWordDestination\nCustomGoethe\nCustomOxford\n\n"
        "[desk_columns]\nWordSource=lemma\nWordDestination=word_translation\n"
        "CustomGoethe=goethe\nCustomOxford=oxford\n",
        encoding="utf-8",
    )
    mapping = desk.load_anki_mapping(mapping_path)
    headers = ["WordSource", "WordDestination", "CustomGoethe", "CustomOxford"]
    role_fields = desk.get_role_fields(mapping, headers)
    assert role_fields["goethe"] == "CustomGoethe"
    assert role_fields["oxford"] == "CustomOxford"

    sec_de = desk.render_section(
        "lemmas",
        {
            "text": "Haus.",
            "language": "de",
            "headers": headers,
            "data_rows": [["Haus", "дом", "B2", "A1"]],
            "column_tokens": ["lemma", "cefr", "classification"],
            "headings": {},
            "role_fields": role_fields,
            "server_enabled": False,
            "occurrence_targets": {},
        },
    )
    assert sec_de.count('<th class="col-classification">CEFR</th>') == 2
    assert sec_de.count('<td class="col-classification" title="Goethe: B2">B2</td>') == 2
    assert "Customgoethe:" not in sec_de
    assert "Cefr:" not in sec_de
    assert "Classification:" not in sec_de

    txt_de = desk.render_lookup_text(
        "Haus.",
        "de",
        "ru",
        None,
        {"anki_mapping_file": str(mapping_path)},
        "20261207020010",
        {"sections": ["lemmas"], "lemma_columns": ["lemma", "cefr"]},
        [],
        headers,
        [["Haus", "дом", "B2", "A1"]],
        "Дом.",
    )
    assert txt_de == "Haus\tB2"

    sec_en = desk.render_section(
        "lemmas",
        {
            "text": "house",
            "language": "en",
            "headers": headers,
            "data_rows": [["house", "дом", "B2", "A1"]],
            "column_tokens": ["lemma", "cefr"],
            "headings": {},
            "role_fields": role_fields,
            "server_enabled": False,
            "occurrence_targets": {},
        },
    )
    assert '<td class="col-classification" title="Oxford: A1">A1</td>' in sec_en

    txt_en = desk.render_lookup_text(
        "house",
        "en",
        "ru",
        None,
        {"anki_mapping_file": str(mapping_path)},
        "20261207020011",
        {"sections": ["lemmas"], "lemma_columns": ["lemma", "cefr"]},
        [],
        headers,
        [["house", "дом", "B2", "A1"]],
        "Дом.",
    )
    assert txt_en == "house\tA1"

    # Mapped role columns take precedence over canonical headers in language-preferred order
    headers_both = ["WordSource", "WordDestination", "ClassificationGoethe", "CustomGoethe"]
    roles_both = desk.get_role_fields(mapping, headers_both)
    sec_both = desk.render_section(
        "lemmas",
        {
            "text": "Haus.",
            "language": "de",
            "headers": headers_both,
            "data_rows": [["Haus", "дом", "A1", "B2"]],
            "column_tokens": ["lemma", "cefr"],
            "headings": {},
            "role_fields": roles_both,
            "server_enabled": False,
            "occurrence_targets": {},
        },
    )
    assert '<td class="col-classification" title="Goethe: B2">B2</td>' in sec_both

    # Empty-row fallback picks mapped custom role columns in language-preferred order
    empty_row = ["Haus", "дом", "", ""]
    assert desk._lookup_column_token_map(headers, role_fields, language="de", data_rows=[empty_row])["cefr"] == "CustomGoethe"
    assert desk._lookup_column_token_map(headers, role_fields, language="en", data_rows=[empty_row])["cefr"] == "CustomOxford"

    # (b) Snake-case and hyphenated classification role tooltip normalization
    assert desk.format_classification_tooltip("B1", role="classification_goethe") == "Goethe: B1"
    assert desk.format_classification_tooltip("A1", role="classification-oxford") == "Oxford: A1"
    assert desk.format_classification_tooltip("C1", role="classification  cambridge") == "Cambridge: C1"
    assert desk.format_classification_tooltip("B1", role="classification___") == "B1"

    # (c) render_lookup_text() coerces None and non-string cells safely without TypeError
    txt_mixed = desk.render_lookup_text(
        "Haus.",
        "de",
        "ru",
        None,
        None,
        "20261207020012",
        {"sections": ["lemmas"], "lemma_columns": ["lemma", "translation", "cefr"]},
        [],
        ["WordSource", "WordDestination", "ClassificationGoethe"],
        [["Haus", None, 42], [None, "<b>дом</b><br/>2", 100]],
        "Дом.",
    )
    assert txt_mixed == "Haus\t\t42\n\tдом 2\t100"

    txt_leading_none = desk.render_lookup_text(
        "Haus.",
        "de",
        "ru",
        None,
        None,
        "20261207020013",
        {"sections": ["lemmas"], "lemma_columns": ["lemma", "translation", "cefr"]},
        [],
        ["WordSource", "WordDestination", "ClassificationGoethe"],
        [[None, None, 7]],
        "Дом.",
    )
    assert txt_leading_none == "7"

    # (e) Both _serve_host_html and _serve_article_doc bind high-range ports 49152..65535
    for serve_fn, expected_body in (
        (_serve_host_html, "ok-host"),
        (_serve_article_doc, "ok-article"),
    ):
        for _ in range(3):
            with serve_fn(f"<html><body>{expected_body}</body></html>") as url:
                parsed = urllib.parse.urlparse(url)
                assert parsed.hostname == "127.0.0.1"
                assert parsed.port is not None and 49152 <= parsed.port <= 65535
                assert parsed.port != 59999
                with urllib.request.urlopen(url, timeout=5) as resp:
                    assert resp.status == 200
                    assert expected_body in resp.read().decode("utf-8")

    # (f) AST CC <= 7 enforcement across modified/new Python and JS helpers
    desk_tree = ast.parse((ROOT / "kardenwort_desk.py").read_text(encoding="utf-8"))
    desk_targets = {
        "_classification_role_order",
        "_generic_classification_candidates",
        "_classification_tooltip_role",
        "_resolve_generic_classification_field",
        "format_classification_tooltip",
    }
    desk_cc = {node.name: complexity(node) for node in functions(desk_tree) if node.name in desk_targets}
    assert set(desk_cc) == desk_targets
    assert max(desk_cc.values()) <= 7, desk_cc

    js_cc = _measure_js_function_complexities(ROOT / "web" / "dict" / "article.js")
    assert {"beginTagBatchIfIdle", "failTagMutation", "applyTagSuccess", "canShowTagStatus"}.issubset(js_cc)
    assert max(js_cc.values()) <= 7, js_cc


def test_article_js_post_export_failure_banner_recovery_and_inflight_protection(page, running_controller):
    _, server, adapter = running_controller
    page_errors = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    def _save_and_render(zid, text, rows, sentences):
        adapter.save_session(
            session_zid=zid,
            slug=f"banner-{zid}",
            source_language="de",
            target_language="ru",
            text_mode="multi",
            source_raw_text=text,
            headers=HEADERS,
            data_rows=rows,
            sentences=[
                {"session_zid": zid, "sentence_index": idx + 1, "sentence_source": src, "sentence_destination": dst}
                for idx, (src, dst) in enumerate(sentences)
            ],
        )
        return _render_dict_html(
            text=text,
            server_enabled=True,
            server_port=server.server_port,
            api_token=server.api_key,
            session_zid=zid,
            fingerprint=desk.compute_content_fingerprint(adapter.restore_session(zid)["data_rows"]),
            data_rows=rows,
            config=server.config,
            resolved_paths=server.resolved_paths,
        )

    # (d1) Post-export-fail -> tag-fail -> mid-batch tag-retry-success recovers to "Saved"
    zid1 = "20261207020001"
    rows1 = [
        ["Zebra", "Zebra", "Zebra", "зебра", "", "", "n.", "f", "1", "Zebra.", "Зебра.", "0", "1"],
        ["Alpha", "Alpha", "Alpha", "альфа", "", "", "n.", "f", "2", "Alpha.", "Альфа.", "0", "0"],
        ["Beta", "Beta", "Beta", "бета", "", "", "n.", "f", "3", "Beta.", "Бета.", "0", "0"],
    ]
    doc1 = _save_and_render(
        zid1,
        "Zebra.\nAlpha.\nBeta.",
        rows1,
        [("Zebra.", "Зебра."), ("Alpha.", "Альфа."), ("Beta.", "Бета.")],
    )
    held_exp1 = []
    held_tag1 = []
    page.route("**/api/v1/export", lambda route: held_exp1.append(route))
    page.route("**/api/v1/tag", lambda route: held_tag1.append(route))
    try:
        with _serve_host_html(doc1) as host_url1:
            page.goto(host_url1, wait_until="domcontentloaded")
            page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
            cb_alpha1 = page.locator(".kw-lemmas-table tbody tr", has_text="Alpha").locator(".kw-tag-checkbox")
            cb_beta1 = page.locator(".kw-lemmas-table tbody tr", has_text="Beta").locator(".kw-tag-checkbox")
            btn1 = page.locator(".kw-export-btn")
            status1 = page.locator(".kw-interactive-status")

            btn1.click()
            wait_for_held(page, held_exp1, 1)
            cb_alpha1.click()
            cb_beta1.click()

            held_exp1.pop(0).fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"status": "error", "error_code": "EXPORT_ERR", "message": "Anki unavailable"}),
            )
            wait_for_held(page, held_tag1, 1)
            held_tag1.pop(0).fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps({"status": "error", "error_code": "ROW_BUSY", "message": "Busy"}),
            )
            wait_for_held(page, held_tag1, 1)
            expect(cb_alpha1).not_to_be_checked()
            expect(status1).to_have_class(re.compile(r"\bis-error\b"))
            expect(status1).to_contain_text("409 ROW_BUSY")

            # Retry Alpha mid-batch while Beta is still in flight
            cb_alpha1.click()

            resp_b1 = held_tag1[0].fetch()
            assert resp_b1.status == 200
            held_tag1.pop(0).fulfill(response=resp_b1)

            wait_for_held(page, held_tag1, 1)
            resp_a1 = held_tag1[0].fetch()
            assert resp_a1.status == 200
            held_tag1.pop(0).fulfill(response=resp_a1)

            expect(cb_alpha1).to_be_checked()
            expect(cb_beta1).to_be_checked()
            expect(status1).to_have_class(re.compile(r"\bis-success\b"))
            expect(status1).to_contain_text("Saved")
            assert {w["lemma"]: w["selected"] for w in adapter.db.get_words_by_session(zid1)} == {
                "Zebra": 1,
                "Alpha": 1,
                "Beta": 1,
            }
    finally:
        page.unroute("**/api/v1/export")
        page.unroute("**/api/v1/tag")

    # (d2) Post-export-fail -> idle tag toggle recovers cleanly to "Saved"
    zid2 = "20261207020002"
    rows2 = [
        ["Zebra", "Zebra", "Zebra", "зебра", "", "", "n.", "f", "1", "Zebra.", "Зебра.", "0", "1"],
        ["Alpha", "Alpha", "Alpha", "альфа", "", "", "n.", "f", "2", "Alpha.", "Альфа.", "0", "0"],
    ]
    doc2 = _save_and_render(
        zid2,
        "Zebra.\nAlpha.",
        rows2,
        [("Zebra.", "Зебра."), ("Alpha.", "Альфа.")],
    )
    held_exp2 = []
    held_tag2 = []
    page.route("**/api/v1/export", lambda route: held_exp2.append(route))
    page.route("**/api/v1/tag", lambda route: held_tag2.append(route))
    try:
        with _serve_host_html(doc2) as host_url2:
            page.goto(host_url2, wait_until="domcontentloaded")
            page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
            cb_alpha2 = page.locator(".kw-lemmas-table tbody tr", has_text="Alpha").locator(".kw-tag-checkbox")
            btn2 = page.locator(".kw-export-btn")
            status2 = page.locator(".kw-interactive-status")

            btn2.click()
            wait_for_held(page, held_exp2, 1)
            held_exp2.pop(0).fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"status": "error", "error_code": "EXPORT_ERR", "message": "Anki unavailable"}),
            )
            expect(btn2).to_be_enabled()
            expect(status2).to_have_class(re.compile(r"\bis-error\b"))
            expect(status2).to_contain_text("Export failed: Anki unavailable")

            cb_alpha2.click()
            wait_for_held(page, held_tag2, 1)
            expect(status2).to_have_class(re.compile(r"\bis-pending\b"))
            expect(status2).to_contain_text("Saving...")

            resp_a2 = held_tag2[0].fetch()
            assert resp_a2.status == 200
            held_tag2.pop(0).fulfill(response=resp_a2)

            expect(cb_alpha2).to_be_checked()
            expect(status2).to_have_class(re.compile(r"\bis-success\b"))
            expect(status2).to_contain_text("Saved")
            assert {w["lemma"]: w["selected"] for w in adapter.db.get_words_by_session(zid2)} == {
                "Zebra": 1,
                "Alpha": 1,
            }
    finally:
        page.unroute("**/api/v1/export")
        page.unroute("**/api/v1/tag")

    # (d3) Tag queued while export is in flight preserves "Export failed: ..." on export failure
    zid3 = "20261207020003"
    rows3 = [
        ["Zebra", "Zebra", "Zebra", "зебра", "", "", "n.", "f", "1", "Zebra.", "Зебра.", "0", "1"],
        ["Alpha", "Alpha", "Alpha", "альфа", "", "", "n.", "f", "2", "Alpha.", "Альфа.", "0", "0"],
    ]
    doc3 = _save_and_render(
        zid3,
        "Zebra.\nAlpha.",
        rows3,
        [("Zebra.", "Зебра."), ("Alpha.", "Альфа.")],
    )
    held_exp3 = []
    held_tag3 = []
    page.route("**/api/v1/export", lambda route: held_exp3.append(route))
    page.route("**/api/v1/tag", lambda route: held_tag3.append(route))
    try:
        with _serve_host_html(doc3) as host_url3:
            page.goto(host_url3, wait_until="domcontentloaded")
            page.wait_for_selector('.kw-lookup-container[data-kw-article-bound="1"]')
            cb_alpha3 = page.locator(".kw-lemmas-table tbody tr", has_text="Alpha").locator(".kw-tag-checkbox")
            btn3 = page.locator(".kw-export-btn")
            status3 = page.locator(".kw-interactive-status")

            btn3.click()
            wait_for_held(page, held_exp3, 1)
            cb_alpha3.click()

            held_exp3.pop(0).fulfill(
                status=500,
                content_type="application/json",
                body=json.dumps({"status": "error", "error_code": "EXPORT_ERR", "message": "Anki unavailable"}),
            )
            wait_for_held(page, held_tag3, 1)
            with page.expect_response("**/api/v1/tag") as tag_ok3:
                resp_t3 = held_tag3[0].fetch()
                assert resp_t3.status == 200
                held_tag3.pop(0).fulfill(response=resp_t3)
            assert tag_ok3.value.status == 200
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

            expect(cb_alpha3).to_be_checked()
            expect(btn3).to_be_enabled()
            expect(status3).to_have_class(re.compile(r"\bis-visible\b"))
            expect(status3).to_have_class(re.compile(r"\bis-error\b"))
            expect(status3).to_contain_text("Export failed: Anki unavailable")
            assert "Saved" not in status3.inner_text()
            assert {w["lemma"]: w["selected"] for w in adapter.db.get_words_by_session(zid3)} == {
                "Zebra": 1,
                "Alpha": 1,
            }
    finally:
        page.unroute("**/api/v1/export")
        page.unroute("**/api/v1/tag")

    assert page_errors == []


def test_classification_role_order_and_column_candidates_single_source_of_truth():
    for german_lang in ("de", " DE "):
        assert desk._classification_role_order(german_lang) == ("goethe", "oxford", "cambridge")
        assert desk._classification_column_candidates(german_lang) == (
            "ClassificationGoethe",
            "ClassificationOxford",
            "ClassificationCambridge",
        )

    for other_lang in ("en", "", None):
        assert desk._classification_role_order(other_lang) == ("oxford", "goethe", "cambridge")
        assert desk._classification_column_candidates(other_lang) == (
            "ClassificationOxford",
            "ClassificationGoethe",
            "ClassificationCambridge",
        )
