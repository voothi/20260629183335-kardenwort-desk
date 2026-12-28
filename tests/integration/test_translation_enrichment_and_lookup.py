"""Canonical integration suite for translation failover, circuit breakers, enrichment, and lookup.

Covers UC-05, UC-06, and UC-11 over real loopback HTTP Digital Twins (`tests/fixtures/sidecar_twins.py`)
and real isolated SQLite databases with zero DB mocks and zero sleeps.
"""
from __future__ import annotations

import configparser
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace
from typing import Any

import pytest

from kardenwort_db import KardenwortDB
import kardenwort_desk as desk
from kardenwort_desk import SqliteStorageAdapter, TranslationException
import kardenwort_enrichment as enrichment
import kardenwort_reword as reword
from tests.fixtures.sidecar_twins import (
    digital_twin_suite,
    intellifiller_twin,
    translation_twin,
)


ROOT_DIR = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = ROOT_DIR / "schemas" / "migrations"

LOOKUP_MAPPING = (
    "[fields]\n"
    "TokenOrder\n"
    "SentenceSourceIndex\n"
    "SentenceSource\n"
    "SentenceDestination\n"
    "Quotation\n"
    "WordSource\n"
    "WordSourceInflectedForm\n"
    "WordDestination\n"
    "WordSourceMorphologyAI\n"
    "WordSourceIPA\n"
    "WordSourcePOS\n"
    "WordSourceGender\n"
    "DeskSelected\n\n"
    "[desk_columns]\n"
    "Quotation=quotation\n"
    "WordSource=lemma\n"
    "WordSourceInflectedForm=inflected\n"
    "SentenceSourceIndex=sentence_index\n"
    "SentenceSource=sentence_source\n"
    "SentenceDestination=sentence_destination\n"
    "WordDestination=word_translation\n"
    "WordSourceMorphologyAI=morphology\n"
    "WordSourceIPA=ipa\n"
    "WordSourcePOS=pos\n"
    "WordSourceGender=gender\n"
    "DeskSelected=selected\n"
)


def _write_deepl_credentials(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    settings_path = tmp_path / "deepl-settings.ini"
    secrets_path = tmp_path / "secrets.ini"
    settings_path.write_text("[Security]\nSecretsPath=secrets.ini\n", encoding="utf-8")
    secrets_path.write_text("[DeepL]\nKey=dGVzdC1rZXk=\n", encoding="utf-8")
    return settings_path


def _make_translation_config(
    tmp_path: Path,
    *,
    translation_url: str,
    text_chain: str = "google, deepl, argos",
    lemma_chain: str = "deepl, google, argos",
    strategy: str = "chain",
    check_ips: str = "8.8.8.8",
    cooldown_seconds: str = "60.0",
) -> tuple[configparser.ConfigParser, dict[str, Any]]:
    deepl_settings = _write_deepl_credentials(tmp_path)
    db_path = tmp_path / "translation_test.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(exist_ok=True)
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "storage": {"backend": "sqlite", "sqlite_db_path": str(db_path)},
            "services": {"translation_server_url": translation_url},
            "pipeline": {
                "text_provider_chain": text_chain,
                "lemma_provider_chain": lemma_chain,
                "failover_strategy": strategy,
                "fast_connectivity_check_ips": check_ips,
                "provider_cooldown_seconds": cooldown_seconds,
                "provider_call_timeout": "5.0",
            },
            "environment": {"deepl_settings_file": str(deepl_settings)},
            "timeouts": {"translation_timeout": "5"},
        }
    )
    resolved_paths: dict[str, Any] = {
        "base_dir": tmp_path,
        "results_dir": results_dir,
        "sqlite_db_path": db_path,
        "deepl_settings_file": deepl_settings,
    }
    return cfg, resolved_paths


def _make_sqlite_lookup_env(
    tmp_path: Path,
    *,
    translation_url: str = "",
    intellifiller_url: str = "",
) -> tuple[configparser.ConfigParser, dict[str, Any], SqliteStorageAdapter]:
    db_path = tmp_path / "lookup.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(exist_ok=True)
    kw_ws = tmp_path / "kw_ws"
    kw_ws.mkdir(exist_ok=True)
    (kw_ws / "config.ini").write_text("[settings]\ndefault_language = de\n", encoding="utf-8")

    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(LOOKUP_MAPPING, encoding="utf-8")
    deepl_settings = _write_deepl_credentials(tmp_path)

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(db_path),
                "cache_ttl_seconds": "86400",
            },
            "settings": {
                "default_language": "de",
                "default_target_language": "ru",
                "anki_mapping_file": str(mapping_path),
                "lookup_ttl_seconds": "300",
            },
            "pipeline": {
                "text_provider_chain": "google",
                "lemma_provider_chain": "google",
                "lemma_base_provider": "google",
                "failover_strategy": "strict",
                "fast_connectivity_check_ips": "",
            },
            "languages": {
                "de_prompt": "de_default",
                "en_prompt": "en_default",
            },
            "services": {
                "translation_server_url": translation_url,
                "intellifiller_server_url": intellifiller_url,
            },
            "environment": {"deepl_settings_file": str(deepl_settings)},
            "timeouts": {
                "translation_timeout": "5",
                "intellifiller_timeout": "5",
            },
        }
    )
    resolved_paths: dict[str, Any] = {
        "base_dir": tmp_path,
        "results_dir": results_dir,
        "sqlite_db_path": db_path,
        "anki_mapping_file": mapping_path,
        "kardenwort_workspace": kw_ws,
        "deepl_settings_file": deepl_settings,
    }
    adapter = SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_path)
    return cfg, resolved_paths, adapter


# =============================================================================
# 1. Orthogonal Text vs Lemma Provider Chains & Failover Strategies
# =============================================================================

