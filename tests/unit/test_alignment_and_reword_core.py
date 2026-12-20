"""Canonical pure unit suite for alignment, reword, enrichment, completion, and wordfill (UC-02, UC-05)."""
from __future__ import annotations

import configparser
import logging
import math
from pathlib import Path

import pytest

import kardenwort_alignment as alignment
import kardenwort_desk as desk
import kardenwort_enrichment as enrichment
import kardenwort_extraction as extraction
import kardenwort_progressive_completion as progressive
import kardenwort_provider_diagnostics as provider_diag
import kardenwort_reword as reword
import kardenwort_unresolved_work as unresolved
import text_tokenizer as tok


# ---------------------------------------------------------------------------
# 1. Pure sentence alignment (kardenwort_alignment, UC-02)
# ---------------------------------------------------------------------------


def test_alignment_normalize_and_display_sentence_text():
    """UC-02: Alignment normalizes 0-based entries, ignores metadata, and hides pending/failed cells."""
    main, padded = alignment.normalize_sentence_result(
        {
            0: "First sentence.",
            1: "Second sentence.",
            "FULL_TEXT": "First sentence. Second sentence.",
            "PADDED": {0: "ctx First ctx", 1: "ctx Second ctx"},
        }
    )
    assert main == {1: "First sentence.", 2: "Second sentence."}
    assert padded == {1: "ctx First ctx", 2: "ctx Second ctx"}

    assert alignment.normalize_sentence_result("Single unit.", single_unit=True) == ({1: "Single unit."}, {})
    with pytest.raises(ValueError):
        alignment.normalize_sentence_result("Scalar without single_unit", single_unit=False)
    with pytest.raises(ValueError):
        alignment.normalize_sentence_result({0: "One", "PADDED": {1: "Orphan"}})

    assert alignment.display_sentence_text(
        {
            1: " second ",
            0: "first",
            "FULL_TEXT": "ignored",
            "PADDED": {0: "ignored"},
        }
    ) == "first second"
    assert alignment.display_sentence_text(
        {0: None, 1: "", 2: "[FAILED]", 3: "HTTP 429 Too Many Requests", 4: "ready"}
    ) == "ready"


@pytest.mark.parametrize(
    "bad_entries",
    [
        "not-a-dict",
        {True: "bool-key"},
        {0: {"text": "nested"}},
        {0: "first", "0": "duplicate"},
        {"unknown": "text"},
    ],
)
def test_alignment_display_rejects_malformed_entries(bad_entries):
    """UC-02: Alignment display fails fast on malformed, boolean, or duplicate sentence identities."""
    with pytest.raises(ValueError):
        alignment.display_sentence_text(bad_entries)


def test_alignment_retry_authoritative_validation_and_row_patching():
    """UC-02: Retry alignment, authoritative validation, persistence_map, and TSV row patching enforce exact IDs."""
    records = [
        {"sentence_index": 1, "sentence_source": "Eins.", "sentence_destination": "One."},
        {"sentence_index": 2, "sentence_source": "Zwei.", "sentence_destination": "HTTP 429 Too Many Requests"},
        {"sentence_index": 3, "sentence_source": "Drei.", "sentence_destination": ""},
    ]
    alignment.validate_authoritative_records(records)
    pending = alignment.unresolved_sentences(records)
    assert [item["sentence_index"] for item in pending] == [2, 3]

    mapped, context = alignment.align_retry_sentences(
        {0: "Two.", 1: "Three.", "PADDED": {0: "ctx Two"}},
        pending,
    )
    assert mapped == {2: "Two.", 3: "Three."}
    assert context == {2: "ctx Two"}

    alignment.validate_complete_alignment({1: "One.", 2: "Two.", 3: "Three."}, records)
    with pytest.raises(ValueError):
        alignment.validate_complete_alignment({1: "One."}, records)
    with pytest.raises(ValueError):
        alignment.validate_authoritative_records([{"sentence_index": 0, "sentence_source": "Bad."}])

    assert alignment.persistence_map({"1": "One.", 2: None, "FULL_TEXT": "skip"}) == {1: "One."}
    with pytest.raises(ValueError):
        alignment.persistence_map({0: "zero-invalid"})

    headers = ["SentenceSourceIndex", "SentenceDestination", "SentenceDestination2"]
    rows = [["1", "Old1", ""], ["2", "Old2", ""]]
    patched = alignment.patch_translation_rows(
        rows, headers, {}, {1: "New1", 2: "New2"}, {1: "Pad1"}
    )
    assert patched == [["1", "New1", "Pad1"], ["2", "New2", ""]]
    with pytest.raises(ValueError, match="SentenceSourceIndex"):
        alignment.patch_translation_rows([["Old1"]], ["SentenceDestination"], {}, {1: "A", 2: "B"}, {})


