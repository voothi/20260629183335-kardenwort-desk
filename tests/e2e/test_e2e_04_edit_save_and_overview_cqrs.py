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

    # Reconcile unresolved ordinary Save from Step 1 (authoritative status proves uncommitted) before deliberate retry
    with e2e_page.expect_response(lambda r: "/session/status" in r.url and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function(
        "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
    )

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

    # 3. Dependent action (Export) is blocked while Save outcome is unresolved AND if a fresh Save returns wrong owner
    export_requests: list[str] = []
    e2e_page.on("request", lambda req: export_requests.append(req.url) if "/session/export" in req.url else None)
    e2e_page.get_by_test_id("kw-btn-export").click()
    e2e_page.wait_for_function("() => window.isDirty() === true")
    assert export_requests == []

    # Reconcile unresolved ordinary Save from Step 2 before testing Export -> wrong-owner Save ack
    with e2e_page.expect_response(lambda r: "/session/status" in r.url and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function(
        "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
    )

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

    # Reconcile unresolved ordinary Save from Step 3 before Step 4's deliberate real Save
    with e2e_page.expect_response(lambda r: "/session/status" in r.url and r.status == 200):
        save_btn.click()
    e2e_page.wait_for_function(
        "() => window.isDirty() === true && !document.querySelector('[data-testid=\"kw-btn-save\"]').disabled"
    )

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


def _edit_cell_and_enter(page, cell_testid: str, new_text: str, *, row_index: int = 0) -> None:
    cell = page.get_by_test_id(cell_testid).nth(row_index)
    cell.dblclick()
    editor = page.get_by_test_id("kw-cell-editor")
    expect(editor).to_be_visible()
    editor.fill(new_text)
    page.keyboard.press("Enter")
    expect(editor).to_have_count(0)


def _press_history_shortcut_outside_editor(page, shortcut: str) -> None:
    page.locator("#lemma-table thead th.col-lemma").click()
    page.keyboard.press(shortcut)


def _measure_save_toolbar_bounds(page) -> dict[str, dict[str, float]]:
    save_box = page.get_by_test_id("kw-btn-save").bounding_box()
    toolbar_box = page.get_by_test_id("kw-action-toolbar").bounding_box()
    assert save_box is not None and toolbar_box is not None
    return {"save": dict(save_box), "toolbar": dict(toolbar_box)}


def _assert_toolbar_bounds_stable(
    baseline: dict[str, dict[str, float]],
    current: dict[str, dict[str, float]],
    label: str,
    *,
    tolerance: float = 0.1,
) -> None:
    for part in ("save", "toolbar"):
        for dim in ("x", "y", "width", "height"):
            delta = abs(current[part][dim] - baseline[part][dim])
            assert delta <= tolerance, (
                f"Layout shift > {tolerance}px at {label} ({part}.{dim}): "
                f"baseline={baseline[part][dim]}, current={current[part][dim]}, delta={delta}"
            )


def _wait_for_held_route(page, held: list, expected_count: int = 1, max_frames: int = 240) -> None:
    for _ in range(max_frames):
        if len(held) >= expected_count:
            return
        page.evaluate("() => new Promise(r => requestAnimationFrame(r))")
    raise AssertionError(f"Expected {expected_count} held /session/save request(s), saw {len(held)}")


def _pending_deltas(page) -> list[dict]:
    import json

    return json.loads(page.evaluate("() => window.getDeltas()"))


def _sorted_words(e2e_world: E2EWorld, zid: str) -> list[dict]:
    return sorted(e2e_world.get_words(zid), key=lambda w: (w["sentence_index"], w["token_order"], w["id"]))


def test_e2e_04_step724_r1_saved_lemma_rename_undo_redo_translation_control_and_toolbar_bounds(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.24 R1: Saved lemma rename stays reversible via Undo/Redo; translation control & toolbar bounds hold."""
    # 1. Working control: translation-only Save -> Undo -> Save already restores original translation.
    ctrl_zid = e2e_world.seed_two_sentence_session("20261227060400")
    e2e_world.open_desk(e2e_page, ctrl_zid)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first

    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "жилище")
    expect(save_btn).to_be_enabled()
    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=ctrl_zid,
        delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("column") == "WordDestination",
        delta_label="r1-control-trans-save",
    ) as obs_ctrl1:
        save_btn.click()
    assert obs_ctrl1.deltas[0]["value"] == "жилище"
    assert obs_ctrl1.deltas[0].get("target_lemma") == "Haus"
    assert [w["word_destination"] for w in _sorted_words(e2e_world, ctrl_zid)] == ["жилище", "дерево"]

    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(trans_cell).to_have_text("дом")
    assert e2e_page.evaluate("() => window.isDirty()") is True
    expect(save_btn).to_be_enabled()
    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=ctrl_zid,
        delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("value") == "дом",
        delta_label="r1-control-trans-undo-save",
    ):
        save_btn.click()
    assert [w["word_destination"] for w in _sorted_words(e2e_world, ctrl_zid)] == ["дом", "дерево"]
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("дом")

    # 2. Main R1 journey: Haus -> Heim -> Save -> Undo (Ctrl+Z) -> Save -> Redo (Ctrl+Y) -> Save -> reload.
    zid = e2e_world.seed_two_sentence_session("20261227060401")
    e2e_world.open_desk(e2e_page, zid)
    expect(e2e_page.get_by_test_id("kw-tab-chip-2")).to_have_attribute("aria-selected", "true")
    lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first
    bounds_initial = _measure_save_toolbar_bounds(e2e_page)

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    expect(lemma_cell).to_have_text("Heim")
    assert e2e_page.evaluate("() => window.isDirty()") is True
    expect(save_btn).to_be_enabled()
    _assert_toolbar_bounds_stable(bounds_initial, _measure_save_toolbar_bounds(e2e_page), "dirty-rename")

    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid,
        delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("column") == "WordSource",
        delta_label="r1-rename-haus-to-heim",
    ) as obs_save1:
        save_btn.click()
    assert obs_save1.deltas[0]["sentence_idx"] == 1
    assert obs_save1.deltas[0]["token_order"] == 0
    assert obs_save1.deltas[0].get("target_lemma") == "Haus"
    assert obs_save1.deltas[0]["value"] == "Heim"
    expect(save_btn).to_be_disabled()
    _assert_toolbar_bounds_stable(bounds_initial, _measure_save_toolbar_bounds(e2e_page), "clean-after-rename")
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Heim", "Baum"]

    # Undo outside editor without reloading history: must NOT be false-clean!
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(lemma_cell).to_have_text("Haus")
    is_dirty_undo = e2e_page.evaluate("() => window.isDirty()")
    pending_undo = _pending_deltas(e2e_page)
    save_disabled_undo = save_btn.is_disabled()
    assert is_dirty_undo is True and not save_disabled_undo and len(pending_undo) == 1, (
        f"False-clean state after Undo of saved rename: isDirty={is_dirty_undo}, "
        f"saveDisabled={save_disabled_undo}, pendingDeltas={pending_undo}"
    )
    assert pending_undo[0]["sentence_idx"] == 1
    assert pending_undo[0]["token_order"] == 0
    assert pending_undo[0]["column"] == "WordSource"
    assert pending_undo[0].get("target_lemma") == "Heim"
    assert pending_undo[0]["value"] == "Haus"
    assert "dirty" in (lemma_cell.get_attribute("class") or "").split()
    _assert_toolbar_bounds_stable(bounds_initial, _measure_save_toolbar_bounds(e2e_page), "dirty-after-undo")

    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid,
        delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("value") == "Haus",
        delta_label="r1-undo-save-haus",
    ) as obs_undo:
        save_btn.click()
    assert obs_undo.deltas[0].get("target_lemma") == "Heim"
    expect(save_btn).to_be_disabled()
    assert _pending_deltas(e2e_page) == []
    _assert_toolbar_bounds_stable(bounds_initial, _measure_save_toolbar_bounds(e2e_page), "clean-after-undo-save")
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Haus", "Baum"]

    # Redo outside editor and Save back to Heim.
    _press_history_shortcut_outside_editor(e2e_page, "Control+y")
    expect(lemma_cell).to_have_text("Heim")
    assert e2e_page.evaluate("() => window.isDirty()") is True
    expect(save_btn).to_be_enabled()
    pending_redo = _pending_deltas(e2e_page)
    assert len(pending_redo) == 1 and pending_redo[0].get("target_lemma") == "Haus"
    assert pending_redo[0]["value"] == "Heim"
    _assert_toolbar_bounds_stable(bounds_initial, _measure_save_toolbar_bounds(e2e_page), "dirty-after-redo")

    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid,
        delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("value") == "Heim",
        delta_label="r1-redo-save-heim",
    ) as obs_redo:
        save_btn.click()
    assert obs_redo.deltas[0].get("target_lemma") == "Haus"
    expect(save_btn).to_be_disabled()
    _assert_toolbar_bounds_stable(bounds_initial, _measure_save_toolbar_bounds(e2e_page), "clean-after-redo-save")
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Heim", "Baum"]

    # Final cold reload after history sequence proves durable storage.
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")
    expect(e2e_page.get_by_test_id("kw-btn-save")).to_be_disabled()
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Heim", "Baum"]


def test_e2e_04_step724_r1a_multi_field_successive_renames_tab_switch_and_branch(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.24 R1a: Translation + successive saved renames, tab switches, step Undo/Redo, and branch."""
    zid = e2e_world.seed_two_sentence_session("20261227060402")
    e2e_world.open_desk(e2e_page, zid)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first
    trans_cell = e2e_page.get_by_test_id("kw-cell-translation").first

    # Save translation + rename together, then rename a second time and save.
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "жилище")
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid,
        delta_predicate=lambda ds: len(ds) == 2,
        delta_label="r1a-trans-and-rename1",
    ):
        save_btn.click()
    words_s1 = _sorted_words(e2e_world, zid)
    assert [(w["lemma"], w["word_destination"]) for w in words_s1] == [("Heim", "жилище"), ("Baum", "дерево")]

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")
    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid,
        delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("value") == "Villa",
        delta_label="r1a-rename2-villa",
    ) as obs_r2:
        save_btn.click()
    assert obs_r2.deltas[0].get("target_lemma") == "Heim"
    assert [(w["lemma"], w["word_destination"]) for w in _sorted_words(e2e_world, zid)] == [
        ("Villa", "жилище"),
        ("Baum", "дерево"),
    ]

    # Switch through Sentence 2 and Overview and return to Sentence 1 (no reload).
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Baum")
    e2e_page.get_by_test_id("kw-tab-chip-1").click()
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    expect(lemma_cell).to_have_text("Villa")
    expect(trans_cell).to_have_text("жилище")
    expect(save_btn).to_be_disabled()

    # Undo 1: Villa -> Heim (translation stays жилище).
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(lemma_cell).to_have_text("Heim")
    expect(trans_cell).to_have_text("жилище")
    d1 = _pending_deltas(e2e_page)
    assert len(d1) == 1 and d1[0]["column"] == "WordSource"
    assert d1[0].get("target_lemma") == "Villa" and d1[0]["value"] == "Heim"

    # Undo 2: Heim -> Haus (translation still жилище).
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(lemma_cell).to_have_text("Haus")
    expect(trans_cell).to_have_text("жилище")
    d2 = _pending_deltas(e2e_page)
    assert len(d2) == 1 and d2[0]["column"] == "WordSource"
    assert d2[0].get("target_lemma") == "Villa" and d2[0]["value"] == "Haus"

    # Undo 3: жилище -> дом (both lemma & translation now pending against confirmed Villa).
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(lemma_cell).to_have_text("Haus")
    expect(trans_cell).to_have_text("дом")
    d3 = {d["column"]: d for d in _pending_deltas(e2e_page)}
    assert set(d3.keys()) == {"WordSource", "WordDestination"}
    assert d3["WordSource"].get("target_lemma") == "Villa" and d3["WordSource"]["value"] == "Haus"
    assert d3["WordDestination"].get("target_lemma") == "Villa" and d3["WordDestination"]["value"] == "дом"

    # Redo 1: дом -> жилище (lemma stays Haus).
    _press_history_shortcut_outside_editor(e2e_page, "Control+y")
    expect(lemma_cell).to_have_text("Haus")
    expect(trans_cell).to_have_text("жилище")
    d_r1 = _pending_deltas(e2e_page)
    assert len(d_r1) == 1 and d_r1[0]["column"] == "WordSource" and d_r1[0]["value"] == "Haus"

    # Redo 2: Haus -> Heim (Villa stays on redo branch).
    _press_history_shortcut_outside_editor(e2e_page, "Control+y")
    expect(lemma_cell).to_have_text("Heim")
    expect(trans_cell).to_have_text("жилище")

    # Branch: new translation edit discards obsolete redo branch (Heim->Villa) while keeping pending lemma Heim.
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "особняк")
    _press_history_shortcut_outside_editor(e2e_page, "Control+y")
    expect(lemma_cell).to_have_text("Heim")
    expect(trans_cell).to_have_text("особняк")
    d_branch = {d["column"]: d for d in _pending_deltas(e2e_page)}
    assert set(d_branch.keys()) == {"WordSource", "WordDestination"}
    assert d_branch["WordSource"].get("target_lemma") == "Villa" and d_branch["WordSource"]["value"] == "Heim"
    assert (
        d_branch["WordDestination"].get("target_lemma") == "Villa"
        and d_branch["WordDestination"]["value"] == "особняк"
    )

    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid,
        delta_predicate=lambda ds: len(ds) == 2,
        delta_label="r1a-save-branched-state",
    ):
        save_btn.click()
    assert [(w["lemma"], w["word_destination"]) for w in _sorted_words(e2e_world, zid)] == [
        ("Heim", "особняк"),
        ("Baum", "дерево"),
    ]
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("особняк")


