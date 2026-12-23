"""Canonical pure unit suite for alignment, reword, enrichment, completion, and wordfill (UC-02, UC-05)."""
from __future__ import annotations

import configparser
import json
import logging
import math
from pathlib import Path
import re
import subprocess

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


# ---------------------------------------------------------------------------
# 6. F6 Affirmative Committed Coverage & UpdateOperation Pure Contracts
# ---------------------------------------------------------------------------


def test_f6_unresolved_work_bounded_affirmative_coverage():
    """Task 5.1/5.2: Additive work_coverage reports resolved and pending coordinates with bounds."""
    assert unresolved.COVERAGE_VERSION == 1
    assert unresolved.unavailable_coverage() == {
        "version": 1,
        "available": False,
        "truncated": False,
        "sentences": [],
        "lemmas": [],
    }

    bundle = {
        "session": {"worker_status": "finished"},
        "sentences": [
            {
                "sentence_index": 1,
                "sentence_source": "Im Haus.",
                "sentence_destination": "A pause... then more.",
                "text_provenance": "live:google",
            },
            {
                "sentence_index": 2,
                "sentence_source": "Leer.",
                "sentence_destination": "",
                "text_provenance": "live:google",
            },
        ],
        "words": [
            {
                "sentence_index": 1,
                "token_order": 0,
                "lemma": "in",
                "word_destination": "в",
                "word_provenance": "live:google",
            },
            {
                "sentence_index": 1,
                "token_order": 0,
                "lemma": "der",
                "word_destination": "[FAILED]",
                "word_provenance": "",
            },
        ],
    }
    cov = unresolved.project_sqlite_work_coverage(bundle)
    assert cov == {
        "version": 1,
        "available": True,
        "truncated": False,
        "sentences": [
            {"sentence_index": 1, "state": "complete"},
            {"sentence_index": 2, "state": "complete"},
        ],
        "lemmas": [
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "der"},
        ],
    }
    # Legacy zero-based sentence guard and absent bundle return unavailable coverage.
    assert unresolved.project_sqlite_work_coverage(None) == unresolved.unavailable_coverage()
    assert unresolved.project_sqlite_work_coverage(
        {"session": {}, "sentences": [{"sentence_index": 0, "sentence_destination": "x"}], "words": []}
    ) == unresolved.unavailable_coverage()

    # Worker running marks all coverage entries pending.
    pending_cov = unresolved.project_sqlite_work_coverage(
        dict(bundle, session={"worker_status": "running"})
    )
    assert all(item["state"] == "pending" for item in pending_cov["sentences"])
    assert all(item["state"] == "pending" for item in pending_cov["lemmas"])

    # Bounded truncation sets truncated=True and caps sentence and lemma lists.
    many_sents = [
        {"sentence_index": i + 1, "sentence_destination": "ok", "text_provenance": "live:google"}
        for i in range(unresolved.MAX_COVERAGE_SENTENCES + 5)
    ]
    many_words = [
        {
            "sentence_index": 1,
            "token_order": i,
            "lemma": f"w{i}",
            "word_destination": "ok",
            "word_provenance": "live:google",
        }
        for i in range(unresolved.MAX_COVERAGE_LEMMAS + 5)
    ]
    trunc_cov = unresolved.project_sqlite_work_coverage(
        {"session": {"worker_status": "finished"}, "sentences": many_sents, "words": many_words}
    )
    assert trunc_cov["truncated"] is True
    assert len(trunc_cov["sentences"]) == unresolved.MAX_COVERAGE_SENTENCES
    assert len(trunc_cov["lemmas"]) == unresolved.MAX_COVERAGE_LEMMAS