def test_orthogonal_text_and_lemma_chains_single_owner_failover_via_twin(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(desk, "is_network_online_multi", lambda *a, **kw: True)
    with translation_twin(semicolon_split=True) as twin:
        cfg, paths = _make_translation_config(
            tmp_path,
            translation_url=twin.url,
            text_chain="google, deepl, argos",
            lemma_chain="deepl, google, argos",
            strategy="chain",
        )
        text_chain, text_strat = desk.resolve_provider_chain(cfg, "text")
        lemma_chain, lemma_strat = desk.resolve_provider_chain(cfg, "lemma")
        assert text_chain == ["google", "deepl", "argos"] and text_strat == "chain"
        assert lemma_chain == ["deepl", "google", "argos"] and lemma_strat == "chain"

        # Text chain: google 429 -> deepl succeeds without revisiting google
        twin.set_provider_mode("google", "429")
        res_text = desk.translate_text("Guten Morgen.", "de", "ru", cfg, paths, task_type="text")
        assert str(res_text) == "deepl: Guten Morgen."
        assert [p for p, *_ in twin.provider_calls] == ["google", "deepl"]

        # Text chain with both google (429) and deepl (quota) -> reaches argos once
        desk.clear_provider_cooldowns(config=cfg, resolved_paths=paths)
        twin.provider_calls.clear()
        twin.set_provider_mode("deepl", "quota")
        res_argos = desk.translate_text("Gute Nacht.", "de", "ru", cfg, paths, task_type="text")
        assert str(res_argos) == "argos: Gute Nacht."
        assert [p for p, *_ in twin.provider_calls] == ["google", "deepl", "argos"]

        # Lemma chain starts at deepl -> fails over to google (now ok) without calling argos
        desk.clear_provider_cooldowns(config=cfg, resolved_paths=paths)
        twin.provider_calls.clear()
        twin.set_provider_mode("google", "ok")
        twin.set_provider_mode("deepl", "429")
        lemma_res = desk.translate_lemmas_fast_path(["Haus", "Baum"], "de", "ru", cfg, paths, "deepl")
        assert str(lemma_res["Haus"]) == "google: Haus"
        assert str(lemma_res["Baum"]) == "google: Baum"
        called_providers = [p for p, *_ in twin.provider_calls]
        assert called_providers[0] == "deepl"
        assert "google" in called_providers
        assert "argos" not in called_providers


def test_strict_and_offline_fallback_policies_never_silently_jump_to_argos_online(tmp_path: Path, monkeypatch):
    with translation_twin() as twin:
        # 1. strict mode stays on google and never calls deepl/argos on 429 or 503
        cfg_strict, paths_strict = _make_translation_config(
            tmp_path / "strict",
            translation_url=twin.url,
            text_chain="google, deepl, argos",
            strategy="strict",
        )
        (tmp_path / "strict").mkdir(exist_ok=True)
        for fault in ("429", "503"):
            desk.clear_provider_cooldowns(config=cfg_strict, resolved_paths=paths_strict)
            twin.provider_calls.clear()
            twin.set_provider_mode("google", fault)
            with pytest.raises(TranslationException):
                desk.translate_text("Hallo.", "de", "ru", cfg_strict, paths_strict, task_type="text")
            assert [p for p, *_ in twin.provider_calls] == ["google"]

        # 2. offline_fallback while ONLINE: 429/503 must NOT silently invoke argos
        cfg_off, paths_off = _make_translation_config(
            tmp_path / "offline_fb",
            translation_url=twin.url,
            text_chain="google, argos",
            strategy="offline_fallback",
        )
        (tmp_path / "offline_fb").mkdir(exist_ok=True)
        monkeypatch.setattr(desk, "is_network_online_multi", lambda *a, **kw: True)
        for fault in ("429", "503"):
            desk.clear_provider_cooldowns(config=cfg_off, resolved_paths=paths_off)
            twin.provider_calls.clear()
            twin.set_provider_mode("google", fault)
            with pytest.raises(TranslationException):
                desk.translate_text("Hallo.", "de", "ru", cfg_off, paths_off, task_type="text")
            assert "argos" not in [p for p, *_ in twin.provider_calls]

        # 3. offline_fallback while CONFIRMED OFFLINE: routes cleanly to argos
        desk.clear_provider_cooldowns(config=cfg_off, resolved_paths=paths_off)
        twin.provider_calls.clear()
        monkeypatch.setattr(desk, "is_network_online_multi", lambda *a, **kw: False)
        res_offline = desk.translate_text("Hallo.", "de", "ru", cfg_off, paths_off, task_type="text")
        assert str(res_offline) == "argos: Hallo."
        assert [p for p, *_ in twin.provider_calls] == ["argos"]


# =============================================================================
# 2. Task-Scoped 429 Circuit Breaker & Offline Port 59999 Fast-Fail
# =============================================================================

def test_task_scoped_cooldown_isolation_clock_expiry_and_offline_port_fast_fail(tmp_path: Path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(
        desk,
        "time",
        SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic, perf_counter=time.perf_counter),
    )
    monkeypatch.setattr(desk, "is_network_online_multi", lambda *a, **kw: True)

    with translation_twin() as twin:
        cfg, paths = _make_translation_config(
            tmp_path,
            translation_url=twin.url,
            text_chain="google, deepl",
            lemma_chain="google, deepl",
            strategy="chain",
        )
        desk.clear_provider_cooldowns(config=cfg, resolved_paths=paths)

        # Cooling text:google does NOT cool lemma:google
        desk.record_provider_failover("google", duration=60.0, config=cfg, resolved_paths=paths, task_type="text")
        assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths, task_type="text") is True
        assert desk.get_provider_cooldown_remaining("google", config=cfg, resolved_paths=paths, task_type="text") > 0
        assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths, task_type="lemma") is False

        # Subsequent text call skips google -> deepl; lemma call still hits google
        res_text = desk.translate_text("Text.", "de", "ru", cfg, paths, task_type="text")
        assert str(res_text) == "deepl: Text."
        res_lemma = desk.translate_text("Haus", "de", "ru", cfg, paths, task_type="lemma")
        assert str(res_lemma) == "google: Haus"
        assert [p for p, *_ in twin.provider_calls] == ["deepl", "google"]

        # Symmetric check: advance clock past text cooldown, cool lemma:google only
        clock[0] += 65.0
        assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths, task_type="text") is False

        desk.record_provider_failover("google", duration=30.0, config=cfg, resolved_paths=paths, task_type="lemma")
        assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths, task_type="lemma") is True
        assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths, task_type="text") is False

        clock[0] += 35.0
        assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths, task_type="lemma") is False

    # Offline port 59999 fast-fail returns None cleanly for all three sidecar query functions
    offline_url = "http://127.0.0.1:59999"
    assert desk.query_spacy_server("Haus", server_url=offline_url, connect_timeout=0.1, timeout=0.2) is None
    assert (
        desk.query_translation_server(
            "Haus", "de", "ru", server_url=offline_url, connect_timeout=0.1, timeout=0.2
        )
        is None
    )
    assert (
        desk.query_intellifiller_server(
            [{"row_id": 0, "WordSource": "Haus"}],
            prompt="de_default",
            server_url=offline_url,
            connect_timeout=0.1,
            timeout=0.2,
        )
        is None
    )


# =============================================================================
# 3. WordFill Corpus Scoping & Failure Healing
# =============================================================================

def test_wordfill_target_language_isolation_and_failure_marker_healing(tmp_path: Path):
    db = KardenwortDB(db_path=tmp_path / "wordfill.db", migrations_dir=MIGRATIONS_DIR)
    db.run_migrations()

    for zid, tgt, trans in (
        ("20261214120001", "en", "house"),
        ("20261214120002", "ru", "dom"),
    ):
        db.save_session_bundle(
            session={
                "zid": zid,
                "slug": f"haus-{tgt}",
                "source_language": "de",
                "target_language": tgt,
                "source_raw_text": "Das Haus.",
            },
            sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Das Haus."}],
            words=[
                {
                    "session_zid": zid,
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Haus",
                    "lemma": "Haus",
                    "word_destination": trans,
                }
            ],
        )

    ru_candidates = db.find_wordfill_candidates("Haus", language="de", target_language="ru")
    assert [c["word_destination"] for c in ru_candidates] == ["dom"]
    en_candidates = db.find_wordfill_candidates("Haus", language="de", target_language="en")
    assert [c["word_destination"] for c in en_candidates] == ["house"]

    headers = ["WordSource", "WordDestination"]
    rows = [
        ["Haus", "[FAILED]"],
        ["Haus", "HTTP 429 Too Many Requests"],
        ["Haus", "[Translation Error: timeout]"],
        ["Haus", '<span class="skeleton-loader"></span>'],
        ["Haus", "existing-valid-translation"],
    ]
    desk.apply_wordfill_to_rows(rows, headers, {"WordSource": "Haus", "WordDestination": "dom"})
    assert [r[1] for r in rows] == ["dom", "dom", "dom", "dom", "existing-valid-translation"]