def test_alignment_patch_translation_rows_real_92col_dual_and_single_destination():
    """UC-02/F7: Real 92-col anki-mapping.ini keeps main and padded columns distinct and avoids single-col clobber."""
    mapping_path = Path(__file__).resolve().parents[2] / "anki-mapping.ini"
    mapping = desk.load_anki_mapping(mapping_path)
    headers = list(mapping["fields"].keys())
    assert len(headers) == 92
    assert "SentenceDestination" in headers
    assert "SentenceDestination2" in headers

    roles = desk.get_role_fields(mapping, headers)
    assert roles["sentence_destination"] == "SentenceDestination2"

    idx_col = headers.index("SentenceSourceIndex")
    dst_col = headers.index("SentenceDestination")
    dst2_col = headers.index("SentenceDestination2")
    assert alignment.resolve_destination_columns(headers, roles) == (dst_col, dst2_col)
    assert alignment.resolve_destination_columns(
        ["SentenceSourceIndex", "SentenceDestination2"],
        {"sentence_destination": "SentenceDestination2"},
    ) == (1, None)
    assert alignment.resolve_destination_columns(
        ["SentenceSourceIndex", "SentenceDestination", "CustomDest2"],
        {"sentence_destination": "SentenceDestination", "sentence_destination2": "CustomDest2"},
    ) == (1, 2)
    assert alignment.resolve_destination_columns(
        ["SentenceSourceIndex", "CustomDest"],
        {"sentence_destination": "CustomDest"},
    ) == (1, None)

    rows = []
    for sent_idx, stale_main, stale_pad in (
        ("1", "StaleMain1", "StalePad1"),
        ("2", "StaleMain2", "StalePad2"),
    ):
        row = [""] * len(headers)
        row[idx_col] = sent_idx
        row[dst_col] = stale_main
        row[dst2_col] = stale_pad
        rows.append(row)

    patched = alignment.patch_translation_rows(
        rows,
        headers,
        roles,
        {1: "MainOne", 2: "MainTwo"},
        {1: "PadOne", 2: "PadTwo"},
    )
    assert [r[dst_col] for r in patched] == ["MainOne", "MainTwo"]
    assert [r[dst2_col] for r in patched] == ["PadOne", "PadTwo"]

    partial = alignment.patch_translation_rows(
        rows,
        headers,
        roles,
        {1: "MainOne", 2: "MainTwo"},
        {1: "PadOne"},
    )
    assert [r[dst_col] for r in partial] == ["MainOne", "MainTwo"]
    assert [r[dst2_col] for r in partial] == ["PadOne", "StalePad2"]

    single_sd2 = alignment.patch_translation_rows(
        [["1", "Old1"], ["2", "Old2"]],
        ["SentenceSourceIndex", "SentenceDestination2"],
        {"sentence_destination": "SentenceDestination2"},
        {1: "Main1", 2: "Main2"},
        {1: "Pad1", 2: "Pad2"},
    )
    assert single_sd2 == [["1", "Main1"], ["2", "Main2"]]

    single_custom = alignment.patch_translation_rows(
        [["1", "Old1"]],
        ["SentenceSourceIndex", "CustomDest"],
        {"sentence_destination": "CustomDest"},
        {1: "Main1"},
        {1: "Pad1"},
    )
    assert single_custom == [["1", "Main1"]]


# ---------------------------------------------------------------------------
# 2. Pure Re-word identity, selection, and export contracts (kardenwort_reword, UC-05)
# ---------------------------------------------------------------------------


