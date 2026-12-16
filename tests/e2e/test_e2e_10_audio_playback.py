"""E2E-10 (UC-10): Audio synthesis payloads (LMB lemma, RMB inflected) and visible 503 error surface."""
from __future__ import annotations

import re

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


def test_e2e_10_ellipsis_translations_flip_and_speak_and_unified_rmb_config_parity(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.5 Phase 3: Legitimate Wait.../usw... flip & speak without provenance; unified RMB config parity."""
    e2e_world.config.set("audio", "rmb_play", "true")
    e2e_world.config.set("audio", "rmb_source", "word_translation")

    text = "Warte usw."
    rows = [
        ["0", "Warte", "Warte", "warten", "Wait...", "", "", "v.", "", "1", text, "Wait etc.", "0"],
        ["1", "usw", "usw", "usw", "usw...", "", "", "adv.", "", "1", text, "Wait etc.", "0"],
    ]
    zid = e2e_world.seed_session("20261216061003", text, rows, text_mode="single")
    e2e_world.open_desk(e2e_page, zid)

    # Strip data-provenance to prove legitimate ellipsis translations work without provenance
    e2e_page.evaluate(
        """() => {
            const sel = '#lemma-table td.col-translation, #lemma-table td.col-translation .scrollable-cell';
            document.querySelectorAll(sel).forEach(el => el.removeAttribute('data-provenance'));
        }"""
    )

    # 1. RMB click on source token 'Warte' flips to 'Wait...' and speaks 'Wait...'
    tok_warte = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="warte"]').first
    tok_warte.click(button="right")
    expect(tok_warte).to_have_class(re.compile(r"\bflipped\b"))
    expect(tok_warte).to_have_text("Wait...")

    # 2. RMB click on table row for 'usw' synthesizes 'usw...'
    row1 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="1"]')
    with e2e_page.expect_response(lambda r: "/api/v1/audio/synthesize" in r.url) as rmb_resp:
        row1.click(button="right")
    assert rmb_resp.value.status == 200
    assert rmb_resp.value.request.post_data_json["text"] == "usw..."

    # 3. Skeleton loader and un-provenanced legacy 'Translating...' remain unfinished; unified RMB config parser
    checks = e2e_page.evaluate(
        """() => {
            const plainWait = document.createElement('td');
            plainWait.textContent = 'Wait...';
            const legacyTranslating = document.createElement('td');
            legacyTranslating.textContent = 'Translating...';
            const skelTd = document.createElement('td');
            skelTd.innerHTML = '<span class="skeleton-loader">Argos...</span>';

            const disabledStates = ['false', '0', 'no', 'off', false, 0].map(val => {
                const fakeWin = {
                    __CONFIG__: { audio_rmb_play: val },
                    AppState: { bootstrap: { ui_config: { audio_rmb_play: true } } },
                };
                return window.resolveAudioRmbConfig(fakeWin).enabled;
            });
            const enabledStates = ['true', '1', 'yes', 'on', true, 1].map(val => {
                const fakeWin = { __CONFIG__: { audio_rmb_play: val } };
                return window.resolveAudioRmbConfig(fakeWin).enabled;
            });
            return {
                waitUnfinished: window.isUnfinishedTranslationText(plainWait, 'Wait...'),
                translatingUnfinished: window.isUnfinishedTranslationText(legacyTranslating, 'Translating...'),
                skelUnfinished: window.isUnfinishedTranslationText(skelTd, 'Argos...'),
                disabledStates,
                enabledStates,
            };
        }"""
    )
    assert checks["waitUnfinished"] is False, checks
    assert checks["translatingUnfinished"] is True, checks
    assert checks["skelUnfinished"] is True, checks
    assert checks["disabledStates"] == [False, False, False, False, False, False], checks
    assert checks["enabledStates"] == [True, True, True, True, True, True], checks
