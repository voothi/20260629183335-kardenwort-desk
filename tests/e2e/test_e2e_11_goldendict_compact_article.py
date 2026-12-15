"""E2E-11 (UC-11): GoldenDict compact article rendering, token tagging persistence, export, auth, and escaping."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_11_smoke_compact_article_render_tag_and_export(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-11 golden path: compact article renders without Desk chrome, persists tag to SQLite, exports TSV."""
    zid = e2e_world.seed_two_sentence_session("20261215061101")
    e2e_page.goto(e2e_world.dict_url(zid, theme="compact"), wait_until="domcontentloaded")

    article = e2e_page.get_by_test_id("kw-dict-article")
    expect(article).to_be_visible()
    expect(article).to_have_attribute("role", "article")
    expect(article).to_have_attribute("data-kw-article-bound", "1")
    expect(e2e_page.get_by_test_id("kw-dict-source")).to_contain_text("Das Haus ist gross.")
    expect(e2e_page.get_by_test_id("kw-dict-translation")).to_contain_text("Дом большой.")
    expect(e2e_page.get_by_test_id("kw-dict-lemma-table")).to_be_visible()
    expect(e2e_page.get_by_test_id("kw-dict-row")).to_have_count(2)
    expect(e2e_page.get_by_test_id("kw-action-toolbar")).to_have_count(0)

    first_cb = e2e_page.get_by_test_id("kw-dict-tag-checkbox").first
    with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
        first_cb.click()
    expect(first_cb).to_be_checked()
    expect(e2e_page.get_by_test_id("kw-dict-status")).to_contain_text("Saved")

    selected_words = [w for w in e2e_world.get_words(zid) if w["selected"] == 1]
    assert len(selected_words) == 1

    with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-dict-export-btn").click()
    expect(e2e_page.get_by_test_id("kw-dict-status")).to_contain_text("Exported 1 card")
    assert len(list(e2e_world.favorites_dir.glob("*.tsv"))) == 1


def test_e2e_11_api_lookup_auth_and_xss_escaping_boundaries(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """/api/v1/lookup fails closed without valid X-API-Token and compact article escapes HTML payloads."""
    status, _ = e2e_world.api_request(
        "GET",
        "/api/v1/lookup?text=Das+Haus.&language=de",
        token="",
    )
    assert status in (401, 403), status

    xss_text = "<img src=x onerror=window.__xss=1> Haus."
    rows = [
        ["0", "Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", xss_text, "Дом.", "0"],
    ]
    xss_zid = e2e_world.seed_session("20261215061102", xss_text, rows, text_mode="single")
    e2e_page.goto(e2e_world.dict_url(xss_zid, theme="dark"), wait_until="domcontentloaded")

    expect(e2e_page.get_by_test_id("kw-dict-source")).to_contain_text("<img src=x onerror=window.__xss=1>")
    assert e2e_page.evaluate("() => window.__xss") is None