def test_reword_coordinates_descriptors_and_3tuple_disambiguation():
    """UC-05: Occurrence coordinates reject composites/booleans and disambiguate shared contractions via 3-tuples."""
    assert reword.index_value("0") == 0
    for bad in (True, False, -1, "1+5", "abc"):
        with pytest.raises(reword.InvalidRewordTarget):
            reword.index_value(bad)

    with pytest.raises(reword.InvalidRewordTarget):
        reword.descriptors([{"sentence_idx": 1, "token_order": 0}, {"visual_idx": 1}])

    reword.validate_session_targets(
        "20261214000001", [{"session_zid": "20261214000001", "sentence_idx": 1, "token_order": 0}]
    )
    with pytest.raises(reword.InvalidRewordTarget):
        reword.validate_session_targets(
            "20261214000001", [{"session_zid": "20261214999999", "sentence_idx": 1, "token_order": 0}]
        )

    occ_desc = reword.occurrence_target_descriptors("20261214000001", [(1, 0), (1, 0, "der")], [0, 1])
    assert occ_desc == [
        {"sentence_idx": 1, "token_order": 0, "session_zid": "20261214000001"},
        {"sentence_idx": 1, "token_order": 0, "target_lemma": "der", "session_zid": "20261214000001"},
    ]
    with pytest.raises(reword.InvalidRewordTarget):
        reword.occurrence_target_descriptors("20261214000001", [(1, 0), (1, 0)], [0, 1])

    headers = ["SentenceSourceIndex", "TokenOrder", "Quotation", "WordSource"]
    contraction_rows = [
        ["1", "0", "beim", "bei"],
        ["1", "0", "beim", "der"],
        ["1", "1", "Haus", "Haus"],
    ]
    keys = reword.row_keys(contraction_rows, headers)
    assert keys == [(1, 0, "bei"), (1, 0, "der"), (1, 1)]

    # Ambiguous 2-tuple targeting a shared contraction pair must fail fast
    with pytest.raises(reword.InvalidRewordTarget, match="Ambiguous shared occurrence"):
        reword.resolve_selection(
            contraction_rows, headers, targets=[{"sentence_idx": 1, "token_order": 0}]
        )
    sel = reword.resolve_selection(
        contraction_rows, headers, targets=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "der"}]
    )
    assert sel.rows == (1,) and sel.keys == ((1, 0, "der"),)

    # Conflicting quotations at the same (sentence, token_order) must fail fast
    bad_rows = [["1", "0", "beim", "bei"], ["1", "0", "Haus", "Haus"]]
    with pytest.raises(reword.InvalidRewordTarget):
        reword.row_keys(bad_rows, headers)


def test_reword_visual_manifest_provider_merge_projection_and_export_selection():
    """UC-05: Visual targeting, provider batch checks, read-only occurrence rollups, and explicit empty export."""
    source_text = "Der Hund schläft."
    headers = ["SentenceSourceIndex", "TokenOrder", "Quotation", "WordSource", "SentenceSource", "WordDestination"]
    rows = [
        ["1", "0", "Der", "der", source_text, "the"],
        ["1", "1", "Hund", "Hund", source_text, "dog"],
    ]
    manifest = reword.visual_manifest(
        rows, headers, source_text, lambda s: tok.build_word_list_internal(s, keep_spaces=True)
    )
    hund_visual = next(v for v, idxs in manifest.items() if idxs == [1])
    sel = reword.resolve_selection(
        rows,
        headers,
        targets=[{"visual_idx": hund_visual, "sentence_idx": 1}],
        visual_manifest=manifest,
    )
    assert sel.rows == (1,) and sel.keys == ((1, 1),)

    with pytest.raises(reword.InvalidRewordTarget):
        reword.resolve_selection(
            rows,
            headers,
            targets=[{"visual_idx": hund_visual, "sentence_idx": 2}],
            visual_manifest=manifest,
        )

    assert reword.fast_provider_results(["Hund"], {"Hund": "собака"}) == {"Hund": "собака"}
    with pytest.raises(reword.InvalidRewordTarget):
        reword.fast_provider_results(["Hund"], {"Hund": "HTTP 429 Too Many Requests"})

    http_fields = reword.http_provider_fields([{"row_id": 1, "WordDestination": "пёс", "status": "ok"}], [1])
    assert http_fields == {1: {"WordDestination"}}
    with pytest.raises(reword.InvalidRewordTarget):
        reword.http_provider_fields([{"row_id": 0, "WordDestination": "wrong"}], [1])

    cols, merged = reword.merge_changes(rows, headers, {(1, 1): {"WordDestination": "пёс"}})
    assert merged[1][cols.index("WordDestination")] == "пёс"
    assert merged[0][cols.index("WordDestination")] == "the"

    projected = reword.project_occurrences(
        {"1": {"trans": "в", "pos": "prep.", "morph": "m1"}, "4": {"trans": "во время", "pos": "prep.", "morph": "m2"}}
    )
    assert projected == {"trans": "в, во время", "pos": "prep.", "morph": "m1; m2"}

    # Export selection: explicit empty list resolves to () rather than None; None means implicit mode
    assert reword.resolve_export_selection(rows, headers, selected_rows=[]) == ()
    assert reword.resolve_export_selection(rows, headers, token_orders=[]) == ()
    assert reword.resolve_export_selection(rows, headers) is None
    assert reword.resolve_export_selection(rows, headers, targets=[{"sentence_idx": 1, "token_order": 1}]) == (1,)
    with pytest.raises(reword.InvalidRewordTarget):
        reword.resolve_export_selection(rows, headers, selected_rows=[1], allow_unmapped_indices=False)


