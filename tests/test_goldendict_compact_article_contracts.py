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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ast
import csv
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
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

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}{path}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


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

    # 2. QtWebEngine/GoldenDict User-Agent without Referer is admitted identically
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
    assert st_ua == 200
    assert hdrs_ua.get("content-security-policy") == expected_csp
    assert extract_dict_article_config(body_ua).get("api_token") == server.api_key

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
