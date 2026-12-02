"""Phase 2 Red-first reproduction tests for Tasks 2.1, 2.2, and 2.3.

OpenSpec change: 20261202054457-fix-live-desk-backend-sqlite-and-export-bugs
Covers:
  - Task 2.1: record_provider_failover duration preservation vs provider_cooldown_seconds,
              language != 'und' pre-flight validation in reword_session & enrich_session_intellifiller,
              removal of synthetic 'cached:sqlite' provenance fabrication,
              and single-occurrence blended-corpus WordFill guard across render/controller/CLI paths.
  - Task 2.2: Exact-case CaseAwareClassificationDict lookup in reword_session & cmd_reprocess_worker
              with Core [case_sensitivity] classification_{lang} forwarding and stale tag clearing.
  - Task 2.3: Zero-width/BOM stripping in text_tokenizer.py,
              strict kardenwort_python requirement in detached worker launchers,
              and unified safe intellifiller_batch_size (<=25) with trailing-lemma split-retry.
"""
from __future__ import annotations

import configparser
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import kardenwort_controller as controller
import kardenwort_desk as desk
import kardenwort_enrichment as enrichment
import kardenwort_reword as reword
import text_tokenizer as tok
from kardenwort_db import KardenwortDB
from tests.controller_test_support import (
    DeterministicTranslationHandler,
    controller_world,
    owned_configuration,
)
from tests.enrichment_test_support import enrichment_engine
from tests.reword_contract_support import ZID, backend, drain, provider_name, world

ROOT_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Task 2.1: Failover duration preservation vs provider_cooldown_seconds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("storage_mode", ["tsv", "sqlite"])
def test_record_provider_failover_honors_failover_seconds_over_cooldown_seconds(
    tmp_path, storage_mode
):
    """record_provider_failover must keep provider_failover_seconds (60s) instead of overwriting with provider_cooldown_seconds (300s)."""
    desk.clear_provider_cooldowns()
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "storage": {
            "backend": storage_mode,
            "sqlite_db_path": str(tmp_path / "failover.db"),
        },
        "pipeline": {
            "provider_failover_seconds": "60",
            "provider_cooldown_seconds": "300",
        },
    })
    paths = {
        "results_dir": tmp_path,
        "base_dir": tmp_path,
        "storage_backend": storage_mode,
        "sqlite_db_path": tmp_path / "failover.db",
    }
    if storage_mode == "sqlite":
        db = KardenwortDB(tmp_path / "failover.db")
        db.run_migrations()

    try:
        desk.record_provider_failover(
            "google", config=cfg, resolved_paths=paths, task_type="text"
        )
        failover_rem = desk.get_provider_cooldown_remaining(
            "google", config=cfg, resolved_paths=paths, task_type="text"
        )
        assert 45.0 < failover_rem <= 60.5, (
            f"Expected transient failover near 60s, got {failover_rem:.2f}s"
        )

        # Rate-limit cooldown (task_type='lemma') must still honor provider_cooldown_seconds=300
        desk.record_provider_cooldown(
            "google", config=cfg, resolved_paths=paths, task_type="lemma"
        )
        cooldown_rem = desk.get_provider_cooldown_remaining(
            "google", config=cfg, resolved_paths=paths, task_type="lemma"
        )
        assert 285.0 < cooldown_rem <= 300.5, (
            f"Expected rate-limit cooldown near 300s, got {cooldown_rem:.2f}s"
        )
    finally:
        desk.clear_provider_cooldowns(config=cfg, resolved_paths=paths)


@pytest.mark.parametrize("storage_mode", ["tsv", "sqlite"])
def test_record_provider_failover_respects_zero_cooldown_disablement(tmp_path, storage_mode):
    """Explicit provider_cooldown_seconds=0 disables failover cooldown when provider_failover_seconds is unset."""
    desk.clear_provider_cooldowns()
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "storage": {
            "backend": storage_mode,
            "sqlite_db_path": str(tmp_path / "failover_zero.db"),
        },
        "pipeline": {
            "provider_cooldown_seconds": "0",
        },
    })
    paths = {
        "results_dir": tmp_path,
        "base_dir": tmp_path,
        "storage_backend": storage_mode,
        "sqlite_db_path": tmp_path / "failover_zero.db",
    }
    if storage_mode == "sqlite":
        db = KardenwortDB(tmp_path / "failover_zero.db")
        db.run_migrations()

    try:
        desk.record_provider_failover("google", config=cfg, resolved_paths=paths, task_type="lemma")
        assert desk.get_provider_cooldown_remaining("google", config=cfg, resolved_paths=paths, task_type="lemma") == 0.0
        assert not desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths, task_type="lemma")

        # When provider_cooldown_seconds is positive (300) and provider_failover_seconds is unset, default ~60s holds
        cfg.set("pipeline", "provider_cooldown_seconds", "300")
        desk.record_provider_failover("google", config=cfg, resolved_paths=paths, task_type="lemma")
        rem = desk.get_provider_cooldown_remaining("google", config=cfg, resolved_paths=paths, task_type="lemma")
        assert 45.0 < rem <= 60.5
    finally:
        desk.clear_provider_cooldowns(config=cfg, resolved_paths=paths)