# ---------------------------------------------------------------------------
# 3. Pure Enrichment contracts (kardenwort_enrichment, UC-05)
# ---------------------------------------------------------------------------


def test_enrichment_role_identity_fields_case_insensitive_and_none_safe():
    """UC-05: Enrichment identity guard is case-insensitive, None-safe, and rejects mutated identity fields."""
    roles = {"sentence_index": "Custom_Sent_Idx", "word_translation": "WordDestination", "gender": "WordSourceGender"}
    assert "customsentidx" in enrichment._role_identity_fields(roles)

    original = {"Custom_Sent_Idx": None, "TokenOrder": 0, "WordDestination": ""}
    item = {"customsentidx": None, "tokenorder": "0", "WordDestination": "дом", "WordSourceGender": "Masculine"}
    checked = enrichment.checked_fields(item, original, set(item), roles=roles)
    assert checked["WordDestination"] == "дом"
    assert checked["WordSourceGender"] == "m"

    # Non-noun gender strings normalize to empty string
    assert enrichment.checked_value("WordSourceGender", "none", roles=roles) == ""
    assert enrichment.checked_value("WordSourceGender", "-", roles=roles) == ""
    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.checked_value("WordDestination", "HTTP 429 Too Many Requests", roles=roles)
    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.checked_value("WordDestination", 123, roles=roles)

    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.checked_fields(
            {"customsentidx": "2", "WordDestination": "дом"},
            {"Custom_Sent_Idx": "1"},
            {"customsentidx", "WordDestination"},
            roles=roles,
        )
    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.checked_fields(
            {"TOKENORDER": "9", "WordDestination": "дом"},
            {"TokenOrder": "0"},
            {"TOKENORDER", "WordDestination"},
            roles=roles,
        )


