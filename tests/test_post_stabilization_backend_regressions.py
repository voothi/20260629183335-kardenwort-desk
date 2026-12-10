"""Regression tests for OpenSpec 20261209200805 (Desk backend schema, lookup, trash, redaction & hygiene)."""

from __future__ import annotations

import ast
import configparser
import subprocess
from pathlib import Path

import pytest

import kardenwort_desk as desk
import kardenwort_enrichment as enrichment
import kardenwort_preferences as preferences
import kardenwort_reword as reword
from kardenwort_db import KardenwortDB
from tests.schema_validator import validate_dataclass

ROOT_DIR = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = ROOT_DIR / "schemas" / "migrations"


def _ast_complexity(node: ast.AST) -> int:
    count = 1
    for child in ast.walk(node):
        count += isinstance(child, (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.IfExp))
        if isinstance(child, ast.BoolOp):
            count += len(child.values) - 1
        if isinstance(child, ast.comprehension):
            count += 1 + len(child.ifs)
    return count


def _make_sqlite_env(tmp_path: Path, mapping_text: str | None = None):
    db_path = tmp_path / "kardenwort.db"
    results_dir = tmp_path / "results"
    results_dir.mkdir(exist_ok=True)
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(
        mapping_text
        or (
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
            "DeskSelected=selected\n\n"
            "[desk_editable]\n"
            "editable_columns=WordSource,WordDestination,WordSourceGender,DeskSelected\n"
        ),
        encoding="utf-8",
    )

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(db_path),
                "fallback_to_tsv": "false",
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
            },
            "languages": {
                "de_prompt": "default_prompt",
                "en_prompt": "default_prompt",
            },
            "services": {
                "intellifiller_server_url": "http://fixture-intellifiller.invalid",
            },
            "timeouts": {
                "intellifiller_timeout": "5",
            },
        }
    )

    resolved_paths = {
        "kardenwort_workspace": tmp_path,
        "results_dir": results_dir,
        "anki_mapping_file": mapping_path,
        "storage_backend": "sqlite",
        "storage_fallback_to_tsv": False,
        "sqlite_db_path": db_path,
        "db_path": db_path,
    }
    adapter = desk.SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_path)
    return cfg, resolved_paths, adapter


# =============================================================================
# 1.1: SentenceBoundaryConfig anki_context_mode = multi & symmetric validation
# =============================================================================
@pytest.mark.parametrize("mode", ["single", "multi", "both", "MULTI"])
def test_sentence_boundary_config_accepts_single_multi_and_both(mode):
    cp = configparser.ConfigParser()
    cp.add_section(desk.SEC_SETTINGS)
    cp.set(desk.SEC_SETTINGS, "anki_context_mode", mode)
    cp.set(desk.SEC_SETTINGS, "anki_context_words_before", "3")
    cp.set(desk.SEC_SETTINGS, "anki_context_words_after", "4")
    sbc = desk.SentenceBoundaryConfig.from_config(cp)
    assert sbc.context_mode == mode.lower()
    assert sbc.words_before == 3
    assert sbc.words_after == 4
    validate_dataclass(sbc)


@pytest.mark.parametrize(
    "section,option,value",
    [
        (desk.SEC_SENTENCES_MODE, "terminators", ""),
        (desk.SEC_SENTENCES_MODE, "terminators", "   "),
        (desk.SEC_SENTENCES_MODE, "terminators", '""'),
        (desk.SEC_SETTINGS, "anki_sentence_terminators", ""),
        (desk.SEC_SETTINGS, "anki_sentence_terminators", "   "),
        (desk.SEC_SENTENCES_MODE, "punctuation_marks", ""),
        (desk.SEC_SENTENCES_MODE, "punctuation_marks", "   "),
        (desk.SEC_SETTINGS, "anki_context_mode", "invalid"),
        (desk.SEC_SETTINGS, "anki_context_mode", ""),
        (desk.SEC_SETTINGS, "anki_context_words_before", "abc"),
        (desk.SEC_SETTINGS, "anki_context_words_after", "1.5"),
        (desk.SEC_SETTINGS, "anki_context_max_words", ""),
        (desk.SEC_SETTINGS, "anki_translated_context_words_before", "NaN"),
        (desk.SEC_SETTINGS, "anki_translated_context_words_after", "two"),
        (desk.SEC_SETTINGS, "anki_translated_context_max_words", "-1"),
    ],
)
def test_sentence_boundary_config_fails_fast_on_empty_terminators_and_invalid_counts(section, option, value):
    cp = configparser.ConfigParser()
    cp.add_section(desk.SEC_SETTINGS)
    cp.add_section(desk.SEC_SENTENCES_MODE)
    cp.set(section, option, value)
    with pytest.raises(ValueError):
        desk.SentenceBoundaryConfig.from_config(cp)