def _run_update_js_probe(expression: str, payload: object) -> object:
    script = (
        "const fs=require('fs'),vm=require('vm'),ctx={window:{},console:console};"
        "vm.runInNewContext(fs.readFileSync('web/js/features/update.js','utf8'),ctx);"
        "const input=JSON.parse(process.argv[1]);"
        f"Promise.resolve(({expression})(ctx.window.UpdateOperation,input))"
        ".then(out=>process.stdout.write(JSON.stringify(out)))"
        ".catch(err=>{process.stderr.write(String(err&&err.stack||err));process.exit(2);});"
    )
    proc = subprocess.run(
        ["node", "-e", script, json.dumps(payload)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return json.loads(proc.stdout)


def test_f6_update_js_affirmative_evidence_matrix_and_cc_ceiling():
    """Task 5.1/5.2/5.3: UpdateOperation rejects incomplete, malformed, vanished, stale, and unapplied evidence."""
    base_origin = {"session": "20261220190001"}
    good_cov = {
        "version": 1,
        "available": True,
        "session_zid": base_origin["session"],
        "revision": 2,
        "truncated": False,
        "sentences": [{"sentence_index": 1, "state": "complete"}],
        "lemmas": [
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ],
    }
    good_work = {"text": {"state": "complete", "sentence_indices": []}, "lemmas": []}

    # 1. targets(null) preserves exact public shape {text, lemmas}.
    targets_res = _run_update_js_probe(
        "(op) => { const r = op.targets(null); return {keys: Object.keys(r), value: r}; }",
        {},
    )
    assert targets_res == {"keys": ["text", "lemmas"], "value": {"text": False, "lemmas": []}}

    # 2. Malformed unresolved_work shapes must throw in targets() instead of returning silent success.
    bad_works = [
        {"text": {}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": []}, "lemmas": []},
        {"text": {"state": "missing", "sentence_indices": []}, "lemmas": []},
        {"text": {"state": "complete", "sentence_indices": [1]}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": "bad"}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"bogus": [1]}}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"failed": "not-arr"}}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"failed": [0]}}, "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"failed": [1], "missing": [1]}},
         "lemmas": []},
        {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"failed": [2]}}, "lemmas": []},
    ]
    for bad in bad_works:
        threw = _run_update_js_probe(
            "(op, w) => { try { op.targets(w); return false; } catch (e) { return true; } }",
            bad,
        )
        assert threw is True, f"Expected targets() to reject malformed work: {bad}"

    # 3. evaluateRecoverySettlement requires affirmative coverage & valid work after recovery.
    req_text = {
        "text": True,
        "textIndices": [1],
        "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"}],
        "revision": 1,
    }
    settlement_cases = [
        # Valid affirmative proof succeeds.
        ({"unresolved_work": good_work, "work_coverage": good_cov}, "succeeded"),
        # Empty text object after recovery -> unknown.
        ({"unresolved_work": {"text": {}, "lemmas": []}, "work_coverage": good_cov}, "unknown"),
        # Failed text without indices -> unknown.
        (
            {"unresolved_work": {"text": {"state": "failed", "sentence_indices": []}, "lemmas": []},
             "work_coverage": good_cov},
            "unknown",
        ),
        # Unknown text with empty lemmas -> unknown.
        (
            {"unresolved_work": {"text": {"state": "unknown", "sentence_indices": []}, "lemmas": []},
             "work_coverage": good_cov},
            "unknown",
        ),
        # Absent work_coverage -> unknown (cannot certify vanished targets).
        ({"unresolved_work": good_work}, "unknown"),
        # Unavailable coverage -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, available=False)}, "unknown"),
        # Wrong coverage version -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, version=2)}, "unknown"),
        # Wrong session origin in coverage -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, session_zid="99999999999999")}, "unknown"),
        # Stale revision in coverage -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, revision=0)}, "unknown"),
        # Vanished sentence target (omitted from coverage) -> unknown.
        ({"unresolved_work": good_work, "work_coverage": dict(good_cov, sentences=[])}, "unknown"),
        # Vanished lemma target (only contraction sibling 'der' present) -> unknown.
        (
            {
                "unresolved_work": good_work,
                "work_coverage": dict(
                    good_cov,
                    lemmas=[{"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"}],
                ),
            },
            "unknown",
        ),
        # Missing target_lemma in coverage cannot satisfy named 'in'.
        (
            {
                "unresolved_work": good_work,
                "work_coverage": dict(
                    good_cov,
                    lemmas=[{"sentence_idx": 1, "token_order": 0, "state": "complete"}],
                ),
            },
            "unknown",
        ),
        # Truncated coverage missing the requested target -> unknown.
        (
            {
                "unresolved_work": good_work,
                "work_coverage": dict(good_cov, truncated=True, lemmas=[]),
            },
            "unknown",
        ),
    ]
    for payload, expected_phase in settlement_cases:
        res = _run_update_js_probe(
            """(op, inp) => op.evaluateRecoverySettlement(
                [{kind: 'text', status: 'succeeded', message: ''}, {kind: 'words', status: 'succeeded', message: ''}],
                inp.req,
                {payload: inp.payload, error: null, errorText: '', applyError: null, applyErrorText: ''},
                inp.origin
            )""",
            {"req": req_text, "payload": payload, "origin": base_origin},
        )
        assert res["phase"] == expected_phase, (payload, res)
        if expected_phase != "succeeded":
            assert res["message"] != "Session updated", (payload, res)

    # 4. Absent unresolved_work on initial read refreshes with unknown status & zero mutations.
    absent_init = _run_update_js_probe(
        """async (op, origin) => {
            const notes = [];
            let calls = {text: 0, words: 0};
            const mgr = op.create({
                origin: () => origin,
                current: () => true,
                save: async () => {},
                read: async () => ({ok: true, data: {data: {
                    session_zid: origin.session, stage: 'finished', translatedText: 'ok'
                }}}),
                apply: () => true,
                text: async () => { calls.text++; return {status: 'succeeded'}; },
                words: async () => { calls.words++; return {status: 'succeeded'}; },
                project: () => {},
                error: e => String(e && e.message || e),
                notify: (msg, kind) => notes.push({msg, kind}),
            });
            await mgr.submit();
            return {state: mgr.snapshot(), notes, calls};
        }""",
        base_origin,
    )
    assert absent_init["calls"] == {"text": 0, "words": 0}
    assert absent_init["state"]["phase"] == "refreshed"
    assert "unknown" in absent_init["state"]["message"].lower()
    assert all(n["msg"] != "Session updated" for n in absent_init["notes"])

    # 5. Ignored stream (apply returns false) and thrown projection settle as saved_view_failed after commit.
    for apply_mode in ("false", "throw"):
        apply_body = "() => false" if apply_mode == "false" else "() => { throw new Error('DOM projection boom'); }"
        proj_res = _run_update_js_probe(
            f"""async (op, inp) => {{
                let readCount = 0;
                const notes = [];
                const mgr = op.create({{
                    origin: () => inp.origin,
                    current: () => true,
                    save: async () => {{}},
                    read: async () => {{
                        readCount++;
                        if (readCount === 1) {{
                            return {{ok: true, data: {{data: {{
                                session_zid: inp.origin.session, stage: 'finished', translatedText: 'old',
                                unresolved_work: {{text: {{state: 'failed', sentence_indices: [1]}}, lemmas: []}},
                                work_coverage: Object.assign({{}}, inp.cov, {{
                                    revision: 1, sentences: [{{sentence_index: 1, state: 'failed'}}]
                                }}),
                            }}}}}};
                        }}
                        return {{ok: true, data: {{data: {{
                            session_zid: inp.origin.session, stage: 'finished', translatedText: 'new',
                            unresolved_work: {{text: {{state: 'complete', sentence_indices: []}}, lemmas: []}},
                            work_coverage: inp.cov,
                        }}}}}};
                    }},
                    apply: (data) => readCount === 1 ? true : ({apply_body})(),
                    text: async () => ({{status: 'succeeded', message: ''}}),
                    words: async () => ({{status: 'succeeded', message: ''}}),
                    project: () => {{}},
                    error: e => String(e && e.message || e),
                    notify: (msg, kind) => notes.push({{msg, kind}}),
                }});
                await mgr.submit();
                return {{state: mgr.snapshot(), notes}};
            }}""",
            {"origin": base_origin, "cov": good_cov},
        )
        assert proj_res["state"]["phase"] == "saved_view_failed", (apply_mode, proj_res)
        assert all(n["msg"] != "Session updated" for n in proj_res["notes"])

    # 6. Mixed/skipped/refused outcome phases stay distinct.
    for cmd_statuses, expected_phase in (
        ([{"kind": "text", "status": "skipped", "message": "skip"}], "skipped"),
        ([{"kind": "text", "status": "refused", "message": "refused"}], "refused"),
        (
            [
                {"kind": "text", "status": "succeeded", "message": ""},
                {"kind": "words", "status": "failed", "message": "boom"},
            ],
            "partial",
        ),
        (
            [
                {"kind": "text", "status": "succeeded", "message": ""},
                {"kind": "words", "status": "skipped", "message": "skip"},
            ],
            "partial",
        ),
    ):
        mixed = _run_update_js_probe(
            """(op, inp) => op.evaluateRecoverySettlement(
                inp.outcomes,
                inp.req,
                {
                    payload: {unresolved_work: inp.work, work_coverage: inp.cov},
                    error: null,
                    errorText: '',
                    applyError: null,
                    applyErrorText: ''
                },
                inp.origin
            )""",
            {"outcomes": cmd_statuses, "req": req_text, "work": good_work, "cov": good_cov, "origin": base_origin},
        )
        assert mixed["phase"] == expected_phase, (cmd_statuses, mixed)

    # 7. Every function in web/js/features/update.js stays at CC <= 7 and pure (no browser I/O globals).
    update_src = Path("web/js/features/update.js").read_text(encoding="utf-8")
    assert not re.search(r"\b(?:fetch|document|localStorage|sessionStorage)\b", update_src)
    from tests.test_preference_js_structure import function_body

    func_names = [
        name
        for name in re.findall(r"\bfunction\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", update_src)
        if name != "create"  # closure factory whose inner functions are each measured below
    ]
    assert func_names
    scores = {
        name: 1 + len(re.findall(r"\b(?:if|for|while|case|catch)\b|&&|\|\||\?", function_body(update_src, name)))
        for name in func_names
    }
    assert max(scores.values()) <= 7, scores