def test_enrichment_batch_clamping_chunk_splitting_and_eligibility(caplog):
    """UC-05: Batch size clamps to 1..25, truncated tails split/retry cleanly, and Stage-3 checks IPA/morph."""
    high_cfg = configparser.ConfigParser()
    high_cfg.read_dict({"settings": {"intellifiller_batch_size": "120"}})
    with caplog.at_level(logging.WARNING, logger="kardenwort_enrichment"):
        caplog.clear()
        assert enrichment.resolve_intellifiller_batch_size(high_cfg) == 25
    assert any(rec.levelno == logging.WARNING for rec in caplog.records)

    zero_cfg = configparser.ConfigParser()
    zero_cfg.read_dict({"settings": {"intellifiller_batch_size": "0"}})
    assert enrichment.resolve_intellifiller_batch_size(zero_cfg) == 1

    bad_cfg = configparser.ConfigParser()
    bad_cfg.read_dict({"settings": {"intellifiller_batch_size": "not-an-int"}})
    with pytest.raises(ValueError):
        enrichment.resolve_intellifiller_batch_size(bad_cfg)

    # Chunk splitting + recursive trailing truncation retry
    batch_rows = [{"row_id": idx, "WordSource": f"w{idx}"} for idx in range(4)]
    call_sizes: list[int] = []

    def send_chunk(chunk):
        call_sizes.append(len(chunk))
        # Simulate truncation when chunk has >= 4 rows (returns first 2)
        returned = chunk[:2] if len(chunk) >= 4 else chunk
        return [{"row_id": r["row_id"], "WordDestination": f"t_{r['WordSource']}"} for r in returned]

    patches = enrichment.execute_chunked_batch(batch_rows, batch_size=4, send_chunk=send_chunk)
    assert set(patches) == {0, 1, 2, 3}
    assert call_sizes == [4, 1, 1]

    # Out-of-order / single-row truncation must fail fast
    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.execute_chunked_batch([{"row_id": 0, "WordSource": "w0"}], 1, lambda _c: [])

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "WordSource",
        "WordDestination",
        "WordSourceIPA",
        "WordSourceMorphologyAI",
    ]
    rows = [
        ["0", "1", "Haus", "дом", "", ""],
        ["1", "1", "Baum", "дерево", "/baʊm/", "n."],
    ]
    roles = {
        "lemma": "WordSource",
        "word_translation": "WordDestination",
        "ipa": "WordSourceIPA",
        "morphology": "WordSourceMorphologyAI",
        "sentence_index": "SentenceSourceIndex",
    }
    selection = reword.RewordSelection(((1, 0), (1, 1)), (0, 1), (1, 3), (((1, 0), 1), ((1, 1), 3)))
    filtered = enrichment.eligible_selection(rows, headers, selection, roles, prompt="de_default", reprocess=False)
    assert filtered.rows == (0,) and filtered.visuals == (1,)
    assert (
        enrichment.eligible_selection(rows, headers, selection, roles, prompt="de_default", reprocess=True)
        == selection
    )
    assert enrichment.target_columns(roles, prompt="ipa_extraction", headers=headers) == ("WordSourceIPA",)

    # Progressive request equivalence ignores identity columns and maps subscriber patches cleanly
    cfg_a = configparser.ConfigParser()
    cfg_a.read_dict({"services": {"intellifiller_server_url": "http://127.0.0.1:9999"}})
    batch_a = enrichment.canonical_batch(rows, headers, filtered)
    rows_reindexed = [["9", "2", "Haus", "дом", "", ""]]
    batch_b = enrichment.canonical_batch(rows_reindexed, headers, reword.RewordSelection(((2, 9),), (0,), (), ()))
    assert enrichment.progressive_request_key(batch_a, "de_default", "de", "ru", cfg_a, roles=roles) == (
        enrichment.progressive_request_key(batch_b, "de_default", "de", "ru", cfg_a, roles=roles)
    )
    sub_changes = enrichment.subscriber_changes(
        filtered,
        roles,
        {0: {"WordDestination": "[дом]", "WordSourceIPA": "/haʊs/"}},
        sanitize=desk.sanitize_bracketed_field,
    )
    assert sub_changes[(1, 0)]["WordDestination"] == "дом"
    assert sub_changes[(1, 0)]["word_provenance"] == "live:intellifiller"


# ---------------------------------------------------------------------------
# 4. Progressive completion & unresolved work (UC-02)
# ---------------------------------------------------------------------------


