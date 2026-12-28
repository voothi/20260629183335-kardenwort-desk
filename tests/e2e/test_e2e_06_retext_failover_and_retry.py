"""E2E-06 (UC-06): Sentence Re-text, cyclic 429 provider failover, and stored-failure Retry recovery."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import E2EWorld


@pytest.mark.smoke
def test_e2e_06_smoke_sentence_retext_with_429_provider_failover(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """UC-06 golden path: Re-text fails over from HTTP 429 primary to fallback without touching words."""
    e2e_world.config.set("pipeline", "text_provider_chain", "google, deepl, argos")
    e2e_world.config.set("pipeline", "text_reprocess_provider", "google")
    e2e_world.config.set("pipeline", "failover_strategy", "chain")
    e2e_world.twins.translation.set_provider_mode("google", "429")

    zid = e2e_world.seed_two_sentence_session("20261215060601")
    e2e_world.open_desk(e2e_page, zid)

    with e2e_page.expect_response(lambda r: "/session/retext" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-retext").click()

    expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text(
        "deepl: Das Haus ist gross."
    )
    # Curated word translations remain untouched.
    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert [w["word_destination"] for w in words] == ["дом", "дерево"]

    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text(
        "deepl: Das Haus ist gross."
    )


def test_e2e_06_stored_rate_limit_failure_retry_recovers_single_row(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Explicit Retry replaces only the stored 429 failure row while preserving healthy siblings."""
    text = "Das Haus ist gross.\nDer Baum ist alt."
    rows = [
        [
            "0", "Haus", "Haus", "Haus", "[Error: 429 Too Many Requests]",
            "", "", "n.", "n", "1", "Das Haus ist gross.", "Дом большой.", "0",
        ],
        [
            "0", "Baum", "Baum", "Baum", "дерево",
            "", "", "n.", "m", "2", "Der Baum ist alt.", "Дерево старое.", "0",
        ],
    ]
    zid = e2e_world.seed_session("20261215060602", text, rows, text_mode="multi")
    e2e_world.open_desk(e2e_page, zid)

    with e2e_page.expect_response(lambda r: "/session/retry" in r.url and r.status == 200):
        e2e_page.evaluate("() => window.retryRow(0, null)")

    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("google: Haus")
    words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
    assert words[0]["word_destination"] == "google: Haus"
    assert words[1]["word_destination"] == "дерево"

    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-translation").first).to_have_text("google: Haus")


