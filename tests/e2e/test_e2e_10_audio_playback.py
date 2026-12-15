"""E2E-10 (UC-10): Audio synthesis payloads (LMB lemma, RMB inflected) and visible 503 error surface."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_10_smoke_lmb_audio_synthesizes_lemma_payload(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-10 golden path: LMB click on source token synthesizes lemma WAV via real HTTP + TTS adapter."""
    e2e_world.config.set("audio", "lmb_play", "true")
    e2e_world.config.set("audio", "lmb_source", "lemma")

    text = "Die Häuser stehen."
    rows = [
        ["1", "Häuser", "Häuser", "Haus", "дом", "/haʊs/", "Noun|Pl", "n.", "n", "1", text, "Дома стоят.", "0"],
    ]
    zid = e2e_world.seed_session("20261215061001", text, rows, text_mode="single")
    e2e_world.open_desk(e2e_page, zid)

    tok = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="häuser"]').first
    with e2e_page.expect_response(lambda r: "/api/v1/audio/synthesize" in r.url) as resp_info:
        tok.click()

    resp = resp_info.value
    assert resp.status == 200
    assert (resp.headers.get("content-type") or "").startswith("audio/wav")
    sent = resp.request.post_data_json
    assert sent["text"] == "Haus"
    assert sent["language"] == "de"

    calls = e2e_world.tts.read_calls()
    assert any(c["text"] == "Haus" and c["lang"] == "de" for c in calls), calls


def test_e2e_10_rmb_inflected_payload_and_503_surfaces_error_without_fallback(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """RMB table click plays inflected form; engine failure returns 503 and surfaces visible error toast."""
    e2e_world.config.set("audio", "lmb_play", "true")
    e2e_world.config.set("audio", "lmb_source", "lemma")
    e2e_world.config.set("audio", "rmb_play", "true")
    e2e_world.config.set("audio", "rmb_source", "inflection")

    text = "Häuser failure."
    rows = [
        ["0", "Häuser", "Häuser", "Haus", "дом", "", "", "n.", "n", "1", text, "Дома ошибка.", "0"],
        ["1", "failure", "failure", "failure", "ошибка", "", "", "n.", "f", "1", text, "Дома ошибка.", "0"],
    ]
    zid = e2e_world.seed_session("20261215061002", text, rows, text_mode="single")
    e2e_world.open_desk(e2e_page, zid)

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    with e2e_page.expect_response(lambda r: "/api/v1/audio/synthesize" in r.url) as rmb_resp:
        row0.click(button="right")
    assert rmb_resp.value.status == 200
    assert rmb_resp.value.request.post_data_json["text"] == "Häuser"

    row1 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="1"]')
    with e2e_page.expect_response(lambda r: "/api/v1/audio/synthesize" in r.url) as err_resp:
        row1.click(button="left")
    assert err_resp.value.status in (500, 503)

    err_toast = e2e_page.locator('[data-testid="kw-toast"][data-toast-type="error"]').first
    expect(err_toast).to_be_visible()
    expect(err_toast).to_contain_text("Audio failed")

    # Verify explicit HTTP 503 audio unavailability also surfaces visible error without fallback.
    def fail_503(route) -> None:
        route.fulfill(
            status=503,
            content_type="application/json",
            body='{"status":"error","message":"Audio engine unavailable (503)"}',
        )

    e2e_page.route("**/api/v1/audio/synthesize", fail_503)
    try:
        with e2e_page.expect_response(lambda r: "/api/v1/audio/synthesize" in r.url and r.status == 503):
            row0.click(button="left")
        expect(
            e2e_page.locator('[data-testid="kw-toast"][data-toast-type="error"]').last
        ).to_contain_text("Audio engine unavailable (503)")
    finally:
        e2e_page.unroute("**/api/v1/audio/synthesize", fail_503)
