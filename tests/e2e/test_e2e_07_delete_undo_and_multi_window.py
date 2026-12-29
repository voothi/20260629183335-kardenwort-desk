"""E2E-07 (UC-07): Row deletion, deterministic Undo, and independent multi-window active-card reloads."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _is_delete_delta(deltas: list[dict], *, sentence_idx: int, deleted: bool) -> bool:
    return any(
        d.get("column") == "_delete"
        and d.get("value") is deleted
        and str(d.get("sentence_idx")) == str(sentence_idx)
        for d in deltas
    )


@pytest.mark.smoke
def test_e2e_07_smoke_delete_save_undo_restores_row_and_selection(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-07 golden path: delete selected row -> Save -> Ctrl+Z Undo -> Save -> survives reload."""
    zid = e2e_world.seed_two_sentence_session("20261215060701")
    e2e_world.open_desk(e2e_page, zid)

    haus_token = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first
    haus_token.click()
    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    expect(row0).to_have_attribute("data-selected", "1")
    e2e_world.flush_pending_saves(e2e_page)

    pre_words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [(w["sentence_index"], w["lemma"], w["selected"], w["word_destination"]) for w in pre_words] == [
        (1, "Haus", 1, "дом"),
        (2, "Baum", 0, "дерево"),
    ]

    e2e_page.get_by_test_id("kw-btn-delete").click()
    expect(row0).to_be_hidden()
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    expect(save_btn).to_be_enabled()

    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid,
        delta_predicate=lambda ds: _is_delete_delta(ds, sentence_idx=1, deleted=True),
        delta_label="delete Haus",
    ) as del_obs:
        save_btn.click()
    assert del_obs.matching_count == 1
    assert del_obs.total_save_count == 1
    assert del_obs.save_request_id
    expect(save_btn).to_be_disabled()
    after_del = e2e_world.get_words(zid)
    assert [(w["sentence_index"], w["lemma"], w["selected"], w["word_destination"]) for w in after_del] == [
        (2, "Baum", 0, "дерево"),
    ]

    # Ctrl+Z restores deleted row cleanly; saving persists restoration and selected membership to SQLite.
    e2e_page.keyboard.press("Control+z")
    expect(row0).to_be_visible()
    expect(row0).to_have_attribute("data-selected", "1")
    expect(save_btn).to_be_enabled()
    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid,
        delta_predicate=lambda ds: _is_delete_delta(ds, sentence_idx=1, deleted=False),
        delta_label="undo delete Haus",
    ) as undo_obs:
        save_btn.click()
    assert undo_obs.matching_count == 1
    assert undo_obs.total_save_count == 1
    assert undo_obs.save_request_id
    assert undo_obs.save_request_id != del_obs.save_request_id
    expect(save_btn).to_be_disabled()

    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [(w["sentence_index"], w["lemma"], w["selected"], w["word_destination"]) for w in words] == [
        (1, "Haus", 1, "дом"),
        (2, "Baum", 0, "дерево"),
    ]

    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Haus")
    reloaded_haus = e2e_page.locator('[data-testid="kw-lemma-row"]', has_text="Haus").first
    expect(reloaded_haus).to_have_attribute("data-selected", "1")
    expect(reloaded_haus.get_by_test_id("kw-cell-translation")).to_have_text("дом")

    with e2e_world.expect_client_view_commit(
        e2e_page, session_zid=zid, expected_active_card=3, forbid_edit_save=True
    ):
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
    reloaded_baum = e2e_page.locator('[data-testid="kw-lemma-row"]', has_text="Baum").first
    expect(reloaded_baum).to_have_attribute("data-selected", "0")
    expect(reloaded_baum.get_by_test_id("kw-cell-translation")).to_have_text("дерево")

    words_after_reload = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [(w["sentence_index"], w["lemma"], w["selected"], w["word_destination"]) for w in words_after_reload] == [
        (1, "Haus", 1, "дом"),
        (2, "Baum", 0, "дерево"),
    ]


def test_e2e_07_two_independent_windows_preserve_separate_active_tabs_across_reloads(
    e2e_world: E2EWorld,
) -> None:
    """Two independent browser windows maintain separate active cards across cold reloads."""
    zid = e2e_world.seed_two_sentence_session("20261215060702")
    _, win1, _ = e2e_world.open_window()
    _, win2, _ = e2e_world.open_window()

    e2e_world.open_desk(win1, zid)
    e2e_world.open_desk(win2, zid)

    # Window 1 focuses Overview (seq 1); Window 2 focuses Sentence 2 (seq 3) with zero edit saves.
    with e2e_world.expect_client_view_commit(
        win1, session_zid=zid, expected_active_card=1, forbid_edit_save=True
    ) as view1:
        win1.get_by_test_id("kw-tab-chip-1").click()
    expect(win1.get_by_test_id("kw-tab-chip-1")).to_have_attribute("aria-selected", "true")

    with e2e_world.expect_client_view_commit(
        win2, session_zid=zid, expected_active_card=3, forbid_edit_save=True
    ) as view2:
        win2.get_by_test_id("kw-tab-chip-3").click()
    expect(win2.get_by_test_id("kw-tab-chip-3")).to_have_attribute("aria-selected", "true")

    assert view1.client_id and view2.client_id and view1.client_id != view2.client_id
    assert view1.edit_save_count == 0
    assert view2.edit_save_count == 0

    e2e_world.reload_desk(win1)
    e2e_world.reload_desk(win2)

    expect(win1.get_by_test_id("kw-tab-chip-1")).to_have_attribute("aria-selected", "true")
    expect(win2.get_by_test_id("kw-tab-chip-3")).to_have_attribute("aria-selected", "true")


def test_e2e_07_persistence_barriers_detect_missing_api_held_save_faults_and_bad_view(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Negative controls: persistence barriers reject missing API, held save, wrong delta, faults and bad view."""
    zid = e2e_world.seed_two_sentence_session("20261215060703")
    e2e_world.open_desk(e2e_page, zid)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")

    # 1. Missing flush API fails explicitly instead of silently resolving.
    e2e_page.evaluate(
        "() => { window.__savedFlush = window.flushPendingSaves; delete window.flushPendingSaves; }"
    )
    try:
        with pytest.raises(Exception, match="Missing required window.flushPendingSaves API"):
            e2e_world.flush_pending_saves(e2e_page, timeout_ms=1000)
    finally:
        e2e_page.evaluate("() => { window.flushPendingSaves = window.__savedFlush; delete window.__savedFlush; }")

    # 2. Held real controller save stays pending even while /api/v1/health completes, fails on deadline,
    # and settles cleanly once the held transport route is released.
    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    e2e_world.flush_pending_saves(e2e_page)
    e2e_page.get_by_test_id("kw-btn-delete").click()
    expect(row0).to_be_hidden()

    held_routes = []
    e2e_page.route("**/session/save", lambda route: held_routes.append(route))
    try:
        with pytest.raises(AssertionError, match="delete Haus"):
            with e2e_world.expect_explicit_save(
                e2e_page,
                session_zid=zid,
                delta_predicate=lambda ds: _is_delete_delta(ds, sentence_idx=1, deleted=True),
                delta_label="delete Haus",
                timeout_ms=600,
            ):
                save_btn.click()
                health_status = e2e_page.evaluate("() => fetch('/api/v1/health').then(r => r.status)")
                assert health_status == 200
        assert len(held_routes) == 1
        assert e2e_page.evaluate("() => window.isDirty()") is True
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            held_routes.pop().continue_()
        e2e_page.wait_for_function("() => window.isDirty() === false")
    finally:
        e2e_page.unroute("**/session/save")

    # Undo back so row0 is present for the remaining fault controls.
    e2e_page.keyboard.press("Control+z")
    expect(row0).to_be_visible()
    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid,
        delta_predicate=lambda ds: _is_delete_delta(ds, sentence_idx=1, deleted=False),
        delta_label="restore Haus",
    ):
        save_btn.click()

    # 3. Wrong delta predicate fails explicitly without leaking edited text payload.
    secret_payload = "SENSITIVE_PRIVATE_EDIT_42"
    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    editor.fill(secret_payload)
    e2e_page.keyboard.press("Enter")
    expect(save_btn).to_be_enabled()
    with pytest.raises(AssertionError) as wrong_err:
        with e2e_world.expect_explicit_save(
            e2e_page,
            session_zid=zid,
            delta_predicate=lambda ds: _is_delete_delta(ds, sentence_idx=99, deleted=True),
            delta_label="wrong sentence 99 delete",
            timeout_ms=600,
        ):
            save_btn.click()
    assert "wrong sentence 99 delete" in str(wrong_err.value)
    assert secret_payload not in str(wrong_err.value)
    e2e_page.wait_for_function("() => window.isDirty() === false")

    # 4. Non-200 HTTP response on /session/save fails with HTTP status and error code.
    e2e_page.get_by_test_id("kw-btn-delete").click()
    expect(save_btn).to_be_enabled()
    e2e_page.route(
        "**/session/save",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body=json.dumps({"status": "error", "error_code": "SAVE_UNAVAILABLE", "message": "Fault"}),
        ),
    )
    try:
        with pytest.raises(AssertionError) as http_err:
            with e2e_world.expect_explicit_save(
                e2e_page,
                session_zid=zid,
                delta_predicate=lambda ds: _is_delete_delta(ds, sentence_idx=1, deleted=True),
                delta_label="503 delete",
                timeout_ms=1500,
            ):
                save_btn.click()
        assert "HTTP 503" in str(http_err.value)
        assert "SAVE_UNAVAILABLE" in str(http_err.value)
    finally:
        e2e_page.unroute("**/session/save")

    # 5. Transport abort on /session/save fails with transport failure diagnostics.
    e2e_world.reload_desk(e2e_page)
    e2e_page.get_by_test_id("kw-btn-delete").click()
    expect(save_btn).to_be_enabled()
    e2e_page.route("**/session/save", lambda route: route.abort("failed"))
    try:
        with pytest.raises(AssertionError) as abort_err:
            with e2e_world.expect_explicit_save(
                e2e_page,
                session_zid=zid,
                delta_predicate=lambda ds: _is_delete_delta(ds, sentence_idx=1, deleted=True),
                delta_label="aborted delete",
                timeout_ms=800,
            ):
                save_btn.click()
        assert "transport_failures" in str(abort_err.value)
        assert "POST /session/save failed" in str(abort_err.value)
    finally:
        e2e_page.unroute("**/session/save")

    # 6. HTTP 200 with malformed / wrong-session data that browser refuses to acknowledge fails application check.
    e2e_world.reload_desk(e2e_page)
    e2e_page.get_by_test_id("kw-btn-delete").click()
    expect(save_btn).to_be_enabled()
    e2e_page.route(
        "**/session/save",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"status": "success", "data": {"session_zid": "wrong-zid", "deleted_rows": []}}),
        ),
    )
    try:
        with pytest.raises(AssertionError, match="not acknowledged in browser UI"):
            with e2e_world.expect_explicit_save(
                e2e_page,
                session_zid=zid,
                delta_predicate=lambda ds: _is_delete_delta(ds, sentence_idx=1, deleted=True),
                delta_label="unapplied delete",
                timeout_ms=700,
            ):
                save_btn.click()
    finally:
        e2e_page.unroute("**/session/save")

    # Recover clean desk state via Undo (clears pending local delete without writing bad state).
    e2e_world.reload_desk(e2e_page)

    # 7. Client-view barrier detects non-200 HTTP response and forbidden edit save during view-only action.
    e2e_page.route(
        "**/api/v1/client-view",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"status": "error", "error_code": "VIEW_DOWN"}),
        ),
    )
    try:
        with pytest.raises(AssertionError, match="HTTP 500"):
            with e2e_world.expect_client_view_commit(
                e2e_page, session_zid=zid, expected_active_card=3, forbid_edit_save=True, timeout_ms=1500
            ):
                e2e_page.get_by_test_id("kw-tab-chip-3").click()
    finally:
        e2e_page.unroute("**/api/v1/client-view")

    e2e_world.reload_desk(e2e_page)
    with pytest.raises(AssertionError, match="unexpectedly issued"):
        with e2e_world.expect_client_view_commit(
            e2e_page, session_zid=zid, expected_active_card=3, forbid_edit_save=True, timeout_ms=3000
        ):
            e2e_page.get_by_test_id("kw-tab-chip-3").click()
            e2e_page.evaluate(
                """(sessionZid) => fetch('/session/save', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-API-Token': window.__API_TOKEN__ || ''},
                    body: JSON.stringify({session_zid: sessionZid, language: 'de', deltas: []})
                })""",
                zid,
            )


def test_e2e_07_step722_delete_save_wrong_missing_owner_and_suffixed_undo_recovery(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.22 Task 2.5: Suffixed Delete Save rejects wrong/missing owner, recovers via receipt, and Undoes."""
    base_zid = "20261225060709"
    twin_zid = "20261225060709-1"
    e2e_world.seed_two_sentence_session(base_zid)
    e2e_world.seed_two_sentence_session(twin_zid)
    base_before = [w["lemma"] for w in sorted(e2e_world.get_words(base_zid), key=lambda w: w["sentence_index"])]

    e2e_world.open_desk(e2e_page, twin_zid)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    delete_btn = e2e_page.get_by_test_id("kw-btn-delete")

    # Select Haus token and flush selection save cleanly to twin_zid, then delete row 0 locally
    haus_token = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first
    haus_token.click()
    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    expect(row0).to_have_attribute("data-selected", "1")
    e2e_world.flush_pending_saves(e2e_page)
    assert [w["selected"] for w in sorted(e2e_world.get_words(base_zid), key=lambda w: w["sentence_index"])] == [0, 0]
    assert [w["selected"] for w in sorted(e2e_world.get_words(twin_zid), key=lambda w: w["sentence_index"])] == [1, 0]

    delete_btn.click()
    expect(row0).to_be_hidden()
    expect(save_btn).to_be_enabled()

    # 1. Inject HTTP 200 with WRONG owner (base prefix only) -> browser refuses acknowledgement & preserves dirty state
    e2e_page.route(
        "**/session/save",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "status": "success",
                "data": {"status": "success", "session_zid": base_zid, "deleted_rows": []},
            }),
        ),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
    finally:
        e2e_page.unroute("**/session/save")

    # Dependent action (Export) is blocked while Delete Save outcome is unresolved
    export_requests: list[str] = []
    e2e_page.on("request", lambda req: export_requests.append(req.url) if "/session/export" in req.url else None)
    e2e_page.get_by_test_id("kw-btn-export").click()
    e2e_page.wait_for_function("() => window.isDirty() === true")
    assert export_requests == []

    # Prefix sibling and suffixed twin are both untouched in SQLite
    assert [w["lemma"] for w in sorted(e2e_world.get_words(base_zid), key=lambda w: w["sentence_index"])] == base_before
    assert len(e2e_world.get_words(twin_zid)) == 2

    # 2. Recovery Save resolves the uncommitted receipt fence via /session/save-receipt,
    #    then auto-chains /session/save — first inject MISSING owner on that chained /session/save
    e2e_page.route(
        "**/session/save",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"status": "success", "data": {"status": "success", "deleted_rows": []}}),
        ),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/save-receipt" in r.url and r.status == 200) as rcpt_r1:
            with e2e_page.expect_response(
                lambda r: r.url.endswith("/session/save") and r.status == 200
            ):
                save_btn.click()
        assert rcpt_r1.value.json()["data"]["status"] == "uncommitted"
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
    finally:
        e2e_page.unroute("**/session/save")
    assert len(e2e_world.get_words(twin_zid)) == 2

    # 3. Clean Recovery Save resolves fence and commits exact delete strictly to twin_zid
    with e2e_page.expect_response(lambda r: "/session/save-receipt" in r.url and r.status == 200) as rcpt_r2:
        with e2e_page.expect_response(
            lambda r: r.url.endswith("/session/save") and r.status == 200
        ) as save_r2:
            save_btn.click()
    assert rcpt_r2.value.json()["data"]["status"] == "uncommitted"
    assert save_r2.value.json()["data"]["session_zid"] == twin_zid
    e2e_page.wait_for_function("() => window.isDirty() === false")
    expect(save_btn).to_be_disabled()
    assert len(e2e_world.get_words(twin_zid)) == 1
    assert [w["lemma"] for w in sorted(e2e_world.get_words(base_zid), key=lambda w: w["sentence_index"])] == base_before

    # 4. Undo + delayed Save reply restores row strictly into twin_zid while preserving a newer edit made in flight
    e2e_page.keyboard.press("Control+z")
    expect(save_btn).to_be_enabled()
    e2e_page.evaluate(
        """() => {
            window.__origFetch722_07 = window.fetch;
            window.__undoSaveHit722 = false;
            window.__releaseUndoSave722 = null;
            let intercepted = false;
            window.fetch = function(url, opts) {
                if (
                    !intercepted
                    && String(url).indexOf('/session/save') !== -1
                    && String(url).indexOf('save-receipt') === -1
                ) {
                    intercepted = true;
                    return window.__origFetch722_07.apply(this, arguments).then((realResp) => {
                        window.__undoSaveHit722 = true;
                        return new Promise((resolve) => {
                            window.__releaseUndoSave722 = () => resolve(realResp);
                        });
                    });
                }
                return window.__origFetch722_07.apply(this, arguments);
            };
        }"""
    )
    try:
        save_btn.click()
        e2e_page.wait_for_function("() => window.__undoSaveHit722 === true")
        # Edit Sentence 2 translation while Undo Save reply is delayed in flight
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        s2_cell = e2e_page.get_by_test_id("kw-cell-translation").first
        s2_cell.dblclick()
        s2_editor = e2e_page.get_by_test_id("kw-cell-editor")
        expect(s2_editor).to_be_visible()
        s2_editor.fill("baum-after-undo-delay")
        e2e_page.keyboard.press("Enter")
        e2e_page.evaluate("() => window.__releaseUndoSave722()")
        e2e_page.wait_for_function(
            "() => { const d = JSON.parse(window.getDeltas()); "
            "return d.length === 1 && d[0].value === 'baum-after-undo-delay'; }"
        )
    finally:
        e2e_page.evaluate("() => { if (window.__origFetch722_07) window.fetch = window.__origFetch722_07; }")

    # Commit the preserved newer edit and verify both rows survive reload without touching base_zid
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200) as final_save:
        save_btn.click()
    assert final_save.value.json()["data"]["session_zid"] == twin_zid
    e2e_page.wait_for_function("() => window.isDirty() === false")
    expect(save_btn).to_be_disabled()
    twin_words = sorted(e2e_world.get_words(twin_zid), key=lambda w: w["sentence_index"])
    assert len(twin_words) == 2
    assert twin_words[1]["word_destination"] == "baum-after-undo-delay"
    assert [w["lemma"] for w in sorted(e2e_world.get_words(base_zid), key=lambda w: w["sentence_index"])] == base_before

    e2e_world.reload_desk(e2e_page)
    twin_reloaded = sorted(e2e_world.get_words(twin_zid), key=lambda w: w["sentence_index"])
    assert len(twin_reloaded) == 2
    assert twin_reloaded[1]["word_destination"] == "baum-after-undo-delay"