def test_sentence_boundary_config_defaults_when_ini_options_absent():
    cp = configparser.ConfigParser()
    sbc = desk.SentenceBoundaryConfig.from_config(cp)
    assert sbc.terminators == ".!?:"
    assert sbc.context_mode == "single"
    assert sbc.words_before == 0
    validate_dataclass(sbc)


# =============================================================================
# 1.2: run_lookup_flow single save_session preserves IntelliFiller provenance
# =============================================================================
def test_run_lookup_flow_sqlite_intellifiller_saves_once_and_preserves_provenance(tmp_path: Path, monkeypatch):
    cfg, resolved_paths, adapter = _make_sqlite_env(tmp_path)
    zid = "20261210073001"
    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordDestination",
        "WordSourceMorphologyAI",
        "WordSourceIPA",
        "WordSourcePOS",
        "WordSourceGender",
        "DeskSelected",
    ]
    base_rows = [
        ["0", "1", "Das Haus ist groß.", "", "Haus", "Haus", "Haus", "", "", "", "NOUN", "n", "0"],
    ]

    # Seed initial extracted session as prepare_lookup_tsv does in SQLite mode
    adapter.db.save_session_bundle(
        session={
            "zid": zid,
            "slug": "das-haus-ist-gross",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Das Haus ist groß.",
        },
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": "Das Haus ist groß."}],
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

    save_calls = []
    real_save_session = adapter.save_session

    def spy_save_session(*args, **kwargs):
        save_calls.append((args, kwargs))
        return real_save_session(*args, **kwargs)

    monkeypatch.setattr(adapter, "save_session", spy_save_session)
    monkeypatch.setattr(desk, "get_storage_adapter", lambda *a, **kw: adapter)
    monkeypatch.setattr(desk, "load_kardenwort_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(desk, "prepare_lookup_tsv", lambda *a, **kw: zid)
    monkeypatch.setattr(
        desk,
        "translate_source_text",
        lambda *a, **kw: desk.ProvenanceDict({0: "Дом большой.", "FULL_TEXT": "Дом большой."}, provenance="live:google"),
    )
    monkeypatch.setattr(
        desk,
        "translate_lemmas_fast_path",
        lambda *a, **kw: desk.ProvenanceDict({"Haus": "дом (google)"}, provenance="live:google"),
    )

    def fake_intellifiller_http(rows, **kwargs):
        enriched = []
        for r in rows:
            item = dict(r)
            item["WordDestination"] = "здание (AI)"
            item["WordSourceMorphologyAI"] = "das Haus, die Häuser"
            item["WordSourceIPA"] = "/haʊs/"
            enriched.append(item)
        return {"status": "success", "enriched_rows": enriched}

    monkeypatch.setattr(desk, "query_intellifiller_server", fake_intellifiller_http)

    result = desk.run_lookup_flow(
        text="Das Haus ist groß.",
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

    assert len(save_calls) == 1, f"Expected save_session once, got {len(save_calls)}"
    words = adapter.db.get_words_by_session(zid)
    assert len(words) == 1
    assert words[0]["word_destination"] == "здание (AI)"
    assert words[0]["morphology"] == "das Haus, die Häuser"
    assert words[0]["ipa"] == "/haʊs/"
    assert words[0]["word_provenance"] == "live:intellifiller"

    _, res_headers, res_rows, res_sent_trans = result
    dest_idx = res_headers.index("WordDestination")
    assert res_rows[0][dest_idx] == "здание (AI)"
    assert res_sent_trans == "Дом большой."
    assert result.working_tsv_path == zid
    assert result.text_provenance == "live:google"


# =============================================================================
# 1.3: Custom anki-mapping.ini role canonicalization in cross-pollination & batch_update_words
# =============================================================================
def test_custom_role_cross_pollination_and_batch_update_write_canonical_columns(tmp_path: Path):
    custom_mapping = (
        "[fields]\n"
        "TokenOrder\n"
        "SentenceSourceIndex\n"
        "SentenceSource\n"
        "Quotation\n"
        "CustomLemma\n"
        "CustomInflected\n"
        "CustomTrans\n"
        "CustomMorph\n"
        "CustomIPA\n"
        "CustomPOS\n"
        "CustomGender\n"
        "CustomNote\n\n"
        "[desk_columns]\n"
        "Quotation=quotation\n"
        "CustomLemma=lemma\n"
        "CustomInflected=inflected\n"
        "SentenceSourceIndex=sentence_index\n"
        "SentenceSource=sentence_source\n"
        "CustomTrans=word_translation\n"
        "CustomMorph=morphology\n"
        "CustomIPA=ipa\n"
        "CustomPOS=pos\n"
        "CustomGender=gender\n"
    )
    _, resolved_paths, adapter = _make_sqlite_env(tmp_path, mapping_text=custom_mapping)
    db = adapter.db

    sib_zid = "20261210074001"
    my_zid = "20261210074005"
    db.save_session_bundle(
        session={
            "zid": sib_zid,
            "slug": "sibling",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Baum.",
        },
        sentences=[{"session_zid": sib_zid, "sentence_index": 1, "sentence_source": "Baum."}],
        words=[
            {
                "session_zid": sib_zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Baum",
                "lemma": "Baum",
                "word_destination": "дерево",
                "morphology": "der Baum, die Bäume",
                "ipa": "/baʊm/",
            }
        ],
    )
    db.save_session_bundle(
        session={
            "zid": my_zid,
            "slug": "target",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Baum.",
        },
        sentences=[{"session_zid": my_zid, "sentence_index": 1, "sentence_source": "Baum."}],
        words=[
            {
                "session_zid": my_zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Baum",
                "lemma": "Baum",
            }
        ],
    )

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "Quotation",
        "CustomLemma",
        "CustomInflected",
        "CustomTrans",
        "CustomMorph",
        "CustomIPA",
        "CustomPOS",
        "CustomGender",
        "CustomNote",
    ]
    data_rows = [["0", "1", "Baum.", "Baum", "Baum", "", "", "", "", "", "", ""]]
    mapping = desk.load_anki_mapping(resolved_paths["anki_mapping_file"])
    role_fields = desk.get_role_fields(mapping, headers)

    desk.cross_pollinate_from_siblings(
        resolved_paths["results_dir"] / f"{my_zid}-target.de.tsv",
        data_rows,
        headers,
        role_fields,
        storage_adapter=adapter,
        is_sqlite=True,
    )

    words = db.get_words_by_session(my_zid, parse_json=True)
    assert len(words) == 1
    assert words[0]["word_destination"] == "дерево"
    assert words[0]["morphology"] == "der Baum, die Bäume"
    assert words[0]["ipa"] == "/baʊm/"
    assert not words[0].get("extra_fields")

    # Direct SqliteStorageAdapter.batch_update_words using implicit anki_mapping_file & both item shapes
    updated = adapter.batch_update_words(
        session_zid=my_zid,
        updates_list=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "updates": {
                    "CustomInflected": "Bäumen",
                    "CustomPOS": "n.",
                    "CustomGender": "m",
                    "CustomNote": "kept-in-extra",
                },
            },
            {
                "sentence_index": 1,
                "token_order": 0,
                "field": "CustomTrans",
                "value": "дерево-обновл",
            },
        ],
        zid=my_zid,
    )
    assert updated >= 1
    words_after = db.get_words_by_session(my_zid, parse_json=True)
    assert words_after[0]["inflected_form"] == "Bäumen"
    assert words_after[0]["pos"] == "n."
    assert words_after[0]["gender"] == "m"
    assert words_after[0]["word_destination"] == "дерево-обновл"
    assert words_after[0]["extra_fields"] == {"CustomNote": "kept-in-extra"}


