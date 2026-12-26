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