def test_e2e_06_task_5_5_real_92col_retext_and_retry_dual_destinations_and_late_edit(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """Task 5.5: Browser Re-text & Retry with real 92-col mapping verify warm, reopened SQLite, and late edits."""
    from pathlib import Path
    import kardenwort_desk as desk

    root_dir = Path(__file__).resolve().parents[2]
    real_mapping_path = root_dir / "anki-mapping.ini"
    real_mapping = desk.load_anki_mapping(real_mapping_path)
    headers_92 = list(real_mapping["fields"].keys())
    assert len(headers_92) == 92
    col = {name: idx for idx, name in enumerate(headers_92)}

    def _make_row(
        token_ord: str,
        lemma: str,
        w_dest: str,
        sent_idx: str,
        sent_src: str,
        sent_dst: str,
        sent_pad: str,
    ) -> list[str]:
        row = [""] * len(headers_92)
        if "TokenOrder" in col:
            row[col["TokenOrder"]] = token_ord
        row[col["Quotation"]] = lemma
        row[col["WordSource"]] = lemma
        row[col["WordDestination"]] = w_dest
        row[col["SentenceSourceIndex"]] = sent_idx
        row[col["SentenceSource"]] = sent_src
        row[col["SentenceDestination"]] = sent_dst
        row[col["SentenceDestination2"]] = sent_pad
        row[col["DeskSelected"]] = "0"
        return row

    orig_mapping = e2e_world.paths["anki_mapping_file"]
    orig_ctx_mode = e2e_world.config.get("settings", "anki_context_mode", fallback=None)
    orig_before = e2e_world.config.get("settings", "anki_translated_context_words_before", fallback=None)
    orig_after = e2e_world.config.get("settings", "anki_translated_context_words_after", fallback=None)
    orig_strat = e2e_world.config.get("pipeline", "failover_strategy", fallback="chain")
    orig_chain = e2e_world.config.get("pipeline", "text_provider_chain", fallback=None)
    orig_reproc = e2e_world.config.get("pipeline", "text_reprocess_provider", fallback=None)
    orig_retries = e2e_world.config.get("translation", "translation_max_retries", fallback=None)
    orig_fn = e2e_world.twins.translation._translate_fn

    def _restore_opt(section: str, key: str, val: str | None) -> None:
        if val is None:
            if e2e_world.config.has_option(section, key):
                e2e_world.config.remove_option(section, key)
        else:
            if not e2e_world.config.has_section(section):
                e2e_world.config.add_section(section)
            e2e_world.config.set(section, key, val)

    try:
        e2e_world.paths["anki_mapping_file"] = real_mapping_path
        e2e_world.config.set("settings", "anki_context_mode", "both")
        e2e_world.config.set("settings", "anki_translated_context_words_before", "1")
        e2e_world.config.set("settings", "anki_translated_context_words_after", "1")
        e2e_world.config.set("pipeline", "failover_strategy", "strict")
        e2e_world.config.set("pipeline", "text_provider_chain", "google")
        e2e_world.config.set("pipeline", "text_reprocess_provider", "google")
        if not e2e_world.config.has_section("translation"):
            e2e_world.config.add_section("translation")
        e2e_world.config.set("translation", "translation_max_retries", "1")

        prefix = {"val": "v1", "empty": False}

        def _translate(provider: str, text: str, _s: str, _t: str) -> str:
            if prefix["empty"]:
                return ""
            return "\n".join(f"{prefix['val']} {provider}: {line}" for line in text.splitlines())

        e2e_world.twins.translation._translate_fn = _translate
        zid = "20261220190601"
        text = "Das Haus.\nDer Baum."
        rows_92 = [
            _make_row("0", "Haus", "дом", "1", "Das Haus.", "Old1.", "OldPad1."),
            _make_row("0", "Baum", "дерево", "2", "Der Baum.", "Old2.", "OldPad2."),
        ]
        sentences = [
            {
                "session_zid": zid,
                "sentence_index": 1,
                "sentence_source": "Das Haus.",
                "sentence_destination": "Old1.",
                "sentence_destination2": "OldPad1.",
            },
            {
                "session_zid": zid,
                "sentence_index": 2,
                "sentence_source": "Der Baum.",
                "sentence_destination": "Old2.",
                "sentence_destination2": "OldPad2.",
            },
        ]
        e2e_world.seed_session(zid, text, rows_92, sentences=sentences, headers=headers_92, text_mode="multi")
        e2e_world.open_desk(e2e_page, zid)

        def _verify_sqlite_and_warm(
            expected_main: list[str],
            payload_data: dict,
            *,
            check_returned_fp: bool = True,
        ) -> None:
            padded = desk.pad_translated_sentences(expected_main, words_before=1, words_after=1, max_words=0)
            expected_map = {1: (expected_main[0], padded[0]), 2: (expected_main[1], padded[1])}
            ret_map = {
                int(r[col["SentenceSourceIndex"]]): (r[col["SentenceDestination"]], r[col["SentenceDestination2"]])
                for r in payload_data["data_rows"]
            }
            assert ret_map == expected_map
            warm = e2e_world.server.arbiter.sessions.get(zid)
            if warm is not None:
                warm_map = {
                    int(r[warm["headers"].index("SentenceSourceIndex")]): (
                        r[warm["headers"].index("SentenceDestination")],
                        r[warm["headers"].index("SentenceDestination2")],
                    )
                    for r in warm["data_rows"]
                }
                assert warm_map == expected_map
            reopened = desk.SqliteStorageAdapter(
                config=e2e_world.config,
                resolved_paths=e2e_world.paths,
                db_path=e2e_world.db_path,
                read_only=True,
            )
            restored = reopened.restore_session(zid)
            db_map = {
                s["sentence_index"]: (s["sentence_destination"], s["sentence_destination2"])
                for s in reopened.db.get_sentences_by_session(zid)
            }
            assert db_map == expected_map
            reopened_fp = desk.canonical_sqlite_fingerprint(restored)
            if check_returned_fp:
                assert payload_data["fingerprint"] == reopened_fp
                if warm is not None:
                    assert warm["fingerprint"] == reopened_fp
            elif warm is not None:
                assert warm["fingerprint"] == reopened_fp

        # 1. Normal Re-text verifies returned rows, warm cache, reopened SQLite, and cold reload.
        with e2e_page.expect_response(lambda r: "/session/retext" in r.url) as resp_info:
            e2e_page.get_by_test_id("kw-btn-retext").click()
        assert resp_info.value.status == 200
        _verify_sqlite_and_warm(["v1 google: Das Haus.", "v1 google: Der Baum."], resp_info.value.json()["data"])
        e2e_world.reload_desk(e2e_page)
        expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text("v1 google: Das Haus.")

        # 2. Unchanged Re-text preserves exact dual destinations and fingerprint.
        with e2e_page.expect_response(lambda r: "/session/retext" in r.url) as same_info:
            e2e_page.get_by_test_id("kw-btn-retext").click()
        assert same_info.value.status == 200
        _verify_sqlite_and_warm(["v1 google: Das Haus.", "v1 google: Der Baum."], same_info.value.json()["data"])

        # 3. Empty and failed (503 strict) leave SQLite untouched and show visible error.
        before_empty = e2e_world.adapter.db.get_session_bundle(zid)
        prefix["empty"] = True
        with e2e_page.expect_response(lambda r: "/session/retext" in r.url) as empty_info:
            e2e_page.get_by_test_id("kw-btn-retext").click()
        assert empty_info.value.status == 500
        expect(e2e_page.get_by_role("status", name="Re-text status", exact=True)).to_be_visible()
        assert e2e_world.adapter.db.get_session_bundle(zid) == before_empty
        prefix["empty"] = False

        # 4. Late Re-text response racing with inline user edit preserves both.
        prefix["val"] = "v2"
        held: list = []
        e2e_page.route("**/session/retext", lambda r: held.append(r))
        try:
            e2e_page.get_by_test_id("kw-btn-retext").click()
            for _ in range(100):
                if held:
                    break
                e2e_page.evaluate("() => new Promise(r => requestAnimationFrame(r))")
            assert held, "Expected held /session/retext request"
            fetched = held[0].fetch()
            cell = e2e_page.get_by_test_id("kw-cell-translation").first
            cell.dblclick()
            editor = e2e_page.get_by_test_id("kw-cell-editor")
            editor.fill("late-user-haus")
            e2e_page.keyboard.press("Enter")
            held[0].fulfill(response=fetched)
            expect(e2e_page.get_by_test_id("kw-btn-retext")).to_be_enabled()
            e2e_page.evaluate("() => window.flushPendingSaves()")
            _verify_sqlite_and_warm(
                ["v2 google: Das Haus.", "v2 google: Der Baum."],
                fetched.json()["data"],
                check_returned_fp=False,
            )
            words = sorted(e2e_world.get_words(zid), key=lambda w: w["sentence_index"])
            assert words[0]["word_destination"] == "late-user-haus"
        finally:
            e2e_page.unroute("**/session/retext")

        # 5. Full-session Retry recovers cleared sentences with distinct main != padded.
        prefix["val"] = "v3"
        with e2e_world.adapter.db.get_connection() as conn:
            conn.execute("UPDATE sentences SET sentence_destination = '' WHERE session_zid = ?;", (zid,))
        with e2e_page.expect_response(lambda r: "/session/retry" in r.url) as retry_info:
            e2e_page.evaluate("() => window.retrySession()")
        assert retry_info.value.status == 200
        _verify_sqlite_and_warm(["v3 google: Das Haus.", "v3 google: Der Baum."], retry_info.value.json()["data"])
        e2e_world.reload_desk(e2e_page)
        expect(e2e_page.get_by_test_id("kw-translation-container")).to_contain_text("v3 google: Das Haus.")

        # 6. Failed provider (503 strict) leaves SQLite untouched (run last because cooldown triggers).
        before_fail = e2e_world.adapter.db.get_session_bundle(zid)
        e2e_world.twins.translation.set_provider_mode("google", "503")
        with e2e_page.expect_response(lambda r: "/session/retext" in r.url) as fail_info:
            e2e_page.get_by_test_id("kw-btn-retext").click()
        assert fail_info.value.status == 500
        assert e2e_world.adapter.db.get_session_bundle(zid) == before_fail
        e2e_world.twins.translation.set_provider_mode("google", "ok")
    finally:
        e2e_world.paths["anki_mapping_file"] = orig_mapping
        _restore_opt("settings", "anki_context_mode", orig_ctx_mode)
        _restore_opt("settings", "anki_translated_context_words_before", orig_before)
        _restore_opt("settings", "anki_translated_context_words_after", orig_after)
        e2e_world.config.set("pipeline", "failover_strategy", orig_strat)
        _restore_opt("pipeline", "text_provider_chain", orig_chain)
        _restore_opt("pipeline", "text_reprocess_provider", orig_reproc)
        _restore_opt("translation", "translation_max_retries", orig_retries)
        e2e_world.twins.translation._translate_fn = orig_fn


def _seed_beim_failed_for_f20(e2e_world: E2EWorld, zid: str) -> None:
    e2e_world.adapter.save_session(
        session_zid=zid,
        slug=f"beim-f20-{zid}",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Beim Haus.\nDer Baum.",
        sentences=[
            {
                "session_zid": zid, "sentence_index": 1,
                "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
                "sentence_destination2": "U doma.", "text_provenance": "live:google",
            },
            {
                "session_zid": zid, "sentence_index": 2,
                "sentence_source": "Der Baum.", "sentence_destination": "Derevo.",
                "sentence_destination2": "Derevo.", "text_provenance": "live:google",
            },
        ],
        words=[
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "bei",
                "pos": "ADP", "word_destination": "[Error: 429 Too Many Requests]",
                "word_provenance": None, "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "inflected_form": "Beim", "lemma": "der",
                "pos": "DET", "word_destination": "art",
                "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 1,
                "quotation": "Haus", "inflected_form": "Haus", "lemma": "Haus",
                "pos": "NOUN", "word_destination": "dom",
                "word_provenance": "live:google", "selected": 0,
            },
            {
                "session_zid": zid, "sentence_index": 2, "token_order": 0,
                "quotation": "Baum", "inflected_form": "Baum", "lemma": "Baum",
                "pos": "NOUN", "word_destination": "derevo",
                "word_provenance": "live:google", "selected": 0,
            },
        ],
    )


