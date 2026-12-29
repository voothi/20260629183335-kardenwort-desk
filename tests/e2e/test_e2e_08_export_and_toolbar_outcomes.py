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
        cov = body["data"].get("work_coverage")
        if isinstance(cov, dict) and isinstance(cov.get("sentences"), list):
            for entry in cov["sentences"]:
                if isinstance(entry, dict) and entry.get("sentence_index") == 1:
                    entry["state"] = "unknown"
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
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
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
        cov = body["data"].get("work_coverage")
        if isinstance(cov, dict) and isinstance(cov.get("sentences"), list):
            for entry in cov["sentences"]:
                if isinstance(entry, dict) and entry.get("sentence_index") == 1:
                    entry["state"] = "missing"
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
        cov = body["data"].get("work_coverage")
        if isinstance(cov, dict) and isinstance(cov.get("sentences"), list):
            for entry in cov["sentences"]:
                if isinstance(entry, dict) and entry.get("sentence_index") == 1:
                    entry["state"] = "pending"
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


def _expire_toasts(page) -> None:
    page.evaluate("() => document.querySelectorAll('.kw-toast').forEach(el => el.remove())")


def _trigger_update(page, mode: str) -> None:
    if mode == "button":
        page.locator("#kw-btn-update").click()
    else:
        page.keyboard.press("F5")


@pytest.mark.parametrize("trigger_mode", ["button", "f5"])
def test_e2e_08_f6_update_and_f5_reject_incomplete_malformed_vanished_and_stale_evidence(
    e2e_world: E2EWorld,
    e2e_page,
    trigger_mode: str,
) -> None:
    """Task 5.1/5.2/5.3: Update button and F5 separately reject F6 false-success shapes."""
    zid = f"202612201908{'11' if trigger_mode == 'button' else '12'}"
    e2e_world.seed_two_sentence_session(zid)
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination = '[FAILED]', sentence_destination2 = '[FAILED]', "
            "text_provenance = NULL WHERE session_zid = ? AND sentence_index = 1;",
            (zid,),
        )
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    status_region = e2e_page.get_by_role("status", name="Update status", exact=True)
    toolbar = e2e_page.get_by_test_id("kw-action-toolbar")
    box_before = toolbar.bounding_box()
    assert box_before is not None

    # 1. Absent unresolved_work on initial read -> refreshes with unknown status, dispatches zero mutations.
    mutated: list[str] = []
    e2e_page.route("**/session/retext", lambda r: (mutated.append("retext"), r.abort("failed")))
    e2e_page.route("**/session/reword", lambda r: (mutated.append("reword"), r.abort("failed")))

    def _absent_work(route) -> None:
        resp = route.fetch()
        body = resp.json()
        body["data"].pop("unresolved_work", None)
        route.fulfill(response=resp, json=body)

    e2e_page.route("**/session/status?*", _absent_work)
    try:
        _trigger_update(e2e_page, trigger_mode)
        expect(status_region).to_be_visible()
        _expire_toasts(e2e_page)
        expect(status_region).to_have_attribute("data-update-phase", "refreshed")
        expect(status_region).to_contain_text("unknown")
        assert mutated == []
    finally:
        e2e_page.unroute("**/session/status?*", _absent_work)
        e2e_page.unroute("**/session/retext")
        e2e_page.unroute("**/session/reword")

    # 2. Malformed initial buckets -> fails visibly with zero mutations.
    e2e_world.reload_desk(e2e_page)
    e2e_page.route("**/session/retext", lambda r: (mutated.append("retext"), r.abort("failed")))

    def _bad_buckets(route) -> None:
        resp = route.fetch()
        body = resp.json()
        body["data"]["unresolved_work"] = {
            "text": {"state": "failed", "sentence_indices": [1], "buckets": {"bogus": [1]}},
            "lemmas": [],
        }
        route.fulfill(response=resp, json=body)

    e2e_page.route("**/session/status?*", _bad_buckets)
    try:
        _trigger_update(e2e_page, trigger_mode)
        expect(status_region).to_be_visible()
        _expire_toasts(e2e_page)
        expect(status_region).to_have_attribute("data-update-phase", "failed")
        assert mutated == []
    finally:
        e2e_page.unroute("**/session/status?*", _bad_buckets)
        e2e_page.unroute("**/session/retext")

    # 3. Post-recovery F6 matrix (empty text, failed without indices, unknown+empty lemmas,
    # vanished target, stale revision) must NEVER announce 'Session updated'.
    f6_cases = [
        ("empty_text", lambda d: d.update(unresolved_work={"text": {}, "lemmas": []})),
        (
            "failed_no_idx",
            lambda d: d.update(unresolved_work={"text": {"state": "failed", "sentence_indices": []}, "lemmas": []}),
        ),
        (
            "unknown_empty_lemmas",
            lambda d: d.update(unresolved_work={"text": {"state": "unknown", "sentence_indices": []}, "lemmas": []}),
        ),
        (
            "vanished_target",
            lambda d: d.update(
                unresolved_work={"text": {"state": "complete", "sentence_indices": []}, "lemmas": []},
                work_coverage={
                    "version": 1,
                    "available": True,
                    "session_zid": zid,
                    "revision": d.get("work_coverage", {}).get("revision", 0),
                    "truncated": False,
                    "sentences": [{"sentence_index": 2, "state": "complete"}],
                    "lemmas": [],
                },
            ),
        ),
        (
            "stale_session",
            lambda d: d.update(
                unresolved_work={"text": {"state": "complete", "sentence_indices": []}, "lemmas": []},
                work_coverage={
                    "version": 1,
                    "available": True,
                    "session_zid": "99999999999999",
                    "revision": d.get("work_coverage", {}).get("revision", 0),
                    "truncated": False,
                    "sentences": [{"sentence_index": 1, "state": "complete"}],
                    "lemmas": [],
                },
            ),
        ),
    ]
    for case_name, mutate_fn in f6_cases:
        with e2e_world.adapter.db.get_connection() as conn:
            conn.execute(
                "UPDATE sentences SET sentence_destination = '[FAILED]', sentence_destination2 = '[FAILED]', "
                "text_provenance = NULL WHERE session_zid = ? AND sentence_index = 1;",
                (zid,),
            )
        e2e_world.reload_desk(e2e_page)
        seen_status = [0]

        def _make_tamper(mut_fn, seen_counter):
            def _tamper(route) -> None:
                if "committed=1" not in route.request.url:
                    route.continue_()
                    return
                seen_counter[0] += 1
                resp = route.fetch()
                body = resp.json()
                if seen_counter[0] >= 2:
                    mut_fn(body["data"])
                route.fulfill(response=resp, json=body)
            return _tamper

        _tamper_after_recovery = _make_tamper(mutate_fn, seen_status)

        e2e_page.route("**/session/status?*", _tamper_after_recovery)
        try:
            _trigger_update(e2e_page, trigger_mode)
            expect(status_region).to_be_visible()
            expect(status_region).to_have_attribute("data-update-phase", "unknown")
            _expire_toasts(e2e_page)
            expect(status_region).to_contain_text("unknown")
            assert "Session updated" not in (status_region.text_content() or ""), case_name
            expect(e2e_page.locator("#kw-btn-update")).to_be_disabled()
            expect(status_region.get_by_role("button", name="Refresh view", exact=True)).to_be_enabled()
        finally:
            e2e_page.unroute("**/session/status?*", _tamper_after_recovery)

    box_after = toolbar.bounding_box()
    assert box_after is not None
    assert abs(box_after["y"] - box_before["y"]) < 0.5
    assert abs(box_after["height"] - box_before["height"]) < 0.5