def test_e2e_04_step724_r1b_delayed_rename_ack_in_flight_undo_supersede_and_autosave(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.24 R1b: Held rename ack preserves in-flight Undo and third spelling across manual & autosave."""
    save_btn = e2e_page.get_by_test_id("kw-btn-save")

    # 1. Manual Save: hold real committed rename reply, Undo before release.
    zid1 = e2e_world.seed_two_sentence_session("20261227060403")
    e2e_world.open_desk(e2e_page, zid1)
    lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")

    held1: list = []
    e2e_page.route("**/session/save", lambda r: held1.append(r))
    try:
        save_btn.click()
        _wait_for_held_route(e2e_page, held1, 1)
        resp1 = held1[0].fetch()
        assert resp1.status == 200
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid1)] == ["Heim", "Baum"]

        _press_history_shortcut_outside_editor(e2e_page, "Control+z")
        expect(lemma_cell).to_have_text("Haus")
        bounds_r1b = _measure_save_toolbar_bounds(e2e_page)
        e2e_page.evaluate(
            """() => {
                const td = document.querySelector('[data-testid="kw-cell-lemma"]');
                window.__r1bSawHeimFlash = false;
                window.__r1bObs = new MutationObserver(() => {
                    if (td && (td.textContent || '').trim() === 'Heim') {
                        window.__r1bSawHeimFlash = true;
                    }
                });
                if (td) window.__r1bObs.observe(td, { childList: true, subtree: true, characterData: true });
            }"""
        )

        # Release real HTTP 200: must not overwrite visible Haus or flash false clean.
        held1[0].fulfill(response=resp1)
        e2e_page.wait_for_function(
            "() => { const b = document.querySelector('[data-testid=\"kw-btn-save\"]'); "
            "return b && b.textContent.indexOf('Saving') === -1 && !b.disabled; }"
        )
        saw_flash = e2e_page.evaluate(
            "() => { if (window.__r1bObs) window.__r1bObs.disconnect(); return Boolean(window.__r1bSawHeimFlash); }"
        )
        assert saw_flash is False, "Delayed rename ack flashed confirmed 'Heim' over user's in-flight Undo 'Haus'"
        expect(lemma_cell).to_have_text("Haus")
        assert e2e_page.evaluate("() => window.isDirty()") is True
        p1 = _pending_deltas(e2e_page)
        assert len(p1) == 1 and p1[0].get("target_lemma") == "Heim" and p1[0]["value"] == "Haus"
        _assert_toolbar_bounds_stable(bounds_r1b, _measure_save_toolbar_bounds(e2e_page), "r1b-after-held-ack")
    finally:
        e2e_page.unroute("**/session/save")

    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid1,
        delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("value") == "Haus",
        delta_label="r1b-manual-undo-follow-save",
    ) as obs_m1:
        save_btn.click()
    assert obs_m1.deltas[0].get("target_lemma") == "Heim"
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid1)] == ["Haus", "Baum"]

    # 2. Manual Save: hold real committed rename reply, type third spelling Villa before release.
    zid2 = e2e_world.seed_two_sentence_session("20261227060404")
    e2e_world.open_desk(e2e_page, zid2)
    lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")

    held2: list = []
    e2e_page.route("**/session/save", lambda r: held2.append(r))
    try:
        save_btn.click()
        _wait_for_held_route(e2e_page, held2, 1)
        resp2 = held2[0].fetch()
        assert resp2.status == 200
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid2)] == ["Heim", "Baum"]

        _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")
        expect(lemma_cell).to_have_text("Villa")

        held2[0].fulfill(response=resp2)
        e2e_page.wait_for_function(
            "() => { const b = document.querySelector('[data-testid=\"kw-btn-save\"]'); "
            "return b && b.textContent.indexOf('Saving') === -1 && !b.disabled; }"
        )
        expect(lemma_cell).to_have_text("Villa")
        assert e2e_page.evaluate("() => window.isDirty()") is True
        p2 = _pending_deltas(e2e_page)
        assert len(p2) == 1 and p2[0].get("target_lemma") == "Heim" and p2[0]["value"] == "Villa"
    finally:
        e2e_page.unroute("**/session/save")

    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid2,
        delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("value") == "Villa",
        delta_label="r1b-manual-third-follow-save",
    ) as obs_m2:
        save_btn.click()
    assert obs_m2.deltas[0].get("target_lemma") == "Heim"
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid2)] == ["Villa", "Baum"]

    # 3 & 4. Autosave mode: repeat Undo-in-flight and third-spelling-in-flight; verify exact convergence.
    pref_st, pref_res = e2e_world.api_request(
        "POST",
        "/api/v1/config",
        {"section": "ui", "key": "auto_save_on_edit", "value": True},
    )
    pref_data = pref_res.get("data") if isinstance(pref_res, dict) and "data" in pref_res else pref_res
    assert pref_st == 200 and isinstance(pref_data, dict) and pref_data.get("ok") is True, (pref_st, pref_res)
    try:
        # 3. Autosave + Undo while held
        zid3 = e2e_world.seed_two_sentence_session("20261227060405")
        e2e_world.open_desk(e2e_page, zid3)
        lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first
        auto_reqs_3: list[list[dict]] = []
        held3: list = []

        def _hold_first_auto_3(route):
            body = route.request.post_data_json or {}
            auto_reqs_3.append(list(body.get("deltas") or []))
            if len(auto_reqs_3) == 1:
                held3.append(route)
            else:
                route.continue_()

        e2e_page.route("**/session/save", _hold_first_auto_3)
        try:
            _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
            _wait_for_held_route(e2e_page, held3, 1)
            resp3 = held3[0].fetch()
            assert resp3.status == 200
            _press_history_shortcut_outside_editor(e2e_page, "Control+z")
            expect(lemma_cell).to_have_text("Haus")
            with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
                held3[0].fulfill(response=resp3)
            e2e_page.wait_for_function("() => window.isDirty() === false")
            expect(save_btn).to_be_disabled()
            assert len(auto_reqs_3) == 2
            assert auto_reqs_3[1][0].get("target_lemma") == "Heim"
            assert auto_reqs_3[1][0]["value"] == "Haus"
            assert [w["lemma"] for w in _sorted_words(e2e_world, zid3)] == ["Haus", "Baum"]
        finally:
            e2e_page.unroute("**/session/save")

        # 4. Autosave + third spelling Villa while held
        zid4 = e2e_world.seed_two_sentence_session("20261227060406")
        e2e_world.open_desk(e2e_page, zid4)
        lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first
        auto_reqs_4: list[list[dict]] = []
        held4: list = []

        def _hold_first_auto_4(route):
            body = route.request.post_data_json or {}
            auto_reqs_4.append(list(body.get("deltas") or []))
            if len(auto_reqs_4) == 1:
                held4.append(route)
            else:
                route.continue_()

        e2e_page.route("**/session/save", _hold_first_auto_4)
        try:
            _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
            _wait_for_held_route(e2e_page, held4, 1)
            resp4 = held4[0].fetch()
            assert resp4.status == 200
            _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")
            expect(lemma_cell).to_have_text("Villa")
            with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
                held4[0].fulfill(response=resp4)
            e2e_page.wait_for_function("() => window.isDirty() === false")
            expect(save_btn).to_be_disabled()
            assert len(auto_reqs_4) == 2
            assert auto_reqs_4[1][0].get("target_lemma") == "Heim"
            assert auto_reqs_4[1][0]["value"] == "Villa"
            assert [w["lemma"] for w in _sorted_words(e2e_world, zid4)] == ["Villa", "Baum"]
        finally:
            e2e_page.unroute("**/session/save")
    finally:
        e2e_world.api_request("POST", "/api/v1/config", {"section": "ui", "key": "auto_save_on_edit", "value": False})


def test_e2e_04_step724_r1c_r1d_alias_unicode_tab_reuse_collision_remount_and_selection_only(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.24 R1c & R1d: Lemma alias, case/NFC Unicode, tab position reuse, collision, selection-only, remount."""
    from tests.e2e.conftest import E2E_MAPPING_INI, STANDARD_HEADERS

    save_btn = e2e_page.get_by_test_id("kw-btn-save")

    # 1. R1c: Custom lemma alias (LemmaAlias), case & NFC/NFD equivalent spellings, same display position on Tab 3.
    alias_mapping = E2E_MAPPING_INI.replace("WordSource\n", "LemmaAlias\n").replace(
        "WordSource=lemma", "LemmaAlias=lemma"
    ).replace(",WordSource,", ",LemmaAlias,")
    alias_path = e2e_world.tmp_path / "anki-mapping-r1c-alias.ini"
    alias_path.write_text(alias_mapping, encoding="utf-8")
    orig_mapping_path = e2e_world.paths["anki_mapping_file"]
    orig_mapping_cfg = e2e_world.config.get("settings", "anki_mapping_file")
    e2e_world.paths["anki_mapping_file"] = alias_path
    e2e_world.config.set("settings", "anki_mapping_file", str(alias_path))
    try:
        alias_headers = ["LemmaAlias" if h == "WordSource" else h for h in STANDARD_HEADERS]
        zid_c = "20261227060407"
        nfd_uber = "U\u0308ber"
        nfc_lower_uber = "\u00fcber"
        e2e_world.seed_session(
            zid_c,
            "Der Bäcker backt.\nDer Baum steht.",
            [
                [
                    "0", "Bäcker", "Bäcker", "Bäcker", "пекарь", "/ˈbɛkɐ/", "Noun|Sg",
                    "n.", "m", "1", "Der Bäcker backt.", "Пекарь печет.", "0",
                ],
                [
                    "0", "Baum", "Baum", "Baum", "дерево", "/baʊm/", "Noun|Sg",
                    "n.", "m", "2", "Der Baum steht.", "Дерево стоит.", "0",
                ],
            ],
            headers=alias_headers,
            row_provenances={0: "google", 1: "google"},
        )
        e2e_world.open_desk(e2e_page, zid_c)
        lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first
        assert lemma_cell.get_attribute("data-col") == "LemmaAlias"

        # Rename Sentence 1 (row position 0) to NFD "U\u0308ber" and Save.
        _edit_cell_and_enter(e2e_page, "kw-cell-lemma", nfd_uber)
        with e2e_world.expect_explicit_save(
            e2e_page,
            session_zid=zid_c,
            delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("column") == "LemmaAlias",
            delta_label="r1c-alias-save-nfd",
        ) as obs_c1:
            save_btn.click()
        assert obs_c1.deltas[0].get("target_lemma") == "Bäcker"
        assert obs_c1.deltas[0]["value"] == nfd_uber
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid_c)] == [nfd_uber, "Baum"]

        # Switch to Tab 3 (Sentence 2, same first display position) and edit its translation without saving.
        e2e_page.get_by_test_id("kw-tab-chip-3").click()
        expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Baum")
        _edit_cell_and_enter(e2e_page, "kw-cell-translation", "дуб")
        e2e_page.get_by_test_id("kw-tab-chip-2").click()
        expect(lemma_cell).to_have_text(nfd_uber)

        # Rename NFD "U\u0308ber" -> NFC lowercase "über" (same normalized key, distinct display text).
        _edit_cell_and_enter(e2e_page, "kw-cell-lemma", nfc_lower_uber)
        with e2e_world.expect_explicit_save(
            e2e_page,
            session_zid=zid_c,
            delta_predicate=lambda ds: any(d.get("column") == "LemmaAlias" for d in ds),
            delta_label="r1c-alias-save-nfc-lower",
        ) as obs_c2:
            save_btn.click()
        lem_deltas_c2 = [d for d in obs_c2.deltas if d.get("column") == "LemmaAlias"]
        assert len(lem_deltas_c2) == 1
        assert lem_deltas_c2[0].get("target_lemma") == nfd_uber
        assert lem_deltas_c2[0]["value"] == nfc_lower_uber
        words_c2 = _sorted_words(e2e_world, zid_c)
        assert [(w["lemma"], w["word_destination"]) for w in words_c2] == [
            (nfc_lower_uber, "пекарь"),
            ("Baum", "дуб"),
        ]

        # Undo once -> NFD "U\u0308ber" targeting NFC "über"; no duplicate key; Tab 3 Baum untouched.
        _press_history_shortcut_outside_editor(e2e_page, "Control+z")
        expect(lemma_cell).to_have_text(nfd_uber)
        p_c_undo = _pending_deltas(e2e_page)
        assert len(p_c_undo) == 1 and p_c_undo[0]["column"] == "LemmaAlias"
        assert p_c_undo[0].get("target_lemma") == nfc_lower_uber and p_c_undo[0]["value"] == nfd_uber
        with e2e_world.expect_explicit_save(
            e2e_page,
            session_zid=zid_c,
            delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("value") == nfd_uber,
            delta_label="r1c-alias-undo-nfd",
        ):
            save_btn.click()
        assert [(w["lemma"], w["word_destination"]) for w in _sorted_words(e2e_world, zid_c)] == [
            (nfd_uber, "пекарь"),
            ("Baum", "дуб"),
        ]
    finally:
        e2e_world.paths["anki_mapping_file"] = orig_mapping_path
        e2e_world.config.set("settings", "anki_mapping_file", orig_mapping_cfg)

    # 2. R1d: Reject collision on shared coordinate, selection-only Save while text pending, old reply after remount.
    zid_d = "20261227060408"
    e2e_world.seed_session(
        zid_d,
        "Beim Haus.\nDer Baum.",
        [
            [
                "0", "Beim", "bei", "bei", "у", "/baɪ/", "Prep",
                "prep.", "", "1", "Beim Haus.", "У дома.", "0",
            ],
            [
                "0", "Beim", "der", "der", "этот", "/deːɐ̯/", "Art",
                "art.", "m", "1", "Beim Haus.", "У дома.", "0",
            ],
            [
                "0", "Baum", "Baum", "Baum", "дерево", "/baʊm/", "Noun|Sg",
                "n.", "m", "2", "Der Baum.", "Дерево.", "0",
            ],
        ],
        row_provenances={0: "google", 1: "google", 2: "google"},
    )
    e2e_world.open_desk(e2e_page, zid_d, wait_sse=True)
    bei_lemma = e2e_page.get_by_test_id("kw-cell-lemma").nth(0)
    der_lemma = e2e_page.get_by_test_id("kw-cell-lemma").nth(1)
    expect(bei_lemma).to_have_text("bei")
    expect(der_lemma).to_have_text("der")

    # 2a. Collision rejection: renaming bei -> der at shared (1, 0) fails with HTTP 400; no false baseline created.
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "der", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 400):
        save_btn.click()
    e2e_page.wait_for_function("() => window.isDirty() === false")
    expect(bei_lemma).to_have_text("bei")
    expect(der_lemma).to_have_text("der")
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid_d)] == ["bei", "der", "Baum"]

    # Valid rename after collision rejection still targets bei and commits cleanly.
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "neben", row_index=0)
    with e2e_world.expect_explicit_save(
        e2e_page,
        session_zid=zid_d,
        delta_predicate=lambda ds: len(ds) == 1 and ds[0].get("value") == "neben",
        delta_label="r1d-valid-rename-after-collision",
    ) as obs_d1:
        save_btn.click()
    assert obs_d1.deltas[0].get("target_lemma") == "bei"
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid_d)] == ["neben", "der", "Baum"]

    # 2b. Selection-only Save while text edit is pending must NOT acknowledge the pending lemma edit.
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "nahe", row_index=0)
    expect(save_btn).to_be_enabled()
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200) as sel_resp_info:
        e2e_page.get_by_test_id("kw-lemma-row").first.click()
    sel_req_deltas = (sel_resp_info.value.request.post_data_json or {}).get("deltas") or []
    assert sel_req_deltas and all(d.get("column") == "DeskSelected" for d in sel_req_deltas)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    expect(e2e_page.get_by_test_id("kw-cell-lemma").nth(0)).to_have_text("nahe")
    assert e2e_page.evaluate("() => window.isDirty()") is True
    expect(save_btn).to_be_enabled()
    p_after_sel = _pending_deltas(e2e_page)
    assert len(p_after_sel) == 1 and p_after_sel[0]["column"] == "WordSource"
    assert p_after_sel[0].get("target_lemma") == "neben" and p_after_sel[0]["value"] == "nahe"
    words_after_sel = _sorted_words(e2e_world, zid_d)
    assert words_after_sel[0]["lemma"] == "neben"
    assert words_after_sel[2]["selected"] == 1

    # 2b2. Real SSE reconnect while lemma edit is pending must preserve dirty edit, target, and toolbar bounds.
    bounds_before_sse = _measure_save_toolbar_bounds(e2e_page)
    e2e_page.evaluate(
        "args => { window.SSEBridge.disconnect(); window.SSEBridge.connect(args.zid, args.url, args.token); }",
        {"zid": zid_d, "url": e2e_world.base_url, "token": e2e_world.token},
    )
    e2e_page.wait_for_function(
        "() => { const el = document.querySelector('[data-testid=\"kw-sse-status\"]'); "
        "return !!el && el.getAttribute('data-sync') === 'synced'; }"
    )
    expect(e2e_page.get_by_test_id("kw-cell-lemma").nth(0)).to_have_text("nahe")
    assert e2e_page.evaluate("() => window.isDirty()") is True
    expect(save_btn).to_be_enabled()
    p_after_sse = _pending_deltas(e2e_page)
    assert len(p_after_sse) == 1 and p_after_sse[0]["column"] == "WordSource"
    assert p_after_sse[0].get("target_lemma") == "neben" and p_after_sse[0]["value"] == "nahe"
    _assert_toolbar_bounds_stable(bounds_before_sse, _measure_save_toolbar_bounds(e2e_page), "r1d-after-sse-reconnect")

    # 2c. Old reply arriving after a real remount (loading /js/app.js again) cannot acknowledge the new mount.
    held_remount: list = []
    e2e_page.route("**/session/save", lambda r: held_remount.append(r))
    try:
        save_btn.click()
        _wait_for_held_route(e2e_page, held_remount, 1)
        resp_old = held_remount[0].fetch()
        assert resp_old.status == 200

        # Real remount of Desk runtime script (advances instance lifetime naturally without poking internals).
        e2e_page.evaluate(
            """() => new Promise((resolve, reject) => {
                const s = document.createElement('script');
                s.src = '/js/app.js?remount=1';
                s.onload = () => resolve(true);
                s.onerror = (err) => reject(err);
                document.body.appendChild(s);
            })"""
        )
        # On the new mount, stage a distinct pending translation edit before releasing mount 1's old reply.
        _edit_cell_and_enter(e2e_page, "kw-cell-translation", "рядом-mount2", row_index=0)
        expect(save_btn).to_be_enabled()
        held_remount[0].fulfill(response=resp_old)
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

        assert e2e_page.evaluate("() => window.isDirty()") is True
        expect(save_btn).to_be_enabled()
        expect(e2e_page.get_by_test_id("kw-cell-translation").nth(0)).to_have_text("рядом-mount2")
        p_remount = _pending_deltas(e2e_page)
        assert any(
            d.get("column") == "WordDestination" and d.get("value") == "рядом-mount2"
            for d in p_remount
        ), p_remount
    finally:
        e2e_page.unroute("**/session/save")