def test_save_admission_f20_ui_stale_row_retry_and_stale_reword_after_name_reuse(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F20 UI RED: Stale programmatic retryRow & stale Re-word after name reuse refuse before provider work."""
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import _edit_cell_and_enter, _sorted_words
    from tests.e2e.test_e2e_08_export_and_toolbar_outcomes import _seed_beim_session_for_f9

    e2e_world.config.set("pipeline", "lemma_reprocess_provider", "deepl")

    # Case 1: Programmatic retryRow(0, null) on stale failed bei after Window B renames bei -> neben, der -> bei
    zid1 = "20261228151401"
    _seed_beim_failed_for_f20(e2e_world, zid1)
    e2e_world.open_desk(e2e_page, zid1, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    words0 = _sorted_words(e2e_world, zid1)
    id_bei, id_der = words0[0]["id"], words0[1]["id"]

    page_b = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_b, zid1, wait_sse=True)
        for idx, new_name in ((0, "neben"), (1, "bei")):
            _edit_cell_and_enter(page_b, "kw-cell-lemma", new_name, row_index=idx)
            assert page_b.evaluate("window.onSaveClick(false)") is True

        e2e_world.twins.translation.requests.clear()
        with e2e_page.expect_response(lambda r: "/session/retry" in r.url) as retry_reply:
            e2e_page.evaluate("() => window.retryRow(0, null)")
        sent_body = retry_reply.value.request.post_data_json or {}
        assert retry_reply.value.status in (400, 409), (retry_reply.value.status, sent_body, retry_reply.value.text())
        assert e2e_world.twins.translation.requests == [], (
            f"F20: Provider called for stale Retry: {e2e_world.twins.translation.requests}"
        )
        tcoords = sent_body.get("target_coordinates") or []
        assert tcoords and tcoords[0].get("word_id") == id_bei, sent_body

        words_after = _sorted_words(e2e_world, zid1)
        w1 = next(w for w in words_after if w["id"] == id_bei)
        w2 = next(w for w in words_after if w["id"] == id_der)
        assert w1["lemma"] == "neben" and w1["word_destination"] == "[Error: 429 Too Many Requests]", w1
        assert w2["lemma"] == "bei" and w2["word_destination"] == "art" and w2["selected"] == 0, w2
        assert w2.get("word_provenance") == "live:google", w2

        e2e_world.reload_desk(e2e_page)
        expect(e2e_page.get_by_test_id("kw-cell-translation").nth(1)).to_have_text("art")
    finally:
        page_b.close()

    # Case 2 (stalerw control): Re-word after name reuse without ordinal shift refuses before touching former der
    zid2 = "20261228151402"
    _seed_beim_session_for_f9(e2e_world, zid2)
    e2e_world.open_desk(e2e_page, zid2, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()
    e2e_page.get_by_test_id("kw-lemma-row").first.click()
    e2e_world.flush_pending_saves(e2e_page)

    page_c = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_c, zid2, wait_sse=True)
        for idx, new_name in ((0, "neben"), (1, "bei")):
            _edit_cell_and_enter(page_c, "kw-cell-lemma", new_name, row_index=idx)
            assert page_c.evaluate("window.onSaveClick(false)") is True

        e2e_world.twins.translation.requests.clear()
        with e2e_page.expect_response(lambda r: "/session/reword" in r.url) as rw_reply:
            e2e_page.get_by_test_id("kw-btn-reword").click()
        assert rw_reply.value.status in (400, 409), (rw_reply.value.status, rw_reply.value.text())
        assert e2e_world.twins.translation.requests == []
        assert _sorted_words(e2e_world, zid2)[1]["word_destination"] == "art"
    finally:
        page_c.close()


def test_save_admission_f20_ui_valid_retry_control(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F20 UI positive control: unchanged failed 429 owner recovers cleanly without touching healthy sibling der."""
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import _sorted_words

    zid = "20261228151403"
    _seed_beim_failed_for_f20(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()

    e2e_world.twins.translation.requests.clear()
    with e2e_page.expect_response(lambda r: "/session/retry" in r.url and r.status == 200):
        e2e_page.evaluate("() => window.retryRow(0, null)")

    assert len(e2e_world.twins.translation.requests) == 1
    words = _sorted_words(e2e_world, zid)
    assert words[0]["lemma"] == "bei" and "[Error:" not in words[0]["word_destination"], words[0]
    assert words[1]["lemma"] == "der" and words[1]["word_destination"] == "art", words[1]
    assert words[1].get("word_provenance") == "live:google", words[1]

    e2e_world.reload_desk(e2e_page)
    expect(e2e_page.get_by_test_id("kw-cell-translation").nth(0)).to_have_text(words[0]["word_destination"])
    expect(e2e_page.get_by_test_id("kw-cell-translation").nth(1)).to_have_text("art")


def test_save_admission_f20_ui_newer_edit_during_retry_preserved(
    e2e_world: E2EWorld,
    e2e_page,
) -> None:
    """F20 UI: Newer manual edit entered while programmatic row Retry is in flight survives late provider reply."""
    import threading
    from tests.e2e.test_e2e_04_edit_save_and_overview_cqrs import _edit_cell_and_enter, _sorted_words

    zid = "20261228151404"
    _seed_beim_failed_for_f20(e2e_world, zid)
    e2e_world.open_desk(e2e_page, zid, wait_sse=True)
    e2e_page.get_by_test_id("kw-tab-chip-2").click()

    entered = threading.Event()
    release = threading.Event()
    orig_fn = e2e_world.twins.translation._translate_fn

    def _gated_translate(provider: str, text: str, src: str, tgt: str) -> str:
        entered.set()
        release.wait(10.0)
        return f"{provider}: {text}"

    e2e_world.twins.translation._translate_fn = _gated_translate
    page_b = e2e_page.context.new_page()
    try:
        e2e_world.open_desk(page_b, zid, wait_sse=True)
        with e2e_page.expect_response(lambda r: "/session/retry" in r.url) as retry_resp:
            e2e_page.evaluate("() => { window.retryRow(0, null); }")
            assert entered.wait(5.0), "Retry did not reach translation twin"
            # While Retry provider is in flight, Window B commits a manual correction on bei
            _edit_cell_and_enter(page_b, "kw-cell-translation", "manual-fix-during-retry", row_index=0)
            assert page_b.evaluate("window.onSaveClick(false)") is True
            release.set()
        assert retry_resp.value.status in (200, 409), (retry_resp.value.status, retry_resp.value.text())
        words = _sorted_words(e2e_world, zid)
        assert words[0]["word_destination"] == "manual-fix-during-retry", (
            f"F20: Late Retry overwrote newer manual edit: {words}"
        )
        assert words[1]["word_destination"] == "art"
    finally:
        release.set()
        e2e_world.twins.translation._translate_fn = orig_fn
        page_b.close()