# =============================================================================
# 1.4: Trash filtering, restore_project reconciliation, post-cascade purge & runtime cleanup
# =============================================================================
def _seed_runtime_state(db: KardenwortDB, session_zid: str) -> None:
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO client_view_state (session_zid, client_id, active_card, active_tokens, revision, touched_at) "
            "VALUES (?, 'client-1', 1, '[]', 1, 1700000000);",
            (session_zid,),
        )
        conn.execute(
            "INSERT INTO session_provider_state (session_zid, field, value) "
            "VALUES (?, 'active_text_provider', 'google');",
            (session_zid,),
        )
        conn.execute(
            "INSERT INTO save_receipts (request_id, session_zid, digest, expires_at, outcome) "
            "VALUES (?, ?, 'hash', 9999999999, '{}');",
            (f"req-{session_zid}", session_zid),
        )


def _runtime_state_counts(db: KardenwortDB, session_zid: str) -> tuple[int, int, int]:
    with db.get_connection(read_only=True) as conn:
        c1 = conn.execute("SELECT COUNT(*) FROM client_view_state WHERE session_zid = ?;", (session_zid,)).fetchone()[0]
        c2 = conn.execute("SELECT COUNT(*) FROM session_provider_state WHERE session_zid = ?;", (session_zid,)).fetchone()[0]
        c3 = conn.execute("SELECT COUNT(*) FROM save_receipts WHERE session_zid = ?;", (session_zid,)).fetchone()[0]
    return c1, c2, c3