def _seed_beim_save_admission(e2e_world: E2EWorld, zid: str) -> None:
    e2e_world.seed_session(
        zid,
        "Beim Haus.\nDer Baum.",
        [
            [
                "0", "Beim", "bei", "bei", "у", "/baɪ/", "Prep",
                "prep.", "", "1", "Beim Haus.", "У дома.", "0",
            ],
            [
                "0", "Beim", "der", "der", "этот", "/deːɐ̯/", "Art",
                "art.", "m", "1", "Beim Haus.", "У дома.", "0",
            ],
            [
                "0", "Baum", "Baum", "Baum", "дерево", "/baʊm/", "Noun|Sg",
                "n.", "m", "2", "Der Baum.", "Дерево.", "0",
            ],
        ],
        row_provenances={0: "google", 1: "google", 2: "google"},
    )


def _wait_save_idle(page) -> None:
    page.wait_for_function(
        "() => { const b = document.querySelector('[data-testid=\"kw-btn-save\"]'); "
        "return !!b && b.textContent.indexOf('Saving') === -1; }"
    )


def test_save_admission_f1_ui_empty_and_whitespace_lemma_blocked_and_correctable(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F1 UI: Blank/whitespace lemma is never saved to storage; Escape cancels cleanly and correction saves."""
    zid = e2e_world.seed_two_sentence_session("20261228060401")
    e2e_world.open_desk(e2e_page, zid)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first
    bounds_initial = _measure_save_toolbar_bounds(e2e_page)

    sent_batches: list[list[dict]] = []

    def _record_and_continue(route):
        body = route.request.post_data_json or {}
        sent_batches.append(list(body.get("deltas") or []))
        route.continue_()

    e2e_page.route("**/session/save", _record_and_continue)
    try:
        # 1. Clear lemma to empty string -> must NOT submit invalid lemma or mutate SQLite
        lemma_cell.dblclick()
        editor = e2e_page.get_by_test_id("kw-cell-editor")
        expect(editor).to_be_visible()
        editor.fill("")
        e2e_page.keyboard.press("Enter")
        if not save_btn.is_disabled():
            save_btn.click()
            _wait_save_idle(e2e_page)

        bad_sent = [
            d for batch in sent_batches for d in batch
            if d.get("column") == "WordSource" and not str(d.get("value") or "").strip()
        ]
        assert bad_sent == [], f"Invalid empty lemma was dispatched to /session/save: {bad_sent}"
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Haus", "Baum"]

        # Escape cancels invalid draft without phantom Undo entry
        if editor.count() > 0:
            e2e_page.keyboard.press("Escape")
            expect(editor).to_have_count(0)
        expect(lemma_cell).to_have_text("Haus")
        assert e2e_page.evaluate("() => window.isDirty()") is False
        _assert_toolbar_bounds_stable(bounds_initial, _measure_save_toolbar_bounds(e2e_page), "f1-after-cancel")

        # 2. Whitespace-only lemma -> still blocked; correcting directly to Heim persists cleanly + Undo/Redo works
        lemma_cell.dblclick()
        expect(editor).to_be_visible()
        editor.fill("   ")
        e2e_page.keyboard.press("Enter")
        if not save_btn.is_disabled():
            save_btn.click()
            _wait_save_idle(e2e_page)
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Haus", "Baum"]

        if editor.count() > 0:
            editor.fill("Heim")
            e2e_page.keyboard.press("Enter")
            expect(editor).to_have_count(0)
        else:
            _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
        expect(lemma_cell).to_have_text("Heim")
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_btn.click()
        expect(save_btn).to_be_disabled()
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Heim", "Baum"]

        _press_history_shortcut_outside_editor(e2e_page, "Control+z")
        expect(lemma_cell).to_have_text("Haus")
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_btn.click()
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Haus", "Baum"]

        _press_history_shortcut_outside_editor(e2e_page, "Control+y")
        expect(lemma_cell).to_have_text("Heim")
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_btn.click()
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Heim", "Baum"]

        e2e_world.reload_desk(e2e_page)
        expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")
    finally:
        e2e_page.unroute("**/session/save")


def test_save_admission_f1_ui_valid_rename_and_empty_translation_control(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F1 UI positive control: Valid lemma rename and explicit empty translation clear commit and survive reload."""
    zid = e2e_world.seed_two_sentence_session("20261228060402")
    e2e_world.open_desk(e2e_page, zid)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "")
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    expect(save_btn).to_be_disabled()
    words = _sorted_words(e2e_world, zid)
    assert [(w["lemma"], w["word_destination"]) for w in words] == [("Heim", ""), ("Baum", "дерево")]

    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("")