def test_progressive_completion_wordfill_patch_and_per_chunk_failover_provenance():
    """UC-02: Wordfill patches preserve provenance on supplementary fills; chunk planners keep failover tags."""
    headers = ["TokenOrder", "WordSource", "WordDestination", "WordSourceIPA", "WordSourceMorphologyAI"]
    roles = {"word_translation": "WordDestination", "ipa": "WordSourceIPA", "morphology": "WordSourceMorphologyAI"}
    match = {"WordDestination": "corpus-house", "WordSourceIPA": "/haʊs/", "WordSourceMorphologyAI": "Subst. n."}

    # Supplementary-only patch must NOT overwrite existing translation or provenance
    row_existing = ["0", "Haus", "дом", "", ""]
    supp_patch = progressive.wordfill_patch(
        row_existing, headers, roles, match, provenance="corpus:wordfill", existing_provenance="live:google"
    )
    assert dict((f, v) for f, _, v in supp_patch) == {"ipa": "/haʊs/", "morphology": "Subst. n."}

    # Empty destination receives translation + corpus:wordfill provenance
    row_empty = ["0", "Haus", "", "", ""]
    full_patch = progressive.wordfill_patch(
        row_empty, headers, roles, match, provenance="corpus:wordfill", existing_provenance="live:google"
    )
    assert dict((f, v) for f, _, v in full_patch)["word_destination"] == "corpus-house"
    assert dict((f, v) for f, _, v in full_patch)["word_provenance"] == "corpus:wordfill"

    # Per-item ProvenanceString preserved across multi-sentence rows with repeated token_order=0
    data_rows = [["0", "Haus", ""], ["0", "Baum", ""]]
    occ_keys = [(1, 0), (2, 0)]
    chunk_trans = {
        "Haus": desk.ProvenanceString("дом", provenance="live:deepl"),
        "Baum": desk.ProvenanceString("дерево", provenance="live:google"),
    }
    assert progressive.extract_untranslated_lemmas(data_rows, col_lemma=1, col_word_dest=2) == ["Haus", "Baum"]
    patches, sqlite_updates = progressive.plan_chunk_word_updates(
        data_rows, col_lemma=1, col_word_dest=2, occurrence_keys=occ_keys,
        chunk_trans=chunk_trans, chunk_prov="live:google", is_sqlite=True,
    )
    assert [u["updates"]["word_provenance"] for u in sqlite_updates] == ["live:deepl", "live:google"]

    candidate = progressive.build_candidate_rows(data_rows, patches, col_word_dest=2)
    assert candidate[0][2] == "дом" and data_rows[0][2] == ""

    row_provs: dict = {}
    occ_provs: dict = {}
    progressive.apply_committed_chunk_patches(
        data_rows, patches, col_word_dest=2, col_token_order=0,
        chunk_prov="live:google", sess_row_provs=row_provs, occurrence_provs=occ_provs,
    )
    assert occ_provs == {("1", "0"): "live:deepl", ("2", "0"): "live:google"}
    assert row_provs[0] == "live:deepl" and row_provs[1] == "live:google"

    sentences = [
        {
            "sentence_index": 1,
            "sentence_source": "Haus.",
            "sentence_destination": "House.",
            "text_provenance": "live:google",
        },
        {
            "sentence_index": 2,
            "sentence_source": "Baum.",
            "sentence_destination": "Tree.",
            "text_provenance": None,
        },
    ]
    assert progressive.sentences_complete(sentences) is True
    assert progressive.committed_translation_map(sentences) == {0: "House.", 1: "Tree."}
    assert progressive.completion_translated_text({}, sentences=sentences) == "House.\nTree."

    err1 = progressive.sentence_stage_error(RuntimeError("boom"), failed_sentences=[1])
    err2 = progressive.lemma_stage_error(RuntimeError("rate"), failed_lemmas=["Haus"])
    combined = progressive.combine_worker_errors(err1, err2)
    assert combined["details"]["subsequent_error"]["code"] == "ERR_TRANSLATION_FAILED"
    assert progressive.startup_persistence_error(RuntimeError("db"))["code"] == "ERR_PROGRESSIVE_STARTUP_FAILED"
    assert progressive.finished_event({}, "fp", {}, None)["status"] == "success"
    text_evt = progressive.translated_text_event({}, "fp", "html", sentences, None, provider="google")
    assert text_evt["stage"] == "translated_text"
    assert progressive.translated_stage_event({}, "fp", {}, err2, provider="google")["status"] == "failed"


def test_unresolved_work_projection_priorities_and_legacy_zero_guard():
    """UC-02: Unresolved work inspects raw stored values before display sanitization (failed > missing > unknown)."""
    assert unresolved.value_state("HTTP 429 Too Many Requests") == "failed"
    assert unresolved.value_state(None) == "missing"
    assert unresolved.value_state("дом") == "complete"
    assert unresolved.value_state("") == "unknown"

    mixed_text = unresolved.text_work(
        [
            {"sentence_index": 1, "sentence_destination": ""},
            {"sentence_index": 2, "sentence_destination": None},
            {"sentence_index": 3, "sentence_destination": "[FAILED]"},
        ]
    )
    assert mixed_text["state"] == "failed"
    assert mixed_text["sentence_indices"] == [1, 2, 3]
    assert mixed_text["buckets"] == {"failed": [3], "missing": [2], "unknown": [1]}

    headers = ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordDestination", "SentenceDestination"]
    rows = [
        ["0", "1", "Haus", "HTTP 429 Too Many Requests", "House."],
        ["1", "1", "Baum", "дерево", "House."],
    ]
    assert unresolved.tsv_sentence_records(headers, rows, {}) == [
        {"sentence_index": 1, "sentence_destination": "House."}
    ]
    assert unresolved.tsv_sentence_projection(["WordSource"], [["Haus"]], {}) == {}

    running_proj = unresolved.project_work(
        {
            "headers": headers,
            "data_rows": rows,
            "sentences": [{"sentence_index": 1, "sentence_destination": ""}],
            "session": {"worker_status": "running"},
        },
        {},
    )
    assert running_proj["text"]["state"] == "pending"
    assert running_proj["lemmas"][0]["state"] == "pending"

    legacy_zero_bundle = {
        "session": {"worker_status": "finished"},
        "sentences": [{"sentence_index": 0, "sentence_destination": ""}],
        "words": [],
    }
    assert unresolved.project_sqlite_work(legacy_zero_bundle) == unresolved.unavailable_work()