def test_project_trash_isolation_restore_delete_and_post_cascade_purge(tmp_path: Path):
    db = KardenwortDB(db_path=tmp_path / "trash_purge.db", migrations_dir=MIGRATIONS_DIR)
    db.run_migrations()

    # Normal session + soft-deleted normal session
    normal_deleted_zid = "20261210075001"
    db.save_session_bundle(
        session={
            "zid": normal_deleted_zid,
            "slug": "normal-del",
            "source_language": "de",
            "target_language": "ru",
            "source_raw_text": "Normal.",
        },
        sentences=[{"session_zid": normal_deleted_zid, "sentence_index": 1, "sentence_source": "Normal."}],
        words=[],
    )
    assert db.soft_delete_session(normal_deleted_zid) is True

    # Project tree 1: soft-delete -> verify Trash exclusion + runtime cleanup -> restore -> zero residue
    p1_parent = db.create_project(title="Book 1")
    p1_child = db.create_project(title="Chapter 1", parent_id=p1_parent)
    s_p1 = "20261210075011"
    s_c1 = "20261210075012"
    for szid, pid in ((s_p1, p1_parent), (s_c1, p1_child)):
        db.save_session_bundle(
            session={
                "zid": szid,
                "slug": f"synth-{pid}",
                "source_language": "de",
                "target_language": "ru",
                "source_raw_text": f"Synth {pid}.",
                "synthesized_project_id": pid,
            },
            sentences=[{"session_zid": szid, "sentence_index": 1, "sentence_source": f"Synth {pid}."}],
            words=[],
        )
        _seed_runtime_state(db, szid)

    assert db.soft_delete_project(p1_parent) is True

    deleted_sessions = db.get_deleted_sessions()
    deleted_zids = [s["zid"] for s in deleted_sessions]
    assert deleted_zids == [normal_deleted_zid]
    assert db.get_telemetry()["deleted_sessions"] == len(deleted_sessions) == 1
    assert _runtime_state_counts(db, s_p1) == (0, 0, 0)
    assert _runtime_state_counts(db, s_c1) == (0, 0, 0)

    # Restore project tree 1 -> zero stranded soft-deleted synthesized snapshots in sessions table
    assert db.restore_project(p1_child, restore_parents=True) is True
    with db.get_connection(read_only=True) as conn:
        stranded = conn.execute(
            "SELECT zid FROM sessions WHERE synthesized_project_id IN (?, ?) AND deleted_at IS NOT NULL;",
            (p1_parent, p1_child),
        ).fetchall()
    assert stranded == []
    assert [s["zid"] for s in db.get_deleted_sessions()] == [normal_deleted_zid]

    # Project tree 2: delete_project cleans cascaded child synthesized session & runtime state
    p2_parent = db.create_project(title="Book 2")
    p2_child = db.create_project(title="Chapter 2", parent_id=p2_parent)
    s_p2 = "20261210075021"
    s_c2 = "20261210075022"
    for szid, pid in ((s_p2, p2_parent), (s_c2, p2_child)):
        db.save_session_bundle(
            session={
                "zid": szid,
                "slug": f"synth-{pid}",
                "source_language": "de",
                "target_language": "ru",
                "source_raw_text": f"Synth {pid}.",
                "synthesized_project_id": pid,
            },
            sentences=[{"session_zid": szid, "sentence_index": 1, "sentence_source": f"Synth {pid}."}],
            words=[],
        )
        _seed_runtime_state(db, szid)

    assert db.delete_project(p2_parent) is True
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT zid FROM sessions WHERE zid IN (?, ?);", (s_p2, s_c2)).fetchall() == []
    assert _runtime_state_counts(db, s_p2) == (0, 0, 0)
    assert _runtime_state_counts(db, s_c2) == (0, 0, 0)

    # Project tree 3: purge_deleted_projects(older_than_days=30) with old parent (40d) and recent child (5d)
    p3_parent = db.create_project(title="Book 3")
    p3_child = db.create_project(title="Chapter 3", parent_id=p3_parent)
    s_p3 = "20261210075031"
    s_c3 = "20261210075032"
    for szid, pid in ((s_p3, p3_parent), (s_c3, p3_child)):
        db.save_session_bundle(
            session={
                "zid": szid,
                "slug": f"synth-{pid}",
                "source_language": "de",
                "target_language": "ru",
                "source_raw_text": f"Synth {pid}.",
                "synthesized_project_id": pid,
            },
            sentences=[{"session_zid": szid, "sentence_index": 1, "sentence_source": f"Synth {pid}."}],
            words=[],
        )
        _seed_runtime_state(db, szid)

    with db.get_connection() as conn:
        conn.execute(
            "UPDATE projects SET deleted_at = datetime('now', '-40 days') WHERE id = ?;",
            (p3_parent,),
        )
        conn.execute(
            "UPDATE projects SET deleted_at = datetime('now', '-5 days') WHERE id = ?;",
            (p3_child,),
        )
        conn.execute(
            "UPDATE sessions SET deleted_at = datetime('now', '-40 days') WHERE zid = ?;",
            (s_p3,),
        )
        conn.execute(
            "UPDATE sessions SET deleted_at = datetime('now', '-5 days') WHERE zid = ?;",
            (s_c3,),
        )

    purged = db.purge_deleted_projects(older_than_days=30)
    assert purged >= 1
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT id FROM projects WHERE id IN (?, ?);", (p3_parent, p3_child)).fetchall() == []
        assert conn.execute("SELECT zid FROM sessions WHERE zid IN (?, ?);", (s_p3, s_c3)).fetchall() == []
    assert _runtime_state_counts(db, s_p3) == (0, 0, 0)
    assert _runtime_state_counts(db, s_c3) == (0, 0, 0)