def test_phase5_f6_producer_and_update_js_typed_unique_evidence_negative_controls():
    """Phase 5 Tasks 5.1/5.2: Producer and update.js reject duplicate, contradictory, coerced, and unsafe inputs."""
    origin = {"session": "20261221510001"}

    # 1. Producer coordinate strictness (zero token_order & canonical decimals accepted; coercion rejected)
    assert unresolved.coordinate(0, 0) == 0
    assert unresolved.coordinate("0", 0) == 0
    assert unresolved.coordinate(1, 1) == 1
    assert unresolved.coordinate("42", 0) == 42
    bad_coords = [
        True, False, None, [1], {}, "", " ", " 1 ", "+1", "-1", "01",
        "0x1", "1e2", "1.0", 1.5, "\u0661", unresolved.MAX_COORD_INT + 1,
    ]
    for bad in bad_coords:
        with pytest.raises(ValueError):
            unresolved.coordinate(bad, 0)

    # 2. Producer duplicate rejection (sentences & lemmas) while keeping contraction siblings valid
    with pytest.raises(ValueError, match="Duplicate sentence"):
        unresolved.sentence_states([
            {"sentence_index": 1, "sentence_destination": "ok", "text_provenance": "live:google"},
            {"sentence_index": 1, "sentence_destination": "[FAILED]", "text_provenance": ""},
        ])
    dup_headers = ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordDestination"]
    with pytest.raises(ValueError, match="Duplicate occurrence"):
        unresolved.lemma_work(
            dup_headers,
            [["0", "1", "Haus", "[FAILED]"], ["0", "1", "haus", "[FAILED]"]],
            {},
            {},
        )
    with pytest.raises(ValueError, match="Duplicate occurrence"):
        unresolved.lemma_coverage(
            dup_headers,
            [["0", "1", "Haus", "dom"], ["0", "1", "haus", "[FAILED]"]],
            {},
            {0: "live:google"},
            False,
        )
    # Distinct contraction siblings at token_order=0 are permitted
    cov_ok = unresolved.project_work_coverage(
        {
            "session": {"worker_status": "finished"},
            "sentences": [{"sentence_index": 1, "sentence_destination": "ok", "text_provenance": "live:google"}],
            "headers": dup_headers,
            "data_rows": [["0", "1", "in", "v"], ["0", "1", "der", "art"]],
            "row_provenances": {0: "live:google", 1: "live:google"},
        },
        {},
    )
    assert len(cov_ok["lemmas"]) == 2

    # 3. Producer validate_work_envelope positive & negative controls
    valid_work = {"text": {"state": "complete", "sentence_indices": []}, "lemmas": []}
    valid_cov = {
        "version": 1,
        "available": True,
        "truncated": False,
        "session_zid": origin["session"],
        "sentences": [{"sentence_index": 1, "state": "complete"}],
        "lemmas": [
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ],
    }
    parsed = unresolved.validate_work_envelope(valid_work, valid_cov, session_zid=origin["session"])
    assert parsed["revision"] is None
    assert parsed["sentences_by_idx"] == {1: "complete"}

    bad_envelopes = [
        (valid_work, dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "failed"},
        ])),
        (valid_work, dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "failed"}, {"sentence_index": 1, "state": "complete"},
        ])),
        (valid_work, dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "complete"},
        ])),
        (valid_work, dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "IN"},
        ])),
        (valid_work, dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])),
        (valid_work, dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])),
        (valid_work, dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": ""},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ])),
        (valid_work, dict(valid_cov, revision="0x1")),
        (valid_work, dict(valid_cov, revision=True)),
        (valid_work, dict(valid_cov, revision=(1 << 53))),
        (valid_work, dict(valid_cov, session_zid="99999999999999")),
        ({"text": {"state": "failed", "sentence_indices": [1], "buckets": {"bad": [1]}}, "lemmas": []}, valid_cov),
        ({"text": {"state": "complete", "sentence_indices": []}, "lemmas": []},
         dict(valid_cov, sentences=[{"sentence_index": 1, "state": "failed"}])),
        ({"text": {"state": "failed", "sentence_indices": [1]}, "lemmas": []}, valid_cov),
    ]
    for bw, bc in bad_envelopes:
        with pytest.raises(ValueError):
            unresolved.validate_work_envelope(bw, bc, session_zid=origin["session"])

    # 4. JS initial-dispatch negative controls (0 mutations, never 'Session updated')
    js_bad_initial = [
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [[1]]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [True]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [{}]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [""]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [" 1 "]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["+1"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["01"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["0x1"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["1e2"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": ["1.0"]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [2147483648]}, "lemmas": []}},
        {"unresolved_work": {"text": {"state": "failed", "sentence_indices": [1], "buckets": {"bogus": [1]}},
                             "lemmas": []}},
        {"unresolved_work": dict(valid_work, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
        ])},
        {"unresolved_work": dict(valid_work, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": ""},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision="0x1")},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=9007199254740993)},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=[1])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision="1e2")},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, session_zid="99999999999999")},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "failed"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "failed"}, {"sentence_index": 1, "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work,
         "work_coverage": dict(valid_cov, sentences=[{"sentence_index": 1, "state": "failed"}])},
    ]
    for bad_payload in js_bad_initial:
        res = _run_update_js_probe(
            """async (op, inp) => {
                let calls = {text: 0, words: 0};
                const notes = [];
                const data = Object.assign({session_zid: inp.origin.session, stage: 'finished', translatedText: 'x'},
                    inp.payload);
                const mgr = op.create({
                    origin: () => inp.origin,
                    current: () => true,
                    save: async () => {},
                    read: async () => ({ok: true, data: {data}}),
                    apply: () => true,
                    text: async () => { calls.text++; return {status: 'succeeded'}; },
                    words: async () => { calls.words++; return {status: 'succeeded'}; },
                    project: () => {},
                    error: e => String(e && e.message || e),
                    notify: (msg, kind) => notes.push({msg, kind}),
                });
                await mgr.submit();
                return {phase: mgr.snapshot().phase, calls, notes};
            }""",
            {"origin": origin, "payload": bad_payload},
        )
        assert res["calls"] == {"text": 0, "words": 0}, (bad_payload, res)
        assert res["phase"] == "failed", (bad_payload, res)
        assert all(n["msg"] != "Session updated" for n in res["notes"]), (bad_payload, res)

    # 5. JS settlement negative controls & positive controls (canonical strings, zero token_order, absent rev)
    req = {
        "text": True,
        "textIndices": [1],
        "lemmas": [{"sentence_idx": "1", "token_order": "0", "state": "failed", "target_lemma": "in"}],
        "revision": 1,
    }
    js_bad_settlement = [
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "failed"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, sentences=[
            {"sentence_index": 1, "state": "failed"}, {"sentence_index": 1, "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, sentences=[
            {"sentence_index": 1, "state": "complete"}, {"sentence_index": 1, "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "IN"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision="0x2")},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=9007199254740993)},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, sentences=[
            {"sentence_index": "01", "state": "complete"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ])},
        {"unresolved_work": valid_work, "work_coverage": dict(valid_cov, revision=2, lemmas=[
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": ""},
            {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "der"},
        ])},
    ]
    for bad_after in js_bad_settlement:
        settled = _run_update_js_probe(
            """(op, inp) => op.evaluateRecoverySettlement(
                [{kind: 'text', status: 'succeeded', message: ''}, {kind: 'words', status: 'succeeded', message: ''}],
                inp.req,
                {payload: inp.payload, error: null, errorText: '', applyError: null, applyErrorText: ''},
                inp.origin
            )""",
            {"req": req, "payload": bad_after, "origin": origin},
        )
        assert settled["phase"] == "unknown", (bad_after, settled)
        assert settled["message"] != "Session updated"

    # Positive control: canonical decimal strings + token_order="0" + optional absent revision succeed cleanly
    pos_cov = dict(
        valid_cov,
        sentences=[{"sentence_index": "1", "state": "complete"}],
        lemmas=[
            {"sentence_idx": "1", "token_order": "0", "state": "complete", "target_lemma": "in"},
            {"sentence_idx": "1", "token_order": "0", "state": "complete", "target_lemma": "der"},
        ],
    )
    req_no_rev = {"text": True, "textIndices": [1], "lemmas": [
        {"sentence_idx": "1", "token_order": "0", "state": "failed", "target_lemma": "in"}
    ]}
    ok_res = _run_update_js_probe(
        """(op, inp) => op.evaluateRecoverySettlement(
            [{kind: 'text', status: 'succeeded', message: ''}, {kind: 'words', status: 'succeeded', message: ''}],
            inp.req,
            {payload: inp.payload, error: null, errorText: '', applyError: null, applyErrorText: ''},
            inp.origin
        )""",
        {"req": req_no_rev, "payload": {"unresolved_work": valid_work, "work_coverage": pos_cov}, "origin": origin},
    )
    assert ok_res == {"phase": "succeeded", "message": "Session updated", "toastKind": "success"}


def test_option_a_f6_strict_work_coverage_and_js_parity():
    """Option A F6: bucket precedence, reverse checks, non-truncated completeness, DOM safety, refresh fence."""
    origin = {"session": "20261222110010"}
    base_cov = {
        "version": 1,
        "available": True,
        "truncated": False,
        "session_zid": origin["session"],
        "revision": 2,
        "sentences": [
            {"sentence_index": 1, "state": "complete"},
            {"sentence_index": 2, "state": "complete"},
        ],
        "lemmas": [],
    }

    # 1. Bucket precedence, reverse sentence contradiction, non-truncated completeness, and blank-lemma collision
    bad_pairs = [
        # Violates bucket precedence (failed > missing > unknown)
        (
            {
                "text": {"state": "missing", "sentence_indices": [1, 2], "buckets": {"failed": [1], "missing": [2]}},
                "lemmas": [],
            },
            dict(base_cov, sentences=[
                {"sentence_index": 1, "state": "failed"}, {"sentence_index": 2, "state": "missing"}
            ]),
        ),
        # Reverse sentence contradiction: sentence 2 is failed in coverage but absent from unresolved_work
        (
            {"text": {"state": "missing", "sentence_indices": [1]}, "lemmas": []},
            dict(base_cov, sentences=[
                {"sentence_index": 1, "state": "missing"}, {"sentence_index": 2, "state": "failed"}
            ]),
        ),
        # Non-truncated coverage omits unknown sentence index
        (
            {"text": {"state": "unknown", "sentence_indices": [2]}, "lemmas": []},
            dict(base_cov, sentences=[{"sentence_index": 1, "state": "complete"}]),
        ),
        # Unknown with empty sentence_indices contradicts non-empty coverage
        (
            {"text": {"state": "unknown", "sentence_indices": []}, "lemmas": []},
            base_cov,
        ),
        # Initial non-actionable pending contradiction
        (
            {"text": {"state": "pending", "sentence_indices": [1]}, "lemmas": []},
            base_cov,
        ),
    ]
    for work, cov in bad_pairs:
        with pytest.raises(ValueError):
            unresolved.validate_work_envelope(work, cov, session_zid=origin["session"])
        js_res = _run_update_js_probe(
            """async (op, inp) => {
                let applied = 0;
                const mgr = op.create({
                    origin: () => inp.origin,
                    current: () => true,
                    save: async () => {},
                    read: async () => ({ok: true, data: {data: {
                        session_zid: inp.origin.session, stage: 'finished', translatedText: 't',
                        unresolved_work: inp.work, work_coverage: inp.cov,
                    }}}),
                    apply: () => { applied++; return true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: e => String(e && e.message || e),
                    notify: () => {},
                });
                await mgr.submit();
                return {phase: mgr.snapshot().phase, applied};
            }""",
            {"origin": origin, "work": work, "cov": cov},
        )
        assert js_res["phase"] == "failed", (work, cov, js_res)
        assert js_res["applied"] == 0, f"Invalid envelope mutated DOM before rejection: {work}"

    # 2. lemma_work detects blank-lemma collision against complete sibling at same (sentence_idx, token_order)
    with pytest.raises(ValueError, match="Ambiguous blank"):
        unresolved.lemma_work(
            ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordDestination"],
            [["0", "1", "Haus", "dom"], ["0", "1", "", "[FAILED]"]],
            {},
            {0: "live:google"},
        )

    # 3. Settlement ignores unrelated unknown sentence index when requested sentence 1 is affirmatively complete
    unrelated_unk = _run_update_js_probe(
        """(op, inp) => op.evaluateRecoverySettlement(
            [{kind: 'text', status: 'succeeded', message: ''}],
            {text: true, textIndices: [1], lemmas: [], revision: 1},
            {
                payload: {
                    unresolved_work: {
                        text: {state: 'unknown', sentence_indices: [2], buckets: {unknown: [2]}},
                        lemmas: [],
                    },
                    work_coverage: {
                        version: 1, available: true, truncated: false,
                        session_zid: inp.origin.session, revision: 2,
                        sentences: [
                            {sentence_index: 1, state: 'complete'},
                            {sentence_index: 2, state: 'unknown'},
                        ],
                        lemmas: [],
                    },
                },
                error: null, errorText: '', applyError: null, applyErrorText: ''
            },
            inp.origin
        )""",
        {"origin": origin},
    )
    assert unrelated_unk["phase"] == "succeeded", unrelated_unk

    # 4. refresh() is fenced while submit() is busy
    refresh_guard = _run_update_js_probe(
        """async (op, origin) => {
            let saveCalls = 0;
            let releaseSave;
            const saveGate = new Promise(r => { releaseSave = r; });
            const mgr = op.create({
                origin: () => origin,
                current: () => true,
                save: async () => { saveCalls++; if (saveCalls === 1) await saveGate; },
                read: async () => ({ok: true, data: {data: {
                    session_zid: origin.session, stage: 'finished', translatedText: 't',
                    unresolved_work: {text: {state: 'complete', sentence_indices: []}, lemmas: []},
                    work_coverage: {
                        version: 1, available: true, truncated: false,
                        session_zid: origin.session, revision: 1, sentences: [], lemmas: [],
                    },
                }}}),
                apply: () => true,
                text: async () => ({status: 'succeeded'}),
                words: async () => ({status: 'succeeded'}),
                project: () => {},
                error: e => String(e && e.message || e),
                notify: () => {},
            });
            const p1 = mgr.submit();
            const p2 = mgr.refresh();
            releaseSave();
            await Promise.all([p1, p2]);
            return {saveCalls, samePromise: p1 === p2};
        }""",
        origin,
    )
    assert refresh_guard == {"saveCalls": 1, "samePromise": True}


def test_step717_phase2_work_envelope_python_js_parity_and_refresh_race():
    """Step 7.17 Phase 2 Task 2.4: Python/JS work_coverage parity and refresh()-vs-submit() overwrite race."""
    origin = {"session": "20261223100001"}
    base_cov = {
        "version": 1,
        "available": True,
        "truncated": False,
        "session_zid": origin["session"],
        "revision": 2,
        "sentences": [{"sentence_index": 1, "state": "complete"}],
        "lemmas": [],
    }
    valid_work = {"text": {"state": "complete", "sentence_indices": []}, "lemmas": []}

    # 1. Parity negative controls: BOTH Python validate_work_envelope and JS UpdateOperation reject identically
    parity_bad_cases = [
        # Cross-list blank-lemma collision under truncated=True against multi-constituent contraction
        (
            "blank-lemma-vs-contraction-truncated",
            {
                "text": {"state": "complete", "sentence_indices": []},
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "missing"}],
            },
            dict(
                base_cov,
                truncated=True,
                lemmas=[
                    {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"},
                    {"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "dem"},
                ],
            ),
        ),
        # Cross-list blank-lemma collision under truncated=True against single named constituent
        (
            "blank-lemma-vs-named-truncated",
            {
                "text": {"state": "complete", "sentence_indices": []},
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "missing"}],
            },
            dict(
                base_cov,
                truncated=True,
                lemmas=[{"sentence_idx": 1, "token_order": 0, "state": "complete", "target_lemma": "in"}],
            ),
        ),
        # Complete text with available=True, truncated=False, sentences=[]
        (
            "complete-text-empty-sentences",
            valid_work,
            dict(base_cov, truncated=False, sentences=[]),
        ),
        # Required boolean truncated even when available=False (non-bool and missing)
        (
            "avail-false-bad-truncated-str",
            valid_work,
            {
                "version": 1, "available": False, "truncated": "false",
                "session_zid": origin["session"], "revision": 1, "sentences": [], "lemmas": [],
            },
        ),
        (
            "avail-false-missing-truncated",
            valid_work,
            {
                "version": 1, "available": False,
                "session_zid": origin["session"], "revision": 1, "sentences": [], "lemmas": [],
            },
        ),
        # Explicit null handling for buckets and revision
        (
            "null-buckets",
            {"text": {"state": "failed", "sentence_indices": [1], "buckets": None}, "lemmas": []},
            dict(base_cov, sentences=[{"sentence_index": 1, "state": "failed"}]),
        ),
        (
            "null-revision",
            valid_work,
            dict(base_cov, revision=None),
        ),
    ]
    for label, work, cov in parity_bad_cases:
        with pytest.raises(ValueError):
            unresolved.validate_work_envelope(work, cov, session_zid=origin["session"])
        js_res = _run_update_js_probe(
            """async (op, inp) => {
                let applied = 0;
                const mgr = op.create({
                    origin: () => inp.origin,
                    current: () => true,
                    save: async () => {},
                    read: async () => ({ok: true, data: {data: {
                        session_zid: inp.origin.session, stage: 'finished', translatedText: 't',
                        unresolved_work: inp.work, work_coverage: inp.cov,
                    }}}),
                    apply: () => { applied++; return true; },
                    text: async () => ({status: 'succeeded'}),
                    words: async () => ({status: 'succeeded'}),
                    project: () => {},
                    error: e => String(e && e.message || e),
                    notify: () => {},
                });
                await mgr.submit();
                return {phase: mgr.snapshot().phase, applied};
            }""",
            {"origin": origin, "work": work, "cov": cov},
        )
        assert js_res["phase"] == "failed" and js_res["applied"] == 0, (label, js_res)

    # Positive parity control: available=False with explicit boolean truncated=False is accepted by both
    unavail_cov = {
        "version": 1, "available": False, "truncated": False,
        "session_zid": origin["session"], "revision": 1, "sentences": [], "lemmas": [],
    }
    parsed_unavail = unresolved.validate_work_envelope(valid_work, unavail_cov, session_zid=origin["session"])
    assert parsed_unavail["revision"] == 1
    js_unavail = _run_update_js_probe(
        """async (op, inp) => {
            let applied = 0;
            const mgr = op.create({
                origin: () => inp.origin,
                current: () => true,
                save: async () => {},
                read: async () => ({ok: true, data: {data: {
                    session_zid: inp.origin.session, stage: 'finished', translatedText: 't',
                    unresolved_work: inp.work, work_coverage: inp.cov,
                }}}),
                apply: () => { applied++; return true; },
                text: async () => ({status: 'succeeded'}),
                words: async () => ({status: 'succeeded'}),
                project: () => {},
                error: e => String(e && e.message || e),
                notify: () => {},
            });
            await mgr.submit();
            return {phase: mgr.snapshot().phase, applied};
        }""",
        {"origin": origin, "work": valid_work, "cov": unavail_cov},
    )
    assert js_unavail == {"phase": "succeeded", "applied": 1}

    # Positive parity control: running worker projects all coverage rows pending even when work.lemmas is empty
    pending_work = {"text": {"state": "pending", "sentence_indices": []}, "lemmas": []}
    pending_cov = {
        "version": 1, "available": True, "truncated": False,
        "session_zid": origin["session"], "revision": 2,
        "sentences": [{"sentence_index": 1, "state": "pending"}],
        "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "pending", "target_lemma": "der"}],
    }
    parsed_pending = unresolved.validate_work_envelope(pending_work, pending_cov, session_zid=origin["session"])
    assert parsed_pending["sentences_by_idx"] == {1: "pending"}
    js_pending = _run_update_js_probe(
        """async (op, inp) => {
            let applied = 0;
            const mgr = op.create({
                origin: () => inp.origin,
                current: () => true,
                save: async () => {},
                read: async () => ({ok: true, data: {data: {
                    session_zid: inp.origin.session, stage: 'translating', translatedText: 't',
                    unresolved_work: inp.work, work_coverage: inp.cov,
                }}}),
                apply: () => { applied++; return true; },
                text: async () => ({status: 'succeeded'}),
                words: async () => ({status: 'succeeded'}),
                project: () => {},
                error: e => String(e && e.message || e),
                notify: () => {},
            });
            await mgr.submit();
            return {phase: mgr.snapshot().phase, applied};
        }""",
        {"origin": origin, "work": pending_work, "cov": pending_cov},
    )
    assert js_pending == {"phase": "refreshed", "applied": 1}

    # 2. In-flight refresh() re-checks isRefreshBlocked() / sequence and never overwrites active submit()
    race_res = _run_update_js_probe(
        """async (op, origin) => {
            let releaseRefreshRead;
            const refreshReadGate = new Promise(r => { releaseRefreshRead = r; });
            let releaseTextCmd;
            const textCmdGate = new Promise(r => { releaseTextCmd = r; });
            let readCall = 0;
            const appliedTexts = [];
            const notices = [];
            const mgr = op.create({
                origin: () => origin,
                current: () => true,
                save: async () => {},
                read: async () => {
                    readCall++;
                    if (readCall === 1) {
                        await refreshReadGate;
                        return {ok: true, data: {data: {
                            session_zid: origin.session, stage: 'finished', translatedText: 'STALE-REFRESH',
                        }}};
                    }
                    if (readCall === 2) {
                        return {ok: true, data: {data: {
                            session_zid: origin.session, stage: 'finished', translatedText: 'SUBMIT-BEFORE',
                            unresolved_work: {text: {state: 'failed', sentence_indices: [1]}, lemmas: []},
                            work_coverage: {
                                version: 1, available: true, truncated: false,
                                session_zid: origin.session, revision: 1,
                                sentences: [{sentence_index: 1, state: 'failed'}], lemmas: [],
                            },
                        }}};
                    }
                    return {ok: true, data: {data: {
                        session_zid: origin.session, stage: 'finished', translatedText: 'SUBMIT-AFTER',
                        unresolved_work: {text: {state: 'complete', sentence_indices: []}, lemmas: []},
                        work_coverage: {
                            version: 1, available: true, truncated: false,
                            session_zid: origin.session, revision: 2,
                            sentences: [{sentence_index: 1, state: 'complete'}], lemmas: [],
                        },
                    }}};
                },
                apply: (d) => { appliedTexts.push(d.translatedText); return true; },
                text: async () => { await textCmdGate; return {status: 'succeeded'}; },
                words: async () => ({status: 'succeeded'}),
                project: () => {},
                error: e => String(e && e.message || e),
                notify: (msg, kind) => { notices.push([kind, msg]); },
            });
            const pRefresh = mgr.refresh();
            while (readCall < 1) await Promise.resolve();
            const pSubmit = mgr.submit();
            while (mgr.snapshot().phase !== 'recovering') await Promise.resolve();
            releaseRefreshRead();
            await pRefresh;
            const phaseDuringRecovery = mgr.snapshot().phase;
            releaseTextCmd();
            await pSubmit;
            return {phaseDuringRecovery, finalPhase: mgr.snapshot().phase, appliedTexts, notices};
        }""",
        origin,
    )
    assert race_res["phaseDuringRecovery"] == "recovering"
    assert race_res["finalPhase"] == "succeeded"
    assert "STALE-REFRESH" not in race_res["appliedTexts"]
    assert race_res["appliedTexts"] == ["SUBMIT-BEFORE", "SUBMIT-AFTER"]
    assert all("View refreshed" not in msg for _k, msg in race_res["notices"])