# ---------------------------------------------------------------------------
# 5. Inflected-aware single-occurrence wordfill guard, extraction, and diagnostics
# ---------------------------------------------------------------------------


def test_inflected_aware_single_occurrence_wordfill_guard():
    """UC-05: Blended corpus matches reject single-occurrence inflected words but allow multi-occurrence."""
    headers = ["Quotation", "WordSource", "WordSourceInflectedForm", "WordDestination", "SentenceSource"]
    roles = {
        "quotation": "Quotation",
        "lemma": "WordSource",
        "inflected": "WordSourceInflectedForm",
        "word_translation": "WordDestination",
        "sentence": "SentenceSource",
    }
    blended = {"WordDestination": "went, walked"}
    singular = {"WordDestination": "went"}

    row_single = ["ging", "gehen", "ging", "", "Er ging nach Hause."]
    row_multi_inf = ["ging", "gehen", "ging", "", "Er ging hin und ging zurück."]
    row_comma_inf = ["ging", "gehen", "ging, gehst", "", "Er ging und du gehst."]
    row_quot_multi = ["ging", "gehen", "", "", "Er ging hin und ging zurück."]

    assert desk.is_blended_wordfill_match_for_single_occurrence(
        row_single, headers, roles, "gehen", blended
    ) is True
    assert desk.is_blended_wordfill_match_for_single_occurrence(
        row_single, headers, roles, "gehen", singular
    ) is False
    assert desk.is_blended_wordfill_match_for_single_occurrence(
        row_multi_inf, headers, roles, "gehen", blended
    ) is False
    assert desk.is_blended_wordfill_match_for_single_occurrence(
        row_comma_inf, headers, roles, "gehen", blended
    ) is False
    assert desk.is_blended_wordfill_match_for_single_occurrence(
        row_quot_multi, headers, roles, "gehen", blended
    ) is False


@pytest.mark.parametrize(
    "bad_value",
    [True, False, float("nan"), float("inf"), float("-inf"), None, ["a"], {"k": "v"}],
)
def test_extraction_row_rejects_non_scalar_bool_and_non_finite(bad_value):
    """UC-02: JSONL extractor boundary rejects bools, NaN/Inf, None, and containers."""
    with pytest.raises(ValueError):
        extraction.extraction_row({"TokenOrder": "0", "WordSource": bad_value}, ["TokenOrder", "WordSource"])


def test_extraction_rows_and_provider_diagnostics_redaction():
    """UC-05: Valid JSONL rows parse cleanly; provider diagnostics redact secrets, endpoints, and source text."""
    stdout = '{"TokenOrder": 0, "WordSource": "Haus", "Score": 1.25}\n'
    parsed = extraction.extraction_rows(stdout, ["TokenOrder", "WordSource", "Score"])
    assert parsed == [["0", "Haus", "1.25"]]
    assert math.isfinite(1.25)

    secret = "sk-live-secret-token-999"
    source = "Private German sentence"
    raw_msg = (
        f"Authorization: Bearer {secret} at https://api.example.com/v1/chat "
        f"api_key={secret} mentioning {source} prompt: leaked body"
    )
    cleaned = provider_diag.safe_message(raw_msg, "fallback", secrets=(secret,), sources=(source,))
    assert secret not in cleaned
    assert source not in cleaned
    assert "https://api.example.com" not in cleaned
    assert "leaked body" not in cleaned
    assert "[endpoint]" in cleaned

    assert provider_diag.safe_message("<script>alert(1)</script>", "safe fallback") == "safe fallback"
    assert provider_diag.safe_trace("trace-01.ok:2", secrets=(secret,)) == "trace-01.ok:2"
    assert provider_diag.safe_trace(secret, fallback="safe-id", secrets=(secret,)) == "safe-id"

    envelope = provider_diag.failure(
        "timeout",
        {"message": f"api_key={secret} timed out", "trace_id": "tr-1", "retryable": True},
        secrets=(secret,),
    )
    assert envelope["error_code"] == "TIMEOUT"
    assert envelope["retryable"] is True
    assert secret not in envelope["message"]
