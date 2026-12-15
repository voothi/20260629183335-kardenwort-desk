"""E2E-02 (UC-02): Progressive skeletons, live SSE streaming, multi-tab sync, and watchdog settlement."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from kardenwort_events import EventDispatcher
from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_02_smoke_progressive_skeletons_stream_to_live_and_settle(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-02 golden path: progressive skeletons paint immediately and settle live via SSE."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261215060201", empty_translations=True)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)

    skeletons = e2e_page.get_by_test_id("kw-skeleton-cell")
    assert skeletons.count() >= 1

    # Persist real translations to SQLite first, then stream live SSE delta + terminal stage.
    e2e_world.adapter.update_sentence_translation(zid, 1, "Дом большой.")
    e2e_world.adapter.update_sentence_translation(zid, 2, "Дерево старое.")
    e2e_world.adapter.update_word(zid, 1, 0, "word_destination", "дом")
    e2e_world.adapter.update_word(zid, 2, 0, "word_destination", "дерево")

    EventDispatcher.get_instance().publish(
        zid,
        {
            "stage": "finished",
            "status": "success",
            "translatedText": "Дом большой.\nДерево старое.",
            "sentences": [
                {"sentence_index": 1, "sentence_destination": "Дом большой."},
                {"sentence_index": 2, "sentence_destination": "Дерево старое."},
            ],
            "rows": {
                "0": {"lemma": "Haus", "trans": "дом", "sentence_idx": 1, "token_order": 0},
                "1": {"lemma": "Baum", "trans": "дерево", "sentence_idx": 2, "token_order": 0},
            },
        },
    )

    expect(e2e_page.get_by_test_id("kw-skeleton-cell")).to_have_count(0)
    expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text("Дом большой.")
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("дом")

    # Cold reload preserves settled live state with zero lingering skeletons.
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-skeleton-cell")).to_have_count(0)
    expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text("Дом большой.")
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("дом")


def test_e2e_02_multitab_sse_sync_and_non_destructive_orphan_cleanup(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Two tabs on the same session converge via SSE and orphan cleanup preserves completed rows."""
    e2e_world.config.set("rendering", "display_mode", "progressive")
    e2e_world.config.set("pipeline", "progressive_text_translation", "true")
    e2e_world.config.set("triggers", "run_text_translation", "auto")
    e2e_world.config.set("triggers", "run_lemma_base_translation", "auto")

    zid = e2e_world.seed_two_sentence_session("20261215060202", empty_translations=True)
    # Row 0 already has a completed translation; sentence 1 translation is still pending.
    e2e_world.adapter.update_word(zid, 1, 0, "word_destination", "дом")

    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    tab2 = e2e_page.context.new_page()
    tab2.set_default_timeout(8000)
    tab2_errors: list[str] = []
    tab2.on("pageerror", lambda err: tab2_errors.append(str(err)))
    try:
        e2e_world.open_desk(tab2, zid, wait_sse=True)
        expect(e2e_page.get_by_test_id("kw-skeleton-cell").first).to_be_visible()
        expect(tab2.get_by_test_id("kw-skeleton-cell").first).to_be_visible()

        e2e_world.adapter.update_sentence_translation(zid, 1, "Дом большой.")
        EventDispatcher.get_instance().publish(
            zid,
            {
                "stage": "finished",
                "status": "success",
                "translatedText": "Дом большой.",
                "sentences": [{"sentence_index": 1, "sentence_destination": "Дом большой."}],
                "rows": {},
            },
        )

        for tab in (e2e_page, tab2):
            expect(tab.get_by_test_id("kw-skeleton-cell")).to_have_count(0)
            expect(tab.get_by_test_id("kw-translation-container")).to_contain_text("Дом большой.")
            expect(tab.get_by_test_id("kw-cell-translation").first).to_have_text("дом")
    finally:
        tab2.close()
        assert tab2_errors == [], f"Unexpected tab2 pageerror(s): {tab2_errors}"