# ---------------------------------------------------------------------------
# Task 2.1: language != 'und' pre-flight guard in reword_session & adapter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider_name", ["intellifiller", "google"])
def test_reword_session_and_adapter_reject_und_language_before_dispatch(world):
    """Sessions with source_language='und' must fail fast with INVALID_PAYLOAD before IntelliFiller/provider dispatch."""
    und_zid = "20261202050001"
    world.seed(
        und_zid,
        [["0", "Haus", "Haus", "", "1", "Haus.", "", ""]],
        text="Haus.",
        language="und",
    )
    channel = world.subscribe(und_zid)
    before = world.snapshot()

    # 1. HTTP POST /session/reword even if caller sends language='de'
    status, payload = world.post(
        world.payload(
            session_zid=und_zid,
            language="de",
            target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
        )
    )
    assert status == 400, payload
    assert payload.get("error_code") == "INVALID_PAYLOAD"
    assert world.provider.calls == []
    assert world.snapshot() == before
    assert drain(channel) == []

    # 2. Direct SessionArbiter.reword_session with explicit language='und'
    with pytest.raises(desk.StructuredError) as exc_info:
        world.arbiter.reword_session(
            und_zid,
            selected_rows=[0],
            language="und",
            target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
        )
    assert exc_info.value.error_code == desk.ErrorCode.INVALID_PAYLOAD
    assert world.provider.calls == []
    assert world.snapshot() == before

    # 3. Direct SqliteStorageAdapter.enrich_session_intellifiller
    with pytest.raises(desk.StructuredError) as adapter_exc:
        world.adapter.enrich_session_intellifiller(
            und_zid,
            "fixture",
            selected_rows=[0],
            reprocess=True,
        )
    assert adapter_exc.value.error_code == desk.ErrorCode.INVALID_PAYLOAD
    assert world.provider.calls == []
    assert world.snapshot() == before


# ---------------------------------------------------------------------------
# Task 2.1: Removal of residual synthetic 'cached:sqlite' provenance writes
# ---------------------------------------------------------------------------


def test_no_synthetic_cached_sqlite_provenance_writes(tmp_path):
    """save_session and run_render_flow must not fabricate 'cached:sqlite' when word_provenance is None."""
    config, paths, _ = owned_configuration(tmp_path, "", "sqlite")
    mapping_path = tmp_path / "mapping.ini"
    mapping_path.write_text(
        "[roles]\nlemma=WordSource\nword_translation=WordDestination\n"
        "sentence_index=SentenceSourceIndex\nsentence=SentenceSource\n"
        "[fields]\nTokenOrder=\nWordSource=\nWordDestination=\nSentenceSourceIndex=\nSentenceSource=\n",
        encoding="utf-8",
    )
    config.set("settings", "anki_mapping_file", str(mapping_path))
    config.set("settings", "default_language", "de")
    config.set("settings", "default_target_language", "ru")
    config.set("pipeline", "progressive_text_translation", "false")
    paths["anki_mapping_file"] = mapping_path

    adapter = desk.SqliteStorageAdapter(config, paths)
    sess_zid = "20261202050002"
    adapter.save_session(
        session_zid=sess_zid,
        slug="no-synthetic-prov",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Hund",
        headers=["TokenOrder", "WordSource", "WordDestination", "SentenceSourceIndex", "SentenceSource"],
        data_rows=[["0", "Hund", "собака", "1", "Hund"]],
        row_provenances={},
        sentences=[{"session_zid": sess_zid, "sentence_index": 1, "sentence_source": "Hund", "sentence_destination": "Собака"}],
        working_tsv_path=None,
        zid=sess_zid,
    )

    saved_words = adapter.db.get_words_by_session(sess_zid)
    assert len(saved_words) == 1
    assert saved_words[0]["word_destination"] == "собака"
    assert saved_words[0]["word_provenance"] is None, (
        f"save_session fabricated synthetic provenance: {saved_words[0]['word_provenance']!r}"
    )

    tsv_path = tmp_path / "results" / f"{sess_zid}-no-synthetic-prov.de.tsv"
    html = desk.run_render_flow(
        text="Hund",
        language="de",
        zid=sess_zid,
        text_mode="single",
        config=config,
        resolved_paths=paths,
        tsv_path=str(tsv_path),
        spawn_children=False,
        return_children=False,
    )
    assert "собака" in html
    assert 'data-provenance="cached:sqlite"' not in html
    assert "(Loaded from session cache (SQLite))" not in html

    # Explicitly stored legacy 'cached:sqlite' value remains supported on render
    legacy_zid = "20261202050003"
    adapter.save_session(
        session_zid=legacy_zid,
        slug="explicit-legacy-prov",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Katze",
        sentences=[{"session_zid": legacy_zid, "sentence_index": 1, "sentence_source": "Katze", "sentence_destination": "Кошка"}],
        words=[{
            "session_zid": legacy_zid,
            "sentence_index": 1,
            "token_order": 0,
            "quotation": "Katze",
            "lemma": "Katze",
            "word_destination": "кошка",
            "word_provenance": "cached:sqlite",
        }],
        working_tsv_path=None,
        zid=legacy_zid,
    )
    legacy_html = desk.run_render_flow(
        text="Katze",
        language="de",
        zid=legacy_zid,
        text_mode="single",
        config=config,
        resolved_paths=paths,
        tsv_path=str(tmp_path / "results" / f"{legacy_zid}-legacy.de.tsv"),
        spawn_children=False,
        return_children=False,
    )
    assert 'data-provenance="cached:sqlite"' in legacy_html
    assert 'title="кошка (Loaded from session cache (SQLite))"' in legacy_html