# =============================================================================
# 4. run_lookup_flow SQLite IntelliFiller Single-Save Provenance Preservation
# =============================================================================

def test_run_lookup_flow_sqlite_intellifiller_single_save_and_provenance(tmp_path: Path, monkeypatch):
    def _enrich_rows(rows: list[dict[str, Any]], payload: dict[str, Any]) -> list[dict[str, Any]]:
        _ = payload
        return [
            {
                "row_id": r.get("row_id", 0),
                "WordDestination": "zdanie (AI)",
                "WordSourceMorphologyAI": "das Haus, die Haeuser",
                "WordSourceIPA": "/haʊs/",
            }
            for r in rows
        ]

    with digital_twin_suite(
        translation_kwargs={"semicolon_split": True},
        intellifiller_kwargs={"enrich_fn": _enrich_rows},
    ) as twins:
        cfg, resolved_paths, adapter = _make_sqlite_lookup_env(
            tmp_path,
            translation_url=twins.translation_url,
            intellifiller_url=twins.intellifiller_url,
        )
        zid = "20261214121001"

        # Seed initial extracted session as prepare_lookup_tsv produces in SQLite mode
        adapter.db.save_session_bundle(
            session={
                "zid": zid,
                "slug": "das-haus-ist-gross",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "Das Haus ist gross.",
            },
            sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Das Haus ist gross."}],
            words=[
                {
                    "session_zid": zid,
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Haus",
                    "inflected_form": "Haus",
                    "lemma": "Haus",
                    "pos": "NOUN",
                    "gender": "n",
                }
            ],
        )

        # Attach real SQLite audit trigger to count save_session commits without mocking any DB class
        with adapter.db.get_connection() as conn:
            conn.execute("CREATE TABLE _audit_session_saves (id INTEGER PRIMARY KEY AUTOINCREMENT, zid TEXT)")
            conn.execute(
                "CREATE TRIGGER trg_audit_session_save AFTER UPDATE ON sessions "
                "BEGIN INSERT INTO _audit_session_saves(zid) VALUES (NEW.zid); END;"
            )

        # Single external substitution: prepare_lookup_tsv returns the pre-seeded session ZID
        monkeypatch.setattr(desk, "prepare_lookup_tsv", lambda *a, **kw: zid)

        result = desk.run_lookup_flow(
            text="Das Haus ist gross.",
            language="de",
            target_lang="ru",
            fmt="plain",
            config=cfg,
            resolved_paths=resolved_paths,
            goldendict={"lookup_ttl_seconds": 0, "run_intellifiller": True},
            zid=zid,
            text_mode="single",
            wordfill_cfg={"enabled": False},
            no_checksum_lookup=True,
        )

        with adapter.db.get_connection(read_only=True) as conn:
            save_count = conn.execute("SELECT COUNT(*) FROM _audit_session_saves WHERE zid = ?", (zid,)).fetchone()[0]
        assert save_count == 1, f"Expected save_session once, observed {save_count}"
        assert len(twins.intellifiller.requests) >= 1

        words = adapter.db.get_words_by_session(zid)
        assert len(words) == 1
        assert words[0]["word_destination"] == "zdanie (AI)"
        assert words[0]["morphology"] == "das Haus, die Haeuser"
        assert words[0]["ipa"] == "/haʊs/"
        assert words[0]["word_provenance"] == "live:intellifiller"

        _, res_headers, res_rows, res_sent_trans = result
        assert res_rows[0][res_headers.index("WordDestination")] == "zdanie (AI)"
        assert "Das Haus ist gross." in res_sent_trans
        assert result.working_tsv_path == zid
        assert result.text_provenance == "live:google"


# =============================================================================
# 5. _run_headless_intellifiller_impl (HTTP Twin + CLI --api-key Redaction)
# =============================================================================

def test_headless_intellifiller_http_twin_non_noun_gender_and_truncated_chunk_retry(tmp_path: Path):
    tsv_path = tmp_path / "20261214122001-batch.de.tsv"
    tsv_path.write_text(
        "TokenOrder\tSentenceSourceIndex\tQuotation\tWordSource\tWordSourcePOS\t"
        "WordSourceGender\tWordDestination\tWordSourceIPA\n"
        "0\t1\tHaus\tHaus\tNOUN\t\t\t\n"
        "1\t1\tlaufen\tlaufen\tVERB\t\t\t\n"
        "2\t1\tBaum\tBaum\tNOUN\t\t\t\n",
        encoding="utf-8",
    )
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(LOOKUP_MAPPING, encoding="utf-8")

    call_counter = [0]

    def _enrich_with_truncation(rows: list[dict[str, Any]], payload: dict[str, Any]) -> list[dict[str, Any]]:
        _ = payload
        call_counter[0] += 1
        # First call returns only the first 2 rows (simulating truncated batch), forcing tail retry for row 2
        subset = rows[:2] if call_counter[0] == 1 and len(rows) == 3 else rows
        gender_by_word = {"Haus": "Masculine", "laufen": "none", "Baum": "Feminine"}
        out = []
        for r in subset:
            word = str(r.get("WordSource") or "")
            out.append(
                {
                    "row_id": r.get("row_id", 0),
                    "WordDestination": f"ai_{word}",
                    "WordSourceIPA": f"/{word}/",
                    "WordSourceGender": gender_by_word[word],
                }
            )
        return out

    with intellifiller_twin(enrich_fn=_enrich_with_truncation) as twin:
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read_dict(
            {
                "services": {"intellifiller_server_url": twin.url},
                "intellifiller": {"batch_size": "10"},
                "timeouts": {"intellifiller_timeout": "5"},
            }
        )
        resolved_paths = {"anki_mapping_file": mapping_path, "base_dir": tmp_path}
        ok = desk._run_headless_intellifiller_impl(
            tsv_path,
            prompt_name="de_default",
            config=cfg,
            resolved_paths=resolved_paths,
            reprocess=True,
            language="de",
        )
        assert ok is True
        assert call_counter[0] == 2

    _, headers, rows = desk.load_tsv_rows(tsv_path)
    dest_idx = headers.index("WordDestination")
    gender_idx = headers.index("WordSourceGender")
    assert [r[dest_idx] for r in rows] == ["ai_Haus", "ai_laufen", "ai_Baum"]
    assert [r[gender_idx] for r in rows] == ["m", "", "f"]