def test_save_admission_f3_f5_ui_isolated_collision_preserves_prior_undo(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F5 UI: Isolated colliding rename rejects cleanly without destroying earlier saved bei -> neben Undo."""
    zid = "20261228060403"
    _seed_beim_save_admission(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    bei_lemma = e2e_page.get_by_test_id("kw-cell-lemma").nth(0)

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "neben", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    expect(save_btn).to_be_disabled()
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["neben", "der", "Baum"]

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "der", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 400):
        save_btn.click()
    _wait_save_idle(e2e_page)
    expect(bei_lemma).to_have_text("neben")
    assert e2e_page.evaluate("() => window.isDirty()") is False
    assert _pending_deltas(e2e_page) == []
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["neben", "der", "Baum"]

    # Earlier confirmed rename bei -> neben MUST remain undoable
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(bei_lemma).to_have_text("bei")
    assert e2e_page.evaluate("() => window.isDirty()") is True
    p_undo = _pending_deltas(e2e_page)
    assert len(p_undo) == 1 and p_undo[0].get("target_lemma") == "neben" and p_undo[0]["value"] == "bei"
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["bei", "der", "Baum"]

    _press_history_shortcut_outside_editor(e2e_page, "Control+y")
    expect(bei_lemma).to_have_text("neben")
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["neben", "der", "Baum"]


def test_save_admission_f3_f5_ui_delayed_collision_preserves_newer_draft_and_undo(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F3 + F5 UI: Delayed real 400 keeps newer draft nahe pending against neben; two Undos step neben -> bei."""
    zid = "20261228060404"
    _seed_beim_save_admission(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    bei_lemma = e2e_page.get_by_test_id("kw-cell-lemma").nth(0)

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "neben", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    expect(save_btn).to_be_disabled()

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "der", row_index=0)
    held: list = []
    e2e_page.route("**/session/save", lambda route: held.append(route))
    try:
        save_btn.click()
        _wait_for_held_route(e2e_page, held, 1)
        resp_400 = held[0].fetch()
        assert resp_400.status == 400

        # Enter newer valid edit before releasing the real 400 response
        _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "nahe", row_index=0)
        expect(bei_lemma).to_have_text("nahe")

        held[0].fulfill(response=resp_400)
        _wait_save_idle(e2e_page)
    finally:
        e2e_page.unroute("**/session/save")

    # Newer draft nahe must survive and stay pending against confirmed neben
    expect(bei_lemma).to_have_text("nahe")
    assert e2e_page.evaluate("() => window.isDirty()") is True
    pending = _pending_deltas(e2e_page)
    assert len(pending) == 1 and pending[0].get("target_lemma") == "neben" and pending[0]["value"] == "nahe", pending
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["neben", "der", "Baum"]

    # Two Undo steps: nahe -> neben (never resurrecting rejected der!), then neben -> bei
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(bei_lemma).to_have_text("neben")
    assert e2e_page.evaluate("() => window.isDirty()") is False
    assert _pending_deltas(e2e_page) == []

    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(bei_lemma).to_have_text("bei")
    p_undo2 = _pending_deltas(e2e_page)
    assert len(p_undo2) == 1 and p_undo2[0].get("target_lemma") == "neben" and p_undo2[0]["value"] == "bei"
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["bei", "der", "Baum"]

    # Redo back to neben then nahe and persist
    _press_history_shortcut_outside_editor(e2e_page, "Control+y")
    expect(bei_lemma).to_have_text("neben")
    _press_history_shortcut_outside_editor(e2e_page, "Control+y")
    expect(bei_lemma).to_have_text("nahe")
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["nahe", "der", "Baum"]


