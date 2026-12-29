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


def _f17_f19_helpers():
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import (
        _edit_cell_and_enter,
        _sorted_words,
        _wait_for_held_route,
        _wait_save_idle,
    )
    from tests.e2e.test_e2e_08_export_and_toolbar_outcomes import _seed_beim_session_for_f9

    return _edit_cell_and_enter, _sorted_words, _wait_for_held_route, _wait_save_idle, _seed_beim_session_for_f9


def test_save_admission_f17_ui_reword_card_switch_and_selection_drift_during_save(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F17 UI RED: Switching cards or changing selection during preflight Save stops Re-word without retargeting."""
    edit_cell, sorted_words, wait_held, wait_idle, seed_beim = _f17_f19_helpers()
    e2e_world.config.set("pipeline", "lemma_reprocess_provider", "deepl")

    # Case A: Switch from Haus (Sentence 1) to Baum (Sentence 2) while preflight Save reply is held
    zid = e2e_world.seed_two_sentence_session("20261228151101")
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    for chip in (3, 2):
        e2e_page.get_by_test_id(f"kw-tab-chip-{chip}").click()
        e2e_page.get_by_test_id("kw-lemma-row").first.click()
        e2e_world.flush_pending_saves(e2e_page)

    edit_cell(e2e_page, "kw-cell-translation", "before-reword")
    held: list = []
    reword_reqs: list[dict] = []
    e2e_page.route(
        "**/session/save",
        lambda route: held.append(route) if not held else route.continue_(),
    )
    e2e_page.on(
        "request",
        lambda req: reword_reqs.append(req.post_data_json or {})
        if req.method == "POST" and "/session/reword" in req.url
        else None,
    )
    try:
        e2e_page.get_by_test_id("kw-btn-reword").click()
        wait_held(e2e_page, held, 1)
        save_resp = held[0].fetch()
        assert save_resp.status == 200
        # Switch card from Haus to Baum before releasing Save reply
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Baum")
        held[0].fulfill(response=save_resp)
        wait_idle(e2e_page)
        e2e_page.wait_for_function("() => !document.getElementById('kw-btn-reword').disabled")
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    finally:
        e2e_page.unroute("**/session/save")

    words_a = sorted_words(e2e_world, zid)
    assert words_a[0]["word_destination"] == "before-reword", words_a
    assert words_a[1]["word_destination"] == "дерево", (
        f"F17: Re-word silently retargeted Baum after card switch: {words_a}"
    )
    assert reword_reqs == [], f"F17: Unexpected /session/reword after card switch: {reword_reqs}"
    assert e2e_page.locator(".kw-toast").count() > 0

    # Case B: Change selection on the SAME card (bei -> der) while preflight Save reply is held
    zid_b = "20261228151102"
    seed_beim(e2e_world, zid_b)
    e2e_world.open_desk(e2e_page, zid_b, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    rows_loc = e2e_page.get_by_test_id("kw-lemma-row")
    rows_loc.nth(0).click()
    e2e_world.flush_pending_saves(e2e_page)
    edit_cell(e2e_page, "kw-cell-translation", "edited-bei", row_index=0)

    held_b: list = []
    reword_b: list[dict] = []

    def _hold_first_b(route) -> None:
        if not held_b:
            held_b.append(route)
        else:
            route.continue_()

    e2e_page.route("**/session/save", _hold_first_b)
    e2e_page.on(
        "request",
        lambda req: reword_b.append(req.post_data_json or {})
        if req.method == "POST" and "/session/reword" in req.url
        else None,
    )
    try:
        e2e_page.get_by_test_id("kw-btn-reword").click()
        wait_held(e2e_page, held_b, 1)
        save_resp_b = held_b[0].fetch()
        assert save_resp_b.status == 200
        # Toggle selection away from bei to der before releasing Save reply
        rows_loc.nth(0).click()
        rows_loc.nth(1).click()
        held_b[0].fulfill(response=save_resp_b)
        wait_idle(e2e_page)
        e2e_page.wait_for_function("() => !document.getElementById('kw-btn-reword').disabled")
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    finally:
        e2e_page.unroute("**/session/save")

    words_b = sorted_words(e2e_world, zid_b)
    assert words_b[0]["word_destination"] == "edited-bei", words_b
    assert words_b[1]["word_destination"] == "art", (
        f"F17: Re-word silently targeted newly selected der: {words_b}"
    )
    assert reword_b == [], f"F17: Unexpected /session/reword after selection change: {reword_b}"


def test_save_admission_f17_ui_reword_save_controls_and_update_retext_origin(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F17 controls: same-scope Re-word succeeds once; refused/uncertain Save blocks; Re-text/Update retain origin."""
    edit_cell, sorted_words, wait_held, wait_idle, seed_beim = _f17_f19_helpers()
    e2e_world.config.set("pipeline", "lemma_reprocess_provider", "deepl")

    # 1. Same-scope valid Re-word on shared token (bei alone) runs once
    zid_ok = "20261228151103"
    seed_beim(e2e_world, zid_ok)
    e2e_world.open_desk(e2e_page, zid_ok, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)
    edit_cell(e2e_page, "kw-cell-translation", "before-same-scope", row_index=0)
    reword_hits: list[dict] = []
    e2e_page.on(
        "request",
        lambda req: reword_hits.append(req.post_data_json or {})
        if req.method == "POST" and "/session/reword" in req.url
        else None,
    )
    with e2e_page.expect_response(lambda r: "/session/reword" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-reword").click()
    assert len(reword_hits) == 1
    words_ok = sorted_words(e2e_world, zid_ok)
    assert words_ok[0]["word_destination"] == "deepl: bei"
    assert words_ok[1]["word_destination"] == "art"
    assert words_ok[2]["word_destination"] == "dom"

    # 2. Refused Save (HTTP 400) and Uncertain Save (dropped reply) both block Re-word
    zid_blk = e2e_world.seed_two_sentence_session("20261228151104")
    e2e_world.open_desk(e2e_page, zid_blk, wait_sse=True)
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)

    blocked_rw: list[str] = []
    e2e_page.on("request", lambda req: blocked_rw.append(req.url) if "/session/reword" in req.url else None)

    edit_cell(e2e_page, "kw-cell-translation", "refused-draft")
    e2e_page.route(
        "**/session/save",
        lambda route: route.fulfill(
            status=400,
            content_type="application/json",
            body='{"status":"error","error_code":"INVALID_PAYLOAD","message":"rejected"}',
        ),
    )
    try:
        e2e_page.get_by_test_id("kw-btn-reword").click()
        wait_idle(e2e_page)
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    finally:
        e2e_page.unroute("**/session/save")
    assert blocked_rw == [], blocked_rw
    assert sorted_words(e2e_world, zid_blk)[0]["word_destination"] == "дом"

    # Uncertain Save (server commits, delivery aborted) also blocks Re-word
    edit_cell(e2e_page, "kw-cell-translation", "uncertain-draft")
    held_u: list = []
    e2e_page.route(
        "**/session/save",
        lambda route: held_u.append(route) if not held_u else route.continue_(),
    )
    try:
        e2e_page.get_by_test_id("kw-btn-reword").click()
        wait_held(e2e_page, held_u, 1)
        r_u = held_u[0].fetch()
        assert r_u.status == 200
        held_u[0].abort("failed")
        wait_idle(e2e_page)
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    finally:
        e2e_page.unroute("**/session/save")
    assert blocked_rw == [], blocked_rw

    # 3. Re-text and Update retain captured session origin across flushPendingSaves (and tab switch)
    zid_rt = e2e_world.seed_two_sentence_session("20261228151105")
    e2e_world.config.set("pipeline", "text_provider_chain", "google")
    e2e_world.config.set("pipeline", "text_reprocess_provider", "google")
    e2e_world.open_desk(e2e_page, zid_rt, wait_sse=True)
    edit_cell(e2e_page, "kw-cell-translation", "edit-before-retext")
    held_rt: list = []
    e2e_page.route(
        "**/session/save",
        lambda route: held_rt.append(route) if not held_rt else route.continue_(),
    )
    try:
        e2e_page.get_by_test_id("kw-btn-retext").click()
        wait_held(e2e_page, held_rt, 1)
        resp_rt_save = held_rt[0].fetch()
        assert resp_rt_save.status == 200
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        with e2e_page.expect_response(lambda r: "/session/retext" in r.url and r.status == 200) as rt_reply:
            held_rt[0].fulfill(response=resp_rt_save)
        assert (rt_reply.value.request.post_data_json or {}).get("session_zid") == zid_rt
        expect(e2e_page.get_by_test_id("kw-btn-retext")).to_be_enabled()
    finally:
        e2e_page.unroute("**/session/save")
    assert sorted_words(e2e_world, zid_rt)[0]["word_destination"] == "edit-before-retext"

    # Update retains captured session origin across flushPendingSaves
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    edit_cell(e2e_page, "kw-cell-translation", "edit-before-update")
    held_up: list = []
    e2e_page.route(
        "**/session/save",
        lambda route: held_up.append(route) if not held_up else route.continue_(),
    )
    try:
        e2e_page.locator("#kw-btn-update").click()
        wait_held(e2e_page, held_up, 1)
        resp_up_save = held_up[0].fetch()
        assert resp_up_save.status == 200
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        with e2e_page.expect_response(lambda r: "/session/status" in r.url and r.status == 200):
            held_up[0].fulfill(response=resp_up_save)
        expect(e2e_page.locator("#kw-btn-update")).to_be_enabled()
    finally:
        e2e_page.unroute("**/session/save")
    assert sorted_words(e2e_world, zid_rt)[0]["word_destination"] == "edit-before-update"


def test_save_admission_f19_ui_reword_after_delete_no_reload_and_control(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F19 UI RED: Post-delete Re-word (no reload) translates only selected Baum/der without touching Kind/Haus."""
    _edit_cell, sorted_words, _wait_held, _wait_idle, seed_beim = _f17_f19_helpers()
    e2e_world.config.set("pipeline", "lemma_reprocess_provider", "deepl")

    # Primary Case 1 (shift): Delete Haus, save, select Baum, Re-word without reload -> Kind untouched, Baum translated
    zid_shift = "20261228151201"
    rows_3 = [
        ["0", v, v, v, f"{v}-original", "", "", "n.", "n", str(i), f"{v}.", f"{v} sentence.", "0"]
        for i, v in enumerate(["Haus", "Baum", "Kind"], 1)
    ]
    e2e_world.seed_session(
        zid_shift, "Haus.\nBaum.\nKind.", rows_3, row_provenances={0: "google", 1: "google", 2: "google"}
    )
    e2e_world.open_desk(e2e_page, zid_shift, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_page.get_by_test_id("kw-btn-delete").click()
    assert e2e_page.evaluate("window.onSaveClick(false)") is True

    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Baum")
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)

    e2e_world.twins.translation.requests.clear()
    with e2e_page.expect_response(lambda r: "/session/reword" in r.url) as reply_shift:
        e2e_page.get_by_test_id("kw-btn-reword").click()
    assert reply_shift.value.status == 200, (reply_shift.value.status, reply_shift.value.text())

    words_shift = sorted_words(e2e_world, zid_shift)
    assert [w["lemma"] for w in words_shift] == ["Baum", "Kind"]
    baum_w = next(w for w in words_shift if w["lemma"] == "Baum")
    kind_w = next(w for w in words_shift if w["lemma"] == "Kind")
    assert kind_w["word_destination"] == "Kind-original" and kind_w["selected"] == 0, (
        f"F19: Re-word touched unselected Kind: {words_shift}"
    )
    assert "google" in (kind_w.get("word_provenance") or "").lower(), kind_w
    assert baum_w["word_destination"] == "deepl: Baum", f"F19: Re-word missed Baum: {words_shift}"
    assert "deepl" in (baum_w.get("word_provenance") or "").lower(), baum_w
    assert len(e2e_world.twins.translation.requests) == 1
    assert e2e_world.twins.translation.requests[0].get("text") == "Baum"

    e2e_world.reload_desk(e2e_page)
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("deepl: Baum")
    e2e_page.get_by_test_id("kw-tab-chip-4").click()
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("Kind-original")

    # Primary Case 2 (afterdel): Delete bei from Beim, save, select surviving der, Re-word without reload
    zid_after = "20261228151202"
    seed_beim(e2e_world, zid_after)
    e2e_world.open_desk(e2e_page, zid_after, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)
    e2e_page.get_by_test_id("kw-btn-delete").click()
    assert e2e_page.evaluate("window.onSaveClick(false)") is True

    der_row = e2e_page.get_by_test_id("kw-lemma-row").filter(
        has=e2e_page.get_by_test_id("kw-cell-lemma").filter(has_text="der")
    ).first
    der_row.click()
    e2e_world.flush_pending_saves(e2e_page)

    with e2e_page.expect_response(lambda r: "/session/reword" in r.url) as reply_after:
        e2e_page.get_by_test_id("kw-btn-reword").click()
    assert reply_after.value.status == 200, (reply_after.value.status, reply_after.value.text())
    words_after = sorted_words(e2e_world, zid_after)
    assert next(w for w in words_after if w["lemma"] == "Haus")["word_destination"] == "dom"
    assert next(w for w in words_after if w["lemma"] == "der")["word_destination"] == "deepl: der"


def test_save_admission_f19_ui_reload_control_and_newer_draft_during_reword(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F19 controls: reload-after-delete Re-word succeeds on Baum; newer draft during held Re-word survives Save."""
    edit_cell, sorted_words, wait_held, _wait_idle, seed_beim = _f17_f19_helpers()
    e2e_world.config.set("pipeline", "lemma_reprocess_provider", "deepl")

    # Control 1: Delete Haus, Save, reload, select Baum, Re-word -> only Baum translated
    zid_ctrl = "20261228151203"
    rows_3 = [
        ["0", v, v, v, f"{v}-original", "", "", "n.", "n", str(i), f"{v}.", f"{v} sentence.", "0"]
        for i, v in enumerate(["Haus", "Baum", "Kind"], 1)
    ]
    e2e_world.seed_session(
        zid_ctrl, "Haus.\nBaum.\nKind.", rows_3, row_provenances={0: "google", 1: "google", 2: "google"}
    )
    e2e_world.open_desk(e2e_page, zid_ctrl, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_page.get_by_test_id("kw-btn-delete").click()
    assert e2e_page.evaluate("window.onSaveClick(false)") is True
    e2e_world.reload_desk(e2e_page)
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)
    with e2e_page.expect_response(lambda r: "/session/reword" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-reword").click()
    words_ctrl = sorted_words(e2e_world, zid_ctrl)
    assert next(w for w in words_ctrl if w["lemma"] == "Baum")["word_destination"] == "deepl: Baum"
    assert next(w for w in words_ctrl if w["lemma"] == "Kind")["word_destination"] == "Kind-original"

    # Control 2: Newer manual draft typed during held Re-word reply survives and saves cleanly
    zid_race = "20261228151204"
    seed_beim(e2e_world, zid_race)
    e2e_world.open_desk(e2e_page, zid_race, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)

    held: list = []
    e2e_page.route(
        "**/session/reword",
        lambda route: held.append(route) if not held else route.continue_(),
    )
    try:
        e2e_page.get_by_test_id("kw-btn-reword").click()
        wait_held(e2e_page, held, 1)
        resp_rw = held[0].fetch()
        assert resp_rw.status == 200
        edit_cell(e2e_page, "kw-cell-translation", "typed-during", row_index=0)
        held[0].fulfill(response=resp_rw)
        e2e_page.wait_for_function("() => !document.getElementById('kw-btn-reword').disabled")
    finally:
        e2e_page.unroute("**/session/reword")

    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("typed-during")
    assert e2e_page.evaluate("window.onSaveClick(false)") is True
    assert sorted_words(e2e_world, zid_race)[0]["word_destination"] == "typed-during"