def test_headless_intellifiller_cli_timeout_and_helper_redact_api_key(tmp_path: Path, monkeypatch):
    # Direct redaction helper verification (both space-separated and '=' forms)
    redacted = desk._redact_cli_secret_args(
        ["python", "cli.py", "--api-key", "sk-secret-1", "--api-key=sk-secret-2", "--other", "ok"]
    )
    assert "sk-secret-1" not in " ".join(redacted)
    assert "sk-secret-2" not in " ".join(redacted)
    assert redacted.count("[redacted]") >= 1
    assert "--api-key=[redacted]" in redacted or "[redacted]" in redacted

    tsv_path = tmp_path / "20261214122002-timeout.de.tsv"
    tsv_path.write_text(
        "TokenOrder\tSentenceSourceIndex\tWordSource\tWordDestination\n0\t1\tHaus\t\n",
        encoding="utf-8",
    )
    fake_script = tmp_path / "headless_entrypoint.py"
    fake_script.write_text("# stub\n", encoding="utf-8")

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "intellifiller": {
                "model": "gpt-4o-mini",
                "base_url": "http://127.0.0.1:11434/v1",
                "api_key": "sk-super-secret-xyz",
            },
            "timeouts": {"intellifiller_timeout": "5"},
        }
    )
    resolved_paths = {"intellifiller_headless": fake_script, "kardenwort_python": Path("python")}

    def _timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 5))

    monkeypatch.setattr(subprocess, "run", _timeout_run)

    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        desk._run_headless_intellifiller_impl(
            tsv_path,
            prompt_name="de_default",
            config=cfg,
            resolved_paths=resolved_paths,
            reprocess=True,
            language="de",
        )

    exc = exc_info.value
    assert "[redacted]" in str(exc).lower()
    assert "sk-super-secret-xyz" not in str(exc)
    assert "sk-super-secret-xyz" not in repr(exc.cmd)
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True


# =============================================================================
# 6. GoldenDict Lookup Cache Guards
# =============================================================================

def test_goldendict_cache_and_strategy_reject_blank_target_failures_and_empty_contextual(tmp_path: Path):
    _, _, adapter = _make_sqlite_lookup_env(tmp_path)
    db = adapter.db

    now_utc = datetime.now(timezone.utc)
    z_valid = "20261214123000"
    db.save_session_bundle(
        session={
            "zid": z_valid,
            "slug": "cat-sat",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "The cat sat.",
            "created_at": (now_utc - timedelta(seconds=120)).isoformat(),
        },
        sentences=[
            {
                "session_zid": z_valid,
                "sentence_index": 1,
                "sentence_source": "The cat sat.",
                "sentence_destination": "Kot sel.",
            }
        ],
        words=[{"session_zid": z_valid, "sentence_index": 1, "token_order": 0, "quotation": "cat", "lemma": "cat"}],
    )

    # 60 newer failed sessions (> exact_cap of 50) on the same sentence, all inside TTL
    for idx in range(1, 61):
        fzid = f"20261214123{idx:03d}"
        if idx % 3 == 0:
            marker = "[FAILED]"
        elif idx % 3 == 1:
            marker = "HTTP 429 Too Many Requests"
        else:
            marker = "[Translation Error: timeout]"
        db.save_session_bundle(
            session={
                "zid": fzid,
                "slug": "cat-sat",
                "source_language": "en",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "The cat sat.",
                "created_at": (now_utc - timedelta(seconds=61 - idx)).isoformat(),
            },
            sentences=[
                {
                    "session_zid": fzid,
                    "sentence_index": 1,
                    "sentence_source": "The cat sat.",
                    "sentence_destination": marker,
                }
            ],
            words=[],
        )

    # Blank target_language session + punctuation-only rows normalizing to ""
    db.save_session_bundle(
        session={
            "zid": "20261214123901",
            "slug": "blank-target",
            "source_language": "en",
            "target_language": "",
            "text_mode": "single",
            "source_raw_text": "Blank target text.",
        },
        sentences=[
            {
                "session_zid": "20261214123901",
                "sentence_index": 1,
                "sentence_source": "Blank target text.",
                "sentence_destination": "Perevod.",
            }
        ],
        words=[],
    )
    for p_idx, punct in enumerate(("...", "???"), start=2):
        pzid = f"2026121412390{p_idx}"
        db.save_session_bundle(
            session={
                "zid": pzid,
                "slug": f"punct-{p_idx}",
                "source_language": "en",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": punct,
            },
            sentences=[
                {
                    "session_zid": pzid,
                    "sentence_index": 1,
                    "sentence_source": punct,
                    "sentence_destination": "Punctuation.",
                }
            ],
            words=[],
        )

    # Reject blank target_language inputs on both get_cached_session and find_sentence_by_strategy
    for blank in ("", "   "):
        assert (
            adapter.get_cached_session(
                "cat-sat", "en", 86400, source_raw_text="The cat sat.", target_language=blank, text_mode="single"
            )
            is None
        )
        assert db.find_sentence_by_strategy("The cat sat.", language="en", target_language=blank) == []

    assert (
        adapter.get_cached_session(
            "blank-target", "en", 86400, source_raw_text="Blank target text.", text_mode="single"
        )
        is None
    )

    # Scans past 60 newer stored-failure rows and returns oldest valid match
    cached_hit = adapter.get_cached_session(
        "cat-sat", "en", 86400, source_raw_text="The cat sat.", target_language="ru", text_mode="single"
    )
    assert cached_hit is not None and cached_hit["session"]["zid"] == z_valid

    strat_hits = db.find_sentence_by_strategy(
        "The cat sat.",
        language="en",
        target_language="ru",
        strategy="checksum",
        allow_fallback=False,
        limit=1,
    )
    assert len(strat_hits) == 1
    assert strat_hits[0]["session_zid"] == z_valid
    assert strat_hits[0]["sentence_destination"] == "Kot sel."

    # Contextual mode never matches punctuation-only rows normalizing to ""
    assert (
        adapter.get_cached_session(
            "unrelated",
            "en",
            86400,
            source_raw_text="Completely unrelated query.",
            target_language="ru",
            text_mode="single",
            sentence_match_strategy="contextual",
        )
        is None
    )
    assert (
        db.find_sentence_by_strategy(
            "Completely unrelated query.",
            language="en",
            target_language="ru",
            strategy="contextual",
            limit=5,
        )
        == []
    )


# =============================================================================
# 6. Translation Batch-Size Fail-Fast & Active-Provider JSON Diagnostics
# =============================================================================

def test_translate_lemmas_fast_path_fails_fast_on_invalid_lemma_batch_size(tmp_path: Path):
    with translation_twin(semicolon_split=True) as twin:
        cfg, resolved_paths = _make_translation_config(
            tmp_path,
            translation_url=twin.url,
            lemma_chain="google",
            strategy="strict",
            check_ips="",
        )
        if not cfg.has_section("translation"):
            cfg.add_section("translation")

        for bad_val in ("not-an-int", "3.5", "", "-1", "-3", "-0"):
            cfg.set("translation", "lemma_batch_size", bad_val)
            with pytest.raises(ValueError, match=r"lemma_batch_size"):
                desk.translate_lemmas_fast_path(["Haus"], "de", "ru", cfg, resolved_paths, "google")

        cfg.set("translation", "lemma_batch_size", "0")
        res = desk.translate_lemmas_fast_path(["Haus"], "de", "ru", cfg, resolved_paths, "google")
        assert "Haus" in res and res["Haus"]

        assert desk._parse_lemma_batch_size(configparser.ConfigParser(interpolation=None)) == 15