# ---------------------------------------------------------------------------
# Task 2.1: Single-occurrence blended-corpus WordFill guard propagation
# ---------------------------------------------------------------------------


def test_blended_wordfill_guard_propagated_across_render_controller_and_cli(tmp_path):
    """Comma-joined blended corpus translations must not pre-fill single-occurrence targets in render, controller, or CLI."""
    config, paths, _ = owned_configuration(tmp_path, "", "sqlite")
    headers = [
        "TokenOrder",
        "Quotation",
        "WordSource",
        "WordDestination",
        "WordSourceIPA",
        "WordSourceMorphologyAI",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
    ]
    mapping_path = tmp_path / "mapping.ini"
    mapping_path.write_text(
        "[fields]\n"
        + "\n".join(headers)
        + "\n[desk_columns]\n"
        "WordSource=lemma\nWordDestination=word_translation\n"
        "WordSourceIPA=ipa\nWordSourceMorphologyAI=morphology\n"
        "SentenceSourceIndex=sentence_index\nSentenceSource=sentence\n"
        "SentenceDestination=sentence_destination\n",
        encoding="utf-8",
    )
    config.read_dict({
        "settings": {
            "default_language": "de",
            "default_target_language": "ru",
            "anki_mapping_file": str(mapping_path),
        },
        "wordfill": {
            "enabled": "true",
            "scan_match_language": "true",
            "target_quality": "any",
            "target_fallback": "true",
        },
        "pipeline": {"progressive_text_translation": "false"},
        "triggers": {
            "run_text_translation": "manual",
            "run_lemma_base_translation": "manual",
            "run_lemma_enrichment": "manual",
        },
    })
    paths["anki_mapping_file"] = mapping_path

    adapter = desk.SqliteStorageAdapter(config, paths)
    # Seed corpus session with blended comma-joined translation for 'Schloss' and clean single translation for 'Haus'
    corpus_zid = "20261202050010"
    adapter.save_session(
        session_zid=corpus_zid,
        slug="blended-corpus",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Schloss ist alt. Das alte Schloss.",
        sentences=[{"sentence_index": 1, "sentence_source": "Das Schloss ist alt. Das alte Schloss.", "sentence_destination": "Замок."}],
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Schloss",
                "lemma": "Schloss",
                "word_destination": "замок, замок (дверной)",
                "ipa": "/ʃlɔs/",
                "morphology": "Noun.Neut.Sg",
                "word_provenance": "live:intellifiller",
            },
            {
                "sentence_index": 1,
                "token_order": 1,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "дом",
                "ipa": "/haʊs/",
                "morphology": "Noun.Neut.Sg",
                "word_provenance": "live:intellifiller",
            },
        ],
        working_tsv_path=None,
        zid=corpus_zid,
    )

    roles = desk.get_role_fields(desk.load_anki_mapping(mapping_path), headers)
    wf_cfg = desk.resolve_wordfill_config(config, paths, target_language="ru")

    # 1. Shared helper unit contract
    blended_match = {
        "WordDestination": "замок, замок (дверной)",
        "WordSourceIPA": "/ʃlɔs/",
        "WordSourceMorphologyAI": "Noun.Neut.Sg",
    }
    single_row = ["0", "Schloss", "Schloss", "", "", "", "1", "Das Schloss ist alt.", ""]
    multi_row = ["0", "Schloss", "Schloss", "", "", "", "1", "Das Schloss hat ein altes Schloss.", ""]
    assert desk.is_blended_wordfill_match_for_single_occurrence(
        single_row, headers, roles, "Schloss", blended_match
    ) is True
    assert desk.is_blended_wordfill_match_for_single_occurrence(
        multi_row, headers, roles, "Schloss", blended_match
    ) is False
    assert desk.is_blended_wordfill_match_for_single_occurrence(
        single_row, headers, roles, "Schloss", {"WordDestination": "замок"}
    ) is False

    # 2. Controller EnrichmentQueue._wordfill_row skips single-occurrence blended match, allows 2 occurrences
    queue_obj = controller.EnrichmentQueue(config, paths)
    try:
        single_ctrl_row = list(single_row)
        updates_single = queue_obj._wordfill_row(
            single_ctrl_row, headers, roles, 2, 3, "de", wf_cfg, None
        )
        assert updates_single == {}
        assert single_ctrl_row[3] == ""

        multi_ctrl_row = list(multi_row)
        updates_multi = queue_obj._wordfill_row(
            multi_ctrl_row, headers, roles, 2, 3, "de", wf_cfg, None
        )
        assert updates_multi.get("word_destination") == "замок, замок (дверной)"
        assert multi_ctrl_row[3] == "замок, замок (дверной)"
    finally:
        queue_obj.shutdown(wait=True)

    # 3. CLI _plan_single_cli_wordfill_row skips single-occurrence blended match
    entry_single, sql_single = desk._plan_single_cli_wordfill_row(
        0, list(single_row), headers, roles, 2, 3, "de", wf_cfg, None, [(1, 0)], True
    )
    assert (entry_single, sql_single) == (None, None)

    # 4. run_render_flow early pre-fill skips 'Schloss' (1 occ) while pre-filling 'Haus'
    target_zid = "20261202050011"
    adapter.save_session(
        session_zid=target_zid,
        slug="render-blended-guard",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Schloss und das Haus.",
        sentences=[{"sentence_index": 1, "sentence_source": "Das Schloss und das Haus.", "sentence_destination": "Замок и дом."}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Schloss", "lemma": "Schloss", "word_destination": ""},
            {"sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus", "word_destination": ""},
        ],
        working_tsv_path=None,
        zid=target_zid,
    )
    desk.run_render_flow(
        text="Das Schloss und das Haus.",
        language="de",
        zid=target_zid,
        text_mode="single",
        config=config,
        resolved_paths=paths,
        tsv_path=str(tmp_path / "results" / f"{target_zid}.de.tsv"),
        wordfill_cfg=wf_cfg,
        spawn_children=False,
        return_children=False,
    )
    words_after = {w["lemma"]: w for w in adapter.db.get_words_by_session(target_zid)}
    assert not words_after["Schloss"]["word_destination"], (
        "run_render_flow WordFill erroneously filled single-occurrence lemma with blended corpus translation"
    )
    assert words_after["Haus"]["word_destination"] == "дом"


