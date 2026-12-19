"""E2E-08 (UC-08): Contextual Anki/Favorites export, explicit resend on unknown outcome, invariant toolbar."""
from __future__ import annotations

import csv
import json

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


def _seed_contraction_session(e2e_world: E2EWorld, zid: str) -> None:
    e2e_world.adapter.save_session(
        session_zid=zid,
        slug=f"contraction-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Im Haus.",
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Im Haus.",
                "sentence_destination": "A pause... then more.",
                "sentence_destination2": "A pause... then more.",
                "text_provenance": "live:google",
            }
        ],
        words=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Im",
                "inflected_form": "Im",
                "lemma": "in",
                "pos": "ADP",
                "word_destination": "[FAILED]",
                "selected": 0,
            },
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Im",
                "inflected_form": "Im",
                "lemma": "der",
                "pos": "DET",
                "word_destination": "art",
                "word_provenance": "live:google",
                "selected": 0,
            },
        ],
    )


def test_e2e_08_update_skipped_recovery_partial_refusal_lemmas_and_committed_readback(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.14 Tasks 4.1-4.2: Update button & F5 require acknowledged commands and committed resolution."""
    zid = e2e_world.seed_two_sentence_session("20261219230801")
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination = '[FAILED]', sentence_destination2 = '[FAILED]', "
            "text_provenance = NULL WHERE session_zid = ? AND sentence_index = 1;",
            (zid,),
        )
    e2e_world.open_desk(e2e_page, zid)

    toolbar = e2e_page.get_by_test_id("kw-action-toolbar")
    box_before = toolbar.bounding_box()
    assert box_before is not None

    # 1. Skipped Re-text with still-missing text MUST NOT announce 'Session updated' (via button AND F5)
    retext_calls: list[dict] = []

    def _skip_retext(route) -> None:
        retext_calls.append(route.request.post_data_json or {})
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"status":"success","data":{"status":"skipped","message":"Provider skipped in fixture"}}',
        )

    e2e_page.route("**/session/retext", _skip_retext)
    try:
        e2e_page.locator("#kw-btn-update").click()
        status_region = e2e_page.get_by_role("status", name="Update status", exact=True)
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("skipped")
        assert e2e_page.locator(".kw-toast-success").count() == 0, (
            "Skipped recovery must never emit a success toast"
        )
        assert len(retext_calls) == 1

        # Geometry stays invariant while retained status banner is visible
        box_after = toolbar.bounding_box()
        assert box_after is not None
        assert abs(box_after["y"] - box_before["y"]) < 0.5
        assert abs(box_after["height"] - box_before["height"]) < 0.5

        # Query-only Refresh view stays available and NEVER repeats Re-text
        status_region.get_by_role("button", name="Refresh view", exact=True).click()
        expect(e2e_page.locator(".kw-toast-info").last).to_contain_text("View refreshed")
        assert len(retext_calls) == 1

        # F5 triggers the same verified Update path and also refuses success on skipped recovery
        e2e_page.keyboard.press("F5")
        expect(status_region).to_contain_text("skipped")
        assert e2e_page.locator(".kw-toast-success").count() == 0
        assert len(retext_calls) == 2
    finally:
        e2e_page.unroute("**/session/retext", _skip_retext)

    # 2. Mixed text+words where text succeeds while words fail -> distinguishes saved work vs failed words
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE words SET word_destination = '[FAILED]', word_provenance = NULL "
            "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0;",
            (zid,),
        )
    reword_calls: list[dict] = []

    def _fail_reword(route) -> None:
        reword_calls.append(route.request.post_data_json or {})
        route.fulfill(
            status=503,
            content_type="application/json",
            body='{"status":"error","message":"Word provider unavailable","trace_id":"mix-trace-1"}',
        )

    e2e_page.route("**/session/reword", _fail_reword)
    try:
        e2e_page.locator("#kw-btn-update").click()
        status_region = e2e_page.get_by_role("status", name="Update status", exact=True)
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("Text saved")
        expect(status_region).to_contain_text("mix-trace-1")
        expect(e2e_page.locator(".kw-toast-success", has_text="Session updated")).to_have_count(0)
        assert len(reword_calls) == 1
        # Real Re-text ran and committed sentence 1 in SQLite despite word failure
        s1 = next(s for s in e2e_world.get_sentences(zid) if s["sentence_index"] == 1)
        assert s1["sentence_destination"] and s1["sentence_destination"] != "[FAILED]"
    finally:
        e2e_page.unroute("**/session/reword", _fail_reword)

    # 2b. Even if another writer fills data while Re-word skips, skipped stays visible (never 'Session updated')
    def _skip_reword_after_other_writer(route) -> None:
        with e2e_world.adapter.db.get_connection() as conn:
            conn.execute(
                "UPDATE words SET word_destination = 'other-writer', word_provenance = 'live:google' "
                "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0;",
                (zid,),
            )
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"status":"success","data":{"status":"skipped","message":"Re-word skipped in fixture"}}',
        )

    e2e_page.route("**/session/reword", _skip_reword_after_other_writer)
    try:
        e2e_page.locator("#kw-btn-update").click()
        status_region = e2e_page.get_by_role("status", name="Update status", exact=True)
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("skipped")
        expect(e2e_page.locator(".kw-toast-success", has_text="Session updated")).to_have_count(0)
    finally:
        e2e_page.unroute("**/session/reword", _skip_reword_after_other_writer)

    # 3. Reset failed word and recover cleanly -> verified 'Session updated'
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE words SET word_destination = '[FAILED]', word_provenance = NULL "
            "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0;",
            (zid,),
        )
    e2e_page.locator("#kw-btn-update").click()
    expect(e2e_page.locator(".kw-toast-success", has_text="Session updated").last).to_be_visible()
    w1 = next(w for w in e2e_world.get_words(zid) if w["sentence_index"] == 1 and w["token_order"] == 0)
    assert w1["word_destination"] and w1["word_destination"] != "[FAILED]"

    # 4. Contraction shared-coordinate lemma identity + punctuation safety (translated ellipsis != missing)
    zid_c = "20261219230802"
    _seed_contraction_session(e2e_world, zid_c)
    e2e_world.open_desk(e2e_page, zid_c)

    # Hold a manual Re-word for lemma 'der' at (1, 0), then invoke Update which needs lemma 'in' at (1, 0).
    # Distinct lemmas at the same (1, 0) coordinate MUST NOT merge into the same pending request!
    held_reword: list = []

    def _capture_reword(route) -> None:
        held_reword.append(route)

    retext_on_ellipsis: list = []
    e2e_page.route("**/session/retext", lambda r: (retext_on_ellipsis.append(r), r.continue_()))
    e2e_page.route("**/session/reword", _capture_reword)
    try:
        # Select the second contraction row ('der') and start Re-word
        row_der = e2e_page.locator('[data-testid="kw-lemma-row"]').nth(1)
        row_der.click()
        e2e_page.evaluate("() => window.flushPendingSaves()")
        e2e_page.evaluate("() => { void window.onRewordClick(); }")
        e2e_page.wait_for_function("() => document.getElementById('kw-btn-reword').disabled === true")
        assert len(held_reword) == 1

        # Update inspects unresolved_work: text is 'A pause... then more.' (complete -> zero Re-text!),
        # lemma 'in' at (1, 0) is failed -> MUST detect conflicting lemma owner instead of joining 'der'
        e2e_page.locator("#kw-btn-update").click()
        status_region = e2e_page.get_by_role("status", name="Update status", exact=True)
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("different occurrence")
        assert retext_on_ellipsis == [], "Translated ellipsis must never trigger Re-text"
        assert len(held_reword) == 1
        held_reword[0].fulfill(response=held_reword[0].fetch())
        e2e_page.wait_for_function("() => document.getElementById('kw-btn-reword').disabled === false")
    finally:
        e2e_page.unroute("**/session/reword", _capture_reword)
        e2e_page.unroute("**/session/retext")

    # 5. Synchronous refusal on Re-text (disabled workspace) cannot resolve Update as success
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination = '[FAILED]', text_provenance = NULL "
            "WHERE session_zid = ? AND sentence_index = 1;",
            (zid_c,),
        )
    e2e_page.evaluate(
        "() => { window.__origOnRetext = window.onRetextClick; "
        "window.onRetextClick = () => Promise.resolve({ phase: 'refused', message: 'Fixture refused Re-text' }); }"
    )
    try:
        e2e_page.locator("#kw-btn-update").click()
        status_region = e2e_page.get_by_role("status", name="Update status", exact=True)
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("Fixture refused Re-text")
    finally:
        e2e_page.evaluate(
            "() => { if (window.__origOnRetext) { window.onRetextClick = window.__origOnRetext; } }"
        )

    # 6. Pending / unknown committed evidence without actionable failure refreshes without inventing mutations
    zid_u = "20261219230803"
    e2e_world.seed_two_sentence_session(zid_u)
    e2e_world.open_desk(e2e_page, zid_u)
    invented_mutations: list[str] = []
    e2e_page.route("**/session/retext", lambda r: (invented_mutations.append("retext"), r.abort("failed")))
    e2e_page.route("**/session/reword", lambda r: (invented_mutations.append("reword"), r.abort("failed")))

    def _unknown_status(route) -> None:
        resp = route.fetch()
        body = resp.json()
        body["data"]["unresolved_work"] = {"text": {"state": "unknown", "sentence_indices": [1]}, "lemmas": []}
        route.fulfill(response=resp, json=body)

    e2e_page.route("**/session/status?*", _unknown_status)
    try:
        e2e_page.locator("#kw-btn-update").click()
        expect(e2e_page.locator(".kw-toast-info").last).to_contain_text("View refreshed")
        assert invented_mutations == []
    finally:
        e2e_page.unroute("**/session/status?*", _unknown_status)
        e2e_page.unroute("**/session/retext")
        e2e_page.unroute("**/session/reword")


def test_e2e_08_update_rejects_wrong_origin_stale_read_unknown_lock_and_failed_save(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Carry forward Update rejection, stale committed readback, unknown lock and failed prerequisite Save."""
    zid = e2e_world.seed_two_sentence_session("20261219230804")
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination = '[FAILED]', sentence_destination2 = '[FAILED]', "
            "text_provenance = NULL WHERE session_zid = ? AND sentence_index = 1;",
            (zid,),
        )
    e2e_world.open_desk(e2e_page, zid)
    status_region = e2e_page.get_by_role("status", name="Update status", exact=True)

    # 1. Failed prerequisite Save blocks status read & recovery while preserving user dirty intent.
    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    editor.fill("unsaved-edit")
    e2e_page.keyboard.press("Enter")
    assert e2e_page.evaluate("() => window.isDirty()") is True

    blocked_calls: list[str] = []

    def _track_committed_status(route) -> None:
        if "committed=1" in route.request.url:
            blocked_calls.append("committed_status")
        route.continue_()

    e2e_page.route("**/session/status?*", _track_committed_status)
    e2e_page.route("**/session/retext", lambda r: (blocked_calls.append("retext"), r.continue_()))
    e2e_page.route("**/session/reword", lambda r: (blocked_calls.append("reword"), r.continue_()))
    e2e_page.route(
        "**/session/save",
        lambda r: r.fulfill(
            status=503,
            content_type="application/json",
            body=json.dumps({"status": "error", "message": "Save prerequisite down"}),
        ),
    )
    try:
        e2e_page.locator("#kw-btn-update").click()
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("Save failed")
        assert blocked_calls == []
        assert e2e_page.evaluate("() => window.isDirty()") is True
    finally:
        e2e_page.unroute("**/session/save")
        e2e_page.unroute("**/session/status?*")
        e2e_page.unroute("**/session/retext")
        e2e_page.unroute("**/session/reword")

    # Reload clean page without saving the failed test edit.
    e2e_world.reload_desk(e2e_page)

    # 2. Wrong-origin /session/status response is rejected without announcing success or applying foreign rows.
    def _wrong_origin_status(route) -> None:
        if "committed=1" not in route.request.url:
            route.continue_()
            return
        resp = route.fetch()
        body = resp.json()
        body["data"]["session_zid"] = "99999999999999"
        body["data"]["text_translation"] = "FOREIGN_TEXT_LEAK"
        route.fulfill(response=resp, json=body)

    e2e_page.route("**/session/status?*", _wrong_origin_status)
    try:
        e2e_page.locator("#kw-btn-update").click()
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("Status origin mismatch")
        expect(e2e_page.locator(".kw-toast-success", has_text="Session updated")).to_have_count(0)
        assert "FOREIGN_TEXT_LEAK" not in (e2e_page.locator("body").text_content() or "")
    finally:
        e2e_page.unroute("**/session/status?*", _wrong_origin_status)

    # 3. Stale post-settlement readback (Re-text reports success, but fresh committed=1 read still has missing text)
    # MUST NOT announce 'Session updated' and MUST retain unresolved diagnostic.
    status_urls: list[str] = []

    def _stale_after_retext(route) -> None:
        if "committed=1" not in route.request.url:
            route.continue_()
            return
        status_urls.append(route.request.url)
        resp = route.fetch()
        body = resp.json()
        body["data"]["unresolved_work"] = {
            "text": {"state": "missing", "sentence_indices": [1], "buckets": {"missing": [1]}},
            "lemmas": [],
        }
        route.fulfill(response=resp, json=body)

    e2e_page.route("**/session/status?*", _stale_after_retext)
    try:
        e2e_page.locator("#kw-btn-update").click()
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("unresolved work remains")
        expect(e2e_page.locator(".kw-toast-success", has_text="Session updated")).to_have_count(0)
        assert len(status_urls) >= 2
        assert all("committed=1" in u for u in status_urls)
    finally:
        e2e_page.unroute("**/session/status?*", _stale_after_retext)

    # 4. Pending-only committed evidence refreshes cleanly without inventing mutations.
    invented: list[str] = []
    e2e_page.route("**/session/retext", lambda r: (invented.append("retext"), r.abort("failed")))
    e2e_page.route("**/session/reword", lambda r: (invented.append("reword"), r.abort("failed")))

    def _pending_status(route) -> None:
        resp = route.fetch()
        body = resp.json()
        body["data"]["unresolved_work"] = {"text": {"state": "pending", "sentence_indices": [1]}, "lemmas": []}
        route.fulfill(response=resp, json=body)

    e2e_page.route("**/session/status?*", _pending_status)
    try:
        e2e_page.locator("#kw-btn-update").click()
        expect(e2e_page.locator(".kw-toast-info").last).to_contain_text("still pending")
        assert invented == []
    finally:
        e2e_page.unroute("**/session/status?*", _pending_status)
        e2e_page.unroute("**/session/retext")
        e2e_page.unroute("**/session/reword")

    # 5. Transport-aborted Re-text settles into locked 'unknown' state: duplicate Update clicks are fenced,
    # while query-only Refresh view stays available and never repeats Re-text.
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination = '[FAILED]', sentence_destination2 = '[FAILED]', "
            "text_provenance = NULL WHERE session_zid = ? AND sentence_index = 1;",
            (zid,),
        )
    e2e_world.reload_desk(e2e_page)
    aborted_retexts: list[int] = []
    e2e_page.route("**/session/retext", lambda r: (aborted_retexts.append(1), r.abort("failed")))
    try:
        e2e_page.locator("#kw-btn-update").click()
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("unknown")
        expect(e2e_page.locator("#kw-btn-update")).to_be_disabled()
        assert len(aborted_retexts) == 1

        # Calling submit again while locked MUST NOT dispatch a duplicate Re-text.
        e2e_page.evaluate("() => { void window.onUpdateClick(); }")
        assert len(aborted_retexts) == 1

        # Query-only Refresh view works while Update is locked and repeats zero mutations.
        refresh_btn = status_region.get_by_role("button", name="Refresh view", exact=True)
        expect(refresh_btn).to_be_enabled()
        refresh_btn.click()
        expect(e2e_page.locator(".kw-toast-info").last).to_contain_text("View refreshed")
        assert len(aborted_retexts) == 1
    finally:
        e2e_page.unroute("**/session/retext")