# =============================================================================
# 2.1: _run_headless_intellifiller_impl redacts --api-key on TimeoutExpired
# =============================================================================
def test_headless_intellifiller_timeout_redacts_api_key(tmp_path: Path, monkeypatch):
    tsv_path = tmp_path / "20261210080001-sample.de.tsv"
    tsv_path.write_text(
        "TokenOrder\tSentenceSourceIndex\tWordSource\tWordDestination\n"
        "0\t1\tHaus\t\n",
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
                "api_key": "SECRET123",
            },
            "timeouts": {
                "intellifiller_timeout": "5",
            },
        }
    )
    resolved_paths = {
        "intellifiller_headless": fake_script,
        "kardenwort_python": Path("python"),
    }

    def fake_subprocess_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 5))

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)

    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        desk._run_headless_intellifiller_impl(
            tsv_path,
            prompt_name="default",
            config=cfg,
            resolved_paths=resolved_paths,
            reprocess=True,
            language="de",
        )

    exc = exc_info.value
    assert "[redacted]" in str(exc).lower()
    assert "SECRET123" not in str(exc)
    assert "SECRET123" not in repr(exc.cmd)
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True


# =============================================================================
# 2.2: get_cached_session & find_sentence_by_strategy hardening
# =============================================================================
def test_get_cached_session_rejects_failures_blank_target_and_empty_contextual(tmp_path: Path):
    _, _, adapter = _make_sqlite_env(tmp_path)
    db = adapter.db

    # 1. Older valid session + newer failed-sentence session + newest failed-word session
    z_valid = "20261210081001"
    z_fail_sent = "20261210081002"
    z_fail_word = "20261210081003"
    z_blank_tgt = "20261210081004"
    z_punct_only = "20261210081005"

    db.save_session_bundle(
        session={
            "zid": z_valid,
            "slug": "cat-sat",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "The cat sat.",
        },
        sentences=[
            {
                "session_zid": z_valid,
                "sentence_index": 1,
                "sentence_source": "The cat sat.",
                "sentence_destination": "Кот сел.",
            }
        ],
        words=[
            {
                "session_zid": z_valid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "cat",
                "lemma": "cat",
                "word_destination": "кот",
            }
        ],
    )
    db.save_session_bundle(
        session={
            "zid": z_fail_sent,
            "slug": "cat-sat",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "The cat sat.",
        },
        sentences=[
            {
                "session_zid": z_fail_sent,
                "sentence_index": 1,
                "sentence_source": "The cat sat.",
                "sentence_destination": "[FAILED]",
            }
        ],
        words=[],
    )
    db.save_session_bundle(
        session={
            "zid": z_fail_word,
            "slug": "cat-sat",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "The cat sat.",
        },
        sentences=[
            {
                "session_zid": z_fail_word,
                "sentence_index": 1,
                "sentence_source": "The cat sat.",
                "sentence_destination": "Кот сел.",
            }
        ],
        words=[
            {
                "session_zid": z_fail_word,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "cat",
                "lemma": "cat",
                "word_destination": "HTTP 429 Too Many Requests",
            }
        ],
    )
    db.save_session_bundle(
        session={
            "zid": z_blank_tgt,
            "slug": "blank-target",
            "source_language": "en",
            "target_language": "",
            "text_mode": "single",
            "source_raw_text": "Blank target text.",
        },
        sentences=[
            {
                "session_zid": z_blank_tgt,
                "sentence_index": 1,
                "sentence_source": "Blank target text.",
                "sentence_destination": "Перевод.",
            }
        ],
        words=[],
    )
    db.save_session_bundle(
        session={
            "zid": z_punct_only,
            "slug": "punct-only",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "...",
        },
        sentences=[
            {
                "session_zid": z_punct_only,
                "sentence_index": 1,
                "sentence_source": "...",
                "sentence_destination": "...",
            }
        ],
        words=[],
    )

    # Reject blank target_language inputs
    assert adapter.get_cached_session(
        "cat-sat", "en", 86400, source_raw_text="The cat sat.", target_language="", text_mode="single"
    ) is None
    assert adapter.get_cached_session(
        "cat-sat", "en", 86400, source_raw_text="The cat sat.", target_language="   ", text_mode="single"
    ) is None

    # Reject stored blank target_language even if caller omits target_language
    assert adapter.get_cached_session(
        "blank-target", "en", 86400, source_raw_text="Blank target text.", text_mode="single"
    ) is None

    # Skip newer stored-failure sessions and serve older valid session
    hit = adapter.get_cached_session(
        "cat-sat", "en", 86400, source_raw_text="The cat sat.", target_language="ru", text_mode="single"
    )
    assert hit is not None and hit["session"]["zid"] == z_valid

    # When only failed session matches a text, return None
    z_only_fail = "20261210081006"
    db.save_session_bundle(
        session={
            "zid": z_only_fail,
            "slug": "only-fail",
            "source_language": "en",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Only broken.",
        },
        sentences=[
            {
                "session_zid": z_only_fail,
                "sentence_index": 1,
                "sentence_source": "Only broken.",
                "sentence_destination": "[Translation Error: timeout]",
            }
        ],
        words=[],
    )
    assert adapter.get_cached_session(
        "only-fail", "en", 86400, source_raw_text="Only broken.", target_language="ru", text_mode="single"
    ) is None

    # Contextual mode must NOT match candidate normalizing to "" ("...")
    assert adapter.get_cached_session(
        "unrelated",
        "en",
        86400,
        source_raw_text="Brand new unrelated sentence.",
        target_language="ru",
        text_mode="single",
        sentence_match_strategy="contextual",
    ) is None


