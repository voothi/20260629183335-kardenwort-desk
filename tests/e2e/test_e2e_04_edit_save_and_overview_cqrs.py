"""E2E-04 (UC-04): Inline cell editing, single-row SQLite save, Overview CQRS rollup, and cold reload."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_04_smoke_inline_edit_save_overview_cqrs_and_reload(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-04 golden path: inline edit -> Save -> singular SQLite write -> Overview CQRS rollup -> reload."""
    zid = e2e_world.seed_two_sentence_session("20261215060401", repeated_lemma=True)
    e2e_world.open_desk(e2e_page, zid)

    # Sentence 1 is active by default; edit Haus translation cleanly.
    expect(e2e_page.get_by_test_id("kw-tab-chip-2")).to_have_attribute("aria-selected", "true")
    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    trans_cell.dblclick()

    editor = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill("особняк")
    e2e_page.keyboard.press("Enter")

    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    expect(save_btn).to_be_enabled()
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    expect(save_btn).to_be_disabled()

    # Verify real SQLite holds strictly singular strings per sentence with zero comma bleed.
    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [w["word_destination"] for w in words] == ["особняк", "здание"]
    assert all("," not in (w["word_destination"] or "") for w in words)

    # Switch to Overview: read-only CQRS rollup projects both meanings without mutating SQLite.
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    overview_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    expect(overview_cell).to_contain_text("особняк")
    expect(overview_cell).to_contain_text("здание")

    # Cold reload preserves singular SQLite rows and updated Sentence 1 display (view-only switch, no extra Save).
    with e2e_world.expect_client_view_commit(e2e_page, session_zid=zid, expected_active_card=2, forbid_edit_save=True):
        e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("особняк")
    words_after = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [w["word_destination"] for w in words_after] == ["особняк", "здание"]


def test_e2e_04_escape_cancels_edit_and_ctrl_s_saves(e2e_world: E2EWorld, e2e_page) -> None:
    """Escape cancels active inline edit without marking dirty; Ctrl+S commits directly to SQLite."""
    zid = e2e_world.seed_two_sentence_session("20261215060402")
    e2e_world.open_desk(e2e_page, zid)

    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    save_btn = e2e_page.get_by_test_id("kw-btn-save")

    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill("discard-me")
    e2e_page.keyboard.press("Escape")
    expect(trans_cell).to_have_text("дом")
    expect(save_btn).to_be_disabled()

    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    editor.fill("изба")
    e2e_page.keyboard.press("Enter")
    expect(save_btn).to_be_enabled()
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        e2e_page.keyboard.press("Control+s")
    expect(save_btn).to_be_disabled()
    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert words[0]["word_destination"] == "изба"
    assert words[1]["word_destination"] == "дерево"