# ---------------------------------------------------------------------------
# Task 2.2: Exact-case CaseAwareClassificationDict lookup on Desk Re-word
# ---------------------------------------------------------------------------


def _configure_exact_case_classification(server, monkeypatch, en_case_sensitive=True, de_case_sensitive=True):
    config, paths = server.config, server.resolved_paths
    monkeypatch.syspath_prepend(str(Path(paths["kardenwort_workspace"]) / "src"))
    workspace = Path(paths["base_dir"]) / "classification-case-input"
    workspace.mkdir(exist_ok=True)
    (workspace / "en_levels.tsv").write_text(
        "lemma\tlevel\nIT\tB1\nit\tA1\ndoctor\tA1\n",
        encoding="utf-8",
    )
    (workspace / "de_levels.tsv").write_text(
        "lemma\tlevel\nArm\tA1\narm\tB1\n",
        encoding="utf-8",
    )
    (workspace / "config.ini").write_text(
        "[classification]\n"
        "enabled=true\n"
        "dictionaries_en=oxford=en_levels.tsv\n"
        "dictionaries_de=goethe=de_levels.tsv\n"
        "[case_sensitivity]\n"
        f"classification_en={'true' if en_case_sensitive else 'false'}\n"
        f"classification_de={'true' if de_case_sensitive else 'false'}\n",
        encoding="utf-8",
    )
    mapping_path = workspace / "mapping.ini"
    mapping_path.write_text(
        "[fields]\n"
        "TokenOrder=\nQuotation=\nWordSource=\nWordDestination=\n"
        "WordSourceIPA=\nWordSourceMorphologyAI=\n"
        "ClassificationOxford=\nClassificationGoethe=\n"
        "SentenceSourceIndex=\nSentenceSource=\nSentenceDestination=\nDeskSelected=\n"
        "[desk_columns]\n"
        "WordSource=lemma\nWordDestination=word_translation\n"
        "WordSourceIPA=ipa\nWordSourceMorphologyAI=morphology\n"
        "ClassificationOxford=oxford\nClassificationGoethe=goethe\n"
        "SentenceSourceIndex=sentence_index\nSentenceSource=sentence\n"
        "SentenceDestination=sentence_destination\nDeskSelected=selected\n"
        "[desk_editable]\neditable_columns=WordDestination\n",
        encoding="utf-8",
    )
    paths["kardenwort_workspace"] = workspace
    paths["anki_mapping_file"] = mapping_path
    config.read_dict({
        "environment": {"kardenwort_workspace": str(workspace)},
        "settings": {
            "anki_mapping_file": str(mapping_path),
            "default_language": "en",
            "default_target_language": "ru",
        },
        "classification": {"enabled": "true"},
        "wordfill": {"enabled": "false"},
        "pipeline": {
            "lemma_reprocess_provider": "google",
            "run_lemmatizer": "false",
        },
        "languages": {"en_prompt": "en_default", "de_prompt": "de_default", "en_lemma_index": ""},
        "triggers": {"run_lemma_enrichment": "manual"},
    })
    return config, paths