def test_save_admission_f3_f5_ui_mixed_batch_preserves_valid_translation_and_undo(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F4 + F5 UI: Colliding rename batched with valid translation preserves valid translation draft and prior Undo."""
    zid = "20261228060405"
    _seed_beim_save_admission(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    bei_lemma = e2e_page.get_by_test_id("kw-cell-lemma").nth(0)
    bei_trans = e2e_page.get_by_test_id("kw-cell-translation").nth(0)

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "neben", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    expect(save_btn).to_be_disabled()

    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "рядом-валидный", row_index=0)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "der", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 400):
        save_btn.click()
    _wait_save_idle(e2e_page)

    # Valid translation MUST survive rejection of the colliding lemma; storage unchanged
    expect(bei_trans).to_have_text("рядом-валидный")
    assert e2e_page.evaluate("() => window.isDirty()") is True
    pending = _pending_deltas(e2e_page)
    assert any(
        d.get("column") == "WordDestination" and d.get("value") == "рядом-валидный"
        for d in pending
    ), f"Valid translation draft erased by atomic rejection: {pending}"
    assert [(w["lemma"], w["word_destination"]) for w in _sorted_words(e2e_world, zid)] == [
        ("neben", "у"),
        ("der", "этот"),
        ("Baum", "дерево"),
    ]

    # If the ambiguous batch kept der in lemma cell, correct lemma to neben before deliberate retry
    if bei_lemma.inner_text().strip() != "neben":
        _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "neben", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    expect(save_btn).to_be_disabled()
    assert [(w["lemma"], w["word_destination"]) for w in _sorted_words(e2e_world, zid)] == [
        ("neben", "рядом-валидный"),
        ("der", "этот"),
        ("Baum", "дерево"),
    ]

    # Earlier confirmed rename bei -> neben stays reachable after undoing the translation
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(bei_trans).to_have_text("у")
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(bei_lemma).to_have_text("bei")


def test_save_admission_f6_ui_lost_rename_reply_reconciles_before_retry(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F6 UI: Committed rename with dropped 200 reconciles against durable Heim before saving newer Villa."""
    zid = e2e_world.seed_two_sentence_session("20261228060406")
    e2e_world.open_desk(e2e_page, zid)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    held: list = []
    e2e_page.route("**/session/save", lambda route: held.append(route))
    try:
        save_btn.click()
        _wait_for_held_route(e2e_page, held, 1)
        resp_ok = held[0].fetch()
        assert resp_ok.status == 200
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Heim", "Baum"]
        # Drop ONLY response delivery to the browser
        held[0].abort("failed")
        _wait_save_idle(e2e_page)
    finally:
        e2e_page.unroute("**/session/save")

    assert e2e_page.evaluate("() => window.isDirty()") is True
    expect(save_btn).to_be_enabled()

    # Enter newer spelling Villa while previous rename reply was lost
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")
    expect(lemma_cell).to_have_text("Villa")

    follow_saves: list[tuple[int, list[dict]]] = []

    def _observe_follow_save(route):
        body = route.request.post_data_json or {}
        resp = route.fetch()
        follow_saves.append((resp.status, list(body.get("deltas") or [])))
        route.fulfill(response=resp)

    e2e_page.route("**/session/save", _observe_follow_save)
    try:
        # First deliberate Save reconciles durable Heim (must NOT blindly target stale Haus -> 404)
        save_btn.click()
        _wait_save_idle(e2e_page)
        stale_404s = [
            (st, ds) for st, ds in follow_saves
            if st == 404 or any(d.get("target_lemma") == "Haus" for d in ds)
        ]
        assert stale_404s == [], f"Blind stale retry targeted Haus after lost rename reply: {stale_404s}"

        # If reconciliation adopted Heim and left remaining Villa pending for intentional Save, click once more
        if e2e_page.evaluate("() => window.isDirty()") is True:
            rebased = _pending_deltas(e2e_page)
            assert len(rebased) == 1 and rebased[0].get("target_lemma") == "Heim" and rebased[0]["value"] == "Villa"
            with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
                save_btn.click()
            _wait_save_idle(e2e_page)

        assert any(
            st == 200 and any(d.get("target_lemma") == "Heim" and d.get("value") == "Villa" for d in ds)
            for st, ds in follow_saves
        ), f"Expected confirmed Save targeting Heim -> Villa, saw: {follow_saves}"
        expect(save_btn).to_be_disabled()
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Villa", "Baum"]
        e2e_world.reload_desk(e2e_page)
        expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Villa")
    finally:
        e2e_page.unroute("**/session/save")


def test_save_admission_f7_ui_ufeff_and_u0085_consecutive_rename(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F7 UI: Pasting actual U+FEFF or U+0085 before Heim allows immediate consecutive rename to Villa without 404."""
    for idx, padded in enumerate(("\ufeffHeim", "\u0085Heim")):
        zid = e2e_world.seed_two_sentence_session(f"2026122806041{idx}")
        e2e_world.open_desk(e2e_page, zid)
        save_btn = e2e_page.get_by_test_id("kw-btn-save")

        _edit_cell_and_enter(e2e_page, "kw-cell-lemma", padded)
        with e2e_page.expect_response(lambda r: "/session/save" in r.url) as r1_info:
            save_btn.click()
        assert r1_info.value.status == 200, (ascii(padded), r1_info.value.status)
        expect(save_btn).to_be_disabled()
        words1 = _sorted_words(e2e_world, zid)
        assert [w["lemma"] for w in words1] == ["Heim", "Baum"], (ascii(padded), [ascii(w["lemma"]) for w in words1])

        _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")
        with e2e_page.expect_response(lambda r: "/session/save" in r.url) as r2_info:
            save_btn.click()
        req2_deltas = (r2_info.value.request.post_data_json or {}).get("deltas") or []
        assert r2_info.value.status == 200, (ascii(padded), r2_info.value.status, req2_deltas)
        assert req2_deltas and req2_deltas[0].get("target_lemma") == "Heim"
        expect(save_btn).to_be_disabled()
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Villa", "Baum"]
        e2e_world.reload_desk(e2e_page)
        expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Villa")


def test_save_admission_f7_ui_plain_and_space_controls(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F7 UI positive controls: Plain Heim and ordinary ASCII space-padded Heim support consecutive rename to Villa."""
    for idx, text_val in enumerate(("Heim", " Heim ")):
        zid = e2e_world.seed_two_sentence_session(f"2026122806042{idx}")
        e2e_world.open_desk(e2e_page, zid)
        save_btn = e2e_page.get_by_test_id("kw-btn-save")

        _edit_cell_and_enter(e2e_page, "kw-cell-lemma", text_val)
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_btn.click()
        expect(save_btn).to_be_disabled()

        _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200) as r2_info:
            save_btn.click()
        req2_deltas = (r2_info.value.request.post_data_json or {}).get("deltas") or []
        assert req2_deltas and req2_deltas[0].get("target_lemma") == "Heim"
        expect(save_btn).to_be_disabled()
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid)] == ["Villa", "Baum"]