def test_e2e_07_step723_phase6_a6_beim_overview_sse_reconnect_legacy_tag_and_undo(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Phase 6 (Tasks 6.4-6.5 / A6): Shared-slot Overview SSE, reconnect, overlay, legacy tag, & sigma."""
    zid = "20261226060711"
    e2e_world.adapter.save_session(
        session_zid=zid,
        slug=f"beim-ov-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nDer Baum.",
        sentences=[
            {
                "session_zid": zid, "sentence_index": 1,
                "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
            },
            {
                "session_zid": zid, "sentence_index": 2,
                "sentence_source": "Der Baum.", "sentence_destination": "Derevo.",
            },
        ],
        words=[
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "bei",
                "pos": "ADP", "word_destination": "at", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "der",
                "pos": "DET", "word_destination": "the", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 1,
                "quotation": "Haus", "inflected_form": "Haus", "lemma": "Haus",
                "pos": "NOUN", "word_destination": "house", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 2, "token_order": 0,
                "quotation": "Baum", "inflected_form": "Baum", "lemma": "Baum",
                "pos": "NOUN", "word_destination": "tree", "word_provenance": "live:google", "selected": 0,
            },
        ],
    )

    def _row_by_lemma(pg, lemma_text: str):
        return pg.locator('[data-testid="kw-lemma-row"]').filter(
            has=pg.locator('[data-testid="kw-cell-lemma"]', has_text=lemma_text)
        ).first

    # Open Window 1 and Window 2 on Overview tab (kw-tab-chip-1)
    e2e_world.open_desk(e2e_page, zid)
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    page2 = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page2, zid)
        page2.get_by_test_id("kw-tab-chip-1").click()
        page2.wait_for_function(
            "() => { const el = document.getElementById('sse-status-indicator'); "
            "return el && el.getAttribute('data-status') === 'connected'; }"
        )

        # 1. Window 1 selects ONLY 'der' in Overview -> capture actual /session/save payload & verify dirty/DOM/reload
        save_payloads: list[dict] = []

        def _cap_save(route) -> None:
            save_payloads.append(route.request.post_data_json or {})
            route.continue_()

        e2e_page.route("**/session/save", _cap_save)
        try:
            with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
                _row_by_lemma(e2e_page, "der").click()
        finally:
            e2e_page.unroute("**/session/save", _cap_save)

        assert save_payloads, "Expected real /session/save request on Overview selection"
        ov_deltas = [d for d in (save_payloads[0].get("deltas") or []) if d.get("column") == "DeskSelected"]
        assert len(ov_deltas) == 1 and ov_deltas[0].get("overview") is True
        assert ov_deltas[0].get("target_sentence_idx") == 1 and ov_deltas[0].get("token_order") == 0
        assert ov_deltas[0].get("target_lemma") == "der"
        e2e_page.wait_for_function("() => window.isDirty() === false")

        # AppState.overviewSelections must carry qualified key "1:0:der" (never bare "1:0")
        ov_state_w1 = e2e_page.evaluate("() => Object.assign({}, window.AppState.overviewSelections)")
        assert ov_state_w1 == {"1:0:der": True}, ov_state_w1
        expect(_row_by_lemma(e2e_page, "der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(e2e_page, "bei")).to_have_attribute("data-selected", "0")
        expect(_row_by_lemma(e2e_page, "Haus")).to_have_attribute("data-selected", "0")
        expect(_row_by_lemma(e2e_page, "Baum")).to_have_attribute("data-selected", "0")

        # Child tab 2 stays isolated (both bei and der unselected in SQLite and DOM)
        assert {w["lemma"]: w["selected"] for w in e2e_world.get_words(zid)} == {
            "bei": 0, "der": 0, "Haus": 0, "Baum": 0
        }

        # 2. Window 2 receives live SSE update/saved + shared_selection -> ONLY 'der' selected (never widened to 'bei')
        expect(_row_by_lemma(page2, "der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(page2, "bei")).to_have_attribute("data-selected", "0")
        ov_state_w2 = page2.evaluate("() => Object.assign({}, window.AppState.overviewSelections)")
        assert ov_state_w2 == {"1:0:der": True}, ov_state_w2

        # 3. Reload Window 1 -> still ONLY 'der' selected, bootstrap AppState uses qualified key
        e2e_world.reload_desk(e2e_page)
        e2e_page.get_by_test_id("kw-tab-chip-1").click()
        expect(_row_by_lemma(e2e_page, "der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(e2e_page, "bei")).to_have_attribute("data-selected", "0")
        assert e2e_page.evaluate("() => Object.assign({}, window.AppState.overviewSelections)") == {"1:0:der": True}

        # 4. Local dirty overlay protection + explicit-false unselect over legacy bare whole-slot key "1:0"
        overlay_probe = page2.evaluate(
            """() => {
                // Locally uncheck 'der' (creating a dirty DeskSelected delta) while committed was 'der'
                const derRow = Array.from(document.querySelectorAll('[data-testid="kw-lemma-row"]'))
                    .find((r) => (r.querySelector('[data-testid="kw-cell-lemma"]') || {}).textContent.trim() === 'der');
                const rid = derRow.getAttribute('data-row-id');
                window.toggleRowSelection(rid, false);
                window.syncSelectionsToCardsAndState();
                // Simulate a stale server/legacy whole-slot payload {"1:0": true} arriving before Save
                window.applySharedSelection({
                    occurrences: {},
                    overview_selections: { '1:0': { sentence_index: 1, token_order: 0, selected: true } }
                });
                const derSelAfter = derRow.getAttribute('data-selected');
                const beiRow = Array.from(document.querySelectorAll('[data-testid="kw-lemma-row"]'))
                    .find((r) => (r.querySelector('[data-testid="kw-cell-lemma"]') || {}).textContent.trim() === 'bei');
                const beiSelAfter = beiRow.getAttribute('data-selected');
                // Restore 'der' locally so clean state resumes
                window.toggleRowSelection(rid, true);
                window.syncSelectionsToCardsAndState();
                window.applySharedSelection({
                    occurrences: {},
                    overview_selections: {
                        '1:0:der': { sentence_index: 1, token_order: 0, target_lemma: 'der', selected: true }
                    }
                });
                return { derSelAfter, beiSelAfter };
            }"""
        )
        assert overlay_probe["derSelAfter"] == "0", overlay_probe
        assert overlay_probe["beiSelAfter"] == "1", overlay_probe

        # 5. Stale SSE/reconnect with {"1:0:der": true} cannot clear newer unsaved local intent for 'bei'
        dirty_bei_probe = page2.evaluate(
            """() => {
                const beiRow = Array.from(document.querySelectorAll('[data-testid="kw-lemma-row"]'))
                    .find((r) => (r.querySelector('[data-testid="kw-cell-lemma"]') || {}).textContent.trim() === 'bei');
                const rid = beiRow.getAttribute('data-row-id');
                window.toggleRowSelection(rid, true);
                window.syncSelectionsToCardsAndState();
                // Duplicate/stale SSE payload with only 'der' committed arrives while 'bei' is dirty
                window.applySharedSelection({
                    occurrences: {},
                    overview_selections: {
                        '1:0:der': { sentence_index: 1, token_order: 0, target_lemma: 'der', selected: true }
                    }
                });
                const keptBei = beiRow.getAttribute('data-selected');
                // Revert local unsaved 'bei'
                window.toggleRowSelection(rid, false);
                window.syncSelectionsToCardsAndState();
                return { keptBei };
            }"""
        )
        assert dirty_bei_probe["keptBei"] == "1", dirty_bei_probe

        # 6. Legacy tag_updated: ambiguous coord-only event NEVER widens or guesses; unique lemma event works
        page2.evaluate(
            """() => {
                window.applyTagUpdatedEvent({
                    type: 'tag_updated', overview: true, sentence_idx: 0,
                    target_sentence_idx: 1, token_order: 0, status: true
                });
            }"""
        )
        # Ambiguous event MUST NOT select 'bei' (or clear 'der')
        expect(_row_by_lemma(page2, "der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(page2, "bei")).to_have_attribute("data-selected", "0")

        # 7. Exact deselection of 'der' on Window 1 propagates via SSE to Window 2 leaving both unchecked
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            _row_by_lemma(e2e_page, "der").click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        expect(_row_by_lemma(page2, "der")).to_have_attribute("data-selected", "0")
        expect(_row_by_lemma(page2, "bei")).to_have_attribute("data-selected", "0")

        # 8. Select both -> unselect 'bei' -> Delete 'der' -> Save -> Undo 'der' -> Save -> reload preserves 'der' only
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            _row_by_lemma(e2e_page, "der").click()
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            _row_by_lemma(e2e_page, "bei").click(modifiers=["Control"])
        expect(_row_by_lemma(page2, "der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(page2, "bei")).to_have_attribute("data-selected", "1")
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            _row_by_lemma(e2e_page, "bei").click(modifiers=["Control"])
        expect(_row_by_lemma(e2e_page, "der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(e2e_page, "bei")).to_have_attribute("data-selected", "0")
        # 8b. Reconnect reconciliation after missed/out-of-band DB toggle to 'bei' only (no SSE emitted)
        assert e2e_world.adapter.update_word_selection(
            zid, 0, 0, False, target_sentence_idx=1, overview=True, target_lemma="der"
        ) is True
        assert e2e_world.adapter.update_word_selection(
            zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei"
        ) is True
        _reconcile_js = (
            "() => window.reconcileStreamMembership({"
            "session: window.SSEBridge.getActiveZid(), "
            "connectionId: window.SSEBridge.getActiveConnectionId(), "
            "serverUrl: window.SSEBridge.getServerUrl()})"
        )
        page2.evaluate(_reconcile_js)
        expect(_row_by_lemma(page2, "bei")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(page2, "der")).to_have_attribute("data-selected", "0")
        assert e2e_world.adapter.update_word_selection(
            zid, 0, 0, False, target_sentence_idx=1, overview=True, target_lemma="bei"
        ) is True
        assert e2e_world.adapter.update_word_selection(
            zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
        ) is True
        e2e_page.evaluate(_reconcile_js)
        page2.evaluate(_reconcile_js)
        expect(_row_by_lemma(e2e_page, "der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(e2e_page, "bei")).to_have_attribute("data-selected", "0")
        expect(_row_by_lemma(page2, "der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(page2, "bei")).to_have_attribute("data-selected", "0")

        # 8c. Native acknowledgement path (captureSaveSnapshot / acknowledgeSaveSnapshot) preserves partial sibling
        native_probe = page2.evaluate(
            """(sessionZid) => {
                const beiRow = Array.from(document.querySelectorAll('[data-testid="kw-lemma-row"]'))
                    .find((r) => (r.querySelector('[data-testid="kw-cell-lemma"]') || {}).textContent.trim() === 'bei');
                const rid = beiRow.getAttribute('data-row-id');
                window.toggleRowSelection(rid, true);
                window.syncSelectionsToCardsAndState();
                const snap = window.captureSaveSnapshot();
                const parsed = JSON.parse(snap);
                const stillDirty = window.acknowledgeSaveSnapshot(
                    snap,
                    JSON.stringify({ status: 'success', data: { session_zid: sessionZid } })
                );
                window.toggleRowSelection(rid, false);
                window.syncSelectionsToCardsAndState();
                const snap2 = window.captureSaveSnapshot();
                const stillDirty2 = window.acknowledgeSaveSnapshot(
                    snap2,
                    JSON.stringify({ status: 'success', data: { session_zid: sessionZid } })
                );
                return { parsed, stillDirty, stillDirty2, ov: Object.assign({}, window.AppState.overviewSelections) };
            }""",
            zid,
        )
        assert len(native_probe["parsed"]) == 1 and native_probe["parsed"][0].get("target_lemma") == "bei"
        assert native_probe["stillDirty"] is False and native_probe["stillDirty2"] is False
        assert native_probe["ov"] == {"1:0:der": True}

        # 8d. Delete unselected sibling 'bei' on child tab -> Save -> Undo -> Save -> reload preserves 'der' only
        e2e_page.get_by_test_id("kw-tab-chip-2").click()
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            _row_by_lemma(e2e_page, "bei").click()
        e2e_world.flush_pending_saves(e2e_page)
        e2e_page.get_by_test_id("kw-btn-delete").click()
        expect(e2e_page.get_by_test_id("kw-btn-save")).to_be_enabled()
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-save").click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        e2e_page.keyboard.press("Control+z")
        expect(e2e_page.get_by_test_id("kw-btn-save")).to_be_enabled()
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-save").click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        # Clear child 'bei' back to 0 so Overview isolation remains crisp
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            _row_by_lemma(e2e_page, "bei").click()
        e2e_world.flush_pending_saves(e2e_page)

        e2e_world.reload_desk(e2e_page)
        e2e_page.get_by_test_id("kw-tab-chip-1").click()
        expect(_row_by_lemma(e2e_page, "der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(e2e_page, "bei")).to_have_attribute("data-selected", "0")
    finally:
        page2.close()

    # 9. Greek final sigma normalization: browser MUST send server-provided canonical target_lemma key unchanged!
    z_greek = "20261226060712"
    e2e_world.adapter.save_session(
        session_zid=z_greek,
        slug=f"greek-sigma-{z_greek}",
        source_language="el",
        target_language="en",
        text_mode="multi",
        source_raw_text="\u039b\u038c\u0393\u039f\u03a3.\n\u039f\u03af\u03ba\u03bf\u03c2.",
        sentences=[
            {
                "session_zid": z_greek, "sentence_index": 1,
                "sentence_source": "\u039b\u038c\u0393\u039f\u03a3.", "sentence_destination": "Word.",
            },
            {
                "session_zid": z_greek, "sentence_index": 2,
                "sentence_source": "\u039f\u03af\u03ba\u03bf\u03c2.", "sentence_destination": "House.",
            },
        ],
        words=[
            {
                "session_zid": z_greek, "sentence_index": 1, "token_order": 0,
                "quotation": "\u039b\u038c\u0393\u039f\u03a3", "inflected_form": "\u039b\u038c\u0393\u039f\u03a3",
                "lemma": "\u039b\u038c\u0393\u039f\u03a3", "pos": "NOUN",
                "word_destination": "word", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": z_greek, "sentence_index": 1, "token_order": 0,
                "quotation": "\u039b\u038c\u0393\u039f\u03a3", "inflected_form": "\u039b\u038c\u0393\u039f\u03a3",
                "lemma": "\u03ba\u03b1\u03af", "pos": "CCONJ",
                "word_destination": "and", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": z_greek, "sentence_index": 2, "token_order": 0,
                "quotation": "\u039f\u03af\u03ba\u03bf\u03c2", "inflected_form": "\u039f\u03af\u03ba\u03bf\u03c2",
                "lemma": "\u039f\u03af\u03ba\u03bf\u03c2", "pos": "NOUN",
                "word_destination": "house", "word_provenance": "live:google", "selected": 0,
            },
        ],
    )
    e2e_world.open_desk(e2e_page, z_greek)
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    greek_saves: list[dict] = []
    e2e_page.route(
        "**/session/save",
        lambda route: (greek_saves.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            _row_by_lemma(e2e_page, "\u039b\u038c\u0393\u039f\u03a3").click()
    finally:
        e2e_page.unroute("**/session/save")
    assert greek_saves
    g_deltas = [d for d in (greek_saves[0].get("deltas") or []) if d.get("column") == "DeskSelected"]
    assert len(g_deltas) == 1
    # Server canonical normalize_lemma_key("ΛΌΓΟΣ") == "λόγος" (U+03C2) sent verbatim; also verify verbatim guard!
    assert g_deltas[0]["target_lemma"] == "\u03bb\u03cc\u03b3\u03bf\u03c2", g_deltas[0]
    # Prove SelectionMembership preserves server-provided target_lemma verbatim even when casing differs from JS lower
    assert e2e_page.evaluate(
        "() => window.SelectionMembership.resolveWordLemmaKey("
        "{lemma: '\\u039b\\u038c\\u0393\\u039f\\u03a3', "
        "occurrence_targets: [{sentence_idx: 1, token_order: 0, "
        "target_lemma: '\\u03bb\\u03cc\\u03b3\\u03bf\\u03c3'}]}, "
        "null, '1:0')"
    ) == "\u03bb\u03cc\u03b3\u03bf\u03c3"
    e2e_page.wait_for_function("() => window.isDirty() === false")
    e2e_world.reload_desk(e2e_page)
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    expect(_row_by_lemma(e2e_page, "\u039b\u038c\u0393\u039f\u03a3")).to_have_attribute("data-selected", "1")
    expect(_row_by_lemma(e2e_page, "\u03ba\u03b1\u03af")).to_have_attribute("data-selected", "0")


def test_e2e_07_step723_phase8a_code2_spec_w4c_overlay_fallback_grouping_sort_and_tag_chain(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Phase 8A (CODE-2, SPEC-W4c): Fallback lemma normalization, grouping/freq-sort & /api/v1/tag chain."""
    import urllib.request

    zid = "20261226210701"
    # Seed frequency CSV in isolated workspace so frequency sort actively reorders Overview rows
    freq_csv = e2e_world.tmp_path / "de_freq_p8a.csv"
    freq_csv.write_text("lemma,rank\nhaus,1\nbei,2\nder,3\nhund,4\n", encoding="utf-8")
    if not e2e_world.config.has_section("languages"):
        e2e_world.config.add_section("languages")
    e2e_world.config.set("languages", "de_lemma_index", str(freq_csv))
    e2e_world.config.set("sentences_mode", "overview_deduplicate_pos_aware", "false")
    e2e_world.config.set("settings", "combine_source_words", "true")

    e2e_world.adapter.save_session(
        session_zid=zid,
        slug=f"beim-p8a-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nDer Hund.",
        sentences=[
            {
                "session_zid": zid, "sentence_index": 1,
                "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
            },
            {
                "session_zid": zid, "sentence_index": 2,
                "sentence_source": "Der Hund.", "sentence_destination": "Sobaka.",
            },
        ],
        words=[
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "Bei", "pos": "ADP",
                "word_destination": "u", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "Der", "pos": "DET",
                "word_destination": "etot", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 1,
                "quotation": "Haus", "inflected_form": "Haus", "lemma": "Haus", "pos": "NOUN",
                "word_destination": "dom", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 2, "token_order": 0,
                "quotation": "Der", "inflected_form": "Der", "lemma": "Der", "pos": "DET",
                "word_destination": "etot", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 2, "token_order": 1,
                "quotation": "Hund", "inflected_form": "Hund", "lemma": "Hund", "pos": "NOUN",
                "word_destination": "sobaka", "word_provenance": "live:google", "selected": 0,
            },
        ],
    )

    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-1").click()

    def _row_by_lemma(page, lemma_text: str):
        return page.locator('[data-testid="kw-lemma-row"]').filter(
            has=page.locator('[data-testid="kw-cell-lemma"]', has_text=lemma_text)
        ).first

    # 1. CODE-2: When target.target_lemma is absent on a capitalized shared-slot fallback lemma ("Der"),
    #    getDeltas() MUST normalize via sm.normalizeLemmaKey(...) so delta.target_lemma === "der" and
    #    selectionOverlay() preserves pending selection across stale SSE merge!
    code2_probe = e2e_page.evaluate(
        """() => {
            const cards = window.WorkspaceTabs.getCards();
            const ovCard = cards.find(c => Number(c.sentence_idx) === 0);
            const derWord = ovCard.words.find(w => String(w.lemma || '').toLowerCase() === 'der');
            const origTargets = JSON.parse(JSON.stringify(derWord.occurrence_targets || []));
            // Strip target_lemma from card occurrence_targets to exercise fallback line in getDeltas()
            derWord.occurrence_targets = origTargets.map(t => ({
                sentence_idx: t.sentence_idx, token_order: t.token_order
            }));
            const rid = String(derWord.row_id);
            window.toggleRowSelection(rid, true);
            window.syncSelectionsToCardsAndState();
            const parsedDeltas = JSON.parse(window.getDeltas());
            const derDeltas = parsedDeltas.filter(d => d.column === 'DeskSelected' && Number(d.token_order) === 0);
            // Apply stale empty committed membership: selectionOverlay MUST match AppState["1:0:der"]!
            window.applySharedSelection({ occurrences: {}, overview_selections: {} });
            const derRow = document.querySelector('[data-testid="kw-lemma-row"][data-row-id="' + rid + '"]');
            const keptAfterStale = derRow ? derRow.getAttribute('data-selected') : null;
            // Also verify table-row fallback when WorkspaceTabs is absent and target_lemma is omitted
            const origWT = window.WorkspaceTabs;
            const origOccAttr = derRow ? derRow.getAttribute('data-occurrence-targets') : null;
            let tableFallbackLemmas = [];
            try {
                window.WorkspaceTabs = null;
                if (derRow) {
                    const bareOcc = JSON.stringify([{ sentence_idx: 1, token_order: 0 }]);
                    derRow.setAttribute('data-occurrence-targets', bareOcc);
                }
                const tblDeltas = JSON.parse(window.getDeltas());
                tableFallbackLemmas = tblDeltas
                    .filter(d => d.column === 'DeskSelected' && Number(d.token_order) === 0)
                    .map(d => d.target_lemma);
            } finally {
                window.WorkspaceTabs = origWT;
                if (derRow && origOccAttr !== null) derRow.setAttribute('data-occurrence-targets', origOccAttr);
            }
            // Restore original targets and unselect locally
            derWord.occurrence_targets = origTargets;
            window.toggleRowSelection(rid, false);
            window.syncSelectionsToCardsAndState();
            return {
                targetLemmas: derDeltas.map(d => d.target_lemma),
                tableFallbackLemmas,
                keptAfterStale,
            };
        }"""
    )
    assert code2_probe["targetLemmas"] and all(k == "der" for k in code2_probe["targetLemmas"]), code2_probe
    assert code2_probe["tableFallbackLemmas"] == ["der"], code2_probe
    assert code2_probe["keptAfterStale"] == "1", code2_probe

    # 2. SPEC-W4c: Grouped & frequency-sorted Overview partial selection + Selected filter + reload
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        _row_by_lemma(e2e_page, "Der").click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    expect(_row_by_lemma(e2e_page, "Der")).to_have_attribute("data-selected", "1")
    expect(_row_by_lemma(e2e_page, "Bei")).to_have_attribute("data-selected", "0")

    # Toggle Selected-only filter on grouped/frequency-sorted Overview -> only Der visible, Bei stays unselected
    e2e_page.get_by_test_id("kw-btn-filter-selected").click()
    expect(_row_by_lemma(e2e_page, "Der")).to_be_visible()
    expect(_row_by_lemma(e2e_page, "Bei")).to_be_hidden()
    e2e_page.get_by_test_id("kw-btn-filter-selected").click()
    expect(_row_by_lemma(e2e_page, "Bei")).to_have_attribute("data-selected", "0")

    # 3. SPEC-W4c: Two-window real POST /api/v1/tag on Window 1 -> Window 2 SSE + ambiguous legacy tag_updated
    page2 = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page2, zid, wait_sse=True)
        page2.get_by_test_id("kw-tab-chip-1").click()
        expect(_row_by_lemma(page2, "Der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(page2, "Bei")).to_have_attribute("data-selected", "0")

        # Real POST /api/v1/tag toggling child-plane 'Der' (sentence 1, token 0, target_lemma='der')
        fp_status, fp_body = e2e_world.api_request("GET", f"/session/status?zid={zid}&committed=1")
        assert fp_status == 200, fp_body
        restored_fp = fp_body["data"]["fingerprint"]
        assert isinstance(restored_fp, str) and restored_fp
        tag_req = urllib.request.Request(
            f"{e2e_world.base_url}/api/v1/tag",
            data=json.dumps({
                "session_zid": zid,
                "language": "de",
                "row_id": 1,
                "sentence_idx": 1,
                "token_order": 0,
                "occurrence_targets": [{"sentence_idx": 1, "token_order": 0, "target_lemma": "der"}],
                "status": True,
                "fingerprint": restored_fp,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-API-Token": e2e_world.token},
            method="POST",
        )
        with urllib.request.urlopen(tag_req, timeout=10) as resp:
            assert resp.status == 200

        # Window 2 child tab 2 receives exact 'Der' selection without widening to 'Bei'
        page2.get_by_test_id("kw-tab-chip-2").click()
        expect(_row_by_lemma(page2, "Der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(page2, "Bei")).to_have_attribute("data-selected", "0")

        # Followed by ambiguous legacy tag_updated (no target_lemma) -> reconciles authoritatively without widening
        page2.evaluate(
            """() => {
                window.applyTagUpdatedEvent({
                    type: 'tag_updated', sentence_idx: 1, token_order: 0, status: true
                });
            }"""
        )
        expect(_row_by_lemma(page2, "Der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(page2, "Bei")).to_have_attribute("data-selected", "0")
        page2.get_by_test_id("kw-tab-chip-1").click()
        expect(_row_by_lemma(page2, "Der")).to_have_attribute("data-selected", "1")
        expect(_row_by_lemma(page2, "Bei")).to_have_attribute("data-selected", "0")
    finally:
        page2.close()


def _step724_edit_cell(page, cell_locator, new_text: str) -> None:
    cell_locator.dblclick()
    editor = page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill(new_text)
    page.keyboard.press("Enter")
    expect(editor).to_be_hidden()


def _step724_row_by_lemma(page, lemma_text: str):
    return page.locator('[data-testid="kw-lemma-row"]').filter(
        has=page.locator('[data-testid="kw-cell-lemma"]', has_text=lemma_text)
    ).first


def _step724_toolbar_bounds(page) -> dict[str, dict[str, float]]:
    return page.evaluate(
        """() => {
            const out = {};
            for (const tid of ['kw-btn-save', 'kw-btn-delete', 'kw-btn-export']) {
                const el = document.querySelector('[data-testid="' + tid + '"]');
                if (el) {
                    const r = el.getBoundingClientRect();
                    out[tid] = { x: r.x, y: r.y, width: r.width, height: r.height };
                }
            }
            return out;
        }"""
    )


def _step724_assert_bounds_stable(baseline: dict[str, dict[str, float]], current: dict[str, dict[str, float]]) -> None:
    assert set(baseline.keys()) == set(current.keys())
    for key, b_rect in baseline.items():
        c_rect = current[key]
        for dim in ("x", "y", "width", "height"):
            assert abs(b_rect[dim] - c_rect[dim]) <= 0.1, (
                f"Layout drift on {key}.{dim}: baseline={b_rect[dim]}, current={c_rect[dim]}"
            )


def _step724_run_cli_edit_save(
    config_path: Path,
    deltas_path: Path,
    *,
    zid: str,
    language: str = "de",
    tsv_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        "-B",
        str(_REPO_ROOT / "kardenwort_desk.py"),
        "--config",
        str(config_path),
        "edit-save",
        "--deltas",
        str(deltas_path),
        "--zid",
        zid,
        "--language",
        language,
    ]
    if tsv_path is not None:
        cmd.extend(["--tsv", str(tsv_path)])
    return subprocess.run(cmd, cwd=_REPO_ROOT, capture_output=True, text=True, encoding="utf-8", timeout=30)


def test_e2e_07_step724_r2_rename_delete_undo_redo_chain_and_multi_delete(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.24 R2/R2a/R2f: Combined rename+Delete, full Undo/Redo chain, multi-delete & layout stability."""
    zid = e2e_world.seed_two_sentence_session("20261227070501")
    e2e_world.open_desk(e2e_page, zid)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    delete_btn = e2e_page.get_by_test_id("kw-btn-delete")

    # 1. Select Haus source token and persist selection cleanly; record baseline word identity and bounds
    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    expect(row0).to_have_attribute("data-selected", "1")
    e2e_world.flush_pending_saves(e2e_page)

    pre_words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [(w["sentence_index"], w["lemma"], w["selected"], w["word_destination"]) for w in pre_words] == [
        (1, "Haus", 1, "дом"),
        (2, "Baum", 0, "дерево"),
    ]
    orig_haus_id = pre_words[0]["id"]
    orig_quotation = pre_words[0]["quotation"]
    baseline_bounds = _step724_toolbar_bounds(e2e_page)

    # 2. Rename Haus -> Heim, then Delete in the same single Save
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Heim")
    expect(save_btn).to_be_enabled()
    _step724_assert_bounds_stable(baseline_bounds, _step724_toolbar_bounds(e2e_page))

    delete_btn.click()
    expect(row0).to_be_hidden()
    expect(save_btn).to_be_enabled()
    _step724_assert_bounds_stable(baseline_bounds, _step724_toolbar_bounds(e2e_page))

    captured_saves: list[tuple[dict, dict]] = []

    def _observe_save(route) -> None:
        req_body = route.request.post_data_json or {}
        resp = route.fetch()
        resp_body = json.loads(resp.text())
        captured_saves.append((req_body, resp_body))
        route.fulfill(response=resp)

    e2e_page.route("**/session/save", _observe_save)
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        expect(save_btn).to_be_disabled()
        _step724_assert_bounds_stable(baseline_bounds, _step724_toolbar_bounds(e2e_page))

        assert len(captured_saves) == 1
        req1, resp1 = captured_saves[0]
        assert req1.get("save_request_id")
        deltas1 = req1.get("deltas") or []
        assert len(deltas1) == 2
        assert deltas1[0]["column"] == "WordSource" and deltas1[0]["target_lemma"] == "Haus"
        assert deltas1[0]["value"] == "Heim"
        assert deltas1[1]["column"] == "_delete" and deltas1[1]["target_lemma"] == "Haus"
        assert deltas1[1]["value"] is True
        del_rows1 = (resp1.get("data") or resp1).get("deleted_rows") or []
        assert len(del_rows1) == 1
        assert del_rows1[0]["target_lemma"] == "Heim"
        assert del_rows1[0]["restore"][0]["lemma"] == "Heim"
        assert [(w["sentence_index"], w["lemma"]) for w in e2e_world.get_words(zid)] == [(2, "Baum")]

        # 3. Undo Delete -> visible selected Heim -> Save -> restores exact ID, fields, selection & focus
        e2e_page.keyboard.press("Control+z")
        expect(row0).to_be_visible()
        expect(row0.get_by_test_id("kw-cell-lemma")).to_have_text("Heim")
        expect(row0).to_have_attribute("data-selected", "1")
        expect(save_btn).to_be_enabled()
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        expect(save_btn).to_be_disabled()

        req2, _ = captured_saves[1]
        deltas2 = req2.get("deltas") or []
        assert len(deltas2) == 1
        assert deltas2[0]["column"] == "_delete" and deltas2[0]["value"] is False
        assert deltas2[0]["target_lemma"] == "Heim"
        assert deltas2[0].get("restore") and "restore_receipt" not in deltas2[0]

        after_restore = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
        assert len(after_restore) == 2
        assert after_restore[0]["id"] == orig_haus_id
        assert after_restore[0]["lemma"] == "Heim"
        assert after_restore[0]["selected"] == 1
        assert after_restore[0]["word_destination"] == "дом"
        assert after_restore[0]["quotation"] == orig_quotation
        assert (after_restore[1]["lemma"], after_restore[1]["selected"]) == ("Baum", 0)

        # Independent second page verifies Heim & selection without disturbing working history on main page
        _, reader_page, _ = e2e_world.open_window()
        e2e_world.open_desk(reader_page, zid)
        expect(_step724_row_by_lemma(reader_page, "Heim")).to_have_attribute("data-selected", "1")
        reader_page.get_by_test_id("kw-tab-chip-1").click()
        expect(_step724_row_by_lemma(reader_page, "Heim")).to_be_visible()

        # 4. Undo Rename -> visible Haus -> Save -> persists Haus with same ID & selection
        e2e_page.keyboard.press("Control+z")
        expect(row0.get_by_test_id("kw-cell-lemma")).to_have_text("Haus")
        expect(save_btn).to_be_enabled()
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        req3, _ = captured_saves[2]
        assert req3["deltas"] == [
            {
                "row_id": 0, "token_order": 0, "sentence_idx": 1,
                "column": "WordSource", "value": "Haus", "target_lemma": "Heim",
                "word_id": orig_haus_id, "expected_value": "Heim",
            }
        ]
        after_undo_rename = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
        assert after_undo_rename[0]["id"] == orig_haus_id and after_undo_rename[0]["lemma"] == "Haus"

        # 5. Redo Rename -> Save -> Redo Delete -> Save (MUST NOT reuse old restore descriptor!)
        e2e_page.keyboard.press("Control+y")
        expect(row0.get_by_test_id("kw-cell-lemma")).to_have_text("Heim")
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        assert sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])[0]["lemma"] == "Heim"

        e2e_page.keyboard.press("Control+y")
        expect(row0).to_be_hidden()
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        req5, _ = captured_saves[4]
        assert len(req5["deltas"]) == 1
        redo_del = req5["deltas"][0]
        assert redo_del["column"] == "_delete" and redo_del["value"] is True
        assert redo_del["target_lemma"] == "Heim"
        assert "restore" not in redo_del, f"Redo Delete reused stale restore descriptor: {redo_del}"
        assert "restore_receipt" not in redo_del, f"Redo Delete reused stale restore_receipt: {redo_del}"
        assert [(w["sentence_index"], w["lemma"]) for w in e2e_world.get_words(zid)] == [(2, "Baum")]

        # 6. Undo Delete once more -> Save -> reload proves durable Heim, selection & valid focus
        e2e_page.keyboard.press("Control+z")
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
    finally:
        e2e_page.unroute("**/session/save")

    e2e_world.reload_desk(e2e_page)
    reloaded_heim = _step724_row_by_lemma(e2e_page, "Heim")
    expect(reloaded_heim).to_be_visible()
    expect(reloaded_heim).to_have_attribute("data-selected", "1")
    expect(reloaded_heim.get_by_test_id("kw-cell-translation")).to_have_text("дом")
    _step724_assert_bounds_stable(baseline_bounds, _step724_toolbar_bounds(e2e_page))

    # 7. R2f: Multiple deletions in one Save (renamed selected Haus + edited unselected Apfel) with reversed wire order
    zid_multi = "20261227070502"
    e2e_world.adapter.save_session(
        session_zid=zid_multi,
        slug=f"multi-del-{zid_multi}",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Haus Apfel.\nBaum.",
        sentences=[
            {
                "session_zid": zid_multi, "sentence_index": 1,
                "sentence_source": "Haus Apfel.", "sentence_destination": "Дом яблоко.",
            },
            {
                "session_zid": zid_multi, "sentence_index": 2,
                "sentence_source": "Baum.", "sentence_destination": "Дерево.",
            },
        ],
        words=[
            {
                "session_zid": zid_multi, "sentence_index": 1, "token_order": 0,
                "quotation": "Haus", "inflected_form": "Haus", "lemma": "Haus",
                "pos": "NOUN", "word_destination": "дом", "word_provenance": "live:google", "selected": 1,
            },
            {
                "session_zid": zid_multi, "sentence_index": 1, "token_order": 1,
                "quotation": "Apfel", "inflected_form": "Apfel", "lemma": "Apfel",
                "pos": "NOUN", "word_destination": "яблоко", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid_multi, "sentence_index": 2, "token_order": 0,
                "quotation": "Baum", "inflected_form": "Baum", "lemma": "Baum",
                "pos": "NOUN", "word_destination": "дерево", "word_provenance": "live:google", "selected": 0,
            },
        ],
    )
    e2e_world.open_desk(e2e_page, zid_multi)
    # Give Haus and Apfel distinct plane memberships: Haus selected in Overview + child, Apfel in child only
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        _step724_row_by_lemma(e2e_page, "Haus").click()
    e2e_world.flush_pending_saves(e2e_page)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    pre_multi = {w["lemma"]: w["id"] for w in e2e_world.get_words(zid_multi)}
    haus_row = _step724_row_by_lemma(e2e_page, "Haus")
    apfel_row = _step724_row_by_lemma(e2e_page, "Apfel")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        apfel_row.click(modifiers=["Control"])
    e2e_world.flush_pending_saves(e2e_page)
    _step724_edit_cell(e2e_page, haus_row.get_by_test_id("kw-cell-lemma"), "Heim")
    _step724_edit_cell(e2e_page, apfel_row.get_by_test_id("kw-cell-translation"), "груша")
    delete_btn.click()
    expect(haus_row).to_be_hidden()
    expect(apfel_row).to_be_hidden()

    # Reverse response deleted_rows order to prove matching never depends on array order alone
    def _reverse_deleted_rows(route) -> None:
        resp = route.fetch()
        payload = json.loads(resp.text())
        inner = payload.get("data") or payload
        if isinstance(inner.get("deleted_rows"), list) and len(inner["deleted_rows"]) == 2:
            inner["deleted_rows"] = list(reversed(inner["deleted_rows"]))
        route.fulfill(status=resp.status, content_type="application/json", body=json.dumps(payload))

    e2e_page.route("**/session/save", _reverse_deleted_rows)
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
    finally:
        e2e_page.unroute("**/session/save")
    assert [(w["sentence_index"], w["lemma"]) for w in e2e_world.get_words(zid_multi)] == [(2, "Baum")]

    e2e_page.keyboard.press("Control+z")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    restored_multi = sorted(e2e_world.get_words(zid_multi), key=lambda w: (w["sentence_index"], w["token_order"]))
    assert [(w["lemma"], w["selected"], w["word_destination"], w["id"]) for w in restored_multi] == [
        ("Heim", 1, "дом", pre_multi["Haus"]),
        ("Apfel", 1, "груша", pre_multi["Apfel"]),
        ("Baum", 0, "дерево", pre_multi["Baum"]),
    ]
    assert e2e_world.adapter.get_overview_selection_entries(zid_multi) == [(1, 0)]

    # Split-save control: rename + Save, then Delete + Save, then Undo + Save remains reversible
    _step724_edit_cell(e2e_page, _step724_row_by_lemma(e2e_page, "Heim").get_by_test_id("kw-cell-lemma"), "Hütte")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    delete_btn.click()
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    e2e_page.keyboard.press("Control+z")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    split_words = sorted(e2e_world.get_words(zid_multi), key=lambda w: (w["sentence_index"], w["token_order"]))
    assert split_words[0]["lemma"] == "Hütte"


def test_e2e_07_step724_r2b_r2c_lost_reply_receipt_recovery_legacy_echo_and_malformed_200(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.24 R2b/R2c: Lost reply receipt recovery, duplicate idempotency, malformed 200, & legacy Haus echo."""
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    delete_btn = e2e_page.get_by_test_id("kw-btn-delete")

    # --- Part 1 (R2b): Real commit + dropped reply -> /session/save-receipt recovery -> Undo via restore_receipt ---
    zid_r2b = e2e_world.seed_two_sentence_session("20261227070503")
    e2e_world.open_desk(e2e_page, zid_r2b, wait_sse=True)
    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    e2e_world.flush_pending_saves(e2e_page)
    orig_id_r2b = sorted(e2e_world.get_words(zid_r2b), key=lambda w: w["sentence_index"])[0]["id"]

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Heim")
    delete_btn.click()

    orig_req_holder: list[dict] = []

    def _commit_then_drop(route) -> None:
        orig_req_holder.append(route.request.post_data_json or {})
        resp = route.fetch()
        assert resp.status == 200
        route.abort("failed")

    e2e_page.route("**/session/save", _commit_then_drop)
    try:
        save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
    finally:
        e2e_page.unroute("**/session/save")

    assert len(orig_req_holder) == 1
    orig_req = orig_req_holder[0]
    assert orig_req.get("save_request_id")
    # Real server already committed the deletion
    assert [(w["sentence_index"], w["lemma"]) for w in e2e_world.get_words(zid_r2b)] == [(2, "Baum")]

    # Dependent command (Export) stays blocked while Delete Save is unresolved
    export_hits: list[str] = []
    e2e_page.on("request", lambda req: export_hits.append(req.url) if "/session/export" in req.url else None)
    e2e_page.get_by_test_id("kw-btn-export").click()
    assert export_hits == []

    # Explicit Save resolves via /session/save-receipt with IDENTICAL original body and ZERO /session/save resend
    save_calls_during_recovery: list[dict] = []
    receipt_calls: list[tuple[dict, dict]] = []

    def _cap_save_during_rec(route) -> None:
        save_calls_during_recovery.append(route.request.post_data_json or {})
        route.continue_()

    def _cap_receipt(route) -> None:
        rb = route.request.post_data_json or {}
        resp = route.fetch()
        receipt_calls.append((rb, json.loads(resp.text())))
        route.fulfill(response=resp)

    e2e_page.route("**/session/save", _cap_save_during_rec)
    e2e_page.route("**/session/save-receipt", _cap_receipt)
    try:
        with e2e_page.expect_response(lambda r: "/session/save-receipt" in r.url and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        expect(save_btn).to_be_disabled()
    finally:
        e2e_page.unroute("**/session/save")
        e2e_page.unroute("**/session/save-receipt")

    assert save_calls_during_recovery == [], (
        f"Unexpected /session/save during receipt recovery: {save_calls_during_recovery}"
    )
    assert len(receipt_calls) == 1
    assert receipt_calls[0][0] == orig_req
    rec_data = receipt_calls[0][1].get("data") or receipt_calls[0][1]
    assert rec_data["status"] == "committed"
    assert rec_data["result"]["deleted_rows"][0]["target_lemma"] == "Heim"

    # Duplicate submit of the original request yields stored outcome with zero second mutation
    import urllib.request

    dup_req = urllib.request.Request(
        f"{e2e_world.base_url}/session/save",
        data=json.dumps(orig_req).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-API-Token": e2e_world.token},
        method="POST",
    )
    with urllib.request.urlopen(dup_req, timeout=10) as dup_resp:
        dup_json = json.loads(dup_resp.read().decode("utf-8"))
        assert (dup_json.get("data") or dup_json)["deleted_rows"][0]["target_lemma"] == "Heim"

    # Undo Delete after receipt recovery sends ONLY restore_receipt (NO inline restore) targeting Heim
    undo_reqs: list[dict] = []
    e2e_page.route(
        "**/session/save",
        lambda route: (undo_reqs.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        e2e_page.keyboard.press("Control+z")
        expect(save_btn).to_be_enabled()
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
    finally:
        e2e_page.unroute("**/session/save")

    assert len(undo_reqs) == 1
    u_delta = undo_reqs[0]["deltas"][0]
    assert u_delta["column"] == "_delete" and u_delta["value"] is False
    assert u_delta["target_lemma"] == "Heim"
    assert u_delta.get("restore_receipt") == orig_req["save_request_id"]
    assert "restore" not in u_delta
    r2b_words = sorted(e2e_world.get_words(zid_r2b), key=lambda w: w["sentence_index"])
    assert r2b_words[0]["id"] == orig_id_r2b and r2b_words[0]["lemma"] == "Heim" and r2b_words[0]["selected"] == 1

    # --- Part 2 (R2c + CODE-724-C2): Malformed HTTP 200 variants after real commit keep receipt recovery ---
    zid_mal = e2e_world.seed_two_sentence_session("20261227070504")
    e2e_world.open_desk(e2e_page, zid_mal)
    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    e2e_world.flush_pending_saves(e2e_page)
    row_mal = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    _step724_edit_cell(e2e_page, row_mal.get_by_test_id("kw-cell-lemma"), "Heim")
    delete_btn.click()

    def _commit_then_malformed_200(route) -> None:
        resp = route.fetch()
        assert resp.status == 200
        # Return top-level matching session_zid, but foreign rec.session_zid & missing coords (CODE-724-C2)
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "status": "success",
                "data": {
                    "status": "success",
                    "session_zid": zid_mal,
                    "deleted_rows": [{
                        "column": "_delete",
                        "sentence_idx": 1,
                        "token_order": 0,
                        "value": True,
                        "target_lemma": "Heim",
                        "restore": [{"lemma": "Heim", "session_zid": "99999999999999"}],
                    }],
                },
            }),
        )

    e2e_page.route("**/session/save", _commit_then_malformed_200)
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
    finally:
        e2e_page.unroute("**/session/save")

    # Next explicit Save MUST recover via /session/save-receipt (NOT resend Delete to /session/save)
    mal_save_resends: list[dict] = []
    e2e_page.route(
        "**/session/save",
        lambda route: (mal_save_resends.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/save-receipt" in r.url and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
    finally:
        e2e_page.unroute("**/session/save")
    assert mal_save_resends == []
    e2e_page.keyboard.press("Control+z")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    assert sorted(e2e_world.get_words(zid_mal), key=lambda w: w["sentence_index"])[0]["lemma"] == "Heim"

    # Also verify empty deleted_rows: [] on malformed HTTP 200 retains unresolvedDeletionSave
    _step724_edit_cell(e2e_page, row_mal.get_by_test_id("kw-cell-lemma"), "Haus")
    delete_btn.click()
    e2e_page.route(
        "**/session/save",
        lambda route: (
            route.fetch(),
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({
                    "status": "success",
                    "data": {"status": "success", "session_zid": zid_mal, "deleted_rows": []},
                }),
            ),
        ),
    )
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
    finally:
        e2e_page.unroute("**/session/save")
    with e2e_page.expect_response(lambda r: "/session/save-receipt" in r.url and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")

    # --- Part 3 (R2c Migration Rule 2): Legacy Haus echo + 4 negative binding/count/spelling variants ---
    zid_leg = e2e_world.seed_two_sentence_session("20261227070505")
    e2e_world.open_desk(e2e_page, zid_leg)
    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    e2e_world.flush_pending_saves(e2e_page)
    orig_id_leg = sorted(e2e_world.get_words(zid_leg), key=lambda w: w["sentence_index"])[0]["id"]
    row_leg = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    _step724_edit_cell(e2e_page, row_leg.get_by_test_id("kw-cell-lemma"), "Heim")
    delete_btn.click()

    e2e_page.route("**/session/save", lambda route: (route.fetch(), route.abort("failed")))
    try:
        save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
    finally:
        e2e_page.unroute("**/session/save")

    # Test 4 negative variants on /session/save-receipt copy before authentic legacy Haus echo
    variant_mode = {"mode": "bad_binding"}

    def _mutate_receipt_reply(route) -> None:
        resp = route.fetch()
        payload = json.loads(resp.text())
        inner = payload.get("data") or payload
        result = inner["result"]
        base_item = dict(result["deleted_rows"][0])
        base_rec = dict(base_item["restore"][0])
        mode = variant_mode["mode"]
        if mode == "bad_binding":
            base_item["target_lemma"] = "Haus"
            base_item["token_order"] = 99
            result["deleted_rows"] = [base_item]
        elif mode == "omit":
            result["deleted_rows"] = []
        elif mode == "duplicate":
            base_item["target_lemma"] = "Haus"
            result["deleted_rows"] = [base_item, dict(base_item)]
        elif mode == "unrelated_spelling":
            base_item["target_lemma"] = "Haus"
            base_rec["lemma"] = "Fremd"
            base_item["restore"] = [base_rec]
            result["deleted_rows"] = [base_item]
        elif mode == "legacy_echo":
            # Authentic Migration Rule 2 legacy receipt: target_lemma echoes Haus, single record is Heim
            base_item["target_lemma"] = "Haus"
            result["deleted_rows"] = [base_item]
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    e2e_page.route("**/session/save-receipt", _mutate_receipt_reply)
    try:
        for bad_mode in ("bad_binding", "omit", "duplicate", "unrelated_spelling"):
            variant_mode["mode"] = bad_mode
            with e2e_page.expect_response(lambda r: "/session/save-receipt" in r.url and r.status == 200):
                save_btn.click()
            e2e_page.wait_for_function(
                "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
            )
            assert [(w["sentence_index"], w["lemma"]) for w in e2e_world.get_words(zid_leg)] == [(2, "Baum")]

        # Authentic legacy Haus echo reconciles cleanly and derives Heim
        variant_mode["mode"] = "legacy_echo"
        with e2e_page.expect_response(lambda r: "/session/save-receipt" in r.url and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        expect(save_btn).to_be_disabled()
    finally:
        e2e_page.unroute("**/session/save-receipt")

    # Undo Delete after legacy-echo recovery restores Heim via restore_receipt
    e2e_page.keyboard.press("Control+z")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    leg_words = sorted(e2e_world.get_words(zid_leg), key=lambda w: w["sentence_index"])
    assert leg_words[0]["id"] == orig_id_leg and leg_words[0]["lemma"] == "Heim" and leg_words[0]["selected"] == 1


def test_e2e_07_step724_r2d_two_reversals_split_ordering_partial_failure_and_held_delete(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.24 R2d / D4: Two-reversal split ordering, write-1 & write-2 HTTP 400 failures, & held Delete."""
    zid = e2e_world.seed_two_sentence_session("20261227070506")
    e2e_world.open_desk(e2e_page, zid)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    delete_btn = e2e_page.get_by_test_id("kw-btn-delete")

    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    e2e_world.flush_pending_saves(e2e_page)
    orig_id = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])[0]["id"]

    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')

    def _rename_and_delete_save() -> None:
        _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Heim")
        delete_btn.click()
        expect(row0).to_be_hidden()
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        assert [(w["sentence_index"], w["lemma"]) for w in e2e_world.get_words(zid)] == [(2, "Baum")]

    # --- Part 1: Undo Delete + Undo Rename before saving -> single explicit Save splits into 2 ordered writes ---
    _rename_and_delete_save()
    view_events: list[str] = []
    save_seq: list[dict] = []

    def _track_view(route) -> None:
        view_events.append("client-view")
        route.continue_()

    def _track_save(route) -> None:
        body = route.request.post_data_json or {}
        save_seq.append(body)
        view_events.append(
            "save:" + ",".join(f"{d.get('column')}={d.get('value')}" for d in (body.get("deltas") or []))
        )
        route.continue_()

    e2e_page.route("**/api/v1/client-view", _track_view)
    e2e_page.route("**/session/save", _track_save)
    try:
        e2e_page.keyboard.press("Control+z")
        e2e_page.keyboard.press("Control+z")
        expect(row0).to_be_visible()
        expect(row0.get_by_test_id("kw-cell-lemma")).to_have_text("Haus")
        expect(save_btn).to_be_enabled()
        assert "client-view" not in view_events, f"Focus persisted prematurely before restore: {view_events}"

        save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
        expect(save_btn).to_be_disabled()
    finally:
        e2e_page.unroute("**/api/v1/client-view")
        e2e_page.unroute("**/session/save")

    assert len(save_seq) == 2, f"Expected 2 ordered saves, got {save_seq}"
    assert len(save_seq[0]["deltas"]) == 1
    assert save_seq[0]["deltas"][0]["column"] == "_delete" and save_seq[0]["deltas"][0]["value"] is False
    assert save_seq[0]["deltas"][0]["target_lemma"] == "Heim"
    assert len(save_seq[1]["deltas"]) == 1
    assert save_seq[1]["deltas"][0]["column"] == "WordSource" and save_seq[1]["deltas"][0]["value"] == "Haus"
    assert save_seq[1]["deltas"][0]["target_lemma"] == "Heim"
    if "client-view" in view_events:
        assert view_events.index("client-view") > view_events.index("save:_delete=False"), view_events

    w_after_split = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert (w_after_split[0]["id"], w_after_split[0]["lemma"], w_after_split[0]["selected"]) == (orig_id, "Haus", 1)

    # --- Part 2: First write (restore) fails with HTTP 503 -> ZERO second write, both intents retained ---
    _rename_and_delete_save()
    e2e_page.keyboard.press("Control+z")
    e2e_page.keyboard.press("Control+z")
    fail1_saves: list[dict] = []

    def _fail_first_write(route) -> None:
        fail1_saves.append(route.request.post_data_json or {})
        route.fulfill(
            status=503,
            content_type="application/json",
            body=json.dumps({"status": "error", "error_code": "SAVE_UNAVAILABLE", "message": "Write 1 down"}),
        )

    e2e_page.route("**/session/save", _fail_first_write)
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 503):
            save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
    finally:
        e2e_page.unroute("**/session/save")
    assert len(fail1_saves) == 1
    assert [(w["sentence_index"], w["lemma"]) for w in e2e_world.get_words(zid)] == [(2, "Baum")]

    # Retry succeeds and restores Haus cleanly
    save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    assert sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])[0]["lemma"] == "Haus"

    # --- Part 3: First write succeeds, second write gets HTTP 400 -> keeps rename pending, retry sends 0 restores ---
    _rename_and_delete_save()
    e2e_page.keyboard.press("Control+z")
    e2e_page.keyboard.press("Control+z")
    fail2_saves: list[dict] = []

    def _reject_second_write_400(route) -> None:
        body = route.request.post_data_json or {}
        fail2_saves.append(body)
        if len(fail2_saves) == 1:
            route.continue_()
        else:
            route.fulfill(
                status=400,
                content_type="application/json",
                body=json.dumps({
                    "status": "error",
                    "error_code": "INVALID_PAYLOAD",
                    "message": "Simulated dependent edit validation rejection",
                }),
            )

    e2e_page.route("**/session/save", _reject_second_write_400)
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 400):
            save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
    finally:
        e2e_page.unroute("**/session/save")

    assert len(fail2_saves) == 2
    # Storage has restored Heim; browser MUST keep pending Haus rename (NOT roll back to Heim!)
    w_mid = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert w_mid[0]["id"] == orig_id and w_mid[0]["lemma"] == "Heim"
    expect(row0.get_by_test_id("kw-cell-lemma")).to_have_text("Haus")
    pending_mid = json.loads(e2e_page.evaluate("() => window.getDeltas()"))
    assert len(pending_mid) == 1
    assert pending_mid[0]["column"] == "WordSource"
    assert pending_mid[0]["target_lemma"] == "Heim"
    assert pending_mid[0]["value"] == "Haus"

    # Retry Save sends ONLY the rename against Heim (ZERO duplicate restore!)
    retry_saves: list[dict] = []
    e2e_page.route(
        "**/session/save",
        lambda route: (retry_saves.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function("() => window.isDirty() === false")
    finally:
        e2e_page.unroute("**/session/save")
    assert len(retry_saves) == 1
    assert len(retry_saves[0]["deltas"]) == 1
    assert retry_saves[0]["deltas"][0]["column"] == "WordSource"
    assert retry_saves[0]["deltas"][0]["target_lemma"] == "Heim"
    assert retry_saves[0]["deltas"][0]["value"] == "Haus"
    assert sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])[0]["lemma"] == "Haus"

    # --- Part 4: Hold deletion reply after commit, Undo Delete while held -> delayed focus + preserves Undo ---
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Heim")
    delete_btn.click()
    e2e_page.evaluate(
        """() => {
            window.__origFetch724R2d = window.fetch;
            window.__r2dHeldHit = false;
            window.__r2dRelease = null;
            let caught = false;
            window.fetch = function(url, opts) {
                if (!caught && String(url).endsWith('/session/save')) {
                    caught = true;
                    return window.__origFetch724R2d.apply(this, arguments).then((realResp) => {
                        window.__r2dHeldHit = true;
                        return new Promise((resolve) => {
                            window.__r2dRelease = () => resolve(realResp);
                        });
                    });
                }
                return window.__origFetch724R2d.apply(this, arguments);
            };
        }"""
    )
    held_view_hits: list[str] = []
    e2e_page.route("**/api/v1/client-view", lambda r: (held_view_hits.append(r.url), r.continue_()))
    try:
        save_btn.click()
        e2e_page.wait_for_function("() => window.__r2dHeldHit === true")
        held_view_hits.clear()
        # Undo Delete while deletion reply is still held -> MUST NOT persist focus while word is absent!
        e2e_page.keyboard.press("Control+z")
        expect(row0).to_be_visible()
        assert held_view_hits == [], f"Focus saved while Delete reply was still in flight: {held_view_hits}"
        # Release held deletion reply -> newer Undo Delete stays pending against Heim
        e2e_page.evaluate("() => window.__r2dRelease()")
        e2e_page.wait_for_function(
            "() => { const d = JSON.parse(window.getDeltas()); "
            "return d.length === 1 && d[0].column === '_delete' && d[0].value === false "
            "&& d[0].target_lemma === 'Heim'; }"
        )
        expect(save_btn).to_be_enabled()
        assert held_view_hits == [], f"Focus persisted before restoration Save: {held_view_hits}"
    finally:
        e2e_page.unroute("**/api/v1/client-view")
        e2e_page.evaluate("() => { if (window.__origFetch724R2d) window.fetch = window.__origFetch724R2d; }")

    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    w_held_final = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert w_held_final[0]["id"] == orig_id and w_held_final[0]["lemma"] == "Heim" and w_held_final[0]["selected"] == 1

    # --- Part 5 (CODE-724-C1): flushPendingSaves() orders /session/save before /api/v1/client-view & awaits focus ---
    # 5a: Post-restore focus write MUST be awaited before flushPendingSaves() resolves
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Haus")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Heim")
    # Re-focus the source token AFTER cell edit (toggle off then on if row0 is already selected)
    haus_tok = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first
    haus_tok.click()
    with e2e_page.expect_response(lambda r: r.url.endswith("/api/v1/client-view") and r.status == 200):
        haus_tok.click()
    e2e_page.wait_for_function("() => window.AppState && window.AppState.activeTokenSelections.length > 0")
    with e2e_page.expect_response(lambda r: r.url.endswith("/api/v1/client-view") and r.status == 200):
        delete_btn.click()
    expect(row0).to_be_hidden()
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    e2e_page.keyboard.press("Control+z")
    expect(row0).to_be_visible()
    e2e_page.wait_for_function("() => window.AppState && window.AppState.activeTokenSelections.length > 0")

    e2e_page.evaluate(
        """() => {
            window.__origFetch724C1 = window.fetch;
            window.__c1Events = [];
            window.__c1ViewSeen = false;
            window.__c1ViewRelease = null;
            window.__c1FlushDone = false;
            window.fetch = function(url, opts) {
                const u = String(url);
                if (u.endsWith('/session/save')) {
                    const body = JSON.parse((opts && opts.body) || '{}');
                    const tag = (body.deltas || []).map(d => d.column + '=' + d.value).join(',');
                    window.__c1Events.push('save:' + tag);
                    return window.__origFetch724C1.apply(this, arguments);
                }
                if (u.endsWith('/api/v1/client-view')) {
                    window.__c1Events.push('client-view');
                    return window.__origFetch724C1.apply(this, arguments).then((realResp) => {
                        window.__c1ViewSeen = true;
                        return new Promise((resolve) => {
                            window.__c1ViewRelease = () => resolve(realResp);
                        });
                    });
                }
                return window.__origFetch724C1.apply(this, arguments);
            };
            window.flushPendingSaves().then(() => { window.__c1FlushDone = true; });
        }"""
    )
    try:
        e2e_page.wait_for_function("() => window.__c1ViewSeen === true")
        c1_mid = e2e_page.evaluate("() => ({events: window.__c1Events, flushDone: window.__c1FlushDone})")
        assert "save:_delete=false" in c1_mid["events"] and "client-view" in c1_mid["events"], c1_mid
        assert c1_mid["events"].index("save:_delete=false") < c1_mid["events"].index("client-view"), c1_mid
        assert c1_mid["flushDone"] is False, f"flushPendingSaves resolved before post-restore client-view: {c1_mid}"
        e2e_page.evaluate("() => window.__c1ViewRelease()")
        e2e_page.wait_for_function("() => window.__c1FlushDone === true")
    finally:
        e2e_page.evaluate(
            "() => { if (window.__c1ViewRelease) window.__c1ViewRelease(); "
            "if (window.__origFetch724C1) window.fetch = window.__origFetch724C1; }"
        )

    # 5b: Failed prior client-view MUST NOT flush ahead of /session/save restore during flushPendingSaves()
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Haus")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    _rename_and_delete_save()
    e2e_page.route(
        "**/api/v1/client-view",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"status": "error", "error_code": "VIEW_DOWN"}),
        ),
    )
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/api/v1/client-view") and r.status == 500):
            e2e_page.get_by_test_id("kw-tab-chip-1").click()
    finally:
        e2e_page.unroute("**/api/v1/client-view")

    e2e_page.keyboard.press("Control+z")
    c1b_events: list[str] = []

    def _track_c1b_view(route) -> None:
        c1b_events.append("client-view")
        route.continue_()

    def _track_c1b_save(route) -> None:
        body = route.request.post_data_json or {}
        c1b_events.append(
            "save:" + ",".join(f"{d.get('column')}={d.get('value')}" for d in (body.get("deltas") or []))
        )
        route.continue_()

    e2e_page.route("**/api/v1/client-view", _track_c1b_view)
    e2e_page.route("**/session/save", _track_c1b_save)
    try:
        e2e_world.flush_pending_saves(e2e_page)
    finally:
        e2e_page.unroute("**/api/v1/client-view")
        e2e_page.unroute("**/session/save")

    assert "save:_delete=False" in c1b_events and "client-view" in c1b_events, c1b_events
    assert c1b_events.index("save:_delete=False") < c1b_events.index("client-view"), c1b_events

    # 5c: Under unresolvedDeletionSave + failed client-view, flushPendingSaves() rejects WITHOUT flushing client-view
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Haus")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Heim")
    delete_btn.click()
    e2e_page.route("**/session/save", lambda route: (route.fetch(), route.abort("failed")))
    try:
        save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
    finally:
        e2e_page.unroute("**/session/save")

    e2e_page.route(
        "**/api/v1/client-view",
        lambda route: route.fulfill(
            status=500,
            content_type="application/json",
            body=json.dumps({"status": "error", "error_code": "VIEW_DOWN"}),
        ),
    )
    try:
        with e2e_page.expect_response(lambda r: r.url.endswith("/api/v1/client-view") and r.status == 500):
            e2e_page.get_by_test_id("kw-tab-chip-1").click()
    finally:
        e2e_page.unroute("**/api/v1/client-view")

    c1c_view_hits: list[str] = []
    e2e_page.route("**/api/v1/client-view", lambda r: (c1c_view_hits.append(r.url), r.continue_()))
    try:
        c1c_err = e2e_page.evaluate(
            "() => window.flushPendingSaves().then(() => null, (e) => String(e && e.message || e))"
        )
    finally:
        e2e_page.unroute("**/api/v1/client-view")
    assert c1c_err and "unresolved" in c1c_err.lower(), c1c_err
    assert c1c_view_hits == [], f"flushPendingSaves flushed client-view under unresolvedDeletionSave: {c1c_view_hits}"
    with e2e_page.expect_response(lambda r: "/session/save-receipt" in r.url and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")


def test_e2e_07_step724_r2e_r2h_beim_partial_membership_reused_row_id_and_multi_window(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.24 R2e/R2h: Beim shared-token selected/unselected siblings, reused row_id across tabs, & 2 windows."""
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    delete_btn = e2e_page.get_by_test_id("kw-btn-delete")

    # --- Part 1 (R2e): Beim (bei + der) partial membership on child + Overview + sort/filter + reconnect + reload ---
    zid_beim = "20261227070507"
    e2e_world.adapter.save_session(
        session_zid=zid_beim,
        slug=f"beim-r2e-{zid_beim}",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nBaum.",
        sentences=[
            {
                "session_zid": zid_beim, "sentence_index": 1,
                "sentence_source": "Beim Haus.", "sentence_destination": "У дома.",
            },
            {
                "session_zid": zid_beim, "sentence_index": 2,
                "sentence_source": "Baum.", "sentence_destination": "Дерево.",
            },
        ],
        words=[
            {
                "session_zid": zid_beim, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "bei",
                "pos": "ADP", "word_destination": "у", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid_beim, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "der",
                "pos": "DET", "word_destination": "этот", "word_provenance": "live:google", "selected": 1,
            },
            {
                "session_zid": zid_beim, "sentence_index": 1, "token_order": 1,
                "quotation": "Haus", "inflected_form": "Haus", "lemma": "Haus",
                "pos": "NOUN", "word_destination": "дом", "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid_beim, "sentence_index": 2, "token_order": 0,
                "quotation": "Baum", "inflected_form": "Baum", "lemma": "Baum",
                "pos": "NOUN", "word_destination": "дерево", "word_provenance": "live:google", "selected": 0,
            },
        ],
    )
    e2e_world.open_desk(e2e_page, zid_beim, wait_sse=True)
    # Select ONLY 'der' on Overview as well to verify both planes stay exact
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        _step724_row_by_lemma(e2e_page, "der").click()
    e2e_world.flush_pending_saves(e2e_page)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()

    orig_beim_ids = {w["lemma"]: w["id"] for w in e2e_world.get_words(zid_beim)}
    der_row = _step724_row_by_lemma(e2e_page, "der")
    expect(der_row).to_have_attribute("data-selected", "1")
    expect(_step724_row_by_lemma(e2e_page, "bei")).to_have_attribute("data-selected", "0")

    # Rename selected 'der' -> 'dieser', Delete, Save, Undo Delete, Save
    _step724_edit_cell(e2e_page, der_row.get_by_test_id("kw-cell-lemma"), "dieser")
    delete_btn.click()
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    assert {w["lemma"]: w["selected"] for w in e2e_world.get_words(zid_beim)} == {"bei": 0, "Haus": 0, "Baum": 0}

    e2e_page.keyboard.press("Control+z")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    after_der = {w["lemma"]: (w["id"], w["selected"]) for w in e2e_world.get_words(zid_beim)}
    assert after_der == {
        "bei": (orig_beim_ids["bei"], 0),
        "dieser": (orig_beim_ids["der"], 1),
        "Haus": (orig_beim_ids["Haus"], 0),
        "Baum": (orig_beim_ids["Baum"], 0),
    }

    # Check Overview exact membership, Selected filter, reconnect & reload
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    expect(_step724_row_by_lemma(e2e_page, "dieser")).to_have_attribute("data-selected", "1")
    expect(_step724_row_by_lemma(e2e_page, "bei")).to_have_attribute("data-selected", "0")
    e2e_page.get_by_test_id("kw-btn-filter-selected").click()
    expect(_step724_row_by_lemma(e2e_page, "dieser")).to_be_visible()
    expect(_step724_row_by_lemma(e2e_page, "bei")).to_be_hidden()
    e2e_page.get_by_test_id("kw-btn-filter-selected").click()

    e2e_page.evaluate(
        "() => window.reconcileStreamMembership({"
        "session: window.SSEBridge.getActiveZid(), "
        "connectionId: window.SSEBridge.getActiveConnectionId(), "
        "serverUrl: window.SSEBridge.getServerUrl()})"
    )
    expect(_step724_row_by_lemma(e2e_page, "dieser")).to_have_attribute("data-selected", "1")
    expect(_step724_row_by_lemma(e2e_page, "bei")).to_have_attribute("data-selected", "0")

    # Repeat for UNSELECTED Overview sibling 'bei' -> 'nahe': restore keeps Overview 'nahe'=0 & 'dieser'=1
    e2e_world.reload_desk(e2e_page)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    bei_row = _step724_row_by_lemma(e2e_page, "bei")
    expect(bei_row).to_have_attribute("data-selected", "0")
    # Select 'bei' on child tab only (Overview keeps ONLY 'dieser' selected and 'bei' unselected!)
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        bei_row.click(modifiers=["Control"])
    e2e_world.flush_pending_saves(e2e_page)
    _step724_edit_cell(e2e_page, bei_row.get_by_test_id("kw-cell-lemma"), "nahe")
    # Unselect 'dieser' on child tab briefly so Delete targets only 'nahe' (leaving Overview 'dieser'=1 untouched)
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        _step724_row_by_lemma(e2e_page, "dieser").click(modifiers=["Control"])
    e2e_world.flush_pending_saves(e2e_page)
    delete_btn.click()
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    e2e_page.keyboard.press("Control+z")
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    # Restore child 'dieser'=1, 'nahe'=0 (table row click toggles each row independently)
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        _step724_row_by_lemma(e2e_page, "nahe").click()
    e2e_world.flush_pending_saves(e2e_page)
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        _step724_row_by_lemma(e2e_page, "dieser").click()
    e2e_world.flush_pending_saves(e2e_page)
    after_bei = {w["lemma"]: (w["id"], w["selected"]) for w in e2e_world.get_words(zid_beim)}
    assert after_bei == {
        "nahe": (orig_beim_ids["bei"], 0),
        "dieser": (orig_beim_ids["der"], 1),
        "Haus": (orig_beim_ids["Haus"], 0),
        "Baum": (orig_beim_ids["Baum"], 0),
    }
    assert e2e_world.adapter.get_overview_selection_entries(zid_beim) == [(1, 0, "dieser")]
    e2e_world.reload_desk(e2e_page)
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    expect(_step724_row_by_lemma(e2e_page, "dieser")).to_have_attribute("data-selected", "1")
    expect(_step724_row_by_lemma(e2e_page, "nahe")).to_have_attribute("data-selected", "0")
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    expect(_step724_row_by_lemma(e2e_page, "dieser")).to_have_attribute("data-selected", "1")
    expect(_step724_row_by_lemma(e2e_page, "nahe")).to_have_attribute("data-selected", "0")

    # --- Part 2 (R2h): Reused row_id=0 on Tab 3 (Baum) + second active window SSE sync ---
    zid_r2h = e2e_world.seed_two_sentence_session("20261227070508")
    _, win2, _ = e2e_world.open_window()
    e2e_world.open_desk(e2e_page, zid_r2h, wait_sse=True)
    e2e_world.open_desk(win2, zid_r2h, wait_sse=True)

    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    e2e_world.flush_pending_saves(e2e_page)
    s1_row = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    _step724_edit_cell(e2e_page, s1_row.get_by_test_id("kw-cell-lemma"), "Heim")
    delete_btn.click()
    with e2e_page.expect_response(lambda r: r.url.endswith("/session/save") and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")

    # Switch to Tab 3 (Sentence 2, first displayed row = Baum) and verify reused row_id=0 isolation
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    baum_row = _step724_row_by_lemma(e2e_page, "Baum")
    expect(baum_row).to_be_visible()
    expect(baum_row).to_have_attribute("data-selected", "0")
    # Prove historyTargetMatches rejects reused row_id=0 on Sentence 2 (never aliases Sentence 1 Heim)
    reused_match = e2e_page.evaluate(
        """() => {
            const tr = document.querySelector('#lemma-table tbody tr[data-row-id]');
            const origId = tr.getAttribute('data-row-id');
            try {
                tr.setAttribute('data-row-id', '0');
                return window.historyTargetMatches(tr, {
                    row_id: 0, sentence_idx: 1, token_order: 0, target_lemma: 'Heim', column: '_delete'
                });
            } finally {
                tr.setAttribute('data-row-id', origId);
            }
        }"""
    )
    assert reused_match is False

    # Undo Delete & Redo Delete while viewing Tab 3 MUST NOT touch Baum or manufacture focus!
    e2e_page.keyboard.press("Control+z")
    expect(baum_row).to_be_visible()
    expect(baum_row).to_have_attribute("data-selected", "0")
    e2e_page.keyboard.press("Control+y")
    expect(baum_row).to_be_visible()
    expect(baum_row).to_have_attribute("data-selected", "0")
    e2e_page.keyboard.press("Control+z")
    expect(baum_row).to_have_attribute("data-selected", "0")

    # Toggle Baum selection in flight while Heim restore Save is held -> revision reconciles both cleanly
    e2e_page.evaluate(
        """() => {
            window.__origFetch724R2h = window.fetch;
            window.__r2hHeld = false;
            window.__r2hRelease = null;
            let caught = false;
            window.fetch = function(url, opts) {
                if (!caught && String(url).endsWith('/session/save')) {
                    caught = true;
                    return window.__origFetch724R2h.apply(this, arguments).then((realResp) => {
                        window.__r2hHeld = true;
                        return new Promise((resolve) => { window.__r2hRelease = () => resolve(realResp); });
                    });
                }
                return window.__origFetch724R2h.apply(this, arguments);
            };
        }"""
    )
    try:
        save_btn.click()
        e2e_page.wait_for_function("() => window.__r2hHeld === true")
        baum_row.click()
        expect(baum_row).to_have_attribute("data-selected", "1")
        e2e_page.evaluate("() => window.__r2hRelease()")
        e2e_page.wait_for_function("() => window.isDirty() === false")
    finally:
        e2e_page.evaluate("() => { if (window.__origFetch724R2h) window.fetch = window.__origFetch724R2h; }")

    assert [(w["sentence_index"], w["lemma"], w["selected"]) for w in sorted(
        e2e_world.get_words(zid_r2h), key=lambda w: w["sentence_index"]
    )] == [(1, "Heim", 1), (2, "Baum", 1)]
    # Window 2 stays synchronized with exact selection on reload
    e2e_world.reload_desk(win2)
    expect(_step724_row_by_lemma(win2, "Heim")).to_have_attribute("data-selected", "1")
    win2.get_by_test_id("kw-tab-chip-3").click()
    expect(_step724_row_by_lemma(win2, "Baum")).to_have_attribute("data-selected", "1")


def test_e2e_07_step724_r1e_r2a_native_capture_real_cli_and_persist_selection_bridge(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.24 R1e/R2a/D4: Real CLI edit-save through native capture/acknowledge and persist_selection bridge."""
    zid = e2e_world.seed_two_sentence_session("20261227070509")
    e2e_world.open_desk(e2e_page, zid)
    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    e2e_world.flush_pending_saves(e2e_page)
    orig_id = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])[0]["id"]
    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')

    # 1. R1e: Rename Haus -> Heim, exercise adverse captures, then real CLI edit-save + Undo roundtrip
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Heim")
    adverse = e2e_page.evaluate(
        """() => {
            const out = {};
            const s1 = window.captureSaveSnapshot();
            try { window.acknowledgeSaveSnapshot('[]', JSON.stringify({status: 'success'})); }
            catch (e) { out.staleErr = String(e.message || e); }
            window.abortSaveSnapshot();
            const s2 = window.captureSaveSnapshot();
            try { window.acknowledgeSaveSnapshot(s2, ''); }
            catch (e) { out.missingErr = String(e.message || e); }
            const s3 = window.captureSaveSnapshot();
            try { window.acknowledgeSaveSnapshot(s3, JSON.stringify({status: 'success', session_zid: 'wrong'})); }
            catch (e) { out.wrongSessionErr = String(e.message || e); }
            out.dirtyAfterAdverse = window.isDirty();
            out.captured = window.captureSaveSnapshot();
            return out;
        }"""
    )
    assert adverse["staleErr"] and "match" in adverse["staleErr"].lower()
    assert adverse["missingErr"] and "missing" in adverse["missingErr"].lower()
    assert adverse["wrongSessionErr"] and "mismatch" in adverse["wrongSessionErr"].lower()
    assert adverse["dirtyAfterAdverse"] is True

    d1_path = e2e_world.tmp_path / "r1e_step1.json"
    d1_path.write_text(adverse["captured"], encoding="utf-8")
    p1 = _step724_run_cli_edit_save(e2e_world.config_path, d1_path, zid=zid)
    assert p1.returncode == 0, p1.stderr
    still_dirty_1 = e2e_page.evaluate(
        "([s, r]) => window.acknowledgeSaveSnapshot(s, r)",
        [adverse["captured"], p1.stdout],
    )
    assert still_dirty_1 is False
    assert sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])[0]["lemma"] == "Heim"

    # Undo Rename -> capture -> real CLI -> ack -> Haus restored in SQLite
    e2e_page.keyboard.press("Control+z")
    snap_undo_r1 = e2e_page.evaluate("() => window.captureSaveSnapshot()")
    parsed_undo_r1 = json.loads(snap_undo_r1)
    assert len(parsed_undo_r1) == 1 and parsed_undo_r1[0]["target_lemma"] == "Heim"
    assert parsed_undo_r1[0]["value"] == "Haus"
    d2_path = e2e_world.tmp_path / "r1e_step2.json"
    d2_path.write_text(snap_undo_r1, encoding="utf-8")
    p2 = _step724_run_cli_edit_save(e2e_world.config_path, d2_path, zid=zid)
    assert p2.returncode == 0, p2.stderr
    assert e2e_page.evaluate("([s, r]) => window.acknowledgeSaveSnapshot(s, r)", [snap_undo_r1, p2.stdout]) is False
    assert sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])[0]["lemma"] == "Haus"

    # 2. R2a + D4 native two-reversal: Rename + Delete -> real CLI -> malformed ack guard -> real ack -> 2x Ctrl+Z
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Heim")
    e2e_page.get_by_test_id("kw-btn-delete").click()
    snap_del = e2e_page.evaluate("() => window.captureSaveSnapshot()")

    # Malformed deleted_rows on matching capture MUST reject without stranding the next captureSaveSnapshot
    mal_native_err = e2e_page.evaluate(
        """([s, z]) => {
            let err = null;
            try {
                window.acknowledgeSaveSnapshot(s, JSON.stringify({
                    status: 'success', session_zid: z, deleted_rows: []
                }));
            } catch (e) { err = String(e.message || e); }
            return { err, dirty: window.isDirty(), nextSnap: window.captureSaveSnapshot() };
        }""",
        [snap_del, zid],
    )
    assert mal_native_err["err"] is not None
    assert mal_native_err["dirty"] is True
    assert mal_native_err["nextSnap"] == snap_del

    d3_path = e2e_world.tmp_path / "r2a_del.json"
    d3_path.write_text(snap_del, encoding="utf-8")
    p3 = _step724_run_cli_edit_save(e2e_world.config_path, d3_path, zid=zid)
    assert p3.returncode == 0, p3.stderr
    assert e2e_page.evaluate("([s, r]) => window.acknowledgeSaveSnapshot(s, r)", [snap_del, p3.stdout]) is False
    assert [(w["sentence_index"], w["lemma"]) for w in e2e_world.get_words(zid)] == [(2, "Baum")]

    # Two reversals before native capture -> first capture MUST send ONLY restore Heim & return isDirty() === true
    e2e_page.keyboard.press("Control+z")
    e2e_page.keyboard.press("Control+z")
    snap_nat_restore = e2e_page.evaluate("() => window.captureSaveSnapshot()")
    parsed_nat_restore = json.loads(snap_nat_restore)
    assert len(parsed_nat_restore) == 1
    assert parsed_nat_restore[0]["column"] == "_delete" and parsed_nat_restore[0]["value"] is False
    assert parsed_nat_restore[0]["target_lemma"] == "Heim"

    d4_path = e2e_world.tmp_path / "r2a_restore.json"
    d4_path.write_text(snap_nat_restore, encoding="utf-8")
    p4 = _step724_run_cli_edit_save(e2e_world.config_path, d4_path, zid=zid)
    assert p4.returncode == 0, p4.stderr
    dirty_after_restore = e2e_page.evaluate(
        "([s, r]) => window.acknowledgeSaveSnapshot(s, r)",
        [snap_nat_restore, p4.stdout],
    )
    assert dirty_after_restore is True

    # Second native capture sends ONLY the pending rename Heim -> Haus and clears dirty
    snap_nat_rename = e2e_page.evaluate("() => window.captureSaveSnapshot()")
    parsed_nat_rename = json.loads(snap_nat_rename)
    assert len(parsed_nat_rename) == 1
    assert parsed_nat_rename[0]["column"] == "WordSource"
    assert parsed_nat_rename[0]["target_lemma"] == "Heim"
    assert parsed_nat_rename[0]["value"] == "Haus"
    d5_path = e2e_world.tmp_path / "r2a_rename.json"
    d5_path.write_text(snap_nat_rename, encoding="utf-8")
    p5 = _step724_run_cli_edit_save(e2e_world.config_path, d5_path, zid=zid)
    assert p5.returncode == 0, p5.stderr
    assert e2e_page.evaluate("([s, r]) => window.acknowledgeSaveSnapshot(s, r)", [snap_nat_rename, p5.stdout]) is False
    final_words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert final_words[0]["id"] == orig_id and final_words[0]["lemma"] == "Haus" and final_words[0]["selected"] == 1

    # 3. Automated persist_selection JS bridge (backed by real controller /session/save via sync XHR)
    _step724_edit_cell(e2e_page, row0.get_by_test_id("kw-cell-lemma"), "Heim")
    e2e_page.get_by_test_id("kw-btn-delete").click()
    bridge_res = e2e_page.evaluate(
        """async ({baseUrl, apiToken, sessionZid}) => {
            const origFetch = window.fetch;
            const origAhk = window.ahkCall;
            const bridgeActions = [];
            let injectMalformed = true;
            try {
                window.fetch = undefined;
                window.ahkCall = function(action, payload) {
                    bridgeActions.push(action);
                    if (action === 'persist_selection') {
                        if (injectMalformed) {
                            injectMalformed = false;
                            return JSON.stringify({
                                ok: true, status: 'success', session_zid: sessionZid, deleted_rows: []
                            });
                        }
                        const xhr = new XMLHttpRequest();
                        xhr.open('POST', baseUrl + '/session/save', false);
                        xhr.setRequestHeader('Content-Type', 'application/json');
                        if (apiToken) xhr.setRequestHeader('X-API-Token', apiToken);
                        xhr.send(payload);
                        return xhr.responseText;
                    }
                    return JSON.stringify({ok: true});
                };
                const badOk = await window.onSaveClick(false);
                const dirtyAfterBad = window.isDirty();
                const ok1 = await window.onSaveClick(false);
                const dirty1 = window.isDirty();
                window.undo();
                const ok2 = await window.onSaveClick(false);
                const dirty2 = window.isDirty();
                return {
                    badOk, dirtyAfterBad, ok1, dirty1, ok2, dirty2,
                    persistCount: bridgeActions.filter(a => a === 'persist_selection').length,
                };
            } finally {
                window.fetch = origFetch;
                window.ahkCall = origAhk;
            }
        }""",
        {"baseUrl": e2e_world.base_url, "apiToken": e2e_world.token, "sessionZid": zid},
    )
    assert bridge_res["badOk"] is False and bridge_res["dirtyAfterBad"] is True
    assert bridge_res["ok1"] is True and bridge_res["dirty1"] is False
    assert bridge_res["ok2"] is True and bridge_res["dirty2"] is False
    assert bridge_res["persistCount"] == 3
    bridge_words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert bridge_words[0]["id"] == orig_id and bridge_words[0]["lemma"] == "Heim" and bridge_words[0]["selected"] == 1

    # 4. Real working-TSV CLI edit-save outcome fed verbatim into captureSaveSnapshot / acknowledgeSaveSnapshot
    zid_tsv = e2e_world.seed_two_sentence_session("20261227070510")
    tsv_cfg_path = e2e_world.tmp_path / "r2a_tsv_cli_config.ini"
    cfg_text = e2e_world.config_path.read_text(encoding="utf-8").replace(
        "backend = sqlite", "backend = tsv"
    )
    assert "backend = tsv" in cfg_text
    tsv_cfg_path.write_text(cfg_text, encoding="utf-8")
    working_tsv = e2e_world.results_dir / f"{zid_tsv}-r2a-tsv.de.tsv"
    working_tsv.write_text(
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\tDeskSelected\n"
        "0\t1\tDas Haus ist neu.\tHaus\tHaus\tдом\t1\n"
        "0\t2\tDer Baum ist alt.\tBaum\tBaum\tдерево\t0\n",
        encoding="utf-8",
    )
    e2e_world.open_desk(e2e_page, zid_tsv)
    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    e2e_world.flush_pending_saves(e2e_page)
    # Working-TSV renders carry no SQLite word_id (D9); strip SQLite-only word_id metadata to match a TSV render.
    e2e_page.evaluate(
        """() => {
            document.querySelectorAll('#lemma-table tr[data-word-id]').forEach(tr => {
                tr.removeAttribute('data-word-id');
            });
            document.querySelectorAll('#lemma-table tr[data-occurrence-targets]').forEach(tr => {
                const tgts = JSON.parse(tr.getAttribute('data-occurrence-targets') || '[]');
                tgts.forEach(t => { if (t) delete t.word_id; });
                tr.setAttribute('data-occurrence-targets', JSON.stringify(tgts));
            });
            (window.WorkspaceTabs ? window.WorkspaceTabs.getCards() : []).forEach(c => {
                (c.words || []).forEach(w => {
                    delete w.word_id;
                    (w.occurrence_targets || []).forEach(t => { if (t) delete t.word_id; });
                });
            });
        }"""
    )
    tsv_row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    _step724_edit_cell(e2e_page, tsv_row0.get_by_test_id("kw-cell-lemma"), "Heim")
    e2e_page.get_by_test_id("kw-btn-delete").click()
    snap_tsv_del = e2e_page.evaluate("() => window.captureSaveSnapshot()")
    tsv_d1 = e2e_world.tmp_path / "r2a_tsv_del.json"
    tsv_d1.write_text(snap_tsv_del, encoding="utf-8")
    p_tsv1 = _step724_run_cli_edit_save(tsv_cfg_path, tsv_d1, zid=zid_tsv, tsv_path=working_tsv)
    assert p_tsv1.returncode == 0, p_tsv1.stderr
    assert e2e_page.evaluate(
        "([s, r]) => window.acknowledgeSaveSnapshot(s, r)", [snap_tsv_del, p_tsv1.stdout]
    ) is False
    del_tsv_lines = working_tsv.read_text(encoding="utf-8").splitlines()
    assert len(del_tsv_lines) == 2 and "\tBaum\tдерево\t0" in del_tsv_lines[1]

    e2e_page.keyboard.press("Control+z")
    snap_tsv_undo = e2e_page.evaluate("() => window.captureSaveSnapshot()")
    tsv_d2 = e2e_world.tmp_path / "r2a_tsv_undo.json"
    tsv_d2.write_text(snap_tsv_undo, encoding="utf-8")
    p_tsv2 = _step724_run_cli_edit_save(tsv_cfg_path, tsv_d2, zid=zid_tsv, tsv_path=working_tsv)
    assert p_tsv2.returncode == 0, p_tsv2.stderr
    assert e2e_page.evaluate(
        "([s, r]) => window.acknowledgeSaveSnapshot(s, r)", [snap_tsv_undo, p_tsv2.stdout]
    ) is False
    tsv_lines = working_tsv.read_text(encoding="utf-8").splitlines()
    assert len(tsv_lines) == 3 and "\tHeim\tдом\t1" in tsv_lines[1] and "\tBaum\tдерево\t0" in tsv_lines[2]


def _sa1b_helpers():
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import (
        _edit_cell_and_enter,
        _pending_deltas,
        _press_history_shortcut_outside_editor,
        _seed_beim_save_admission,
        _sorted_words,
        _wait_for_held_route,
        _wait_save_idle,
    )

    return (
        _edit_cell_and_enter,
        _pending_deltas,
        _press_history_shortcut_outside_editor,
        _seed_beim_save_admission,
        _sorted_words,
        _wait_for_held_route,
        _wait_save_idle,
    )


def _sa1b_window_a_reassign_beim(page_a, edit_cell_fn) -> None:
    save_a = page_a.get_by_test_id("kw-btn-save")
    edit_cell_fn(page_a, "kw-cell-lemma", "neben", row_index=0)
    with page_a.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_a.click()
    expect(save_a).to_be_disabled()

    edit_cell_fn(page_a, "kw-cell-lemma", "bei", row_index=1)
    with page_a.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_a.click()
    expect(save_a).to_be_disabled()


def test_save_admission_f10_ui_stale_edit_after_name_reuse_rejected(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F10 UI (Edit): Reused lemma name never redirects Window B translation edit to sibling word 2."""
    edit_cell, _pending, _shortcut, seed_beim, sorted_words, _wait_held, wait_idle = _sa1b_helpers()
    zid = "20261228060710"
    seed_beim(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    page_b = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_b, zid, wait_sse=True)
        w0 = sorted_words(e2e_world, zid)
        id_bei, id_der, id_baum = w0[0]["id"], w0[1]["id"], w0[2]["id"]

        # Window B stages translation edit on original bei (word 1) without saving yet
        edit_cell(page_b, "kw-cell-translation", "B-for-original-bei", row_index=0)

        # Window A renames bei -> neben, then der -> bei
        _sa1b_window_a_reassign_beim(e2e_page, edit_cell)
        assert [(w["id"], w["lemma"], w["word_destination"]) for w in sorted_words(e2e_world, zid)[:2]] == [
            (id_bei, "neben", "у"),
            (id_der, "bei", "этот"),
        ]

        # Window B submits Save -> MUST fail closed (400/409, never 200) and carry original word_id
        with page_b.expect_response(lambda r: "/session/save" in r.url) as reply:
            page_b.get_by_test_id("kw-btn-save").click()
        wait_idle(page_b)
        sent_deltas = (reply.value.request.post_data_json or {}).get("deltas") or []
        assert reply.value.status in (400, 409), (reply.value.status, sent_deltas)
        assert sent_deltas and sent_deltas[0].get("word_id") == id_bei, sent_deltas
        assert [(w["id"], w["lemma"], w["word_destination"]) for w in sorted_words(e2e_world, zid)] == [
            (id_bei, "neben", "у"),
            (id_der, "bei", "этот"),
            (id_baum, "Baum", "дерево"),
        ]
        # Window B retains the user's draft rather than silently clearing it
        expect(page_b.get_by_test_id("kw-cell-translation").nth(0)).to_have_text("B-for-original-bei")

        # Fresh correctly targeted control after reload updates ONLY word 2 (now 'bei')
        e2e_world.reload_desk(page_b)
        edit_cell(page_b, "kw-cell-translation", "fresh-for-word2", row_index=1)
        with page_b.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            page_b.get_by_test_id("kw-btn-save").click()
        assert [(w["id"], w["lemma"], w["word_destination"]) for w in sorted_words(e2e_world, zid)[:2]] == [
            (id_bei, "neben", "у"),
            (id_der, "bei", "fresh-for-word2"),
        ]
        e2e_world.reload_desk(e2e_page)
        assert e2e_page.get_by_test_id("kw-cell-translation").all_inner_texts() == ["у", "fresh-for-word2"]
    finally:
        page_b.close()


def test_save_admission_f10_ui_stale_delete_after_name_reuse_rejected(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F10 UI (Delete): Reused lemma name never allows Window B stale deletion to remove sibling word 2."""
    edit_cell, _pending, _shortcut, seed_beim, sorted_words, _wait_held, wait_idle = _sa1b_helpers()
    zid = "20261228060711"
    seed_beim(e2e_world, zid)
    assert e2e_world.adapter.update_word_selection(
        zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
    ) is True
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    page_b = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_b, zid, wait_sse=True)
        w0 = sorted_words(e2e_world, zid)
        id_bei, id_der, id_baum = w0[0]["id"], w0[1]["id"], w0[2]["id"]

        # Window B selects row 0 (bei) and prepares Delete locally without saving
        page_b.get_by_test_id("kw-lemma-row").first.click()
        page_b.get_by_test_id("kw-btn-delete").click()
        expect(page_b.get_by_test_id("kw-btn-save")).to_be_enabled()

        # Window A renames bei -> neben, then der -> bei
        _sa1b_window_a_reassign_beim(e2e_page, edit_cell)
        assert e2e_world.adapter.get_overview_selection_entries(zid) == [(1, 0, "bei")]

        # Window B clicks Save -> MUST fail closed (400/409, never deleting word 2) and carry original word_id
        with page_b.expect_response(lambda r: "/session/save" in r.url) as reply:
            page_b.get_by_test_id("kw-btn-save").click()
        wait_idle(page_b)
        sent_deltas = (reply.value.request.post_data_json or {}).get("deltas") or []
        del_deltas = [d for d in sent_deltas if d.get("column") == "_delete"]
        assert reply.value.status in (400, 409), (reply.value.status, sent_deltas)
        assert del_deltas and del_deltas[0].get("word_id") == id_bei, sent_deltas
        assert [(w["id"], w["lemma"], w["word_destination"]) for w in sorted_words(e2e_world, zid)] == [
            (id_bei, "neben", "у"),
            (id_der, "bei", "этот"),
            (id_baum, "Baum", "дерево"),
        ]
        assert e2e_world.adapter.get_overview_selection_entries(zid) == [(1, 0, "bei")]

        # Both windows show both surviving rows after reload; fresh Delete of word 1 succeeds cleanly
        e2e_world.reload_desk(e2e_page)
        e2e_world.reload_desk(page_b)
        assert e2e_page.get_by_test_id("kw-cell-lemma").all_inner_texts() == ["neben", "bei"]
        assert page_b.get_by_test_id("kw-cell-lemma").all_inner_texts() == ["neben", "bei"]

        page_b.get_by_test_id("kw-lemma-row").first.click()
        e2e_world.flush_pending_saves(page_b)
        page_b.get_by_test_id("kw-btn-delete").click()
        with page_b.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            page_b.get_by_test_id("kw-btn-save").click()
        assert [(w["id"], w["lemma"]) for w in sorted_words(e2e_world, zid)] == [
            (id_der, "bei"),
            (id_baum, "Baum"),
        ]
    finally:
        page_b.close()


def test_save_admission_f10_ui_delayed_selection_after_name_reuse_rejected(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F10 UI (Select): Delayed selection for original bei cannot select sibling word 2 after name reuse."""
    edit_cell, _pending, _shortcut, seed_beim, sorted_words, wait_held, _wait_idle = _sa1b_helpers()
    zid = "20261228060712"
    seed_beim(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    page_b = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_b, zid, wait_sse=True)
        w0 = sorted_words(e2e_world, zid)
        id_bei, id_der = w0[0]["id"], w0[1]["id"]

        # Hold Window B's delayed selection save for row 0 (bei)
        held: list = []
        handled = False
        page_b.route("**/session/save", lambda route: held.append(route))
        try:
            page_b.get_by_test_id("kw-lemma-row").first.click()
            wait_held(page_b, held, 1)
            held_deltas = (held[0].request.post_data_json or {}).get("deltas") or []

            # Window A renames bei -> neben, then der -> bei while B's selection request is in flight
            _sa1b_window_a_reassign_beim(e2e_page, edit_cell)

            resp = held[0].fetch()
            held[0].fulfill(response=resp)
            handled = True
            assert resp.status in (400, 409), (resp.status, held_deltas)
            assert held_deltas and held_deltas[0].get("word_id") == id_bei, held_deltas
        finally:
            if held and not handled:
                held[0].abort("failed")
            page_b.unroute("**/session/save")

        # Neither sibling is selected in SQLite or Overview, and Window A shows no false selection
        after = sorted_words(e2e_world, zid)
        assert [(w["id"], w["lemma"], w["selected"]) for w in after[:2]] == [
            (id_bei, "neben", 0),
            (id_der, "bei", 0),
        ]
        assert e2e_world.adapter.get_overview_selection_entries(zid) == []
        expect(e2e_page.get_by_test_id("kw-lemma-row").nth(1)).to_have_attribute("data-selected", "0")

        # Fresh deliberate selection after reload selects ONLY word 2 (now 'bei')
        e2e_world.reload_desk(page_b)
        with page_b.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            page_b.get_by_test_id("kw-lemma-row").nth(1).click()
        after_ctrl = sorted_words(e2e_world, zid)
        assert [(w["id"], w["lemma"], w["selected"]) for w in after_ctrl[:2]] == [
            (id_bei, "neben", 0),
            (id_der, "bei", 1),
        ]
        e2e_world.reload_desk(e2e_page)
        expect(e2e_page.get_by_test_id("kw-lemma-row").nth(0)).to_have_attribute("data-selected", "0")
        expect(e2e_page.get_by_test_id("kw-lemma-row").nth(1)).to_have_attribute("data-selected", "1")
    finally:
        page_b.close()


def test_save_admission_f10_ui_undo_delete_restore_sibling_collision_returns_409(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F10 UI (Undo restore): Restoring deleted bei after Window B renames der -> bei returns 409 with zero dupes."""
    edit_cell, _pending, shortcut, seed_beim, sorted_words, _wait_held, wait_idle = _sa1b_helpers()
    zid = "20261228060713"
    seed_beim(e2e_world, zid)
    assert e2e_world.adapter.update_word_selection(
        zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
    ) is True
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    page_b = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_b, zid, wait_sse=True)
        w0 = sorted_words(e2e_world, zid)
        id_der, id_baum = w0[1]["id"], w0[2]["id"]

        # Window A selects and deletes bei (word 1) and saves cleanly
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-lemma-row").first.click()
        e2e_world.flush_pending_saves(e2e_page)
        e2e_page.get_by_test_id("kw-btn-delete").click()
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-save").click()
        expect(e2e_page.get_by_test_id("kw-btn-save")).to_be_disabled()
        assert [(w["id"], w["lemma"]) for w in sorted_words(e2e_world, zid)] == [
            (id_der, "der"),
            (id_baum, "Baum"),
        ]

        # Window B reloads to see surviving der, renames der -> bei, and saves cleanly
        e2e_world.reload_desk(page_b)
        edit_cell(page_b, "kw-cell-lemma", "bei", row_index=0)
        with page_b.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            page_b.get_by_test_id("kw-btn-save").click()
        assert [(w["id"], w["lemma"], w["word_destination"]) for w in sorted_words(e2e_world, zid)] == [
            (id_der, "bei", "этот"),
            (id_baum, "Baum", "дерево"),
        ]
        assert e2e_world.adapter.get_overview_selection_entries(zid) == [(1, 0)]

        # Window A executes Undo (Ctrl+Z) and clicks Save -> MUST return HTTP 409 ROW_STALE (never 500 or 200)
        shortcut(e2e_page, "Control+z")
        expect(e2e_page.get_by_test_id("kw-btn-save")).to_be_enabled()
        with e2e_page.expect_response(lambda r: "/session/save" in r.url) as undo_reply:
            e2e_page.get_by_test_id("kw-btn-save").click()
        wait_idle(e2e_page)
        assert undo_reply.value.status == 409, (undo_reply.value.status, undo_reply.value.text())
        assert (undo_reply.value.json() or {}).get("error_code") == "ROW_STALE"

        # Definite 409 conflict must NOT wedge Window A into an unresolved deletion receipt fence:
        # abandoning the conflicting Undo via Redo (Ctrl+Y) must return cleanly to non-dirty without /save-receipt
        receipt_calls: list[str] = []
        e2e_page.on(
            "request",
            lambda req: receipt_calls.append(req.url) if "/session/save-receipt" in req.url else None,
        )
        shortcut(e2e_page, "Control+y")
        assert e2e_page.evaluate("() => window.isDirty()") is False, (
            "Definite 409 conflict wedged unresolved deletion fence after Redo"
        )
        flush_after_redo = e2e_page.evaluate("() => window.flushPendingSaves().then(() => true, () => false)")
        assert flush_after_redo is True and receipt_calls == [], (flush_after_redo, receipt_calls)

        # Cold SQLite and Overview preserve word 2 unchanged with zero duplicate bei rows
        after = sorted_words(e2e_world, zid)
        assert [(w["id"], w["lemma"], w["word_destination"]) for w in after] == [
            (id_der, "bei", "этот"),
            (id_baum, "Baum", "дерево"),
        ]
        assert e2e_world.adapter.get_overview_selection_entries(zid) == [(1, 0)]

        e2e_world.reload_desk(e2e_page)
        e2e_world.reload_desk(page_b)
        assert e2e_page.get_by_test_id("kw-cell-lemma").all_inner_texts() == ["bei"]
        assert page_b.get_by_test_id("kw-cell-lemma").all_inner_texts() == ["bei"]
    finally:
        page_b.close()


def test_save_admission_f15_ui_lost_rename_reply_then_undo_blocks_dependent_actions(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F15 UI: Lost rename 200 + Undo to empty local diff stays dirty/recoverable and blocks Delete/dependent ops."""
    edit_cell, _pending, shortcut, _seed_beim, sorted_words, wait_held, wait_idle = _sa1b_helpers()
    zid = e2e_world.seed_two_sentence_session("20261228060715")
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")

    # Pre-select row 0 cleanly so clicking Delete tests the unresolved-Save fence with zero extra selection deltas
    e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]').first.click()
    e2e_world.flush_pending_saves(e2e_page)
    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    expect(row0).to_have_attribute("data-selected", "1")

    # Commit Haus -> Heim in SQLite, then drop ONLY response delivery
    edit_cell(e2e_page, "kw-cell-lemma", "Heim")
    held: list = []
    e2e_page.route("**/session/save", lambda route: held.append(route))
    try:
        e2e_page.evaluate("() => { window.__f15Save = window.onSaveClick(false); }")
        wait_held(e2e_page, held, 1)
        resp = held[0].fetch()
        assert resp.status == 200
        assert [w["lemma"] for w in sorted_words(e2e_world, zid)] == ["Heim", "Baum"]
        held[0].abort("failed")
        wait_idle(e2e_page)
    finally:
        e2e_page.unroute("**/session/save")

    # Undo back to Haus -> local diff is empty [], yet durable state is unresolved!
    shortcut(e2e_page, "Control+z")
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Haus")

    assert e2e_page.evaluate("() => window.isDirty()") is True, "False clean after Undo over lost rename reply"
    expect(save_btn).to_be_enabled()
    flush_ok = e2e_page.evaluate("() => window.flushPendingSaves().then(() => true, () => false)")
    assert flush_ok is False, "flushPendingSaves must reject while ordinary Save outcome is unresolved"

    # Dependent commands (Delete, Export, Re-text, Re-word) MUST be blocked without mutating or dispatching
    dep_reqs: list[str] = []

    def _record_dep(req) -> None:
        if any(ep in req.url for ep in ("/session/export", "/session/retext", "/session/reword")):
            dep_reqs.append(req.url)

    e2e_page.on("request", _record_dep)
    e2e_page.get_by_test_id("kw-btn-delete").click()
    expect(row0).to_be_visible()
    e2e_page.get_by_test_id("kw-btn-export").click()
    e2e_page.get_by_test_id("kw-btn-retext").click()
    e2e_page.get_by_test_id("kw-btn-reword").click()
    e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    assert dep_reqs == [], f"Dependent requests dispatched over unresolved Save: {dep_reqs}"
    assert [w["lemma"] for w in sorted_words(e2e_world, zid)] == ["Heim", "Baum"]

    # Deliberate recovery via Save reconciles Heim and persists user's requested reversal back to Haus
    save_btn.click()
    wait_idle(e2e_page)
    if e2e_page.evaluate("() => window.isDirty()") is True:
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_btn.click()
        wait_idle(e2e_page)
    expect(save_btn).to_be_disabled()
    assert e2e_page.evaluate("() => window.isDirty()") is False
    assert [w["lemma"] for w in sorted_words(e2e_world, zid)] == ["Haus", "Baum"]

    # Reopen confirms Haus, and Redo remains valid
    shortcut(e2e_page, "Control+y")
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    assert [w["lemma"] for w in sorted_words(e2e_world, zid)] == ["Heim", "Baum"]
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")


def test_save_admission_f16_ui_concurrent_same_field_409_draft_and_safe_undo(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F16 UI (owner-locked): Stale same-field write returns 409, keeps draft, shows committed value, blocks Undo."""
    edit_cell, _pending, shortcut, _seed_beim, sorted_words, _wait_held, wait_idle = _sa1b_helpers()
    zid = e2e_world.seed_two_sentence_session("20261228060716")
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    page_b = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_b, zid, wait_sse=True)

        # Window B starts editing Haus translation; Window A edits and saves same field first
        edit_cell(page_b, "kw-cell-translation", "draft-B")
        edit_cell(e2e_page, "kw-cell-translation", "written-A")
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-save").click()
        assert sorted_words(e2e_world, zid)[0]["word_destination"] == "written-A"
        expect(page_b.get_by_test_id("kw-cell-translation").first).to_have_text("draft-B")

        # Window B saves stale draft-B -> MUST receive HTTP 409 ROW_STALE, retain draft-B, and show written-A
        with page_b.expect_response(lambda r: "/session/save" in r.url) as stale_reply:
            page_b.get_by_test_id("kw-btn-save").click()
        wait_idle(page_b)
        assert stale_reply.value.status == 409, (stale_reply.value.status, stale_reply.value.text())
        assert (stale_reply.value.json() or {}).get("error_code") == "ROW_STALE"
        assert sorted_words(e2e_world, zid)[0]["word_destination"] == "written-A"
        expect(page_b.get_by_test_id("kw-cell-translation").first).to_have_text("draft-B")
        visible_text = page_b.locator("body").inner_text()
        assert "written-A" in visible_text, (
            f"Current durable value 'written-A' not shown in UI feedback: {visible_text}"
        )

        # Window B local Undo MUST NEVER silently overwrite Window A's committed written-A back to 'дом'
        shortcut(page_b, "Control+z")
        if not page_b.get_by_test_id("kw-btn-save").is_disabled():
            with page_b.expect_response(lambda r: "/session/save" in r.url) as undo_reply:
                page_b.get_by_test_id("kw-btn-save").click()
            wait_idle(page_b)
            assert undo_reply.value.status == 409, (undo_reply.value.status, undo_reply.value.text())
        assert sorted_words(e2e_world, zid)[0]["word_destination"] == "written-A"

        e2e_world.reload_desk(e2e_page)
        e2e_world.reload_desk(page_b)
        expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("written-A")
        expect(page_b.get_by_test_id("kw-cell-translation").first).to_have_text("written-A")

        # Positive controls: independent fields on same row + independent session succeed concurrently
        zid_ind = e2e_world.seed_two_sentence_session("20261228060717")
        zid_other = e2e_world.seed_two_sentence_session("20261228060718")
        e2e_world.open_desk(e2e_page, zid_ind, wait_sse=True)
        e2e_world.open_desk(page_b, zid_ind, wait_sse=True)

        edit_cell(page_b, "kw-cell-lemma", "Heim")
        edit_cell(e2e_page, "kw-cell-translation", "dom-A")
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-save").click()
        with page_b.expect_response(lambda r: "/session/save" in r.url) as ind_reply:
            page_b.get_by_test_id("kw-btn-save").click()
        assert ind_reply.value.status == 200, (ind_reply.value.status, ind_reply.value.text())
        assert [(w["lemma"], w["word_destination"]) for w in sorted_words(e2e_world, zid_ind)] == [
            ("Heim", "dom-A"),
            ("Baum", "дерево"),
        ]

        e2e_world.open_desk(page_b, zid_other, wait_sse=True)
        edit_cell(page_b, "kw-cell-translation", "other-session-ok")
        with page_b.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            page_b.get_by_test_id("kw-btn-save").click()
        assert sorted_words(e2e_world, zid_other)[0]["word_destination"] == "other-session-ok"
    finally:
        page_b.close()


def test_save_admission_f17_ui_delete_commits_active_edit_and_respects_save_fence(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F17/D12 UI RED: onDeleteClick commits/validates active inline edit first & refuses over unresolved Save."""
    edit_cell, pending_deltas, shortcut, _seed_beim, sorted_words, wait_held, wait_idle = _sa1b_helpers()

    # 1. Active valid inline translation edit (editor open, no Enter) -> programmatic onDeleteClick commits edit first
    zid_a = e2e_world.seed_two_sentence_session("20261228151110")
    e2e_world.open_desk(e2e_page, zid_a, wait_sse=True)
    row0 = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0.click()
    e2e_world.flush_pending_saves(e2e_page)
    row0.get_by_test_id("kw-cell-translation").dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill("edited-before-delete")
    # Invoke onDeleteClick while editor is still active (simulating Delete command before blur)
    e2e_page.evaluate("() => window.onDeleteClick()")
    expect(row0).to_be_hidden()
    deltas_after_del = pending_deltas(e2e_page)
    assert e2e_page.get_by_test_id("kw-cell-editor").count() == 0, (
        "onDeleteClick left inline editor open without committing active edit"
    )
    assert any(
        d.get("column") == "WordDestination" and d.get("value") == "edited-before-delete"
        for d in deltas_after_del
    ), f"onDeleteClick dropped active inline edit from pending deltas: {deltas_after_del}"
    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as save_del_reply:
        e2e_page.get_by_test_id("kw-btn-save").click()
    assert save_del_reply.value.status == 200, (
        "onDeleteClick must commit active edit before Delete so Save succeeds: "
        f"status={save_del_reply.value.status} req={save_del_reply.value.request.post_data_json}"
    )
    wait_idle(e2e_page)
    # Undo Delete + Save MUST restore the committed translation 'edited-before-delete', and Baum stays untouched
    shortcut(e2e_page, "Control+z")
    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as save_del_reply:
        e2e_page.get_by_test_id("kw-btn-save").click()
    assert save_del_reply.value.status == 200, (
        "onDeleteClick must commit active edit before Delete so Save succeeds: "
        f"status={save_del_reply.value.status} req={save_del_reply.value.request.post_data_json}"
    )
    wait_idle(e2e_page)
    words_a = sorted_words(e2e_world, zid_a)
    assert words_a[0]["word_destination"] == "edited-before-delete", (
        f"onDeleteClick did not commit active inline edit before deleting: {words_a}"
    )
    assert words_a[1]["lemma"] == "Baum" and words_a[1]["word_destination"] == "дерево"

    # 2. Active INVALID blank lemma in editor -> onDeleteClick validates first & refuses blind delete
    zid_b = e2e_world.seed_two_sentence_session("20261228151111")
    e2e_world.open_desk(e2e_page, zid_b, wait_sse=True)
    row0_b = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0_b.click()
    e2e_world.flush_pending_saves(e2e_page)
    row0_b.get_by_test_id("kw-cell-lemma").dblclick()
    editor_b = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor_b).to_be_visible()
    editor_b.fill("   ")
    e2e_page.evaluate("() => window.onDeleteClick()")
    expect(row0_b).to_be_visible()
    assert [w["lemma"] for w in sorted_words(e2e_world, zid_b)] == ["Haus", "Baum"]

    # 3. Unresolved ordinary Save fence -> Delete refuses execution without hiding or deleting selected row
    zid_c = e2e_world.seed_two_sentence_session("20261228151112")
    e2e_world.open_desk(e2e_page, zid_c, wait_sse=True)
    row0_c = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0_c.click()
    e2e_world.flush_pending_saves(e2e_page)
    edit_cell(e2e_page, "kw-cell-lemma", "Heim")

    held: list = []
    e2e_page.route(
        "**/session/save",
        lambda route: held.append(route) if not held else route.continue_(),
    )
    try:
        e2e_page.evaluate("() => { window.__f17DelSave = window.onSaveClick(false); }")
        wait_held(e2e_page, held, 1)
        resp_c = held[0].fetch()
        assert resp_c.status == 200
        held[0].abort("failed")
        wait_idle(e2e_page)
    finally:
        e2e_page.unroute("**/session/save")

    e2e_page.get_by_test_id("kw-btn-delete").click()
    expect(row0_c).to_be_visible()
    assert [w["lemma"] for w in sorted_words(e2e_world, zid_c)] == ["Heim", "Baum"]


def test_save_admission_4_1_real_transports_http_native_cli_sqlite_and_export(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Task 4.1 real transports: HTTP, native bridge, working TSV CLI & SQLite reject bad edits & export cleanly."""
    import csv

    edit_cell, _pending, _shortcut, _seed_beim, sorted_words, _wait_held, wait_idle = _sa1b_helpers()

    def _read_fav_rows(zid_val: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for path in sorted(e2e_world.favorites_dir.rglob(f"{zid_val}*.tsv")):
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for rec in csv.DictReader(stream, delimiter="\t"):
                    out.append((rec.get("WordSource", ""), rec.get("WordDestination", "")))
        return out

    # 1. Real HTTP + SQLite: rejected blank lemma, unknown selection & duplicate leave selected Haus intact for export
    zid_http = e2e_world.seed_two_sentence_session("20261228154101")
    e2e_world.open_desk(e2e_page, zid_http, wait_sse=True)
    e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]').click()
    e2e_world.flush_pending_saves(e2e_page)
    w0 = sorted_words(e2e_world, zid_http)
    assert w0[0]["selected"] == 1 and w0[1]["selected"] == 0

    for bad_deltas in (
        [{"row_id": 0, "word_id": w0[0]["id"], "sentence_idx": 1, "token_order": 0,
          "target_lemma": "Haus", "column": "WordSource", "value": "   "}],
        [{"row_id": 0, "word_id": w0[0]["id"], "sentence_idx": 1, "token_order": 0,
          "target_lemma": "Haus", "column": "DeskSelected", "value": "oops"}],
        [
            {"row_id": 0, "word_id": w0[0]["id"], "sentence_idx": 1, "token_order": 0,
             "target_lemma": "Haus", "column": "WordSource", "value": "Heim"},
            {"row_id": 0, "word_id": w0[0]["id"], "sentence_idx": 1, "token_order": 0,
             "target_lemma": "Haus", "column": "WordSource", "value": "Hof"},
        ],
    ):
        st, pay = e2e_world.api_request("POST", "/session/save", {
            "session_zid": zid_http, "language": "de", "deltas": bad_deltas,
        })
        assert st == 400 and pay.get("error_code") == "INVALID_PAYLOAD", (st, pay)

    assert sorted_words(e2e_world, zid_http) == w0
    e2e_world.reload_desk(e2e_page)
    with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-export").click()
    assert _read_fav_rows(zid_http) == [("Haus", "дом")]

    # 2. Real Native Bridge (persist_selection refusal + uncertainty + valid 200 + capture/acknowledge)
    zid_nat = e2e_world.seed_two_sentence_session("20261228154102")
    e2e_world.open_desk(e2e_page, zid_nat, wait_sse=True)
    e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]').click()
    e2e_world.flush_pending_saves(e2e_page)
    edit_cell(e2e_page, "kw-cell-lemma", "Heim")
    nat_res = e2e_page.evaluate(
        """async ({baseUrl, apiToken, sessionZid}) => {
            const origFetch = window.fetch;
            const origAhk = window.ahkCall;
            let step = 0;
            try {
                window.fetch = undefined;
                window.ahkCall = (action, payload) => {
                    if (action !== 'persist_selection') return JSON.stringify({ok: true});
                    step += 1;
                    if (step === 1) {
                        return JSON.stringify({
                            ok: false, outcome: 'refused', uncertain: false,
                            http_status: 409, error_code: 'ROW_STALE', error: 'refused 409',
                        });
                    }
                    if (step === 2) {
                        return JSON.stringify({
                            ok: false, outcome: 'uncertain', uncertain: true,
                            http_status: 0, error_code: 'TRANSPORT_UNCERTAIN', error: 'timeout',
                        });
                    }
                    const xhr = new XMLHttpRequest();
                    xhr.open('POST', baseUrl + '/session/save', false);
                    xhr.setRequestHeader('Content-Type', 'application/json');
                    xhr.setRequestHeader('X-API-Token', apiToken);
                    xhr.send(payload);
                    return xhr.responseText;
                };
                const r1 = await window.onSaveClick(false);
                const d1 = window.isDirty();
                const r2 = await window.onSaveClick(false);
                const d2 = window.isDirty();
                const r3 = await window.onSaveClick(false);
                const d3 = window.isDirty();
                return { r1, d1, r2, d2, r3, d3, step };
            } finally {
                window.fetch = origFetch;
                window.ahkCall = origAhk;
            }
        }""",
        {"baseUrl": e2e_world.base_url, "apiToken": e2e_world.token, "sessionZid": zid_nat},
    )
    assert nat_res == {"r1": False, "d1": True, "r2": False, "d2": True, "r3": True, "d3": False, "step": 3}, nat_res
    assert [w["lemma"] for w in sorted_words(e2e_world, zid_nat)] == ["Heim", "Baum"]
    e2e_world.reload_desk(e2e_page)
    with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-export").click()
    assert _read_fav_rows(zid_nat) == [("Heim", "дом")]

    # 3. Real Working TSV CLI (edit-save subprocess): rejected bad edits leave bytes intact; valid edit exports cleanly
    zid_cli = "20261228154103"
    tsv_cfg_path = e2e_world.tmp_path / "t41_tsv_cli_config.ini"
    tsv_cfg_path.write_text(
        e2e_world.config_path.read_text(encoding="utf-8").replace("backend = sqlite", "backend = tsv"),
        encoding="utf-8",
    )
    working_tsv = e2e_world.results_dir / f"{zid_cli}-t41-cli.de.tsv"
    initial_tsv = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\tDeskSelected\n"
        "0\t1\tDas Haus ist neu.\tHaus\tHaus\tдом\t1\n"
        "0\t2\tDer Baum ist alt.\tBaum\tBaum\tдерево\t0\n"
    )
    working_tsv.write_text(initial_tsv, encoding="utf-8")
    before_bytes = working_tsv.read_bytes()

    for idx, bad_cli in enumerate((
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
          "column": "WordSource", "value": "  "}],
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
          "column": "DeskSelected", "value": "maybe"}],
    )):
        bad_file = e2e_world.tmp_path / f"t41_bad_{idx}.json"
        bad_file.write_text(json.dumps(bad_cli), encoding="utf-8")
        proc_bad = _step724_run_cli_edit_save(tsv_cfg_path, bad_file, zid=zid_cli, tsv_path=working_tsv)
        assert proc_bad.returncode != 0 and "INVALID_PAYLOAD" in proc_bad.stderr, (proc_bad.returncode, proc_bad.stderr)
        assert working_tsv.read_bytes() == before_bytes

    ok_file = e2e_world.tmp_path / "t41_ok.json"
    ok_file.write_text(
        json.dumps([{
            "row_id": 0, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "Haus", "column": "WordSource", "value": "Heim",
        }]),
        encoding="utf-8",
    )
    proc_ok = _step724_run_cli_edit_save(tsv_cfg_path, ok_file, zid=zid_cli, tsv_path=working_tsv)
    assert proc_ok.returncode == 0, proc_ok.stderr
    cli_lines = working_tsv.read_text(encoding="utf-8").splitlines()
    assert "\tHeim\tдом\t1" in cli_lines[1] and "\tBaum\tдерево\t0" in cli_lines[2]


def test_save_admission_4_6_combined_owner_reuse_remount_order_lost_reply_selection_export(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Task 4.6 combined journey: remount + Save order + lost reply + owner reuse + stale export + valid export."""
    import csv

    edit_cell, _pending, _shortcut, seed_beim, sorted_words, wait_held, wait_idle = _sa1b_helpers()
    zid = "20261228154601"
    seed_beim(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    w0 = sorted_words(e2e_world, zid)
    id_bei, id_der, id_baum = w0[0]["id"], w0[1]["id"], w0[2]["id"]

    # Open Window B on original owners BEFORE Window A mutates and reassigns names
    page_b = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_b, zid, wait_sse=True)
        # Window B prepares stale selection of original bei (word 1) via UI before reuse
        page_b.locator('[data-testid="kw-lemma-row"][data-row-id="0"]').click()
        e2e_world.flush_pending_saves(page_b)
        assert sorted_words(e2e_world, zid)[0]["selected"] == 1

        # 1. Remount + Save ordering on Baum (sentence 2) in Window A
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        edit_cell(e2e_page, "kw-cell-lemma", "Tanne", row_index=0)
        # Switch to sentence 1 and back to sentence 2 (remount) without saving
        e2e_page.get_by_test_id("kw-tab-chip-2").click()
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Tanne")
        edit_cell(e2e_page, "kw-cell-translation", "ель-1", row_index=0)

        # Hold first Save and enqueue newer translation 'ель-финал' via pagehide close order check
        e2e_page.evaluate("() => { window.__CONFIG__.auto_save_on_close = true; }")
        held_ord: list = []
        e2e_page.route("**/session/save", lambda route: held_ord.append(route))
        try:
            e2e_page.evaluate("() => { window.__t46Ord = window.onSaveClick(false); }")
            wait_held(e2e_page, held_ord, 1)
            edit_cell(e2e_page, "kw-cell-translation", "ель-финал", row_index=0)
            e2e_page.evaluate("() => window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: false}))")
            wait_held(e2e_page, held_ord, 2)
            # Deliver newer close save FIRST, older manual save SECOND
            r_new = held_ord[1].fetch()
            assert r_new.status == 200
            held_ord[1].fulfill(response=r_new)
            r_old = held_ord[0].fetch()
            held_ord[0].fulfill(response=r_old)
        finally:
            e2e_page.unroute("**/session/save")
        e2e_world.open_desk(e2e_page, zid, wait_sse=True)
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        w_after_ord = sorted_words(e2e_world, zid)
        assert w_after_ord[2]["id"] == id_baum
        assert w_after_ord[2]["lemma"] == "Tanne" and w_after_ord[2]["word_destination"] == "ель-финал"

        # 2. Lost reply on Tanne -> Fichte, type Kiefer, reconcile, then Save
        save_a = e2e_page.get_by_test_id("kw-btn-save")
        edit_cell(e2e_page, "kw-cell-lemma", "Fichte", row_index=0)
        held_lost: list = []
        e2e_page.route(
            "**/session/save",
            lambda route: held_lost.append(route) if not held_lost else route.continue_(),
        )
        try:
            save_a.click()
            wait_held(e2e_page, held_lost, 1)
            assert held_lost[0].fetch().status == 200
            held_lost[0].abort("failed")
            wait_idle(e2e_page)
        finally:
            e2e_page.unroute("**/session/save")
        edit_cell(e2e_page, "kw-cell-lemma", "Kiefer", row_index=0)
        # Reconcile Fichte then save Kiefer
        save_a.click()
        wait_idle(e2e_page)
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_a.click()
        wait_idle(e2e_page)
        assert sorted_words(e2e_world, zid)[2]["lemma"] == "Kiefer"

        # 3. Owner reuse in Window A: bei -> neben, der -> bei at (1, 0)
        e2e_page.get_by_test_id("kw-tab-chip-2").click()
        _sa1b_window_a_reassign_beim(e2e_page, edit_cell)
        w_reused = sorted_words(e2e_world, zid)
        assert [(w["id"], w["lemma"], w["selected"]) for w in w_reused] == [
            (id_bei, "neben", 1),
            (id_der, "bei", 0),
            (id_baum, "Kiefer", 0),
        ]

        # 4. Stale Window B tries Export targeting original bei (id_bei) -> rejected with 409, 0 TSV, der untouched
        with page_b.expect_response(lambda r: "/session/export" in r.url) as stale_exp:
            page_b.get_by_test_id("kw-btn-export").click()
        assert stale_exp.value.status == 409, f"Stale export after reuse must return 409: {stale_exp.value.status}"
        assert list(e2e_world.favorites_dir.rglob(f"{zid}*.tsv")) == []
        assert [(w["id"], w["lemma"], w["selected"]) for w in sorted_words(e2e_world, zid)] == [
            (id_bei, "neben", 1),
            (id_der, "bei", 0),
            (id_baum, "Kiefer", 0),
        ]

        # 5. Valid Window A selects neben + Kiefer on Master Overview (leaving sibling bei unselected) & exports
        e2e_page.get_by_test_id("kw-tab-chip-1").click()
        ov_rows = e2e_page.get_by_test_id("kw-lemma-row")
        ov_lemmas = e2e_page.get_by_test_id("kw-cell-lemma").all_inner_texts()
        assert set(ov_lemmas) == {"neben", "bei", "Kiefer"}, ov_lemmas
        for idx_ov, lem_text in enumerate(ov_lemmas):
            if lem_text in ("neben", "Kiefer"):
                ov_rows.nth(idx_ov).click()
        e2e_world.flush_pending_saves(e2e_page)
        with e2e_page.expect_response(lambda r: "/session/export" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-export").click()

        fav_files = sorted(e2e_world.favorites_dir.rglob(f"{zid}*.tsv"))
        assert len(fav_files) == 1, fav_files
        with fav_files[0].open(encoding="utf-8-sig", newline="") as stream:
            exported = [(r["WordSource"], r["WordDestination"]) for r in csv.DictReader(stream, delimiter="\t")]
        assert exported == [("neben", "у"), ("Kiefer", "ель-финал")], exported
        assert sorted_words(e2e_world, zid)[1]["selected"] == 0
    finally:
        page_b.close()