def test_translate_lemmas_fast_path_skips_network_probe_when_argos_is_active(tmp_path: Path, monkeypatch):
    """Step 7.5 Task 2.3: Active argos under offline_fallback never calls is_network_online_multi on failure."""
    cfg, resolved_paths = _make_translation_config(
        tmp_path,
        translation_url="http://127.0.0.1:9",
        lemma_chain="argos",
        strategy="offline_fallback",
        check_ips="8.8.8.8, 1.1.1.1",
    )
    probe_calls = []

    def _spy_probe(*args, **kwargs):
        probe_calls.append((args, kwargs))
        return False

    def _fail_translate(*args, **kwargs):
        raise ConnectionError("simulated argos failure")

    monkeypatch.setattr(desk, "is_network_online_multi", _spy_probe)
    monkeypatch.setattr(desk, "translate_text", _fail_translate)

    res = desk.translate_lemmas_fast_path(["Haus", "Baum"], "de", "ru", cfg, resolved_paths, "argos")
    assert res == {"Haus": "", "Baum": ""}
    assert probe_calls == []


def test_active_provider_json_io_and_corruption_log_warnings(tmp_path: Path, caplog):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict({"storage": {"backend": "tsv"}})
    zid_write = "20261215190101"
    zid_read = "20261215190102"
    try:
        blocked = tmp_path / "blocked_results"
        blocked.write_text("file", encoding="utf-8")
        bad_paths = {"results_dir": blocked, "base_dir": tmp_path, "storage_backend": "tsv"}
        with caplog.at_level(logging.WARNING, logger="kardenwort_desk"):
            desk.record_session_active_provider(zid_write, "text", "google", config=cfg, resolved_paths=bad_paths)

        write_warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(zid_write in msg for msg in write_warnings), write_warnings

        caplog.clear()
        res_dir = tmp_path / "results"
        res_dir.mkdir()
        (res_dir / f"{zid_read}.active_provider.json").write_text("{corrupt json", encoding="utf-8")
        desk._active_session_providers.pop(zid_read, None)
        read_paths = {"results_dir": res_dir, "base_dir": tmp_path, "storage_backend": "tsv"}
        with caplog.at_level(logging.WARNING, logger="kardenwort_desk"):
            got = desk.get_session_active_providers(zid_read, config=cfg, resolved_paths=read_paths)

        assert got == {}
        read_warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any(zid_read in msg for msg in read_warnings), read_warnings
    finally:
        desk._active_session_providers.pop(zid_write, None)
        desk._active_session_providers.pop(zid_read, None)


# =============================================================================
# 7. Ported 50f4d9a Regressions & Digital Twin Wire Fidelity (Step 7.5 Task 5.3)
# =============================================================================


def _make_full_pipeline_env(
    tmp_path: Path,
    *,
    translation_url: str,
    spacy_url: str = "",
) -> tuple[configparser.ConfigParser, dict[str, Any], SqliteStorageAdapter]:
    db_path = tmp_path / "ported_50f4d9a.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    cfg, paths, _, _ = desk.load_config(ROOT_DIR / "config.ini")
    if cfg.has_section("services") and cfg.has_option("services", "spacy_server_url"):
        cfg.remove_option("services", "spacy_server_url")
    services_dict = {"translation_server_url": translation_url}
    if spacy_url:
        services_dict["spacy_server_url"] = spacy_url
    cfg.read_dict(
        {
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(db_path),
                "cache_ttl_seconds": "0",
            },
            "project_structure": {"generated_results_dir": str(results_dir)},
            "services": services_dict,
            "pipeline": {
                "text_provider_chain": "google",
                "lemma_provider_chain": "google",
                "text_base_provider": "google",
                "lemma_base_provider": "google",
                "failover_strategy": "strict",
                "fast_connectivity_check_ips": "",
            },
            "settings": {
                "default_language": "en",
                "default_target_language": "ru",
            },
            "wordfill": {"enabled": "false"},
            "classification": {"enabled": "false"},
        }
    )
    paths.update(
        sqlite_db_path=db_path,
        results_dir=results_dir,
        generated_results_dir=results_dir,
        storage_backend="sqlite",
    )
    adapter = SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=db_path)
    return cfg, paths, adapter


@pytest.mark.parametrize(
    "zid_prefix,heading",
    [
        ("202612161623", '3. Clean Multi-Layer Documentation (Not "The Same Eggs from the Other Side")'),
        ("202612161848", "1. Commentary: Single-Root Harness-Agnostic Monorepo, Private Brain IP, and Lean AGENTS.md"),
    ],
)
def test_numbered_headings_stay_single_sentence_in_progressive_and_monolithic_modes(
    tmp_path: Path,
    zid_prefix: str,
    heading: str,
):
    """Ported 50f4d9a Bug 1A: Numbered headings stay sentence_index=1 and translate cleanly in both modes."""
    from kardenwort_controller import SessionArbiter

    with digital_twin_suite() as twins:
        cfg, paths, adapter = _make_full_pipeline_env(
            tmp_path, translation_url=twins.translation_url, spacy_url=twins.spacy_url
        )
        cfg.set("rendering", "display_mode", "progressive")
        cfg.set("triggers", "run_text_translation", "auto")
        cfg.set("triggers", "run_lemma_base_translation", "auto")

        prog_zid = f"{zid_prefix}01"
        identity = desk.prepare_lookup_tsv(
            heading, "en", "ru", cfg, paths, prog_zid,
            ttl_seconds=0, cache_key=f"{prog_zid}-heading.en.tsv", text_mode="single",
        )
        assert identity == prog_zid
        sents_before = adapter.db.get_sentences_by_session(prog_zid)
        words_before = adapter.db.get_words_by_session(prog_zid)
        assert [s["sentence_index"] for s in sents_before] == [1]
        assert sents_before[0]["sentence_source"] == heading
        assert words_before and {w["sentence_index"] for w in words_before} == {1}

        arbiter = SessionArbiter(cfg, paths, wordfill_cfg={"enabled": False})
        arbiter.storage_adapter = adapter
        arbiter.enrichment_queue._execute_progressive_task(
            prog_zid, arbiter, language="en", target_lang="ru",
            text_mode="single", skip_intellifiller=True,
        )
        assert adapter.db.get_worker_status(prog_zid)["worker_status"] == "finished"
        sents_after = adapter.db.get_sentences_by_session(prog_zid)
        assert [s["sentence_index"] for s in sents_after] == [1]
        assert sents_after[0]["sentence_destination"] == f"google: {heading}"
        assert sents_after[0]["text_provenance"] == "live:google"

        mono_zid = f"{zid_prefix}02"
        cfg.set("rendering", "display_mode", "monolithic")
        cfg.set("triggers", "run_lemma_base_translation", "manual")
        html = desk.run_render_flow(
            heading, "en", mono_zid, "single", cfg, paths,
            spawn_children=False, wordfill_cfg={"enabled": False},
        )
        mono_sents = adapter.db.get_sentences_by_session(mono_zid)
        assert [s["sentence_index"] for s in mono_sents] == [1]
        assert mono_sents[0]["sentence_destination"] == f"google: {heading}"
        assert "google:" in html


