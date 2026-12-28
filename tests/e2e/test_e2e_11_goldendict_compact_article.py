"""E2E-11 (UC-11): GoldenDict compact article rendering, token tagging persistence, export, auth, and escaping."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_11_smoke_compact_article_render_tag_and_export(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-11 golden path: compact article renders without Desk chrome, persists tag to SQLite, exports TSV."""
    zid = e2e_world.seed_two_sentence_session("20261215061101")
    e2e_page.goto(e2e_world.dict_url(zid, theme="compact"), wait_until="domcontentloaded")

    article = e2e_page.get_by_test_id("kw-dict-article")
    expect(article).to_be_visible()
    expect(article).to_have_attribute("role", "article")
    expect(article).to_have_attribute("data-kw-article-bound", "1")
    expect(e2e_page.get_by_test_id("kw-dict-source")).to_contain_text("Das Haus ist gross.")
    expect(e2e_page.get_by_test_id("kw-dict-translation")).to_contain_text("Дом большой.")
    expect(e2e_page.get_by_test_id("kw-dict-lemma-table")).to_be_visible()
    expect(e2e_page.get_by_test_id("kw-dict-row")).to_have_count(2)
    expect(e2e_page.get_by_test_id("kw-action-toolbar")).to_have_count(0)

    first_cb = e2e_page.get_by_test_id("kw-dict-tag-checkbox").first
    with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
        first_cb.click()
    expect(first_cb).to_be_checked()
    expect(e2e_page.get_by_test_id("kw-dict-status")).to_contain_text("Saved")

    selected_words = [w for w in e2e_world.get_words(zid) if w["selected"] == 1]
    assert len(selected_words) == 1

    with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-dict-export-btn").click()
    expect(e2e_page.get_by_test_id("kw-dict-status")).to_contain_text("Exported 1 card")
    assert len(list(e2e_world.favorites_dir.glob("*.tsv"))) == 1