def test_find_sentence_by_strategy_scans_past_60_failures_and_rejects_empty_contextual(tmp_path: Path):
    db = KardenwortDB(db_path=tmp_path / "strategy_scan.db", migrations_dir=MIGRATIONS_DIR)
    db.run_migrations()

    # Oldest valid match at index 0
    valid_zid = "20261210082000"
    db.save_session_bundle(
        session={
            "zid": valid_zid,
            "slug": "valid-oldest",
            "source_language": "en",
            "target_language": "ru",
            "source_raw_text": "Repeated exact sentence.",
            "created_at": "2026-12-01T00:00:00+00:00",
        },
        sentences=[
            {
                "session_zid": valid_zid,
                "sentence_index": 1,
                "sentence_source": "Repeated exact sentence.",
                "sentence_destination": "Повторяющееся точное предложение.",
            }
        ],
        words=[],
    )

    # 60 newer stored-failure rows on top of the valid row (> exact_cap of 50)
    for idx in range(1, 61):
        fzid = f"20261210082{idx:03d}"
        marker = "[FAILED]" if idx % 2 == 0 else "HTTP 429 Too Many Requests"
        db.save_session_bundle(
            session={
                "zid": fzid,
                "slug": f"fail-{idx}",
                "source_language": "en",
                "target_language": "ru",
                "source_raw_text": "Repeated exact sentence.",
                "created_at": f"2026-12-02T00:{idx // 60:02d}:{idx % 60:02d}+00:00",
            },
            sentences=[
                {
                    "session_zid": fzid,
                    "sentence_index": 1,
                    "sentence_source": "Repeated exact sentence.",
                    "sentence_destination": marker,
                }
            ],
            words=[],
        )

    # Punctuation-only stored row that normalizes to ""
    db.save_session_bundle(
        session={
            "zid": "20261210082999",
            "slug": "punct-row",
            "source_language": "en",
            "target_language": "ru",
            "source_raw_text": "???",
            "created_at": "2026-12-03T00:00:00+00:00",
        },
        sentences=[
            {
                "session_zid": "20261210082999",
                "sentence_index": 1,
                "sentence_source": "???",
                "sentence_destination": "Неверный контекст.",
            }
        ],
        words=[],
    )

    hits = db.find_sentence_by_strategy(
        "Repeated exact sentence.",
        language="en",
        target_language="ru",
        strategy="checksum",
        allow_fallback=False,
        limit=1,
    )
    assert len(hits) == 1
    assert hits[0]["session_zid"] == valid_zid
    assert hits[0]["sentence_destination"] == "Повторяющееся точное предложение."

    ctx_hits = db.find_sentence_by_strategy(
        "Completely distinct query sentence.",
        language="en",
        target_language="ru",
        strategy="contextual",
        limit=5,
    )
    assert ctx_hits == []