def test_reword_and_reprocess_preserve_exact_case_classification(controller_world, monkeypatch):
    """reword_session and cmd_reprocess_worker must pass classification_{lang} and preserve exact lemma case."""
    _, server = controller_world
    config, paths = _configure_exact_case_classification(server, monkeypatch)
    adapter = desk.get_storage_adapter(config, paths)

    def translate(handler, provider, text, source, target):
        return "\n".join(f"trans_{line}" for line in text.splitlines())

    monkeypatch.setattr(DeterministicTranslationHandler, "translate", translate)

    # 1. English IT (B1) vs it (A1) + stale classification clearing for unmatched lemma via reword_session
    en_zid = "20261202050020"
    adapter.save_session(
        session_zid=en_zid,
        slug="en-case-class",
        source_language="en",
        target_language="ru",
        source_raw_text="IT is it unmatched_xyz.",
        sentences=[{"sentence_index": 1, "sentence_source": "IT is it unmatched_xyz.", "sentence_destination": "S"}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "IT", "lemma": "IT", "word_destination": "", "selected": 1},
            {"sentence_index": 1, "token_order": 1, "quotation": "it", "lemma": "it", "word_destination": "", "selected": 1},
            {"sentence_index": 1, "token_order": 2, "quotation": "unmatched_xyz", "lemma": "unmatched_xyz", "word_destination": "", "classification_oxford": "B1", "selected": 1},
        ],
        working_tsv_path=None,
        zid=en_zid,
    )
    res_en = server.arbiter.reword_session(session_zid=en_zid, selected_rows=[0, 1, 2], language="en")
    assert res_en["status"] == "success"
    stored_en = adapter.db.get_words_by_session(en_zid)
    assert stored_en[0]["classification_oxford"] == "B1", f"Expected IT->B1, got {stored_en[0]['classification_oxford']!r}"
    assert stored_en[1]["classification_oxford"] == "A1"
    assert (stored_en[2]["classification_oxford"] or "") == "", "Stale classification must clear on unmatched lemma"

    # 2. German Arm (A1) vs arm (B1) via reword_session
    de_zid = "20261202050021"
    adapter.save_session(
        session_zid=de_zid,
        slug="de-case-class",
        source_language="de",
        target_language="ru",
        source_raw_text="Arm arm.",
        sentences=[{"sentence_index": 1, "sentence_source": "Arm arm.", "sentence_destination": "S"}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Arm", "lemma": "Arm", "word_destination": "", "selected": 1},
            {"sentence_index": 1, "token_order": 1, "quotation": "arm", "lemma": "arm", "word_destination": "", "selected": 1},
        ],
        working_tsv_path=None,
        zid=de_zid,
    )
    res_de = server.arbiter.reword_session(session_zid=de_zid, selected_rows=[0, 1], language="de")
    assert res_de["status"] == "success"
    stored_de = adapter.db.get_words_by_session(de_zid)
    assert [w["classification_goethe"] for w in stored_de] == ["A1", "B1"]

    # 3. cmd_reprocess_worker preserves IT (B1) vs it (A1) and clears stale unmatched tags in SQLite
    worker_zid = "20261202050022"
    adapter.save_session(
        session_zid=worker_zid,
        slug="worker-case-class",
        source_language="en",
        target_language="ru",
        source_raw_text="IT it unmatched_xyz.",
        sentences=[{"sentence_index": 1, "sentence_source": "IT it unmatched_xyz.", "sentence_destination": "S"}],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "IT", "lemma": "IT", "word_destination": "", "selected": 1},
            {"sentence_index": 1, "token_order": 1, "quotation": "it", "lemma": "it", "word_destination": "", "selected": 1},
            {"sentence_index": 1, "token_order": 2, "quotation": "unmatched_xyz", "lemma": "unmatched_xyz", "word_destination": "", "classification_oxford": "B1", "selected": 1},
        ],
        working_tsv_path=None,
        zid=worker_zid,
    )
    config.set("pipeline", "lemma_reprocess_provider", "intellifiller")
    with enrichment_engine(config) as engine:
        engine.release.set()
        cfg_file = paths["base_dir"] / "worker-case-class.ini"
        with cfg_file.open("w", encoding="utf-8") as stream:
            config.write(stream)
        args = SimpleNamespace(
            config=str(cfg_file),
            tsv=str(paths["results_dir"] / f"{worker_zid}.en.tsv"),
            rows="0,1,2",
            zid=worker_zid,
            prompt="en_default",
            language="en",
        )
        desk.cmd_reprocess_worker(args)

    worker_words = adapter.db.get_words_by_session(worker_zid)
    assert worker_words[0]["classification_oxford"] == "B1", (
        f"cmd_reprocess_worker lowercased 'IT' -> {worker_words[0]['classification_oxford']!r}"
    )
    assert worker_words[1]["classification_oxford"] == "A1"
    assert (worker_words[2]["classification_oxford"] or "") == ""

    # 4. When [case_sensitivity] classification_en = false, 'IT' matches 'it' -> A1 via CaseAwareClassificationDict
    _configure_exact_case_classification(server, monkeypatch, en_case_sensitive=False)
    (paths["kardenwort_workspace"] / "en_levels.tsv").write_text("lemma\tlevel\nit\tA1\n", encoding="utf-8")
    config.set("pipeline", "lemma_reprocess_provider", "google")
    insensitive_zid = "20261202050023"
    adapter.save_session(
        session_zid=insensitive_zid,
        slug="en-insensitive-class",
        source_language="en",
        target_language="ru",
        source_raw_text="IT.",
        sentences=[{"sentence_index": 1, "sentence_source": "IT.", "sentence_destination": "S"}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "IT", "lemma": "IT", "word_destination": "", "selected": 1}],
        working_tsv_path=None,
        zid=insensitive_zid,
    )
    server.arbiter.reword_session(session_zid=insensitive_zid, selected_rows=[0], language="en")
    assert adapter.db.get_words_by_session(insensitive_zid)[0]["classification_oxford"] == "A1"