def test_e2e_08_f6_post_toast_outcomes_failed_projection_contraction_and_late_remount(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Task 5.3: Distinct post-toast outcomes, ignored/thrown projections, contraction siblings, and remount."""
    zid = "20261220190821"
    _seed_contraction_session(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    status_region = e2e_page.get_by_role("status", name="Update status", exact=True)

    # 1. Contraction sibling 'der' alone in coverage MUST NOT certify failed 'in' at (1, 0).
    reword_calls: list[dict] = []
    status_calls = [0]

    def _sibling_only_after(route) -> None:
        if "committed=1" not in route.request.url:
            route.continue_()
            return
        status_calls[0] += 1
        resp = route.fetch()
        body = resp.json()
        if status_calls[0] >= 2:
            body["data"]["unresolved_work"] = {"text": {"state": "complete", "sentence_indices": []}, "lemmas": []}
            body["data"]["work_coverage"] = {
                "version": 1,
                "available": True,
                "session_zid": zid,
                "revision": body["data"].get("work_coverage", {}).get("revision", 0),
                "truncated": False,
                "sentences": [{"sentence_index": 1, "state": "complete"}],
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"}],
            }
        route.fulfill(response=resp, json=body)

    e2e_page.route("**/session/reword", lambda r: (reword_calls.append(r.request.post_data_json or {}), r.continue_()))
    e2e_page.route("**/session/status?*", _sibling_only_after)
    try:
        e2e_page.locator("#kw-btn-update").click()
        expect(status_region).to_have_attribute("data-update-phase", "unknown")
        _expire_toasts(e2e_page)
        expect(status_region).to_contain_text("unknown")
        assert len(reword_calls) == 1
        # Duplicate Update click and F5 while uncertain issue zero extra mutations.
        e2e_page.evaluate("() => { void window.onUpdateClick(); }")
        e2e_page.keyboard.press("F5")
        assert len(reword_calls) == 1
    finally:
        e2e_page.unroute("**/session/status?*", _sibling_only_after)
        e2e_page.unroute("**/session/reword")

    # 2. Real ignored projection (receiveUpdate returns false on post-recovery read) -> saved_view_failed,
    # then query-only Refresh view applies committed state with zero extra mutations.
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination = '[FAILED]', text_provenance = NULL "
            "WHERE session_zid = ? AND sentence_index = 1;",
            (zid,),
        )
    e2e_world.reload_desk(e2e_page)
    retext_calls: list[int] = []
    e2e_page.route("**/session/retext", lambda r: (retext_calls.append(1), r.continue_()))
    e2e_page.evaluate(
        """() => {
            window.__origReceive = window.receiveUpdate;
            window.__ignoreCount = 0;
            window.receiveUpdate = function(data) {
                if (data && data.translatedText && String(data.translatedText).includes('google:')) {
                    window.__ignoreCount++;
                    return false;
                }
                return window.__origReceive.call(this, data);
            };
        }"""
    )
    try:
        e2e_page.locator("#kw-btn-update").click()
        expect(status_region).to_have_attribute("data-update-phase", "saved_view_failed")
        _expire_toasts(e2e_page)
        expect(status_region).to_contain_text("view projection failed")
        expect(e2e_page.locator("#kw-btn-update")).to_be_disabled()
        assert e2e_page.evaluate("() => window.__ignoreCount") >= 1
        assert len(retext_calls) == 1
        # Restore receiveUpdate and run query-only Refresh view -> recovers UI & re-enables Update with 0 extra retext.
        e2e_page.evaluate("() => { window.receiveUpdate = window.__origReceive; }")
        status_region.get_by_role("button", name="Refresh view", exact=True).click()
        expect(e2e_page.locator("#kw-btn-update")).to_be_enabled()
        assert len(retext_calls) == 1
    finally:
        e2e_page.unroute("**/session/retext")

    # 3. Skipped & refused remain distinguishable after toast expiry.
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination = '[FAILED]', text_provenance = NULL "
            "WHERE session_zid = ? AND sentence_index = 1;",
            (zid,),
        )
    e2e_world.reload_desk(e2e_page)
    e2e_page.route(
        "**/session/retext",
        lambda r: r.fulfill(
            status=200,
            content_type="application/json",
            body='{"status":"success","data":{"status":"skipped","message":"Skip reason kept"}}',
        ),
    )
    try:
        e2e_page.locator("#kw-btn-update").click()
        expect(status_region).to_have_attribute("data-update-phase", "skipped")
        _expire_toasts(e2e_page)
        expect(status_region).to_contain_text("Skip reason kept")
        expect(e2e_page.locator("#kw-btn-update")).to_be_enabled()
    finally:
        e2e_page.unroute("**/session/retext")

    e2e_page.evaluate(
        "() => { window.__origRetext = window.onRetextClick; "
        "window.onRetextClick = () => Promise.resolve({phase: 'refused', message: 'Refuse reason kept'}); }"
    )
    try:
        e2e_page.keyboard.press("F5")
        expect(status_region).to_have_attribute("data-update-phase", "refused")
        _expire_toasts(e2e_page)
        expect(status_region).to_contain_text("Refuse reason kept")
        expect(e2e_page.locator("#kw-btn-update")).to_be_enabled()
        assert "Update refused" in e2e_page.title()
    finally:
        e2e_page.evaluate("() => { if (window.__origRetext) window.onRetextClick = window.__origRetext; }")

    # 4. Late remount (rotated __deskInstanceId) drops late status response without applying or announcing.
    held: list = []
    e2e_page.route("**/session/status?*", lambda r: held.append(r))
    try:
        e2e_page.evaluate(
            "() => { window.__remountDone = false; "
            "void window.onUpdateClick().then(() => { window.__remountDone = true; }); }"
        )
        e2e_page.wait_for_function("() => true")
        deadline_found = False
        for _ in range(100):
            if held:
                deadline_found = True
                break
            e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(r))")
        assert deadline_found, "Expected held /session/status request"
        resp = held[0].fetch()
        before_html = e2e_page.locator("#translation-container").inner_html()
        e2e_page.evaluate("() => { window.__deskInstanceId = 'remounted-instance-99'; }")
        held[0].fulfill(response=resp)
        e2e_page.wait_for_function("() => window.__remountDone === true")
        assert e2e_page.locator("#translation-container").inner_html() == before_html
        assert e2e_page.locator(".kw-toast-success", has_text="Session updated").count() == 0
    finally:
        e2e_page.unroute("**/session/status?*")


def test_e2e_08_task_5_6_failed_sentence_read_settles_skeletons_without_provider_dispatch(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Task 5.6: Controlled SQLite sentence-read failure settles skeletons cleanly with zero provider calls."""
    zid = "20261220190921"
    e2e_world.seed_two_sentence_session(zid, empty_translations=True)
    bundle = e2e_world.adapter.restore_session(zid)
    with e2e_world.server.arbiter._lock:
        e2e_world.server.arbiter.sessions[zid] = {
            "session_zid": zid,
            "language": "de",
            "target_lang": "ru",
            "text": bundle["source_text"],
            "text_mode": "multi",
            "headers": list(bundle["headers"]),
            "data_rows": [list(r) for r in bundle["data_rows"]],
            "comments": list(bundle.get("comments") or []),
            "tsv_path": str(e2e_world.results_dir / f"{zid}.de.tsv"),
        }
    e2e_world.open_desk(e2e_page, zid)
    e2e_page.evaluate(
        """() => {
            const tc = document.getElementById('translation-container');
            if (tc) {
                tc.setAttribute('data-pending', 'true');
                tc.innerHTML = '<span class="skeleton-loader" data-pending="true">Translating...</span>';
            }
        }"""
    )
    expect(e2e_page.locator("#translation-container [data-pending='true']")).to_have_count(1)
    before_calls = len(e2e_world.twins.translation.requests)
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute("ALTER TABLE sentences RENAME TO sentences_offline;")
    try:
        orig_text = e2e_world.config.get("triggers", "run_text_translation", fallback="manual")
        e2e_world.config.set("triggers", "run_text_translation", "auto")
        try:
            import sqlite3
            with pytest.raises(sqlite3.OperationalError):
                e2e_world.server.arbiter.enrichment_queue._execute_progressive_task(
                    zid,
                    e2e_world.server.arbiter,
                    language="de",
                    target_lang="ru",
                    text_mode="multi",
                    skip_intellifiller=True,
                )
        finally:
            e2e_world.config.set("triggers", "run_text_translation", orig_text)
        assert len(e2e_world.twins.translation.requests) == before_calls
        expect(e2e_page.locator("#translation-container [data-pending='true']")).to_have_count(0)
        expect(e2e_page.locator("#translation-container .skeleton-loader")).to_have_count(0)
        assert e2e_page.locator(".kw-toast-success", has_text="Session updated").count() == 0
    finally:
        with e2e_world.adapter.db.get_connection() as conn:
            conn.execute("ALTER TABLE sentences_offline RENAME TO sentences;")


@pytest.mark.parametrize("trigger_mode", ["button", "f5"])
def test_e2e_08_phase5_f6_update_and_f5_contradictions_coercion_pending_saves_and_retext_dual_dest(
    e2e_world: E2EWorld,
    e2e_page,
    trigger_mode: str,
) -> None:
    """Phase 5 Task 5.3: Update/F5 pending save, dual-dest Re-text, contradictions, coercion, and remount."""
    zid = f"202612215300{'01' if trigger_mode == 'button' else '02'}"
    e2e_world.seed_two_sentence_session(zid)
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination = '[FAILED]', sentence_destination2 = 'distinct-padded-kept', "
            "text_provenance = NULL WHERE session_zid = ? AND sentence_index = 1;",
            (zid,),
        )
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    status_region = e2e_page.get_by_role("status", name="Update status", exact=True)

    # 1. Pending save commits BEFORE recovery read; Re-text preserves distinct main & padded destinations.
    order_log: list[str] = []
    e2e_page.route("**/session/save", lambda r: (order_log.append("save"), r.continue_()))
    e2e_page.route(
        "**/session/status?*",
        lambda r: (order_log.append("status_committed") if "committed=1" in r.request.url else None, r.continue_()),
    )
    try:
        trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
        trans_cell.dblclick()
        editor = e2e_page.get_by_test_id("kw-cell-editor")
        editor.fill("kept-pending-edit")
        e2e_page.keyboard.press("Enter")
        _trigger_update(e2e_page, trigger_mode)
        expect(e2e_page.locator(".kw-toast-success", has_text="Session updated")).to_have_count(1)
        assert order_log.index("save") < order_log.index("status_committed")
    finally:
        e2e_page.unroute("**/session/save")
        e2e_page.unroute("**/session/status?*")

    sents_after = {s["sentence_index"]: s for s in e2e_world.get_sentences(zid)}
    assert sents_after[1]["sentence_destination"] and sents_after[1]["sentence_destination"] != "[FAILED]"
    assert sents_after[1]["sentence_destination2"] == "distinct-padded-kept"
    assert sents_after[1]["sentence_destination"] != sents_after[1]["sentence_destination2"]
    assert any(w["word_destination"] == "kept-pending-edit" for w in e2e_world.get_words(zid))

    # 2. Initial coercion / unsafe revision blocks dispatch with 0 mutations.
    for bad_label, mut_fn in (
        ("array_idx", lambda d: d.update(unresolved_work={
            "text": {"state": "failed", "sentence_indices": [[1]]}, "lemmas": []
        })),
        ("hex_rev", lambda d: d["work_coverage"].update(revision="0x1")),
        ("unsafe_rev", lambda d: d["work_coverage"].update(revision=9007199254740993)),
    ):
        with e2e_world.adapter.db.get_connection() as conn:
            conn.execute(
                "UPDATE sentences SET sentence_destination = '[FAILED]', text_provenance = NULL "
                "WHERE session_zid = ? AND sentence_index = 1;",
                (zid,),
            )
        e2e_world.reload_desk(e2e_page, wait_sse=True, zid=zid)
        mut_calls: list[str] = []
        e2e_page.route("**/session/retext", lambda r: (mut_calls.append("retext"), r.abort("failed")))
        e2e_page.route("**/session/reword", lambda r: (mut_calls.append("reword"), r.abort("failed")))

        def _make_bad_init(fn):
            def _handler(route) -> None:
                if "committed=1" not in route.request.url:
                    route.continue_()
                    return
                resp = route.fetch()
                body = resp.json()
                fn(body["data"])
                route.fulfill(response=resp, json=body)
            return _handler

        bad_init_fn = _make_bad_init(mut_fn)
        e2e_page.route("**/session/status?*", bad_init_fn)
        try:
            _trigger_update(e2e_page, trigger_mode)
            expect(status_region).to_have_attribute("data-update-phase", "failed")
            assert mut_calls == [], bad_label
            assert e2e_page.locator(".kw-toast-success", has_text="Session updated").count() == 0
        finally:
            e2e_page.unroute("**/session/status?*", bad_init_fn)
            e2e_page.unroute("**/session/retext")
            e2e_page.unroute("**/session/reword")

    # 3. Post-recovery contradictory duplicates (both orders), identical duplicate, and bucket disagreement.
    contradictions = (
        ("dup_complete_then_failed", lambda d: d["work_coverage"].update(sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "failed"},
        ])),
        ("dup_failed_then_complete", lambda d: d["work_coverage"].update(sentences=[
            {"sentence_index": 1, "state": "failed"}, {"sentence_index": 1, "state": "complete"},
        ])),
        ("dup_identical", lambda d: d["work_coverage"].update(sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "complete"},
        ])),
        ("bucket_disagree", lambda d: (
            d.update(unresolved_work={
                "text": {"state": "missing", "sentence_indices": [1], "buckets": {"missing": [1]}},
                "lemmas": [],
            }),
            d["work_coverage"].update(sentences=[{"sentence_index": 1, "state": "complete"}]),
        )),
    )
    for label, mut_fn in contradictions:
        with e2e_world.adapter.db.get_connection() as conn:
            conn.execute(
                "UPDATE sentences SET sentence_destination = '[FAILED]', text_provenance = NULL "
                "WHERE session_zid = ? AND sentence_index = 1;",
                (zid,),
            )
        e2e_world.reload_desk(e2e_page, wait_sse=True, zid=zid)
        seen = [0]
        retext_cnt: list[int] = []

        def _make_after_mut(fn, counter):
            def _handler(route) -> None:
                if "committed=1" not in route.request.url:
                    route.continue_()
                    return
                counter[0] += 1
                resp = route.fetch()
                body = resp.json()
                if counter[0] >= 2:
                    fn(body["data"])
                route.fulfill(response=resp, json=body)
            return _handler

        after_fn = _make_after_mut(mut_fn, seen)
        e2e_page.route("**/session/retext", lambda r: (retext_cnt.append(1), r.continue_()))
        e2e_page.route("**/session/status?*", after_fn)
        try:
            _trigger_update(e2e_page, trigger_mode)
            expect(status_region).to_have_attribute("data-update-phase", "unknown")
            _expire_toasts(e2e_page)
            expect(status_region).to_contain_text("unknown")
            assert "Session updated" not in (status_region.text_content() or ""), label
            assert len(retext_cnt) == 1, label
            # Duplicate trigger while uncertain + query-only Refresh view add zero extra mutations.
            e2e_page.evaluate("() => { void window.onUpdateClick(); }")
            status_region.get_by_role("button", name="Refresh view", exact=True).click()
            expect(e2e_page.locator(".kw-toast-info").last).to_contain_text("View refreshed")
            assert len(retext_cnt) == 1, label
        finally:
            e2e_page.unroute("**/session/status?*", after_fn)
            e2e_page.unroute("**/session/retext")

    # 4. Partial success (text saved, word failed) & single resolved contraction sibling.
    zid_c = f"202612215300{'11' if trigger_mode == 'button' else '12'}"
    _seed_contraction_session(e2e_world, zid_c)
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE sentences SET sentence_destination = '[FAILED]', text_provenance = NULL "
            "WHERE session_zid = ? AND sentence_index = 1;",
            (zid_c,),
        )
    e2e_world.open_desk(e2e_page, zid_c, wait_sse=True)
    e2e_page.route(
        "**/session/reword",
        lambda r: r.fulfill(
            status=503,
            content_type="application/json",
            body='{"status":"error","message":"Word retry down","trace_id":"p5-part-1"}',
        ),
    )
    try:
        _trigger_update(e2e_page, trigger_mode)
        expect(status_region).to_have_attribute("data-update-phase", "partial")
        expect(status_region).to_contain_text("Text saved")
        expect(status_region).to_contain_text("p5-part-1")
        assert e2e_page.locator(".kw-toast-success", has_text="Session updated").count() == 0
    finally:
        e2e_page.unroute("**/session/reword")

    # Complete recovery once word provider responds cleanly yields exactly one 'Session updated'.
    _trigger_update(e2e_page, trigger_mode)
    expect(e2e_page.locator(".kw-toast-success", has_text="Session updated")).to_have_count(1)