@pytest.mark.parametrize(
    "text_mode,source_text,expected_sources",
    [
        ("multi", "123!\nHello world.", ["123!", "Hello world."]),
        ("single", "123! Hello world.", ["123!", "Hello world."]),
    ],
)
def test_zero_word_sentence_persists_and_translates_in_progressive_and_monolithic_modes(
    tmp_path: Path,
    text_mode: str,
    source_text: str,
    expected_sources: list[str],
):
    """Ported 50f4d9a Bug 1B: Zero-word sentences persist and translate in both progressive and monolithic modes."""
    from kardenwort_controller import SessionArbiter

    with digital_twin_suite() as twins:
        cfg, paths, adapter = _make_full_pipeline_env(
            tmp_path, translation_url=twins.translation_url, spacy_url=twins.spacy_url
        )
        cfg.set("sentences_mode", "enabled", "false")
        cfg.set("settings", "anki_context_words_before", "0")
        cfg.set("settings", "anki_context_words_after", "0")
        cfg.set("settings", "anki_translated_context_words_before", "0")
        cfg.set("settings", "anki_translated_context_words_after", "0")

        prog_zid = "20261216220001"
        cfg.set("rendering", "display_mode", "progressive")
        cfg.set("triggers", "run_text_translation", "auto")
        cfg.set("triggers", "run_lemma_base_translation", "manual")
        desk.prepare_lookup_tsv(
            source_text, "en", "ru", cfg, paths, prog_zid,
            ttl_seconds=0, cache_key=f"{prog_zid}-zero.en.tsv", text_mode=text_mode,
        )
        sents_before = adapter.db.get_sentences_by_session(prog_zid)
        assert [s["sentence_index"] for s in sents_before] == [1, 2]
        assert [s["sentence_source"] for s in sents_before] == expected_sources

        arbiter = SessionArbiter(cfg, paths, wordfill_cfg={"enabled": False})
        arbiter.storage_adapter = adapter
        arbiter.enrichment_queue._execute_progressive_task(
            prog_zid, arbiter, language="en", target_lang="ru",
            text_mode=text_mode, skip_intellifiller=True,
        )
        assert adapter.db.get_worker_status(prog_zid)["worker_status"] == "finished"
        sents_after = adapter.db.get_sentences_by_session(prog_zid)
        assert [s["sentence_index"] for s in sents_after] == [1, 2]
        assert all((s["sentence_destination"] or "").strip() for s in sents_after)

        mono_zid = "20261216220002"
        cfg.set("rendering", "display_mode", "monolithic")
        desk.run_render_flow(
            source_text, "en", mono_zid, text_mode, cfg, paths,
            spawn_children=False, wordfill_cfg={"enabled": False},
        )
        mono_sents = adapter.db.get_sentences_by_session(mono_zid)
        assert [s["sentence_index"] for s in mono_sents] == [1, 2]
        assert [s["sentence_source"] for s in mono_sents] == expected_sources
        assert all((s["sentence_destination"] or "").strip() for s in mono_sents)


def test_digital_twins_wire_fidelity_spacy_translation_and_intellifiller():
    """Step 7.5 Task 5.3: SpacyTwin, TranslationTwin, and IntelliFillerTwin match production wire contracts."""
    with digital_twin_suite() as twins:
        spacy_resp = desk.query_spacy_server("Das Haus.", "de", server_url=twins.spacy_url, zid="20261216900001")
        assert spacy_resp is not None and spacy_resp["status"] == "success"
        assert "duration_ms" in spacy_resp and spacy_resp["tokens"]
        first_tok = spacy_resp["tokens"][0]
        for required_key in ("word", "lemma", "pos", "gender", "tag", "morphology", "sentence_index", "idx"):
            assert required_key in first_tok

        # TranslationTwin: HTTP 429 details.http_code, chain failover, and unsupported provider 400
        twins.translation.set_provider_mode("google", "429")
        err_429 = desk.query_translation_server(
            "Haus", "de", "ru", provider="google", server_url=twins.translation_url,
            chain=["google"], strategy="strict", auto_failover=False,
        )
        assert err_429 is not None and err_429["status"] == "error"
        assert err_429["code"] == "ERR_GOOGLE_RATE_LIMIT"
        assert err_429["details"]["http_code"] == 429

        chain_ok = desk.query_translation_server(
            "Haus", "de", "ru", provider="google", server_url=twins.translation_url,
            deepl_api_key="test-key", chain=["google", "deepl"], strategy="chain", auto_failover=True,
        )
        assert chain_ok is not None and chain_ok["status"] == "success"
        assert chain_ok["provider_requested"] == "google"
        assert chain_ok["provider_resolved"] == "deepl"
        assert chain_ok["is_fallback"] is True and chain_ok["failed_over"] is True

        bad_prov = desk.query_translation_server(
            "Haus", "de", "ru", provider="bogus_provider", server_url=twins.translation_url,
        )
        assert bad_prov is not None and bad_prov["code"] == "ERR_UNSUPPORTED_PROVIDER"

        # IntelliFillerTwin: canonical ERR_LLM_TIMEOUT and ERR_LLM_RATE_LIMIT error codes
        twins.intellifiller.set_mode("timeout", delay_seconds=0.01)
        ai_to = desk.query_intellifiller_server(
            [{"row_id": 0, "WordSource": "Haus"}],
            prompt="de_default",
            language="de",
            server_url=twins.intellifiller_url,
            timeout=5.0,
        )
        assert ai_to is not None and ai_to["code"] == "ERR_LLM_TIMEOUT"
        twins.intellifiller.set_mode("429")
        ai_429 = desk.query_intellifiller_server(
            [{"row_id": 0, "WordSource": "Haus"}],
            prompt="de_default",
            language="de",
            server_url=twins.intellifiller_url,
            timeout=5.0,
        )
        assert ai_429 is not None and ai_429["code"] == "ERR_LLM_RATE_LIMIT"


def test_offline_probe_short_circuit_in_translate_text_and_lemma_fast_path(tmp_path: Path, monkeypatch):
    """Step 7.7 Task 1.3: Non-offline chains and active Argos skip blocking is_network_online_multi TCP probes."""
    probe_calls: list[tuple[Any, Any]] = []

    def _spy_probe(*args, **kwargs):
        probe_calls.append((args, kwargs))
        return False

    def _fail_dispatch(*args, **kwargs):
        raise ConnectionError("simulated network outage")

    monkeypatch.setattr(desk, "is_network_online_multi", _spy_probe)
    monkeypatch.setattr(desk, "dispatch_single_provider", _fail_dispatch)

    # 1. translate_text with chain=['deepl', 'google'] (no offline candidate) skips TCP probe
    cfg_online_only, paths_online_only = _make_translation_config(
        tmp_path / "online_only",
        translation_url="http://127.0.0.1:9",
        text_chain="deepl, google",
        lemma_chain="deepl, google",
        strategy="chain",
        check_ips="8.8.8.8, 1.1.1.1",
    )
    with pytest.raises(ConnectionError):
        desk.translate_text(
            "Haus", "de", "ru", cfg_online_only, paths_online_only, provider="deepl", task_type="text"
        )
    assert probe_calls == []

    # 2. translate_text with active offline provider 'argos' in chain skips TCP probe
    cfg_argos_first, paths_argos_first = _make_translation_config(
        tmp_path / "argos_first",
        translation_url="http://127.0.0.1:9",
        text_chain="argos, google",
        lemma_chain="argos, google",
        strategy="chain",
        check_ips="8.8.8.8, 1.1.1.1",
    )
    with pytest.raises(ConnectionError):
        desk.translate_text(
            "Haus", "de", "ru", cfg_argos_first, paths_argos_first, provider="argos", task_type="text"
        )
    assert probe_calls == []

    # 3. translate_lemmas_fast_path with chain=['deepl', 'google'] (no offline candidate) skips TCP probe
    res = desk.translate_lemmas_fast_path(
        ["Haus", "Baum"], "de", "ru", cfg_online_only, paths_online_only, "deepl"
    )
    assert res == {"Haus": "", "Baum": ""}
    assert probe_calls == []