# =============================================================================
# 2.3: Residual backend regressions (TSV wordfill alias, Tier-1 error, prefs, enrichment, TSV gender, AST)
# =============================================================================
def test_cli_wordfill_provenance_multi_sentence_tsv_preserves_token_order_zero():
    headers = ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordDestination"]
    data_rows = [
        ["0", "1", "Haus", ""],
        ["0", "2", "Baum", ""],
    ]
    row_provenances = {}
    occurrence_provenances = {}
    matched_entries = [
        (0, [("word_destination", 3, "дом")], "corpus:wordfill:s1", None),
        (1, [("word_destination", 3, "дерево")], "corpus:wordfill:s2", None),
    ]

    desk._apply_cli_wordfill_entries(
        data_rows=data_rows,
        headers=headers,
        matched_entries=matched_entries,
        col_token_order=0,
        row_provenances=row_provenances,
        occurrence_provenances=occurrence_provenances,
        occurrence_keys=None,
        is_sqlite=False,
    )

    assert row_provenances[0] == "corpus:wordfill:s1"
    assert row_provenances["0"] == "corpus:wordfill:s1"
    assert row_provenances[1] == "corpus:wordfill:s2"
    assert row_provenances["1"] == "corpus:wordfill:s2"


def test_translate_lemmas_fast_path_tier1_empty_slot_preserves_translation_exception(monkeypatch):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "pipeline": {
                "lemma_provider_chain": "google",
                "failover_strategy": "strict",
                "fast_connectivity_check_ips": "",
            }
        }
    )

    expected_err = desk.TranslationException(
        "Rate limited on single fallback",
        envelope={"code": "ERR_RATE_LIMITED", "provider": "google"},
    )

    def fake_translate_text(text, source, target, config, resolved_paths, provider, **kwargs):
        if ";" in text:
            # Force Tier 0 semicolon misalignment so execution falls into Tier 1 numbered batch
            return desk.ProvenanceString("misaligned_single_chunk", provenance="live:google")
        if text.startswith("1. "):
            # Tier 1 returns slot 1 populated and slot 2 empty -> triggers _translate_single("Baum")
            return desk.ProvenanceString("1. дом\n2. ", provenance="live:google")
        if text == "Baum":
            raise expected_err
        return desk.ProvenanceString("дом", provenance="live:google")

    monkeypatch.setattr(desk, "translate_text", fake_translate_text)
    monkeypatch.setattr(desk, "is_provider_cooled_down", lambda *a, **kw: False)

    result = desk.translate_lemmas_fast_path(["Haus", "Baum"], "de", "ru", cfg, {}, "google")
    assert result["Haus"] == "дом"
    assert str(result["Baum"]) == ""
    assert result.error is expected_err


def test_write_legacy_language_patches_both_settings_and_ui_sections(tmp_path: Path):
    ini_path = tmp_path / "config.ini"
    ini_path.write_text(
        "[settings]\n"
        "default_language = en\n"
        "other = 1\n\n"
        "[ui]\n"
        "theme = dark\n"
        "default_language = en\n",
        encoding="utf-8",
    )

    assert preferences.write_legacy_language("de", tmp_path) is True

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(ini_path, encoding="utf-8")
    assert cfg.get("settings", "default_language") == "de"
    assert cfg.get("ui", "default_language") == "de"


def test_enrichment_role_identity_fields_case_insensitive_and_none_safe():
    roles = {"sentence_index": "Custom_Sent_Idx", "word_translation": "WordDestination"}

    # None in original matches empty/None in result without false 'None' drift
    original = {"Custom_Sent_Idx": None, "TokenOrder": 0, "WordDestination": ""}
    item = {"customsentidx": None, "tokenorder": "0", "WordDestination": "дом"}
    checked = enrichment.checked_fields(item, original, set(item), roles=roles)
    assert checked["WordDestination"] == "дом"

    # Case-varied identity mutation must still fail fast
    mutated = {"customsentidx": "2", "WordDestination": "дом"}
    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.checked_fields(mutated, {"Custom_Sent_Idx": "1"}, set(mutated), roles=roles)

    mutated_tok = {"TOKENORDER": "9", "WordDestination": "дом"}
    with pytest.raises(reword.InvalidRewordTarget):
        enrichment.checked_fields(mutated_tok, {"TokenOrder": "0"}, set(mutated_tok), roles=roles)


