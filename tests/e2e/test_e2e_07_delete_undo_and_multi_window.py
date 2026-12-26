"""E2E-07 (UC-07): Row deletion, deterministic Undo, and independent multi-window active-card reloads."""
from __future__ import annotations

import json

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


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
        restored_fp = e2e_page.evaluate("() => window.FINGERPRINT")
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