# ---------------------------------------------------------------------------
# Task 2.3: Tokenizer zero-width/BOM stripping, strict kardenwort_python workers,
#           and safe intellifiller_batch_size + trailing truncation split-retry
# ---------------------------------------------------------------------------


def test_text_tokenizer_strips_zero_width_and_bom_characters():
    """text_tokenizer entry points must strip \\u200b, \\u200c, \\u200d, \\ufeff cleanly before tokenizing."""
    dirty = "\u200bIranischer\u200c \u200dAngriff\ufeff"
    tokens = tok.build_word_list_internal(dirty)
    words = [t for t in tokens if t["is_word"]]
    assert [t["text"] for t in words] == ["Iranischer", "Angriff"]
    assert [t["lower_clean"] for t in words] == ["iranischer", "angriff"]

    assert tok.build_word_list("\ufeff\u200bHello\u200c \u200dWorld\u200b") == ["Hello", "World"]
    assert tok.build_orthographic_word_list(dirty) == ["Iranischer", "Angriff"]
    assert tok.split_camel_case("get\u200bHTTP\ufeffResponse") == ["get", "HTTP", "Response"]
    assert tok.decompose_identifier("\ufefffoo\u200b_bar\u200c") == ["foo", "bar"]
    assert tok.extract_identifier_subtokens("\u200bsnake\u200d_case\ufeff") == ["snake", "case"]


def test_detached_worker_launchers_require_kardenwort_python_no_sys_executable_fallback(
    tmp_path, monkeypatch
):
    """Detached worker launchers must fail fast if kardenwort_python is missing and never fall back to sys.executable."""
    popen_calls = []

    def fail_if_called(cmd, *args, **kwargs):
        popen_calls.append(list(cmd))
        raise AssertionError(f"subprocess.Popen must not be called when kardenwort_python is missing: {cmd}")

    monkeypatch.setattr(subprocess, "Popen", fail_if_called)

    tsv_path = tmp_path / "20261202050030-worker.de.tsv"
    tsv_path.write_text("WordSource\tWordDestination\nHaus\t\n", encoding="utf-8")

    # 1. run_headless_intellifiller_async
    with pytest.raises(desk.StructuredError) as exc1:
        desk.run_headless_intellifiller_async(
            tsv_path=tsv_path,
            prompt_name="de_default",
            config=configparser.ConfigParser(),
            resolved_paths={"results_dir": tmp_path},
            selected_rows=[0],
            zid="20261202050030",
        )
    assert exc1.value.error_code == desk.ErrorCode.CONFIGURATION_ERROR

    # 2. run_progressive_worker_async (offline TSV fallback)
    tsv_cfg = configparser.ConfigParser()
    tsv_cfg.read_dict({"storage": {"backend": "tsv"}})
    monkeypatch.setattr(desk, "require_progressive_endpoint", lambda cfg, paths: (_ for _ in ()).throw(ConnectionRefusedError("offline")))
    with pytest.raises(desk.StructuredError) as exc2:
        desk.run_progressive_worker_async(
            tsv_path=tsv_path,
            language="de",
            target_lang="ru",
            prompt_name="de_default",
            lemmas_provider="google",
            word_translations_empty="True",
            resolved_paths={"results_dir": tmp_path, "storage_backend": "tsv"},
            config=tsv_cfg,
        )
    assert exc2.value.error_code == desk.ErrorCode.CONFIGURATION_ERROR

    # Prepare minimal INI without kardenwort_python for cmd_reprocess and cmd_retext
    mapping = tmp_path / "mapping.ini"
    mapping.write_text("[fields]\nWordSource=\nWordDestination=\nWordSourceIPA=\nSentenceSource=\n", encoding="utf-8")
    (tmp_path / "config.ini").write_text("[settings]\ndefault_language=de\n", encoding="utf-8")
    desk_cfg = tmp_path / "desk-nopy.ini"
    desk_cfg.write_text(
        f"[environment]\nkardenwort_workspace={tmp_path}\n"
        f"[settings]\ndefault_language=de\nanki_mapping_file={mapping}\n"
        f"[storage]\nbackend=tsv\n"
        f"[project_structure]\ngenerated_results_dir={tmp_path}\n"
        f"[languages]\nde_prompt=de_default\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        f'{{"selected_row_ids": [0], "zid": "20261202050030", "tsv_path": "{tsv_path.as_posix()}"}}',
        encoding="utf-8",
    )
    ipa_tsv = tmp_path / "20261202050030-ipa.de.tsv"
    ipa_tsv.write_text("WordSource\tWordDestination\tWordSourceIPA\tSentenceSource\nHaus\tдом\t/haʊs/\tHaus.\n", encoding="utf-8")
    manifest.write_text(
        f'{{"selected_row_ids": [0], "zid": "20261202050030", "tsv_path": "{ipa_tsv.as_posix()}"}}',
        encoding="utf-8",
    )

    # 3. cmd_reprocess raises CONFIGURATION_ERROR before clearing WordSourceIPA or calling Popen
    with pytest.raises(desk.StructuredError) as exc3:
        desk.cmd_reprocess(SimpleNamespace(config=str(desk_cfg), selection_manifest=str(manifest), language="de", trace_id="t1"))
    assert exc3.value.error_code == desk.ErrorCode.CONFIGURATION_ERROR
    assert "/haʊs/" in ipa_tsv.read_text(encoding="utf-8")

    # 4. cmd_retext raises CONFIGURATION_ERROR before calling Popen
    with pytest.raises(desk.StructuredError) as exc4:
        desk.cmd_retext(SimpleNamespace(config=str(desk_cfg), selection_manifest=str(manifest), language="de", text_mode="single", trace_id="t2"))
    assert exc4.value.error_code == desk.ErrorCode.CONFIGURATION_ERROR
    assert popen_calls == []

    # 5. When kardenwort_python IS configured, Popen receives that exact interpreter
    launched = []
    custom_python = tmp_path / "spacy-env" / "python.exe"
    custom_python.parent.mkdir()
    custom_python.write_text("stub", encoding="utf-8")
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda cmd, *args, **kwargs: launched.append(list(cmd)) or SimpleNamespace(pid=123),
    )
    desk.run_headless_intellifiller_async(
        tsv_path=ipa_tsv,
        prompt_name="de_default",
        config=configparser.ConfigParser(),
        resolved_paths={"results_dir": tmp_path, "kardenwort_python": custom_python},
        selected_rows=[0],
        zid="20261202050030",
    )
    assert launched and launched[0][0] == str(custom_python)


