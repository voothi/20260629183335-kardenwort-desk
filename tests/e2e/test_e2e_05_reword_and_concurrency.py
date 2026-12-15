"""E2E-05 (UC-05): Targeted fast & AI Re-word, provenance, concurrent edit protection, and invalid batch rejection."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_05_smoke_targeted_fast_reword_and_provenance(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-05 golden path: fast Re-word updates only targeted row with provenance and survives reload."""
    e2e_world.config.set("pipeline", "lemma_reprocess_provider", "deepl")
    zid = e2e_world.seed_two_sentence_session("20261215060501")
    e2e_world.open_desk(e2e_page, zid)

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0.click()
    expect(row0).to_have_attribute("data-selected", "1")

    with e2e_page.expect_response(lambda r: "/session/reword" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-reword").click()

    cell = e2e_page.get_by_test_id("kw-cell-translation").first
    expect(cell).to_have_text("deepl: Haus")
    prov = cell.get_attribute("data-provenance") or ""
    assert "deepl" in prov.lower(), f"Expected deepl provenance, got {prov!r}"

    # Unselected Sentence 2 row remains strictly untouched in SQLite.
    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert words[0]["word_destination"] == "deepl: Haus"
    assert words[1]["word_destination"] == "дерево"

    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("deepl: Haus")


def test_e2e_05_ai_reword_concurrent_edit_preserved_and_invalid_batch_rejected(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """AI Re-word preserves unrelated concurrent manual edit; invalid batch fails fast with zero DB writes."""
    e2e_world.config.set("pipeline", "lemma_reprocess_provider", "intellifiller")
    text = "Haus und Baum."
    rows = [
        ["0", "Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", text, "Дом и дерево.", "0"],
        ["2", "Baum", "Baum", "Baum", "дерево", "", "", "n.", "m", "1", text, "Дом и дерево.", "0"],
    ]
    zid = e2e_world.seed_session("20261215060502", text, rows, text_mode="single")
    e2e_world.open_desk(e2e_page, zid)

    # Gate IntelliFiller twin so row 0 Re-word stays in-flight while user manually edits row 1.
    e2e_world.twins.intellifiller.gate_event.clear()
    e2e_world.twins.intellifiller.on_request_event.clear()

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row1 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="1"]')
    row0.click()
    expect(row0).to_have_attribute("data-selected", "1")

    with e2e_page.expect_response(lambda r: "/session/reword" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-reword").click()
        assert e2e_world.twins.intellifiller.on_request_event.wait(5.0)

        row1_trans = row1.get_by_test_id("kw-cell-translation")
        row1_trans.dblclick()
        editor = e2e_page.get_by_test_id("kw-cell-editor")
        expect(editor).to_be_visible()
        editor.fill("ручное дерево")
        e2e_page.keyboard.press("Enter")

        e2e_world.twins.intellifiller.gate_event.set()

    expect(row0.get_by_test_id("kw-cell-translation")).to_have_text("trans_Haus")
    expect(row0.get_by_test_id("kw-cell-ipa")).to_have_text("/ipa_Haus/")
    expect(row1.get_by_test_id("kw-cell-translation")).to_have_text("ручное дерево")

    # Invalid coordinate batch must fail fast with 400 and zero SQLite mutations.
    snapshot_before = e2e_world.get_words(zid)
    status, payload = e2e_world.api_request(
        "POST",
        "/session/reword",
        {
            "session_zid": zid,
            "language": "de",
            "row_ids": [0],
            "target_coordinates": [{"sentence_idx": 0, "token_order": -1}],
        },
    )
    assert status == 400, (status, payload)
    assert e2e_world.get_words(zid) == snapshot_before