def test_e2e_08_step717_phase2_work_coverage_parity_and_refresh_vs_submit_race(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.17 Phase 2 Task 2.4: Browser parity rejects contradictory coverage and fences refresh vs submit."""
    zid = "20261223102001"
    e2e_world.adapter.db.save_session_bundle(
        session={
            "zid": zid, "slug": "p2-work-parity",
            "source_language": "de", "target_language": "ru",
            "text_mode": "single", "source_raw_text": "Das Haus.",
        },
        sentences=[{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Dom."}],
        words=[{
            "sentence_index": 1, "token_order": 0, "quotation": "Haus",
            "lemma": "Haus", "word_destination": "dom", "word_provenance": "google",
        }],
    )
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    status_region = e2e_page.get_by_test_id("kw-update-status")

    # 1. Intercepted /session/status returning contradictory coverage fails closed with zero mutations
    bad_mutations = [
        ("complete_empty_sents", lambda d: (
            d["unresolved_work"].__setitem__("text", {"state": "complete", "sentence_indices": []}),
            d["work_coverage"].update(available=True, truncated=False, sentences=[]),
        )),
        ("avail_false_bad_truncated", lambda d: d["work_coverage"].update(available=False, truncated="no")),
        ("truncated_blank_contraction", lambda d: (
            d["unresolved_work"].__setitem__(
                "lemmas", [{"sentence_idx": 1, "token_order": 0, "state": "missing"}]
            ),
            d["work_coverage"].update(
                available=True,
                truncated=True,
                lemmas=[
                    {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
                    {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "dem"},
                ],
            ),
        )),
    ]
    for label, mut_fn in bad_mutations:
        dispatches: list[str] = []

        def _make_intercept(fn):
            def _handler(route) -> None:
                if "committed=1" not in route.request.url:
                    route.continue_()
                    return
                resp = route.fetch()
                body = resp.json()
                fn(body["data"])
                route.fulfill(response=resp, json=body)
            return _handler

        intercept_handler = _make_intercept(mut_fn)
        e2e_page.route("**/session/retext", lambda r: (dispatches.append("retext"), r.continue_()))
        e2e_page.route("**/session/reword", lambda r: (dispatches.append("reword"), r.continue_()))
        e2e_page.route("**/session/status?*", intercept_handler)
        try:
            _trigger_update(e2e_page, "button")
            expect(status_region).to_have_attribute("data-update-phase", "failed")
            assert dispatches == [], (label, dispatches)
            assert e2e_page.locator(".kw-toast-success", has_text="Session updated").count() == 0, label
        finally:
            e2e_page.unroute("**/session/status?*", intercept_handler)
            e2e_page.unroute("**/session/retext")
            e2e_page.unroute("**/session/reword")

    # 2. In-browser live UpdateOperation: in-flight refresh() cannot overwrite an active submit() recovery
    race_outcome = e2e_page.evaluate(
        """async (zid) => {
            let releaseRefresh;
            const refreshGate = new Promise(r => { releaseRefresh = r; });
            let releaseText;
            const textGate = new Promise(r => { releaseText = r; });
            let reads = 0;
            const applied = [];
            const mgr = window.UpdateOperation.create({
                origin: () => ({session: zid}),
                current: () => true,
                save: async () => {},
                read: async () => {
                    reads++;
                    if (reads === 1) {
                        await refreshGate;
                        return {ok: true, data: {data: {
                            session_zid: zid, stage: 'finished', translatedText: 'STALE-REFRESH',
                        }}};
                    }
                    if (reads === 2) {
                        return {ok: true, data: {data: {
                            session_zid: zid, stage: 'finished', translatedText: 'LIVE-BEFORE',
                            unresolved_work: {text: {state: 'failed', sentence_indices: [1]}, lemmas: []},
                            work_coverage: {
                                version: 1, available: true, truncated: false,
                                session_zid: zid, revision: 1,
                                sentences: [{sentence_index: 1, state: 'failed'}], lemmas: [],
                            },
                        }}};
                    }
                    return {ok: true, data: {data: {
                        session_zid: zid, stage: 'finished', translatedText: 'LIVE-AFTER',
                        unresolved_work: {text: {state: 'complete', sentence_indices: []}, lemmas: []},
                        work_coverage: {
                            version: 1, available: true, truncated: false,
                            session_zid: zid, revision: 2,
                            sentences: [{sentence_index: 1, state: 'complete'}], lemmas: [],
                        },
                    }}};
                },
                apply: (d) => { applied.push(d.translatedText); return true; },
                text: async () => { await textGate; return {status: 'succeeded'}; },
                words: async () => ({status: 'succeeded'}),
                project: () => {},
                error: e => String(e && e.message || e),
                notify: () => {},
            });
            const pRef = mgr.refresh();
            while (reads < 1) await Promise.resolve();
            const pSub = mgr.submit();
            while (mgr.snapshot().phase !== 'recovering') await Promise.resolve();
            releaseRefresh();
            await pRef;
            const midPhase = mgr.snapshot().phase;
            releaseText();
            await pSub;
            return {midPhase, endPhase: mgr.snapshot().phase, applied};
        }""",
        zid,
    )
    assert race_outcome == {
        "midPhase": "recovering",
        "endPhase": "succeeded",
        "applied": ["LIVE-BEFORE", "LIVE-AFTER"],
    }


def test_e2e_08_step722_phase4_partial_selection_failure_and_explicit_resend(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.22 Task 4.6: Export distinguishes published file + failed selection and supports resend & transfer."""
    zid = e2e_world.seed_two_sentence_session("20261225060809")
    e2e_world.open_desk(e2e_page, zid)

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0.click()
    expect(row0).to_have_attribute("data-selected", "1")

    seen_calls: list[str] = []

    def _partial_selection_failure(route) -> None:
        seen_calls.append(route.request.url)
        route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({
                "status": "error",
                "error_code": "DESK_FAILED",
                "message": "Export published, but source selection failed",
                "details": {
                    "export_effects": {
                        "prepared": True,
                        "favorites_saved": True,
                        "published_artifact": f"C:\\favorites\\{zid}-sample.de.tsv",
                        "source_selection_state": "failed",
                        "import_state": "not_requested",
                    }
                },
            }),
        )

    e2e_page.route("**/session/export", _partial_selection_failure)
    e2e_page.get_by_test_id("kw-btn-export").click()

    status_banner = e2e_page.get_by_test_id("kw-export-status")
    expect(status_banner).to_be_visible()
    expect(status_banner).to_contain_text(f"{zid}-sample.de.tsv")
    expect(status_banner).to_contain_text("source selection failed")
    expect(status_banner).to_contain_text("Anki import was not started")
    resend_btn = e2e_page.get_by_test_id("kw-export-resend")
    expect(resend_btn).to_be_visible()
    assert len(seen_calls) == 1, "Must not silently auto-retry after partial failure"

    # Explicit Resend after removing fault succeeds cleanly against real SQLite + Favorites
    e2e_page.unroute("**/session/export", _partial_selection_failure)
    with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
        resend_btn.click()

    expect(status_banner).to_be_hidden()
    expect(e2e_page.locator(".kw-toast-success").last).to_contain_text("1 card saved to favorites")
    tsv_files = list(e2e_world.favorites_dir.glob(f"{zid}-*.tsv"))
    assert len(tsv_files) == 1

    # Pure browser ExportOperation classification for validated read-only transfer + import_started
    transfer_classified = e2e_page.evaluate(
        """(sessionZid) => window.ExportOperation.classify({
            ok: true,
            data: {
                status: 'success',
                data: {
                    session_zid: sessionZid,
                    delivery_state: 'import_started',
                    exported_count: 1,
                    source_selection_skipped: true,
                }
            }
        }, {session: sessionZid})""",
        zid,
    )
    assert transfer_classified["phase"] == "succeeded"
    assert "queued for Anki import" in transfer_classified["message"]
    assert "source selection skipped" in transfer_classified["message"]
    assert "exported to Anki" not in transfer_classified["message"]


def _seed_beim_session_for_f9(e2e_world: E2EWorld, zid: str) -> None:
    e2e_world.adapter.save_session(
        session_zid=zid,
        slug=f"beim-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nDer Baum.",
        sentences=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Beim Haus.",
                "sentence_destination": "U doma.",
                "sentence_destination2": "U doma.",
                "text_provenance": "live:google",
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "sentence_source": "Der Baum.",
                "sentence_destination": "Derevo.",
                "sentence_destination2": "Derevo.",
                "text_provenance": "live:google",
            },
        ],
        words=[
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "bei",
                "pos": "ADP", "word_destination": "pri", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "der",
                "pos": "DET", "word_destination": "art", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 1,
                "quotation": "Haus", "inflected_form": "Haus", "lemma": "Haus",
                "pos": "NOUN", "word_destination": "dom", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 2, "token_order": 0,
                "quotation": "Baum", "inflected_form": "Baum", "lemma": "Baum",
                "pos": "NOUN", "word_destination": "derevo", "word_provenance": "live:google", "selected": 0,
            },
        ],
    )


def test_e2e_08_step722_phase5_f9_beim_constituent_export_and_resend(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.22 Tasks 5.1-5.2: Main/Overview Beim export preserves target_lemma across capture, dedup, & resend."""
    zid = "20261225060811"
    _seed_beim_session_for_f9(e2e_world, zid)

    # 0. Bare ambiguous pair on BOTH HTTP endpoints rejects with 400 and zero DB/file effects
    for ep, body in (
        (
            "/session/export",
            {"session_zid": zid, "language": "de", "target_coordinates": [{"sentence_idx": 1, "token_order": 0}]},
        ),
        (
            "/api/v1/export",
            {
                "session_zid": zid,
                "language": "de",
                "selected_row_ids": [],
                "target_coordinates": [{"sentence_idx": 1, "token_order": 0}],
            },
        ),
    ):
        st_amb, _ = e2e_world.api_request("POST", ep, body=body)
        assert st_amb == 400, (ep, st_amb)
    assert [w["selected"] for w in e2e_world.get_words(zid)] == [0, 0, 0, 0]

    e2e_world.open_desk(e2e_page, zid)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()

    # 1. Select ONLY 'der' from Beim -> emitted /session/export payload carries target_lemma='der'
    der_row = e2e_page.locator('[data-testid="kw-lemma-row"]').filter(
        has=e2e_page.locator('[data-testid="kw-cell-lemma"]', has_text="der")
    ).first
    der_row.click()
    expect(der_row).to_have_attribute("data-selected", "1")

    captured_payloads: list[dict] = []
    fail_once = {"remaining": 1}

    def _intercept_export(route) -> None:
        captured_payloads.append(route.request.post_data_json or {})
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            route.fulfill(status=502, content_type="text/plain", body="Transient gateway error")
            return
        route.continue_()

    e2e_page.route("**/session/export", _intercept_export)
    try:
        e2e_page.get_by_test_id("kw-btn-export").click()
        resend_btn = e2e_page.get_by_test_id("kw-export-resend")
        expect(resend_btn).to_be_visible()
        assert len(captured_payloads) == 1
        with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
            resend_btn.click()
    finally:
        e2e_page.unroute("**/session/export", _intercept_export)

    assert len(captured_payloads) == 2
    der_wid = next(w["id"] for w in e2e_world.get_words(zid) if w["lemma"] == "der")
    for pay in captured_payloads:
        tcoords = pay.get("target_coordinates") or []
        assert tcoords == [{"sentence_idx": 1, "token_order": 0, "target_lemma": "der", "word_id": der_wid}], pay

    words_after_der = {w["lemma"]: w["selected"] for w in e2e_world.get_words(zid)}
    assert words_after_der == {"bei": 0, "der": 1, "Haus": 0, "Baum": 0}
    tsv_path = e2e_world.favorites_dir / f"{zid}-beim-{zid}.de.tsv"
    assert tsv_path.is_file()
    records_der = list(csv.DictReader(tsv_path.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert [r["WordSource"] for r in records_der] == ["der"]
    # Study headers never leak internal identity columns
    header_cols = tsv_path.read_text(encoding="utf-8").splitlines()[0].split("\t")
    assert "word_id" not in header_cols and "session_zid" not in header_cols

    # 2. Select BOTH 'bei' and 'der' -> deduplication preserves both distinct constituents
    bei_row = e2e_page.locator('[data-testid="kw-lemma-row"]').filter(
        has=e2e_page.locator('[data-testid="kw-cell-lemma"]', has_text="bei")
    ).first
    bei_row.click()
    expect(bei_row).to_have_attribute("data-selected", "1")
    both_payloads: list[dict] = []
    e2e_page.route(
        "**/session/export",
        lambda route: (both_payloads.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-export").click()
    finally:
        e2e_page.unroute("**/session/export")
    assert len(both_payloads) == 1
    both_lemmas = sorted(t.get("target_lemma") for t in (both_payloads[0].get("target_coordinates") or []))
    assert both_lemmas == ["bei", "der"], both_payloads[0]
    records_both = list(csv.DictReader(tsv_path.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert sorted(r["WordSource"] for r in records_both) == ["bei", "der"]

    # 3. Overview tab constituent export preserves target_lemma and Overview plane isolation
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    ov_haus = e2e_page.locator('[data-testid="kw-lemma-row"]').filter(
        has=e2e_page.locator('[data-testid="kw-cell-lemma"]', has_text="Haus")
    ).first
    ov_haus.click()
    expect(ov_haus).to_have_attribute("data-selected", "1")
    ov_payloads: list[dict] = []
    e2e_page.route(
        "**/session/export",
        lambda route: (ov_payloads.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-export").click()
    finally:
        e2e_page.unroute("**/session/export")
    assert ov_payloads and ov_payloads[0].get("overview") is True
    assert (1, 1) in e2e_world.adapter.get_overview_selection_coords(zid)


def test_e2e_08_step722_phase5_f10_failed_recovery_projection_and_refresh_gating(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.22 Tasks 5.3-5.5: Failed recovery never upgrades to saved success; refresh checks committed coverage."""
    zid = "20261225060812"
    _seed_beim_session_for_f9(e2e_world, zid)
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE words SET word_destination = '[FAILED]', word_provenance = NULL "
            "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0 AND lemma = 'bei';",
            (zid,),
        )
    e2e_world.open_desk(e2e_page, zid)

    # 1. Deterministic live-browser UpdateOperation matrix covering every F10 scenario
    matrix = e2e_page.evaluate(
        """async (sessionZid) => {
            function makePayload(rev, lemmaState, covState, targetLemma) {
                return {ok: true, data: {data: {
                    session_zid: sessionZid,
                    stage: 'finished',
                    translatedText: 'U doma.',
                    unresolved_work: {
                        text: {state: 'complete', sentence_indices: []},
                        lemmas: lemmaState === 'complete' ? [] : [{
                            sentence_idx: 1, token_order: 0,
                            target_lemma: targetLemma || 'bei', state: lemmaState,
                        }],
                    },
                    work_coverage: {
                        version: 1, available: true, truncated: false,
                        session_zid: sessionZid, revision: rev,
                        sentences: [{sentence_index: 1, state: 'complete'}],
                        lemmas: [{
                            sentence_idx: 1, token_order: 0,
                            target_lemma: targetLemma || 'bei', state: covState,
                        }],
                    },
                }}};
            }

            // Case A: Failed word recovery + ignored projection + unresolved refresh -> stays failed, 0 extra mutations
            let aReads = 0, aWordCalls = 0, aToasts = [];
            const mgrA = window.UpdateOperation.create({
                origin: () => ({session: sessionZid, mount: 1}),
                current: (o) => o.session === sessionZid && o.mount === 1,
                save: () => Promise.resolve(),
                read: async () => { aReads += 1; return makePayload(1, 'failed', 'failed'); },
                apply: () => aReads === 2 ? false : true,
                text: async () => ({status: 'succeeded'}),
                words: async () => { aWordCalls += 1; return {status: 'failed', message: 'provider 503'}; },
                project: () => {},
                error: e => String(e && e.message || e),
                notify: (m, k) => aToasts.push({m, k}),
            });
            await mgrA.submit();
            const aAfterSubmit = Object.assign({}, mgrA.snapshot());
            await mgrA.refresh();
            const aAfterRefresh = Object.assign({}, mgrA.snapshot());

            // Case B: Skipped / refused / partial command + throwing projection -> never saved_view_failed or succeeded
            async function runCmdThrow(cmdOutcome) {
                let r = 0;
                const m = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: 1}),
                    current: () => true,
                    save: () => Promise.resolve(),
                    read: async () => { r += 1; return makePayload(1, 'failed', 'failed'); },
                    apply: () => { if (r === 2) throw new Error('DOM projection exploded'); return true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => cmdOutcome,
                    project: () => {},
                    error: e => String(e && e.message || e),
                    notify: () => {},
                });
                await m.submit();
                return Object.assign({}, m.snapshot());
            }
            const bSkipped = await runCmdThrow({status: 'skipped', message: 'budget skip'});
            const bRefused = await runCmdThrow({status: 'refused', message: 'guard refused'});
            const bUnknown = await runCmdThrow({status: 'unknown', message: 'timeout'});

            // Case C: Proven committed command + failed projection -> enters saved_view_failed;
            //         refresh with insufficient rev or wrong lemma stays saved_view_failed;
            //         StaleStatusRead single retry + matching rev upgrades to succeeded with 0 extra mutations!
            let cReads = 0, cWordCalls = 0, cStaleThrown = false;
            const mgrC = window.UpdateOperation.create({
                origin: () => ({session: sessionZid, mount: 1}),
                current: () => true,
                save: () => Promise.resolve(),
                read: async () => {
                    cReads += 1;
                    if (cReads === 1) return makePayload(2, 'failed', 'failed', 'bei');
                    if (cReads === 2) return makePayload(3, 'complete', 'complete', 'bei');
                    if (cReads === 3) return makePayload(1, 'complete', 'complete', 'bei'); // rev < 2
                    if (cReads === 4) return makePayload(3, 'complete', 'complete', 'der'); // wrong lemma
                    if (cReads === 5 && !cStaleThrown) {
                        cStaleThrown = true;
                        const err = new Error('Stale read'); err.name = 'StaleStatusRead';
                        throw err;
                    }
                    return makePayload(4, 'complete', 'complete', 'bei'); // valid matching rev & coverage
                },
                apply: () => cReads === 2 ? false : true,
                text: async () => ({status: 'succeeded'}),
                words: async () => { cWordCalls += 1; return {status: 'succeeded'}; },
                project: () => {},
                error: e => String(e && e.message || e),
                notify: () => {},
            });
            await mgrC.submit();
            const cAfterSubmit = Object.assign({}, mgrC.snapshot());
            await mgrC.refresh(); // rev 1 < 2 -> rejected
            const cAfterStaleRev = Object.assign({}, mgrC.snapshot());
            await mgrC.refresh(); // wrong lemma 'der' -> rejected
            const cAfterWrongLemma = Object.assign({}, mgrC.snapshot());
            await mgrC.refresh(); // StaleStatusRead retried once -> rev 4 & 'bei' complete -> succeeded!
            const cAfterGoodRefresh = Object.assign({}, mgrC.snapshot());

            return {
                aAfterSubmit, aAfterRefresh, aWordCalls, aReads,
                bSkipped, bRefused, bUnknown,
                cAfterSubmit, cAfterStaleRev, cAfterWrongLemma, cAfterGoodRefresh, cWordCalls, cStaleThrown,
            };
        }""",
        zid,
    )

    assert matrix["aAfterSubmit"]["phase"] == "failed", matrix["aAfterSubmit"]
    assert "provider 503" in matrix["aAfterSubmit"]["message"]
    assert "projection failed" in matrix["aAfterSubmit"]["message"].lower()
    assert matrix["aAfterRefresh"]["phase"] == "failed", matrix["aAfterRefresh"]
    assert matrix["aWordCalls"] == 1 and matrix["aReads"] == 3

    assert matrix["bSkipped"]["phase"] == "skipped" and "projection failed" in matrix["bSkipped"]["message"].lower()
    assert matrix["bRefused"]["phase"] == "refused" and "projection failed" in matrix["bRefused"]["message"].lower()
    assert matrix["bUnknown"]["phase"] == "unknown"

    assert matrix["cAfterSubmit"]["phase"] == "saved_view_failed"
    assert matrix["cAfterStaleRev"]["phase"] == "saved_view_failed"
    assert matrix["cAfterWrongLemma"]["phase"] == "saved_view_failed"
    assert matrix["cAfterGoodRefresh"]["phase"] == "succeeded"
    assert matrix["cWordCalls"] == 1 and matrix["cStaleThrown"] is True

    # 2. End-to-end Update button & F5 with failing /session/reword + clicking Refresh view never claims success
    reword_hits: list[dict] = []
    e2e_page.route(
        "**/session/reword",
        lambda route: (
            reword_hits.append(route.request.post_data_json or {}),
            route.fulfill(
                status=503,
                content_type="application/json",
                body=json.dumps({"status": "error", "message": "Provider outage", "trace_id": "f10-tr-1"}),
            ),
        ),
    )
    try:
        status_region = e2e_page.get_by_role("status", name="Update status", exact=True)
        e2e_page.locator("#kw-btn-update").click()
        expect(status_region).to_be_visible()
        expect(status_region).to_contain_text("Provider outage")
        assert len(reword_hits) == 1

        status_region.get_by_role("button", name="Refresh view", exact=True).click()
        expect(e2e_page.locator(".kw-toast-info").last).to_contain_text("unchanged")
        expect(e2e_page.locator(".kw-toast-success", has_text="Session updated")).to_have_count(0)
        assert len(reword_hits) == 1, "Refresh view MUST NEVER repeat recovery"

        e2e_page.keyboard.press("F5")
        expect(status_region).to_contain_text("Provider outage")
        expect(e2e_page.locator(".kw-toast-success", has_text="Session updated")).to_have_count(0)
        assert len(reword_hits) == 2
    finally:
        e2e_page.unroute("**/session/reword")