def test_intellifiller_batch_size_defaults_cap_and_trailing_truncation_split_retry(tmp_path):
    """Unified safe batch cap (<=25) and recursive split-retry when LLM truncates trailing lemmas."""
    for cfg_name in ("config.ini", "config.ini.template"):
        parsed = configparser.ConfigParser(interpolation=None)
        parsed.read(ROOT_DIR / cfg_name, encoding="utf-8-sig")
        val = parsed.getint("settings", "intellifiller_batch_size")
        assert 1 <= val <= 25, f"{cfg_name} intellifiller_batch_size={val} exceeds safe cap 25"

    assert enrichment.DEFAULT_INTELLIFILLER_BATCH_SIZE == 25
    assert enrichment.MAX_INTELLIFILLER_BATCH_SIZE == 25
    assert enrichment.resolve_intellifiller_batch_size(None) == 25
    high_cfg = configparser.ConfigParser()
    high_cfg.read_dict({"settings": {"intellifiller_batch_size": "120"}, "services": {"intellifiller_server_url": "http://127.0.0.1:1"}})
    assert enrichment.resolve_intellifiller_batch_size(high_cfg) == 25
    low_cfg = configparser.ConfigParser()
    low_cfg.read_dict({"settings": {"intellifiller_batch_size": "10"}})
    assert enrichment.resolve_intellifiller_batch_size(low_cfg) == 10
    zero_cfg = configparser.ConfigParser()
    zero_cfg.read_dict({"settings": {"intellifiller_batch_size": "0"}})
    assert enrichment.resolve_intellifiller_batch_size(zero_cfg) == 1

    # Chunking: 60 rows with configured 120 splits into [25, 25, 10]
    seen_chunks = []

    def chunk_query(rows, **kwargs):
        seen_chunks.append([r["row_id"] for r in rows])
        return {
            "status": "success",
            "enriched_rows": [
                {"row_id": r["row_id"], "WordDestination": f"t_{r['WordSource']}"}
                for r in rows
            ],
        }

    sixty_rows = [{"row_id": i, "WordSource": f"w{i}"} for i in range(60)]
    patches = enrichment.request_batch(sixty_rows, "p", "de", high_cfg, chunk_query)
    assert [len(c) for c in seen_chunks] == [25, 25, 10]
    assert len(patches) == 60

    # Trailing-lemma truncation split-retry: 5 rows -> every call >=3 truncates after 2 rows
    trunc_calls = []

    def truncating_query(rows, **kwargs):
        ids = [r["row_id"] for r in rows]
        trunc_calls.append(ids)
        returned = rows[:2] if len(rows) > 2 else rows
        return {
            "status": "success",
            "enriched_rows": [
                {"row_id": r["row_id"], "WordDestination": f"trans_{r['WordSource']}"}
                for r in returned
            ],
        }

    five_rows = [{"row_id": i, "WordSource": f"lemma{i}"} for i in range(5)]
    recovered = enrichment.request_batch(five_rows, "p", "de", high_cfg, truncating_query)
    assert trunc_calls[0] == [0, 1, 2, 3, 4]
    assert len(trunc_calls) >= 3
    assert set(recovered.keys()) == {0, 1, 2, 3, 4}
    assert recovered[4]["WordDestination"] == "trans_lemma4"

    # End-to-end SqliteStorageAdapter.enrich_session_intellifiller with trailing truncation
    cfg, paths, _ = owned_configuration(tmp_path, "", "sqlite")
    mapping = tmp_path / "mapping.ini"
    mapping.write_text(
        "[fields]\nTokenOrder=\nWordSource=\nWordDestination=\nSentenceSourceIndex=\nSentenceSource=\n"
        "[desk_columns]\nWordSource=lemma\nWordDestination=word_translation\n"
        "SentenceSourceIndex=sentence_index\nSentenceSource=sentence\n",
        encoding="utf-8",
    )
    cfg.set("settings", "anki_mapping_file", str(mapping))
    cfg.set("settings", "intellifiller_batch_size", "5")
    paths["anki_mapping_file"] = mapping
    adapter = desk.SqliteStorageAdapter(cfg, paths)
    sess_zid = "20261202050040"
    adapter.save_session(
        session_zid=sess_zid,
        slug="truncation-retry",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Eins zwei drei vier.",
        sentences=[{"sentence_index": 1, "sentence_source": "Eins zwei drei vier.", "sentence_destination": "Один два три четыре."}],
        words=[
            {"sentence_index": 1, "token_order": i, "quotation": w, "lemma": w, "word_destination": ""}
            for i, w in enumerate(["Eins", "zwei", "drei", "vier"])
        ],
        working_tsv_path=None,
        zid=sess_zid,
    )
    e2e_calls = []

    def e2e_truncating_server(rows):
        e2e_calls.append([r["row_id"] for r in rows])
        kept = rows[:2] if len(rows) > 2 else rows
        return [{"row_id": r["row_id"], "WordDestination": "ok_" + r["WordSource"]} for r in kept]

    with enrichment_engine(cfg, response=e2e_truncating_server) as engine:
        engine.release.set()
        assert adapter.enrich_session_intellifiller(sess_zid, "de_default", reprocess=True) is True
    assert len(e2e_calls) >= 2
    assert [w["word_destination"] for w in adapter.db.get_words_by_session(sess_zid)] == [
        "ok_Eins", "ok_zwei", "ok_drei", "ok_vier"
    ]

    # End-to-end _run_headless_intellifiller_impl TSV HTTP path with trailing truncation
    tsv_trunc = tmp_path / "20261202050041-headless-trunc.de.tsv"
    desk.save_tsv_rows_safely(
        tsv_trunc,
        ["# language=de"],
        ["TokenOrder", "WordSource", "WordDestination", "SentenceSourceIndex"],
        [[str(i), w, "", "1"] for i, w in enumerate(["Eins", "zwei", "drei", "vier"])],
    )
    e2e_calls.clear()
    with enrichment_engine(cfg, response=e2e_truncating_server) as engine:
        engine.release.set()
        produced = {}
        assert desk._run_headless_intellifiller_impl(
            tsv_trunc, "de_default", cfg, paths, selected_rows=[0, 1, 2, 3],
            reprocess=True, zid="20261202050041", produced_fields=produced,
        ) is True
    assert len(e2e_calls) >= 2
    _, res_hdrs, res_rows = desk.load_tsv_rows(tsv_trunc)
    assert [r[res_hdrs.index("WordDestination")] for r in res_rows] == [
        "ok_Eins", "ok_zwei", "ok_drei", "ok_vier"
    ]
    assert set(produced.keys()) == {0, 1, 2, 3}

    # Non-trailing missing row (prefix dropped) must still be rejected immediately
    def non_trailing_drop(rows, **kwargs):
        return {
            "status": "success",
            "enriched_rows": [
                {"row_id": r["row_id"], "WordDestination": f"t_{r['WordSource']}"}
                for r in rows[1:]
            ],
        }

    with pytest.raises(reword.InvalidRewordTarget, match="Provider changed the requested row batch"):
        enrichment.request_batch(five_rows, "p", "de", high_cfg, non_trailing_drop)

    # Single-row empty response must still reject immediately
    with pytest.raises(reword.InvalidRewordTarget, match="Provider changed the requested row batch"):
        enrichment.request_batch([{"row_id": 0, "WordSource": "Haus"}], "p", "de", high_cfg, lambda rows, **kw: {"status": "success", "enriched_rows": []})