def test_save_admission_f11_ui_unsaved_rename_remount_translation_and_second_rename(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F11 UI: Unsaved rename keeps original Haus target across tab remount for translation and second rename."""
    # Control (no tab remount): rename Haus -> Heim then edit translation saves cleanly
    zid_ctrl = e2e_world.seed_two_sentence_session("20261228060430")
    e2e_world.open_desk(e2e_page, zid_ctrl, wait_sse=True)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "typed-direct")
    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as r_ctrl:
        save_btn.click()
    assert r_ctrl.value.status == 200
    assert [(w["lemma"], w["word_destination"]) for w in _sorted_words(e2e_world, zid_ctrl)] == [
        ("Heim", "typed-direct"),
        ("Baum", "дерево"),
    ]

    # Case A: Unsaved Haus -> Heim, switch tab away and back, edit translation -> MUST still target Haus (HTTP 200)
    zid_a = e2e_world.seed_two_sentence_session("20261228060431")
    e2e_world.open_desk(e2e_page, zid_a, wait_sse=True)
    id_haus_a = _sorted_words(e2e_world, zid_a)[0]["id"]
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "typed-remount")

    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as r_a:
        save_btn.click()
    req_a_deltas = (r_a.value.request.post_data_json or {}).get("deltas") or []
    assert r_a.value.status == 200, (r_a.value.status, req_a_deltas)
    assert len(req_a_deltas) == 2, req_a_deltas
    assert all(d.get("target_lemma") == "Haus" for d in req_a_deltas), req_a_deltas
    assert all(d.get("word_id") == id_haus_a for d in req_a_deltas), req_a_deltas
    expect(save_btn).to_be_disabled()
    words_a = _sorted_words(e2e_world, zid_a)
    assert [(w["id"], w["lemma"], w["word_destination"]) for w in words_a] == [
        (id_haus_a, "Heim", "typed-remount"),
        (words_a[1]["id"], "Baum", "дерево"),
    ]
    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("typed-remount")

    # Case B: Unsaved Haus -> Heim, remount, rename again to Villa -> single coalesced delta targeting Haus
    zid_b = e2e_world.seed_two_sentence_session("20261228060432")
    e2e_world.open_desk(e2e_page, zid_b, wait_sse=True)
    id_haus_b = _sorted_words(e2e_world, zid_b)[0]["id"]
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")

    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as r_b:
        save_btn.click()
    req_b_deltas = (r_b.value.request.post_data_json or {}).get("deltas") or []
    assert r_b.value.status == 200, (r_b.value.status, req_b_deltas)
    assert len(req_b_deltas) == 1, req_b_deltas
    assert req_b_deltas[0].get("target_lemma") == "Haus" and req_b_deltas[0]["value"] == "Villa"
    assert req_b_deltas[0].get("word_id") == id_haus_b
    expect(save_btn).to_be_disabled()
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid_b)] == ["Villa", "Baum"]

    # Reverse operations: Undo Villa -> Heim -> Haus and Save
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Heim")
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Haus")
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid_b)] == ["Haus", "Baum"]


def test_save_admission_f12_ui_two_sibling_renames_remount_preserves_distinct_owners(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F12 UI: Unsaved der -> das and bei -> der keep distinct drafts after remount and write row 0 to word 1."""
    zid = "20261228060433"
    _seed_beim_save_admission(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    w0 = _sorted_words(e2e_world, zid)
    id_bei, id_der, id_baum = w0[0]["id"], w0[1]["id"], w0[2]["id"]

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "das", row_index=1)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "der", row_index=0)
    assert e2e_page.get_by_test_id("kw-cell-lemma").all_inner_texts() == ["der", "das"]

    # Switch away and return: drafts MUST remain ['der', 'das'] in original row order (never ['das', 'das'])
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    assert e2e_page.get_by_test_id("kw-cell-lemma").all_inner_texts() == ["der", "das"]
    assert e2e_page.get_by_test_id("kw-cell-translation").all_inner_texts() == ["у", "этот"]

    # Editing first row's translation MUST target word 1 (id_bei), NEVER word 2 (id_der)
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "edited-first", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as reply:
        save_btn.click()
    assert reply.value.status == 200, (reply.value.status, reply.value.request.post_data_json)
    expect(save_btn).to_be_disabled()
    assert e2e_page.evaluate("() => window.isDirty()") is False

    after = _sorted_words(e2e_world, zid)
    assert [(w["id"], w["lemma"], w["word_destination"]) for w in after] == [
        (id_bei, "der", "edited-first"),
        (id_der, "das", "этот"),
        (id_baum, "Baum", "дерево"),
    ]
    e2e_world.reload_desk(e2e_page)
    assert e2e_page.get_by_test_id("kw-cell-lemma").all_inner_texts() == ["der", "das"]
    assert e2e_page.get_by_test_id("kw-cell-translation").all_inner_texts() == ["edited-first", "этот"]