def test_run_render_flow_refreshes_sqlite_prefs_by_default_and_skips_argos_probe(tmp_path: Path, monkeypatch):
    """Step 7.7 Task 1.3: run_render_flow refreshes SQLite prefs by default and skips Argos TCP probe."""
    from kardenwort_sqlite_preferences import PreferencesAdapter

    cfg, paths, adapter = _make_full_pipeline_env(tmp_path, translation_url="http://127.0.0.1:9")
    cfg.set("ui", "theme", "dark")
    cfg.set("pipeline", "text_provider_chain", "argos")
    cfg.set("pipeline", "lemma_provider_chain", "argos")
    cfg.set("pipeline", "text_base_provider", "argos")
    cfg.set("pipeline", "lemma_base_provider", "argos")
    cfg.set("pipeline", "failover_strategy", "offline_fallback")
    cfg.set("pipeline", "fast_connectivity_check_ips", "8.8.8.8, 1.1.1.1")

    prefs = PreferencesAdapter(adapter.db)
    prefs.initialize(cfg)
    prefs.set("theme", "light", expected_revision=0)

    zid = "20261216210301"
    adapter.save_session(
        session_zid=zid,
        slug="pref-refresh",
        source_language="en",
        target_language="ru",
        text_mode="single",
        source_raw_text="Hello world.",
        sentences=[{"sentence_index": 1, "sentence_source": "Hello world.", "sentence_destination": "Privet mir."}],
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Hello",
                "lemma": "hello",
                "word_destination": "privet",
                "selected": 0,
            }
        ],
    )

    probe_calls: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        desk,
        "is_network_online_multi",
        lambda *args, **kwargs: probe_calls.append((args, kwargs)) or False,
    )

    # Omit 'storage_backend' from resolved_paths: run_render_flow must still default to SQLite refresh
    paths_without_backend = {k: v for k, v in paths.items() if k != "storage_backend"}
    html_out = desk.run_render_flow(
        text="Hello world.",
        language="en",
        zid=zid,
        text_mode="single",
        config=cfg,
        resolved_paths=paths_without_backend,
        spawn_children=False,
        read_only=True,
        wordfill_cfg={"enabled": False},
    )
    assert probe_calls == []
    assert 'data-theme="light"' in html_out or '"theme": "light"' in html_out or "theme-light" in html_out


def test_run_render_flow_readonly_and_tsv_override_offline_probe_and_sqlite_purity(tmp_path: Path, monkeypatch):
    """Step 7.13 Task 1.3: read_only skips offline probes & writes; TSV override switches to argos without SQLite."""
    cfg, paths, adapter = _make_full_pipeline_env(tmp_path, translation_url="http://127.0.0.1:9")
    cfg.set("pipeline", "text_provider_chain", "google")
    cfg.set("pipeline", "lemma_provider_chain", "google")
    cfg.set("pipeline", "text_base_provider", "google")
    cfg.set("pipeline", "lemma_base_provider", "google")
    cfg.set("pipeline", "failover_strategy", "offline_fallback")
    cfg.set("pipeline", "fast_connectivity_check_ips", "8.8.8.8, 1.1.1.1")
    cfg.set("triggers", "run_text_translation", "manual")
    cfg.set("triggers", "run_lemma_base_translation", "manual")
    cfg.set("rendering", "display_mode", "monolithic")
    cfg.set("sentences_mode", "enabled", "false")
    cfg.set("wordfill", "enabled", "false")

    zid = "20261218201301"
    adapter.save_session(
        session_zid=zid,
        slug="ro-offline",
        source_language="en",
        target_language="ru",
        text_mode="single",
        source_raw_text="Hello world.",
        sentences=[{"sentence_index": 1, "sentence_source": "Hello world.", "sentence_destination": "Privet mir."}],
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Hello",
                "lemma": "hello",
                "word_destination": "privet",
                "selected": 0,
            }
        ],
    )

    probe_calls: list[Any] = []
    sqlite_provider_calls: list[Any] = []
    orig_sqlite_provider_db = desk.sqlite_provider_database

    def _spy_probe(*args, **kwargs):
        probe_calls.append((args, kwargs))
        return False

    def _spy_sqlite_provider_db(*args, **kwargs):
        sqlite_provider_calls.append((args, kwargs))
        return orig_sqlite_provider_db(*args, **kwargs)

    monkeypatch.setattr(desk, "is_network_online_multi", _spy_probe)
    monkeypatch.setattr(desk, "sqlite_provider_database", _spy_sqlite_provider_db)

    # 1. Passive read_only=True render under offline_fallback MUST NOT probe network or write provider state
    desk.run_render_flow(
        text="Hello world.",
        language="en",
        zid=zid,
        text_mode="single",
        config=cfg,
        resolved_paths=paths,
        spawn_children=False,
        read_only=True,
        wordfill_cfg={"enabled": False},
    )
    assert probe_calls == []
    assert sqlite_provider_calls == []

    # 2. Writable render with _render_storage_override == 'tsv' (tsv_path supplied without explicit [storage],
    #    where storage_backend_setting defaults to 'sqlite') switches to 'argos' without touching SQLite
    tsv_override_root = tmp_path / "override_tsv"
    tsv_override_root.mkdir()
    tsv_dir = tsv_override_root / "results"
    tsv_dir.mkdir()
    tsv_override_cfg = configparser.ConfigParser(interpolation=None)
    tsv_override_cfg.read_dict(
        {sec: dict(cfg.items(sec)) for sec in cfg.sections() if sec != "storage"}
    )
    tsv_zid = "20261218201302"
    tsv_path = tsv_dir / f"{tsv_zid}-override.en.tsv"
    tsv_headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "Quotation",
        "WordSource",
        "WordDestination",
        "DeskSelected",
    ]
    desk.save_tsv_rows_safely(
        tsv_path,
        [],
        tsv_headers,
        [["0", "1", "Hello world.", "Privet mir.", "Hello", "hello", "privet", "0"]],
    )
    tsv_override_paths = {
        k: v
        for k, v in paths.items()
        if k not in ("storage_backend", "sqlite_db_path")
    }
    tsv_override_paths["base_dir"] = tsv_override_root
    tsv_override_paths["results_dir"] = tsv_dir
    untouched_db = tsv_override_root / "data" / "kardenwort.db"

    assert desk.storage_backend_setting(tsv_override_cfg, tsv_override_paths) == "sqlite"
    assert desk._resolve_render_storage_override(tsv_override_cfg, tsv_override_paths, tsv_path) == "tsv"

    next_text, next_lemma = desk._apply_render_offline_fallback(
        read_only=False,
        check_ips=["8.8.8.8"],
        need_text_probe=True,
        need_lemma_probe=True,
        main_text_provider="google",
        lemma_base_provider="google",
        zid=tsv_zid,
        config=tsv_override_cfg,
        resolved_paths=tsv_override_paths,
        storage_override="tsv",
    )
    assert (next_text, next_lemma) == ("argos", "argos")
    assert len(probe_calls) == 1
    assert sqlite_provider_calls == []
    assert not untouched_db.exists()

    # Full run_render_flow with tsv_path override also never calls sqlite_provider_database or creates SQLite DB
    probe_calls.clear()
    desk.run_render_flow(
        text="Hello world.",
        language="en",
        zid=tsv_zid,
        text_mode="single",
        config=tsv_override_cfg,
        resolved_paths=tsv_override_paths,
        tsv_path=tsv_path,
        spawn_children=False,
        read_only=False,
        wordfill_cfg={"enabled": False},
        api_token="",
        server_enabled=False,
    )
    assert len(probe_calls) == 1
    assert sqlite_provider_calls == []
    assert not untouched_db.exists()

    # 3. Writable SQLite render still persists failover cooldown and active provider to SQLite
    probe_calls.clear()
    sqlite_provider_calls.clear()
    sql_next_text, sql_next_lemma = desk._apply_render_offline_fallback(
        read_only=False,
        check_ips=["8.8.8.8"],
        need_text_probe=True,
        need_lemma_probe=True,
        main_text_provider="google",
        lemma_base_provider="google",
        zid=zid,
        config=cfg,
        resolved_paths=paths,
        storage_override=None,
    )
    assert (sql_next_text, sql_next_lemma) == ("argos", "argos")
    assert len(probe_calls) == 1
    assert len(sqlite_provider_calls) >= 1
    assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths) is True


