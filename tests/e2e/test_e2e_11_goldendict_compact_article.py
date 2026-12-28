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
