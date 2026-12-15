"""E2E-08 (UC-08): Contextual Anki/Favorites export, explicit resend on unknown outcome, invariant toolbar."""
from __future__ import annotations

import csv

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_08_smoke_contextual_favorites_export_and_invariant_toolbar(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-08 golden path: export selected row writes clean header-first TSV without toolbar shift."""
    zid = e2e_world.seed_two_sentence_session("20261215060801")
    e2e_world.open_desk(e2e_page, zid)

    toolbar = e2e_page.get_by_test_id("kw-action-toolbar")
    box_before = toolbar.bounding_box()
    assert box_before is not None

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0.click()
    expect(row0).to_have_attribute("data-selected", "1")

    with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-export").click()

    expect(e2e_page.get_by_test_id("kw-toast").first).to_be_visible()
    box_after = toolbar.bounding_box()
    assert box_after is not None
    assert abs(box_after["y"] - box_before["y"]) < 0.5
    assert abs(box_after["height"] - box_before["height"]) < 0.5

    tsv_files = list(e2e_world.favorites_dir.glob("*.tsv"))
    assert len(tsv_files) == 1, f"Expected 1 exported TSV, got {tsv_files}"
    raw_lines = tsv_files[0].read_text(encoding="utf-8").splitlines()
    assert raw_lines and not raw_lines[0].startswith("#"), raw_lines[:2]
    records = list(csv.DictReader(raw_lines, delimiter="\t"))
    assert len(records) == 1
    assert records[0]["WordSource"] == "Haus"
    assert records[0]["WordDestination"] == "дом"


def test_e2e_08_unknown_export_outcome_offers_explicit_resend_without_auto_retry(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Uncertain/non-JSON export response shows explicit Resend affordance without silent auto-retry."""
    zid = e2e_world.seed_two_sentence_session("20261215060802")
    e2e_world.open_desk(e2e_page, zid)

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0.click()
    expect(row0).to_have_attribute("data-selected", "1")

    seen_calls: list[str] = []

    def fail_non_json(route) -> None:
        seen_calls.append(route.request.url)
        route.fulfill(status=502, content_type="text/plain", body="Bad Gateway")

    e2e_page.route("**/session/export", fail_non_json)
    e2e_page.get_by_test_id("kw-btn-export").click()

    expect(e2e_page.get_by_test_id("kw-export-status")).to_be_visible()
    resend_btn = e2e_page.get_by_test_id("kw-export-resend")
    expect(resend_btn).to_be_visible()
    assert len(seen_calls) == 1

    # Remove fault and explicitly click Resend -> completes real export cleanly.
    e2e_page.unroute("**/session/export", fail_non_json)
    with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
        resend_btn.click()

    tsv_files = list(e2e_world.favorites_dir.glob("*.tsv"))
    assert len(tsv_files) == 1