def test_core_edit_save_tsv_normalizes_gender_identically_to_sqlite(tmp_path: Path):
    cfg, resolved_paths, _ = _make_sqlite_env(tmp_path)
    cfg.set("storage", "backend", "tsv")
    resolved_paths["storage_backend"] = "tsv"

    tsv_path = resolved_paths["results_dir"] / "20261210083001-gender.de.tsv"
    tsv_path.write_text(
        "TokenOrder\tSentenceSourceIndex\tWordSource\tWordDestination\tWordSourceGender\tDeskSelected\n"
        "0\t1\tHaus\tдом\t\t0\n",
        encoding="utf-8",
    )

    desk.core_edit_save(
        tsv_path,
        [{"row_id": 0, "column": "WordSourceGender", "value": "Masculine"}],
        cfg,
        resolved_paths,
        zid="20261210083001",
    )
    _, headers, rows = desk.load_tsv_rows(tsv_path)
    assert rows[0][headers.index("WordSourceGender")] == "m"

    desk.core_edit_save(
        tsv_path,
        [{"row_id": 0, "column": "WordSourceGender", "value": "f."}],
        cfg,
        resolved_paths,
        zid="20261210083001",
    )
    _, headers, rows = desk.load_tsv_rows(tsv_path)
    assert rows[0][headers.index("WordSourceGender")] == "f"

    desk.core_edit_save(
        tsv_path,
        [{"row_id": 0, "column": "WordSourceGender", "value": ""}],
        cfg,
        resolved_paths,
        zid="20261210083001",
    )
    _, headers, rows = desk.load_tsv_rows(tsv_path)
    assert rows[0][headers.index("WordSourceGender")] == ""


def test_decomposed_helpers_cc_ceiling_silent_excepts_and_storage_comments():
    desk_tree = ast.parse((ROOT_DIR / "kardenwort_desk.py").read_text(encoding="utf-8-sig"))
    db_tree = ast.parse((ROOT_DIR / "kardenwort_db.py").read_text(encoding="utf-8-sig"))

    desk_checked = {
        "_read_sbc_str_opt",
        "_read_sbc_int_opt",
        "_build_role_header_to_canonical_map",
        "_canonicalize_batch_update_fields",
        "_canonicalize_batch_update_item",
        "_has_stored_failure_in_fields",
        "_bundle_has_stored_translation_failure",
        "_parse_row_nonneg_int",
        "_lookup_row_coord",
        "_is_gender_edit_column",
        "_tsv_bundle_column_spec",
        "_tsv_bundle_known_cols",
        "_tsv_row_col_val",
        "_nonempty_or_none",
        "_parse_tsv_int_or_default",
        "_resolve_tsv_sentence_index",
        "_build_tsv_sentence_record",
        "_tsv_word_core_fields",
        "_tsv_word_study_fields",
        "_extract_tsv_row_extra_fields",
        "_extract_tsv_rows_bundle_parts",
    }
    desk_funcs = {
        node.name: _ast_complexity(node)
        for node in ast.walk(desk_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in desk_checked
    }
    assert set(desk_funcs) == desk_checked
    assert max(desk_funcs.values()) <= 7, desk_funcs

    db_funcs = {
        node.name: _ast_complexity(node)
        for node in ast.walk(db_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "_collect_exact_lookup_rows"
    }
    assert db_funcs == {"_collect_exact_lookup_rows": db_funcs["_collect_exact_lookup_rows"]}
    assert db_funcs["_collect_exact_lookup_rows"] <= 7, db_funcs

    # Confirm zero silent `except Exception: pass` in the 6 targeted cooldown/migration functions
    targeted_names = {
        "_get_shared_cooldown_file_path",
        "_load_shared_cooldowns",
        "_save_shared_cooldowns",
        "is_provider_cooled_down",
        "get_provider_cooldown_remaining",
        "migrate_tsv_to_sqlite",
    }
    for node in ast.walk(desk_tree):
        if isinstance(node, ast.FunctionDef) and node.name in targeted_names:
            for sub in ast.walk(node):
                if isinstance(sub, ast.ExceptHandler):
                    assert not (len(sub.body) == 1 and isinstance(sub.body[0], ast.Pass)), (
                        f"Silent except-pass found in {node.name} at line {sub.lineno}"
                    )

    # Verify [storage] comments match across config.ini and config.ini.template
    for cfg_name in ("config.ini", "config.ini.template"):
        text = (ROOT_DIR / cfg_name).read_text(encoding="utf-8")
        assert "sqlite (relational DB, template default) or tsv (flat-file, runtime fallback if omitted)" in text
        assert "SQLite storage operations fail fast rather than silently falling back to TSV" in text