def test_e2e_08_step723_phase4_component_outcomes_and_article_export_reporting(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Phase 4 (Task 4.6/D3): Multi-component partial reporting in Desk export.js and article.js."""
    zid = e2e_world.seed_two_sentence_session("20261226060809")
    e2e_world.open_desk(e2e_page, zid)

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0.click()
    expect(row0).to_have_attribute("data-selected", "1")

    seen_exports: list[str] = []
    priv_tsv = f"C:\\private\\_kardenwort_exports\\{zid}-sample.de.tsv"
    pair_components = [
        {"role": "study_tsv", "label": priv_tsv, "state": "preserved_external"},
        {"role": "companion_txt", "label": f"{zid}-sample.de.txt", "state": "unchanged"},
    ]
    reconcile_hint = "Inspect and reconcile affected files for operation pub_p4_001 before retrying export."
    uncertain_body = {
        "status": "error",
        "error_code": "DESK_FAILED",
        "message": "Paired export interrupted (pub_p4_001); rollback could not confirm all outputs.",
        "details": {
            "operation_id": "pub_p4_001",
            "rollback_state": "uncertain",
            "components": pair_components,
            "reconciliation": reconcile_hint,
            "export_effects": {
                "prepared": True,
                "favorites_saved": True,
                "import_state": "not_requested",
                "source_selection_state": "not_run",
                "operation_id": "pub_p4_001",
                "components": pair_components,
                "reconciliation": reconcile_hint,
            },
        },
    }

    def _uncertain_pair_route(route) -> None:
        seen_exports.append(route.request.url)
        route.fulfill(status=500, content_type="application/json", body=json.dumps(uncertain_body))

    e2e_page.route("**/session/export", _uncertain_pair_route)
    try:
        e2e_page.get_by_test_id("kw-btn-export").click()
        banner = e2e_page.get_by_test_id("kw-export-status")
        expect(banner).to_be_visible()
        banner_text = banner.inner_text()
        assert "pub_p4_001" in banner_text
        assert f"{zid}-sample.de.tsv: preserved_external" in banner_text
        assert f"{zid}-sample.de.txt: unchanged" in banner_text
        assert "reconcile" in banner_text.lower()
        assert "_kardenwort_exports" not in banner_text and "C:\\private" not in banner_text
        expect(e2e_page.get_by_test_id("kw-export-resend")).to_be_visible()
        assert len(seen_exports) == 1, "Must never auto-replay after uncertain multi-component failure"
    finally:
        e2e_page.unroute("**/session/export", _uncertain_pair_route)

    # GoldenDict compact article handleExportResponse surfaces safe component summary & zero private paths
    e2e_page.goto(e2e_world.dict_url(zid, theme="compact"), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")
    first_cb = e2e_page.get_by_test_id("kw-dict-tag-checkbox").first
    if not first_cb.is_checked():
        with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
            first_cb.click()

    art_calls: list[str] = []

    def _art_uncertain(route) -> None:
        art_calls.append(route.request.url)
        route.fulfill(status=500, content_type="application/json", body=json.dumps(uncertain_body))

    e2e_page.route("**/api/v1/export", _art_uncertain)
    try:
        e2e_page.get_by_test_id("kw-dict-export-btn").click()
        art_status = e2e_page.get_by_test_id("kw-dict-status")
        expect(art_status).to_contain_text("pub_p4_001")
        art_text = art_status.inner_text()
        assert f"{zid}-sample.de.tsv: preserved_external" in art_text
        assert f"{zid}-sample.de.txt: unchanged" in art_text
        assert "_kardenwort_exports" not in art_text and "C:\\private" not in art_text
        assert len(art_calls) == 1
    finally:
        e2e_page.unroute("**/api/v1/export", _art_uncertain)


def test_e2e_08_step723_phase6_a6_beim_overview_export_resend_active_token_and_project(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Phase 6 (Tasks 6.4-6.5 / A6): Overview Beim export, resend, active-token, child isolation & project."""
    zid = "20261226060821"
    _seed_beim_session_for_f9(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid)
    e2e_page.get_by_test_id("kw-tab-chip-1").click()

    def _row_by_lemma(lemma_text: str):
        return e2e_page.locator('[data-testid="kw-lemma-row"]').filter(
            has=e2e_page.locator('[data-testid="kw-cell-lemma"]', has_text=lemma_text)
        ).first

    # 1. Select ONLY 'der' on Overview and wait for committed Save
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        _row_by_lemma("der").click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    expect(_row_by_lemma("der")).to_have_attribute("data-selected", "1")
    expect(_row_by_lemma("bei")).to_have_attribute("data-selected", "0")

    # 2. Export from Overview + transient failure -> Explicit Resend preserves exact 'der' target_lemma
    captured_ov: list[dict] = []
    fail_once = {"remaining": 1}

    def _ov_export_route(route) -> None:
        captured_ov.append(route.request.post_data_json or {})
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            route.fulfill(status=502, content_type="text/plain", body="Transient overview gateway fault")
            return
        route.continue_()

    e2e_page.route("**/session/export", _ov_export_route)
    try:
        e2e_page.get_by_test_id("kw-btn-export").click()
        resend_btn = e2e_page.get_by_test_id("kw-export-resend")
        expect(resend_btn).to_be_visible()
        with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
            resend_btn.click()
    finally:
        e2e_page.unroute("**/session/export", _ov_export_route)

    assert len(captured_ov) == 2
    ov_der_wid = next(w["id"] for w in e2e_world.get_words(zid) if w["lemma"] == "der")
    for pay in captured_ov:
        assert pay.get("target_coordinates") == [
            {"sentence_idx": 1, "token_order": 0, "target_lemma": "der", "word_id": ov_der_wid}
        ], pay
    tsv_path = e2e_world.favorites_dir / f"{zid}-beim-{zid}.de.tsv"
    assert tsv_path.is_file()
    rows_ov = list(csv.DictReader(tsv_path.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert [r["WordSource"] for r in rows_ov] == ["der"]
    # Child plane stayed strictly isolated (all 0) while Overview has ONLY (1, 0, 'der')
    assert {w["lemma"]: w["selected"] for w in e2e_world.get_words(zid)} == {
        "bei": 0, "der": 0, "Haus": 0, "Baum": 0
    }
    assert e2e_world.adapter.get_overview_selection_entries(zid) == [(1, 0, "der")]

    # 3. Implicit backend export (no target_coordinates) & Project export both emit ONLY 1 card ('der')
    from pathlib import Path

    tsv_path.unlink()
    st_imp, res_imp = e2e_world.api_request(
        "POST",
        "/session/export",
        body={"session_zid": zid, "language": "de", "overview": True, "send_to_anki": False},
    )
    assert st_imp == 200, (st_imp, res_imp)
    assert res_imp["data"]["exported_count"] == 1, res_imp
    assert tsv_path.is_file()
    rows_imp = list(csv.DictReader(tsv_path.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert [r["WordSource"] for r in rows_imp] == ["der"]

    pid = e2e_world.adapter.db.create_project("E2E08BeimProj", slug="e2e08-beim-proj")
    e2e_world.adapter.db.link_session_to_project(pid, zid, order_index=0)
    st_proj, res_proj = e2e_world.api_request(
        "POST", "/api/v1/admin/projects/export-deck", body={"project_id": pid, "language": "de"}
    )
    assert st_proj == 200, (st_proj, res_proj)
    proj_tsv = Path(res_proj["data"]["tsv_path"])
    rows_proj = list(csv.DictReader(proj_tsv.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert [r["WordSource"] for r in rows_proj] == ["der"]

    # 4. Active-token export on Beim MUST NOT widen when only 'der' (via reconcile) or only 'bei' is selected
    beim_tok = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="beim"]:visible').first
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        _row_by_lemma("der").click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        beim_tok.click()
    expect(_row_by_lemma("der")).to_have_attribute("data-selected", "1")
    expect(_row_by_lemma("bei")).to_have_attribute("data-selected", "1")
    e2e_page.wait_for_function("() => window.isDirty() === false")
    # Uncheck 'bei' via backend + stream reconcile so Beim stays in activeTokenSelections while ONLY 'der' is selected!
    assert e2e_world.adapter.update_word_selection(
        zid, 0, 0, False, target_sentence_idx=1, overview=True, target_lemma="bei"
    ) is True
    e2e_page.evaluate(
        "() => window.reconcileStreamMembership({"
        "session: window.SSEBridge.getActiveZid(), "
        "connectionId: window.SSEBridge.getActiveConnectionId(), "
        "serverUrl: window.SSEBridge.getServerUrl()})"
    )
    expect(_row_by_lemma("der")).to_have_attribute("data-selected", "1")
    expect(_row_by_lemma("bei")).to_have_attribute("data-selected", "0")
    assert e2e_page.evaluate("() => (window.AppState.activeTokenSelections || []).length") >= 1

    captured_active: list[dict] = []
    e2e_page.route(
        "**/session/export",
        lambda route: (captured_active.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-export").click()
    finally:
        e2e_page.unroute("**/session/export")

    assert len(captured_active) == 1
    assert captured_active[0].get("target_coordinates") == [
        {"sentence_idx": 1, "token_order": 0, "target_lemma": "der", "word_id": ov_der_wid}
    ], captured_active[0]
    rows_active = list(csv.DictReader(tsv_path.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert [r["WordSource"] for r in rows_active] == ["der"]

    # 5. Child plane isolation: switch to Sentence 1 tab, select ONLY 'bei', export -> ONLY 'bei'; Overview stays 'der'
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        _row_by_lemma("bei").click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    captured_child: list[dict] = []
    e2e_page.route(
        "**/session/export",
        lambda route: (captured_child.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-export").click()
    finally:
        e2e_page.unroute("**/session/export")

    assert len(captured_child) == 1
    child_bei_wid = next(w["id"] for w in e2e_world.get_words(zid) if w["lemma"] == "bei")
    assert captured_child[0].get("target_coordinates") == [
        {"sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": child_bei_wid}
    ], captured_child[0]
    rows_child = list(csv.DictReader(tsv_path.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert [r["WordSource"] for r in rows_child] == ["bei"]
    assert {w["lemma"]: w["selected"] for w in e2e_world.get_words(zid)} == {
        "bei": 1, "der": 0, "Haus": 0, "Baum": 0
    }
    assert e2e_world.adapter.get_overview_selection_entries(zid) == [(1, 0, "der")]


def test_e2e_08_step723_phase7_a8_revision_floor_matrix_and_edge_contracts(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Phase 7 (Tasks 7.1, 7.3 / A8): Monotonic minRevision floor, applyView counts, and edge gates."""
    zid = "20261226060831"
    _seed_beim_session_for_f9(e2e_world, zid)
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE words SET word_destination = '[FAILED]', word_provenance = NULL "
            "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0 AND lemma = 'bei';",
            (zid,),
        )
    e2e_world.open_desk(e2e_page, zid)

    results = e2e_page.evaluate(
        """async (sessionZid) => {
            function makePayload(rev, lemmaState, covState, opts) {
                const cfg = opts || {};
                const cov = {
                    version: cfg.version !== undefined ? cfg.version : 1,
                    available: cfg.available !== undefined ? cfg.available : true,
                    truncated: false,
                    session_zid: cfg.covSession !== undefined ? cfg.covSession : sessionZid,
                    sentences: cfg.sentences || [{sentence_index: 1, state: 'complete'}],
                    lemmas: cfg.lemmas || [{
                        sentence_idx: 1, token_order: 0,
                        target_lemma: cfg.lemma || 'bei', state: covState,
                    }],
                };
                if (!cfg.omitRevision) cov.revision = rev;
                const data = {
                    session_zid: cfg.dataSession !== undefined ? cfg.dataSession : sessionZid,
                    stage: 'finished',
                    translatedText: 'rev-' + String(rev),
                    unresolved_work: cfg.work || {
                        text: {state: 'complete', sentence_indices: []},
                        lemmas: lemmaState === 'complete' ? [] : [{
                            sentence_idx: 1, token_order: 0,
                            target_lemma: cfg.lemma || 'bei', state: lemmaState,
                        }],
                    },
                };
                if (!cfg.omitCoverage) data.work_coverage = cov;
                return {ok: true, data: {data}};
            }

            // 1. Exact 2 -> 5 -> 3 -> 5 sequence with BOTH applyView -> false AND applyView -> throw
            async function run253(failMode) {
                let reads = 0, wordCalls = 0;
                const applyLog = [];
                const toasts = [];
                const responses = [
                    () => makePayload(2, 'failed', 'failed'),
                    () => makePayload(5, 'complete', 'complete'),
                    () => makePayload(3, 'complete', 'complete'),
                    () => makePayload(5, 'complete', 'complete'),
                    () => makePayload(5, 'complete', 'complete'),
                ];
                const mgr = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: 1}),
                    current: (o) => o.session === sessionZid && o.mount === 1,
                    save: async () => {},
                    read: async () => responses[reads++](),
                    apply: (d) => {
                        const rev = d.work_coverage ? d.work_coverage.revision : null;
                        applyLog.push({readIdx: reads, rev});
                        if (reads === 2) {
                            if (failMode === 'false') return false;
                            throw new Error('projection threw at rev 5');
                        }
                        return true;
                    },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => { wordCalls += 1; return {status: 'succeeded'}; },
                    project: () => {},
                    error: (e) => String(e && e.message || e),
                    notify: (m, k) => toasts.push({m, k}),
                });
                await mgr.submit();
                const afterSubmit = Object.assign({}, mgr.snapshot());
                await mgr.refresh(); // rev 3 < 5 -> MUST NOT call applyView or settle
                const afterRev3 = Object.assign({}, mgr.snapshot());
                const rev3ApplyCount = applyLog.filter((x) => x.rev === 3).length;
                const toastsAfterRev3 = toasts.slice();
                await mgr.refresh(); // rev 5 >= 5 -> settles ONCE
                const afterRev5 = Object.assign({}, mgr.snapshot());
                await mgr.refresh(); // second rev 5 -> informational only, no second settlement
                const afterSecondRev5 = Object.assign({}, mgr.snapshot());
                return {
                    afterSubmit, afterRev3, rev3ApplyCount, toastsAfterRev3,
                    afterRev5, afterSecondRev5, applyLog, toasts, wordCalls,
                };
            }

            // 2. Exact 5 -> wrong-lemma 9 -> valid 6 (apply fail) -> stale 5 -> valid 6
            async function run59656(failMode) {
                let reads = 0, wordCalls = 0;
                const applyLog = [];
                const toasts = [];
                const responses = [
                    () => makePayload(2, 'failed', 'failed'),
                    () => makePayload(5, 'complete', 'complete'),
                    () => makePayload(9, 'complete', 'complete', {lemma: 'der'}),
                    () => makePayload(6, 'complete', 'complete'),
                    () => makePayload(5, 'complete', 'complete'),
                    () => makePayload(6, 'complete', 'complete'),
                ];
                const mgr = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: 1}),
                    current: () => true,
                    save: async () => {},
                    read: async () => responses[reads++](),
                    apply: (d) => {
                        const rev = d.work_coverage ? d.work_coverage.revision : null;
                        applyLog.push({readIdx: reads, rev});
                        if (reads === 2 || reads === 4) {
                            if (failMode === 'false') return false;
                            throw new Error('projection failed at read ' + reads);
                        }
                        return true;
                    },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => { wordCalls += 1; return {status: 'succeeded'}; },
                    project: () => {},
                    error: (e) => String(e && e.message || e),
                    notify: (m, k) => toasts.push({m, k}),
                });
                await mgr.submit(); // rev 2 -> rev 5 (apply fail, floor=5)
                const pSubmit = mgr.snapshot().phase;
                await mgr.refresh(); // wrong-lemma 9 -> floor MUST stay 5
                const pWrong9 = mgr.snapshot().phase;
                await mgr.refresh(); // valid 6 (apply fail) -> floor MUST become 6
                const pFail6 = mgr.snapshot().phase;
                const countBeforeStale5 = applyLog.length;
                await mgr.refresh(); // stale 5 < 6 -> MUST have 0 applyView calls!
                const pStale5 = mgr.snapshot().phase;
                const stale5ApplyDelta = applyLog.length - countBeforeStale5;
                await mgr.refresh(); // valid 6 -> settles ONCE!
                const pFinal6 = mgr.snapshot().phase;
                return {pSubmit, pWrong9, pFail6, pStale5, stale5ApplyDelta, pFinal6, applyLog, wordCalls};
            }

            // 3. Revision format & boundary matrix: zero, canonical strings, missing, fractional, unsafe, malformed
            async function runRevFormats() {
                let reads = 0;
                const applyLog = [];
                const badCases = [
                    {label: 'missing', opts: {omitRevision: true}},
                    {label: 'no_cov', opts: {omitCoverage: true}},
                    {label: 'avail_false', opts: {available: false}, rev: '6'},
                    {label: 'ver_2', opts: {version: 2}, rev: '6'},
                    {label: 'wrong_origin', opts: {covSession: '99999999999999'}, rev: '6'},
                    {label: 'fractional_num', rev: 5.5},
                    {label: 'fractional_str', rev: '5.0'},
                    {label: 'leading_zero', rev: '05'},
                    {label: 'hex_str', rev: '0x5'},
                    {label: 'empty_str', rev: ''},
                    {label: 'unsafe_int', rev: 9007199254740993},
                    {label: 'neg_int', rev: -1},
                    {label: 'bool_true', rev: true},
                    {label: 'null_rev', rev: null},
                ];
                let step = 0;
                const mgr = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: 1}),
                    current: () => true,
                    save: async () => {},
                    read: async () => {
                        reads += 1;
                        if (reads === 1) return makePayload('0', 'failed', 'failed');
                        if (reads === 2) return makePayload('0', 'complete', 'complete');
                        if (step < badCases.length) {
                            const bc = badCases[step++];
                            return makePayload(bc.rev, 'complete', 'complete', bc.opts);
                        }
                        return makePayload('0', 'complete', 'complete');
                    },
                    apply: (d) => {
                        applyLog.push({reads, rev: d.work_coverage ? d.work_coverage.revision : null});
                        return reads === 2 ? false : true;
                    },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: (e) => String(e && e.message || e),
                    notify: () => {},
                });
                await mgr.submit(); // initial "0" -> committed "0" (apply fail -> saved_view_failed, floor=0)
                const badResults = [];
                for (let i = 0; i < badCases.length; i++) {
                    const before = applyLog.length;
                    await mgr.refresh();
                    badResults.push({
                        label: badCases[i].label,
                        delta: applyLog.length - before,
                        phase: mgr.snapshot().phase,
                    });
                }
                await mgr.refresh(); // canonical string "0" >= 0 -> settles!
                return {badResults, finalPhase: mgr.snapshot().phase};
            }

            // 4. StaleStatusRead single retry on refresh + readCommittedAfter stale/contradictory block
            async function runStaleRetryAndAfterBlock() {
                // 4a. readCommittedAfter stale rev 1 < 2 -> 0 applyView calls on read 2, settles unknown
                let rA = 0, applyA = 0;
                const mgrA = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: 1}),
                    current: () => true,
                    save: async () => {},
                    read: async () => {
                        rA += 1;
                        return rA === 1
                            ? makePayload(2, 'failed', 'failed')
                            : makePayload(1, 'complete', 'complete');
                    },
                    apply: () => { applyA += 1; return true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: (e) => String(e && e.message || e),
                    notify: () => {},
                });
                await mgrA.submit();

                // 4b. refresh StaleStatusRead: single retry -> stale 3 (0 apply),
                //     double StaleStatusRead (0 apply), single retry -> valid 5 (settles)
                let rB = 0, applyB = 0;
                const staleErr = () => { const e = new Error('stale'); e.name = 'StaleStatusRead'; return e; };
                const seqB = [
                    () => makePayload(2, 'failed', 'failed'),
                    () => makePayload(5, 'complete', 'complete'),
                    () => { throw staleErr(); },
                    () => makePayload(3, 'complete', 'complete'),
                    () => { throw staleErr(); },
                    () => { throw staleErr(); },
                    () => { throw staleErr(); },
                    () => makePayload(5, 'complete', 'complete'),
                ];
                const mgrB = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: 1}),
                    current: () => true,
                    save: async () => {},
                    read: async () => seqB[rB++](),
                    apply: () => { applyB += 1; return rB === 2 ? false : true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: (e) => String(e && e.message || e),
                    notify: () => {},
                });
                await mgrB.submit(); // applyB === 2
                const bAfterSubmit = applyB;
                await mgrB.refresh(); // 1 StaleStatusRead -> rev 3 < 5 -> 0 apply
                const bAfterRetryStale3 = {applyDelta: applyB - bAfterSubmit, phase: mgrB.snapshot().phase};
                await mgrB.refresh(); // 2 StaleStatusRead -> stops after 1 retry -> 0 apply
                const bAfterDoubleStale = {applyDelta: applyB - bAfterSubmit, phase: mgrB.snapshot().phase};
                await mgrB.refresh(); // 1 StaleStatusRead -> rev 5 -> settles
                const bAfterRetryGood5 = {applyDelta: applyB - bAfterSubmit, phase: mgrB.snapshot().phase};
                return {
                    afterBlockPhase: mgrA.snapshot().phase, afterBlockApplies: applyA,
                    bAfterRetryStale3, bAfterDoubleStale, bAfterRetryGood5,
                };
            }

            // 5. Overlapping out-of-order reads (superseded rev 8 cannot raise floor above 5 or block rev 6),
            //    changed mount, and failed pending Save on refresh
            async function runOverlapMountAndSave() {
                let releaseRef1, releaseRef2;
                const gate1 = new Promise((r) => { releaseRef1 = r; });
                const gate2 = new Promise((r) => { releaseRef2 = r; });
                let reads = 0;
                const applyRevs = [];
                const toasts = [];
                let activeMount = 1;
                let failSave = false;
                const mgr = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: activeMount}),
                    current: (o) => o.session === sessionZid && o.mount === activeMount,
                    save: async () => { if (failSave) throw new Error('pending save rejected'); },
                    read: async () => {
                        reads += 1;
                        if (reads === 1) return makePayload(2, 'failed', 'failed');
                        if (reads === 2) return makePayload(5, 'complete', 'complete');
                        if (reads === 3) { await gate1; return makePayload(8, 'complete', 'complete'); }
                        if (reads === 4) { await gate2; return makePayload(6, 'complete', 'complete'); }
                        return makePayload(6, 'complete', 'complete');
                    },
                    apply: (d) => {
                        const rev = d.work_coverage ? d.work_coverage.revision : null;
                        applyRevs.push(rev);
                        return reads === 2 ? false : true;
                    },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: (e) => String(e && e.message || e),
                    notify: (m, k) => toasts.push({m, k}),
                });
                await mgr.submit(); // rev 2 -> 5 (apply fail, floor=5)
                // Failed pending Save stops refresh before read or apply
                failSave = true;
                const readsBeforeFailSave = reads;
                const appliesBeforeFailSave = applyRevs.length;
                await mgr.refresh();
                const saveFailDelta = {
                    reads: reads - readsBeforeFailSave,
                    applies: applyRevs.length - appliesBeforeFailSave,
                    phase: mgr.snapshot().phase,
                };
                failSave = false;
                // Overlap: start Refresh #1 (rev 8), then start Refresh #2 (rev 6)
                const p1 = mgr.refresh();
                while (reads < 3) await Promise.resolve();
                const p2 = mgr.refresh();
                while (reads < 4) await Promise.resolve();
                // Release superseded Refresh #1 (rev 8) FIRST: MUST be dropped (0 applies, floor stays 5!)
                releaseRef1();
                await p1;
                const afterSuperseded8 = {phase: mgr.snapshot().phase, applyRevs: applyRevs.slice()};
                // Release newer Refresh #2 (rev 6): MUST succeed!
                releaseRef2();
                await p2;
                const afterNewer6 = {phase: mgr.snapshot().phase, applyRevs: applyRevs.slice()};

                // Changed mount drops in-flight refresh cleanly
                let rM = 0, releaseM;
                const gateM = new Promise((r) => { releaseM = r; });
                let curM = 1, applyM = 0, notifyM = 0;
                const mgrM = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: curM}),
                    current: (o) => o.session === sessionZid && o.mount === curM,
                    save: async () => {},
                    read: async () => {
                        rM += 1;
                        if (rM === 1) return makePayload(2, 'failed', 'failed');
                        if (rM === 2) return makePayload(5, 'complete', 'complete');
                        await gateM;
                        return makePayload(6, 'complete', 'complete');
                    },
                    apply: () => { applyM += 1; return rM === 2 ? false : true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: (e) => String(e && e.message || e),
                    notify: () => { notifyM += 1; },
                });
                await mgrM.submit();
                const mBefore = {applyM, notifyM};
                const pM = mgrM.refresh();
                while (rM < 3) await Promise.resolve();
                curM = 2; // mount changed while refresh in flight!
                releaseM();
                await pM;
                const mountDelta = {apply: applyM - mBefore.applyM, notify: notifyM - mBefore.notifyM};
                return {saveFailDelta, afterSuperseded8, afterNewer6, mountDelta};
            }

            // 6. Unknown-phase informational refresh contract (contradictory coverage at rev >= floor repaints
            //    without advancing floor or upgrading) & mixed outcomes stay distinguishable after repaint
            async function runUnknownAndMixed() {
                let rU = 0;
                const uApplies = [];
                const uToasts = [];
                const uSeq = [
                    () => makePayload(2, 'failed', 'failed'),
                    () => makePayload(5, 'complete', 'complete', {
                        sentences: [{sentence_index: 1, state: 'complete'}, {sentence_index: 1, state: 'failed'}],
                    }),
                    // Refresh in unknown phase with contradictory coverage at rev 6 >= 2
                    // MUST repaint without raising floor
                    () => makePayload(6, 'complete', 'complete', {
                        sentences: [{sentence_index: 1, state: 'complete'}, {sentence_index: 1, state: 'failed'}],
                    }),
                    // Refresh at rev 3 >= 2 -> STILL passes because rev 6 did NOT raise floor!
                    () => makePayload(3, 'complete', 'complete'),
                    // Refresh at stale rev 1 < 2 -> BLOCKED (0 applyView calls!)
                    () => makePayload(1, 'complete', 'complete'),
                ];
                const mgrU = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: 1}),
                    current: () => true,
                    save: async () => {},
                    read: async () => uSeq[rU++](),
                    apply: (d) => { uApplies.push(d.work_coverage.revision); return true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: (e) => String(e && e.message || e),
                    notify: (m, k) => uToasts.push({m, k}),
                });
                await mgrU.submit(); // read 1 (rev 2, applied) -> read 2 (contradictory rev 5, NOT applied, unknown)
                const uAfterSubmit = {phase: mgrU.snapshot().phase, applies: uApplies.slice()};
                await mgrU.refresh(); // contradictory rev 6 -> repaints, stays unknown, floor stays 2
                const uAfterContra6 = {
                    phase: mgrU.snapshot().phase,
                    applies: uApplies.slice(),
                    lastToast: uToasts[uToasts.length - 1],
                };
                await mgrU.refresh(); // rev 3 >= 2 -> repaints, stays unknown
                const uAfterRev3 = {phase: mgrU.snapshot().phase, applies: uApplies.slice()};
                await mgrU.refresh(); // rev 1 < 2 -> blocked (0 apply)
                const uAfterStale1 = {phase: mgrU.snapshot().phase, applies: uApplies.slice()};

                // Mixed outcomes (text succeeded + words failed -> partial):
                // stale rev < floor blocked, valid rev repaints
                let rMix = 0;
                const mixApplies = [];
                const mixSeq = [
                    () => ({ok: true, data: {data: {
                        session_zid: sessionZid, stage: 'finished', translatedText: 'mix-2',
                        unresolved_work: {
                            text: {state: 'failed', sentence_indices: [1]},
                            lemmas: [{sentence_idx: 1, token_order: 0, target_lemma: 'bei', state: 'failed'}],
                        },
                        work_coverage: {
                            version: 1, available: true, truncated: false, session_zid: sessionZid, revision: 2,
                            sentences: [{sentence_index: 1, state: 'failed'}],
                            lemmas: [{sentence_idx: 1, token_order: 0, target_lemma: 'bei', state: 'failed'}],
                        },
                    }}}),
                    () => makePayload(3, 'failed', 'failed'),
                    () => makePayload(1, 'failed', 'failed'),
                    () => makePayload(3, 'failed', 'failed'),
                ];
                const mgrMix = window.UpdateOperation.create({
                    origin: () => ({session: sessionZid, mount: 1}),
                    current: () => true,
                    save: async () => {},
                    read: async () => mixSeq[rMix++](),
                    apply: (d) => { mixApplies.push(d.work_coverage.revision); return true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'failed', message: 'word err'}),
                    project: () => {},
                    error: (e) => String(e && e.message || e),
                    notify: () => {},
                });
                await mgrMix.submit();
                const mixAfterSubmit = mgrMix.snapshot().phase;
                await mgrMix.refresh(); // rev 1 < 2 -> blocked
                const mixAfterStale1 = {phase: mgrMix.snapshot().phase, applies: mixApplies.slice()};
                await mgrMix.refresh(); // rev 3 >= 2 -> repaints, stays partial
                const mixAfterRev3 = {phase: mgrMix.snapshot().phase, applies: mixApplies.slice()};
                return {
                    uAfterSubmit, uAfterContra6, uAfterRev3, uAfterStale1,
                    mixAfterSubmit, mixAfterStale1, mixAfterRev3,
                };
            }

            return {
                seq253False: await run253('false'),
                seq253Throw: await run253('throw'),
                seq59656False: await run59656('false'),
                seq59656Throw: await run59656('throw'),
                revFormats: await runRevFormats(),
                staleAndAfter: await runStaleRetryAndAfterBlock(),
                overlapMountSave: await runOverlapMountAndSave(),
                unknownAndMixed: await runUnknownAndMixed(),
            };
        }""",
        zid,
    )

    for mode_key in ("seq253False", "seq253Throw"):
        r253 = results[mode_key]
        assert r253["afterSubmit"]["phase"] == "saved_view_failed", (mode_key, r253)
        assert r253["afterRev3"]["phase"] == "saved_view_failed", (mode_key, r253)
        assert r253["rev3ApplyCount"] == 0, (mode_key, r253["applyLog"])
        assert all(t["k"] != "success" and "saved updates applied" not in t["m"] for t in r253["toastsAfterRev3"])
        assert r253["afterRev5"]["phase"] == "succeeded", (mode_key, r253)
        assert r253["afterSecondRev5"]["phase"] == "succeeded", (mode_key, r253)
        settled_toasts = [t for t in r253["toasts"] if "saved updates applied" in t["m"]]
        assert len(settled_toasts) == 1, (mode_key, r253["toasts"])
        assert r253["wordCalls"] == 1, (mode_key, r253)

    for mode_key in ("seq59656False", "seq59656Throw"):
        r59 = results[mode_key]
        assert r59["pSubmit"] == "saved_view_failed", (mode_key, r59)
        assert r59["pWrong9"] == "saved_view_failed", (mode_key, r59)
        assert r59["pFail6"] == "saved_view_failed", (mode_key, r59)
        assert r59["pStale5"] == "saved_view_failed", (mode_key, r59)
        assert r59["stale5ApplyDelta"] == 0, (mode_key, r59["applyLog"])
        assert r59["pFinal6"] == "succeeded", (mode_key, r59)
        assert r59["wordCalls"] == 1, (mode_key, r59)

    rf = results["revFormats"]
    for item in rf["badResults"]:
        assert item["delta"] == 0 and item["phase"] == "saved_view_failed", item
    assert rf["finalPhase"] == "succeeded", rf

    sa = results["staleAndAfter"]
    assert sa["afterBlockPhase"] == "unknown" and sa["afterBlockApplies"] == 1, sa
    assert sa["bAfterRetryStale3"] == {"applyDelta": 0, "phase": "saved_view_failed"}, sa
    assert sa["bAfterDoubleStale"] == {"applyDelta": 0, "phase": "saved_view_failed"}, sa
    assert sa["bAfterRetryGood5"] == {"applyDelta": 1, "phase": "succeeded"}, sa

    oms = results["overlapMountSave"]
    assert oms["saveFailDelta"] == {"reads": 0, "applies": 0, "phase": "saved_view_failed"}, oms
    assert oms["afterSuperseded8"] == {"phase": "saved_view_failed", "applyRevs": [2, 5]}, oms
    assert oms["afterNewer6"] == {"phase": "succeeded", "applyRevs": [2, 5, 6]}, oms
    assert oms["mountDelta"] == {"apply": 0, "notify": 0}, oms

    um = results["unknownAndMixed"]
    assert um["uAfterSubmit"] == {"phase": "unknown", "applies": [2]}, um
    assert um["uAfterContra6"]["phase"] == "unknown" and um["uAfterContra6"]["applies"] == [2, 6], um
    assert "View refreshed; recovery status is unchanged." in um["uAfterContra6"]["lastToast"]["m"], um
    assert um["uAfterRev3"] == {"phase": "unknown", "applies": [2, 6, 3]}, um
    assert um["uAfterStale1"] == {"phase": "unknown", "applies": [2, 6, 3]}, um
    assert um["mixAfterSubmit"] == "partial", um
    assert um["mixAfterStale1"] == {"phase": "partial", "applies": [2, 3]}, um
    assert um["mixAfterRev3"] == {"phase": "partial", "applies": [2, 3, 3]}, um


@pytest.mark.parametrize("trigger_mode", ["button", "f5"])
def test_e2e_08_step723_phase7_a8_live_browser_update_and_f5_controls(
    e2e_world: E2EWorld,
    e2e_page,
    trigger_mode: str,
) -> None:
    """Step 7.23 Phase 7 (Tasks 7.1, 7.3 / A8): Live Update & F5 HTTP replay with exact applyView counts & geometry."""
    zid = f"202612260608{'32' if trigger_mode == 'button' else '33'}"
    _seed_beim_session_for_f9(e2e_world, zid)
    with e2e_world.adapter.db.get_connection() as conn:
        conn.execute(
            "UPDATE words SET word_destination = '[FAILED]', word_provenance = NULL "
            "WHERE session_zid = ? AND sentence_index = 1 AND token_order = 0 AND lemma = 'bei';",
            (zid,),
        )
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    status_region = e2e_page.get_by_role("status", name="Update status", exact=True)

    measure_js = """() => ['#source-container', '#translation-container', '#lemma-table', '#kw-action-toolbar'].map(
        sel => {
            const el = document.querySelector(sel);
            const b = el.getBoundingClientRect();
            return [b.x, b.y, b.width, b.height];
        }
    )"""
    geom_before = e2e_page.evaluate(measure_js)

    # Instrument real window.receiveUpdate to track exact applyView calls per revision and simulate
    # BOTH return-false and throw projection failures across button & f5 trigger modes.
    fail_rev5_mode = "false" if trigger_mode == "button" else "throw"
    fail_rev6_mode = "throw" if trigger_mode == "button" else "false"
    e2e_page.evaluate(
        """([mode5, mode6]) => {
            window.__origReceiveA8 = window.receiveUpdate;
            window.__a8ApplyCalls = [];
            window.__a8FailRev6Once = true;
            window.__a8FailRev5Once = true;
            window.receiveUpdate = function(data) {
                const rev = data && data.work_coverage ? data.work_coverage.revision : null;
                window.__a8ApplyCalls.push(rev);
                if (rev === 5 && window.__a8FailRev5Once) {
                    window.__a8FailRev5Once = false;
                    if (mode5 === 'false') return false;
                    throw new Error('Live DOM projection threw at rev 5');
                }
                if (rev === 6 && window.__a8FailRev6Once) {
                    window.__a8FailRev6Once = false;
                    if (mode6 === 'false') return false;
                    throw new Error('Live DOM projection threw at rev 6');
                }
                return window.__origReceiveA8.call(this, data);
            };
        }""",
        [fail_rev5_mode, fail_rev6_mode],
    )

    reword_calls: list[dict] = []
    committed_status_calls: list[int] = []
    # Sequence of committed /session/status?committed=1 responses:
    # 1: rev 2 (initial read, failed 'bei')
    # 2: rev 5 (post-recovery committed read, complete 'bei'; applyView fails -> saved_view_failed, floor=5)
    # 3: rev 3 (stale refresh with complete 'bei' -> MUST have 0 applyView calls!)
    # 4: rev 9 (wrong-lemma 'der' only -> floor MUST stay 5)
    # 5: rev 6 (valid complete 'bei', second applyView failure -> floor advances to 6!)
    # 6: rev 5 (stale refresh < floor 6 -> MUST have 0 applyView calls!)
    # 7: rev 6 (valid complete 'bei', applyView succeeds -> settles ONCE!)
    plan = [
        {"rev": 2, "mode": "initial"},
        {"rev": 5, "mode": "complete"},
        {"rev": 3, "mode": "complete"},
        {"rev": 9, "mode": "wrong_lemma"},
        {"rev": 6, "mode": "complete"},
        {"rev": 5, "mode": "complete"},
        {"rev": 6, "mode": "complete"},
    ]

    def _route_status(route) -> None:
        if "committed=1" not in route.request.url:
            route.continue_()
            return
        idx = len(committed_status_calls)
        committed_status_calls.append(idx)
        resp = route.fetch()
        body = resp.json()
        if idx < len(plan):
            step = plan[idx]
            cov = body["data"]["work_coverage"]
            cov["revision"] = step["rev"]
            if step["mode"] == "wrong_lemma":
                body["data"]["unresolved_work"] = {"text": {"state": "complete", "sentence_indices": []}, "lemmas": []}
                cov["lemmas"] = [{"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"}]
        route.fulfill(response=resp, json=body)

    e2e_page.route("**/session/reword", lambda r: (reword_calls.append(r.request.post_data_json or {}), r.continue_()))
    e2e_page.route("**/session/status?*", _route_status)
    try:
        # 1. Trigger Update (button or F5): rev 2 -> real Re-word -> rev 5 (projection fails -> saved_view_failed)
        _trigger_update(e2e_page, trigger_mode)
        expect(status_region).to_be_visible()
        expect(status_region).to_have_attribute("data-update-phase", "saved_view_failed")
        expect(e2e_page.locator("#kw-btn-update")).to_be_disabled()
        assert len(reword_calls) == 1
        assert len(committed_status_calls) == 2
        assert e2e_page.locator(".kw-toast-success", has_text="Session updated").count() == 0

        # 2. Press F5 while #kw-btn-update is disabled in saved_view_failed -> 0 extra reword/status, stays locked
        e2e_page.keyboard.press("F5")
        expect(status_region).to_be_visible()
        expect(status_region).to_have_attribute("data-update-phase", "saved_view_failed")
        assert len(reword_calls) == 1
        assert len(committed_status_calls) == 2

        # 3. Dismiss status banner, then press F5 -> re-projects retained saved_view_failed without rerunning recovery
        status_region.get_by_role("button", name="Dismiss", exact=True).click()
        expect(status_region).to_be_hidden()
        e2e_page.keyboard.press("F5")
        expect(status_region).to_be_visible()
        expect(status_region).to_have_attribute("data-update-phase", "saved_view_failed")
        assert len(reword_calls) == 1
        assert len(committed_status_calls) == 2

        # 4. Refresh view receives stale rev 3 (complete 'bei') -> 0 applyView calls for rev 3, stays saved_view_failed
        _expire_toasts(e2e_page)
        refresh_btn = status_region.get_by_role("button", name="Refresh view", exact=True)
        refresh_btn.click()
        expect(e2e_page.locator(".kw-toast-error").last).to_contain_text("View refresh failed")
        expect(status_region).to_have_attribute("data-update-phase", "saved_view_failed")
        expect(e2e_page.locator("#kw-btn-update")).to_be_disabled()
        calls_after_3 = e2e_page.evaluate("() => window.__a8ApplyCalls.slice()")
        assert 3 not in calls_after_3, calls_after_3
        assert len(reword_calls) == 1

        # 5. Refresh view receives wrong-lemma 'der' at rev 9 -> stays saved_view_failed, floor stays 5
        _expire_toasts(e2e_page)
        refresh_btn.click()
        expect(e2e_page.locator(".kw-toast-info").last).to_contain_text("recovery status is unchanged")
        expect(status_region).to_have_attribute("data-update-phase", "saved_view_failed")
        assert len(reword_calls) == 1

        # 6. Refresh view receives valid 'bei' at rev 6 with second projection failure -> raises floor to 6!
        _expire_toasts(e2e_page)
        refresh_btn.click()
        expect(e2e_page.locator(".kw-toast-error").last).to_contain_text("View refresh failed")
        expect(status_region).to_have_attribute("data-update-phase", "saved_view_failed")
        assert len(reword_calls) == 1

        # 7. Refresh view receives stale rev 5 (< floor 6) -> 0 applyView calls for this stale rev 5!
        _expire_toasts(e2e_page)
        rev5_before = e2e_page.evaluate("() => window.__a8ApplyCalls.filter(r => r === 5).length")
        refresh_btn.click()
        expect(e2e_page.locator(".kw-toast-error").last).to_contain_text("View refresh failed")
        expect(status_region).to_have_attribute("data-update-phase", "saved_view_failed")
        rev5_after = e2e_page.evaluate("() => window.__a8ApplyCalls.filter(r => r === 5).length")
        assert rev5_after == rev5_before, (rev5_before, rev5_after)
        assert len(reword_calls) == 1

        # 8. Pending inline edit + Refresh view receives valid rev 6 -> saves edit first, settles ONCE!
        save_order: list[str] = []
        e2e_page.route("**/session/save", lambda r: (save_order.append("save"), r.continue_()))
        try:
            haus_trans = e2e_page.locator('[data-testid="kw-lemma-row"]').filter(
                has=e2e_page.locator('[data-testid="kw-cell-lemma"]', has_text="Haus")
            ).first.get_by_test_id("kw-cell-translation")
            haus_trans.dblclick()
            editor = e2e_page.get_by_test_id("kw-cell-editor")
            editor.fill(f"a8-pending-{trigger_mode}")
            e2e_page.keyboard.press("Enter")
            assert e2e_page.evaluate("() => window.isDirty()") is True

            _expire_toasts(e2e_page)
            refresh_btn.click()
            expect(e2e_page.locator(".kw-toast-info").last).to_contain_text("saved updates applied")
            expect(e2e_page.get_by_test_id("kw-update-status")).to_have_attribute("data-update-phase", "succeeded")
            expect(e2e_page.get_by_test_id("kw-update-status")).to_be_hidden()
            expect(e2e_page.locator("#kw-btn-update")).to_be_enabled()
            assert save_order == ["save"]
            assert len(reword_calls) == 1
        finally:
            e2e_page.unroute("**/session/save")

        assert any(
            w["lemma"] == "Haus" and w["word_destination"] == f"a8-pending-{trigger_mode}"
            for w in e2e_world.get_words(zid)
        )

        # 9. Explicit Reload button flushes pending saves and triggers onSessionReload cleanly
        e2e_page.evaluate(
            "() => { window.__a8Reloads = 0; window.onSessionReload = () => { window.__a8Reloads += 1; }; "
            "const btn = document.getElementById('kw-update-reload'); if (btn) btn.click(); }"
        )
        e2e_page.wait_for_function("() => window.__a8Reloads === 1")

        # 10. Layout geometry stayed invariant across all Update/F5/Refresh transitions
        geom_after = e2e_page.evaluate(measure_js)
        for before_box, after_box in zip(geom_before, geom_after):
            for bv, av in zip(before_box, after_box):
                assert abs(av - bv) < 0.5, (geom_before, geom_after)
    finally:
        e2e_page.unroute("**/session/status?*", _route_status)
        e2e_page.unroute("**/session/reword")
        e2e_page.evaluate("() => { if (window.__origReceiveA8) window.receiveUpdate = window.__origReceiveA8; }")


def test_e2e_08_step723_phase8a_code1_proof_failure_and_companion_partial_ui(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Phase 8A (CODE-1, SPEC-W3): Proof-failure partial UI never says Anki import outcome unknown."""
    zid = e2e_world.seed_two_sentence_session("20261226210801")
    e2e_world.open_desk(e2e_page, zid)

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0.click()
    expect(row0).to_have_attribute("data-selected", "1")

    proof_hint = f"Published '{zid}-sample.de.tsv' could not record ownership proof; inspect before retry."
    proof_skipped_body = {
        "status": "error",
        "error_code": "DESK_FAILED",
        "message": f"Export published to '{zid}-sample.de.tsv', but recording ownership proof failed.",
        "details": {
            "published_artifact": f"{zid}-sample.de.tsv",
            "proof_failed": True,
            "reconciliation": proof_hint,
            "export_effects": {
                "prepared": True,
                "favorites_saved": True,
                "published_artifact": f"{zid}-sample.de.tsv",
                "source_selection_state": "skipped",
                "import_state": "not_requested",
                "proof_failed": True,
                "reconciliation": proof_hint,
            },
        },
    }
    proof_rolled_back_body = {
        "status": "error",
        "error_code": "DESK_FAILED",
        "message": f"Export published to '{zid}-sample.de.tsv', but recording ownership proof failed.",
        "details": {
            "published_artifact": f"{zid}-sample.de.tsv",
            "proof_failed": True,
            "reconciliation": proof_hint,
            "export_effects": {
                "prepared": True,
                "favorites_saved": True,
                "published_artifact": f"{zid}-sample.de.tsv",
                "source_selection_state": "failed",
                "import_state": "not_requested",
                "proof_failed": True,
                "reconciliation": proof_hint,
            },
        },
    }

    # 1. Main Desk export.js: proof failure (skipped & rolled-back) NEVER says "Anki import outcome unknown"
    for idx_case, payload in enumerate((proof_skipped_body, proof_rolled_back_body)):
        body_json = json.dumps(payload)

        def _make_route(raw_body: str):
            def _handler(route) -> None:
                route.fulfill(status=500, content_type="application/json", body=raw_body)
            return _handler

        route_pf = _make_route(body_json)
        e2e_page.route("**/session/export", route_pf)
        try:
            if idx_case == 0:
                e2e_page.get_by_test_id("kw-btn-export").click()
            else:
                e2e_page.get_by_test_id("kw-export-resend").click()
            banner = e2e_page.get_by_test_id("kw-export-status")
            expect(banner).to_be_visible()
            txt = banner.inner_text()
            assert "Anki import outcome unknown" not in txt, (idx_case, txt)
            assert "ownership proof" in txt.lower() and "not started" in txt.lower(), (idx_case, txt)
            if idx_case == 1:
                assert "rolled back" in txt.lower(), txt
        finally:
            e2e_page.unroute("**/session/export", route_pf)

    # 2. GoldenDict compact article.js: proof failure NEVER says "Anki import outcome unknown"
    e2e_page.goto(e2e_world.dict_url(zid, theme="compact"), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")
    first_cb = e2e_page.get_by_test_id("kw-dict-tag-checkbox").first
    if not first_cb.is_checked():
        with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
            first_cb.click()

    for idx_case, payload in enumerate((proof_skipped_body, proof_rolled_back_body)):
        art_body_json = json.dumps(payload)

        def _make_art_route(raw_body: str):
            def _handler(route) -> None:
                route.fulfill(status=500, content_type="application/json", body=raw_body)
            return _handler

        route_art_pf = _make_art_route(art_body_json)
        e2e_page.route("**/api/v1/export", route_art_pf)
        try:
            e2e_page.get_by_test_id("kw-dict-export-btn").click()
            art_status = e2e_page.get_by_test_id("kw-dict-status")
            expect(art_status).to_contain_text("ownership proof")
            art_txt = art_status.inner_text()
            assert "Anki import outcome unknown" not in art_txt, (idx_case, art_txt)
            assert "not started" in art_txt.lower(), (idx_case, art_txt)
        finally:
            e2e_page.unroute("**/api/v1/export", route_art_pf)


def _f18_read_all_tsv_rows(favorites_dir) -> list[tuple[str, str]]:
    import csv

    rows: list[tuple[str, str]] = []
    for path in sorted(favorites_dir.rglob("*.tsv")):
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for item in csv.DictReader(stream, delimiter="\t"):
                rows.append((item.get("WordSource", ""), item.get("WordDestination", "")))
    return rows


def _f18_snapshot_favorites(favorites_dir) -> dict[str, bytes]:
    return {str(p.relative_to(favorites_dir)): p.read_bytes() for p in sorted(favorites_dir.rglob("*.tsv"))}


def _f18_rename_beim_pair(page, edit_cell_fn) -> None:
    for idx, new_lemma in ((0, "neben"), (1, "bei")):
        edit_cell_fn(page, "kw-cell-lemma", new_lemma, row_index=idx)
        assert page.evaluate("window.onSaveClick(false)") is True


def test_save_admission_f18_ui_name_reuse_first_export_and_resend_rejected(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F18 UI RED: Stale first Export and 1/2-window Resend after name reuse reject before selection/TSV/importer."""
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import _edit_cell_and_enter, _sorted_words

    # Case 1: Two-window stale first export after bei -> neben, der -> bei
    zid1 = "20261228151301"
    _seed_beim_session_for_f9(e2e_world, zid1)
    e2e_world.open_desk(e2e_page, zid1, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)

    fav_before_1 = _f18_snapshot_favorites(e2e_world.favorites_dir)
    page_b = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_b, zid1, wait_sse=True)
        _f18_rename_beim_pair(page_b, _edit_cell_and_enter)
        sel_before_1 = [(w["id"], w["lemma"], w["selected"]) for w in _sorted_words(e2e_world, zid1)]
        assert sel_before_1[:2] == [(sel_before_1[0][0], "neben", 1), (sel_before_1[1][0], "bei", 0)]

        with e2e_page.expect_response(lambda r: "/session/export" in r.url) as reply1:
            e2e_page.get_by_test_id("kw-btn-export").click()
        assert reply1.value.status in (400, 409), (reply1.value.status, reply1.value.text())
        assert [(w["id"], w["lemma"], w["selected"]) for w in _sorted_words(e2e_world, zid1)] == sel_before_1
        assert _f18_snapshot_favorites(e2e_world.favorites_dir) == fav_before_1
        assert not any(dst == "art" for _, dst in _f18_read_all_tsv_rows(e2e_world.favorites_dir))
    finally:
        page_b.close()

    # Case 2: Single-window explicit Resend after 502 + name reuse
    zid2 = "20261228151302"
    _seed_beim_session_for_f9(e2e_world, zid2)
    e2e_world.open_desk(e2e_page, zid2, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)

    def _fail_502(route) -> None:
        route.fulfill(status=502, content_type="text/plain", body="gateway error")

    e2e_page.route("**/session/export", _fail_502)
    try:
        e2e_page.get_by_test_id("kw-btn-export").click()
        resend_btn = e2e_page.get_by_test_id("kw-export-resend")
        expect(resend_btn).to_be_visible()
    finally:
        e2e_page.unroute("**/session/export", _fail_502)

    _f18_rename_beim_pair(e2e_page, _edit_cell_and_enter)
    sel_before_2 = [(w["id"], w["lemma"], w["selected"]) for w in _sorted_words(e2e_world, zid2)]
    fav_before_2 = _f18_snapshot_favorites(e2e_world.favorites_dir)
    with e2e_page.expect_response(lambda r: "/session/export" in r.url) as reply2:
        e2e_page.get_by_test_id("kw-export-resend").click()
    assert reply2.value.status in (400, 409), (reply2.value.status, reply2.value.text())
    assert [(w["id"], w["lemma"], w["selected"]) for w in _sorted_words(e2e_world, zid2)] == sel_before_2
    assert _f18_snapshot_favorites(e2e_world.favorites_dir) == fav_before_2

    # Case 3: Two-window explicit Resend after 502 + name reuse in Window B
    zid3 = "20261228151303"
    _seed_beim_session_for_f9(e2e_world, zid3)
    e2e_world.open_desk(e2e_page, zid3, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)

    e2e_page.route("**/session/export", _fail_502)
    try:
        e2e_page.get_by_test_id("kw-btn-export").click()
        expect(e2e_page.get_by_test_id("kw-export-resend")).to_be_visible()
    finally:
        e2e_page.unroute("**/session/export", _fail_502)

    page_c = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_c, zid3, wait_sse=True)
        _f18_rename_beim_pair(page_c, _edit_cell_and_enter)
        sel_before_3 = [(w["id"], w["lemma"], w["selected"]) for w in _sorted_words(e2e_world, zid3)]
        fav_before_3 = _f18_snapshot_favorites(e2e_world.favorites_dir)
        with e2e_page.expect_response(lambda r: "/session/export" in r.url) as reply3:
            e2e_page.get_by_test_id("kw-export-resend").click()
        assert reply3.value.status in (400, 409), (reply3.value.status, reply3.value.text())
        assert [(w["id"], w["lemma"], w["selected"]) for w in _sorted_words(e2e_world, zid3)] == sel_before_3
        assert _f18_snapshot_favorites(e2e_world.favorites_dir) == fav_before_3
    finally:
        page_c.close()


def test_save_admission_f18_ui_presave_selection_drift_stops_and_preserves_choices(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F18 UI RED: Replacing or adding selection while Export waits for Save stops export and retains newer choices."""
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import (
        _edit_cell_and_enter,
        _sorted_words,
        _wait_for_held_route,
        _wait_save_idle,
    )

    # Case 1 (export_wait): Replace bei with der while Export waits for preflight Save reply
    zid1 = "20261228151304"
    _seed_beim_session_for_f9(e2e_world, zid1)
    e2e_world.open_desk(e2e_page, zid1, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    tr1 = e2e_page.get_by_test_id("kw-lemma-row")
    tr1.nth(0).click()
    e2e_world.flush_pending_saves(e2e_page)
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "edited-pri", row_index=0)

    held1: list = []
    export_reqs_1: list[dict] = []

    def _hold_first_1(route) -> None:
        if not held1:
            held1.append(route)
        else:
            route.continue_()

    e2e_page.route("**/session/save", _hold_first_1)
    e2e_page.on(
        "request",
        lambda req: export_reqs_1.append(req.post_data_json or {})
        if req.method == "POST" and "/session/export" in req.url
        else None,
    )
    try:
        e2e_page.get_by_test_id("kw-btn-export").click()
        _wait_for_held_route(e2e_page, held1, 1)
        resp1 = held1[0].fetch()
        assert resp1.status == 200
        # User replaces selection bei -> der before Save reply finishes
        tr1.nth(0).click()
        tr1.nth(1).click()
        held1[0].fulfill(response=resp1)
        _wait_save_idle(e2e_page)
        e2e_page.wait_for_function("() => !document.getElementById('kw-btn-export').disabled")
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    finally:
        e2e_page.unroute("**/session/save")

    assert _sorted_words(e2e_world, zid1)[0]["word_destination"] == "edited-pri"
    assert export_reqs_1 == [], f"F18 drift: Export dispatched despite selection replacement: {export_reqs_1}"
    assert _f18_read_all_tsv_rows(e2e_world.favorites_dir) == [], (
        f"F18 drift: TSV written after selection replacement: {_f18_read_all_tsv_rows(e2e_world.favorites_dir)}"
    )
    # User's newer checkbox choices remain intact (bei deselected, der selected) for a fresh export
    expect(tr1.nth(0)).to_have_attribute("data-selected", "0")
    expect(tr1.nth(1)).to_have_attribute("data-selected", "1")

    # Case 2 (exportplus): Add Haus to bei while Export waits for preflight Save reply
    zid2 = "20261228151305"
    _seed_beim_session_for_f9(e2e_world, zid2)
    e2e_world.open_desk(e2e_page, zid2, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    tr2 = e2e_page.get_by_test_id("kw-lemma-row")
    tr2.nth(0).click()
    e2e_world.flush_pending_saves(e2e_page)
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "first-edit", row_index=0)

    held2: list = []
    export_reqs_2: list[dict] = []

    def _hold_first_2(route) -> None:
        if not held2:
            held2.append(route)
        else:
            route.continue_()

    e2e_page.route("**/session/save", _hold_first_2)
    e2e_page.on(
        "request",
        lambda req: export_reqs_2.append(req.post_data_json or {})
        if req.method == "POST" and "/session/export" in req.url
        else None,
    )
    try:
        e2e_page.get_by_test_id("kw-btn-export").click()
        _wait_for_held_route(e2e_page, held2, 1)
        resp2 = held2[0].fetch()
        assert resp2.status == 200
        # User adds Haus (row 2) before Save reply finishes
        tr2.nth(2).click()
        held2[0].fulfill(response=resp2)
        _wait_save_idle(e2e_page)
        e2e_page.wait_for_function("() => !document.getElementById('kw-btn-export').disabled")
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    finally:
        e2e_page.unroute("**/session/save")

    assert _sorted_words(e2e_world, zid2)[0]["word_destination"] == "first-edit"
    assert export_reqs_2 == [], f"F18 drift: Export dispatched despite added Haus: {export_reqs_2}"
    assert _f18_read_all_tsv_rows(e2e_world.favorites_dir) == []
    expect(tr2.nth(2)).to_have_attribute("data-selected", "1")


def test_save_admission_f18_ui_valid_export_resend_rename_and_post_delete_controls(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F18 UI controls: unchanged edit+Export, proven rename to neben/pri, valid Resend, & post-delete Baum export."""
    import csv
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import _edit_cell_and_enter, _wait_for_held_route

    def _tsv_rows_for_zid(zid_val: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for path in sorted(e2e_world.favorites_dir.rglob(f"{zid_val}*.tsv")):
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for item in csv.DictReader(stream, delimiter="\t"):
                    out.append((item.get("WordSource", ""), item.get("WordDestination", "")))
        return out

    # Control 1 (control_export): Unchanged selection with pending edit during held Save exports [('bei', 'edited-pri')]
    zid1 = "20261228151306"
    _seed_beim_session_for_f9(e2e_world, zid1)
    e2e_world.open_desk(e2e_page, zid1, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").nth(0).click()
    e2e_world.flush_pending_saves(e2e_page)
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "edited-pri", row_index=0)

    held: list = []
    e2e_page.route(
        "**/session/save",
        lambda route: held.append(route) if not held else route.continue_(),
    )
    try:
        e2e_page.get_by_test_id("kw-btn-export").click()
        _wait_for_held_route(e2e_page, held, 1)
        resp_s = held[0].fetch()
        assert resp_s.status == 200
        with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
            held[0].fulfill(response=resp_s)
    finally:
        e2e_page.unroute("**/session/save")
    assert _tsv_rows_for_zid(zid1) == [("bei", "edited-pri")]

    # Control 2 (expnormal): Proven local rename bei -> neben during Export yields [('neben', 'pri')] and no 'art'
    zid2 = "20261228151307"
    _seed_beim_session_for_f9(e2e_world, zid2)
    e2e_world.open_desk(e2e_page, zid2, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").nth(0).click()
    e2e_world.flush_pending_saves(e2e_page)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "neben", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-export").click()
    assert _tsv_rows_for_zid(zid2) == [("neben", "pri")]

    # Control 3: Explicit Resend with unchanged valid targets exports exact row once
    zid3 = "20261228151308"
    _seed_beim_session_for_f9(e2e_world, zid3)
    e2e_world.open_desk(e2e_page, zid3, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").nth(0).click()
    e2e_world.flush_pending_saves(e2e_page)
    e2e_page.route(
        "**/session/export",
        lambda route: route.fulfill(status=502, content_type="text/plain", body="gateway error"),
    )
    try:
        e2e_page.get_by_test_id("kw-btn-export").click()
        resend3 = e2e_page.get_by_test_id("kw-export-resend")
        expect(resend3).to_be_visible()
    finally:
        e2e_page.unroute("**/session/export")
    with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
        resend3.click()
    assert _tsv_rows_for_zid(zid3) == [("bei", "pri")]

    # Control 4 (afterdelexport): Delete Haus, Save (no reload), select Baum, Export -> [('Baum', 'Baum-original')]
    zid4 = "20261228151309"
    rows_3 = [
        ["0", v, v, v, f"{v}-original", "", "", "n.", "n", str(i), f"{v}.", f"{v} sentence.", "0"]
        for i, v in enumerate(["Haus", "Baum", "Kind"], 1)
    ]
    e2e_world.seed_session(zid4, "Haus.\nBaum.\nKind.", rows_3)
    e2e_world.open_desk(e2e_page, zid4, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_page.get_by_test_id("kw-btn-delete").click()
    assert e2e_page.evaluate("window.onSaveClick(false)") is True
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Baum")
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)
    with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-export").click()
    assert _tsv_rows_for_zid(zid4) == [("Baum", "Baum-original")]
