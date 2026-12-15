"""E2E-06 (UC-06): Sentence Re-text, cyclic 429 provider failover, and stored-failure Retry recovery."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_06_smoke_sentence_retext_with_429_provider_failover(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-06 golden path: Re-text fails over from HTTP 429 primary to fallback without touching words."""
    e2e_world.config.set("pipeline", "text_provider_chain", "google, deepl, argos")
    e2e_world.config.set("pipeline", "text_reprocess_provider", "google")
    e2e_world.config.set("pipeline", "failover_strategy", "failover")
    e2e_world.twins.translation.set_provider_mode("google", "429")

    zid = e2e_world.seed_two_sentence_session("20261215060601")
    e2e_world.open_desk(e2e_page, zid)

    with e2e_page.expect_response(lambda r: "/session/retext" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-retext").click()

    expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text(
        "deepl: Das Haus ist gross."
    )
    # Curated word translations remain untouched.
    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [w["word_destination"] for w in words] == ["дом", "дерево"]

    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text(
        "deepl: Das Haus ist gross."
    )


def test_e2e_06_stored_rate_limit_failure_retry_recovers_single_row(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Explicit Retry replaces only the stored 429 failure row while preserving healthy siblings."""
    text = "Das Haus ist gross.\nDer Baum ist alt."
    rows = [
        [
            "0", "Haus", "Haus", "Haus", "[Error: 429 Too Many Requests]",
            "", "", "n.", "n", "1", "Das Haus ist gross.", "Дом большой.", "0",
        ],
        [
            "0", "Baum", "Baum", "Baum", "дерево",
            "", "", "n.", "m", "2", "Der Baum ist alt.", "Дерево старое.", "0",
        ],
    ]
    zid = e2e_world.seed_session("20261215060602", text, rows, text_mode="multi")
    e2e_world.open_desk(e2e_page, zid)

    with e2e_page.expect_response(lambda r: "/session/retry" in r.url and r.status == 200):
        e2e_page.evaluate("() => window.retryRow(0, null)")

    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("google: Haus")
    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert words[0]["word_destination"] == "google: Haus"
    assert words[1]["word_destination"] == "дерево"

    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("google: Haus")