def test_save_admission_f13_ui_rename_chain_both_orders_and_swap_no_500(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F13 UI: Acyclic rename chain succeeds in both edit orders preserving IDs/Overview; swap never returns 500."""
    # Case A: Order 1 (bei -> der FIRST, then der -> das) MUST succeed with HTTP 200 (not 500)
    zid_a = "20261228060434"
    _seed_beim_save_admission(e2e_world, zid_a)
    assert e2e_world.adapter.update_word_selection(zid_a, 1, 0, True, target_lemma="bei") is True
    assert e2e_world.adapter.update_word_selection(
        zid_a, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei"
    ) is True
    e2e_world.open_desk(e2e_page, zid_a, wait_sse=True)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    wa0 = _sorted_words(e2e_world, zid_a)
    id_bei, id_der, id_baum = wa0[0]["id"], wa0[1]["id"], wa0[2]["id"]

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "der", row_index=0)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "das", row_index=1)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as r_a:
        save_btn.click()
    assert r_a.value.status == 200, (r_a.value.status, r_a.value.json())
    expect(save_btn).to_be_disabled()
    wa1 = _sorted_words(e2e_world, zid_a)
    assert [(w["id"], w["lemma"], w["word_destination"], w["selected"]) for w in wa1] == [
        (id_bei, "der", "у", 1),
        (id_der, "das", "этот", 0),
        (id_baum, "Baum", "дерево", 0),
    ]
    assert e2e_world.adapter.get_overview_selection_entries(zid_a) == [(1, 0, "der")]

    # Undo both renames and Save -> reverts cleanly to original bei/der
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    _press_history_shortcut_outside_editor(e2e_page, "Control+z")
    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as r_a_undo:
        save_btn.click()
    assert r_a_undo.value.status == 200
    assert [(w["id"], w["lemma"]) for w in _sorted_words(e2e_world, zid_a)[:2]] == [
        (id_bei, "bei"),
        (id_der, "der"),
    ]
    assert e2e_world.adapter.get_overview_selection_entries(zid_a) == [(1, 0, "bei")]

    # Case B: Order 2 control (der -> das FIRST, then bei -> der, Save + remount + edit)
    zid_b = "20261228060435"
    _seed_beim_save_admission(e2e_world, zid_b)
    e2e_world.open_desk(e2e_page, zid_b, wait_sse=True)
    wb0 = _sorted_words(e2e_world, zid_b)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "das", row_index=1)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "der", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as r_b:
        save_btn.click()
    assert r_b.value.status == 200
    e2e_page.get_by_test_id("kw-tab-chip-3").click()
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "edited-first", row_index=0)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    wb1 = _sorted_words(e2e_world, zid_b)
    assert [(w["id"], w["lemma"], w["word_destination"]) for w in wb1[:2]] == [
        (wb0[0]["id"], "der", "edited-first"),
        (wb0[1]["id"], "das", "этот"),
    ]

    # Case C: Two-way swap [bei -> der, der -> bei] MUST NEVER return HTTP 500
    zid_c = "20261228060436"
    _seed_beim_save_admission(e2e_world, zid_c)
    e2e_world.open_desk(e2e_page, zid_c, wait_sse=True)
    wc0 = _sorted_words(e2e_world, zid_c)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "der", row_index=0)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "bei", row_index=1)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url) as r_c:
        save_btn.click()
    _wait_save_idle(e2e_page)
    assert r_c.value.status < 500, f"Swap returned unexpected server error {r_c.value.status}: {r_c.value.text()}"
    wc1 = _sorted_words(e2e_world, zid_c)
    if r_c.value.status == 200:
        assert [(w["id"], w["lemma"], w["word_destination"]) for w in wc1[:2]] == [
            (wc0[0]["id"], "der", "у"),
            (wc0[1]["id"], "bei", "этот"),
        ]
    else:
        assert r_c.value.status in (400, 409)
        assert [(w["id"], w["lemma"], w["word_destination"]) for w in wc1[:2]] == [
            (wc0[0]["id"], "bei", "у"),
            (wc0[1]["id"], "der", "этот"),
        ]


def test_save_admission_f14_ui_navigation_and_visibility_write_ordering(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F14 UI: Both navigation/pagehide delivery orders keep newest draft; repeated hidden events do not duplicate."""
    # Sub-case 1: Real navigation (about:blank), inverted arrival [close newest first, manual older second]
    zid_inv = e2e_world.seed_two_sentence_session("20261228060437")
    e2e_world.open_desk(e2e_page, zid_inv, wait_sse=True)
    e2e_page.evaluate("() => { window.__CONFIG__.auto_save_on_close = true; }")

    held_inv: list = []
    e2e_page.route("**/session/save", lambda route: held_inv.append(route))
    e2e_page.on("dialog", lambda dialog: dialog.accept())
    try:
        _edit_cell_and_enter(e2e_page, "kw-cell-translation", "original-draft")
        e2e_page.evaluate("() => { window.__f14Wait = window.onSaveClick(false); }")
        _wait_for_held_route(e2e_page, held_inv, 1)
        _edit_cell_and_enter(e2e_page, "kw-cell-translation", "newest-draft")
        e2e_page.goto("about:blank", wait_until="commit")
        _wait_for_held_route(e2e_page, held_inv, 2)

        # Deliver newer close request FIRST, then older manual request SECOND
        from playwright.sync_api import Error as PlaywrightError

        fulfill_errors: list[str] = []
        resp_close = held_inv[1].fetch()
        assert resp_close.status == 200
        try:
            held_inv[1].fulfill(response=resp_close)
        except PlaywrightError as exc:
            fulfill_errors.append(f"close:{exc}")
        resp_manual = held_inv[0].fetch()
        try:
            held_inv[0].fulfill(response=resp_manual)
        except PlaywrightError as exc:
            fulfill_errors.append(f"manual:{exc}")
    finally:
        e2e_page.unroute("**/session/save")

    assert _sorted_words(e2e_world, zid_inv)[0]["word_destination"] == "newest-draft"
    e2e_world.open_desk(e2e_page, zid_inv, wait_sse=True)
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("newest-draft")

    # Sub-case 2: Forward delivery order [manual older first, pagehide close newer second] keeps newest-draft
    zid_fwd = e2e_world.seed_two_sentence_session("20261228060438")
    e2e_world.open_desk(e2e_page, zid_fwd, wait_sse=True)
    e2e_page.evaluate("() => { window.__CONFIG__.auto_save_on_close = true; }")

    held_fwd: list = []
    e2e_page.route("**/session/save", lambda route: held_fwd.append(route))
    try:
        _edit_cell_and_enter(e2e_page, "kw-cell-translation", "original-draft")
        e2e_page.evaluate("() => { window.__f14WaitFwd = window.onSaveClick(false); }")
        _wait_for_held_route(e2e_page, held_fwd, 1)
        _edit_cell_and_enter(e2e_page, "kw-cell-translation", "newest-draft")
        e2e_page.evaluate("() => window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: false}))")
        _wait_for_held_route(e2e_page, held_fwd, 2)

        resp_0 = held_fwd[0].fetch()
        assert resp_0.status == 200
        held_fwd[0].fulfill(response=resp_0)
        resp_1 = held_fwd[1].fetch()
        assert resp_1.status == 200
        held_fwd[1].fulfill(response=resp_1)
    finally:
        e2e_page.unroute("**/session/save")

    assert _sorted_words(e2e_world, zid_fwd)[0]["word_destination"] == "newest-draft"
    e2e_world.open_desk(e2e_page, zid_fwd, wait_sse=True)
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("newest-draft")

    # Sub-case 3: Repeated hidden visibilitychange emits one close save; aborted close never acknowledges; pageshow OK
    zid_vis = e2e_world.seed_two_sentence_session("20261228060439")
    e2e_world.open_desk(e2e_page, zid_vis, wait_sse=True)
    e2e_page.evaluate("() => { window.__CONFIG__.auto_save_on_close = true; }")
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "vis-draft")

    aborted_reqs: list[dict] = []

    def _abort_close(route):
        aborted_reqs.append(route.request.post_data_json or {})
        route.abort("failed")

    e2e_page.route("**/session/save", _abort_close)
    try:
        e2e_page.evaluate(
            """() => {
                const orig = Object.getOwnPropertyDescriptor(Document.prototype, 'visibilityState')
                    || Object.getOwnPropertyDescriptor(document, 'visibilityState');
                window.__f14OrigVis = orig;
                Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
                document.dispatchEvent(new Event('visibilitychange'));
                document.dispatchEvent(new Event('visibilitychange'));
            }"""
        )
        _wait_for_held_route(e2e_page, aborted_reqs, 1)
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        assert len(aborted_reqs) == 1, f"Duplicate close saves dispatched on repeated hidden events: {aborted_reqs}"
        assert e2e_page.evaluate("() => window.isDirty()") is True
        assert _sorted_words(e2e_world, zid_vis)[0]["word_destination"] == "дом"
    finally:
        e2e_page.unroute("**/session/save")
        e2e_page.evaluate(
            """() => {
                if (window.__f14OrigVis) Object.defineProperty(document, 'visibilityState', window.__f14OrigVis);
                else delete document.visibilityState;
                document.dispatchEvent(new Event('visibilitychange'));
                window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
            }"""
        )

    # After visibility/pageshow restore, deliberate Save persists vis-draft cleanly
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    expect(save_btn).to_be_enabled()
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    assert _sorted_words(e2e_world, zid_vis)[0]["word_destination"] == "vis-draft"