def test_e2e_04_step722_save_ack_owner_mismatch_delayed_newer_edits_and_native_bridge(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.22 Task 2.5: Reject missing/wrong Save owner, preserve dirty/newer edits/history, verify native ack."""
    import json

    base_zid = "20261225060409"
    twin_zid = "20261225060409-1"
    e2e_world.seed_two_sentence_session(base_zid)
    e2e_world.seed_two_sentence_session(twin_zid)
    base_before = [
        w["word_destination"]
        for w in sorted(e2e_world.get_words(base_zid), key=lambda w: w["sentence_index"])
    ]

    e2e_world.open_desk(e2e_page, twin_zid)
    expect(e2e_page.get_by_test_id("kw-tab-chip-2")).to_have_attribute("aria-selected", "true")
    save_btn = e2e_page.get_by_test_id("kw-btn-save")

    # 1. Ordinary inline edit receives HTTP 200 with MISSING session_zid -> rejected, dirty state & history retained
    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill("twin-first")
    e2e_page.keyboard.press("Enter")
    expect(save_btn).to_be_enabled()

    e2e_page.route(
        "**/session/save",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"status": "success", "data": {"status": "success", "fingerprint": "fake-fp"}}),
        ),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
        assert json.loads(e2e_page.evaluate("() => window.getDeltas()"))
    finally:
        e2e_page.unroute("**/session/save")

    # 2. Delayed HTTP 200 with WRONG owner (base prefix only) while a newer edit arrives in flight
    e2e_page.evaluate(
        """(wrongZid) => {
            window.__origFetch722 = window.fetch;
            window.__saveHit722 = false;
            window.__releaseSave722 = null;
            window.fetch = function(url, opts) {
                if (String(url).indexOf('/session/save') !== -1) {
                    window.__saveHit722 = true;
                    return new Promise((resolve) => {
                        window.__releaseSave722 = () => resolve(new Response(
                            JSON.stringify({
                                status: 'success',
                                data: {status: 'success', session_zid: wrongZid, fingerprint: 'wrong-fp'}
                            }),
                            {status: 200, headers: {'Content-Type': 'application/json'}}
                        ));
                    });
                }
                return window.__origFetch722.apply(this, arguments);
            };
        }""",
        base_zid,
    )
    try:
        save_btn.click()
        e2e_page.wait_for_function("() => window.__saveHit722 === true")
        # Switch to Sentence 2 and apply a newer edit while Save is in flight
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        s2_cell = e2e_page.get_by_test_id("kw-cell-translation").first
        s2_cell.dblclick()
        s2_editor = e2e_page.get_by_test_id("kw-cell-editor")
        expect(s2_editor).to_be_visible()
        s2_editor.fill("twin-second-newer")
        e2e_page.keyboard.press("Enter")
        e2e_page.evaluate("() => window.__releaseSave722()")
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
        pending_deltas = json.loads(e2e_page.evaluate("() => window.getDeltas()"))
        pending_vals = {d["value"] for d in pending_deltas}
        assert {"twin-first", "twin-second-newer"} <= pending_vals
    finally:
        e2e_page.evaluate("() => { if (window.__origFetch722) window.fetch = window.__origFetch722; }")

    # Prefix sibling untouched; twin still uncommitted
    assert [
        w["word_destination"]
        for w in sorted(e2e_world.get_words(base_zid), key=lambda w: w["sentence_index"])
    ] == base_before
    assert [
        w["word_destination"]
        for w in sorted(e2e_world.get_words(twin_zid), key=lambda w: w["sentence_index"])
    ] == ["дом", "дерево"]

    # 3. Dependent action (Export) is blocked if Save acknowledgement returns wrong owner
    export_requests: list[str] = []
    e2e_page.on("request", lambda req: export_requests.append(req.url) if "/session/export" in req.url else None)
    e2e_page.route(
        "**/session/save",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"status": "success", "data": {"status": "success", "session_zid": base_zid}}),
        ),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-export").click()
        e2e_page.wait_for_function("() => window.isDirty() === true")
        assert export_requests == []
    finally:
        e2e_page.unroute("**/session/save")

    # 4. Delayed VALID matching reply clears ONLY submitted changes, preserving a newer edit made in flight
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.evaluate(
        """() => {
            window.__origFetch722 = window.fetch;
            window.__realHit722 = false;
            window.__releaseReal722 = null;
            let intercepted = false;
            window.fetch = function(url, opts) {
                if (!intercepted && String(url).indexOf('/session/save') !== -1) {
                    intercepted = true;
                    return window.__origFetch722.apply(this, arguments).then((realResp) => {
                        window.__realHit722 = true;
                        return new Promise((resolve) => {
                            window.__releaseReal722 = () => resolve(realResp);
                        });
                    });
                }
                return window.__origFetch722.apply(this, arguments);
            };
        }"""
    )
    try:
        save_btn.click()
        e2e_page.wait_for_function("() => window.__realHit722 === true")
        # Edit Sentence 1 again while the first real Save reply is delayed in flight
        trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
        trans_cell.dblclick()
        editor = e2e_page.get_by_test_id("kw-cell-editor")
        expect(editor).to_be_visible()
        editor.fill("twin-first-v2")
        e2e_page.keyboard.press("Enter")
        e2e_page.evaluate("() => window.__releaseReal722()")
        # First reply acknowledged twin-first & twin-second-newer, leaving ONLY twin-first-v2 dirty!
        e2e_page.wait_for_function(
            "() => { const d = JSON.parse(window.getDeltas()); "
            "return d.length === 1 && d[0].value === 'twin-first-v2'; }"
        )
        assert e2e_page.evaluate("() => window.isDirty()") is True
    finally:
        e2e_page.evaluate("() => { if (window.__origFetch722) window.fetch = window.__origFetch722; }")

    # Final recovery Save commits twin-first-v2 cleanly; prefix sibling stays untouched; survives reload
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    expect(save_btn).to_be_disabled()
    assert [
        w["word_destination"]
        for w in sorted(e2e_world.get_words(twin_zid), key=lambda w: w["sentence_index"])
    ] == [
        "twin-first-v2",
        "twin-second-newer",
    ]
    assert [
        w["word_destination"]
        for w in sorted(e2e_world.get_words(base_zid), key=lambda w: w["sentence_index"])
    ] == base_before

    # 5. Native bridge captureSaveSnapshot / acknowledgeSaveSnapshot rejects missing/wrong owner and recovers cleanly
    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill("native-bridge-edit")
    e2e_page.keyboard.press("Enter")
    native_res = e2e_page.evaluate(
        """({baseZid, twinZid}) => {
            const out = {};
            const snap1 = window.captureSaveSnapshot();
            try { window.acknowledgeSaveSnapshot(snap1, ''); out.emptyErr = null; }
            catch (e) { out.emptyErr = String(e.message || e); }
            out.dirtyAfterEmpty = window.isDirty();

            const snap2 = window.captureSaveSnapshot();
            try {
                window.acknowledgeSaveSnapshot(snap2, JSON.stringify({status: 'success'}));
                out.missingOwnerErr = null;
            }
            catch (e) { out.missingOwnerErr = String(e.message || e); }
            out.dirtyAfterMissing = window.isDirty();

            const snap3 = window.captureSaveSnapshot();
            try {
                window.acknowledgeSaveSnapshot(
                    snap3, JSON.stringify({status: 'success', session_zid: baseZid})
                );
                out.wrongOwnerErr = null;
            }
            catch (e) { out.wrongOwnerErr = String(e.message || e); }
            out.dirtyAfterWrong = window.isDirty();

            const snap4 = window.captureSaveSnapshot();
            out.dirtyAfterValid = window.acknowledgeSaveSnapshot(
                snap4, JSON.stringify({status: 'success', session_zid: twinZid})
            );
            return out;
        }""",
        {"baseZid": base_zid, "twinZid": twin_zid},
    )
    assert native_res["emptyErr"] and "missing" in native_res["emptyErr"].lower()
    assert native_res["dirtyAfterEmpty"] is True
    assert native_res["missingOwnerErr"] and "mismatch" in native_res["missingOwnerErr"].lower()
    assert native_res["dirtyAfterMissing"] is True
    assert native_res["wrongOwnerErr"] and "mismatch" in native_res["wrongOwnerErr"].lower()
    assert native_res["dirtyAfterWrong"] is True
    assert native_res["dirtyAfterValid"] is False


def test_e2e_04_step723_phase2_a2_rejected_delete_batch_retains_typed_edit_http_and_native(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Task 2.6: Batch with typed edit + contradictory delete retains edit over HTTP & native bridge."""
    import json

    zid = "20261226060423"
    e2e_world.seed_two_sentence_session(zid)
    e2e_world.open_desk(e2e_page, zid)
    expect(e2e_page.get_by_test_id("kw-tab-chip-2")).to_have_attribute("aria-selected", "true")
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    delete_btn = e2e_page.get_by_test_id("kw-btn-delete")

    # 1. Type an inline edit on sentence 1 (Haus) AND delete sentence 2 (Baum) locally in the same pending batch
    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first
    trans_cell.dblclick()
    editor = e2e_page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill("typed-edit-keep-me")
    e2e_page.keyboard.press("Enter")
    expect(save_btn).to_be_enabled()

    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    s2_row = e2e_page.locator('[data-testid="kw-lemma-row"]').first
    s2_row.click()
    delete_btn.click()

    # 2. HTTP path: rewrite outgoing /session/save _delete delta to inject contradictory sentence_idx=1/target=2
    #    Server returns real HTTP 400 INVALID_PAYLOAD -> typed edit & history MUST stay retained (not rolled back!)
    def _corrupt_delete_and_forward(route):
        body = json.loads(route.request.post_data or "{}")
        for d in body.get("deltas") or []:
            if d.get("column") == "_delete":
                d["sentence_idx"] = 1
                d["target_sentence_idx"] = 2
                d["overview"] = True
        resp = route.fetch(post_data=json.dumps(body))
        route.fulfill(response=resp)

    e2e_page.route("**/session/save", _corrupt_delete_and_forward)
    try:
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 400):
            save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
        pending_http = json.loads(e2e_page.evaluate("() => window.getDeltas()"))
        assert any(d.get("value") == "typed-edit-keep-me" for d in pending_http), pending_http
        assert e2e_page.evaluate("() => window.canUndo && window.canUndo()") is True or len(pending_http) >= 2
    finally:
        e2e_page.unroute("**/session/save")

    # 3. Native bridge path: persist_selection returns error (both with _delete and uncertain non-delete failure)
    #    Typed edit MUST stay retained and reported cleanly without rollback!
    native_bridge_res = e2e_page.evaluate(
        """async () => {
            const origFetch = window.fetch;
            const origAhk = window.ahkCall;
            const calls = [];
            try {
                window.fetch = undefined;
                window.ahkCall = function(action, payload) {
                    calls.push({action, payload});
                    if (action === 'persist_selection') {
                        return JSON.stringify({
                            ok: false, status: 'error', error_code: 'INVALID_PAYLOAD',
                            message: 'Conflicting sentence_idx and target_sentence_idx'
                        });
                    }
                    return JSON.stringify({ok: true});
                };
                const saved = await window.onSaveClick(false);
                const deltasAfter = JSON.parse(window.getDeltas());
                const dirtyAfter = window.isDirty();
                const persistCalls = calls.filter(c => c.action === 'persist_selection').length;
                return {saved, deltasAfter, dirtyAfter, persistCalls};
            } finally {
                window.fetch = origFetch;
                window.ahkCall = origAhk;
            }
        }"""
    )
    assert native_bridge_res["saved"] is False
    assert native_bridge_res["persistCalls"] == 1
    assert native_bridge_res["dirtyAfter"] is True
    assert any(d.get("value") == "typed-edit-keep-me" for d in native_bridge_res["deltasAfter"])

    # 4. Non-receipt delete retried after word is gone -> server returns 404 NOT_FOUND, no endless retry, edit kept!
    save_hits: list[int] = []
    e2e_page.route(
        "**/session/save",
        lambda route: (
            save_hits.append(404),
            route.fulfill(
                status=404,
                content_type="application/json",
                body=json.dumps({
                    "status": "error", "error_code": "NOT_FOUND",
                    "message": "Deleted occurrence no longer exists",
                }),
            ),
        ),
    )
    try:
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 404):
            save_btn.click()
        e2e_page.wait_for_function(
            "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
        )
        assert len(save_hits) == 1
        pending_404 = json.loads(e2e_page.evaluate("() => window.getDeltas()"))
        assert any(d.get("value") == "typed-edit-keep-me" for d in pending_404)
    finally:
        e2e_page.unroute("**/session/save")

    # 5. Clean Save commits both typed edit and valid delete cleanly to SQLite
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    final_words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert len(final_words) == 1 and final_words[0]["word_destination"] == "typed-edit-keep-me"