def test_e2e_11_api_lookup_auth_and_xss_escaping_boundaries(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """/api/v1/lookup fails closed without valid X-API-Token and compact article escapes HTML payloads."""
    status, _ = e2e_world.api_request(
        "GET",
        "/api/v1/lookup?text=Das+Haus.&language=de",
        token="",
    )
    assert status == 403, status

    xss_text = "<img src=x onerror=window.__xss=1> Haus."
    rows = [
        ["0", "Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", xss_text, "Дом.", "0"],
    ]
    xss_zid = e2e_world.seed_session("20261215061102", xss_text, rows, text_mode="single")
    e2e_page.goto(e2e_world.dict_url(xss_zid, theme="dark"), wait_until="domcontentloaded")

    expect(e2e_page.get_by_test_id("kw-dict-source")).to_contain_text("<img src=x onerror=window.__xss=1>")
    assert e2e_page.evaluate("() => window.__xss") is None


def test_e2e_11_step722_phase5_f9_beim_lookup_constituent_export(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.22 Tasks 5.1-5.2: Compact lookup preserves Beim constituent target_lemma for one or both members."""
    import csv

    zid = "20261225061109"
    e2e_world.adapter.save_session(
        session_zid=zid,
        slug=f"lookup-beim-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Beim Haus.",
        sentences=[{
            "session_zid": zid, "sentence_index": 1,
            "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
        }],
        words=[
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "bei",
                "pos": "ADP", "word_destination": "pri", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "der",
                "pos": "DET", "word_destination": "art", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 1,
                "quotation": "Haus", "inflected_form": "Haus", "lemma": "Haus",
                "pos": "NOUN", "word_destination": "dom", "selected": 0,
            },
        ],
    )

    e2e_page.goto(e2e_world.dict_url(zid, theme="compact"), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")

    der_row = e2e_page.locator('[data-testid="kw-dict-row"]').filter(
        has=e2e_page.locator(".col-lemma", has_text="der")
    ).first
    bei_row = e2e_page.locator('[data-testid="kw-dict-row"]').filter(
        has=e2e_page.locator(".col-lemma", has_text="bei")
    ).first

    # 1. Select ONLY 'der' and export -> payload carries target_lemma='der'; TSV has only 'der'; 'bei' stays untouched
    with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
        der_row.get_by_test_id("kw-dict-tag-checkbox").click()

    captured: list[dict] = []
    e2e_page.route(
        "**/api/v1/export",
        lambda route: (captured.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-dict-export-btn").click()
    finally:
        e2e_page.unroute("**/api/v1/export")

    assert len(captured) == 1
    tcoords = captured[0].get("target_coordinates") or []
    assert len(tcoords) == 1 and tcoords[0].get("target_lemma") == "der", captured[0]
    tsv_path = e2e_world.favorites_dir / f"{zid}-lookup-beim-{zid}.de.tsv"
    assert tsv_path.is_file()
    rows_one = list(csv.DictReader(tsv_path.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert [r["WordSource"] for r in rows_one] == ["der"]
    assert {w["lemma"]: w["selected"] for w in e2e_world.get_words(zid)} == {"bei": 0, "der": 1, "Haus": 0}

    # 2. Also select 'bei' -> exporting both sends both distinct constituents and writes both rows once
    with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
        bei_row.get_by_test_id("kw-dict-tag-checkbox").click()

    captured_both: list[dict] = []
    e2e_page.route(
        "**/api/v1/export",
        lambda route: (captured_both.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-dict-export-btn").click()
    finally:
        e2e_page.unroute("**/api/v1/export")

    assert len(captured_both) == 1
    assert sorted(t.get("target_lemma") for t in (captured_both[0].get("target_coordinates") or [])) == ["bei", "der"]
    rows_both = list(csv.DictReader(tsv_path.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert sorted(r["WordSource"] for r in rows_both) == ["bei", "der"]


def test_e2e_11_step723_phase6_a6_beim_lookup_plane_isolation_and_greek_sigma(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Step 7.23 Phase 6 (Tasks 6.4-6.5 / A6): Lookup child tag isolates Overview partial slot & preserves sigma key."""
    import csv

    zid = "20261226061119"
    e2e_world.adapter.save_session(
        session_zid=zid,
        slug=f"lookup-ov-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\n\u039b\u038c\u0393\u039f\u03a3.",
        sentences=[
            {
                "session_zid": zid, "sentence_index": 1,
                "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
            },
            {
                "session_zid": zid, "sentence_index": 2,
                "sentence_source": "\u039b\u038c\u0393\u039f\u03a3.", "sentence_destination": "Word.",
            },
        ],
        words=[
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "bei",
                "pos": "ADP", "word_destination": "pri", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "der",
                "pos": "DET", "word_destination": "art", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 2, "token_order": 0,
                "quotation": "\u039b\u038c\u0393\u039f\u03a3", "inflected_form": "\u039b\u038c\u0393\u039f\u03a3",
                "lemma": "\u039b\u038c\u0393\u039f\u03a3", "pos": "NOUN", "word_destination": "word", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 2, "token_order": 0,
                "quotation": "\u039b\u038c\u0393\u039f\u03a3", "inflected_form": "\u039b\u038c\u0393\u039f\u03a3",
                "lemma": "\u03ba\u03b1\u03af", "pos": "CCONJ", "word_destination": "and", "selected": 0,
            },
        ],
    )
    # Pre-select ONLY 'der' in Overview (child flags stay 0)
    assert e2e_world.adapter.update_word_selection(
        zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
    ) is True

    e2e_page.goto(e2e_world.dict_url(zid, theme="compact"), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")

    bei_row = e2e_page.locator('[data-testid="kw-dict-row"]').filter(
        has=e2e_page.locator(".col-lemma", has_text="bei")
    ).first
    sigma_row = e2e_page.locator('[data-testid="kw-dict-row"]').filter(
        has=e2e_page.locator(".col-lemma", has_text="\u039b\u038c\u0393\u039f\u03a3")
    ).first

    # 1. Tag ONLY 'bei' and Greek 'ΛΌΓΟΣ' in lookup -> capture exact /api/v1/tag payloads
    tag_payloads: list[dict] = []
    e2e_page.route(
        "**/api/v1/tag",
        lambda route: (tag_payloads.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
            bei_row.get_by_test_id("kw-dict-tag-checkbox").click()
        with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
            sigma_row.get_by_test_id("kw-dict-tag-checkbox").click()
    finally:
        e2e_page.unroute("**/api/v1/tag")

    assert len(tag_payloads) == 2
    assert tag_payloads[0]["occurrence_targets"] == [{"sentence_idx": 1, "token_order": 0, "target_lemma": "bei"}]
    assert tag_payloads[1]["occurrence_targets"] == [
        {"sentence_idx": 2, "token_order": 0, "target_lemma": "\u03bb\u03cc\u03b3\u03bf\u03c2"}
    ]

    # Child plane has ONLY bei + ΛΌΓΟΣ selected; Overview plane STILL has ONLY 'der' (strict isolation!)
    assert {w["lemma"]: w["selected"] for w in e2e_world.get_words(zid)} == {
        "bei": 1, "der": 0, "\u039b\u038c\u0393\u039f\u03a3": 1, "\u03ba\u03b1\u03af": 0
    }
    assert e2e_world.adapter.get_overview_selection_entries(zid) == [(1, 0, "der")]

    # 2. Export from lookup sends exact target_lemma keys and exports ONLY bei + ΛΌΓΟΣ
    exp_payloads: list[dict] = []
    e2e_page.route(
        "**/api/v1/export",
        lambda route: (exp_payloads.append(route.request.post_data_json or {}), route.continue_()),
    )
    try:
        with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-dict-export-btn").click()
    finally:
        e2e_page.unroute("**/api/v1/export")

    assert len(exp_payloads) == 1
    assert [t.get("target_lemma") for t in (exp_payloads[0].get("target_coordinates") or [])] == [
        "bei", "\u03bb\u03cc\u03b3\u03bf\u03c2"
    ]
    tsv_path = e2e_world.favorites_dir / f"{zid}-lookup-ov-{zid}.de.tsv"
    rows = list(csv.DictReader(tsv_path.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
    assert [r["WordSource"] for r in rows] == ["bei", "\u039b\u038c\u0393\u039f\u03a3"]
    assert e2e_world.adapter.get_overview_selection_entries(zid) == [(1, 0, "der")]


def test_save_admission_f18_ui_compact_article_tagqueue_drift_stops_export(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F18 compact dictionary RED: Checkbox toggle during tagQueue drain stops Export & preserves newer checkboxes."""
    import csv
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import _wait_for_held_route
    from tests.e2e.test_e2e_08_export_and_toolbar_outcomes import _seed_beim_session_for_f9

    # 1. Positive control: No drift while tagQueue drains exports ONLY bei
    zid_ok = "20261228151310"
    _seed_beim_session_for_f9(e2e_world, zid_ok)
    e2e_page.goto(e2e_world.dict_url(zid_ok, theme="compact"), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")

    held_ok: list = []
    e2e_page.route("**/api/v1/tag", lambda route: held_ok.append(route), times=1)
    try:
        bei_cb_ok = e2e_page.locator('[data-testid="kw-dict-row"]').filter(
            has=e2e_page.locator(".col-lemma", has_text="bei")
        ).first.get_by_test_id("kw-dict-tag-checkbox")
        bei_cb_ok.click()
        _wait_for_held_route(e2e_page, held_ok, 1)
        e2e_page.get_by_test_id("kw-dict-export-btn").click()
        resp_tag_ok = held_ok[0].fetch()
        assert resp_tag_ok.status == 200
        with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url and r.status == 200):
            held_ok[0].fulfill(response=resp_tag_ok)
    finally:
        e2e_page.unroute("**/api/v1/tag")

    ok_tsvs = sorted(e2e_world.favorites_dir.rglob(f"{zid_ok}*.tsv"))
    assert len(ok_tsvs) == 1
    with ok_tsvs[0].open(encoding="utf-8-sig", newline="") as stream:
        assert [(r["WordSource"], r["WordDestination"]) for r in csv.DictReader(stream, delimiter="\t")] == [
            ("bei", "pri")
        ]

    # 2. Primary RED case: User toggles Haus while beginExportAttempt waits for bei tag in tagQueue
    zid_drift = "20261228151311"
    _seed_beim_session_for_f9(e2e_world, zid_drift)
    e2e_page.goto(e2e_world.dict_url(zid_drift, theme="compact"), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")

    bei_cb = e2e_page.locator('[data-testid="kw-dict-row"]').filter(
        has=e2e_page.locator(".col-lemma", has_text="bei")
    ).first.get_by_test_id("kw-dict-tag-checkbox")
    haus_cb = e2e_page.locator('[data-testid="kw-dict-row"]').filter(
        has=e2e_page.locator(".col-lemma", has_text="Haus")
    ).first.get_by_test_id("kw-dict-tag-checkbox")
    export_btn = e2e_page.get_by_test_id("kw-dict-export-btn")

    held_drift: list = []
    export_reqs: list[dict] = []

    def _hold_first_tag(route) -> None:
        if not held_drift:
            held_drift.append(route)
        else:
            route.continue_()

    e2e_page.route("**/api/v1/tag", _hold_first_tag)
    e2e_page.on(
        "request",
        lambda req: export_reqs.append(req.post_data_json or {})
        if req.method == "POST" and "/api/v1/export" in req.url
        else None,
    )
    try:
        bei_cb.click()
        _wait_for_held_route(e2e_page, held_drift, 1)
        # Click Export while bei tag is in flight
        export_btn.click()
        expect(export_btn).to_be_disabled()
        # User toggles Haus checkbox BEFORE queued bei tag settles
        haus_cb.click()
        resp_tag_1 = held_drift[0].fetch()
        assert resp_tag_1.status == 200
        with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
            held_drift[0].fulfill(response=resp_tag_1)
        expect(export_btn).to_be_enabled()
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    finally:
        e2e_page.unroute("**/api/v1/tag")

    # Queued tags both settled in SQLite and DOM checkboxes stayed intact
    expect(bei_cb).to_be_checked()
    expect(haus_cb).to_be_checked()
    assert {w["lemma"]: w["selected"] for w in e2e_world.get_words(zid_drift)} == {
        "bei": 1, "der": 0, "Haus": 1, "Baum": 0,
    }
    # Export MUST have stopped visibly before calling /api/v1/export (zero TSV for zid_drift)
    assert export_reqs == [], f"F18 compact drift: /api/v1/export dispatched after checkbox toggle: {export_reqs}"
    assert list(e2e_world.favorites_dir.rglob(f"{zid_drift}*.tsv")) == []
    status_txt = e2e_page.get_by_test_id("kw-dict-status").inner_text().lower()
    assert "exported" not in status_txt, status_txt

    # Deliberate fresh Export click AFTER drift succeeds with both retained choices
    with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url and r.status == 200):
        export_btn.click()
    fresh_tsvs = sorted(e2e_world.favorites_dir.rglob(f"{zid_drift}*.tsv"))
    assert len(fresh_tsvs) == 1
    with fresh_tsvs[0].open(encoding="utf-8-sig", newline="") as stream:
        assert [(r["WordSource"], r["WordDestination"]) for r in csv.DictReader(stream, delimiter="\t")] == [
            ("bei", "pri"),
            ("Haus", "dom"),
        ]


# =============================================================================
# Phase 1D (Task 1.17): F23/F25/F26 Compact Dictionary Tag & Export Verification
# =============================================================================


def test_save_admission_f23_f26_ui_compact_article_invalid_tag_acks_never_mark_saved(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F26 UI RED: Empty, non-success, foreign-session & blank-fingerprint HTTP 200 Tag replies never mark Saved."""
    cases = [
        ("empty_body", {"status": 200, "body": "", "content_type": "application/json"}),
        ("empty_json", {"status": 200, "body": "{}", "content_type": "application/json"}),
        (
            "foreign_session",
            {
                "status": 200,
                "body": '{"status":"success","data":{"session_zid":"20241101120000","fingerprint":"fp-foreign"}}',
                "content_type": "application/json",
            },
        ),
        (
            "blank_fingerprint",
            {
                "status": 200,
                "body": None,  # Filled per-session below with matching session_zid and whitespace fingerprint
                "content_type": "application/json",
            },
        ),
    ]

    for idx, (label, spec) in enumerate(cases, start=1):
        zid = e2e_world.seed_two_sentence_session(f"2026122816430{idx}")
        e2e_page.goto(e2e_world.dict_url(zid, theme="compact"), wait_until="domcontentloaded")
        expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")
        status_el = e2e_page.get_by_test_id("kw-dict-status")
        first_cb = e2e_page.get_by_test_id("kw-dict-tag-checkbox").first
        export_btn = e2e_page.get_by_test_id("kw-dict-export-btn")

        body_str = spec["body"]
        if body_str is None:
            body_str = f'{{"status":"success","data":{{"session_zid":"{zid}","fingerprint":"   "}}}}'

        def _fulfill_tag(route) -> None:
            route.fulfill(status=spec["status"], body=body_str, content_type=spec["content_type"])

        e2e_page.route("**/api/v1/tag", _fulfill_tag, times=1)
        try:
            with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url):
                first_cb.click()
            e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        finally:
            e2e_page.unroute("**/api/v1/tag")

        status_text = status_el.inner_text()
        ack_flag = first_cb.evaluate("el => Boolean(el._kwAckChecked)")
        assert "saved" not in status_text.lower(), f"F26 ({label}): Invalid 200 Tag showed Saved: {status_text!r}"
        assert ack_flag is False, f"F26 ({label}): Invalid 200 Tag advanced _kwAckChecked to True"
        expect(first_cb).not_to_be_checked()
        assert not any(w["selected"] for w in e2e_world.get_words(zid)), f"F26 ({label}): SQLite mutated"

        # Subsequent Export against REAL /api/v1/export MUST NOT select row 0 or create a TSV
        inflight = {"count": 0}

        def _on_req(req) -> None:
            if "/api/v1/export" in req.url:
                inflight["count"] += 1

        def _on_done(req) -> None:
            if "/api/v1/export" in req.url:
                inflight["count"] = max(0, inflight["count"] - 1)

        e2e_page.on("request", _on_req)
        e2e_page.on("requestfinished", _on_done)
        e2e_page.on("requestfailed", _on_done)
        try:
            export_btn.click()
            expect(export_btn).to_be_enabled()
            e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        finally:
            e2e_page.remove_listener("request", _on_req)
            e2e_page.remove_listener("requestfinished", _on_done)
            e2e_page.remove_listener("requestfailed", _on_done)

        assert not any(w["selected"] for w in e2e_world.get_words(zid)), (
            f"F26 ({label}): Export after invalid Tag mutated SQLite selection"
        )
        assert list(e2e_world.favorites_dir.rglob(f"{zid}*.tsv")) == [], (
            f"F26 ({label}): Export after invalid Tag created unexpected TSV"
        )


def test_save_admission_f23_f26_ui_compact_article_invalid_export_acks_and_lost_reply(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F25 UI RED: Malformed/foreign 200 Export cannot claim success; lost favorites_saved reply reports uncertainty."""
    zid = e2e_world.seed_two_sentence_session("20261228164305")
    e2e_page.goto(e2e_world.dict_url(zid, theme="compact"), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")
    status_el = e2e_page.get_by_test_id("kw-dict-status")
    export_btn = e2e_page.get_by_test_id("kw-dict-export-btn")

    with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-dict-tag-checkbox").first.click()
    expect(status_el).to_contain_text("Saved")

    # 1. Synthetic empty 200 Export data={} MUST NOT announce 'Export started!' or success
    e2e_page.route(
        "**/api/v1/export",
        lambda route: route.fulfill(status=200, json={"status": "success", "data": {}}),
        times=1,
    )
    try:
        with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url):
            export_btn.click()
        expect(export_btn).to_be_enabled()
    finally:
        e2e_page.unroute("**/api/v1/export")
    msg_empty = status_el.inner_text()
    cls_empty = status_el.get_attribute("class") or ""
    assert "started" not in msg_empty.lower() and "is-success" not in cls_empty, (msg_empty, cls_empty)

    # 2. Foreign session_zid + invalid delivery_state + count 42 MUST NOT announce 'Exported 42 cards'
    e2e_page.route(
        "**/api/v1/export",
        lambda route: route.fulfill(
            status=200,
            json={
                "status": "success",
                "data": {"session_zid": "20241101120000", "exported_count": 42, "delivery_state": "nonsense"},
            },
        ),
        times=1,
    )
    try:
        with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url):
            export_btn.click()
        expect(export_btn).to_be_enabled()
    finally:
        e2e_page.unroute("**/api/v1/export")
    msg_foreign = status_el.inner_text()
    cls_foreign = status_el.get_attribute("class") or ""
    assert "42" not in msg_foreign and "is-success" not in cls_foreign, (msg_foreign, cls_foreign)

    # 3. Real favorites_saved commit on server with dropped reply reports uncertain outcome, never bare Offline failed
    captured_real: list[tuple[int, str | None]] = []
    export_attempts: list[str] = []

    def _drop_after_commit(route) -> None:
        export_attempts.append(route.request.url)
        real = route.fetch()
        captured_real.append((real.status, (real.json().get("data") or {}).get("delivery_state")))
        route.abort("failed")

    e2e_page.route("**/api/v1/export", _drop_after_commit, times=1)
    try:
        export_btn.click()
        expect(export_btn).to_be_enabled()
        e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    finally:
        e2e_page.unroute("**/api/v1/export")

    assert captured_real == [(200, "favorites_saved")], captured_real
    assert len(list(e2e_world.favorites_dir.rglob(f"{zid}*.tsv"))) == 1
    assert len(export_attempts) == 1, f"Lost reply must not auto-retry export: {export_attempts}"
    msg_lost = status_el.inner_text()
    low_lost = msg_lost.lower()
    assert low_lost != "offline (export failed)", (
        f"F25: Committed lost reply reported plain Offline failure: {msg_lost!r}"
    )
    assert any(tok in low_lost for tok in ("unknown", "uncertain", "verify", "may have")), (
        f"F25: Lost reply status must clearly report uncertain outcome: {msg_lost!r}"
    )


def test_save_admission_f23_f26_ui_compact_article_stale_click_and_valid_controls(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F23/F25/F26 UI controls: Real stale compact click returns 409 ROW_STALE; valid Tag/Export & isolation pass."""
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import _edit_cell_and_enter, _sorted_words
    from tests.e2e.test_e2e_08_export_and_toolbar_outcomes import _seed_beim_session_for_f9

    # 1. Real stale click after name reuse (bei -> neben, der -> bei) returns 409 ROW_STALE & reverts checkbox
    zid_stale = "20261228164306"
    _seed_beim_session_for_f9(e2e_world, zid_stale)
    e2e_page.goto(e2e_world.dict_url(zid_stale, theme="compact"), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")
    bei_cb = e2e_page.locator('[data-testid="kw-dict-row"]').filter(
        has=e2e_page.locator(".col-lemma", has_text="bei")
    ).first.get_by_test_id("kw-dict-tag-checkbox")

    page_desk = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_desk, zid_stale, wait_sse=True)
        page_desk.get_by_test_id("kw-tab-chip-2").click()
        for idx, val in ((0, "neben"), (1, "bei")):
            _edit_cell_and_enter(page_desk, "kw-cell-lemma", val, row_index=idx)
            assert page_desk.evaluate("window.onSaveClick(false)") is True

        with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url) as stale_reply:
            bei_cb.click()
        assert stale_reply.value.status == 409
        sent = stale_reply.value.request.post_data_json or {}
        assert isinstance(sent.get("fingerprint"), str) and sent["fingerprint"]
        expect(bei_cb).not_to_be_checked()
        expect(e2e_page.get_by_test_id("kw-dict-status")).to_contain_text("409 ROW_STALE")
        assert [w["selected"] for w in _sorted_words(e2e_world, zid_stale)] == [0, 0, 0, 0]
    finally:
        page_desk.close()

    # 2. Valid Tag + Valid Export control + per-root isolation across sibling standalone articles
    zid_ok = e2e_world.seed_two_sentence_session("20261228164307")
    zid_iso = e2e_world.seed_two_sentence_session("20261228164308")
    e2e_page.goto(e2e_world.dict_url(zid_ok, theme="compact"), wait_until="domcontentloaded")
    expect(e2e_page.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")
    page_iso = e2e_page.context.new_page()
    try:
        page_iso.goto(e2e_world.dict_url(zid_iso, theme="compact"), wait_until="domcontentloaded")
        expect(page_iso.get_by_test_id("kw-dict-article")).to_have_attribute("data-kw-article-bound", "1")

        cb_ok = e2e_page.get_by_test_id("kw-dict-tag-checkbox").first
        with e2e_page.expect_response(lambda r: "/api/v1/tag" in r.url and r.status == 200):
            cb_ok.click()
        expect(cb_ok).to_be_checked()
        assert cb_ok.evaluate("el => Boolean(el._kwAckChecked)") is True
        expect(e2e_page.get_by_test_id("kw-dict-status")).to_contain_text("Saved")

        with e2e_page.expect_response(lambda r: "/api/v1/export" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-dict-export-btn").click()
        expect(e2e_page.get_by_test_id("kw-dict-status")).to_contain_text("Exported 1 card")
        assert len(list(e2e_world.favorites_dir.rglob(f"{zid_ok}*.tsv"))) == 1

        # Sibling standalone article stays isolated
        expect(page_iso.get_by_test_id("kw-dict-tag-checkbox").first).not_to_be_checked()
        assert not any(w["selected"] for w in e2e_world.get_words(zid_iso))
        assert list(e2e_world.favorites_dir.rglob(f"{zid_iso}*.tsv")) == []
    finally:
        page_iso.close()