# =============================================================================
# Step 7.19 Phase 5 Task 5.8 (G7): Reclassified Boundary/Static Controls
# =============================================================================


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


# =============================================================================
# Phase 1D (Tasks 1.16-1.17): F24/D14 Sentinel & F23/F26 Compact Lookup Contract
# =============================================================================


def test_save_admission_f24_d14_single_mode_sentinel_and_chain_cooldown_isolation(
    tmp_path: Path, monkeypatch
) -> None:
    """F24/D14 Desk contract: single-mode error sentinel is never valid prose; chain & offline_fallback stay bounded."""
    monkeypatch.setattr(desk, "is_network_online_multi", lambda *a, **kw: True)
    with translation_twin() as twin:
        # 1. chain failover records live:deepl provenance and isolates text cooldown from lemma routing
        cfg, paths = _make_translation_config(
            tmp_path / "chain_iso",
            translation_url=twin.url,
            text_chain="google, deepl",
            lemma_chain="google, deepl",
            strategy="chain",
        )
        (tmp_path / "chain_iso").mkdir(exist_ok=True)
        desk.clear_provider_cooldowns(config=cfg, resolved_paths=paths)
        twin.set_provider_mode("google", "429")
        res_text = desk.translate_text("Guten Tag.", "de", "ru", cfg, paths, task_type="text")
        assert str(res_text) == "deepl: Guten Tag."
        assert getattr(res_text, "provenance", None) == "live:deepl"
        assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths, task_type="text") is True
        assert desk.is_provider_cooled_down("google", config=cfg, resolved_paths=paths, task_type="lemma") is False

        twin.provider_calls.clear()
        twin.set_provider_mode("google", "ok")
        res_lemma = desk.translate_text("Haus", "de", "ru", cfg, paths, task_type="lemma")
        assert str(res_lemma) == "google: Haus"
        assert [p for p, *_ in twin.provider_calls] == ["google"]

        # 2. offline_fallback with online probes & google, deepl, argos forbids secondary providers on 429
        cfg_off, paths_off = _make_translation_config(
            tmp_path / "off_fb",
            translation_url=twin.url,
            text_chain="google, deepl, argos",
            strategy="offline_fallback",
        )
        (tmp_path / "off_fb").mkdir(exist_ok=True)
        desk.clear_provider_cooldowns(config=cfg_off, resolved_paths=paths_off)
        twin.provider_calls.clear()
        twin.set_provider_mode("google", "429")
        with pytest.raises(TranslationException):
            desk.translate_text("Hallo Welt.", "de", "ru", cfg_off, paths_off, task_type="text")
        assert [p for p, *_ in twin.provider_calls] == ["google"]

        # 3. Single-mode translate_source_text encountering non-TranslationException error produces failure sentinel
        #    (or raises TranslationException) and MUST be classified unfinished/invalid rather than valid prose.
        def _raise_runtime(*_a, **_kw):
            raise RuntimeError("unexpected non-TranslationException fault")

        with monkeypatch.context() as mp:
            mp.setattr(desk, "translate_text", _raise_runtime)
            try:
                out = desk.translate_source_text("Haus.", "de", "ru", "single", cfg, paths, "google")
            except (TranslationException, RuntimeError):
                out = None
            if out is not None:
                val = str(out.get(0, ""))
                assert desk.is_unfinished_translation(val) is True, f"Sentinel not classified as failure: {val!r}"


def test_save_admission_f23_f26_lookup_compact_article_fingerprint_and_tag_contract(
    tmp_path: Path,
) -> None:
    """F23/F26 producer contract: render_lookup_html embeds non-blank authoritative fingerprint & session_zid."""
    import json
    import re

    cfg, resolved_paths, adapter = _make_sqlite_lookup_env(tmp_path)
    zid = "20261228164171"
    adapter.save_session(
        session_zid=zid,
        slug="beim-lookup-fp",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Beim Haus.",
        sentences=[{
            "session_zid": zid,
            "sentence_index": 1,
            "sentence_source": "Beim Haus.",
            "sentence_destination": "U doma.",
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
        ],
    )
    restored = adapter.restore_session(zid)
    expected_fp = desk.canonical_sqlite_fingerprint(restored)
    assert isinstance(expected_fp, str) and len(expected_fp.strip()) > 0
    headers, data_rows = reword.restored_manifest_rows(restored)
    html_doc = desk.render_lookup_html(
        text="Beim Haus.",
        language="de",
        target_lang="ru",
        config=cfg,
        resolved_paths=resolved_paths,
        zid=zid,
        goldendict={
            "server_enabled": True,
            "server_host": "127.0.0.1",
            "server_port": 18335,
            "server_api_key": "lookup-contract-token",
            "theme": "compact",
        },
        comments=[],
        headers=headers,
        data_rows=data_rows,
        sentence_translation="U doma.",
        session_zid=zid,
        api_token="lookup-contract-token",
        server_enabled=True,
        fingerprint=expected_fp,
    )
    match = re.search(
        r'<script[^>]*class="kw-article-config"[^>]*>(.*?)</script>',
        html_doc,
        flags=re.DOTALL,
    )
    assert match is not None, "Compact article must embed script.kw-article-config JSON island"
    article_cfg = json.loads(match.group(1))
    assert article_cfg["session_zid"] == zid
    assert article_cfg["fingerprint"] == expected_fp
    assert article_cfg["language"] == "de"
    assert 'data-testid="kw-dict-article"' in html_doc
    assert "kw-article-script" in html_doc