def test_save_admission_4_4_ui_f6_deep_matrix_noncommit_readfail_divergence_stalemount_mixed(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Task 4.4 F6 deep UI matrix: proven non-commit, read fail, concurrent divergence, stale mount & mixed batch."""
    # 1. Proven non-commit: abort /session/save before reaching server, type Villa, reconcile -> saves Haus->Villa once
    zid_nc = e2e_world.seed_two_sentence_session("20261228060441")
    e2e_world.open_desk(e2e_page, zid_nc, wait_sse=True)
    save_btn = e2e_page.get_by_test_id("kw-btn-save")
    lemma_cell = e2e_page.get_by_test_id("kw-cell-lemma").first

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    e2e_page.route("**/session/save", lambda route: route.abort("failed"))
    try:
        save_btn.click()
        _wait_save_idle(e2e_page)
    finally:
        e2e_page.unroute("**/session/save")
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid_nc)] == ["Haus", "Baum"]
    assert e2e_page.evaluate("() => window.isDirty()") is True

    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")
    nc_saves: list[tuple[int, list[dict]]] = []

    def _cap_nc(route):
        body = route.request.post_data_json or {}
        resp = route.fetch()
        nc_saves.append((resp.status, list(body.get("deltas") or [])))
        route.fulfill(response=resp)

    e2e_page.route("**/session/save", _cap_nc)
    try:
        # First click reconciles proven non-commit (0 save writes during status check)
        save_btn.click()
        _wait_save_idle(e2e_page)
        assert nc_saves == [], f"Reconciliation must verify status before sending write: {nc_saves}"
        assert e2e_page.evaluate("() => window.isDirty()") is True
        # Deliberate Save now targets original Haus -> Villa cleanly once
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_btn.click()
        _wait_save_idle(e2e_page)
        assert len(nc_saves) == 1 and nc_saves[0][0] == 200
        assert nc_saves[0][1][0]["target_lemma"] == "Haus" and nc_saves[0][1][0]["value"] == "Villa"
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid_nc)] == ["Villa", "Baum"]
    finally:
        e2e_page.unroute("**/session/save")

    # 2. Read failure during reconciliation: 0 blind retries, Villa preserved, Delete blocked; recovers cleanly
    zid_rf = e2e_world.seed_two_sentence_session("20261228060442")
    e2e_world.open_desk(e2e_page, zid_rf, wait_sse=True)
    row0_rf = e2e_page.locator('[data-testid="kw-lemma-row"][data-row-id="0"]')
    row0_rf.click()
    e2e_world.flush_pending_saves(e2e_page)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")

    held_rf: list = []
    e2e_page.route(
        "**/session/save",
        lambda route: held_rf.append(route) if not held_rf else route.continue_(),
    )
    try:
        save_btn.click()
        _wait_for_held_route(e2e_page, held_rf, 1)
        assert held_rf[0].fetch().status == 200
        held_rf[0].abort("failed")
        _wait_save_idle(e2e_page)
    finally:
        e2e_page.unroute("**/session/save")
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")

    rf_saves: list[dict] = []
    e2e_page.route(
        "**/session/save",
        lambda route: (rf_saves.append(route.request.post_data_json or {}), route.abort("failed")),
    )
    e2e_page.route(
        "**/session/status*",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body='{"status":"error","error_code":"SERVER_ERROR","message":"read down"}',
        ),
    )
    try:
        save_btn.click()
        _wait_save_idle(e2e_page)
        assert rf_saves == [], f"Read failure must never trigger blind Save retry: {rf_saves}"
        expect(lemma_cell).to_have_text("Villa")
        assert e2e_page.evaluate("() => window.isDirty()") is True
        # Dependent Delete stays blocked while reconciliation fails
        e2e_page.get_by_test_id("kw-btn-delete").click()
        expect(row0_rf).to_be_visible()
    finally:
        e2e_page.unroute("**/session/status*")
        e2e_page.unroute("**/session/save")

    # Once status read recovers, reconcile adopts Heim and deliberate Save persists Villa
    save_btn.click()
    _wait_save_idle(e2e_page)
    with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
        save_btn.click()
    _wait_save_idle(e2e_page)
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid_rf)] == ["Villa", "Baum"]

    # 3. Concurrent divergence: durable row changed to Schloss externally -> 0 blind saves, Villa retained
    zid_dv = e2e_world.seed_two_sentence_session("20261228060443")
    e2e_world.open_desk(e2e_page, zid_dv, wait_sse=True)
    w_dv0 = _sorted_words(e2e_world, zid_dv)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    held_dv: list = []
    e2e_page.route(
        "**/session/save",
        lambda route: held_dv.append(route) if not held_dv else route.continue_(),
    )
    try:
        save_btn.click()
        _wait_for_held_route(e2e_page, held_dv, 1)
        assert held_dv[0].fetch().status == 200
        held_dv[0].abort("failed")
        _wait_save_idle(e2e_page)
    finally:
        e2e_page.unroute("**/session/save")

    # Another view mutates Heim -> Schloss directly against controller
    st_ext, _ = e2e_world.api_request("POST", "/session/save", {
        "session_zid": zid_dv, "language": "de",
        "client_id": "kw-other-div", "client_save_seq": 1,
        "deltas": [{
            "row_id": 0, "word_id": w_dv0[0]["id"], "sentence_idx": 1, "token_order": 0,
            "target_lemma": "Heim", "column": "WordSource", "value": "Schloss", "expected_value": "Heim",
        }],
    })
    assert st_ext == 200
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")

    dv_saves: list[dict] = []
    e2e_page.route(
        "**/session/save",
        lambda route: (dv_saves.append(route.request.post_data_json or {}), route.abort("failed")),
    )
    try:
        save_btn.click()
        _wait_save_idle(e2e_page)
        assert dv_saves == [], f"Concurrent divergence must block automatic retry: {dv_saves}"
        expect(lemma_cell).to_have_text("Villa")
        assert e2e_page.evaluate("() => window.isDirty()") is True
        assert [w["lemma"] for w in _sorted_words(e2e_world, zid_dv)] == ["Schloss", "Baum"]
    finally:
        e2e_page.unroute("**/session/save")

    # 4. Stale mount: dropped reply for Session 1 after navigating to Session 2 cannot poison Session 2
    zid_m1 = e2e_world.seed_two_sentence_session("20261228060444")
    zid_m2 = e2e_world.seed_two_sentence_session("20261228060445")
    e2e_world.open_desk(e2e_page, zid_m1, wait_sse=True)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    held_m1: list = []
    e2e_page.route(
        "**/session/save",
        lambda route: held_m1.append(route) if not held_m1 else route.continue_(),
    )
    try:
        e2e_page.evaluate("() => { window.__f6StaleP = window.onSaveClick(false); }")
        _wait_for_held_route(e2e_page, held_m1, 1)
        assert held_m1[0].fetch().status == 200
        e2e_world.open_desk(e2e_page, zid_m2, wait_sse=True)
        try:
            held_m1[0].abort("failed")
        except Exception:
            pass
    finally:
        e2e_page.unroute("**/session/save")
    assert e2e_page.evaluate("() => window.isDirty()") is False
    expect(e2e_page.get_by_test_id("kw-btn-save")).to_be_disabled()
    assert [w["lemma"] for w in _sorted_words(e2e_world, zid_m2)] == ["Haus", "Baum"]

    # 5. Lost reply during mixed batch (WordSource + WordDestination): adopts both, saves only remaining Heim->Villa
    zid_mx = e2e_world.seed_two_sentence_session("20261228060446")
    e2e_world.open_desk(e2e_page, zid_mx, wait_sse=True)
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Heim")
    _edit_cell_and_enter(e2e_page, "kw-cell-translation", "дом-2")
    held_mx: list = []
    e2e_page.route(
        "**/session/save",
        lambda route: held_mx.append(route) if not held_mx else route.continue_(),
    )
    try:
        save_btn.click()
        _wait_for_held_route(e2e_page, held_mx, 1)
        assert held_mx[0].fetch().status == 200
        held_mx[0].abort("failed")
        _wait_save_idle(e2e_page)
    finally:
        e2e_page.unroute("**/session/save")
    _edit_cell_and_enter(e2e_page, "kw-cell-lemma", "Villa")

    mx_saves: list[list[dict]] = []

    def _cap_mx(route):
        body = route.request.post_data_json or {}
        resp = route.fetch()
        mx_saves.append(list(body.get("deltas") or []))
        route.fulfill(response=resp)

    e2e_page.route("**/session/save", _cap_mx)
    try:
        save_btn.click()
        _wait_save_idle(e2e_page)
        assert mx_saves == []
        pending_mx = _pending_deltas(e2e_page)
        assert len(pending_mx) == 1 and pending_mx[0]["column"] == "WordSource"
        assert pending_mx[0]["target_lemma"] == "Heim" and pending_mx[0]["value"] == "Villa"
        with e2e_page.expect_response(lambda r: "/session/save" in r.url and r.status == 200):
            save_btn.click()
        _wait_save_idle(e2e_page)
        assert len(mx_saves) == 1 and len(mx_saves[0]) == 1
        assert mx_saves[0][0]["target_lemma"] == "Heim" and mx_saves[0][0]["value"] == "Villa"
        w_mx = _sorted_words(e2e_world, zid_mx)
        assert w_mx[0]["lemma"] == "Villa" and w_mx[0]["word_destination"] == "дом-2"
        # Undo reverses Villa->Heim cleanly without losing committed дом-2
        _press_history_shortcut_outside_editor(e2e_page, "Control+z")
        expect(lemma_cell).to_have_text("Heim")
        expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("дом-2")
        e2e_world.reload_desk(e2e_page)
        expect(e2e_page.get_by_test_id("kw-cell-lemma").first).to_have_text("Villa")
        expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("дом-2")
    finally:
        e2e_page.unroute("**/session/save")
