"""Canonical integration suite for project hierarchy, Admin trash/purge, export, and router parity.

Covers UC-08 and UC-12 on real isolated SQLite and TSV workspaces with zero DB mocks
and zero sleeps.
"""
from __future__ import annotations

import configparser
import json
from pathlib import Path
from typing import Any, Sequence

import pytest

from kardenwort_db import KardenwortDB
import kardenwort_desk as desk
from kardenwort_desk import (
    ErrorCode,
    SqliteStorageAdapter,
    StorageRouter,
    StructuredError,
    TsvStorageAdapter,
    aggregate_project_materials,
    get_storage_adapter,
    load_config,
    resolve_project_deck_path,
    synthesize_project_deck_descriptions,
    synthesize_project_materials,
)


ROOT_DIR = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = ROOT_DIR / "schemas" / "migrations"

EXPORT_MAPPING = (
    "[fields]\n"
    "TokenOrder\n"
    "SentenceSourceIndex\n"
    "SentenceSource\n"
    "SentenceDestination\n"
    "Quotation\n"
    "WordSource\n"
    "WordSourceInflectedForm\n"
    "WordDestination\n"
    "WordSourceGender\n"
    "DeskSelected\n"
    "Deck\n\n"
    "[desk_columns]\n"
    "Quotation=quotation\n"
    "WordSource=lemma\n"
    "WordSourceInflectedForm=inflected\n"
    "SentenceSourceIndex=sentence_index\n"
    "SentenceSource=sentence_source\n"
    "SentenceDestination=sentence_destination\n"
    "WordDestination=word_translation\n"
    "WordSourceGender=gender\n"
    "DeskSelected=selected\n\n"
    "[desk_editable]\n"
    "editable_columns=WordSource,WordDestination,WordSourceGender,DeskSelected\n"
)


def _make_project_env(
    tmp_path: Path,
    *,
    export_selection_mode: str = "selected",
    mapping_text: str | None = None,
) -> dict[str, Any]:
    db_file = tmp_path / "data" / "kardenwort.db"
    results_dir = tmp_path / "results"
    favorites_dir = tmp_path / "favorites"
    results_dir.mkdir(parents=True, exist_ok=True)
    favorites_dir.mkdir(parents=True, exist_ok=True)
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(mapping_text or EXPORT_MAPPING, encoding="utf-8")

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "storage": {
                "backend": "sqlite",
                "sqlite_db_path": str(db_file),
                "cache_ttl_seconds": "86400",
            },
            "settings": {
                "default_language": "de",
                "default_target_language": "ru",
                "anki_mapping_file": str(mapping_path),
                "export_selection_mode": export_selection_mode,
                "save_to_favorites_on_export": "true",
                "send_to_anki_after_export": "false",
            },
        }
    )
    resolved_paths: dict[str, Any] = {
        "base_dir": tmp_path,
        "sqlite_db_path": db_file,
        "db_path": str(db_file),
        "results_dir": results_dir,
        "favorites_output_dir": favorites_dir,
        "anki_mapping_file": mapping_path,
        "migrations_dir": MIGRATIONS_DIR,
    }
    db = KardenwortDB(db_path=db_file, migrations_dir=MIGRATIONS_DIR, resolved_paths=resolved_paths)
    db.run_migrations()
    adapter = SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths, db_path=db_file)
    return {
        "config": cfg,
        "db": db,
        "adapter": adapter,
        "resolved_paths": resolved_paths,
        "favorites_dir": favorites_dir,
        "results_dir": results_dir,
    }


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
        c1 = conn.execute(
            "SELECT COUNT(*) FROM client_view_state WHERE session_zid = ?;", (session_zid,)
        ).fetchone()[0]
        c2 = conn.execute(
            "SELECT COUNT(*) FROM session_provider_state WHERE session_zid = ?;", (session_zid,)
        ).fetchone()[0]
        c3 = conn.execute(
            "SELECT COUNT(*) FROM save_receipts WHERE session_zid = ?;", (session_zid,)
        ).fetchone()[0]
    return c1, c2, c3


# =============================================================================
# 1. Project Hierarchy, Linking, Synthesis & Aggregation
# =============================================================================

def test_project_hierarchy_linking_synthesis_and_aggregation(tmp_path: Path):
    env = _make_project_env(tmp_path)
    db: KardenwortDB = env["db"]
    adapter: SqliteStorageAdapter = env["adapter"]
    cfg = env["config"]
    resolved_paths = env["resolved_paths"]

    root_id = db.create_project(title="Root", description="Root overview", slug="root")
    chap1_id = db.create_project(title="Chapter 1", parent_id=root_id, description="First chapter")
    lesson_a_id = db.create_project(title="Lesson A", parent_id=chap1_id, description="Opening lesson")
    chap2_id = db.create_project(title="Chapter 2", parent_id=root_id, description="Second chapter")

    path_titles = [node["title"] for node in db.get_project_path(lesson_a_id)]
    assert path_titles == ["Root", "Chapter 1", "Lesson A"]
    assert resolve_project_deck_path(lesson_a_id, db, language="German") == "German::Root::Chapter 1::Lesson A"

    tree = db.get_project_tree(root_id)
    assert len(tree) == 1
    assert tree[0]["title"] == "Root"
    assert len(tree[0]["children"]) == 2

    # Session 1: legacy sentence_index=0 row + extra_fields NoteAlpha
    s1_zid = "20261214110001"
    db.save_session_bundle(
        session={
            "zid": s1_zid,
            "slug": "lesson-a",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Die Sonne scheint.",
        },
        sentences=[
            {
                "session_zid": s1_zid,
                "sentence_index": 0,
                "sentence_source": "Die Sonne scheint.",
                "sentence_destination": "Solntse svetit.",
            }
        ],
        words=[
            {
                "session_zid": s1_zid,
                "sentence_index": 0,
                "token_order": 0,
                "quotation": "Sonne",
                "lemma": "Sonne",
                "word_destination": "solntse",
                "selected": 1,
                "extra_fields": {"NoteAlpha": "alpha-val"},
            }
        ],
    )

    # Session 2: normal sentence_index=1 row + distinct extra_fields NoteBeta
    s2_zid = "20261214110002"
    db.save_session_bundle(
        session={
            "zid": s2_zid,
            "slug": "chap-2",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Der Mond leuchtet.",
        },
        sentences=[
            {
                "session_zid": s2_zid,
                "sentence_index": 1,
                "sentence_source": "Der Mond leuchtet.",
                "sentence_destination": "Luna svetit.",
            }
        ],
        words=[
            {
                "session_zid": s2_zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Mond",
                "lemma": "Mond",
                "word_destination": "luna",
                "selected": 1,
                "extra_fields": {"NoteBeta": "beta-val"},
            }
        ],
    )

    # Link, reorder, and verify unlink on a temporary third session
    s3_zid = "20261214110003"
    adapter.save_session(
        session_zid=s3_zid,
        slug="temp-unlink",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Stern.",
        sentences=[{"sentence_index": 1, "sentence_source": "Stern.", "sentence_destination": "Zvezda."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Stern", "lemma": "Stern", "selected": 1}],
    )
    assert db.link_session_to_project(lesson_a_id, s1_zid, order_index=0) is True
    assert db.link_session_to_project(lesson_a_id, s3_zid, order_index=1) is True
    assert db.reorder_project_sessions(lesson_a_id, [s3_zid, s1_zid]) is True
    ordered_zids = [s["session_zid"] for s in db.get_project_sessions(lesson_a_id)]
    assert ordered_zids == [s3_zid, s1_zid]
    assert db.unlink_session_from_project(lesson_a_id, s3_zid) is True
    assert [s["session_zid"] for s in db.get_project_sessions(lesson_a_id)] == [s1_zid]
    assert db.link_session_to_project(chap2_id, s2_zid, order_index=0) is True

    # Synthesize project materials: unions extra_fields and shifts legacy sentence_index=0 -> >= 1
    synth = synthesize_project_materials(
        root_id,
        db=db,
        config=cfg,
        resolved_paths=resolved_paths,
        language="de",
        enrich_headings=False,
    )
    assert synth["ok"] is True
    assert synth["total_sessions"] == 2
    synth_headers = synth["headers"]
    assert "NoteAlpha" in synth_headers
    assert "NoteBeta" in synth_headers

    s_idx_col = synth_headers.index("SentenceSourceIndex")
    q_col = synth_headers.index("Quotation")
    note_a_col = synth_headers.index("NoteAlpha")
    note_b_col = synth_headers.index("NoteBeta")
    synth_rows_by_word = {row[q_col]: row for row in synth["data_rows"]}
    assert set(synth_rows_by_word.keys()) == {"Sonne", "Mond"}
    assert int(synth_rows_by_word["Sonne"][s_idx_col]) >= 1
    assert int(synth_rows_by_word["Mond"][s_idx_col]) >= 1
    assert synth_rows_by_word["Sonne"][s_idx_col] != synth_rows_by_word["Mond"][s_idx_col]
    assert synth_rows_by_word["Sonne"][note_a_col] == "alpha-val"
    assert synth_rows_by_word["Mond"][note_b_col] == "beta-val"

    # Persisting synthesized session links synthesized_project_id cleanly
    # Step 7.16 coherence policy: pass authoritative heading+member sentences matching source_raw_text.
    synth_zid = "20261214110099"
    adapter.save_session(
        session_zid=synth_zid,
        slug=synth["slug"],
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text=synth["source_raw_text"],
        sentences=[{**s, "session_zid": synth_zid} for s in synth["sentences"]],
        headers=synth_headers,
        data_rows=synth["data_rows"],
        synthesized_project_id=root_id,
        save_mode="replace",
    )
    synth_session = db.get_session(synth_zid)
    assert synth_session is not None
    assert synth_session["synthesized_project_id"] == root_id

    # Aggregate project materials: hierarchical Deck + companion JSON deck_descriptions
    descriptions = synthesize_project_deck_descriptions(root_id, db, language="German")
    assert descriptions["German::Root"] == "Root overview"
    assert descriptions["German::Root::Chapter 1::Lesson A"] == "Opening lesson"
    assert descriptions["German::Root::Chapter 2"] == "Second chapter"

    agg = aggregate_project_materials(
        project_id=root_id,
        config=cfg,
        resolved_paths=resolved_paths,
        language="German",
    )
    assert agg["ok"] is True
    assert agg["total_sessions"] == 2
    assert agg["total_words"] == 2

    tsv_path = Path(agg["tsv_path"])
    json_path = Path(agg["json_path"])
    assert tsv_path.is_file() and json_path.is_file()
    meta = json.loads(json_path.read_text(encoding="utf-8"))
    assert meta["deck_descriptions"]["German::Root::Chapter 1::Lesson A"] == "Opening lesson"

    lines = tsv_path.read_text(encoding="utf-8").strip().splitlines()
    data_lines = [line for line in lines if not line.startswith("#")]
    agg_headers = data_lines[0].split("\t")
    q_idx = agg_headers.index("Quotation")
    d_idx = agg_headers.index("Deck")
    deck_by_word = {row.split("\t")[q_idx]: row.split("\t")[d_idx] for row in data_lines[1:]}
    assert deck_by_word["Sonne"] == "German::Root::Chapter 1::Lesson A"
    assert deck_by_word["Mond"] == "German::Root::Chapter 2"


# =============================================================================
# 2. Admin Soft-Delete, Restore, Purge Trash & Synthesized Snapshot Exclusion
# =============================================================================

def test_synthesized_sessions_excluded_from_trash_telemetry_wordfill_lookup_and_cross_pollinate(tmp_path: Path):
    env = _make_project_env(tmp_path)
    db: KardenwortDB = env["db"]
    adapter: SqliteStorageAdapter = env["adapter"]

    proj_id = db.create_project(title="Synth Isolation")
    synth_zid = "20261214111001"
    normal_zid = "20261214111002"
    target_zid = "20261214111003"

    db.save_session_bundle(
        session={
            "zid": synth_zid,
            "slug": "synth-snap",
            "source_language": "de",
            "target_language": "ru",
            "source_raw_text": "Sonderwort Satz.",
            "synthesized_project_id": proj_id,
        },
        sentences=[
            {
                "session_zid": synth_zid,
                "sentence_index": 1,
                "sentence_source": "Sonderwort Satz.",
                "sentence_destination": "Synth translation.",
            }
        ],
        words=[
            {
                "session_zid": synth_zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Sonderwort",
                "lemma": "Sonderwort",
                "word_destination": "synth-only-translation",
            }
        ],
    )
    db.save_session_bundle(
        session={
            "zid": target_zid,
            "slug": "target-sess",
            "source_language": "de",
            "target_language": "ru",
            "source_raw_text": "Sonderwort Satz.",
        },
        sentences=[{"session_zid": target_zid, "sentence_index": 1, "sentence_source": "Sonderwort Satz."}],
        words=[
            {
                "session_zid": target_zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Sonderwort",
                "lemma": "Sonderwort",
            }
        ],
    )
    db.save_session_bundle(
        session={
            "zid": normal_zid,
            "slug": "normal-del",
            "source_language": "de",
            "target_language": "ru",
            "source_raw_text": "Normaler Satz.",
        },
        sentences=[{"session_zid": normal_zid, "sentence_index": 1, "sentence_source": "Normaler Satz."}],
        words=[],
    )

    # Active synthesized snapshot is excluded from wordfill, sentence lookup, telemetry, and cross-pollination
    assert db.find_wordfill_candidates("Sonderwort", language="de", target_language="ru") == []
    assert db.find_sentence_by_strategy("Sonderwort Satz.", language="de", target_language="ru") == []

    headers = ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "WordDestination"]
    rows = [["0", "1", "Sonderwort Satz.", "Sonderwort", "Sonderwort", ""]]
    mapping = desk.load_anki_mapping(env["resolved_paths"]["anki_mapping_file"])
    role_fields = desk.get_role_fields(mapping, headers)
    desk.cross_pollinate_from_siblings(
        env["results_dir"] / f"{target_zid}-target-sess.de.tsv",
        rows,
        headers,
        role_fields,
        storage_adapter=adapter,
        is_sqlite=True,
    )
    assert rows[0][headers.index("WordDestination")] == ""

    # Soft-deleting both normal and project excludes synthesized snapshot from get_deleted_sessions & telemetry
    assert db.soft_delete_session(normal_zid) is True
    assert db.soft_delete_project(proj_id) is True
    deleted_zids = [s["zid"] for s in db.get_deleted_sessions()]
    assert deleted_zids == [normal_zid]
    assert db.get_telemetry()["deleted_sessions"] == 1


def test_admin_session_and_project_trash_restore_delete_and_post_cascade_purge(tmp_path: Path):
    env = _make_project_env(tmp_path)
    db: KardenwortDB = env["db"]

    # Batch session soft-delete, restore, and aged purge
    s_old = "20261214112001"
    s_keep = "20261214112002"
    for szid in (s_old, s_keep):
        db.save_session_bundle(
            session={
                "zid": szid,
                "slug": f"sess-{szid}",
                "source_language": "de",
                "target_language": "ru",
                "source_raw_text": f"Text {szid}.",
            },
            sentences=[{"session_zid": szid, "sentence_index": 1, "sentence_source": f"Text {szid}."}],
            words=[],
        )
        _seed_runtime_state(db, szid)

    soft_deleted = db.soft_delete_sessions_batch_returning(session_zids=[s_old, s_keep])
    assert set(soft_deleted) == {s_old, s_keep}
    assert db.restore_session(s_keep) is True
    assert db.get_session(s_keep) is not None

    with db.get_connection() as conn:
        conn.execute("UPDATE sessions SET deleted_at = datetime('now', '-45 days') WHERE zid = ?;", (s_old,))
    purged_sessions = db.purge_deleted_sessions_returning(older_than_days=30)
    assert purged_sessions == [s_old]
    assert _runtime_state_counts(db, s_old) == (0, 0, 0)

    # Project tree 1: soft-delete -> restore_project(child, restore_parents=True) leaves zero stranded snapshots
    p1_parent = db.create_project(title="Book 1")
    p1_child = db.create_project(title="Chapter 1", parent_id=p1_parent)
    s_p1, s_c1 = "20261214112011", "20261214112012"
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
    assert _runtime_state_counts(db, s_p1) == (0, 0, 0)
    assert _runtime_state_counts(db, s_c1) == (0, 0, 0)

    assert db.restore_project(p1_child, restore_parents=True) is True
    assert db.get_project(p1_parent) is not None
    assert db.get_project(p1_child) is not None
    with db.get_connection(read_only=True) as conn:
        stranded = conn.execute(
            "SELECT zid FROM sessions WHERE synthesized_project_id IN (?, ?) AND deleted_at IS NOT NULL;",
            (p1_parent, p1_child),
        ).fetchall()
    assert stranded == []

    # Project tree 2: delete_project cleans cascaded child synthesized session & runtime state
    p2_parent = db.create_project(title="Book 2")
    p2_child = db.create_project(title="Chapter 2", parent_id=p2_parent)
    s_p2, s_c2 = "20261214112021", "20261214112022"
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
            words=[{"session_zid": szid, "sentence_index": 1, "token_order": 0, "quotation": "W", "lemma": "W"}],
        )
        _seed_runtime_state(db, szid)

    assert db.delete_project(p2_parent) is True
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT zid FROM sessions WHERE zid IN (?, ?);", (s_p2, s_c2)).fetchall() == []
        assert conn.execute("SELECT id FROM words WHERE session_zid IN (?, ?);", (s_p2, s_c2)).fetchall() == []
    assert _runtime_state_counts(db, s_p2) == (0, 0, 0)
    assert _runtime_state_counts(db, s_c2) == (0, 0, 0)

    # Project tree 3: purge_deleted_projects(older_than_days=30) sweeps cascaded recent child too
    p3_parent = db.create_project(title="Book 3")
    p3_child = db.create_project(title="Chapter 3", parent_id=p3_parent)
    s_p3, s_c3 = "20261214112031", "20261214112032"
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
        conn.execute("UPDATE projects SET deleted_at = datetime('now', '-40 days') WHERE id = ?;", (p3_parent,))
        conn.execute("UPDATE projects SET deleted_at = datetime('now', '-5 days') WHERE id = ?;", (p3_child,))
        conn.execute("UPDATE sessions SET deleted_at = datetime('now', '-40 days') WHERE zid = ?;", (s_p3,))
        conn.execute("UPDATE sessions SET deleted_at = datetime('now', '-5 days') WHERE zid = ?;", (s_c3,))

    assert db.purge_deleted_projects(older_than_days=30) >= 1
    with db.get_connection(read_only=True) as conn:
        assert conn.execute("SELECT id FROM projects WHERE id IN (?, ?);", (p3_parent, p3_child)).fetchall() == []
        assert conn.execute("SELECT zid FROM sessions WHERE zid IN (?, ?);", (s_p3, s_c3)).fetchall() == []
    assert _runtime_state_counts(db, s_p3) == (0, 0, 0)
    assert _runtime_state_counts(db, s_c3) == (0, 0, 0)


# =============================================================================
# 3. Contextual Anki / Favorites Occurrence Export
# =============================================================================

def test_export_favorites_line1_header_newline_sanitization_modes_and_guards(tmp_path: Path):
    env = _make_project_env(tmp_path)
    db: KardenwortDB = env["db"]
    adapter: SqliteStorageAdapter = env["adapter"]
    cfg = env["config"]
    fav_dir: Path = env["favorites_dir"]

    root_id = db.create_project(title="RootDeck")
    child_id = db.create_project(title="ChildDeck", parent_id=root_id)
    zid = "20261214113001"
    adapter.save_session(
        session_zid=zid,
        slug="multiline-export",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Line1\r\nLine2. Second\nSentence.",
        sentences=[
            {
                "sentence_index": 1,
                "sentence_source": "Line1\r\nLine2.",
                "sentence_destination": "Stroka1\nStroka2.",
            },
            {
                "sentence_index": 2,
                "sentence_source": "Second\rSentence.",
                "sentence_destination": "Vtoroe\r\nPredlozhenie.",
            },
        ],
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Alpha",
                "lemma": "Alpha",
                "word_destination": "alfa\r\nline",
                "selected": 1,
            },
            {
                "sentence_index": 2,
                "token_order": 0,
                "quotation": "Beta",
                "lemma": "Beta",
                "word_destination": "beta\nline",
                "selected": 0,
            },
        ],
    )
    assert db.link_session_to_project(child_id, zid) is True

    # 1. Export selected via target_coordinates: Line-1 header, sanitized cells, hierarchical Deck
    res_sel = adapter.export_favorites(
        zid,
        language="German",
        target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
    )
    assert res_sel["delivery_state"] == "favorites_saved"
    assert res_sel["exported_count"] == 1
    sel_files = sorted(fav_dir.glob("*.tsv"))
    assert len(sel_files) == 1
    raw_lines = sel_files[0].read_text(encoding="utf-8").splitlines()
    assert not raw_lines[0].startswith("#")
    assert len(raw_lines) == 2
    headers = raw_lines[0].split("\t")
    cells = raw_lines[1].split("\t")
    assert cells[headers.index("Quotation")] == "Alpha"
    assert cells[headers.index("Deck")] == "German::RootDeck::ChildDeck"
    assert "\n" not in cells[headers.index("WordDestination")]
    assert "\r" not in cells[headers.index("SentenceSource")]
    sel_files[0].unlink()

    # 2. export_selection_mode = unselected exports Beta only
    cfg.set("settings", "export_selection_mode", "unselected")
    res_unsel = adapter.export_favorites(
        zid,
        language="German",
        target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
    )
    assert res_unsel["exported_count"] == 1
    unsel_files = sorted(fav_dir.glob("*.tsv"))
    assert len(unsel_files) == 1
    unsel_lines = unsel_files[0].read_text(encoding="utf-8").splitlines()
    assert len(unsel_lines) == 2
    assert unsel_lines[1].split("\t")[unsel_lines[0].split("\t").index("Quotation")] == "Beta"
    unsel_files[0].unlink()

    # 3. export_selection_mode = all exports both Alpha and Beta
    cfg.set("settings", "export_selection_mode", "all")
    res_all = adapter.export_favorites(
        zid,
        language="German",
        target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
    )
    assert res_all["exported_count"] == 2
    all_files = sorted(fav_dir.glob("*.tsv"))
    assert len(all_files) == 1
    all_lines = all_files[0].read_text(encoding="utf-8").splitlines()
    assert len(all_lines) == 3

    # 4. Empty selection returns status == "skipped" and writes no new file
    cfg.set("settings", "export_selection_mode", "selected")
    before_files = set(fav_dir.glob("*.tsv"))
    res_skip = adapter.export_favorites(zid, selected_row_ids=[], language="German")
    assert res_skip["status"] == "skipped"
    assert set(fav_dir.glob("*.tsv")) == before_files

    # 5. Cross-session or malformed target_coordinates fails fast with INVALID_PAYLOAD
    for bad_coords in (
        [{"session_zid": "20261214999999", "sentence_idx": 1, "token_order": 0}],
        [{"token_order": 0}],
    ):
        with pytest.raises(StructuredError) as bad_exc:
            adapter.export_favorites(zid, language="German", target_coordinates=bad_coords)
        assert bad_exc.value.error_code == ErrorCode.INVALID_PAYLOAD


# =============================================================================
# 4. SQLite vs TSV StorageRouter & get_storage_adapter Parity
# =============================================================================

def test_storage_router_backend_selection_readonly_guard_and_tsv_sqlite_parity(tmp_path: Path):
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(EXPORT_MAPPING, encoding="utf-8")

    # 1. Default backend is SQLite (Owner Item 11A); explicit TSV selects TsvStorageAdapter; override takes precedence
    cfg_default_path = tmp_path / "default.ini"
    cfg_default_path.write_text(
        "[settings]\ndefault_target_language = ru\nanki_mapping_file = ./anki-mapping.ini\n",
        encoding="utf-8",
    )
    cfg_default, paths_default, _, _ = desk.load_config(cfg_default_path)
    assert isinstance(get_storage_adapter(cfg_default, paths_default), SqliteStorageAdapter)
    assert isinstance(get_storage_adapter(cfg_default, paths_default, storage_override="tsv"), TsvStorageAdapter)

    cfg_tsv_path = tmp_path / "tsv.ini"
    cfg_tsv_path.write_text(
        "[settings]\ndefault_target_language = ru\nanki_mapping_file = ./anki-mapping.ini\n\n"
        "[storage]\nbackend = tsv\n",
        encoding="utf-8",
    )
    cfg_tsv, paths_tsv, _, _ = desk.load_config(cfg_tsv_path)
    assert isinstance(get_storage_adapter(cfg_tsv, paths_tsv), TsvStorageAdapter)
    assert isinstance(get_storage_adapter(cfg_tsv, paths_tsv, storage_override="sqlite"), SqliteStorageAdapter)

    cfg_sqlite_path = tmp_path / "sqlite.ini"
    cfg_sqlite_path.write_text(
        "[settings]\ndefault_target_language = ru\nanki_mapping_file = ./anki-mapping.ini\n\n"
        "[storage]\nbackend = sqlite\nsqlite_db_path = ./router.db\n",
        encoding="utf-8",
    )
    cfg_sqlite, paths_sqlite, _, _ = desk.load_config(cfg_sqlite_path)
    assert isinstance(get_storage_adapter(cfg_sqlite, paths_sqlite), SqliteStorageAdapter)
    assert isinstance(get_storage_adapter(cfg_sqlite, paths_sqlite, storage_override="tsv"), TsvStorageAdapter)

    # 2. read_only=True rejects unsupported backend with CONFIGURATION_ERROR
    bad_cfg = configparser.ConfigParser(interpolation=None)
    bad_cfg.read_dict({"storage": {"backend": "unsupported_engine"}})
    with pytest.raises(StructuredError) as cfg_err:
        get_storage_adapter(bad_cfg, {"storage_backend": "unsupported_engine"}, read_only=True)
    assert cfg_err.value.error_code == ErrorCode.CONFIGURATION_ERROR

    # 3. StorageRouter save/load/restore/TTL cache parity between SQLite and TSV
    results_dir = tmp_path / "parity_results"
    results_dir.mkdir(exist_ok=True)
    paths_sqlite["results_dir"] = results_dir
    paths_tsv["results_dir"] = results_dir
    paths_sqlite["anki_mapping_file"] = mapping_path
    paths_tsv["anki_mapping_file"] = mapping_path

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordDestination",
        "WordSourceGender",
        "DeskSelected",
        "Deck",
    ]
    rows = [
        ["0", "1", "Das Haus.", "Dom.", "Haus", "Haus", "Haus", "dom", "n", "1", ""],
        ["1", "1", "Das Haus.", "Dom.", "Frau", "Frau", "Frau", "zhenshchina", "f", "0", ""],
        ["2", "1", "Das Haus.", "Dom.", "Kind", "Kind", "Kind", "rebenok", "n", "0", ""],
    ]
    zid = "20261214114001"
    tsv_file = results_dir / f"{zid}-parity-test.de.tsv"

    sqlite_router = StorageRouter(config=cfg_sqlite, resolved_paths=paths_sqlite)
    tsv_router = StorageRouter(config=cfg_tsv, resolved_paths=paths_tsv)

    sqlite_router.save_session(
        session_zid=zid,
        slug="parity-test",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        headers=headers,
        data_rows=rows,
    )
    tsv_router.save_session(
        session_zid=zid,
        slug="parity-test",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        comments=[],
        headers=headers,
        data_rows=rows,
        working_tsv_path=tsv_file,
    )

    assert sqlite_router.load_session(zid) is not None
    assert tsv_router.load_session(zid, working_tsv_path=tsv_file) is not None
    assert sqlite_router.get_cached_session(
        "parity-test", "de", 300, source_raw_text="Das Haus.", target_language="ru", text_mode="single"
    ) is not None
    assert tsv_router.get_cached_session("parity-test", "de", 300, results_dir=results_dir) == tsv_file
    assert tsv_router.get_cached_session("parity-test", "de", 0, results_dir=results_dir) is None

    sq_restored = sqlite_router.restore_session(zid)
    tsv_restored = tsv_router.restore_session(zid, results_dir=results_dir)
    assert len(sq_restored["data_rows"]) == len(tsv_restored["data_rows"]) == 3

    # 4. core_edit_save gender normalization parity across SQLite and TSV
    deltas = [
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "WordSourceGender", "value": "Masculine"},
        {"row_id": 1, "sentence_idx": 1, "token_order": 1, "column": "WordSourceGender", "value": "f."},
        {"row_id": 2, "sentence_idx": 1, "token_order": 2, "column": "WordSourceGender", "value": "none"},
    ]
    desk.core_edit_save(zid, deltas, cfg_sqlite, paths_sqlite, language="de")
    desk.core_edit_save(tsv_file, deltas, cfg_tsv, paths_tsv, language="de")

    sq_after = sqlite_router.restore_session(zid)
    sq_g_idx = sq_after["headers"].index("WordSourceGender")
    sq_genders = [r[sq_g_idx] for r in sq_after["data_rows"]]

    _, tsv_headers, tsv_rows = desk.load_tsv_rows(tsv_file)
    tsv_g_idx = tsv_headers.index("WordSourceGender")
    tsv_genders = [r[tsv_g_idx] for r in tsv_rows]

    assert sq_genders == ["m", "f", ""]
    assert tsv_genders == ["m", "f", ""]


# =============================================================================
# 5. Merged Overview N-Card Export, AnkiConnectTwin & Admin Maintenance Routes
# =============================================================================


def test_merged_overview_n_card_export_and_ankiconnect_twin_contract(tmp_path: Path):
    """Step 7.5 Task 5.3: Item 1A Overview exports N distinct sentence cards and AnkiConnectTwin JSON-RPC works."""
    import urllib.request
    from tests.fixtures.sidecar_twins import ankiconnect_twin

    env = _make_project_env(tmp_path)
    adapter: SqliteStorageAdapter = env["adapter"]
    cfg = env["config"]
    paths = env["resolved_paths"]
    fav_dir: Path = env["favorites_dir"]

    zid = "20261216530001"
    sentences = [
        {"sentence_index": i, "sentence_source": f"Satz {i} Haus.", "sentence_destination": f"Дом {i}."}
        for i in (1, 2, 3)
    ]
    words = [
        {
            "sentence_index": i,
            "token_order": 0,
            "quotation": "Haus",
            "lemma": "Haus",
            "inflected_form": "Haus",
            "word_destination": f"дом-{i}",
            "selected": 0,
        }
        for i in (1, 2, 3)
    ]
    adapter.save_session(
        session_zid=zid,
        slug="overview-n-card",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="\n".join(s["sentence_source"] for s in sentences),
        sentences=sentences,
        words=words,
    )
    for s_idx in (1, 2, 3):
        assert adapter.update_word_selection(zid, s_idx, 0, True, overview=True) is True

    res = desk.core_export(zid, None, cfg, paths, language="de", overview=True)
    assert res["delivery_state"] == "favorites_saved"
    assert res["exported_count"] == 3
    exported_files = sorted(fav_dir.glob("*.tsv"))
    assert len(exported_files) == 1
    lines = exported_files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4  # 1 header + 3 distinct sentence-context occurrence cards
    hdr = lines[0].split("\t")
    sent_col = hdr.index("SentenceSource")
    assert [line.split("\t")[sent_col] for line in lines[1:]] == [
        "Satz 1 Haus.",
        "Satz 2 Haus.",
        "Satz 3 Haus.",
    ]

    # Exercise AnkiConnectTwin JSON-RPC wire contract over real loopback HTTP
    def _anki_rpc(url: str, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps({"action": action, "version": 6, "params": params or {}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    with ankiconnect_twin() as anki:
        assert _anki_rpc(anki.url, "version") == {"result": 6, "error": None}
        assert _anki_rpc(anki.url, "createDeck", {"deck": "German::Overview"})["error"] is None
        assert "German::Overview" in _anki_rpc(anki.url, "deckNames")["result"]
        note_ids = _anki_rpc(
            anki.url,
            "addNotes",
            {
                "notes": [
                    {
                        "deckName": "German::Overview",
                        "modelName": "Basic 20240218092126",
                        "fields": {"Front": f"Haus {i}", "Back": f"дом-{i}"},
                    }
                    for i in (1, 2, 3)
                ]
            },
        )["result"]
        assert len(note_ids) == 3
        found = _anki_rpc(anki.url, "findNotes", {"query": "дом-2"})["result"]
        assert len(found) == 1
        anki.fail_action("addNote", "duplicate note")
        assert _anki_rpc(anki.url, "addNote", {"note": {}})["error"] == "duplicate note"


def test_admin_http_import_tsv_backup_snapshot_dump_sql_and_vacuum(tmp_path: Path):
    """Step 7.5 Task 5.3: Admin HTTP /import-tsv, /backup/snapshot, /backup/dump.sql, and /db/vacuum."""
    import threading
    import time
    import urllib.request
    from kardenwort_controller import ControllerRequestHandler, ProcessSupervisor, SessionArbiter, _controller_runtime
    from kardenwort_state_runtime import refresh_preferences
    from tests.browser_test_server import create_browser_test_server

    env = _make_project_env(tmp_path)
    cfg = env["config"]
    paths = env["resolved_paths"]
    token = "admin-maint-test-token"
    cfg.read_dict({"server": {"enabled": "true", "host": "127.0.0.1", "port": "0", "api_key": token}})

    with _controller_runtime(create_browser_test_server(ControllerRequestHandler)) as server:
        port = int(server.server_port)
        cfg.set("server", "port", str(port))
        cfg.set("server", "controller_port", str(port))
        server.config = cfg
        server.resolved_paths = paths
        server.goldendict = {"server_enabled": True, "server_port": port, "server_api_key": token}
        server.api_key = token
        server.seq_counter = 0
        server.seq_lock = threading.Lock()
        server.start_time = time.time()
        server.arbiter = SessionArbiter(cfg, paths, wordfill_cfg={"enabled": False})
        server.arbiter.goldendict = server.goldendict
        server.supervisor = ProcessSupervisor(cfg, paths, enabled=False)
        server.wordfill = desk.resolve_wordfill_config(cfg, paths)
        refresh_preferences(cfg, paths)
        server.ui_cfg = desk.resolve_ui_config(cfg)

        server.start()
        base_url = f"http://127.0.0.1:{port}"
        hdrs = {"X-API-Token": token, "Content-Type": "application/json"}
        # 1. Import TSV into SQLite via Admin HTTP
        tsv_body = (
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
            "Quotation\tWordSource\tWordDestination\tDeskSelected\n"
            "0\t1\tDie Katze schlaeft.\tКошка спит.\tKatze\tKatze\tкошка\t1\n"
        )
        req_imp = urllib.request.Request(
            f"{base_url}/api/v1/admin/sessions/import-tsv",
            data=json.dumps(
                {
                    "session_zid": "20261216530099",
                    "language": "de",
                    "slug": "imported-katze",
                    "tsv_content": tsv_body,
                }
            ).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req_imp, timeout=10) as resp:
            assert resp.status == 200
            imp_payload = json.loads(resp.read().decode("utf-8"))
            assert imp_payload["status"] == "success"
        assert env["db"].get_session("20261216530099") is not None

        # 2. Backup snapshot creates a real non-empty snapshot file
        req_snap = urllib.request.Request(
            f"{base_url}/api/v1/admin/backup/snapshot",
            data=b"{}",
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req_snap, timeout=10) as resp:
            assert resp.status == 200
            snap_data = json.loads(resp.read().decode("utf-8"))["data"]
            assert snap_data["ok"] is True and snap_data["bytes"] > 0
            assert Path(snap_data["path"]).is_file()

        # 3. Backup SQL dump streams valid SQLite schema/data dump
        req_dump = urllib.request.Request(
            f"{base_url}/api/v1/admin/backup/dump.sql",
            headers={"X-API-Token": token},
            method="GET",
        )
        with urllib.request.urlopen(req_dump, timeout=10) as resp:
            assert resp.status == 200
            dump_sql = resp.read().decode("utf-8")
            assert "CREATE TABLE" in dump_sql and "20261216530099" in dump_sql

        # 4. DB VACUUM completes cleanly
        req_vac = urllib.request.Request(
            f"{base_url}/api/v1/admin/db/vacuum",
            data=b"{}",
            headers=hdrs,
            method="POST",
        )
        with urllib.request.urlopen(req_vac, timeout=10) as resp:
            assert resp.status == 200
            vac_data = json.loads(resp.read().decode("utf-8"))["data"]
            assert vac_data["ok"] is True and vac_data["completed"] is True


def test_export_favorites_flow_preserves_sqlite_row_stale_for_und_and_bcp47_tsv_paths(tmp_path: Path):
    """Step 7.13 Task 1.2: core_export parses .und/.pt_br/.zh-Hans TSV paths without bypassing ROW_STALE."""
    env = _make_project_env(tmp_path)
    adapter: SqliteStorageAdapter = env["adapter"]
    cfg = env["config"]
    paths = env["resolved_paths"]
    results_dir: Path = paths["results_dir"]

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordDestination",
        "DeskSelected",
    ]
    for zid, fname, slug, lang in (
        ("20261218201201", "20261218201201-hello.und.tsv", "hello", "und"),
        ("20261218201202", "20261218201202-ola.pt_br.tsv", "ola", "pt_br"),
        ("20261218201203", "20261218201203-dr.smith.tsv", "dr.smith", "de"),
    ):
        rows = [["0", "1", "Alpha.", "Beta.", "Alpha", "Alpha", "Alpha", "Beta", "1"]]
        adapter.save_session(
            session_zid=zid,
            slug=slug,
            source_language=lang,
            target_language="ru",
            text_mode="single",
            source_raw_text="Alpha.",
            headers=headers,
            data_rows=rows,
        )
        tsv_path = results_dir / fname
        desk.save_tsv_rows_safely(tsv_path, [], headers, rows)

        with pytest.raises(StructuredError) as stale_exc:
            desk.core_export(
                tsv_path,
                [0],
                cfg,
                paths,
                fingerprint="intentionally-stale-fp",
                language=lang,
                zid=zid,
            )
        assert stale_exc.value.error_code == ErrorCode.ROW_STALE

        current_fp = desk.canonical_sqlite_fingerprint(adapter.restore_session(zid))
        res = desk.core_export(
            tsv_path,
            [0],
            cfg,
            paths,
            fingerprint=current_fp,
            language=lang,
            zid=zid,
        )
        assert res["delivery_state"] == "favorites_saved"
        assert res["exported_count"] == 1


# =============================================================================
# 6. Step 7.14 Phase 1: Admin Batch Scope (F1), Active Assignment Parity (F7),
#    and Acyclic Project Hierarchy & Diagnostics (F6)
# =============================================================================


def _admin_json_request(
    base_url: str,
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    import urllib.error
    import urllib.request

    headers: dict[str, str] = {}
    if token:
        headers["X-API-Token"] = token
    raw_data: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        raw_data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base_url}{path}", data=raw_data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
            return resp.status, parsed
    except urllib.error.HTTPError as err:
        raw_err = err.read().decode("utf-8")
        return err.code, json.loads(raw_err)


def _seed_admin_session(
    db: KardenwortDB,
    zid: str,
    *,
    slug: str,
    language: str = "de",
    raw_text: str = "Beispieltext.",
    synthesized_project_id: int | None = None,
) -> None:
    db.save_session_bundle(
        session={
            "zid": zid,
            "slug": slug,
            "source_language": language,
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": raw_text,
            "synthesized_project_id": synthesized_project_id,
        },
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": raw_text}],
        words=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Wort",
                "lemma": "Wort",
                "selected": 1,
            }
        ],
    )


class _AdminControllerFixture:
    def __init__(
        self,
        tmp_path: Path,
        token: str = "phase1-admin-token",
        mapping_text: str | None = None,
    ) -> None:
        self.tmp_path = tmp_path
        self.token = token
        self.mapping_text = mapping_text
        self._cm: Any = None
        self.env: dict[str, Any] = {}
        self.server: Any = None
        self.base_url: str = ""

    def __enter__(self) -> "_AdminControllerFixture":
        import threading
        import time
        from kardenwort_controller import (
            ControllerRequestHandler,
            ProcessSupervisor,
            SessionArbiter,
            _controller_runtime,
        )
        from kardenwort_state_runtime import refresh_preferences
        from tests.browser_test_server import create_browser_test_server

        self.env = _make_project_env(self.tmp_path, mapping_text=self.mapping_text)
        cfg = self.env["config"]
        paths = self.env["resolved_paths"]
        cfg.read_dict({"server": {"enabled": "true", "host": "127.0.0.1", "port": "0", "api_key": self.token}})

        self._cm = _controller_runtime(create_browser_test_server(ControllerRequestHandler))
        server = self._cm.__enter__()
        port = int(server.server_port)
        cfg.set("server", "port", str(port))
        cfg.set("server", "controller_port", str(port))
        server.config = cfg
        server.resolved_paths = paths
        server.goldendict = {"server_enabled": True, "server_port": port, "server_api_key": self.token}
        server.api_key = self.token
        server.seq_counter = 0
        server.seq_lock = threading.Lock()
        server.start_time = time.time()
        server.arbiter = SessionArbiter(cfg, paths, wordfill_cfg={"enabled": False})
        server.arbiter.goldendict = server.goldendict
        server.supervisor = ProcessSupervisor(cfg, paths, enabled=False)
        server.wordfill = desk.resolve_wordfill_config(cfg, paths)
        refresh_preferences(cfg, paths)
        server.ui_cfg = desk.resolve_ui_config(cfg)
        server.start()
        self.server = server
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        if self._cm is not None:
            return bool(self._cm.__exit__(exc_type, exc_val, exc_tb))
        return False


def test_f1_admin_batch_scope_rejects_ambiguous_and_malformed_payloads_without_mutation(tmp_path: Path):
    """Step 7.14 Task 1.1: Both admin batch endpoints reject ambiguous/malformed scope with 400 and zero effects."""
    with _AdminControllerFixture(tmp_path) as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        s1 = "20261219201101"
        s2 = "20261219201102"
        _seed_admin_session(db, s1, slug="alpha-de", language="de", raw_text="Alpha text.")
        _seed_admin_session(db, s2, slug="beta-fr", language="fr", raw_text="Beta text.")
        _seed_runtime_state(db, s1)
        _seed_runtime_state(db, s2)
        dest_pid = db.create_project(title="Destination", slug="destination")

        # Warm arbiter cache and progressive generation fences to prove zero cache/worker side effects.
        fx.server.arbiter.sessions[s1] = {"zid": s1}
        fx.server.arbiter.sessions[s2] = {"zid": s2}
        with fx.server.arbiter.enrichment_queue._lock:
            fx.server.arbiter.enrichment_queue._progressive_generations[s1] = 1
            fx.server.arbiter.enrichment_queue._progressive_generations[s2] = 1

        invalid_payloads: list[dict[str, Any]] = [
            {"mode": "explicit", "session_zids": [], "all_matching": "false"},
            {"session_zids": [], "all_matching": "false"},
            {"mode": "explicit", "session_zids": [], "all_matching": False},
            {"session_zids": [], "all_matching": False},
            {"mode": "explicit", "all_matching": True, "filter": {}},
            {"mode": "all_matching", "all_matching": False, "filter": {}},
            {"mode": "all_matching", "all_matching": True, "filter": {}},
            {"all_matching": True},
            {"all_matching": True, "filter": {}, "session_zids": [s1]},
            {"all_matching": "true", "filter": {}},
            {"all_matching": 1, "filter": {}},
            {"mode": "everything", "session_zids": [s1]},
            {"mode": 123, "session_zids": [s1]},
            {"mode": "", "session_zids": [s1]},
            {"mode": "explicit", "session_zids": [s1], "zids": [s2]},
            {"mode": "explicit", "session_zids": [], "zids": [s1]},
            {"mode": "explicit", "session_zids": [s1], "filter": {"language": "de"}},
            {"mode": "explicit", "session_zids": [s1], "filter": {}},
            {"mode": "explicit", "session_zids": []},
            {"mode": "explicit"},
            {"mode": "explicit", "session_zids": [""]},
            {"mode": "explicit", "session_zids": [123]},
            {"mode": "all_matching"},
            {"mode": "all_matching", "filter": None},
            {"mode": "all_matching", "filter": []},
            {"mode": "all_matching", "filter": {}, "session_zids": [s1]},
            {"mode": "all_matching", "filter": {"unknown_key": "x"}},
            {"mode": "all_matching", "filter": {"assigned": "unassignd"}},
            {"mode": "all_matching", "filter": {"assigned": 1}},
            {"mode": "all_matching", "filter": {"assigned": 0}},
            {"mode": "all_matching", "filter": {"assigned": ""}},
            {"mode": "all_matching", "filter": {"assigned": None}},
            {"mode": "all_matching", "filter": {"language": "all"}},
            {"mode": "all_matching", "filter": {"language": "   "}},
            {"mode": "all_matching", "filter": {"language": None}},
            {"mode": "all_matching", "filter": {"query": "   "}},
            {"mode": "all_matching", "filter": {"query": None}},
            {"mode": "all_matching", "filter": {"project_id": True}},
            {"mode": "all_matching", "filter": {"project_id": 0}},
            {"mode": "all_matching", "filter": {"project_id": "1"}},
            {"mode": "all_matching", "filter": {}, "excluded_zids": "bad"},
            {"mode": "all_matching", "filter": {}, "excluded_zids": [123]},
            {"mode": "all_matching", "filter": {}, "excluded_zids": [""]},
            {"mode": "all_matching", "filter": {}, "excluded_zids": None},
        ]

        ro_db = KardenwortDB(db_path=db_file, migrations_dir=MIGRATIONS_DIR, read_only=True)
        for endpoint in ("/api/v1/admin/sessions/batch-delete", "/api/v1/admin/projects/batch-link"):
            for raw_payload in invalid_payloads:
                payload = dict(raw_payload)
                if endpoint.endswith("batch-link"):
                    payload["project_id"] = dest_pid
                status, body = _admin_json_request(fx.base_url, fx.token, "POST", endpoint, payload)
                assert status == 400, f"{endpoint} {payload} returned {status}: {body}"
                assert body.get("error_code") == "INVALID_PAYLOAD", f"{endpoint} {payload} body={body}"
                assert body.get("message"), f"{endpoint} {payload} missing diagnostic message"

                # Independent read-only SQLite readback + in-memory cache/generation check.
                assert ro_db.get_session(s1) is not None, f"s1 mutated by {endpoint} {payload}"
                assert ro_db.get_session(s2) is not None, f"s2 mutated by {endpoint} {payload}"
                assert ro_db.get_deleted_sessions() == [], f"Trash mutated by {endpoint} {payload}"
                assert ro_db.get_project_sessions(dest_pid) == [], f"Links mutated by {endpoint} {payload}"
                assert _runtime_state_counts(ro_db, s1) == (1, 1, 1)
                assert _runtime_state_counts(ro_db, s2) == (1, 1, 1)
                assert s1 in fx.server.arbiter.sessions and s2 in fx.server.arbiter.sessions
                with fx.server.arbiter.enrichment_queue._lock:
                    assert fx.server.arbiter.enrichment_queue._progressive_generations[s1] == 1
                    assert fx.server.arbiter.enrichment_queue._progressive_generations[s2] == 1


def test_f1_admin_batch_scope_preserves_valid_explicit_filtered_and_library_wide_contracts(tmp_path: Path):
    """Step 7.14 Tasks 1.1-1.2: Valid explicit/filtered/global batch requests obey exact ordering, dedup, and fences."""
    with _AdminControllerFixture(tmp_path) as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        ro_db = KardenwortDB(db_path=db_file, migrations_dir=MIGRATIONS_DIR, read_only=True)

        s1 = "20261219201201"
        s2 = "20261219201202"
        s3 = "20261219201203"
        s4 = "20261219201204-part2"
        p1 = db.create_project(title="Deck A", slug="deck-a")
        p2 = db.create_project(title="Deck B", slug="deck-b")
        s_synth = "20261219201299"

        _seed_admin_session(db, s1, slug="es-1", language="es", raw_text="Uno.")
        _seed_admin_session(db, s2, slug="es-2", language="es", raw_text="Dos.")
        _seed_admin_session(db, s3, slug="fr-1", language="fr", raw_text="Trois.")
        _seed_admin_session(db, s4, slug="derived-de", language="de", raw_text="Vier.")
        _seed_admin_session(db, s_synth, slug="synth-p1", language="es", raw_text="Synth.", synthesized_project_id=p1)

        # 1. Explicit ordered list with duplicates and exclusion (and derived ID preserved)
        st, body = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {
                "project_id": p1,
                "mode": "explicit",
                "session_zids": [s4, s1, s4, s2],
                "excluded_zids": [s2],
            },
        )
        assert st == 200 and body["data"]["linked_count"] == 2
        assert [r["session_zid"] for r in ro_db.get_project_sessions(p1)] == [s4, s1]

        # 2. Re-linking already linked sessions preserves exact existing order and appends only new links
        st_relink, body_relink = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p1, "zids": [s1, s2], "all_matching": False},
        )
        assert st_relink == 200 and body_relink["data"]["linked_count"] == 1
        assert [r["session_zid"] for r in ro_db.get_project_sessions(p1)] == [s4, s1, s2]

        # 3. All targets excluded in explicit mode is a safe zero-effect operation
        st_zero, body_zero = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p2, "mode": "explicit", "session_zids": [s1], "excluded_zids": [s1]},
        )
        assert st_zero == 200 and body_zero["data"]["linked_count"] == 0
        assert ro_db.get_project_sessions(p2) == []

        # 4. Filtered batch-link excludes synthesized snapshots and excluded_zids
        st_filt, body_filt = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {
                "project_id": p2,
                "mode": "all_matching",
                "filter": {"language": "es"},
                "excluded_zids": [s1],
            },
        )
        assert st_filt == 200 and body_filt["data"]["linked_count"] == 1
        assert [r["session_zid"] for r in ro_db.get_project_sessions(p2)] == [s2]

        # 5. Warm caches for all active sessions; verify only actually deleted IDs are invalidated
        for z in (s1, s2, s3, s4):
            fx.server.arbiter.sessions[z] = {"zid": z}
            with fx.server.arbiter.enrichment_queue._lock:
                fx.server.arbiter.enrichment_queue._progressive_generations[z] = 1

        st_del1, body_del1 = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "explicit", "session_zids": [s1, s2], "excluded_zids": [s2]},
        )
        assert st_del1 == 200 and body_del1["data"]["deleted_count"] == 1
        assert ro_db.get_session(s1) is None and ro_db.get_session(s2) is not None
        assert s1 not in fx.server.arbiter.sessions and s2 in fx.server.arbiter.sessions
        with fx.server.arbiter.enrichment_queue._lock:
            assert fx.server.arbiter.enrichment_queue._progressive_generations[s1] == 2
            assert fx.server.arbiter.enrichment_queue._progressive_generations[s2] == 1

        # 6. Deliberate library-wide legacy all_matching=True with explicit filter={} and exclusions
        st_del_all, body_del_all = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"all_matching": True, "filter": {}, "excluded_zids": [s3]},
        )
        assert st_del_all == 200 and body_del_all["data"]["deleted_count"] == 2
        assert ro_db.get_session(s2) is None and ro_db.get_session(s4) is None
        assert ro_db.get_session(s3) is not None
        assert ro_db.get_session(s_synth) is not None  # synthesized session protected from global batch-delete
        assert s3 in fx.server.arbiter.sessions
        assert s2 not in fx.server.arbiter.sessions and s4 not in fx.server.arbiter.sessions


def test_f7_active_assignment_parity_across_search_counts_and_filtered_writes(tmp_path: Path):
    """Step 7.14 Task 1.3: Search, counts, badges, project filters and filtered writes share active-link semantics."""
    with _AdminControllerFixture(tmp_path) as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        ro_db = KardenwortDB(db_path=db_file, migrations_dir=MIGRATIONS_DIR, read_only=True)

        p_trash = db.create_project(title="Trashed Only Project", slug="trashed-only-proj")
        p_live_1 = db.create_project(title="Live One", slug="live-one")
        p_live_2 = db.create_project(title="Live Two", slug="live-two")
        p_dest_assigned = db.create_project(title="Dest Assigned", slug="dest-assigned")
        p_dest_trashed_src = db.create_project(title="Dest From Trashed", slug="dest-from-trashed")

        s_unassigned = "20261219201301"
        s_trashed_only = "20261219201302"
        s_mixed = "20261219201303"
        s_live_only = "20261219201304"

        _seed_admin_session(db, s_unassigned, slug="unassigned-s", language="de", raw_text="Unassigned.")
        _seed_admin_session(db, s_trashed_only, slug="trashed-only-s", language="de", raw_text="Trashed link only.")
        _seed_admin_session(db, s_mixed, slug="mixed-s", language="de", raw_text="Mixed active and trashed.")
        _seed_admin_session(db, s_live_only, slug="live-only-s", language="de", raw_text="Live only.")

        assert db.link_session_to_project(p_trash, s_trashed_only) is True
        assert db.link_session_to_project(p_live_1, s_mixed) is True
        assert db.link_session_to_project(p_live_2, s_mixed) is True
        assert db.link_session_to_project(p_trash, s_mixed) is True
        assert db.link_session_to_project(p_live_1, s_live_only) is True

        # Move p_trash into Recycle Bin via HTTP
        st_del_p, _ = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/delete", {"project_id": p_trash}
        )
        assert st_del_p == 200

        # 1. Unfiltered search: badges show ONLY active projects, zero duplicate rows
        st_all, body_all = _admin_json_request(fx.base_url, fx.token, "GET", "/api/v1/admin/sessions")
        assert st_all == 200
        rows_all = body_all["data"]["sessions"]
        assert body_all["data"]["total_count"] == 4
        assert len({r["zid"] for r in rows_all}) == 4
        by_zid = {r["zid"]: r for r in rows_all}
        assert by_zid[s_unassigned]["projects"] == []
        assert by_zid[s_trashed_only]["projects"] == []
        assert {p["id"] for p in by_zid[s_mixed]["projects"]} == {p_live_1, p_live_2}
        assert {p["id"] for p in by_zid[s_live_only]["projects"]} == {p_live_1}

        # 2. Assigned filter excludes trashed-only session and counts mixed session once
        st_asgn, body_asgn = _admin_json_request(
            fx.base_url, fx.token, "GET", "/api/v1/admin/sessions?assigned=assigned"
        )
        assert st_asgn == 200
        assert body_asgn["data"]["total_count"] == 2
        assert {r["zid"] for r in body_asgn["data"]["sessions"]} == {s_mixed, s_live_only}

        # 3. Unassigned filter includes trashed-only session and excludes mixed session
        st_unasgn, body_unasgn = _admin_json_request(
            fx.base_url, fx.token, "GET", "/api/v1/admin/sessions?assigned=unassigned"
        )
        assert st_unasgn == 200
        assert body_unasgn["data"]["total_count"] == 2
        assert {r["zid"] for r in body_unasgn["data"]["sessions"]} == {s_unassigned, s_trashed_only}

        # 4. Trashed project_id query yields zero results
        st_tp, body_tp = _admin_json_request(
            fx.base_url, fx.token, "GET", f"/api/v1/admin/sessions?project_id={p_trash}"
        )
        assert st_tp == 200
        assert body_tp["data"]["total_count"] == 0
        assert body_tp["data"]["sessions"] == []

        # 5. Filtered batch-link agrees with active assignment rules
        st_bl_asgn, body_bl_asgn = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p_dest_assigned, "mode": "all_matching", "filter": {"assigned": "assigned"}},
        )
        assert st_bl_asgn == 200 and body_bl_asgn["data"]["linked_count"] == 2
        assert {r["session_zid"] for r in ro_db.get_project_sessions(p_dest_assigned)} == {s_mixed, s_live_only}

        st_bl_tp, body_bl_tp = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p_dest_trashed_src, "mode": "all_matching", "filter": {"project_id": p_trash}},
        )
        assert st_bl_tp == 200 and body_bl_tp["data"]["linked_count"] == 0
        assert ro_db.get_project_sessions(p_dest_trashed_src) == []

        # 6. Filtered batch-delete agrees with active assignment rules
        st_bd_tp, body_bd_tp = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "all_matching", "filter": {"project_id": p_trash}},
        )
        assert st_bd_tp == 200 and body_bd_tp["data"]["deleted_count"] == 0
        assert ro_db.get_session(s_trashed_only) is not None

        st_bd_asgn, body_bd_asgn = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "all_matching", "filter": {"assigned": "assigned", "query": s_trashed_only}},
        )
        assert st_bd_asgn == 200 and body_bd_asgn["data"]["deleted_count"] == 0
        assert ro_db.get_session(s_trashed_only) is not None

        # 7. Restoring the trashed project restores membership across search, badges, and filtered writes
        st_rest, _ = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/trash/restore", {"project_id": p_trash}
        )
        assert st_rest == 200

        st_asgn2, body_asgn2 = _admin_json_request(
            fx.base_url, fx.token, "GET", "/api/v1/admin/sessions?assigned=assigned"
        )
        assert st_asgn2 == 200 and body_asgn2["data"]["total_count"] == 3
        assert {r["zid"] for r in body_asgn2["data"]["sessions"]} == {s_trashed_only, s_mixed, s_live_only}

        st_unasgn2, body_unasgn2 = _admin_json_request(
            fx.base_url, fx.token, "GET", "/api/v1/admin/sessions?assigned=unassigned"
        )
        assert st_unasgn2 == 200 and body_unasgn2["data"]["total_count"] == 1
        assert [r["zid"] for r in body_unasgn2["data"]["sessions"]] == [s_unassigned]

        st_tp2, body_tp2 = _admin_json_request(
            fx.base_url, fx.token, "GET", f"/api/v1/admin/sessions?project_id={p_trash}"
        )
        assert st_tp2 == 200 and body_tp2["data"]["total_count"] == 2
        assert {r["zid"] for r in body_tp2["data"]["sessions"]} == {s_trashed_only, s_mixed}

        st_bd_restored, body_bd_restored = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "all_matching", "filter": {"assigned": "assigned", "query": s_trashed_only}},
        )
        assert st_bd_restored == 200 and body_bd_restored["data"]["deleted_count"] == 1
        assert ro_db.get_session(s_trashed_only) is None


def test_f6_project_hierarchy_acyclic_mutations_concurrency_and_diagnostics(tmp_path: Path):
    """Step 7.14 Task 1.4: Acyclic project writes, concurrent opposite-move lock, depth bounds, and diagnostics."""
    import threading
    from kardenwort_db import QueryExecutionError, QuerySecurityError

    with _AdminControllerFixture(tmp_path / "main") as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        ro_db = KardenwortDB(db_path=db_file, migrations_dir=MIGRATIONS_DIR, read_only=True)

        root_a = db.create_project(title="Root A", slug="root-a")
        child_a = db.create_project(title="Child A", slug="child-a", parent_id=root_a)
        grand_a = db.create_project(title="Grand A", slug="grand-a", parent_id=child_a)
        root_b = db.create_project(title="Root B", slug="root-b")

        s1 = "20261219201401"
        s2 = "20261219201402"
        _seed_admin_session(db, s1, slug="hier-1", language="de", raw_text="Eins.")
        _seed_admin_session(db, s2, slug="hier-2", language="de", raw_text="Zwei.")
        assert db.link_session_to_project(grand_a, s1, order_index=0) is True
        assert db.link_session_to_project(grand_a, s2, order_index=1) is True

        # 1. Self-parenting, direct child cycle, deep child cycle, missing parent all fail with 400
        for bad_parent in (root_a, child_a, grand_a, 999999):
            st, body = _admin_json_request(
                fx.base_url,
                fx.token,
                "POST",
                "/api/v1/admin/projects/update",
                {"project_id": root_a, "parent_id": bad_parent},
            )
            assert st == 400, f"Expected 400 for parent_id={bad_parent}, got {st}: {body}"
            assert body.get("error_code") == "INVALID_PAYLOAD"

        # Original hierarchy, paths, linked session order, and synthesis/export remain intact
        assert [n["id"] for n in ro_db.get_project_path(grand_a)] == [root_a, child_a, grand_a]
        assert [s["session_zid"] for s in ro_db.get_project_sessions(grand_a)] == [s1, s2]
        assert resolve_project_deck_path(grand_a, ro_db, language="de") == "German::Root A::Child A::Grand A"
        synth = synthesize_project_materials(
            root_a, db=db, config=fx.env["config"], resolved_paths=fx.env["resolved_paths"], language="de",
            enrich_headings=False,
        )
        assert synth["ok"] is True and synth["total_sessions"] == 2

        # 2. Trashed parent/destination rejected on create, update, link, batch-link; restore validates parents
        assert db.soft_delete_project(root_b) is True
        st_cr_tr, _ = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects", {"title": "Under Trash", "parent_id": root_b}
        )
        assert st_cr_tr == 400
        st_up_tr, _ = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/update", {"project_id": child_a, "parent_id": root_b}
        )
        assert st_up_tr == 400
        st_ln_tr, _ = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/link", {"project_id": root_b, "session_zid": s1}
        )
        assert st_ln_tr == 400
        st_bl_tr, _ = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": root_b, "mode": "explicit", "session_zids": [s1]},
        )
        assert st_bl_tr == 400

        # Restore root_b, then test legal move under root_b and explicit move to null root
        assert db.restore_project(root_b) is True
        st_mv, _ = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/update", {"project_id": child_a, "parent_id": root_b}
        )
        assert st_mv == 200
        assert [n["id"] for n in ro_db.get_project_path(grand_a)] == [root_b, child_a, grand_a]

        st_null, _ = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/update", {"project_id": child_a, "parent_id": None}
        )
        assert st_null == 200
        assert [n["id"] for n in ro_db.get_project_path(grand_a)] == [child_a, grand_a]

        # Restore with restore_parents=False while parent remains trashed fails atomically
        assert db.soft_delete_project(child_a) is True
        with pytest.raises(QuerySecurityError):
            db.restore_project(grand_a, restore_parents=False)
        assert ro_db.get_project(grand_a) is None and ro_db.get_project(child_a) is None
        assert db.restore_project(grand_a, restore_parents=True) is True
        assert ro_db.get_project(grand_a) is not None and ro_db.get_project(child_a) is not None

        # 3. Simultaneous opposite moves from two independent connections cannot create a cycle
        race_a = db.create_project(title="Race A", slug="race-a")
        race_b = db.create_project(title="Race B", slug="race-b")
        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, str]] = []
        lock = threading.Lock()

        def _move_worker(src: int, dst: int, label: str) -> None:
            worker_db = KardenwortDB(db_path=db_file, migrations_dir=MIGRATIONS_DIR)
            barrier.wait(timeout=5.0)
            try:
                worker_db.update_project(src, {"parent_id": dst})
                with lock:
                    outcomes.append((label, "ok"))
            except QuerySecurityError:
                with lock:
                    outcomes.append((label, "rejected"))

        t1 = threading.Thread(target=_move_worker, args=(race_a, race_b, "a_to_b"))
        t2 = threading.Thread(target=_move_worker, args=(race_b, race_a, "b_to_a"))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        assert not t1.is_alive() and not t2.is_alive()
        assert sorted(status for _, status in outcomes) == ["ok", "rejected"]
        diag_after_race = ro_db.diagnose_project_hierarchy()
        assert diag_after_race["ok"] is True

        def _collect_ids(nodes: list[dict[str, Any]]) -> list[int]:
            out: list[int] = []
            for node in nodes:
                out.append(node["id"])
                out.extend(_collect_ids(node.get("children", [])))
            return out

        tree_ids = _collect_ids(ro_db.get_project_tree())
        assert tree_ids.count(race_a) == 1 and tree_ids.count(race_b) == 1

    # 4. Depth limit enforcement (valid chain up to depth 100; depth 101 rejected; shallow max_depth=1 allowed)
    depth_env = _make_project_env(tmp_path / "depth")
    depth_db: KardenwortDB = depth_env["db"]
    chain_ids: list[int] = []
    prev_pid: int | None = None
    for idx in range(101):  # depths 0..100
        prev_pid = depth_db.create_project(title=f"Depth {idx}", parent_id=prev_pid)
        chain_ids.append(prev_pid)
    with pytest.raises(QuerySecurityError):
        depth_db.create_project(title="Too Deep", parent_id=chain_ids[-1])
    sub_root = depth_db.create_project(title="Sub Root")
    depth_db.create_project(title="Sub Leaf", parent_id=sub_root)
    with pytest.raises(QuerySecurityError):
        depth_db.update_project(sub_root, {"parent_id": chain_ids[-2]})  # lands leaf at depth 101
    shallow = depth_db.get_project_tree(project_id=chain_ids[0], max_depth=1)
    assert len(shallow) == 1 and len(shallow[0]["children"]) == 1 and shallow[0]["children"][0]["children"] == []

    # 5. Pre-existing damaged fixtures (temporary DBs) report explicit bounded diagnostics without modifying rows
    with _AdminControllerFixture(tmp_path / "damaged") as dmg_fx:
        dmg_db: KardenwortDB = dmg_fx.env["db"]
        dmg_file: Path = dmg_fx.env["resolved_paths"]["sqlite_db_path"]
        dmg_ro = KardenwortDB(db_path=dmg_file, migrations_dir=MIGRATIONS_DIR, read_only=True)

        healthy = dmg_db.create_project(title="Healthy Root")
        cyc_a = dmg_db.create_project(title="Cyc A")
        cyc_b = dmg_db.create_project(title="Cyc B", parent_id=cyc_a)
        orphan = dmg_db.create_project(title="Orphan Under Cycle", parent_id=cyc_b)
        with dmg_db.get_connection() as conn:
            conn.execute("UPDATE projects SET parent_id = ? WHERE id = ?;", (cyc_b, cyc_a))
        before_rows = dmg_ro.list_projects(include_deleted=True)

        diag = dmg_ro.diagnose_project_hierarchy()
        assert diag["ok"] is False
        assert set(diag["unreachable_project_ids"]) == {cyc_a, cyc_b, orphan}
        assert diag["cycles"] == [[cyc_a, cyc_b]]
        assert diag["issues"]

        with pytest.raises(QueryExecutionError):
            dmg_ro.get_project_tree()
        with pytest.raises(QueryExecutionError):
            dmg_ro.get_project_path(cyc_a)

        # Unaffected healthy subtree remains readable
        healthy_tree = dmg_ro.get_project_tree(project_id=healthy)
        assert len(healthy_tree) == 1 and healthy_tree[0]["id"] == healthy

        # HTTP GET /api/v1/admin/projects reports diagnostics instead of empty 200 success
        st_get, body_get = _admin_json_request(dmg_fx.base_url, dmg_fx.token, "GET", "/api/v1/admin/projects")
        assert st_get != 200
        assert body_get.get("details", {}).get("diagnostics", {}).get("cycles") == [[cyc_a, cyc_b]]
        assert dmg_ro.list_projects(include_deleted=True) == before_rows

    # 6. Additional F6 damaged graphs: self-cycle, dangling trashed parent, excessive depth, damaged Trash restore
    edge_env = _make_project_env(tmp_path / "damaged_edges")
    edge_db: KardenwortDB = edge_env["db"]
    self_p = edge_db.create_project(title="Self Cyc")
    with edge_db.get_connection() as conn:
        conn.execute("UPDATE projects SET parent_id = ? WHERE id = ?;", (self_p, self_p))
    self_diag = edge_db.diagnose_project_hierarchy()
    assert self_diag["ok"] is False and self_diag["cycles"] == [[self_p]]
    with pytest.raises(QueryExecutionError):
        edge_db.get_project_tree()
    with pytest.raises(QueryExecutionError):
        edge_db.get_project_path(self_p)

    dangling_env = _make_project_env(tmp_path / "dangling")
    dang_db: KardenwortDB = dangling_env["db"]
    d_parent = dang_db.create_project(title="Trashed Parent")
    d_child = dang_db.create_project(title="Active Child", parent_id=d_parent)
    with dang_db.get_connection() as conn:
        conn.execute("UPDATE projects SET deleted_at = '2026-12-19T00:00:00Z' WHERE id = ?;", (d_parent,))
    dang_diag = dang_db.diagnose_project_hierarchy()
    assert dang_diag["ok"] is False
    assert dang_diag["dangling_parents"] == [{"project_id": d_child, "parent_id": d_parent}]
    assert dang_diag["unreachable_project_ids"] == [d_child]
    with pytest.raises(QueryExecutionError):
        dang_db.get_project_tree()
    with pytest.raises(QueryExecutionError):
        dang_db.get_project_path(d_child)

    # Damaged cycle inside Trash fails restore atomically without partially clearing deleted_at
    t_a = dang_db.create_project(title="Trash Cyc A")
    t_b = dang_db.create_project(title="Trash Cyc B", parent_id=t_a)
    assert dang_db.soft_delete_project(t_a) is True
    with dang_db.get_connection() as conn:
        conn.execute("UPDATE projects SET parent_id = ? WHERE id = ?;", (t_b, t_a))
    with pytest.raises(QuerySecurityError):
        dang_db.restore_project(t_a, restore_parents=True)
    assert dang_db.get_project(t_a) is None and dang_db.get_project(t_b) is None

    # Excessive depth injected directly via SQL (depth 101) is diagnosed and bounded
    deep_env = _make_project_env(tmp_path / "excessive_depth")
    deep_db: KardenwortDB = deep_env["db"]
    prev_id: int | None = None
    for idx in range(101):
        prev_id = deep_db.create_project(title=f"L{idx}", parent_id=prev_id)
    with deep_db.get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO projects (parent_id, title, slug, description, order_index) "
            "VALUES (?, 'L101', 'l101', '', 0);",
            (prev_id,),
        )
        too_deep_id = cur.lastrowid
    deep_diag = deep_db.diagnose_project_hierarchy()
    assert deep_diag["ok"] is False and too_deep_id in deep_diag["excessive_depth_project_ids"]
    with pytest.raises(QueryExecutionError):
        deep_db.get_project_tree()
    with pytest.raises(QueryExecutionError):
        deep_db.get_project_path(too_deep_id)


def test_f1_f6_direct_storage_filter_rejection_atomic_target_validation_and_export_integrity(tmp_path: Path):
    """Step 7.14 Tasks 1.2 & 1.4: Direct DB filter guards, atomic link target validation, and unchanged export path."""
    from kardenwort_db import QuerySecurityError

    env = _make_project_env(tmp_path)
    db: KardenwortDB = env["db"]
    p_valid = db.create_project(title="Valid Deck", slug="valid-deck")
    s_live = "20261219201501"
    s_trash = "20261219201502"
    s_synth = "20261219201503"
    _seed_admin_session(db, s_live, slug="live", language="de", raw_text="Lebendig.")
    _seed_admin_session(db, s_trash, slug="trash", language="de", raw_text="Geloescht.")
    _seed_admin_session(db, s_synth, slug="synth", language="de", raw_text="Synth.", synthesized_project_id=p_valid)
    assert db.soft_delete_session(s_trash) is True

    # 1. Direct DB mutation filters reject invalid types, wildcards, blanks, typos, and mixed scopes
    for bad_kwargs in (
        {"assigned": "unassignd"},
        {"assigned": 1},
        {"assigned": ""},
        {"language": "all"},
        {"language": "   "},
        {"query": "   "},
        {"project_id": True},
        {"project_id": 0},
        {"excluded_zids": "bad"},
        {"session_zids": [123]},
        {"session_zids": [s_live], "language": "de"},
    ):
        with pytest.raises(QuerySecurityError):
            db.soft_delete_sessions_batch_returning(**bad_kwargs)
        link_kwargs = dict(bad_kwargs)
        if "project_id" in link_kwargs:
            link_kwargs["filter_project_id"] = link_kwargs.pop("project_id")
        with pytest.raises(QuerySecurityError):
            db.link_sessions_batch(p_valid, **link_kwargs)

    # Search rejects invalid assignment typo/non-bool int while keeping unfiltered/wildcard GET compatible
    with pytest.raises(QuerySecurityError):
        db.search_sessions(assigned="unassignd")
    with pytest.raises(QuerySecurityError):
        db.search_sessions(assigned=1)
    assert db.search_sessions(language="all")[1] == 1

    # 2. Batch-link validates missing, trashed, and synthesized targets atomically before inserting ANY link
    for bad_target in ("20261219999999", s_trash, s_synth):
        with pytest.raises(QuerySecurityError):
            db.link_sessions_batch(p_valid, session_zids=[s_live, bad_target])
        assert db.get_project_sessions(p_valid) == []

    # 3. Valid link + aggregate_project_materials export stays intact
    assert db.link_sessions_batch(p_valid, session_zids=[s_live]) == 1
    agg = aggregate_project_materials(
        project_id=p_valid, config=env["config"], resolved_paths=env["resolved_paths"], language="German"
    )
    assert agg["ok"] is True and agg["total_sessions"] == 1 and agg["total_words"] == 1


# =============================================================================
# 7. Step 7.14 Phase 3: Insert-Only Imports (F3) & Logical TSV Round-Trip (F8)
# =============================================================================


def _admin_raw_request(
    base_url: str,
    token: str,
    method: str,
    path: str,
    raw_bytes: bytes | None = None,
    *,
    content_type: str = "text/tab-separated-values; charset=utf-8",
) -> tuple[int, bytes]:
    import urllib.error
    import urllib.request

    headers: dict[str, str] = {}
    if token:
        headers["X-API-Token"] = token
    if raw_bytes is not None:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(f"{base_url}{path}", data=raw_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


def _snapshot_session_tables(db_path: Path, session_zid: str) -> dict[str, Any]:
    ro = KardenwortDB(db_path=db_path, read_only=True)
    with ro.get_connection(read_only=True) as conn:
        sess = conn.execute("SELECT * FROM sessions WHERE zid = ?;", (session_zid,)).fetchone()
        sents = conn.execute(
            "SELECT * FROM sentences WHERE session_zid = ? ORDER BY sentence_index ASC;", (session_zid,)
        ).fetchall()
        words = conn.execute(
            "SELECT * FROM words WHERE session_zid = ? ORDER BY id ASC;", (session_zid,)
        ).fetchall()
        links = conn.execute(
            "SELECT * FROM project_sessions WHERE session_zid = ? ORDER BY project_id ASC, order_index ASC;",
            (session_zid,),
        ).fetchall()
        receipts = conn.execute(
            "SELECT * FROM save_receipts WHERE session_zid = ? ORDER BY request_id ASC;", (session_zid,)
        ).fetchall()
        views = conn.execute(
            "SELECT * FROM client_view_state WHERE session_zid = ? ORDER BY client_id ASC;", (session_zid,)
        ).fetchall()
        prov = conn.execute(
            "SELECT * FROM session_provider_state WHERE session_zid = ? ORDER BY field ASC;", (session_zid,)
        ).fetchall()
    return {
        "session": dict(sess) if sess else None,
        "sentences": [dict(r) for r in sents],
        "words": [dict(r) for r in words],
        "project_sessions": [dict(r) for r in links],
        "save_receipts": [dict(r) for r in receipts],
        "client_view_state": [dict(r) for r in views],
        "session_provider_state": [dict(r) for r in prov],
    }


def test_f3_import_tsv_collision_protection_concurrency_aliases_and_fresh_ids(tmp_path: Path):
    """Step 7.14 Task 3.1: Both import aliases are insert-only (409 ROW_STALE), reject alias conflicts, race-safe."""
    import threading

    with _AdminControllerFixture(tmp_path, token="phase3-f3-token") as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]

        proj_id = db.create_project(title="Protected Project", slug="protected-proj")
        s_active = "20261219220101"
        s_trashed = "20261219220102"
        s_synth = "20261219220103"

        _seed_admin_session(db, s_active, slug="orig-active", language="de", raw_text="Original active.")
        _seed_admin_session(db, s_trashed, slug="orig-trashed", language="de", raw_text="Original trashed.")
        _seed_admin_session(
            db,
            s_synth,
            slug="orig-synth",
            language="de",
            raw_text="Original synth.",
            synthesized_project_id=proj_id,
        )
        assert db.link_session_to_project(proj_id, s_active) is True
        assert db.link_session_to_project(proj_id, s_trashed) is True
        _seed_runtime_state(db, s_active)
        _seed_runtime_state(db, s_trashed)
        assert db.soft_delete_session(s_trashed) is True

        # Warm arbiter cache for active session to confirm collision does not evict/mutate cache
        warm_marker = {"zid": s_active, "sentinel": "keep-warm"}
        fx.server.arbiter.sessions[s_active] = warm_marker

        snap_active = _snapshot_session_tables(db_file, s_active)
        snap_trashed = _snapshot_session_tables(db_file, s_trashed)
        snap_synth = _snapshot_session_tables(db_file, s_synth)

        replacement_tsv = (
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
            "Quotation\tWordSource\tWordDestination\tDeskSelected\n"
            "0\t1\tOverwrite attempt.\tPopytka.\tHaus\tHaus\tdom\t1\n"
        )

        # 1. Active, trashed, and synthesized IDs collide with HTTP 409 ROW_STALE across BOTH aliases & modes
        for route in ("/api/v1/sessions/import-tsv", "/api/v1/admin/sessions/import-tsv"):
            for target_zid in (s_active, s_trashed, s_synth):
                st_json, pay_json = _admin_json_request(
                    fx.base_url,
                    fx.token,
                    "POST",
                    route,
                    {"tsv_content": replacement_tsv, "filename": f"{target_zid}-new.de.tsv"},
                )
                assert st_json == 409, (route, target_zid, st_json, pay_json)
                assert pay_json.get("error_code") == "ROW_STALE"

                st_raw, raw_body = _admin_raw_request(
                    fx.base_url,
                    fx.token,
                    "POST",
                    f"{route}?session_zid={target_zid}&language=de",
                    replacement_tsv.encode("utf-8"),
                )
                pay_raw = json.loads(raw_body.decode("utf-8"))
                assert st_raw == 409, (route, target_zid, st_raw, pay_raw)
                assert pay_raw.get("error_code") == "ROW_STALE"

        assert _snapshot_session_tables(db_file, s_active) == snap_active
        assert _snapshot_session_tables(db_file, s_trashed) == snap_trashed
        assert _snapshot_session_tables(db_file, s_synth) == snap_synth
        assert fx.server.arbiter.sessions[s_active] is warm_marker

        # 2. Contradictory aliases, filename mismatch, and all-zero sentinel reject with 400 INVALID_PAYLOAD
        bad_alias_cases = [
            (
                "/api/v1/sessions/import-tsv",
                {"tsv_content": replacement_tsv, "session_zid": "20261219220201", "zid": "20261219220202"},
            ),
            (
                "/api/v1/sessions/import-tsv?session_zid=20261219220201",
                {"tsv_content": replacement_tsv, "session_zid": "20261219220202"},
            ),
            (
                "/api/v1/admin/sessions/import-tsv",
                {
                    "tsv_content": replacement_tsv,
                    "session_zid": "20261219220201",
                    "filename": "20261219220202-mismatch.de.tsv",
                },
            ),
            (
                "/api/v1/sessions/import-tsv",
                {"tsv_content": replacement_tsv, "session_zid": "00000000000000"},
            ),
            (
                "/api/v1/admin/sessions/import-tsv",
                {"tsv_content": replacement_tsv, "filename": "00000000000000-sentinel.de.tsv"},
            ),
        ]
        for bad_route, bad_body in bad_alias_cases:
            st_bad, pay_bad = _admin_json_request(fx.base_url, fx.token, "POST", bad_route, bad_body)
            assert st_bad == 400, (bad_route, bad_body, st_bad, pay_bad)
            assert pay_bad.get("error_code") == "INVALID_PAYLOAD"

        # 3. Unnumbered uploads allocate distinct fresh non-sentinel IDs
        fresh_zids: list[str] = []
        for idx, route in enumerate(("/api/v1/sessions/import-tsv", "/api/v1/admin/sessions/import-tsv")):
            st_ok, pay_ok = _admin_json_request(
                fx.base_url,
                fx.token,
                "POST",
                route,
                {"tsv_content": replacement_tsv, "filename": f"unnumbered-{idx}.de.tsv"},
            )
            assert st_ok == 200, (route, st_ok, pay_ok)
            got_zid = pay_ok["data"]["session_zid"]
            assert got_zid and got_zid != "00000000000000"
            fresh_zids.append(got_zid)
        assert len(set(fresh_zids)) == 2

        # 4. Concurrent race claiming one unused explicit ID: exactly one 200 and one 409 ROW_STALE
        race_zid = "20261219220300"
        barrier = threading.Barrier(2)
        outcomes: list[tuple[int, dict[str, Any], str]] = []
        lock = threading.Lock()

        def _claim(tag: str, word: str, route: str) -> None:
            tsv_payload = (
                "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
                "Quotation\tWordSource\tWordDestination\tDeskSelected\n"
                f"0\t1\tRace {tag}.\tGonka {tag}.\t{word}\t{word}\t{tag}\t1\n"
            )
            barrier.wait(timeout=5.0)
            st, pay = _admin_json_request(
                fx.base_url,
                fx.token,
                "POST",
                route,
                {"tsv_content": tsv_payload, "session_zid": race_zid, "language": "de"},
            )
            with lock:
                outcomes.append((st, pay, tag))

        t1 = threading.Thread(target=_claim, args=("alpha", "Alpha", "/api/v1/sessions/import-tsv"))
        t2 = threading.Thread(target=_claim, args=("beta", "Beta", "/api/v1/admin/sessions/import-tsv"))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        assert sorted(st for st, _, _ in outcomes) == [200, 409], outcomes
        loser = next(pay for st, pay, _ in outcomes if st == 409)
        assert loser.get("error_code") == "ROW_STALE"
        winner_tag = next(tag for st, _, tag in outcomes if st == 200)

        ro = KardenwortDB(db_path=db_file, read_only=True)
        race_bundle = ro.get_session_bundle(race_zid)
        assert race_bundle is not None
        assert race_bundle["sentences"][0]["sentence_source"] == f"Race {winner_tag}."
        assert len(race_bundle["words"]) == 1
        assert race_bundle["words"][0]["word_destination"] == winner_tag


def test_f8_import_download_round_trip_multiline_quoted_tsv_and_malformed_rejections(tmp_path: Path):
    """Step 7.14 Task 3.2: Quoted multiline/BOM/hash/tab/unicode TSV round-trips cleanly; malformed fails 400."""
    with _AdminControllerFixture(tmp_path, token="phase3-f8-token") as fx:
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]

        src_1 = 'Line one\n# literal hash line\n\nWith\ttab and "quoted" word — Ümlaut.'
        dst_1 = 'Строка 1\n# комментарий\n\nС\tтабом и "кавычками".'
        src_2 = src_1  # Repeated identical sentence text at distinct explicit sentence_index 2
        dst_2 = "Второе предложение."
        w_dest_in = 'в\n"внутри"\t[tab]'

        def _csv_q(val: str) -> str:
            return '"' + val.replace('"', '""') + '"'

        rich_tsv = (
            "\ufeff"
            "# metadata: kardenwort-roundtrip\n"
            "# language=de\n"
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
            "Quotation\tWordSource\tWordDestination\tDeskSelected\n"
            f"0\t1\t{_csv_q(src_1)}\t{_csv_q(dst_1)}\tIm\tin\t{_csv_q(w_dest_in)}\t1\n"
            f"0\t1\t{_csv_q(src_1)}\t{_csv_q(dst_1)}\tIm\tder\tартикль\t0\n"
            f"0\t2\t{_csv_q(src_2)}\t{_csv_q(dst_2)}\tHaus\tHaus\tдом\t1\n"
        )

        orig_zid = "20261219220401"
        st_imp, pay_imp = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/sessions/import-tsv",
            {"tsv_content": rich_tsv, "filename": f"{orig_zid}-quoted-test.de.tsv"},
        )
        assert st_imp == 200, (st_imp, pay_imp)
        assert pay_imp["data"]["sentences_count"] == 2
        assert pay_imp["data"]["words_count"] == 3

        # Download via GET /api/v1/sessions/{zid}/tsv and re-import raw bytes under a fresh ZID
        st_dl, dl_bytes = _admin_raw_request(
            fx.base_url, fx.token, "GET", f"/api/v1/sessions/{orig_zid}/tsv"
        )
        assert st_dl == 200
        dl_text = dl_bytes.decode("utf-8")
        assert "# literal hash line" in dl_text

        reimp_zid = "20261219220402"
        st_reimp, reimp_raw = _admin_raw_request(
            fx.base_url,
            fx.token,
            "POST",
            f"/api/v1/admin/sessions/import-tsv?session_zid={reimp_zid}&language=de",
            dl_bytes,
        )
        assert st_reimp == 200, (st_reimp, reimp_raw)

        ro = KardenwortDB(db_path=db_file, read_only=True)
        for check_zid in (orig_zid, reimp_zid):
            bundle = ro.get_session_bundle(check_zid)
            assert bundle is not None
            sents = {s["sentence_index"]: s for s in bundle["sentences"]}
            assert sents[1]["sentence_source"] == src_1
            assert sents[1]["sentence_destination"] == dst_1
            assert sents[2]["sentence_source"] == src_2
            assert sents[2]["sentence_destination"] == dst_2
            words = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in bundle["words"]}
            assert words[(1, 0, "in")]["word_destination"] == w_dest_in
            assert words[(1, 0, "in")]["selected"] == 1
            assert words[(1, 0, "der")]["word_destination"] == "артикль"
            assert words[(1, 0, "der")]["selected"] == 0
            assert words[(2, 0, "Haus")]["word_destination"] == "дом"

        # Malformed quoting, duplicate headers, bad coordinates, conflicting sentence source, bad UTF-8 -> 400
        bad_payloads: list[tuple[str, bytes, str]] = [
            (
                "20261219220410",
                b'TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\t1\t"unterminated\tHaus\n',
                "unterminated quote",
            ),
            (
                "20261219220411",
                b'TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\t1\t"bad"tail\tHaus\n',
                "trailing after quote",
            ),
            (
                "20261219220412",
                b"TokenOrder\tWordSource\twordsource\tSentenceSource\n0\tHaus\tBaum\tSatz.\n",
                "duplicate headers",
            ),
            (
                "20261219220413",
                b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\tabc\tSatz.\tHaus\n",
                "invalid sentence index",
            ),
            (
                "20261219220414",
                b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n-1\t1\tSatz.\tHaus\n",
                "negative token order",
            ),
            (
                "20261219220415",
                (
                    b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
                    b"0\t1\tSatz A.\tHaus\n"
                    b"1\t1\tSatz B.\tBaum\n"
                ),
                "conflicting sources at same index",
            ),
            (
                "20261219220416",
                b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\t1\t\xff\xfeBad\tHaus\n",
                "invalid UTF-8 bytes",
            ),
        ]
        for bad_zid, raw_bytes, label in bad_payloads:
            st_err, err_bytes = _admin_raw_request(
                fx.base_url,
                fx.token,
                "POST",
                f"/api/v1/sessions/import-tsv?session_zid={bad_zid}&language=de",
                raw_bytes,
            )
            err_json = json.loads(err_bytes.decode("utf-8"))
            assert st_err == 400, (label, st_err, err_json)
            assert err_json.get("error_code") == "INVALID_PAYLOAD", (label, err_json)
            assert ro.get_session_bundle(bad_zid) is None, (label, bad_zid)


def test_r1_real_92col_anki_mapping_http_roundtrip_and_cli_migration(tmp_path: Path):
    """Audit 20261220000416 R1: Real 92-col anki-mapping.ini round-trips HTTP download/import and CLI migration."""
    import kardenwort_tsv_contracts as tc

    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8-sig")
    src_1 = 'Zeile 1\n"Zitat"\t# hash'
    dst_1 = "Primäre Übersetzung 1."
    dst2_1 = "Sekundäre Übersetzung 1."
    src_2 = "Zweiter Satz."
    dst_2 = "Primäre Übersetzung 2."
    dst2_2 = "Sekundäre Übersetzung 2."
    source_raw_text = f"{src_1}\n{src_2}"

    with _AdminControllerFixture(tmp_path / "http", token="r1-92col-token", mapping_text=real_mapping_text) as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        orig_zid = "20261220090001"
        db.save_session_bundle(
            session={
                "zid": orig_zid,
                "slug": "real92-roundtrip",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "multi",
                "source_raw_text": source_raw_text,
            },
            sentences=[
                {
                    "session_zid": orig_zid,
                    "sentence_index": 1,
                    "sentence_source": src_1,
                    "sentence_destination": dst_1,
                    "sentence_destination2": dst2_1,
                },
                {
                    "session_zid": orig_zid,
                    "sentence_index": 2,
                    "sentence_source": src_2,
                    "sentence_destination": dst_2,
                    "sentence_destination2": dst2_2,
                },
            ],
            words=[
                {
                    "session_zid": orig_zid,
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Zeile",
                    "lemma": "Zeile",
                    "word_destination": "строка",
                    "selected": 1,
                },
                {
                    "session_zid": orig_zid,
                    "sentence_index": 2,
                    "token_order": 0,
                    "quotation": "Zweiter",
                    "lemma": "zweiter",
                    "word_destination": "второй",
                    "selected": 0,
                },
            ],
        )

        st_dl, dl_bytes = _admin_raw_request(
            fx.base_url, fx.token, "GET", f"/api/v1/admin/sessions/{orig_zid}/tsv"
        )
        assert st_dl == 200
        dl_text = dl_bytes.decode("utf-8")
        _comments, dl_headers, _dl_rows = tc.parse_logical_tsv_stream(dl_text)
        assert len(dl_headers) == 92
        assert "SentenceDestination" in dl_headers and "SentenceDestination2" in dl_headers

        json_reimp_zid = "20261220090002"
        st_json_reimp, pay_json_reimp = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/sessions/import-tsv",
            {"tsv_content": dl_text, "session_zid": json_reimp_zid, "language": "de"},
        )
        assert st_json_reimp == 200, (st_json_reimp, pay_json_reimp)

        raw_reimp_zid = "20261220090003"
        st_raw_reimp, raw_reimp_bytes = _admin_raw_request(
            fx.base_url,
            fx.token,
            "POST",
            f"/api/v1/admin/sessions/import-tsv?session_zid={raw_reimp_zid}&language=de",
            dl_bytes,
        )
        assert st_raw_reimp == 200, (st_raw_reimp, raw_reimp_bytes.decode("utf-8"))

        ro = KardenwortDB(db_path=db_file, read_only=True)
        for check_zid in (json_reimp_zid, raw_reimp_zid):
            bundle = ro.get_session_bundle(check_zid)
            assert bundle is not None
            sents = {s["sentence_index"]: s for s in bundle["sentences"]}
            assert sents[1]["sentence_source"] == src_1
            assert sents[1]["sentence_destination"] == dst_1
            assert sents[1]["sentence_destination2"] == dst2_1
            assert sents[2]["sentence_source"] == src_2
            assert sents[2]["sentence_destination"] == dst_2
            assert sents[2]["sentence_destination2"] == dst2_2

        dup_cases = [
            (
                "20261220090004",
                "TokenOrder\tSentenceDestination\tSentenceDestination\tWordSource\n0\tA\tB\tHaus\n",
            ),
            (
                "20261220090005",
                "TokenOrder\tWordSource\tlemma\tSentenceSource\n0\tHaus\tHaus\tDas Haus.\n",
            ),
        ]
        for dup_zid, dup_tsv in dup_cases:
            st_dup, pay_dup = _admin_json_request(
                fx.base_url,
                fx.token,
                "POST",
                "/api/v1/sessions/import-tsv",
                {"tsv_content": dup_tsv, "session_zid": dup_zid, "language": "de"},
            )
            assert st_dup == 400, (dup_zid, st_dup, pay_dup)
            assert pay_dup.get("error_code") == "INVALID_PAYLOAD"
            assert ro.get_session_bundle(dup_zid) is None

    mig_env = _make_project_env(tmp_path / "mig", mapping_text=real_mapping_text)
    mig_zid = "20261220090010"
    (mig_env["results_dir"] / f"{mig_zid}-real92.de.tsv").write_bytes(dl_bytes)
    (mig_env["results_dir"] / f"{mig_zid}-real92.de.txt").write_bytes(source_raw_text.encode("utf-8"))
    mig_res = desk.migrate_tsvs_to_db(
        mig_env["results_dir"],
        config=mig_env["config"],
        resolved_paths=mig_env["resolved_paths"],
    )
    assert mig_res["migrated_sessions"] == 1, mig_res
    assert mig_res["failed_files"] == 0, mig_res
    mig_ro = KardenwortDB(db_path=mig_env["resolved_paths"]["sqlite_db_path"], read_only=True)
    mig_bundle = mig_ro.get_session_bundle(mig_zid)
    assert mig_bundle is not None
    assert mig_bundle["session"]["source_raw_text"] == source_raw_text
    mig_sents = {s["sentence_index"]: s for s in mig_bundle["sentences"]}
    assert mig_sents[1]["sentence_destination"] == dst_1
    assert mig_sents[1]["sentence_destination2"] == dst2_1
    assert mig_sents[2]["sentence_destination"] == dst_2
    assert mig_sents[2]["sentence_destination2"] == dst2_2


def test_r3_soft_delete_project_rejects_cycles_and_depth_overflow_atomically(tmp_path: Path):
    """Audit 20261220000416 R3: soft_delete_project validates cycles and depth atomically."""
    from kardenwort_db import QueryExecutionError

    def _snapshot_deleted(db_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        ro = KardenwortDB(db_path=db_path, migrations_dir=MIGRATIONS_DIR, read_only=True)
        projects = ro.list_projects(include_deleted=True)
        with ro.get_connection(read_only=True) as conn:
            sess_deleted = {
                str(r["zid"]): r["deleted_at"]
                for r in conn.execute("SELECT zid, deleted_at FROM sessions ORDER BY zid ASC;").fetchall()
            }
        return projects, sess_deleted

    with _AdminControllerFixture(tmp_path / "cycle", token="r3-token") as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]

        healthy_root = db.create_project(title="Healthy Root", slug="healthy-root")
        healthy_child = db.create_project(title="Healthy Child", slug="healthy-child", parent_id=healthy_root)
        user_zid = "20261220091001"
        healthy_synth_zid = "20261220091002"
        cyc_synth_zid = "20261220091003"
        _seed_admin_session(db, user_zid, slug="user-sess", language="de", raw_text="User.")
        _seed_admin_session(
            db, healthy_synth_zid, slug="healthy-synth", language="de",
            raw_text="Synth healthy.", synthesized_project_id=healthy_root,
        )
        assert db.link_session_to_project(healthy_root, user_zid) is True

        cyc_a = db.create_project(title="Cyc A", slug="cyc-a")
        cyc_b = db.create_project(title="Cyc B", slug="cyc-b", parent_id=cyc_a)
        _seed_admin_session(
            db, cyc_synth_zid, slug="cyc-synth", language="de",
            raw_text="Synth cycle.", synthesized_project_id=cyc_a,
        )
        with db.get_connection() as conn:
            conn.execute("UPDATE projects SET parent_id = ? WHERE id = ?;", (cyc_b, cyc_a))

        before_projects, before_sessions = _snapshot_deleted(db_file)
        with pytest.raises(QueryExecutionError) as direct_err:
            db.soft_delete_project(cyc_a)
        assert direct_err.value.error_code == "INVALID_STATE"
        assert direct_err.value.details
        assert _snapshot_deleted(db_file) == (before_projects, before_sessions)

        st_cyc, pay_cyc = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/delete", {"project_id": cyc_a}
        )
        assert st_cyc == 500, (st_cyc, pay_cyc)
        assert pay_cyc.get("error_code") == "INVALID_STATE", pay_cyc
        assert pay_cyc.get("details"), pay_cyc
        assert _snapshot_deleted(db_file) == (before_projects, before_sessions)

        st_ok, pay_ok = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/delete", {"project_id": healthy_root}
        )
        assert st_ok == 200 and pay_ok["data"]["ok"] is True
        ro = KardenwortDB(db_path=db_file, migrations_dir=MIGRATIONS_DIR, read_only=True)
        assert ro.get_project(healthy_root) is None
        assert ro.get_project(healthy_child) is None
        assert ro.get_session(healthy_synth_zid) is None
        assert ro.get_session(user_zid) is not None

        assert db.soft_delete_project(999999) is False
        assert db.soft_delete_project(healthy_root) is False
        for absent_id in (999999, healthy_root):
            st_abs, pay_abs = _admin_json_request(
                fx.base_url, fx.token, "POST", "/api/v1/admin/projects/delete", {"project_id": absent_id}
            )
            assert st_abs == 200 and pay_abs["data"]["ok"] is False

    depth_env = _make_project_env(tmp_path / "depth")
    depth_db: KardenwortDB = depth_env["db"]
    depth_file: Path = depth_env["resolved_paths"]["sqlite_db_path"]
    root_id: int | None = None
    prev_id: int | None = None
    for idx in range(101):
        prev_id = depth_db.create_project(title=f"Depth {idx}", parent_id=prev_id)
        if root_id is None:
            root_id = prev_id
    with depth_db.get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO projects (parent_id, title, slug, description, order_index) "
            "VALUES (?, 'Depth 101', 'depth-101', '', 0);",
            (prev_id,),
        )
        too_deep_id = int(cur.lastrowid)

    for target_id in (root_id, too_deep_id):
        with pytest.raises(QueryExecutionError) as depth_err:
            depth_db.soft_delete_project(int(target_id))
        assert depth_err.value.error_code == "INVALID_STATE"
    ro_depth = KardenwortDB(db_path=depth_file, migrations_dir=MIGRATIONS_DIR, read_only=True)
    assert all(p["deleted_at"] is None for p in ro_depth.list_projects(include_deleted=True))


def test_r4_import_tsv_rejects_non_string_params_and_conflicting_query_body_filenames(tmp_path: Path):
    """Audit 20261220000416 R4: Non-string params and conflicting query/body filenames return HTTP 400."""
    with _AdminControllerFixture(tmp_path / "r4", token="r4-token") as fx:
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        ro = KardenwortDB(db_path=db_file, read_only=True)
        minimal_tsv = "TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\t1\tHallo.\tHallo\n"

        invalid_fields: list[tuple[str, list[Any]]] = [
            ("filename", [123, True, False, [], {}]),
            ("language", [123, True, False, 0, []]),
            ("slug", [123, True, False, 0, {}]),
        ]
        for route in ("/api/v1/sessions/import-tsv", "/api/v1/admin/sessions/import-tsv"):
            for field_name, bad_values in invalid_fields:
                for bad_val in bad_values:
                    st, pay = _admin_json_request(
                        fx.base_url,
                        fx.token,
                        "POST",
                        route,
                        {"tsv_content": minimal_tsv, field_name: bad_val},
                    )
                    assert st == 400, (route, field_name, bad_val, st, pay)
                    assert pay.get("error_code") == "INVALID_PAYLOAD", (route, field_name, bad_val, pay)

            st_conf, pay_conf = _admin_json_request(
                fx.base_url,
                fx.token,
                "POST",
                f"{route}?filename=20261219199901-a.de.tsv",
                {"tsv_content": minimal_tsv, "filename": "20261219199902-b.de.tsv"},
            )
            assert st_conf == 400, (route, st_conf, pay_conf)
            assert pay_conf.get("error_code") == "INVALID_PAYLOAD", (route, pay_conf)
            assert ro.get_session_bundle("20261219199901") is None
            assert ro.get_session_bundle("20261219199902") is None

        st_match, pay_match = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/sessions/import-tsv?filename=20261219199903-a.de.tsv",
            {"tsv_content": minimal_tsv, "filename": "20261219199903-b.de.tsv"},
        )
        assert st_match == 200, (st_match, pay_match)
        assert pay_match["data"]["session_zid"] == "20261219199903"
        assert ro.get_session_bundle("20261219199903") is not None


# =============================================================================
# 8. Step 7.15 Phase 2: Membership Precondition Controls (F1, Task 2.2)
# =============================================================================


def _admin_json_request_with_headers(
    base_url: str,
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    import urllib.error
    import urllib.request

    headers: dict[str, str] = {}
    if token:
        headers["X-API-Token"] = token
    if extra_headers:
        headers.update(extra_headers)
    raw_data: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        raw_data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(f"{base_url}{path}", data=raw_data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _get_membership_fp(base_url: str, token: str, query_string: str = "") -> tuple[dict[str, Any], str]:
    suffix = f"?{query_string}" if query_string else ""
    st, body = _admin_json_request(base_url, token, "GET", f"/api/v1/admin/sessions{suffix}")
    assert st == 200, (st, body)
    data = body["data"]
    fp = data.get("membership_fingerprint")
    assert isinstance(fp, str) and fp, f"Expected membership_fingerprint in list response: {data}"
    return data, fp


def _warm_session_caches(fx: _AdminControllerFixture, zids: list[str]) -> None:
    for z in zids:
        fx.server.arbiter.sessions[z] = {"zid": z}
        with fx.server.arbiter.enrichment_queue._lock:
            fx.server.arbiter.enrichment_queue._progressive_generations[z] = 1


def _assert_caches_untouched(fx: _AdminControllerFixture, zids: list[str]) -> None:
    for z in zids:
        assert z in fx.server.arbiter.sessions
        with fx.server.arbiter.enrichment_queue._lock:
            assert fx.server.arbiter.enrichment_queue._progressive_generations[z] == 1


def test_f1_membership_precondition_equal_count_swap_eligibility_and_exclusions(tmp_path: Path):
    """Step 7.15 Task 2.2: Fingerprint rejects equal-count swaps, eligibility drift, and excluded-member drift."""
    hdr = "X-Admin-Membership-Fingerprint"
    with _AdminControllerFixture(tmp_path / "p2_swap", token="p2-swap-token") as fx:
        db: KardenwortDB = fx.env["db"]
        ro_db = KardenwortDB(db_path=fx.env["resolved_paths"]["sqlite_db_path"], read_only=True)
        p_target = db.create_project(title="Target", slug="target")
        p_alt = db.create_project(title="Alt", slug="alt")
        de1, de2, de3, de_swap = "20261220100101", "20261220100102", "20261220100103", "20261220100104"
        en1, en2 = "20261220100201", "20261220100202"
        for z, lang in ((de1, "de"), (de2, "de"), (de3, "de"), (en1, "en")):
            _seed_admin_session(db, z, slug=f"s-{z[-2:]}", language=lang)
        _warm_session_caches(fx, [de1, de2, de3, en1])

        # Same filter across pages produces identical deterministic fingerprint
        p1_data, fp_de_p1 = _get_membership_fp(fx.base_url, fx.token, "language=de&limit=2&offset=0")
        p2_data, fp_de_p2 = _get_membership_fp(fx.base_url, fx.token, "language=de&limit=2&offset=2")
        assert p1_data["total_count"] == 3 and p2_data["total_count"] == 3
        assert fp_de_p1 == fp_de_p2

        # Unrelated session outside filter does NOT invalidate de fingerprint
        _seed_admin_session(db, en2, slug="en-extra", language="en")
        # Equal-count swap INSIDE de filter DOES invalidate both batch-link and batch-delete
        assert db.soft_delete_session(de1) is True
        _seed_admin_session(db, de_swap, slug="de-swap", language="de")
        assert ro_db.search_sessions(language="de")[1] == 3
        _warm_session_caches(fx, [de_swap])

        for path, payload in (
            (
                "/api/v1/admin/projects/batch-link",
                {"project_id": p_target, "mode": "all_matching", "filter": {"language": "de"}, "excluded_zids": []},
            ),
            (
                "/api/v1/admin/sessions/batch-delete",
                {"mode": "all_matching", "filter": {"language": "de"}, "excluded_zids": []},
            ),
            (
                "/api/v1/admin/sessions/batch-delete",
                {"mode": "all_matching", "filter": {"language": "de"}, "excluded_zids": [de1, de2, de3]},
            ),
        ):
            st, res = _admin_json_request_with_headers(
                fx.base_url, fx.token, "POST", path, payload, {hdr: fp_de_p1}
            )
            assert st == 409 and res.get("error_code") == "ROW_STALE", (path, st, res)

        assert ro_db.get_project_sessions(p_target) == []
        assert {r["zid"] for r in ro_db.search_sessions(language="de")[0]} == {de2, de3, de_swap}
        _assert_caches_untouched(fx, [de2, de3, de_swap, en1])

        # Excluded member swap inside filter still yields 409 ROW_STALE (compared BEFORE exclusions)
        _, fp_de_fresh = _get_membership_fp(fx.base_url, fx.token, "language=de")
        de_swap2 = "20261220100105"
        assert db.soft_delete_session(de3) is True
        _seed_admin_session(db, de_swap2, slug="de-swap2", language="de")
        st_ex, res_ex = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "all_matching", "filter": {"language": "de"}, "excluded_zids": [de3]},
            {hdr: fp_de_fresh},
        )
        assert st_ex == 409 and res_ex.get("error_code") == "ROW_STALE"

        # Unrelated en addition still succeeds with valid de fingerprint; all-excluded returns 0
        _, fp_de_now = _get_membership_fp(fx.base_url, fx.token, "language=de")
        _seed_admin_session(db, "20261220100299", slug="en-unrel", language="en")
        st_noop, res_noop = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "all_matching", "filter": {"language": "de"}, "excluded_zids": [de2, de_swap, de_swap2]},
            {hdr: fp_de_now},
        )
        assert st_noop == 200 and res_noop["data"]["deleted_count"] == 0

        # Eligibility change via project Trash / restore / link invalidates assigned=unassigned precondition
        _, fp_unassigned = _get_membership_fp(fx.base_url, fx.token, "assigned=unassigned")
        assert db.link_session_to_project(p_alt, en1) is True
        st_elig, res_elig = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p_target, "mode": "all_matching", "filter": {"assigned": "unassigned"}},
            {hdr: fp_unassigned},
        )
        assert st_elig == 409 and res_elig.get("error_code") == "ROW_STALE"
        assert ro_db.get_project_sessions(p_target) == []

        # Trashing p_alt makes en1 unassigned again; re-read fp_assigned then trash p_alt -> 409
        _, fp_assigned = _get_membership_fp(fx.base_url, fx.token, "assigned=assigned")
        assert db.soft_delete_project(p_alt) is True
        st_tr, res_tr = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "all_matching", "filter": {"assigned": "assigned"}},
            {hdr: fp_assigned},
        )
        assert st_tr == 409 and res_tr.get("error_code") == "ROW_STALE"
        assert ro_db.get_session(en1) is not None


def test_f1_membership_precondition_explicit_stale_project_headers_and_duplicates(tmp_path: Path):
    """Step 7.15 Task 2.2: Explicit scope, stale project, malformed headers, duplicates, and legacy direct APIs."""
    hdr = "X-Admin-Membership-Fingerprint"
    with _AdminControllerFixture(tmp_path / "p2_exp", token="p2-exp-token") as fx:
        db: KardenwortDB = fx.env["db"]
        ro_db = KardenwortDB(db_path=fx.env["resolved_paths"]["sqlite_db_path"], read_only=True)
        p_live = db.create_project(title="Live Dest", slug="live-dest")
        p_gone = db.create_project(title="Gone Dest", slug="gone-dest")
        s1, s2, s3 = "20261220101101", "20261220101102", "20261220101103"
        for z in (s1, s2, s3):
            _seed_admin_session(db, z, slug=f"e-{z[-2:]}", language="de")
        _warm_session_caches(fx, [s1, s2, s3])

        # Malformed / blank precondition headers are rejected (400 INVALID_PAYLOAD), never ignored
        for bad_hdr in ("", "   ", "not-a-token", "v1.bad!.deadbeef", "v1.e30." + ("a" * 64)):
            st_bad, res_bad = _admin_json_request_with_headers(
                fx.base_url,
                fx.token,
                "POST",
                "/api/v1/admin/sessions/batch-delete",
                {"mode": "explicit", "session_zids": [s1]},
                {hdr: bad_hdr},
            )
            assert st_bad == 400 and res_bad.get("error_code") == "INVALID_PAYLOAD", (bad_hdr, st_bad, res_bad)

        # Mismatched filter token (de token sent with filter={}) yields 409 ROW_STALE
        _, fp_de = _get_membership_fp(fx.base_url, fx.token, "language=de")
        st_mm, res_mm = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "all_matching", "filter": {}, "excluded_zids": []},
            {hdr: fp_de},
        )
        assert st_mm == 409 and res_mm.get("error_code") == "ROW_STALE"

        # Stale/trashed target project with precondition returns 409 ROW_STALE (direct API still returns 400)
        _, fp_all = _get_membership_fp(fx.base_url, fx.token)
        assert db.soft_delete_project(p_gone) is True
        st_proj, res_proj = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p_gone, "mode": "explicit", "session_zids": [s1]},
            {hdr: fp_all},
        )
        assert st_proj == 409 and res_proj.get("error_code") == "ROW_STALE"
        st_proj_direct, _ = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p_gone, "mode": "explicit", "session_zids": [s1]},
        )
        assert st_proj_direct == 400

        # Valid explicit ordered link preserves order; duplicate link under filter={} is idempotent 0
        st_ln1, res_ln1 = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p_live, "mode": "explicit", "session_zids": [s3, s1]},
            {hdr: fp_all},
        )
        assert st_ln1 == 200 and res_ln1["data"]["linked_count"] == 2
        assert [r["session_zid"] for r in ro_db.get_project_sessions(p_live)] == [s3, s1]
        st_ln2, res_ln2 = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p_live, "mode": "explicit", "session_zids": [s3, s1]},
            {hdr: fp_all},
        )
        assert st_ln2 == 200 and res_ln2["data"]["linked_count"] == 0
        assert [r["session_zid"] for r in ro_db.get_project_sessions(p_live)] == [s3, s1]

        # Explicit link under assigned=unassigned fails with 409 when a requested ID is already linked
        _, fp_un = _get_membership_fp(fx.base_url, fx.token, "assigned=unassigned")
        assert db.link_session_to_project(p_live, s2) is True
        st_inelig, res_inelig = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/batch-link",
            {"project_id": p_live, "mode": "explicit", "session_zids": [s2]},
            {hdr: fp_un},
        )
        assert st_inelig == 409 and res_inelig.get("error_code") == "ROW_STALE"

        # Explicit delete where one target is already deleted rejects ALL targets atomically
        _, fp_before_del = _get_membership_fp(fx.base_url, fx.token)
        assert db.soft_delete_session(s1) is True
        st_part, res_part = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "explicit", "session_zids": [s2, s1]},
            {hdr: fp_before_del},
        )
        assert st_part == 409 and res_part.get("error_code") == "ROW_STALE"
        assert ro_db.get_session(s2) is not None and ro_db.get_session(s3) is not None

        # Duplicate batch-delete submission: first 200, second 409 ROW_STALE
        _, fp_del_ok = _get_membership_fp(fx.base_url, fx.token)
        st_d1, res_d1 = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "explicit", "session_zids": [s2]},
            {hdr: fp_del_ok},
        )
        assert st_d1 == 200 and res_d1["data"]["deleted_count"] == 1
        st_d2, res_d2 = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "explicit", "session_zids": [s2]},
            {hdr: fp_del_ok},
        )
        assert st_d2 == 409 and res_d2.get("error_code") == "ROW_STALE"
        assert ro_db.get_session(s3) is not None

        # Explicit all-excluded: fresh fp -> 200/0, stale fp -> 409 ROW_STALE
        _, fp_s3 = _get_membership_fp(fx.base_url, fx.token)
        st_ae_ok, res_ae_ok = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "explicit", "session_zids": [s3], "excluded_zids": [s3]},
            {hdr: fp_s3},
        )
        assert st_ae_ok == 200 and res_ae_ok["data"]["deleted_count"] == 0
        st_ae_stale, res_ae_stale = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "explicit", "session_zids": [s3], "excluded_zids": [s3]},
            {hdr: fp_del_ok},
        )
        assert st_ae_stale == 409 and res_ae_stale.get("error_code") == "ROW_STALE"


def test_f1_membership_precondition_concurrent_writers_barrier(tmp_path: Path):
    """Step 7.15 Task 2.2: Concurrent writers racing on one fingerprint yield exactly one 200 and one 409."""
    import threading

    hdr = "X-Admin-Membership-Fingerprint"
    with _AdminControllerFixture(tmp_path / "p2_race", token="p2-race-token") as fx:
        db: KardenwortDB = fx.env["db"]
        ro_db = KardenwortDB(db_path=fx.env["resolved_paths"]["sqlite_db_path"], read_only=True)
        p_a = db.create_project(title="Race A", slug="race-a")
        p_b = db.create_project(title="Race B", slug="race-b")
        zids = ["20261220102101", "20261220102102", "20261220102103"]
        for z in zids:
            _seed_admin_session(db, z, slug=f"r-{z[-2:]}", language="de")

        # Race 1: batch-link under assigned=unassigned
        _, fp_un = _get_membership_fp(fx.base_url, fx.token, "assigned=unassigned")
        link_barrier = threading.Barrier(2)
        link_results: list[tuple[int, dict[str, Any]]] = []
        link_lock = threading.Lock()

        def _link_worker(pid: int) -> None:
            link_barrier.wait(timeout=5)
            res = _admin_json_request_with_headers(
                fx.base_url,
                fx.token,
                "POST",
                "/api/v1/admin/projects/batch-link",
                {"project_id": pid, "mode": "all_matching", "filter": {"assigned": "unassigned"}},
                {hdr: fp_un},
            )
            with link_lock:
                link_results.append(res)

        t1 = threading.Thread(target=_link_worker, args=(p_a,))
        t2 = threading.Thread(target=_link_worker, args=(p_b,))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert sorted(st for st, _ in link_results) == [200, 409], link_results
        loser_link = next(body for st, body in link_results if st == 409)
        assert loser_link.get("error_code") == "ROW_STALE"
        assert sorted([len(ro_db.get_project_sessions(p_a)), len(ro_db.get_project_sessions(p_b))]) == [0, 3]

        # Race 2: batch-delete on all matching
        _, fp_del = _get_membership_fp(fx.base_url, fx.token, "language=de")
        del_barrier = threading.Barrier(2)
        del_results: list[tuple[int, dict[str, Any]]] = []
        del_lock = threading.Lock()

        def _del_worker() -> None:
            del_barrier.wait(timeout=5)
            res = _admin_json_request_with_headers(
                fx.base_url,
                fx.token,
                "POST",
                "/api/v1/admin/sessions/batch-delete",
                {"mode": "all_matching", "filter": {"language": "de"}, "excluded_zids": []},
                {hdr: fp_del},
            )
            with del_lock:
                del_results.append(res)

        d1 = threading.Thread(target=_del_worker)
        d2 = threading.Thread(target=_del_worker)
        d1.start()
        d2.start()
        d1.join(timeout=10)
        d2.join(timeout=10)
        assert sorted(st for st, _ in del_results) == [200, 409], del_results
        loser_del = next(body for st, body in del_results if st == 409)
        assert loser_del.get("error_code") == "ROW_STALE"
        winner_del = next(body for st, body in del_results if st == 200)
        assert winner_del["data"]["deleted_count"] == 3
        assert ro_db.search_sessions(language="de")[1] == 0


# =============================================================================
# 9. Step 7.15 Phase 4: Reversible TSV Transport & Migration (F4, F5)
# =============================================================================


def _assert_session_bundle_matches_expected(
    bundle: dict[str, Any] | None,
    *,
    expected_session: dict[str, Any],
    expected_sentences: list[dict[str, Any]],
    expected_words: list[dict[str, Any]],
    label: str,
) -> None:
    assert bundle is not None, label
    sess = bundle["session"]
    for key, val in expected_session.items():
        assert sess[key] == val, (label, "session", key, sess[key], val)

    got_sents = sorted(bundle["sentences"], key=lambda r: r["sentence_index"])
    assert len(got_sents) == len(expected_sentences), (label, "sentences_len", got_sents)
    for got_s, exp_s in zip(got_sents, expected_sentences):
        for key, val in exp_s.items():
            assert got_s[key] == val, (label, "sentence", exp_s["sentence_index"], key, got_s[key], val)

    got_words = sorted(
        bundle["words"],
        key=lambda w: (w["sentence_index"], w["token_order"], str(w["lemma"] or "").lower()),
    )
    exp_words_sorted = sorted(
        expected_words,
        key=lambda w: (w["sentence_index"], w["token_order"], str(w["lemma"] or "").lower()),
    )
    assert len(got_words) == len(exp_words_sorted), (label, "words_len", got_words)
    for got_w, exp_w in zip(got_words, exp_words_sorted):
        for key, val in exp_w.items():
            assert got_w[key] == val, (
                label,
                "word",
                (exp_w["sentence_index"], exp_w["token_order"], exp_w["lemma"]),
                key,
                got_w[key],
                val,
            )


def test_f4_real_92col_mapping_roundtrip_sparse_coords_contraction_zero_word_and_study_fields(tmp_path: Path):
    """Step 7.15 Task 4.1: Lossless 92-col round-trip preserves sparse coords, contraction, zero-word & study fields."""
    import kardenwort_tsv_contracts as tc

    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8-sig")
    expected_92_headers = list(desk.load_anki_mapping(ROOT_DIR / "anki-mapping.ini")["fields"].keys())
    assert len(expected_92_headers) == 92

    zid_a = "20261220410001"
    raw_text_a = "  Erster Satz im Park.  \n\n  Zweiter Satz.  \n123!"
    expected_sess_a = {
        "slug": "f4-real92-rich",
        "source_language": "de",
        "target_language": "ru",
        "text_mode": "multi",
        "source_raw_text": raw_text_a,
    }
    expected_sents_a = [
        {
            "sentence_index": 1,
            "sentence_source": "  Erster Satz im Park.  ",
            "sentence_destination": "  Main Dest 1.  ",
            "sentence_destination2": "  Pad Dest 1.  ",
            "sentence_source_ipa": "/\u02c8e\u02d0\u0250\u032fst\u0250/",
            "sentence_source_audio": "[sound:s1.mp3]",
            "text_provenance": "live:google",
        },
        {
            "sentence_index": 2,
            "sentence_source": "  Zweiter Satz.  ",
            "sentence_destination": "  Main Dest 2.  ",
            "sentence_destination2": "  Pad Dest 2.  ",
            "sentence_source_ipa": None,
            "sentence_source_audio": None,
            "text_provenance": "live:deepl",
        },
        {
            "sentence_index": 3,
            "sentence_source": "123!",
            "sentence_destination": "123-main!",
            "sentence_destination2": "123-pad!",
            "sentence_source_ipa": "/123/",
            "sentence_source_audio": "[sound:s3.mp3]",
            "text_provenance": "live:google",
        },
    ]
    expected_words_a = [
        {
            "sentence_index": 1,
            "token_order": 3,
            "quotation": "Satz",
            "inflected_form": "Satzes",
            "lemma": "Satz",
            "pos": "n.",
            "gender": "m",
            "morphology": "Noun|Masc|Gen|Sg",
            "ipa": "/zats/",
            "word_destination": "  \u043f\u0440\u0435\u0434\u043b\u043e\u0436\u0435\u043d\u0438\u0435  ",
            "word_destination_inflected": "\u043f\u0440\u0435\u0434\u043b\u043e\u0436\u0435\u043d\u0438\u044f",
            "selected": 1,
            "leitner_box": 4,
            "leitner_due": "2026-12-31",
            "deck": "German::DeckA",
            "classification_oxford": "A2",
            "classification_goethe": "B1",
            "word_provenance": "live:google",
            "extra_fields": {
                "Note": "Independent note 1",
                "TextSourceURL": "https://example.test/article-1",
                "WordSource2": "AltSatz2",
                "WordSourceInflectedForm2": "AltSatzes2",
                "Source": "Book A",
                "SourceURL": "https://example.test/src-1",
                "TextSource": "Chapter 1",
                "TextDestination": "\u0413\u043b\u0430\u0432\u0430 1",
                "WordRussian": "\u0444\u0440\u0430\u0437\u0430",
                "Image": "<img src='a.png'>",
                "ToggleAlwaysEmptyField": "keep-explicit",
            },
        },
        {
            "sentence_index": 1,
            "token_order": 8,
            "quotation": "Park",
            "inflected_form": "Park",
            "lemma": "Park",
            "pos": "n.",
            "gender": "m",
            "morphology": None,
            "ipa": None,
            "word_destination": "\u043f\u0430\u0440\u043a",
            "word_destination_inflected": None,
            "selected": 0,
            "leitner_box": 2,
            "leitner_due": None,
            "deck": None,
            "classification_oxford": None,
            "classification_goethe": None,
            "word_provenance": "live:deepl",
            "extra_fields": {
                "Note": "",
                "TextSourceURL": "",
                "WordSource2": "",
                "WordSourceInflectedForm2": "",
            },
        },
        {
            "sentence_index": 2,
            "token_order": 0,
            "quotation": "Zweiter",
            "inflected_form": "Zweiter",
            "lemma": "zweiter",
            "pos": "adj.",
            "gender": None,
            "morphology": None,
            "ipa": None,
            "word_destination": "\u0432\u0442\u043e\u0440\u043e\u0439",
            "word_destination_inflected": None,
            "selected": 1,
            "leitner_box": 1,
            "leitner_due": None,
            "deck": None,
            "classification_oxford": None,
            "classification_goethe": None,
            "word_provenance": None,
            "extra_fields": None,
        },
    ]

    zid_b = "20261220410002"
    expected_sess_b = {
        "slug": "f4-im-contraction",
        "source_language": "de",
        "target_language": "ru",
        "text_mode": "single",
        "source_raw_text": "Ich bin im Haus.",
    }
    expected_sents_b = [
        {
            "sentence_index": 1,
            "sentence_source": "Ich bin im Haus.",
            "sentence_destination": "\u042f \u0432 \u0434\u043e\u043c\u0435.",
            "sentence_destination2": "\u042f \u0432 \u0434\u043e\u043c\u0435 (2).",
            "sentence_source_ipa": None,
            "sentence_source_audio": None,
            "text_provenance": "live:google",
        },
    ]
    expected_words_b = [
        {
            "sentence_index": 1,
            "token_order": 3,
            "quotation": "im",
            "inflected_form": "im",
            "lemma": "in",
            "pos": "prep.",
            "gender": None,
            "morphology": None,
            "ipa": None,
            "word_destination": "\u0432",
            "word_destination_inflected": None,
            "selected": 1,
            "leitner_box": 1,
            "leitner_due": None,
            "deck": None,
            "classification_oxford": None,
            "classification_goethe": None,
            "word_provenance": "live:google",
            "extra_fields": {"Note": "prep-note", "WordSource2": "in-alt"},
        },
        {
            "sentence_index": 1,
            "token_order": 3,
            "quotation": "im",
            "inflected_form": "im",
            "lemma": "dem",
            "pos": "art.",
            "gender": "n",
            "morphology": None,
            "ipa": None,
            "word_destination": "\u0430\u0440\u0442\u0438\u043a\u043b\u044c",
            "word_destination_inflected": None,
            "selected": 0,
            "leitner_box": 1,
            "leitner_due": None,
            "deck": None,
            "classification_oxford": None,
            "classification_goethe": None,
            "word_provenance": "live:google",
            "extra_fields": {"Note": "art-note", "WordSourceInflectedForm2": "dem-alt"},
        },
    ]

    with _AdminControllerFixture(tmp_path / "primary", token="f4-real92-tok", mapping_text=real_mapping_text) as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]

        db.save_session_bundle(
            session={"zid": zid_a, **expected_sess_a},
            sentences=[{"session_zid": zid_a, **s} for s in expected_sents_a],
            words=[{"session_zid": zid_a, **w} for w in expected_words_a],
        )
        db.save_session_bundle(
            session={"zid": zid_b, **expected_sess_b},
            sentences=[{"session_zid": zid_b, **s} for s in expected_sents_b],
            words=[{"session_zid": zid_b, **w} for w in expected_words_b],
        )

        # Download via both GET endpoints and confirm exact 92 study headers
        dl_bytes_by_zid: dict[str, bytes] = {}
        for z in (zid_a, zid_b):
            st_1, b_1 = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z}/tsv")
            st_2, b_2 = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/admin/sessions/{z}/tsv")
            assert st_1 == 200 and st_2 == 200
            assert b_1 == b_2
            _c, dl_headers, _r = tc.parse_logical_tsv_stream(b_1.decode("utf-8"))
            assert len(dl_headers) == 92
            assert dl_headers == expected_92_headers
            dl_bytes_by_zid[z] = b_1

        ro = KardenwortDB(db_path=db_file, read_only=True)
        for src_zid, exp_sess, exp_sents, exp_words, base_idx in (
            (zid_a, expected_sess_a, expected_sents_a, expected_words_a, 10),
            (zid_b, expected_sess_b, expected_sents_b, expected_words_b, 20),
        ):
            raw_dl = dl_bytes_by_zid[src_zid]
            text_dl = raw_dl.decode("utf-8")
            for offset, (route, mode) in enumerate(
                (
                    ("/api/v1/sessions/import-tsv", "json"),
                    ("/api/v1/admin/sessions/import-tsv", "json"),
                    ("/api/v1/sessions/import-tsv", "raw"),
                    ("/api/v1/admin/sessions/import-tsv", "raw"),
                )
            ):
                new_zid = f"2026122041{base_idx + offset:04d}"
                if mode == "json":
                    st, pay = _admin_json_request(
                        fx.base_url,
                        fx.token,
                        "POST",
                        route,
                        {"tsv_content": text_dl, "session_zid": new_zid},
                    )
                    assert st == 200, (route, mode, new_zid, st, pay)
                else:
                    st, body = _admin_raw_request(
                        fx.base_url,
                        fx.token,
                        "POST",
                        f"{route}?session_zid={new_zid}",
                        raw_dl,
                    )
                    assert st == 200, (route, mode, new_zid, st, body.decode("utf-8"))

                reopened = ro.get_session_bundle(new_zid)
                _assert_session_bundle_matches_expected(
                    reopened,
                    expected_session=exp_sess,
                    expected_sentences=exp_sents,
                    expected_words=exp_words,
                    label=f"{src_zid}:{route}:{mode}",
                )

        # Verify SqliteStorageAdapter.restore_session preserves explicit empty WordSource2 on (1, 8)
        imported_a_zid = "20261220410010"
        restored_a = SqliteStorageAdapter(
            config=fx.env["config"],
            resolved_paths=fx.env["resolved_paths"],
            db_path=db_file,
            read_only=True,
        ).restore_session(imported_a_zid)
        ws2_col = restored_a["headers"].index("WordSource2")
        ws2_inf_col = restored_a["headers"].index("WordSourceInflectedForm2")
        q_col = restored_a["headers"].index("Quotation")
        by_q = {row[q_col]: row for row in restored_a["data_rows"]}
        assert by_q["Satz"][ws2_col] == "AltSatz2"
        assert by_q["Satz"][ws2_inf_col] == "AltSatzes2"
        assert by_q["Park"][ws2_col] == ""
        assert by_q["Park"][ws2_inf_col] == ""

    # Cold database import of exact downloaded bytes
    with _AdminControllerFixture(tmp_path / "cold", token="f4-cold-tok", mapping_text=real_mapping_text) as cold_fx:
        cold_zid = "20261220410099"
        st_cold, cold_body = _admin_raw_request(
            cold_fx.base_url,
            cold_fx.token,
            "POST",
            f"/api/v1/sessions/import-tsv?session_zid={cold_zid}",
            dl_bytes_by_zid[zid_a],
        )
        assert st_cold == 200, (st_cold, cold_body.decode("utf-8"))
        cold_ro = KardenwortDB(db_path=cold_fx.env["resolved_paths"]["sqlite_db_path"], read_only=True)
        _assert_session_bundle_matches_expected(
            cold_ro.get_session_bundle(cold_zid),
            expected_session=expected_sess_a,
            expected_sentences=expected_sents_a,
            expected_words=expected_words_a,
            label="cold-db",
        )


def test_f5_unicode_separators_padded_headers_aliases_query_multiplicity_and_oversized_ints(tmp_path: Path):
    """Step 7.15 Task 4.2: Unicode separators, padded headers/aliases, query multiplicity, overflow & mappings."""
    import subprocess
    import sys

    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8-sig")

    def _q(val: str) -> str:
        return '"' + val.replace('"', '""') + '"'

    src_uni = 'A\u2028B\u2029C\u0085D\u000bE\rF\r\nG\n# hash\t"q"'
    dst_uni = 'X\u2028Y\u2029Z\u0085W\u000bV\r\nU'
    unquoted_uni = 'Wort\u2028X\u2029Y\u0085Z\u000b'
    uni_tsv = (
        "\ufeff"
        "# leading comment\r"
        "\r\n"
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination\t"
        "Quotation\tWordSource\tWordDestination\tDeskSelected\n"
        f"0\t1\t{_q(src_uni)}\t{_q(dst_uni)}\t{_q(unquoted_uni)}\t{unquoted_uni}\t"
        "\u043f\u0435\u0440\u0435\u0432\u043e\u0434\t1\n"
        f"2\t2\tPlain sentence.\tPlain dest.\tHaus\tHaus\t\u0434\u043e\u043c\t0\n"
    )

    with _AdminControllerFixture(tmp_path / "f5_http", token="f5-tok", mapping_text=real_mapping_text) as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        ro = KardenwortDB(db_path=db_file, read_only=True)

        # 1. Unicode separators, CR/LF/CRLF, BOM, quotes, tabs, blanks, hash lines across both aliases & modes
        for idx, (route, mode) in enumerate(
            (
                ("/api/v1/sessions/import-tsv", "json"),
                ("/api/v1/admin/sessions/import-tsv", "json"),
                ("/api/v1/sessions/import-tsv", "raw"),
                ("/api/v1/admin/sessions/import-tsv", "raw"),
            ),
            start=1,
        ):
            uzid = f"2026122042010{idx}"
            if mode == "json":
                st, pay = _admin_json_request(
                    fx.base_url, fx.token, "POST", route, {"tsv_content": uni_tsv, "session_zid": uzid}
                )
                assert st == 200, (route, mode, st, pay)
            else:
                st, raw = _admin_raw_request(
                    fx.base_url, fx.token, "POST", f"{route}?session_zid={uzid}", uni_tsv.encode("utf-8")
                )
                assert st == 200, (route, mode, st, raw.decode("utf-8"))
            bundle = ro.get_session_bundle(uzid)
            assert bundle is not None
            sents = {s["sentence_index"]: s for s in bundle["sentences"]}
            assert sents[1]["sentence_source"] == src_uni
            assert sents[1]["sentence_destination"] == dst_uni
            assert len(bundle["words"]) == 2
            assert bundle["words"][0]["quotation"] == unquoted_uni
            assert bundle["words"][0]["lemma"] == unquoted_uni
            assert bundle["words"][1]["token_order"] == 2

        # 2. Padded valid headers and word_translation / selected aliases survive
        padded_ok_tsv = (
            " TokenOrder \t SentenceSourceIndex \t SentenceSource \t WordSource \t word_translation \t selected \n"
            "3\t1\tDas Haus.\tHaus\t\u0434\u043e\u043c\t1\n"
        )
        for idx, (route, mode) in enumerate(
            (
                ("/api/v1/sessions/import-tsv", "json"),
                ("/api/v1/admin/sessions/import-tsv", "raw"),
            ),
            start=1,
        ):
            pzid = f"2026122042020{idx}"
            if mode == "json":
                st, pay = _admin_json_request(
                    fx.base_url, fx.token, "POST", route, {"tsv_content": padded_ok_tsv, "session_zid": pzid}
                )
                assert st == 200, (route, st, pay)
            else:
                st, raw = _admin_raw_request(
                    fx.base_url, fx.token, "POST", f"{route}?session_zid={pzid}", padded_ok_tsv.encode("utf-8")
                )
                assert st == 200, (route, st, raw.decode("utf-8"))
            p_bundle = ro.get_session_bundle(pzid)
            assert p_bundle is not None
            pw = p_bundle["words"][0]
            assert (pw["sentence_index"], pw["token_order"]) == (1, 3)
            assert pw["word_destination"] == "\u0434\u043e\u043c"
            assert pw["selected"] == 1

        # 3. Partial layout with only SentenceDestination2 configured as primary
        partial_sd2_tsv = (
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tSentenceDestination2\tWordSource\n"
            "0\t1\tDas Haus.\tPrimaryFromSD2\tHaus\n"
        )
        sd2_zid = "20261220420250"
        st_sd2, pay_sd2 = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/sessions/import-tsv",
            {"tsv_content": partial_sd2_tsv, "session_zid": sd2_zid},
        )
        assert st_sd2 == 200, (st_sd2, pay_sd2)
        sd2_bundle = ro.get_session_bundle(sd2_zid)
        assert sd2_bundle is not None
        assert sd2_bundle["sentences"][0]["sentence_destination"] == "PrimaryFromSD2"
        assert sd2_bundle["sentences"][0]["sentence_destination2"] is None

        # Verify restore_session with a partial mapping (only SD2 configured as primary) projects PrimaryFromSD2
        partial_map_file = tmp_path / "f5_http" / "partial-sd2-mapping.ini"
        partial_map_file.write_text(
            "[fields]\n"
            "TokenOrder\nSentenceSourceIndex\nSentenceSource\nSentenceDestination2\n"
            "Quotation\nWordSource\n\n"
            "[desk_columns]\n"
            "SentenceDestination2=sentence_destination\n",
            encoding="utf-8",
        )
        partial_paths = dict(fx.env["resolved_paths"], anki_mapping_file=partial_map_file)
        partial_restored = SqliteStorageAdapter(
            config=fx.env["config"],
            resolved_paths=partial_paths,
            db_path=db_file,
            read_only=True,
        ).restore_session(sd2_zid)
        p_sd2_col = partial_restored["headers"].index("SentenceDestination2")
        assert partial_restored["data_rows"][0][p_sd2_col] == "PrimaryFromSD2"

        # Verify unconfigured mapping stores SD2 in sentence_destination2 without copying to primary
        uncfg_map_file = tmp_path / "f5_http" / "uncfg-sd2-mapping.ini"
        uncfg_map_file.write_text(
            "[fields]\n"
            "TokenOrder\nSentenceSourceIndex\nSentenceSource\nSentenceDestination2\n"
            "Quotation\nWordSource\n",
            encoding="utf-8",
        )
        uncfg_bundle = desk.parse_tsv_to_bundle(
            partial_sd2_tsv,
            session_zid="20261220420251",
            resolved_paths={"anki_mapping_file": uncfg_map_file},
            allow_path=False,
        )
        assert uncfg_bundle["sentences"][0]["sentence_destination"] is None
        assert uncfg_bundle["sentences"][0]["sentence_destination2"] == "PrimaryFromSD2"

        # 4. Padded foreign owner, normalized duplicate headers, bad/mixed/oversized coords -> 400
        bad_tsv_cases: list[tuple[str, str, bytes]] = [
            (
                "padded-foreign-owner",
                "20261220420301",
                b" SessionZid \tTokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
                b"20261220999999\t0\t1\tDas Haus.\tHaus\n",
            ),
            (
                "dup-padded-header",
                "20261220420302",
                b"WordSource\t WordSource \tSentenceSource\nHaus\tBaum\tSatz.\n",
            ),
            (
                "dup-word-translation-alias",
                "20261220420303",
                b"WordSource\tWordDestination\t word_translation \tSentenceSource\nHaus\ta\tb\tSatz.\n",
            ),
            (
                "dup-selected-alias",
                "20261220420304",
                b"WordSource\tDeskSelected\t selected \tSentenceSource\nHaus\t1\t0\tSatz.\n",
            ),
            (
                "dup-session-zid-alias",
                "20261220420305",
                b" SessionZid \tsession_zid\tWordSource\tSentenceSource\n"
                b"20261220420305\t20261220420305\tHaus\tSatz.\n",
            ),
            (
                "padded-negative-token-order",
                "20261220420306",
                b" TokenOrder \tSentenceSourceIndex\tSentenceSource\tWordSource\n-1\t1\tSatz.\tHaus\n",
            ),
            (
                "mixed-blank-token-order",
                "20261220420307",
                b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\t1\tSatz.\tHaus\n\t1\tSatz.\tBaum\n",
            ),
            (
                "sqlite-int64-overflow-token-order",
                "20261220420308",
                b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
                b"9223372036854775808\t1\tSatz.\tHaus\n",
            ),
            (
                "coord-overflow-sentence-index",
                "20261220420309",
                b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
                b"0\t2147483648\tSatz.\tHaus\n",
            ),
            (
                "zero-based-shift-overflow",
                "20261220420310",
                b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
                b"0\t0\tEins.\tHaus\n1\t2147483647\tZwei.\tBaum\n",
            ),
            (
                "digit-budget-token-order",
                "20261220420311",
                b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
                + (b"9" * 5000)
                + b"\t1\tSatz.\tHaus\n",
            ),
            (
                "digit-budget-sentence-index",
                "20261220420312",
                b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\t"
                + (b"9" * 5000)
                + b"\tSatz.\tHaus\n",
            ),
            (
                "invalid-utf8",
                "20261220420313",
                b"WordSource\tSentenceSource\n\xff\xfe\tSatz.\n",
            ),
        ]
        for label, bad_zid, payload_bytes in bad_tsv_cases:
            for route in ("/api/v1/sessions/import-tsv", "/api/v1/admin/sessions/import-tsv"):
                st_err, err_raw = _admin_raw_request(
                    fx.base_url, fx.token, "POST", f"{route}?session_zid={bad_zid}", payload_bytes
                )
                err_json = json.loads(err_raw.decode("utf-8"))
                assert st_err == 400, (label, route, st_err, err_json)
                assert err_json.get("error_code") == "INVALID_PAYLOAD", (label, route, err_json)
                err_msg = str(err_json.get("message", ""))
                assert len(err_msg) < 512, (label, route, len(err_msg))
                assert ro.get_session_bundle(bad_zid) is None, (label, route)

        # 5. Duplicate query selectors, conflicting filenames/languages/slugs, conflicting JSON aliases -> 400
        minimal_tsv = "TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\t1\tHallo.\tHallo\n"
        bad_queries = [
            "?session_zid=20261220420401&session_zid=20261220420402",
            "?zid=20261220420401&zid=20261220420402",
            "?session_zid=20261220420401&session_zid=",
            "?filename=20261220420401-a.de.tsv&filename=20261220420402-b.de.tsv",
            "?filename=alpha.de.tsv&filename=beta.de.tsv",
            "?session_zid=20261220420401&language=de&language=en",
            "?session_zid=20261220420401&slug=one&slug=two",
        ]
        for qs_str in bad_queries:
            for route in ("/api/v1/sessions/import-tsv", "/api/v1/admin/sessions/import-tsv"):
                st_r, raw_r = _admin_raw_request(
                    fx.base_url, fx.token, "POST", f"{route}{qs_str}", minimal_tsv.encode("utf-8")
                )
                assert st_r == 400, (route, qs_str, st_r, raw_r.decode("utf-8"))
                assert json.loads(raw_r.decode("utf-8")).get("error_code") == "INVALID_PAYLOAD"
                st_j, pay_j = _admin_json_request(
                    fx.base_url, fx.token, "POST", f"{route}{qs_str}", {"tsv_content": minimal_tsv}
                )
                assert st_j == 400, (route, qs_str, st_j, pay_j)
                assert pay_j.get("error_code") == "INVALID_PAYLOAD"

        st_dup_body, pay_dup_body = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/sessions/import-tsv",
            {
                "tsv_content": minimal_tsv,
                "content": minimal_tsv + "1\t1\tExtra.\tExtra\n",
                "session_zid": "20261220420499",
            },
        )
        assert st_dup_body == 400 and pay_dup_body.get("error_code") == "INVALID_PAYLOAD"

        # 6. Valid collision still returns 409 ROW_STALE and preserves Trash
        trash_zid = "20261220420501"
        _seed_admin_session(db, trash_zid, slug="keep-trash", language="de", raw_text="Trashed.")
        assert db.soft_delete_session(trash_zid) is True
        st_col, pay_col = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv",
            {"tsv_content": minimal_tsv, "session_zid": trash_zid},
        )
        assert st_col == 409 and pay_col.get("error_code") == "ROW_STALE"
        assert trash_zid in {s["zid"] for s in db.get_deleted_sessions()}

    # 7. Restore & CLI controls for Unicode separators, padded foreign owner, and oversized ints
    mig_env = _make_project_env(tmp_path / "f5_cli", mapping_text=real_mapping_text)
    res_dir: Path = mig_env["results_dir"]
    cli_cfg = tmp_path / "f5_cli" / "config.ini"
    cli_cfg.write_text(
        "[storage]\nbackend = sqlite\n"
        f"sqlite_db_path = {mig_env['resolved_paths']['sqlite_db_path']}\n"
        "[settings]\ndefault_language = de\ndefault_target_language = ru\n"
        f"anki_mapping_file = {mig_env['resolved_paths']['anki_mapping_file']}\n"
        "[project_structure]\n"
        f"generated_results_dir = {res_dir}\n"
        "[environment]\n"
        f"kardenwort_workspace = {tmp_path / 'f5_cli'}\n",
        encoding="utf-8",
    )

    z_uni_cli = "20261220420601"
    (res_dir / f"{z_uni_cli}-uni.de.tsv").write_bytes(uni_tsv.encode("utf-8"))
    z_owner_cli = "20261220420602"
    (res_dir / f"{z_owner_cli}-badowner.de.tsv").write_bytes(
        b" SessionZid \tTokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
        b"20261220999999\t0\t1\tSatz.\tHaus\n"
    )
    z_big_cli = "20261220420603"
    (res_dir / f"{z_big_cli}-big.de.tsv").write_bytes(
        b"TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
        + (b"9" * 5000)
        + b"\t1\tSatz.\tHaus\n"
    )

    tsv_adapter = TsvStorageAdapter(config=mig_env["config"], resolved_paths=mig_env["resolved_paths"])
    restored_uni = tsv_adapter.restore_session(z_uni_cli, results_dir=res_dir)
    assert len(restored_uni["data_rows"]) == 2
    assert restored_uni["data_rows"][0][restored_uni["headers"].index("SentenceSource")] == src_uni
    for bad_restore_zid in (z_owner_cli, z_big_cli):
        with pytest.raises(StructuredError) as r_err:
            tsv_adapter.restore_session(bad_restore_zid, results_dir=res_dir)
        assert r_err.value.error_code == ErrorCode.INVALID_STATE

    desk_script = str(Path(desk.__file__).resolve())
    proc = subprocess.run(
        [sys.executable, "-B", desk_script, "--config", str(cli_cfg), "migrate-tsvs-to-db", "--json"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 1, (proc.returncode, proc.stdout, proc.stderr)
    mig_out = json.loads(proc.stdout)
    assert mig_out["ok"] is False
    assert mig_out["migrated_sessions"] == 1
    assert mig_out["failed_files"] == 2
    cli_ro = KardenwortDB(db_path=mig_env["resolved_paths"]["sqlite_db_path"], read_only=True)
    uni_b = cli_ro.get_session_bundle(z_uni_cli)
    assert uni_b is not None and uni_b["sentences"][0]["sentence_source"] == src_uni
    assert cli_ro.get_session_bundle(z_owner_cli) is None
    assert cli_ro.get_session_bundle(z_big_cli) is None

    # 8. Malformed mapping (duplicate column in [fields], ambiguous [desk_columns]) fails fast
    bad_dup_map = tmp_path / "dup-map.ini"
    bad_dup_map.write_text("[fields]\nWordSource\nwordsource\n", encoding="utf-8")
    with pytest.raises(StructuredError) as dm_err:
        desk.parse_tsv_to_bundle(
            minimal_tsv,
            session_zid="20261220420701",
            resolved_paths={"anki_mapping_file": bad_dup_map},
            allow_path=False,
        )
    assert dm_err.value.error_code == ErrorCode.INVALID_STATE

    bad_ambig_map = tmp_path / "ambig-map.ini"
    bad_ambig_map.write_text(
        "[fields]\nColA\nColB\n[desk_columns]\nColA=lemma\nColB=lemma\n",
        encoding="utf-8",
    )
    with pytest.raises(StructuredError) as am_err:
        desk.parse_tsv_to_bundle(
            "ColA\tColB\tSentenceSource\na\tb\tSatz.\n",
            session_zid="20261220420702",
            resolved_paths={"anki_mapping_file": bad_ambig_map},
            allow_path=False,
        )
    assert am_err.value.error_code == ErrorCode.INVALID_STATE


def test_phase4_mixed_directory_migration_companion_precedence_collisions_and_repeatability(tmp_path: Path):
    """Step 7.15 Task 4.6: Mixed migration with legacy, versioned, companion precedence, damage & rerun."""
    import subprocess
    import sys

    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8-sig")

    # Export two versioned Desk downloads from a source controller instance
    z_ver_nocomp = "20261220460101"
    z_ver_comp = "20261220460102"
    raw_nocomp_text = "  Erster Satz im Park.  \n\n123!"
    with _AdminControllerFixture(tmp_path / "src_ctrl", token="p4-mig-tok", mapping_text=real_mapping_text) as fx:
        src_db: KardenwortDB = fx.env["db"]
        src_db.save_session_bundle(
            session={
                "zid": z_ver_nocomp,
                "slug": "ver-nocomp",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "multi",
                "source_raw_text": raw_nocomp_text,
            },
            sentences=[
                {
                    "session_zid": z_ver_nocomp,
                    "sentence_index": 1,
                    "sentence_source": "  Erster Satz im Park.  ",
                    "sentence_destination": "Main 1",
                    "sentence_destination2": "Pad 1",
                    "text_provenance": "live:google",
                },
                {
                    "session_zid": z_ver_nocomp,
                    "sentence_index": 2,
                    "sentence_source": "123!",
                    "sentence_destination": "123-m",
                    "sentence_destination2": "123-p",
                    "text_provenance": "live:google",
                },
            ],
            words=[
                {
                    "session_zid": z_ver_nocomp,
                    "sentence_index": 1,
                    "token_order": 3,
                    "quotation": "im",
                    "lemma": "in",
                    "word_destination": "\u0432",
                    "selected": 1,
                    "extra_fields": {"Note": "mig-note-in", "WordSource2": "in2"},
                },
                {
                    "session_zid": z_ver_nocomp,
                    "sentence_index": 1,
                    "token_order": 3,
                    "quotation": "im",
                    "lemma": "dem",
                    "word_destination": "\u0430\u0440\u0442",
                    "selected": 0,
                    "extra_fields": {"TextSourceURL": "https://mig.test", "WordSourceInflectedForm2": ""},
                },
            ],
        )
        src_db.save_session_bundle(
            session={
                "zid": z_ver_comp,
                "slug": "ver-comp",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "Default meta text.",
            },
            sentences=[
                {
                    "session_zid": z_ver_comp,
                    "sentence_index": 1,
                    "sentence_source": "Default meta text.",
                    "sentence_destination": "Dest.",
                }
            ],
            words=[
                {
                    "session_zid": z_ver_comp,
                    "sentence_index": 1,
                    "token_order": 5,
                    "quotation": "Default",
                    "lemma": "default",
                }
            ],
        )
        st1, dl_nocomp = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_ver_nocomp}/tsv")
        st2, dl_comp = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_ver_comp}/tsv")
        assert st1 == 200 and st2 == 200

    # Prepare mixed migration directory
    mig_root = tmp_path / "mixed_p4"
    mig_env = _make_project_env(mig_root, mapping_text=real_mapping_text)
    mig_db: KardenwortDB = mig_env["db"]
    res_dir: Path = mig_env["results_dir"]
    db_file: Path = mig_env["resolved_paths"]["sqlite_db_path"]

    z_active = "20261220460201"
    z_trashed = "20261220460202"
    _seed_admin_session(mig_db, z_active, slug="keep-active", language="de", raw_text="Keep active.")
    _seed_admin_session(mig_db, z_trashed, slug="keep-trashed", language="de", raw_text="Keep trashed.")
    assert mig_db.soft_delete_session(z_trashed) is True
    snap_active = _snapshot_session_tables(db_file, z_active)
    snap_trashed = _snapshot_session_tables(db_file, z_trashed)

    # 1) Legacy coordinate-free file
    z_legacy = "20261220460103"
    (res_dir / f"{z_legacy}-legacy.de.tsv").write_text(
        "Quotation\tWordSource\tWordDestination\tSentenceSource\tSentenceDestination\n"
        "Haus\tHaus\t\u0434\u043e\u043c\tDas Haus.\t\u0414\u043e\u043c.\n",
        encoding="utf-8",
    )
    # 2) Live v3 versioned download with NO companion
    (res_dir / f"{z_ver_nocomp}-ver-nocomp.de.tsv").write_bytes(dl_nocomp)
    # 3) Frozen historical v2 download WITH both exact and lower-ranked unsuffixed companion
    #    (Step 7.19 Task 4.3: v3 ignores companion discovery; historical v2 retains companion_exact precedence)
    comp_lines = dl_comp.decode("utf-8").split("\n", 1)
    comp_meta = json.loads(comp_lines[0][len("# kardenwort-desk-tsv-meta:"):].strip())
    assert comp_meta["version"] == 3
    for v3_key in ("header_bindings", "word_facts", "facts_sha256"):
        comp_meta.pop(v3_key, None)
    comp_meta["version"] = 2
    dl_comp_v2 = (
        f"# kardenwort-desk-tsv-meta: {json.dumps(comp_meta, ensure_ascii=True, separators=(',', ':'))}\n"
        + comp_lines[1]
    ).encode("utf-8")
    (res_dir / f"{z_ver_comp}-ver-comp.de.tsv").write_bytes(dl_comp_v2)
    (res_dir / f"{z_ver_comp}-ver-comp.txt").write_text("Lower unsuffixed companion.", encoding="utf-8")
    (res_dir / f"{z_ver_comp}-ver-comp.de.txt").write_text("Exact stem companion wins.", encoding="utf-8")
    # 4) Damaged files: tampered metadata + mixed blank/explicit TokenOrder
    z_dmg_meta = "20261220460104"
    dmg_meta_path = res_dir / f"{z_dmg_meta}-tampered.de.tsv"
    dmg_meta_path.write_bytes(dl_nocomp.replace(b"mig-note-in", b"tampered-note", 1))
    z_dmg_mix = "20261220460105"
    dmg_mix_path = res_dir / f"{z_dmg_mix}-mixed.de.tsv"
    dmg_mix_path.write_text(
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n"
        "0\t1\tSatz.\tHaus\n"
        "\t1\tSatz.\tBaum\n",
        encoding="utf-8",
    )
    # 5) Colliding existing active and trashed files
    (res_dir / f"{z_active}-active.de.tsv").write_text(
        "WordSource\tSentenceSource\nX\tOverwrite.\n", encoding="utf-8"
    )
    (res_dir / f"{z_trashed}-trashed.de.tsv").write_text(
        "WordSource\tSentenceSource\nY\tRevive.\n", encoding="utf-8"
    )

    cfg_ini = mig_root / "config.ini"
    cfg_ini.write_text(
        "[storage]\nbackend = sqlite\n"
        f"sqlite_db_path = {db_file}\n"
        "[settings]\ndefault_language = de\ndefault_target_language = ru\n"
        f"anki_mapping_file = {mig_env['resolved_paths']['anki_mapping_file']}\n"
        "[project_structure]\n"
        f"generated_results_dir = {res_dir}\n"
        "[environment]\n"
        f"kardenwort_workspace = {mig_root}\n",
        encoding="utf-8",
    )

    desk_script = str(Path(desk.__file__).resolve())
    proc1 = subprocess.run(
        [sys.executable, "-B", desk_script, "--config", str(cfg_ini), "migrate-tsvs-to-db", "--json"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc1.returncode == 1, (proc1.returncode, proc1.stdout, proc1.stderr)
    out1 = json.loads(proc1.stdout)
    assert out1["ok"] is False
    assert out1["migrated_sessions"] == 3
    assert out1["legacy_inferred_sessions"] == 1
    assert out1["skipped_sessions"] == 2
    assert out1["failed_files"] == 2

    by_zid = {d["zid"]: d for d in out1["migrated_details"]}
    assert by_zid[z_legacy]["identity_mode"] == "legacy_inferred"
    assert by_zid[z_legacy]["identity_inferred"] is True
    assert by_zid[z_legacy]["warnings"]
    assert by_zid[z_ver_nocomp]["identity_mode"] == "exact_metadata"
    assert by_zid[z_ver_nocomp]["source_origin"] == "desk_metadata"
    assert by_zid[z_ver_comp]["identity_mode"] == "exact_metadata"
    assert by_zid[z_ver_comp]["source_origin"] == "companion_exact"

    ro = KardenwortDB(db_path=db_file, read_only=True)
    assert ro.get_session_bundle(z_dmg_meta) is None
    assert ro.get_session_bundle(z_dmg_mix) is None
    assert _snapshot_session_tables(db_file, z_active) == snap_active
    assert _snapshot_session_tables(db_file, z_trashed) == snap_trashed

    nc_b = ro.get_session_bundle(z_ver_nocomp)
    assert nc_b is not None
    assert nc_b["session"]["source_raw_text"] == raw_nocomp_text
    assert [s["sentence_index"] for s in nc_b["sentences"]] == [1, 2]
    assert [(w["sentence_index"], w["token_order"], w["lemma"]) for w in nc_b["words"]] == [
        (1, 3, "in"),
        (1, 3, "dem"),
    ]
    comp_b = ro.get_session_bundle(z_ver_comp)
    assert comp_b is not None and comp_b["session"]["source_raw_text"] == "Exact stem companion wins."
    assert comp_b["words"][0]["token_order"] == 5

    # Remove damaged files and verify clean exit 0 + idempotent rerun
    dmg_meta_path.unlink()
    dmg_mix_path.unlink()
    proc2 = subprocess.run(
        [sys.executable, "-B", desk_script, "--config", str(cfg_ini), "migrate-tsvs-to-db", "--json"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc2.returncode == 0, (proc2.returncode, proc2.stdout, proc2.stderr)
    out2 = json.loads(proc2.stdout)
    assert out2["ok"] is True
    assert out2["migrated_sessions"] == 0
    assert out2["skipped_sessions"] == 5
    assert out2["failed_files"] == 0


def test_phase4_external_study_export_unchanged_and_bounded_large_file_behavior(tmp_path: Path):
    """Step 7.15 Task 4.6: External exports omit transport metadata; large round-trip & oversize limits hold."""
    import time
    import kardenwort_tsv_contracts as tc
    from kardenwort_controller import MAX_IMPORT_TSV_BYTES

    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8-sig")
    env = _make_project_env(tmp_path / "exp", mapping_text=real_mapping_text)
    db: KardenwortDB = env["db"]
    adapter: SqliteStorageAdapter = env["adapter"]
    fav_dir: Path = env["favorites_dir"]

    proj_id = db.create_project(title="ExportCheck")
    zid_exp = "20261220460301"
    db.save_session_bundle(
        session={
            "zid": zid_exp,
            "slug": "ext-export",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": "Das Haus.",
        },
        sentences=[
            {
                "session_zid": zid_exp,
                "sentence_index": 1,
                "sentence_source": "Das Haus.",
                "sentence_destination": "Dom.",
                "sentence_destination2": "Dom2.",
            }
        ],
        words=[
            {
                "session_zid": zid_exp,
                "sentence_index": 1,
                "token_order": 3,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "\u0434\u043e\u043c",
                "selected": 1,
                "extra_fields": {
                    "Note": "export-note",
                    "TextSourceURL": "https://exp.test",
                    "WordSource2": "HausAlt",
                    "WordSourceInflectedForm2": "HausInfAlt",
                },
            }
        ],
    )
    assert db.link_session_to_project(proj_id, zid_exp) is True

    # Favorites export keeps Line-1 92-column header and NO transport metadata comment
    exp_res = adapter.export_favorites(zid_exp, language="German")
    assert exp_res["delivery_state"] == "favorites_saved"
    fav_files = list(fav_dir.glob("*.tsv"))
    assert len(fav_files) == 1
    fav_text = fav_files[0].read_text(encoding="utf-8")
    assert tc.DESK_TSV_META_PREFIX not in fav_text
    fav_lines = fav_text.splitlines()
    assert not fav_lines[0].startswith("#")
    fav_headers = fav_lines[0].split("\t")
    assert len(fav_headers) == 92
    fav_cells = fav_lines[1].split("\t")
    assert fav_cells[fav_headers.index("Note")] == "export-note"
    assert fav_cells[fav_headers.index("TextSourceURL")] == "https://exp.test"
    assert fav_cells[fav_headers.index("WordSource2")] == "HausAlt"
    assert fav_cells[fav_headers.index("WordSourceInflectedForm2")] == "HausInfAlt"

    # Project deck aggregation omits transport metadata too
    agg = aggregate_project_materials(
        project_id=proj_id,
        config=env["config"],
        resolved_paths=env["resolved_paths"],
        language="German",
    )
    assert agg["ok"] is True
    agg_text = Path(agg["tsv_path"]).read_text(encoding="utf-8")
    assert tc.DESK_TSV_META_PREFIX not in agg_text

    # Bounded large-file round-trip (500 rows, 92 cols, sparse coords + zero-word sentence) & oversize rejection
    with _AdminControllerFixture(tmp_path / "large", token="p4-large-tok", mapping_text=real_mapping_text) as fx:
        ldb: KardenwortDB = fx.env["db"]
        ldb_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        zid_large = "20261220460401"
        sents_l = [
            {
                "session_zid": zid_large,
                "sentence_index": i,
                "sentence_source": f"Satz Nummer {i}.",
                "sentence_destination": f"Main {i}.",
                "sentence_destination2": f"Pad {i}.",
            }
            for i in range(1, 27)
        ]
        words_l = [
            {
                "session_zid": zid_large,
                "sentence_index": (i // 20) + 1,
                "token_order": (i % 20) * 2 + 1,
                "quotation": f"Wort{i}",
                "lemma": f"wort{i}",
                "word_destination": f"tr{i}",
                "selected": 1 if i % 5 == 0 else 0,
            }
            for i in range(500)
        ]
        ldb.save_session_bundle(
            session={
                "zid": zid_large,
                "slug": "large-500",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "multi",
                "source_raw_text": "\n".join(s["sentence_source"] for s in sents_l),
            },
            sentences=sents_l,
            words=words_l,
        )

        t0 = time.perf_counter()
        st_dl, dl_bytes = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{zid_large}/tsv")
        assert st_dl == 200 and len(dl_bytes) < MAX_IMPORT_TSV_BYTES
        zid_re = "20261220460402"
        st_re, re_body = _admin_raw_request(
            fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={zid_re}", dl_bytes
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert st_re == 200, (st_re, re_body.decode("utf-8"))
        assert elapsed_ms < 15000.0, f"500-row round-trip took {elapsed_ms:.1f}ms"
        ro = KardenwortDB(db_path=ldb_file, read_only=True)
        re_b = ro.get_session_bundle(zid_re)
        assert re_b is not None
        assert len(re_b["sentences"]) == 26
        assert len(re_b["words"]) == 500
        assert re_b["words"][-1]["token_order"] == (499 % 20) * 2 + 1

        # Oversize JSON and raw metadata envelopes fail cleanly with HTTP 400
        oversize_meta = (
            f"{tc.DESK_TSV_META_PREFIX} " + ("a" * (tc.MAX_DESK_TSV_META_BYTES + 16))
            + "\nTokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\n0\t1\tS.\tW\n"
        )
        st_ov, pay_ov = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/sessions/import-tsv",
            {"tsv_content": oversize_meta, "session_zid": "20261220460499"},
        )
        assert st_ov == 400 and pay_ov.get("error_code") == "INVALID_PAYLOAD"
        assert ro.get_session_bundle("20261220460499") is None


# =============================================================================
# 7. Step 7.16 Phase 3: Project Materialization Collisions, Admission & Races (F1)
# =============================================================================


def _seed_original_session(db: KardenwortDB, zid: str, *, text: str = "Original.") -> None:
    db.save_session_bundle(
        session={
            "zid": zid,
            "slug": "orig",
            "source_language": "de",
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": text,
        },
        sentences=[{"session_zid": zid, "sentence_index": 1, "sentence_source": text}],
        words=[
            {
                "session_zid": zid,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": text.rstrip("."),
                "lemma": text.rstrip("."),
                "selected": 1,
            }
        ],
    )


def _post_synth_with_token(
    base_url: str,
    token: str | None,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    import urllib.error
    import urllib.request

    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["X-API-Token"] = token
    req = urllib.request.Request(
        f"{base_url}/api/v1/admin/projects/synthesize",
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def test_step716_phase3_f1_project_materialization_collisions_admission_and_races(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Step 7.16 Task 3.1/3.2/3.3: Create-only project materialization, strict admission, replay, races."""
    import threading
    import kardenwort_controller as controller

    with _AdminControllerFixture(tmp_path / "f1", token="p3-f1-tok") as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        ro_db = KardenwortDB(db_path=db_file, read_only=True)
        proj_id = db.create_project(title="P3 Book", slug="p3-book")
        proj_other = db.create_project(title="P3 Other", slug="p3-other")
        src_zid = "20261221190001"
        _seed_original_session(db, src_zid, text="Haus.")
        assert db.link_session_to_project(proj_id, src_zid) is True

        # 1. Unauthorized requests (missing token, wrong token, blank key) reject before effects
        z_unauth = "20261221190010"
        st_m, pay_m = _post_synth_with_token(
            fx.base_url, None, {"project_id": proj_id, "materialize": True, "session_zid": z_unauth}
        )
        assert st_m == 403 and pay_m.get("error_code") == "UNAUTHORIZED"
        st_w, pay_w = _post_synth_with_token(
            fx.base_url, "wrong", {"project_id": proj_id, "materialize": True, "session_zid": z_unauth}
        )
        assert st_w == 403 and pay_w.get("error_code") == "UNAUTHORIZED"
        assert ro_db.get_session(z_unauth) is None

        # 2. Malformed flags, aliases, ZIDs, and languages return 400 INVALID_PAYLOAD before effects
        bad_bodies: list[dict[str, Any]] = [
            {"project_id": proj_id, "materialize": "false", "session_zid": "20261221190011"},
            {"project_id": proj_id, "materialize": "true", "session_zid": "20261221190012"},
            {"project_id": proj_id, "materialize": None, "session_zid": "20261221190013"},
            {"project_id": proj_id, "materialize": 1, "session_zid": "20261221190014"},
            {"project_id": proj_id, "materialize": 0, "session_zid": "20261221190015"},
            {"project_id": proj_id, "materialize": [], "session_zid": "20261221190016"},
            {"project_id": proj_id, "materialize": {}, "session_zid": "20261221190017"},
            {"project_id": proj_id, "materialize": True, "enrich_headings": "false", "session_zid": "20261221190018"},
            {"project_id": proj_id, "materialize": True, "enrich_headings": 1, "session_zid": "20261221190019"},
            {
                "project_id": proj_id,
                "materialize": True,
                "session_zid": "20261221190020",
                "zid": "20261221190021",
            },
            {"project_id": proj_id, "project": proj_other, "materialize": False},
            {"project_id": proj_id, "materialize": True, "session_zid": "00000000000000"},
            {"project_id": proj_id, "materialize": True, "session_zid": "123"},
            {"project_id": proj_id, "materialize": True, "session_zid": 20261221190022},
            {"project_id": proj_id, "materialize": True, "language": "", "session_zid": "20261221190023"},
            {"project_id": proj_id, "materialize": True, "language": 123, "session_zid": "20261221190024"},
            {"project_id": proj_id, "materialize": True, "language": ["de"], "session_zid": "20261221190025"},
        ]
        for bad in bad_bodies:
            st_b, pay_b = _admin_json_request(
                fx.base_url, fx.token, "POST", "/api/v1/admin/projects/synthesize", bad
            )
            assert st_b == 400 and pay_b.get("error_code") == "INVALID_PAYLOAD", (bad, st_b, pay_b)
        for z_check in range(20261221190011, 20261221190026):
            assert ro_db.get_session(str(z_check)) is None

        # 3. Active collision -> 409 ROW_STALE (bundle untouched)
        z_active = "20261221190031"
        _seed_original_session(db, z_active, text="Active.")
        active_before = ro_db.get_session_bundle(z_active)
        st_act, pay_act = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/synthesize",
            {"project_id": proj_id, "materialize": True, "session_zid": z_active},
        )
        assert st_act == 409 and pay_act.get("error_code") == "ROW_STALE", (st_act, pay_act)
        assert ro_db.get_session_bundle(z_active) == active_before

        # 4. Trashed collision -> 409 ROW_STALE (deleted_at and children untouched)
        z_trashed = "20261221190032"
        _seed_original_session(db, z_trashed, text="Trashed.")
        assert db.soft_delete_session(z_trashed) is True
        with ro_db.get_connection(read_only=True) as conn:
            trashed_before = dict(conn.execute("SELECT * FROM sessions WHERE zid = ?;", (z_trashed,)).fetchone())
        st_tr, pay_tr = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/synthesize",
            {"project_id": proj_id, "materialize": True, "session_zid": z_trashed},
        )
        assert st_tr == 409 and pay_tr.get("error_code") == "ROW_STALE", (st_tr, pay_tr)
        with ro_db.get_connection(read_only=True) as conn:
            trashed_after = dict(conn.execute("SELECT * FROM sessions WHERE zid = ?;", (z_trashed,)).fetchone())
        assert trashed_after == trashed_before

        # 5. Single dispatcher hook for barrier/race/stale-input/count verification (1 mock total)
        orig_synth = controller.synthesize_project_materials
        hook_state: dict[str, Any] = {"mode": None, "calls": 0, "prep_done": None, "resume": None, "barrier": None}

        def _hooked_synth(*args: Any, **kwargs: Any) -> dict[str, Any]:
            res = orig_synth(*args, **kwargs)
            if not kwargs.get("read_only"):
                hook_state["calls"] += 1
                mode = hook_state["mode"]
                if mode == "pause" and kwargs.get("zid") == hook_state.get("target_zid"):
                    hook_state["prep_done"].set()
                    assert hook_state["resume"].wait(timeout=10), "Barrier timeout"
                elif mode == "barrier" and kwargs.get("zid") == hook_state.get("target_zid"):
                    hook_state["barrier"].wait()
            return res

        monkeypatch.setattr(controller, "synthesize_project_materials", _hooked_synth)

        # 5a. Passive GET and POST materialize=false perform zero writes & zero enrichment
        st_gp, _ = _admin_json_request(
            fx.base_url, fx.token, "GET", f"/api/v1/admin/projects/synthesize?project_id={proj_id}"
        )
        st_pp, _ = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/synthesize",
            {"project_id": proj_id, "materialize": False, "enrich_headings": True},
        )
        assert st_gp == 200 and st_pp == 200 and hook_state["calls"] == 0

        # 5b. Barrier pause after preparation -> independent writer commits Original. -> 409
        z_race = "20261221190033"
        prep_done = threading.Event()
        resume_prep = threading.Event()
        hook_state.update(mode="pause", target_zid=z_race, prep_done=prep_done, resume=resume_prep)
        race_out: list[tuple[int, dict[str, Any]]] = []
        t_race = threading.Thread(
            target=lambda: race_out.append(
                _admin_json_request(
                    fx.base_url,
                    fx.token,
                    "POST",
                    "/api/v1/admin/projects/synthesize",
                    {"project_id": proj_id, "materialize": True, "session_zid": z_race},
                )
            )
        )
        t_race.start()
        assert prep_done.wait(timeout=10), "Preparation never reached barrier"
        _seed_original_session(db, z_race, text="Original.")
        resume_prep.set()
        t_race.join(timeout=10)
        assert len(race_out) == 1
        assert race_out[0][0] == 409 and race_out[0][1].get("error_code") == "ROW_STALE", race_out[0]
        winner_bundle = ro_db.get_session_bundle(z_race)
        assert winner_bundle is not None and winner_bundle["session"]["source_raw_text"] == "Original."

        # 6. Simultaneous identical commands -> both 200, one created and one reused
        z_ident = "20261221190034"
        hook_state.update(mode="barrier", target_zid=z_ident, barrier=threading.Barrier(2, timeout=10))
        ident_out: list[tuple[int, dict[str, Any]]] = []
        ident_lock = threading.Lock()

        def _run_ident() -> None:
            r = _admin_json_request(
                fx.base_url,
                fx.token,
                "POST",
                "/api/v1/admin/projects/synthesize",
                {"project_id": proj_id, "materialize": True, "session_zid": z_ident},
            )
            with ident_lock:
                ident_out.append(r)

        t1 = threading.Thread(target=_run_ident)
        t2 = threading.Thread(target=_run_ident)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert len(ident_out) == 2
        assert sorted(r[0] for r in ident_out) == [200, 200], ident_out
        assert sorted(bool(r[1]["data"].get("reused")) for r in ident_out) == [False, True], ident_out
        assert ro_db.get_project_materialization_receipt(z_ident) is not None

        # 7. Simultaneous conflicting commands -> winner 200, loser 409 ROW_STALE
        z_conf = "20261221190035"
        hook_state.update(mode="barrier", target_zid=z_conf, barrier=threading.Barrier(2, timeout=10))
        conf_out: list[tuple[str, int, dict[str, Any]]] = []
        conf_lock = threading.Lock()

        def _run_conf(label: str, body: dict[str, Any]) -> None:
            st, pay = _admin_json_request(
                fx.base_url, fx.token, "POST", "/api/v1/admin/projects/synthesize", body
            )
            with conf_lock:
                conf_out.append((label, st, pay))

        tc1 = threading.Thread(
            target=_run_conf,
            args=("de", {"project_id": proj_id, "materialize": True, "language": "de", "session_zid": z_conf}),
        )
        tc2 = threading.Thread(
            target=_run_conf,
            args=("en", {"project_id": proj_id, "materialize": True, "language": "en", "session_zid": z_conf}),
        )
        tc1.start()
        tc2.start()
        tc1.join(timeout=10)
        tc2.join(timeout=10)
        assert sorted(r[1] for r in conf_out) == [200, 409], conf_out
        loser = next(r for r in conf_out if r[1] == 409)
        assert loser[2].get("error_code") == "ROW_STALE", loser
        winner = next(r for r in conf_out if r[1] == 200)
        conf_bundle = ro_db.get_session_bundle(z_conf)
        assert conf_bundle is not None and conf_bundle["session"]["source_language"] == winner[0]

        # 8. Stale preparation rejection: member changes during prep & project deleted during prep
        adapter: SqliteStorageAdapter = fx.env["adapter"]
        z_stale_mem = "20261221190036"
        pd_mem, rs_mem = threading.Event(), threading.Event()
        hook_state.update(mode="pause", target_zid=z_stale_mem, prep_done=pd_mem, resume=rs_mem)
        stale_mem_out: list[tuple[int, dict[str, Any]]] = []
        t_sm = threading.Thread(
            target=lambda: stale_mem_out.append(
                _admin_json_request(
                    fx.base_url,
                    fx.token,
                    "POST",
                    "/api/v1/admin/projects/synthesize",
                    {"project_id": proj_id, "materialize": True, "session_zid": z_stale_mem},
                )
            )
        )
        t_sm.start()
        try:
            assert pd_mem.wait(timeout=10)
            assert adapter.update_sentence_translation(src_zid, 1, "Changed during prep.") is True
        finally:
            rs_mem.set()
            t_sm.join(timeout=10)
        assert stale_mem_out[0][0] == 409 and stale_mem_out[0][1].get("error_code") == "ROW_STALE"
        assert ro_db.get_session(z_stale_mem) is None
        assert ro_db.get_project_materialization_receipt(z_stale_mem) is None

        z_stale_del = "20261221190037"
        proj_del = db.create_project(title="Del During Prep", slug="del-prep")
        assert db.link_session_to_project(proj_del, src_zid) is True
        pd_del, rs_del = threading.Event(), threading.Event()
        hook_state.update(mode="pause", target_zid=z_stale_del, prep_done=pd_del, resume=rs_del)
        stale_del_out: list[tuple[int, dict[str, Any]]] = []
        t_sd = threading.Thread(
            target=lambda: stale_del_out.append(
                _admin_json_request(
                    fx.base_url,
                    fx.token,
                    "POST",
                    "/api/v1/admin/projects/synthesize",
                    {"project_id": proj_del, "materialize": True, "session_zid": z_stale_del},
                )
            )
        )
        t_sd.start()
        try:
            assert pd_del.wait(timeout=10)
            assert db.soft_delete_project(proj_del) is True
        finally:
            rs_del.set()
            t_sd.join(timeout=10)
        assert stale_del_out[0][0] == 409 and stale_del_out[0][1].get("error_code") == "ROW_STALE"
        assert ro_db.get_session(z_stale_del) is None

        # 9. Final-child SQL failure rolls back session, sentences, words, overview, receipt, and arbiter cache
        z_fail = "20261221190038"
        hook_state.update(mode=None)
        with db.get_connection() as conn:
            conn.execute(
                "CREATE TRIGGER trg_abort_final_word BEFORE INSERT ON words "
                "WHEN NEW.session_zid = '20261221190038' AND NEW.lemma = 'Haus' "
                "BEGIN SELECT RAISE(ABORT, 'injected final child failure'); END;"
            )
        try:
            st_fl, _ = _admin_json_request(
                fx.base_url,
                fx.token,
                "POST",
                "/api/v1/admin/projects/synthesize",
                {"project_id": proj_id, "materialize": True, "session_zid": z_fail},
            )
            assert st_fl >= 500
        finally:
            with db.get_connection() as conn:
                conn.execute("DROP TRIGGER IF EXISTS trg_abort_final_word;")
        assert ro_db.get_session(z_fail) is None
        with ro_db.get_connection(read_only=True) as conn:
            assert conn.execute("SELECT COUNT(*) FROM sentences WHERE session_zid = ?;", (z_fail,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM words WHERE session_zid = ?;", (z_fail,)).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM overview_selections WHERE session_zid = ?;", (z_fail,)
            ).fetchone()[0] == 0
        assert ro_db.get_project_materialization_receipt(z_fail) is None
        assert z_fail not in fx.server.arbiter.sessions

        # 10. Server-generated ZID allocation & missing-proof synthesized target rejected
        st_auto, pay_auto = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/synthesize",
            {"project_id": proj_id, "materialize": True},
        )
        assert st_auto == 200 and pay_auto["data"]["reused"] is False
        auto_zid = pay_auto["data"]["session_zid"]
        assert len(auto_zid) == 14 and auto_zid.isdigit() and ro_db.get_session(auto_zid) is not None

        z_noproof = "20261221190039"
        _seed_admin_session(db, z_noproof, slug="no-proof", synthesized_project_id=proj_id)
        st_np, pay_np = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/synthesize",
            {"project_id": proj_id, "materialize": True, "session_zid": z_noproof},
        )
        assert st_np == 409 and pay_np.get("error_code") == "ROW_STALE"

        # 11. Cold replay across server restart & differing intent rejection
        pre_restart_calls = hook_state["calls"]
        with _AdminControllerFixture(tmp_path / "f1", token="p3-f1-tok") as fx2:
            st_rep, pay_rep = _admin_json_request(
                fx2.base_url, fx2.token, "POST", "/api/v1/admin/projects/synthesize",
                {"project_id": proj_id, "materialize": True, "session_zid": z_ident},
            )
            assert st_rep == 200 and pay_rep["data"]["reused"] is True
            assert hook_state["calls"] == pre_restart_calls
            for conflict_body in (
                {"project_id": proj_other, "materialize": True, "session_zid": z_ident},
                {"project_id": proj_id, "materialize": True, "language": "de", "session_zid": z_ident},
                {"project_id": proj_id, "materialize": True, "enrich_headings": True, "session_zid": z_ident},
            ):
                st_cf, pay_cf = _admin_json_request(
                    fx2.base_url, fx2.token, "POST", "/api/v1/admin/projects/synthesize", conflict_body
                )
                assert st_cf == 409 and pay_cf.get("error_code") == "ROW_STALE", (conflict_body, st_cf, pay_cf)

        # 12. Durable receipt cleanup lifecycle across soft-delete, restore, and purge
        assert db.soft_delete_session(auto_zid) is True
        assert ro_db.get_project_materialization_receipt(auto_zid) is None
        assert db.soft_delete_project(proj_id) is True
        assert ro_db.get_project_materialization_receipt(z_ident) is None
        assert ro_db.get_project_materialization_receipt(z_conf) is None
        assert db.restore_project(proj_id) is True
        assert db.purge_deleted_projects(older_than_days=0) >= 1
        assert ro_db.get_project_materialization_receipt(z_ident) is None

    # Blank configured API key must fail closed with 403 TOKEN_NOT_CONFIGURED
    with _AdminControllerFixture(tmp_path / "f1_blank", token="") as fx_blank:
        b_pid = fx_blank.env["db"].create_project(title="Blank Key Proj", slug="blank-key")
        st_bk, pay_bk = _post_synth_with_token(
            fx_blank.base_url, "", {"project_id": b_pid, "materialize": True, "session_zid": "20261221190099"}
        )
        assert st_bk == 403 and pay_bk.get("error_code") == "TOKEN_NOT_CONFIGURED", (st_bk, pay_bk)


def test_step716_phase3_f4_project_synthesis_occurrence_identity_and_selection_parity(tmp_path: Path):
    """Step 7.16 Task 3.4/3.5: Structured occurrence identity, dual destinations, and separate selections."""
    import urllib.request

    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8")
    with _AdminControllerFixture(tmp_path / "f4", token="p3-f4-tok", mapping_text=real_mapping_text) as fx:
        db: KardenwortDB = fx.env["db"]
        adapter: SqliteStorageAdapter = fx.env["adapter"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        ro_db = KardenwortDB(db_path=db_file, read_only=True)
        ro_adapter = SqliteStorageAdapter(
            config=fx.env["config"],
            resolved_paths=fx.env["resolved_paths"],
            db_path=db_file,
            read_only=True,
        )

        root_id = db.create_project(title="Kapitel Eins", slug="kapitel-eins")

        # Member 1: Im Haus. with contraction (1,3) in/dem (Overview-only) and sparse (1,8) Haus (child-only)
        m1 = "20261221191001"
        db.save_session_bundle(
            session={
                "zid": m1,
                "slug": "im-haus",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "Im Haus.",
            },
            sentences=[
                {
                    "session_zid": m1,
                    "sentence_index": 1,
                    "sentence_source": "Im Haus.",
                    "sentence_destination": "Main trans 1.",
                    "sentence_destination2": "Pad trans 1.",
                    "text_provenance": "live:google",
                }
            ],
            words=[
                {
                    "session_zid": m1,
                    "sentence_index": 1,
                    "token_order": 3,
                    "quotation": "im",
                    "inflected_form": "im",
                    "lemma": "in",
                    "pos": "prep.",
                    "word_destination": "v",
                    "selected": 0,
                    "word_provenance": "live:google",
                    "extra_fields": {"NoteAlpha": "alpha-in"},
                },
                {
                    "session_zid": m1,
                    "sentence_index": 1,
                    "token_order": 3,
                    "quotation": "im",
                    "inflected_form": "im",
                    "lemma": "dem",
                    "pos": "art.",
                    "gender": "n",
                    "word_destination": "artikl",
                    "selected": 0,
                    "word_provenance": "live:deepl",
                    "extra_fields": {"NoteAlpha": "alpha-dem"},
                },
                {
                    "session_zid": m1,
                    "sentence_index": 1,
                    "token_order": 8,
                    "quotation": "Haus",
                    "inflected_form": "Haus",
                    "lemma": "Haus",
                    "pos": "n.",
                    "gender": "n",
                    "word_destination": "dom",
                    "selected": 1,
                    "word_provenance": "corpus:wordfill",
                    "extra_fields": {"NoteAlpha": "alpha-haus"},
                },
            ],
        )
        with db.get_connection() as conn:
            db.insert_overview_selections_in_tx(conn, m1, [(1, 3)])

        # Member 2: legacy sentence_index=0 with repeated lemma Haus and NoteBeta extra column
        m2 = "20261221191002"
        db.save_session_bundle(
            session={
                "zid": m2,
                "slug": "legacy-zero",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "Das Haus.",
            },
            sentences=[
                {
                    "session_zid": m2,
                    "sentence_index": 0,
                    "sentence_source": "Das Haus.",
                    "sentence_destination": "Legacy main.",
                    "sentence_destination2": "Legacy pad.",
                }
            ],
            words=[
                {
                    "session_zid": m2,
                    "sentence_index": 0,
                    "token_order": 5,
                    "quotation": "Haus",
                    "inflected_form": "Haus",
                    "lemma": "Haus",
                    "word_destination": "dom-2",
                    "selected": 1,
                    "extra_fields": {"NoteBeta": "beta-haus"},
                }
            ],
        )

        # Member 3: zero-word sentence
        m3 = "20261221191003"
        db.save_session_bundle(
            session={
                "zid": m3,
                "slug": "zero-word",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "123!",
            },
            sentences=[
                {
                    "session_zid": m3,
                    "sentence_index": 1,
                    "sentence_source": "123!",
                    "sentence_destination": "123-main!",
                    "sentence_destination2": "123-pad!",
                }
            ],
            words=[],
        )

        assert db.link_session_to_project(root_id, m1, order_index=0) is True
        assert db.link_session_to_project(root_id, m2, order_index=1) is True
        assert db.link_session_to_project(root_id, m3, order_index=2) is True

        m1_before = ro_db.get_session_bundle(m1)
        m2_before = ro_db.get_session_bundle(m2)
        m3_before = ro_db.get_session_bundle(m3)

        # a) Preview GET
        st_prev, pay_prev = _admin_json_request(
            fx.base_url, fx.token, "GET", f"/api/v1/admin/projects/synthesize?project_id={root_id}"
        )
        assert st_prev == 200
        prev = pay_prev["data"]
        assert "TokenOrder" not in prev["headers"]
        assert "NoteAlpha" in prev["headers"] and "NoteBeta" in prev["headers"]
        assert prev["total_words"] == 3  # in, dem, Haus (repeated Haus counted once)
        prev_coords = [(w["sentence_index"], w["token_order"], w["lemma"]) for w in prev["words"]]
        assert (2, 3, "in") in prev_coords
        assert (2, 3, "dem") in prev_coords
        assert (2, 8, "Haus") in prev_coords
        assert (3, 5, "Haus") in prev_coords
        assert [s["sentence_index"] for s in prev["sentences"]] == [1, 2, 3, 4]
        assert prev["sentences"][1]["sentence_destination"] == "Main trans 1."
        assert prev["sentences"][1]["sentence_destination2"] == "Pad trans 1."
        assert prev["sentences"][3]["sentence_source"] == "123!"

        # b) Materialize POST + retry
        synth_zid = "20261221191099"
        st_mat, pay_mat = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/synthesize",
            {"project_id": root_id, "materialize": True, "session_zid": synth_zid},
        )
        assert st_mat == 200 and pay_mat["data"]["reused"] is False
        st_mat2, pay_mat2 = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/projects/synthesize",
            {"project_id": root_id, "materialize": True, "session_zid": synth_zid},
        )
        assert st_mat2 == 200 and pay_mat2["data"]["reused"] is True

        # c) Cold SQLite readback verifies exact coordinates, provenance, extras, dual dest, separate selections
        bundle = ro_db.get_session_bundle(synth_zid)
        assert bundle is not None
        sents_by_idx = {s["sentence_index"]: s for s in bundle["sentences"]}
        assert sorted(sents_by_idx) == [1, 2, 3, 4]
        assert sents_by_idx[2]["sentence_destination"] == "Main trans 1."
        assert sents_by_idx[2]["sentence_destination2"] == "Pad trans 1."
        assert sents_by_idx[2]["text_provenance"] == "live:google"
        assert sents_by_idx[3]["sentence_destination"] == "Legacy main."
        assert sents_by_idx[3]["sentence_destination2"] == "Legacy pad."
        assert sents_by_idx[4]["sentence_source"] == "123!"

        words_by_key = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in bundle["words"]}
        assert set(words_by_key) == {
            (2, 3, "in"),
            (2, 3, "dem"),
            (2, 8, "Haus"),
            (3, 5, "Haus"),
        }
        assert words_by_key[(2, 3, "in")]["word_provenance"] == "live:google"
        assert words_by_key[(2, 3, "in")]["selected"] == 0
        assert words_by_key[(2, 3, "in")]["extra_fields"]["NoteAlpha"] == "alpha-in"
        assert words_by_key[(2, 3, "dem")]["word_provenance"] == "live:deepl"
        assert words_by_key[(2, 3, "dem")]["selected"] == 0
        assert words_by_key[(2, 3, "dem")]["extra_fields"]["NoteAlpha"] == "alpha-dem"
        assert words_by_key[(2, 8, "Haus")]["word_provenance"] == "corpus:wordfill"
        assert words_by_key[(2, 8, "Haus")]["selected"] == 1
        assert words_by_key[(3, 5, "Haus")]["extra_fields"]["NoteBeta"] == "beta-haus"
        assert ro_adapter.get_overview_selection_coords(synth_zid) == {(2, 3)}

        # Source sessions untouched
        assert ro_db.get_session_bundle(m1) == m1_before
        assert ro_db.get_session_bundle(m2) == m2_before
        assert ro_db.get_session_bundle(m3) == m3_before

        # d) Rendered project Desk HTML keeps union on Overview and independent child flags
        fx.env["resolved_paths"].setdefault("kardenwort_workspace", fx.tmp_path)
        req_proj = urllib.request.Request(
            f"{fx.base_url}/?project_id={root_id}",
            headers={"X-API-Token": fx.token},
        )
        with urllib.request.urlopen(req_proj, timeout=10) as resp:
            proj_html = resp.read().decode("utf-8")
        assert resp.status == 200 and "Im Haus." in proj_html and "123!" in proj_html

        req_sess = urllib.request.Request(
            f"{fx.base_url}/?session_zid={synth_zid}",
            headers={"X-API-Token": fx.token},
        )
        with urllib.request.urlopen(req_sess, timeout=10) as resp:
            sess_html = resp.read().decode("utf-8")
        assert resp.status == 200 and "Im Haus." in sess_html

        # Study export carries zero synthetic TokenOrder column
        agg = aggregate_project_materials(
            project_id=root_id,
            config=fx.env["config"],
            resolved_paths=fx.env["resolved_paths"],
            language="German",
        )
        assert agg["ok"] is True
        agg_lines = [
            ln for ln in Path(agg["tsv_path"]).read_text(encoding="utf-8").splitlines()
            if not ln.startswith("#")
        ]
        assert "TokenOrder" not in agg_lines[0].split("\t")
        exp = adapter.export_favorites(m1, language="German")
        assert exp["delivery_state"] == "favorites_saved"
        fav_files = list(fx.env["favorites_dir"].glob(f"{m1}-*.tsv"))
        assert len(fav_files) == 1
        assert "TokenOrder" not in fav_files[0].read_text(encoding="utf-8").splitlines()[0].split("\t")

        # Purge & restore leave source sessions intact and clean up snapshot + receipt
        assert db.soft_delete_project(root_id) is True
        assert ro_db.get_session(synth_zid) is None
        assert ro_db.get_project_materialization_receipt(synth_zid) is None
        assert db.restore_project(root_id) is True
        assert ro_db.get_session_bundle(m1) == m1_before
        assert ro_db.get_session_bundle(m2) == m2_before
        assert ro_db.get_session_bundle(m3) == m3_before
        assert db.delete_project(root_id) is True
        assert ro_db.get_session(synth_zid) is None
        assert ro_db.get_project_materialization_receipt(synth_zid) is None


def test_phase4_f2_historical_7264e27_stored_aliases_and_conflict_controls(tmp_path: Path):
    """Phase 4 Task 4.5 (F2): 7264e27 stored aliases recover read-only; conflicts and bad inputs stay strict."""
    import json
    import sqlite3

    import kardenwort_tsv_contracts as tc
    from kardenwort_db import KardenwortDB
    from kardenwort_desk import SqliteStorageAdapter

    def _raw_db_digest(db_file: Path) -> str:
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        try:
            dump = {
                tbl: [dict(r) for r in conn.execute(f"SELECT * FROM {tbl} ORDER BY rowid;").fetchall()]
                for tbl in ("sessions", "sentences", "words")
            }
            return json.dumps(dump, sort_keys=True, ensure_ascii=False)
        finally:
            conn.close()

    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8-sig")
    with _AdminControllerFixture(tmp_path, token="p4-f2-tok", mapping_text=real_mapping_text) as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        adapter = SqliteStorageAdapter(
            config=fx.env["config"], resolved_paths=fx.env["resolved_paths"], read_only=True
        )

        # Seed all 5 exact 7264e27 stored layouts plus equal, conflict, unrepresentable, and bad-JSON cases
        def _seed_word_raw(
            zid: str,
            *,
            selected: int = 0,
            word_destination: str | None = "dom",
            extra_raw: str | None = None,
            lemma: str = "Haus",
        ) -> None:
            with db.get_connection() as conn:
                conn.execute(
                    "INSERT INTO sessions "
                    "(zid, slug, source_language, target_language, text_mode, source_raw_text, created_at, updated_at)"
                    " VALUES (?, ?, 'de', 'ru', 'single', 'Das Haus.', "
                    "'2026-12-21T00:00:00+00:00', '2026-12-21T00:00:00+00:00');",
                    (zid, f"s-{zid[-2:]}"),
                )
                conn.execute(
                    "INSERT INTO sentences (session_zid, sentence_index, sentence_source) VALUES (?, 1, 'Das Haus.');",
                    (zid,),
                )
                conn.execute(
                    "INSERT INTO words "
                    "(session_zid, sentence_index, token_order, quotation, lemma, word_destination, "
                    "selected, extra_fields) VALUES (?, 1, 0, ?, ?, ?, ?, ?);",
                    (zid, lemma, lemma, word_destination, selected, extra_raw),
                )

        z_sel = "20261221450001"
        z_pad = "20261221450002"
        z_wt = "20261221450003"
        z_ds = "20261221450004"
        z_wd = "20261221450005"
        z_eq = "20261221450006"
        z_conf = "20261221450007"
        z_nested = "20261221450008"
        z_over = "20261221450009"
        z_forb = "20261221450010"
        z_badjson = "20261221450011"

        _seed_word_raw(z_sel, selected=0, extra_raw=json.dumps({"selected": "1"}))
        _seed_word_raw(z_pad, selected=0, extra_raw=json.dumps({" Note ": "legacy-memo"}))
        _seed_word_raw(z_wt, selected=0, word_destination=None, extra_raw=json.dumps({"word_translation": "дом"}))
        _seed_word_raw(z_ds, selected=1, extra_raw=None)
        _seed_word_raw(z_wd, selected=0, word_destination="книга", extra_raw=None, lemma="Buch")
        _seed_word_raw(z_eq, selected=0, extra_raw=json.dumps({"Note": "same", " Note ": "same"}))
        _seed_word_raw(z_conf, selected=0, extra_raw=json.dumps({"Note": "canon", " Note ": "alt"}))
        _seed_word_raw(z_nested, selected=0, extra_raw=json.dumps({" Note ": {"nested": 1}}))
        _seed_word_raw(
            z_over, selected=0, extra_raw=json.dumps({" Note ": "x" * (tc.MAX_LEGACY_EVIDENCE_VALUE_CHARS + 5)})
        )
        _seed_word_raw(z_forb, selected=0, extra_raw=json.dumps({"path": "C:/secret/db"}))
        _seed_word_raw(z_badjson, selected=0, extra_raw="{malformed-json")

        before_dump = _raw_db_digest(db_file)

        # All 5 historical 7264e27 sessions return 200 on both download aliases with zero DB writes
        dl_by_zid: dict[str, bytes] = {}
        for z in (z_sel, z_pad, z_wt, z_ds, z_wd, z_eq, z_conf):
            st1, b1 = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z}/tsv")
            st2, b2 = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/admin/sessions/{z}/tsv")
            assert st1 == 200 and st2 == 200, (z, st1, st2, b1[:200])
            assert b1 == b2
            dl_by_zid[z] = b1

        # Verify padded Note projected cleanly without duplicate header
        _c, pad_h, pad_r = tc.parse_logical_tsv_stream(dl_by_zid[z_pad].decode("utf-8"))
        assert all(h == h.strip() for h in pad_h)
        assert pad_r[0][pad_h.index("Note")] == "legacy-memo"

        # Verify legacy selected=1 beside child bit 0 stays unselected AND survives round-trip into fresh owner
        sel_c, sel_h, sel_r = tc.parse_logical_tsv_stream(dl_by_zid[z_sel].decode("utf-8"))
        assert all(h.lower() != "selected" for h in sel_h)
        assert sel_r[0][sel_h.index("DeskSelected")] == ""
        parsed_sel_meta = tc.parse_and_validate_desk_tsv_metadata(
            sel_c, None, sel_r, raw_headers=sel_h
        )
        assert parsed_sel_meta is not None and parsed_sel_meta["version"] == 3
        assert any(
            ev["key"] == "selected" and ev["value"] == "1" and ev["kind"] == "role_alias"
            for ev in parsed_sel_meta["legacy_evidence"]
        )

        # Equal aliases share value cleanly with zero conflict warning; distinct conflict keeps canon + evidence
        eq_restored = adapter.restore_session(z_eq)
        assert eq_restored["data_rows"][0][eq_restored["headers"].index("Note")] == "same"
        assert eq_restored["legacy_extra_evidence"] == []
        conf_restored = adapter.restore_session(z_conf)
        assert conf_restored["data_rows"][0][conf_restored["headers"].index("Note")] == "canon"
        assert any(
            ev["key"] == " Note " and ev["value"] == "alt" and ev["kind"] == "conflict_alias"
            for ev in conf_restored["legacy_extra_evidence"]
        )

        # Unrepresentable extras explicitly refuse download with 409 AMBIGUOUS_OCCURRENCE (not 500 SERVER_ERROR)
        for z_blk in (z_nested, z_over, z_forb):
            st_blk, body_blk = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_blk}/tsv")
            assert st_blk == 409, (z_blk, st_blk, body_blk)
            err_json = json.loads(body_blk.decode("utf-8"))
            assert err_json["error_code"] == "AMBIGUOUS_OCCURRENCE"

        # Malformed stored extra_fields JSON still fails fast with structured error (never empty record)
        st_bj, body_bj = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_badjson}/tsv")
        assert st_bj == 500
        bj_json = json.loads(body_bj.decode("utf-8"))
        assert bj_json["status"] == "error"

        # Zero DB mutations occurred across every read and refused export
        assert _raw_db_digest(db_file) == before_dump

        # Re-importing the downloaded z_sel v2 TSV into a fresh owner keeps words.selected=0 and raw evidence
        z_sel_re = "20261221450012"
        st_re, _re_body = _admin_raw_request(
            fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={z_sel_re}", dl_by_zid[z_sel]
        )
        assert st_re == 200
        re_word = db.get_session_bundle(z_sel_re)["words"][0]
        assert re_word["selected"] == 0
        assert re_word["extra_fields"] == {"selected": "1"}

        # Strict input remains strict: new TSV with duplicate synonymous headers rejects with 400 INVALID_PAYLOAD
        bad_new_tsv = (
            "SentenceSourceIndex\tTokenOrder\tSentenceSource\tQuotation\tWordSource\tDeskSelected\tselected\n"
            "1\t0\tDas Haus.\tHaus\tHaus\t1\t1\n"
        ).encode("utf-8")
        st_dup, pay_dup = _admin_raw_request(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv?session_zid=20261221450013", bad_new_tsv
        )
        assert st_dup == 400
        assert json.loads(pay_dup.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"


def test_phase4_f5_v2_download_import_preserves_independent_selections_and_atomic_rollback(tmp_path: Path):
    """Phase 4 Task 4.5 (F5): v2 round-trips all selection combinations atomically and rolls back on SQL fault."""
    import json

    import kardenwort_tsv_contracts as tc
    from kardenwort_db import KardenwortDB
    from kardenwort_desk import SqliteStorageAdapter, migrate_tsvs_to_db

    real_mapping_text = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8-sig")
    with _AdminControllerFixture(tmp_path, token="p4-f5-tok", mapping_text=real_mapping_text) as fx:
        db: KardenwortDB = fx.env["db"]
        db_file: Path = fx.env["resolved_paths"]["sqlite_db_path"]
        adapter = SqliteStorageAdapter(
            config=fx.env["config"], resolved_paths=fx.env["resolved_paths"], read_only=False
        )

        src_zid = "20261221450101"
        db.save_session_bundle(
            session={
                "zid": src_zid,
                "slug": "p4-selections",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "multi",
                "source_raw_text": "  Im Haus.  \n\nBuch über Café.",
            },
            sentences=[
                {
                    "session_zid": src_zid,
                    "sentence_index": 1,
                    "sentence_source": "  Im Haus.  ",
                    "sentence_destination": "В доме.",
                    "sentence_destination2": "Внутри.",
                },
                {
                    "session_zid": src_zid,
                    "sentence_index": 2,
                    "sentence_source": "",
                    "sentence_destination": None,
                    "sentence_destination2": None,
                },
                {
                    "session_zid": src_zid,
                    "sentence_index": 3,
                    "sentence_source": "Buch über Café.",
                    "sentence_destination": "Книга о кафе.",
                    "sentence_destination2": None,
                },
            ],
            words=[
                {
                    "session_zid": src_zid,
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Haus",
                    "inflected_form": "Haus",
                    "lemma": "Haus",
                    "word_destination": "дом",
                    "selected": 0,
                    "extra_fields": {"Note": "neither-row", "WordSource2": "Haus-2"},
                },
                {
                    "session_zid": src_zid,
                    "sentence_index": 1,
                    "token_order": 2,
                    "quotation": "das",
                    "inflected_form": "das",
                    "lemma": "der",
                    "word_destination": "артикль",
                    "selected": 1,
                    "extra_fields": {"Note": ""},
                },
                {
                    "session_zid": src_zid,
                    "sentence_index": 1,
                    "token_order": 5,
                    "quotation": "im",
                    "inflected_form": "im",
                    "lemma": "in",
                    "word_destination": "в",
                    "selected": 0,
                    "extra_fields": {"Note": "ov-contraction-a"},
                },
                {
                    "session_zid": src_zid,
                    "sentence_index": 1,
                    "token_order": 5,
                    "quotation": "im",
                    "inflected_form": "im",
                    "lemma": "dem",
                    "word_destination": "артикль-датив",
                    "selected": 1,
                    "extra_fields": {"Note": "ov-contraction-b"},
                },
                {
                    "session_zid": src_zid,
                    "sentence_index": 3,
                    "token_order": 12,
                    "quotation": "Café",
                    "inflected_form": "Café",
                    "lemma": "Café",
                    "word_destination": "кафе",
                    "selected": 1,
                    "extra_fields": {"Note": "both-row\nline2"},
                },
            ],
        )
        with db.get_connection() as conn:
            db.insert_overview_selections_in_tx(conn, src_zid, [(1, 5), (3, 12)])

        ro_src = KardenwortDB(db_path=db_file, read_only=True)
        src_bundle_before = ro_src.get_session_bundle(src_zid)
        src_ov_before = adapter.get_overview_selection_coords(src_zid)

        # Both download aliases emit byte-for-byte identical v2 TSV without parent ZID in metadata
        st1, b1 = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{src_zid}/tsv")
        st2, b2 = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/admin/sessions/{src_zid}/tsv")
        assert st1 == 200 and st2 == 200 and b1 == b2
        dl_text = b1.decode("utf-8")
        comments, dl_headers, dl_rows = tc.parse_logical_tsv_stream(dl_text)
        meta_line = tc.extract_desk_tsv_metadata_line(comments)
        assert meta_line is not None and src_zid not in meta_line
        parsed_meta = tc.parse_and_validate_desk_tsv_metadata(
            comments, None, dl_rows, raw_headers=dl_headers
        )
        assert parsed_meta is not None and parsed_meta["version"] == 3
        assert parsed_meta["overview_selections"] == [(1, 5), (3, 12)]

        # Import v2 via JSON POST, raw admin POST, and CLI migrate_tsvs_to_db
        z_json = "20261221450102"
        st_j, pay_j = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/sessions/import-tsv",
            {"tsv_content": dl_text, "filename": f"{z_json}-json.de.tsv"},
        )
        assert st_j == 200
        data_j = pay_j.get("data", pay_j)
        assert data_j["overview_selections_mode"] == "exact_metadata"
        assert data_j["overview_selections_available"] is True
        assert data_j["overview_selections_count"] == 2

        z_raw = "20261221450103"
        st_r, raw_r = _admin_raw_request(
            fx.base_url, fx.token, "POST", f"/api/v1/admin/sessions/import-tsv?filename={z_raw}-raw.de.tsv", b1
        )
        assert st_r == 200
        pay_r = json.loads(raw_r.decode("utf-8"))
        data_r = pay_r.get("data", pay_r)
        assert data_r["overview_selections_mode"] == "exact_metadata"
        assert data_r["overview_selections_count"] == 2

        z_mig = "20261221450104"
        mig_dir = tmp_path / "p4_mig"
        mig_dir.mkdir()
        (mig_dir / f"{z_mig}-mig.de.tsv").write_bytes(b1)
        mig_res = migrate_tsvs_to_db(mig_dir, config=fx.env["config"], resolved_paths=fx.env["resolved_paths"])
        assert mig_res["ok"] is True and mig_res["migrated_sessions"] == 1
        assert mig_res["migrated_details"][0]["overview_selections_mode"] == "exact_metadata"
        assert mig_res["migrated_details"][0]["overview_selections_count"] == 2

        # Verify independent SQLite parity for all 3 imported owners
        ro_db = KardenwortDB(db_path=db_file, read_only=True)
        for target_zid in (z_json, z_raw, z_mig):
            bundle = ro_db.get_session_bundle(target_zid)
            assert bundle is not None
            assert [s["sentence_index"] for s in bundle["sentences"]] == [1, 2, 3]
            by_key = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in bundle["words"]}
            assert by_key[(1, 0, "Haus")]["selected"] == 0
            assert by_key[(1, 0, "Haus")]["extra_fields"]["WordSource2"] == "Haus-2"
            assert by_key[(1, 2, "der")]["selected"] == 1
            assert by_key[(1, 2, "der")]["extra_fields"]["Note"] == ""
            assert by_key[(1, 5, "in")]["selected"] == 0
            assert by_key[(1, 5, "dem")]["selected"] == 1
            assert by_key[(3, 12, "Café")]["selected"] == 1
            assert by_key[(3, 12, "Café")]["extra_fields"]["Note"] == "both-row\nline2"
            assert adapter.get_overview_selection_coords(target_zid) == {(1, 5), (3, 12)}

        # Re-downloading an imported fresh owner matches source v2 bytes identically
        st_re_dl, b_re_dl = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_json}/tsv")
        assert st_re_dl == 200 and b_re_dl == b1
        # Original source session remains untouched in SQLite after all downloads, imports, and migrations
        assert ro_db.get_session_bundle(src_zid) == src_bundle_before
        assert adapter.get_overview_selection_coords(src_zid) == src_ov_before

        # Legacy unversioned TSV import reports unavailable Overview history with explicit warning
        z_leg = "20261221450105"
        leg_tsv = (
            "SentenceSourceIndex\tTokenOrder\tSentenceSource\tQuotation\tWordSource\tWordDestination\tDeskSelected\n"
            "1\t0\tHaus.\tHaus\tHaus\tdom\t1\n"
        )
        st_l, pay_l = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/sessions/import-tsv",
            {"tsv_content": leg_tsv, "filename": f"{z_leg}-leg.de.tsv"},
        )
        assert st_l == 200
        data_l = pay_l.get("data", pay_l)
        assert data_l["overview_selections_mode"] == "unavailable"
        assert data_l["overview_selections_available"] is False
        assert tc.LEGACY_OVERVIEW_UNAVAILABLE_WARNING in data_l["warnings"]

        # Atomic rollback on late Overview selection SQL fault (real SQLite trigger, zero mocks)
        z_fail_http = "20261221450106"
        z_fail_mig = "20261221450107"
        with db.get_connection() as conn:
            conn.execute(
                "CREATE TRIGGER trg_p4_fail_ov BEFORE INSERT ON overview_selections "
                "BEGIN SELECT RAISE(ABORT, 'injected_overview_fault'); END;"
            )
        try:
            st_fh, body_fh = _admin_raw_request(
                fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={z_fail_http}", b1
            )
            assert st_fh == 500, (st_fh, body_fh)
            assert ro_db.get_session_bundle(z_fail_http) is None
            with ro_db.get_connection(read_only=True) as conn:
                assert conn.execute(
                    "SELECT COUNT(*) FROM overview_selections WHERE session_zid = ?;", (z_fail_http,)
                ).fetchone()[0] == 0

            mig_fail_dir = tmp_path / "p4_mig_fail"
            mig_fail_dir.mkdir()
            (mig_fail_dir / f"{z_fail_mig}-fail.de.tsv").write_bytes(b1)
            mig_fail = migrate_tsvs_to_db(
                mig_fail_dir, config=fx.env["config"], resolved_paths=fx.env["resolved_paths"]
            )
            assert mig_fail["ok"] is False and mig_fail["failed_files"] == 1
            assert ro_db.get_session_bundle(z_fail_mig) is None
        finally:
            with db.get_connection() as conn:
                conn.execute("DROP TRIGGER IF EXISTS trg_p4_fail_ov;")

        # External study export remains clean 92-col Anki TSV with zero Desk metadata marker
        exp = adapter.export_favorites(src_zid, language="German")
        assert exp["delivery_state"] == "favorites_saved"
        fav_files = list(fx.env["favorites_dir"].glob(f"{src_zid}-*.tsv"))
        assert len(fav_files) == 1
        fav_text = fav_files[0].read_text(encoding="utf-8")
        assert "# kardenwort-desk-tsv-meta:" not in fav_text
        assert "TokenOrder" not in fav_text.splitlines()[0].split("\t")


def test_phase6_streaming_membership_db_parity_unicode_pages_and_padded_zids(tmp_path: Path):
    """Phase 6 Task 6.2: DB streaming fingerprint matches reference bytes across filters, pages & padded ZIDs."""
    import base64
    import hashlib
    import kardenwort_admin_contracts as ac

    def _ref_fp(batch_filter: ac.BatchFilter, zids: list[str]) -> str:
        filt_dict = ac.canonical_session_filter_dict(batch_filter)
        filt_bytes = json.dumps(
            filt_dict, separators=(",", ":"), sort_keys=True, ensure_ascii=False
        ).encode("utf-8")
        filt_b64 = base64.urlsafe_b64encode(filt_bytes).decode("ascii").rstrip("=")
        sorted_zids = sorted({str(z).strip() for z in zids if str(z).strip()})
        digest_bytes = json.dumps(
            {"v": 1, "filter": filt_dict, "zids": sorted_zids},
            separators=(",", ":"),
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        return f"v1.{filt_b64}.{hashlib.sha256(digest_bytes).hexdigest()}"

    with _AdminControllerFixture(tmp_path / "p6_stream", token="p6-stream-token") as fx:
        db: KardenwortDB = fx.env["db"]
        ro_db = KardenwortDB(db_path=fx.env["resolved_paths"]["sqlite_db_path"], read_only=True)
        proj_id = db.create_project(title="Stream Proj", slug="stream-proj")

        zids = [
            "20261221600001",
            "20261221600002",
            "20261221600003",
            "20261221600004",
            "20261221600005",
        ]
        _seed_admin_session(db, zids[0], slug="u-one", language="de", raw_text="Übung café eins.")
        _seed_admin_session(db, zids[1], slug="u-two", language="de", raw_text="Übung café zwei.")
        _seed_admin_session(db, zids[2], slug="plain-de", language="de", raw_text="Normal drei.")
        _seed_admin_session(db, zids[3], slug="plain-en", language="en", raw_text="English four.")
        _seed_admin_session(db, zids[4], slug="jp-en", language="en", raw_text="日本語 five.")
        assert db.link_session_to_project(proj_id, zids[0]) is True
        assert db.link_session_to_project(proj_id, zids[3]) is True

        cases = [
            ({}, ac.BatchFilter(), zids),
            ({"limit": 2, "offset": 0}, ac.BatchFilter(), zids),
            ({"limit": 2, "offset": 2}, ac.BatchFilter(), zids),
            ({"limit": 2, "offset": 99}, ac.BatchFilter(), zids),
            ({"language": "de"}, ac.BatchFilter(language="de"), zids[:3]),
            ({"query": "Übung"}, ac.BatchFilter(query="Übung"), zids[:2]),
            ({"query": "日本語"}, ac.BatchFilter(query="日本語"), [zids[4]]),
            ({"assigned": "assigned"}, ac.BatchFilter(assigned=True), [zids[0], zids[3]]),
            ({"assigned": "unassigned"}, ac.BatchFilter(assigned=False), [zids[1], zids[2], zids[4]]),
            ({"project_id": proj_id}, ac.BatchFilter(project_id=proj_id), [zids[0], zids[3]]),
            ({"language": "fr"}, ac.BatchFilter(language="fr"), []),
        ]
        for kwargs, expected_filter, expected_zids in cases:
            base_rows, base_total = ro_db.search_sessions(**kwargs)
            fp_rows, fp_total, got_fp = ro_db.search_sessions_with_membership(**kwargs)
            assert base_total == fp_total == len(expected_zids), kwargs
            assert len(base_rows) == len(fp_rows), kwargs
            assert got_fp == _ref_fp(expected_filter, expected_zids), kwargs

        # Legacy whitespace-padded ZID sorts before '2' in raw SQLite but after in stripped order
        padded_zid = " 20261221699999"
        with db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    zid, slug, source_language, target_language, text_mode, source_raw_text
                ) VALUES (?, 'padded', 'de', 'ru', 'single', 'Padded.');
                """,
                (padded_zid,),
            )
        all_with_padded = [*zids, padded_zid]
        _, total_pad, fp_pad = ro_db.search_sessions_with_membership()
        assert total_pad == len(all_with_padded)
        assert fp_pad == _ref_fp(ac.BatchFilter(), all_with_padded)

        # Preconditioned mutation still matches valid token and rejects stale token (409 ROW_STALE)
        hdr = "X-Admin-Membership-Fingerprint"
        st_stale, res_stale = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "explicit", "session_zids": [zids[2]]},
            {hdr: _ref_fp(ac.BatchFilter(), zids)},
        )
        assert st_stale == 409 and res_stale.get("error_code") == "ROW_STALE"

        st_ok, res_ok = _admin_json_request_with_headers(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/admin/sessions/batch-delete",
            {"mode": "explicit", "session_zids": [zids[2]]},
            {hdr: fp_pad},
        )
        assert st_ok == 200 and res_ok["data"]["deleted_count"] == 1
        assert ro_db.get_session(zids[2]) is None


def test_phase6_export_favorites_and_project_export_never_drift_to_cwd(tmp_path: Path, monkeypatch):
    """Phase 6 Task 6.5: Export destinations resolve against workspace/config anchors, never process cwd."""
    import configparser

    decoy_cwd = tmp_path / "decoy_cwd"
    decoy_cwd.mkdir()
    ws = tmp_path / "workspace"
    ws.mkdir()
    mapping = ws / "anki-mapping.ini"
    mapping.write_text(EXPORT_MAPPING, encoding="utf-8")
    db_file = ws / "cwd_guard.db"
    db = KardenwortDB(db_path=db_file, migrations_dir=MIGRATIONS_DIR)
    db.run_migrations()

    monkeypatch.chdir(decoy_cwd)

    cfg_file = ws / "config.ini"
    cfg_file.write_text(
        "[environment]\n"
        f"kardenwort_workspace = {ws}\n"
        "[settings]\n"
        "favorites_output_dir = ./favorites\n"
        "anki_mapping_file = ./anki-mapping.ini\n"
        "save_to_favorites_on_export = false\n"
        "send_to_anki_after_export = false\n"
        "[project_structure]\n"
        "generated_results_dir = ./results\n"
        "[storage]\n"
        "backend = sqlite\n"
        f"sqlite_db_path = {db_file}\n",
        encoding="utf-8",
    )
    cfg, paths, _, _ = load_config(cfg_file)
    adapter = SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=db_file)
    zid = "20261221650001"
    adapter.save_session(
        session_zid=zid,
        slug="cwd-safe",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus.",
        sentences=[{"sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": "dom."}],
        words=[{
            "sentence_index": 1,
            "token_order": 0,
            "quotation": "Haus",
            "lemma": "Haus",
            "word_destination": "dom",
            "selected": 1,
        }],
    )

    res_temp = adapter.export_favorites(zid, language="de", save_to_favorites_override=False)
    assert res_temp["delivery_state"] == "ready"
    assert (ws / "results" / f"temp_import_{zid}-cwd-safe.de.tsv").is_file()
    assert not (ws / "favorites").exists()
    assert list(decoy_cwd.iterdir()) == []

    cfg_omitted = configparser.ConfigParser(interpolation=None)
    cfg_omitted.read_dict({
        "settings": {"save_to_favorites_on_export": "true", "send_to_anki_after_export": "false"},
        "storage": {"backend": "sqlite", "sqlite_db_path": str(db_file)},
    })
    paths_omitted = {"base_dir": ws, "anki_mapping_file": mapping, "sqlite_db_path": db_file}
    adapter_omitted = SqliteStorageAdapter(config=cfg_omitted, resolved_paths=paths_omitted, db_path=db_file)
    res_fav = adapter_omitted.export_favorites(zid, language="de")
    assert res_fav["delivery_state"] == "favorites_saved"
    assert (ws / "favorites" / f"{zid}-cwd-safe.de.tsv").is_file()
    assert list(decoy_cwd.iterdir()) == []

    pid = db.create_project(title="Anchored Project")
    assert db.link_session_to_project(pid, zid) is True
    res_proj = aggregate_project_materials(pid, config=cfg_omitted, resolved_paths=paths_omitted, language="de")
    assert res_proj["ok"] is True
    assert Path(res_proj["tsv_path"]).resolve().parent == (ws / "favorites").resolve()
    assert Path(res_proj["tsv_path"]).is_file()
    assert list(decoy_cwd.iterdir()) == []

    cfg_blank = ws / "config_blank.ini"
    cfg_blank.write_text(
        f"[environment]\nkardenwort_workspace = {ws}\n"
        "[settings]\nfavorites_output_dir =   \nanki_mapping_file = ./anki-mapping.ini\n",
        encoding="utf-8",
    )
    _, paths_blank, _, _ = load_config(cfg_blank)
    assert paths_blank["favorites_output_dir"] == (ws / "favorites").resolve()

    cfg_absent = ws / "config_absent.ini"
    cfg_absent.write_text(f"[environment]\nkardenwort_workspace = {ws}\n", encoding="utf-8")
    _, paths_absent, _, _ = load_config(cfg_absent)
    assert paths_absent["favorites_output_dir"] == (ws / "favorites").resolve()
    assert list(decoy_cwd.iterdir()) == []


def test_phase6_cascade_project_purge_reports_exact_total_purged_count(tmp_path: Path):
    """Phase 6 Task 6.5: Cascaded project purge reports exact total rows deleted including descendants."""
    with _AdminControllerFixture(tmp_path / "p6_purge", token="p6-purge-token") as fx:
        db: KardenwortDB = fx.env["db"]
        ro_db = KardenwortDB(db_path=fx.env["resolved_paths"]["sqlite_db_path"], read_only=True)

        p_root = db.create_project(title="Root")
        p_child = db.create_project(title="Child", parent_id=p_root)
        p_grand = db.create_project(title="Grandchild", parent_id=p_child)
        p_flat = db.create_project(title="Flat")
        p_keep = db.create_project(title="Keep")

        synth_zids = [("20261221651001", p_root), ("20261221651002", p_child), ("20261221651003", p_grand)]
        for szid, pid in synth_zids:
            _seed_admin_session(db, szid, slug=f"synth-{pid}", synthesized_project_id=pid)
            _seed_runtime_state(db, szid)

        assert db.soft_delete_project(p_root) is True
        assert db.soft_delete_project(p_flat) is True

        st_purge, res_purge = _admin_json_request(fx.base_url, fx.token, "POST", "/api/v1/admin/trash/purge", {})
        assert st_purge == 200 and res_purge["data"]["ok"] is True
        assert res_purge["data"]["purged_projects"] == 4, res_purge
        with ro_db.get_connection(read_only=True) as conn:
            assert [r[0] for r in conn.execute("SELECT id FROM projects;").fetchall()] == [p_keep]
            assert conn.execute("SELECT zid FROM sessions WHERE synthesized_project_id IS NOT NULL;").fetchall() == []
        for szid, _ in synth_zids:
            assert _runtime_state_counts(ro_db, szid) == (0, 0, 0)

        p_old = db.create_project(title="Aged Parent")
        p_recent = db.create_project(title="Recent Child", parent_id=p_old)
        with db.get_connection() as conn:
            conn.execute("UPDATE projects SET deleted_at = datetime('now', '-40 days') WHERE id = ?;", (p_old,))
            conn.execute("UPDATE projects SET deleted_at = datetime('now', '-5 days') WHERE id = ?;", (p_recent,))
        assert db.purge_deleted_projects(older_than_days=30) == 2
        assert db.purge_deleted_projects() == 0
        assert ro_db.get_project(p_keep) is not None


def test_option_a_project_materialization_synthesis_cli_and_export_guards(tmp_path: Path, monkeypatch):
    """Option A controller/export/CLI fixes: B-H1/H2/H3, B-M1/M5, C-H2, C-H3."""
    import io
    import json
    import sys

    import kardenwort_controller as controller
    from kardenwort_desk import cmd_restore

    with _AdminControllerFixture(tmp_path / "opt_a_proj", token="opt-a-tok") as fx:
        db: KardenwortDB = fx.env["db"]
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]

        pid = db.create_project(title="Option A Book", slug="option-a-book")
        m_zid = "20261222130001"
        db.save_session_bundle(
            session={
                "zid": m_zid,
                "slug": "member-1",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "Das Haus.",
            },
            sentences=[{
                "session_zid": m_zid, "sentence_index": 1,
                "sentence_source": "Das Haus.", "sentence_destination": "Dom.",
            }],
            words=[{
                "session_zid": m_zid, "sentence_index": 1, "token_order": 0,
                "quotation": "Haus", "lemma": "Haus", "selected": 1,
            }],
        )
        with db.get_connection() as conn:
            db.insert_overview_selections_in_tx(conn, m_zid, [(1, 0), (1, 99)])
        assert db.link_session_to_project(pid, m_zid) is True

        # 1. B-M1: GET with blank language= returns 400 INVALID_PAYLOAD
        st_blank, pay_blank = _admin_json_request(
            fx.base_url, fx.token, "GET", f"/api/v1/admin/projects/synthesize?project_id={pid}&language="
        )
        assert st_blank == 400 and pay_blank.get("error_code") == "INVALID_PAYLOAD"

        # 2. B-H3: Auto-allocated retry rebinds payload sentences/words session_zid to target ZID
        from tests.fixtures.sidecar_twins import digital_twin_suite

        with digital_twin_suite() as twins:
            twins.apply_to_config(cfg)
            prepared = synthesize_project_materials(
                project_id=pid, config=cfg, resolved_paths=paths, language="de", zid="20261222130010",
                read_only=False, enrich_headings=True,
            )
        # Orphaned member overview (1, 99) -> (2, 99) must not leak into synthesized overview coords
        assert (2, 0) in prepared["overview_selections"]
        assert (2, 99) not in prepared["overview_selections"]
        assert prepared["sentences"][0]["sentence_destination2"] == prepared["sentences"][0]["sentence_destination"]
        req = controller.admin_contracts.decode_project_synthesis_post_request(
            {"project_id": pid, "materialize": True, "enrich_headings": True}
        )
        new_zid = "20261222130099"
        mat_payload = controller.ControllerRequestHandler._commit_project_materialization_tx(
            db, fx.env["adapter"], prepared, new_zid, req, cfg, is_explicit_identity=False
        )
        assert mat_payload["session_zid"] == new_zid
        assert all(s["session_zid"] == new_zid for s in mat_payload["sentences"])
        assert all(w["session_zid"] == new_zid for w in mat_payload["words"])

        # 3. B-H2: Materialization works even when server config backend is set to 'tsv'
        fx.server.config.set("storage", "backend", "tsv")
        try:
            st_tsv, pay_tsv = _admin_json_request(
                fx.base_url,
                fx.token,
                "POST",
                "/api/v1/admin/projects/synthesize",
                {"project_id": pid, "materialize": True, "session_zid": "20261222130088"},
            )
            assert st_tsv == 200 and pay_tsv["data"]["session_zid"] == "20261222130088"
        finally:
            fx.server.config.set("storage", "backend", "sqlite")

        # 4. C-H2: cmd_restore --project --no-gui emits overview_selections, member_overview_selections, warnings
        from types import SimpleNamespace
        from b64util import decode as b64_decode

        cfg_path = fx.tmp_path / "cli_restore_config.ini"
        with digital_twin_suite() as twins_cli:
            twins_cli.apply_to_config(cfg)
            if not cfg.has_section("settings"):
                cfg.add_section("settings")
            cfg.set("settings", "anki_mapping_file", str(paths["anki_mapping_file"]))
            with cfg_path.open("w", encoding="utf-8") as fh:
                cfg.write(fh)
            buf = io.StringIO()
            cli_args = SimpleNamespace(
                config=cfg_path, project=pid, project_id=None, no_gui=True,
                language="de", zid=None, json_output=False, json=False, file=None,
            )
            monkeypatch.setattr(sys, "__stdout__", buf)
            cmd_restore(cli_args)
        out_proj = json.loads(b64_decode(buf.getvalue().strip()))
        assert "overview_selections" in out_proj
        assert "member_overview_selections" in out_proj
        assert "warnings" in out_proj

        # 5. C-H3: export_favorites fails closed when legacy_export_blocked_reason is present
        z_blocked = "20261222130055"
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO sessions "
                "(zid, slug, source_language, target_language, text_mode, source_raw_text, created_at, updated_at) "
                "VALUES (?, 'blocked', 'de', 'ru', 'single', 'Haus.', "
                "'2026-12-22T00:00:00+00:00', '2026-12-22T00:00:00+00:00');",
                (z_blocked,),
            )
            conn.execute(
                "INSERT INTO sentences (session_zid, sentence_index, sentence_source, sentence_destination) "
                "VALUES (?, 1, 'Haus.', 'Dom.');",
                (z_blocked,),
            )
            conn.execute(
                "INSERT INTO words "
                "(session_zid, sentence_index, token_order, quotation, lemma, "
                "word_destination, selected, extra_fields) "
                "VALUES (?, 1, 0, 'Haus', 'Haus', 'dom', 1, '{\"command\":\"forbidden\"}');",
                (z_blocked,),
            )
        with pytest.raises(StructuredError) as exp_blk_exc:
            fx.env["adapter"].export_favorites(z_blocked, language="de")
        assert exp_blk_exc.value.error_code == ErrorCode.AMBIGUOUS_OCCURRENCE


def test_step717_phase1_v2_tsv_evidence_unpadded_roundtrip_and_custom_desk_columns(tmp_path: Path):
    """Step 7.17 Phase 1 Task 1.3: v2 evidence tamper rejection, unpadded roundtrip, and 5 custom desk_columns."""
    import json
    import kardenwort_tsv_contracts as tc

    with _AdminControllerFixture(tmp_path / "step717_p1", token="step717-p1-token") as fx:
        db = fx.env["db"]
        adapter = fx.env["adapter"]

        # 1. Seed session with empty visible Note on row 0 and filled Note on row 1
        z_src = "20261223093001"
        db.save_session_bundle(
            session={
                "zid": z_src, "slug": "v2-ev-tamper",
                "source_language": "de", "target_language": "ru",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            sentences=[{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Dom."}],
            words=[
                {
                    "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus",
                    "word_destination": "dom", "extra_fields": None,
                },
                {
                    "sentence_index": 1, "token_order": 1, "quotation": "das", "lemma": "der",
                    "word_destination": "art", "extra_fields": {"Note": "filled"},
                },
            ],
        )
        st_dl, raw_dl = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_src}/tsv")
        assert st_dl == 200
        comments, headers, data_rows = tc.parse_logical_tsv_stream(raw_dl.decode("utf-8"))
        assert data_rows[0][headers.index("Note")] == ""
        meta_line = tc.extract_desk_tsv_metadata_line(comments)
        assert meta_line is not None
        meta_obj = json.loads(meta_line[len(tc.DESK_TSV_META_PREFIX):].strip())
        row0_sha = meta_obj["rows"][0]["row_sha256"]

        crafted_cases = [
            ("20261223093011", {
                "ordinal": 0, "key": "NOTE", "value": "INJECTED",
                "target": "  note  ", "kind": "conflict_alias", "row_sha256": row0_sha,
            }),
            ("20261223093012", {
                "ordinal": 0, "key": "NOTE", "value": "INJECTED",
                "target": "Note", "kind": "conflict_alias", "row_sha256": row0_sha,
            }),
            ("20261223093013", {
                "ordinal": 0, "key": "lemma", "value": "spoof",
                "target": "ARBITRARY_BOGUS_TARGET", "kind": "role_alias", "row_sha256": row0_sha,
            }),
        ]
        for target_zid, ev in crafted_cases:
            tampered = dict(meta_obj, legacy_evidence=[ev])
            tampered_json = json.dumps(tampered, ensure_ascii=True, separators=(",", ":"))
            tampered_comment = f"{tc.DESK_TSV_META_PREFIX} {tampered_json}"
            tampered_tsv = tc.serialize_logical_tsv([tampered_comment], headers, data_rows).encode("utf-8")
            st_imp, body_imp = _admin_raw_request(
                fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={target_zid}", tampered_tsv
            )
            assert st_imp == 400, (target_zid, st_imp, body_imp)
            assert json.loads(body_imp.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"
            assert db.get_session_bundle(target_zid) is None

        # 2. Unpadded extra key ("note") wins over padded (" Note ") and preserves clean key across v2 roundtrip
        z_unpad = "20261223093002"
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO sessions "
                "(zid, slug, source_language, target_language, text_mode, source_raw_text, created_at, updated_at) "
                "VALUES (?, 'unpad', 'de', 'ru', 'single', 'Das Haus.', "
                "'2026-12-23T09:00:00+00:00', '2026-12-23T09:00:00+00:00');",
                (z_unpad,),
            )
            conn.execute(
                "INSERT INTO sentences (session_zid, sentence_index, sentence_source, sentence_destination) "
                "VALUES (?, 1, 'Das Haus.', 'Dom.');",
                (z_unpad,),
            )
            conn.execute(
                "INSERT INTO words "
                "(session_zid, sentence_index, token_order, quotation, lemma, "
                "word_destination, selected, extra_fields) "
                "VALUES (?, 1, 0, 'Haus', 'Haus', 'dom', 0, ?);",
                (z_unpad, json.dumps({" Note ": "", "note": "important"})),
            )
        st_u, raw_u = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_unpad}/tsv")
        assert st_u == 200
        u_comments, u_headers, u_rows = tc.parse_logical_tsv_stream(raw_u.decode("utf-8"))
        assert "note" in u_headers and "Note" not in u_headers
        assert u_rows[0][u_headers.index("note")] == "important"
        u_meta = tc.parse_and_validate_desk_tsv_metadata(u_comments, tc.build_tsv_header_plan(u_headers), u_rows)
        assert u_meta is not None and all(ev["kind"] != "padded_header" for ev in u_meta["legacy_evidence"])

        z_unpad_re = "20261223093003"
        st_re, _ = _admin_raw_request(
            fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={z_unpad_re}", raw_u
        )
        assert st_re == 200
        re_restored = adapter.restore_session(z_unpad_re)
        assert "note" in re_restored["headers"] and "Note" not in re_restored["headers"]
        assert re_restored["data_rows"][0][re_restored["headers"].index("note")] == "important"

    # 3. All 5 custom [desk_columns] relational roles restore populated values + alias LHS collision safety
    custom_root = tmp_path / "custom_desk_cols"
    custom_root.mkdir()
    custom_mapping = custom_root / "anki-mapping.ini"
    custom_mapping.write_text(
        "[fields]\n"
        "TokenOrder = 1\n"
        "SentenceSourceIndex = 2\n"
        "SentenceSource = 3\n"
        "Quotation = 4\n"
        "WordSource = 5\n"
        "WordDestination = 6\n"
        "[desk_columns]\n"
        "Lemma = custom_role\n"
        "CustomDestInf = word_destination_inflected\n"
        "CustomBox = leitner_box\n"
        "CustomDue = leitner_due\n"
        "CustomSentIpa = sentence_source_ipa\n"
        "CustomSentAudio = sentence_source_audio\n",
        encoding="utf-8",
    )
    custom_db_path = custom_root / "desk.db"
    custom_paths = {
        "base_dir": custom_root,
        "kardenwort_workspace": custom_root,
        "anki_mapping_file": custom_mapping,
        "sqlite_db_path": custom_db_path,
        "results_dir": custom_root / "results",
    }
    (custom_root / "results").mkdir()
    custom_adapter = desk.SqliteStorageAdapter(config=None, resolved_paths=custom_paths, db_path=custom_db_path)
    z_custom = "20261223093004"
    custom_adapter.db.save_session_bundle(
        session={
            "zid": z_custom, "slug": "custom-cols",
            "source_language": "de", "target_language": "ru",
            "text_mode": "single", "source_raw_text": "Das Haus.",
        },
        sentences=[{
            "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Dom.",
            "sentence_source_ipa": "/das haʊs/", "sentence_source_audio": "[sound:s1.mp3]",
        }],
        words=[{
            "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus",
            "word_destination": "dom", "word_destination_inflected": "doma",
            "leitner_box": 4, "leitner_due": "2027-01-15",
        }],
    )
    restored_custom = custom_adapter.restore_session(z_custom)
    ch = restored_custom["headers"]
    cr = restored_custom["data_rows"][0]
    assert "Lemma" not in ch
    assert cr[ch.index("CustomDestInf")] == "doma"
    assert cr[ch.index("CustomBox")] == "4"
    assert cr[ch.index("CustomDue")] == "2027-01-15"
    assert cr[ch.index("CustomSentIpa")] == "/das haʊs/"
    assert cr[ch.index("CustomSentAudio")] == "[sound:s1.mp3]"


def test_step718_combinatorial_v2_tsv_extra_fields_roundtrip_property(tmp_path: Path):
    """Step 7.18 Task 1.1: Combinatorial extra_fields export->validate->SQLite import->restore->re-export property."""
    import itertools
    import json

    import kardenwort_tsv_contracts as tc

    def _seed_raw_extra_session(
        db: KardenwortDB,
        zid: str,
        extra_rows: list[tuple[int, str, dict[str, Any]]],
    ) -> None:
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO sessions "
                "(zid, slug, source_language, target_language, text_mode, source_raw_text, created_at, updated_at) "
                "VALUES (?, 'combo-extra', 'de', 'ru', 'single', 'Das Haus.', "
                "'2026-12-23T15:00:00+00:00', '2026-12-23T15:00:00+00:00');",
                (zid,),
            )
            conn.execute(
                "INSERT INTO sentences (session_zid, sentence_index, sentence_source, sentence_destination) "
                "VALUES (?, 1, 'Das Haus.', 'Dom.');",
                (zid,),
            )
            for idx, (tok_ord, lemma, extra_obj) in enumerate(extra_rows):
                conn.execute(
                    "INSERT INTO words "
                    "(session_zid, sentence_index, token_order, quotation, lemma, "
                    "word_destination, selected, extra_fields) "
                    "VALUES (?, 1, ?, ?, ?, 'dom', 0, ?);",
                    (zid, tok_ord, lemma, f"{lemma}_{idx}", json.dumps(extra_obj)),
                )

    def _assert_lossless_roundtrip(
        fx: _AdminControllerFixture,
        src_zid: str,
        re1_zid: str,
        re2_zid: str,
        expected_empty_cols_by_row: dict[int, set[str]],
    ) -> None:
        adapter = fx.env["adapter"]
        rest0 = adapter.restore_session(src_zid)
        assert rest0.get("legacy_export_blocked_reason") is None, src_zid

        st_dl1, raw_dl1 = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{src_zid}/tsv")
        assert st_dl1 == 200, (src_zid, st_dl1, raw_dl1)
        c1, h1, r1 = tc.parse_logical_tsv_stream(raw_dl1.decode("utf-8"))
        plan1 = tc.build_tsv_header_plan(h1, role_fields=adapter._role_fields(h1))
        meta1 = tc.parse_and_validate_desk_tsv_metadata(c1, plan1, r1, session_zid=src_zid)
        assert meta1 is not None

        for row_idx, empty_cols in expected_empty_cols_by_row.items():
            for col in empty_cols:
                assert r1[row_idx][h1.index(col)] == "", (src_zid, row_idx, col, r1[row_idx][h1.index(col)])

        st_imp1, body_imp1 = _admin_raw_request(
            fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={re1_zid}", raw_dl1
        )
        assert st_imp1 == 200, (src_zid, re1_zid, st_imp1, body_imp1)
        rest1 = adapter.restore_session(re1_zid)
        assert rest1["headers"] == h1
        assert rest1["data_rows"] == r1

        st_dl2, raw_dl2 = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{re1_zid}/tsv")
        assert st_dl2 == 200, (re1_zid, st_dl2, raw_dl2)
        c2, h2, r2 = tc.parse_logical_tsv_stream(raw_dl2.decode("utf-8"))
        assert h2 == h1 and r2 == r1

        st_imp2, body_imp2 = _admin_raw_request(
            fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={re2_zid}", raw_dl2
        )
        assert st_imp2 == 200, (re1_zid, re2_zid, st_imp2, body_imp2)
        rest2 = adapter.restore_session(re2_zid)
        assert rest2["headers"] == rest1["headers"]
        assert rest2["data_rows"] == rest1["data_rows"]
        assert rest2["legacy_extra_evidence"] == rest1["legacy_extra_evidence"]

    # Build Cartesian combinations of empty/non-empty across unpadded, padded, case-variant, and role-alias keys
    combo_rows: list[tuple[int, str, dict[str, Any]]] = []
    expected_empty_unmapped: dict[int, set[str]] = {}
    val_states = (None, "", "val")
    row_ord = 0
    for unpad_v, pad_v, case_v, role_v in itertools.product(val_states, val_states, val_states, (None, "", "old")):
        stem = f"fld{row_ord}"
        extra: dict[str, Any] = {}
        if unpad_v is not None:
            extra[stem] = unpad_v
        if pad_v is not None:
            extra[f" {stem.capitalize()} "] = pad_v
        if case_v is not None:
            extra[stem.upper()] = case_v
        if role_v is not None:
            extra["lemma"] = role_v
        if not extra:
            continue
        combo_rows.append((row_ord, "Haus", extra))
        # Determine canonical winning value for this independent column group
        if case_v is not None and unpad_v is not None:
            # Uppercase ASCII sorts before lowercase among unpadded keys
            if case_v == "":
                expected_empty_unmapped[row_ord] = {stem.upper()}
        elif case_v is not None:
            if case_v == "":
                expected_empty_unmapped[row_ord] = {stem.upper()}
        elif unpad_v is not None:
            if unpad_v == "":
                expected_empty_unmapped[row_ord] = {stem}
        elif pad_v == "":
            expected_empty_unmapped[row_ord] = {stem.capitalize()}
        row_ord += 1

    with _AdminControllerFixture(tmp_path / "step718_combo", token="step718-combo-tok") as fx:
        db = fx.env["db"]

        # 1. Full Cartesian unmapped matrix in one session
        _seed_raw_extra_session(db, "20261223151001", combo_rows)
        _assert_lossless_roundtrip(
            fx, "20261223151001", "20261223151002", "20261223151003", expected_empty_unmapped
        )

        # 2. Exact audit 20261223142818 regression cases on unmapped extra columns
        unmapped_audit_cases = [
            ("20261223151011", "20261223151012", "20261223151013",
             {"note": "", " Note ": "important"}, {0: {"note"}}),
            ("20261223151021", "20261223151022", "20261223151023",
             {"NOTE": "", "Note": "legacy conflict"}, {0: {"NOTE"}}),
            ("20261223151031", "20261223151032", "20261223151033",
             {"Note": "", "NOTE": "legacy conflict"}, {}),
            ("20261223151041", "20261223151042", "20261223151043",
             {"  note  ": "", " Note ": "padded conflict"}, {0: {"note"}}),
        ]
        for z0, z1, z2, raw_extra, exp_empty in unmapped_audit_cases:
            _seed_raw_extra_session(db, z0, [(0, "Haus", raw_extra)])
            _assert_lossless_roundtrip(fx, z0, z1, z2, exp_empty)

    # 3. Same audit cases when 'Note' IS a mapped [fields] column + HTTP forgery negative controls
    mapped_note_ini = (
        "[fields]\n"
        "TokenOrder = 1\n"
        "SentenceSourceIndex = 2\n"
        "SentenceSource = 3\n"
        "Quotation = 4\n"
        "WordSource = 5\n"
        "WordDestination = 6\n"
        "Note = 7\n"
    )
    with _AdminControllerFixture(
        tmp_path / "step718_mapped_note", token="step718-mapped-tok", mapping_text=mapped_note_ini
    ) as fx_mapped:
        db_m = fx_mapped.env["db"]
        mapped_audit_cases = [
            ("20261223151051", "20261223151052", "20261223151053",
             {"note": "", " Note ": "important"}, {0: {"Note"}}),
            ("20261223151061", "20261223151062", "20261223151063",
             {"NOTE": "", "Note": "legacy conflict"}, {}),
            ("20261223151071", "20261223151072", "20261223151073",
             {"Note": "", "NOTE": "legacy conflict"}, {0: {"Note"}}),
            ("20261223151081", "20261223151082", "20261223151083",
             {"  note  ": "", " Note ": "padded conflict"}, {0: {"Note"}}),
        ]
        for z0, z1, z2, raw_extra, exp_empty in mapped_audit_cases:
            _seed_raw_extra_session(db_m, z0, [(0, "Haus", raw_extra)])
            _assert_lossless_roundtrip(fx_mapped, z0, z1, z2, exp_empty)

        # Negative HTTP import controls: forged conflict_alias (missing explicit_extra_keys) & forged padded_header
        st_src, raw_src = _admin_raw_request(
            fx_mapped.base_url, fx_mapped.token, "GET", "/api/v1/sessions/20261223151071/tsv"
        )
        assert st_src == 200
        src_c, src_h, src_r = tc.parse_logical_tsv_stream(raw_src.decode("utf-8"))
        src_meta_line = tc.extract_desk_tsv_metadata_line(src_c)
        assert src_meta_line is not None
        src_meta = json.loads(src_meta_line[len(tc.DESK_TSV_META_PREFIX):].strip())

        # Strip explicit_extra_keys from row 0 while keeping conflict_alias on empty Note -> MUST 400 INVALID_PAYLOAD
        meta_no_exp = json.loads(json.dumps(src_meta))
        meta_no_exp["rows"][0].pop("explicit_extra_keys", None)
        bad_tsv_1 = tc.serialize_logical_tsv(
            [f"{tc.DESK_TSV_META_PREFIX} {json.dumps(meta_no_exp, ensure_ascii=True, separators=(',', ':'))}"],
            src_h,
            src_r,
        ).encode("utf-8")
        st_b1, body_b1 = _admin_raw_request(
            fx_mapped.base_url, fx_mapped.token, "POST",
            "/api/v1/sessions/import-tsv?session_zid=20261223151091", bad_tsv_1
        )
        assert st_b1 == 400 and json.loads(body_b1.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"
        assert db_m.get_session_bundle("20261223151091") is None

        # Forged padded_header disagreeing with visible cell -> MUST 400 INVALID_PAYLOAD
        meta_bad_ph = json.loads(json.dumps(src_meta))
        meta_bad_ph["legacy_evidence"] = [{
            "ordinal": 0, "key": " Note ", "value": "FORGED_VALUE",
            "target": "Note", "kind": "padded_header", "row_sha256": src_meta["rows"][0]["row_sha256"],
        }]
        bad_tsv_2 = tc.serialize_logical_tsv(
            [f"{tc.DESK_TSV_META_PREFIX} {json.dumps(meta_bad_ph, ensure_ascii=True, separators=(',', ':'))}"],
            src_h,
            src_r,
        ).encode("utf-8")
        st_b2, body_b2 = _admin_raw_request(
            fx_mapped.base_url, fx_mapped.token, "POST",
            "/api/v1/sessions/import-tsv?session_zid=20261223151092", bad_tsv_2
        )
        assert st_b2 == 400 and json.loads(body_b2.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"
        assert db_m.get_session_bundle("20261223151092") is None


def test_step718_role_key_aliases_completeness_and_restore_parity(tmp_path: Path):
    """Step 7.18 Task 1.1: Every alias in _ROLE_KEY_ALIASES deduplicates and restores non-blank from SQLite."""
    import kardenwort_tsv_contracts as tc

    assert "word_destination" in tc._ROLE_KEY_ALIASES
    assert tc._ROLE_KEY_ALIASES["word_destination"] == "word_translation"

    expected_restored_values = {
        "classification_oxford": ("A2", "ClassificationOxford"),
        "classification_goethe": ("B1", "ClassificationGoethe"),
        "sentence_source": ("Das Haus.", "SentenceSource"),
        "word_provenance": ("live:deepl", "Word_Provenance"),
        "text_provenance": ("live:google", "Text_Provenance"),
        "word_translation": ("dom", "WordDestination"),
    }

    for idx, (alias_key, canonical_role) in enumerate(sorted(tc._ROLE_KEY_ALIASES.items())):
        assert canonical_role in expected_restored_values, (
            f"Alias {alias_key!r} -> {canonical_role!r} missing from completeness invariant expectations."
        )
        expected_val, canon_header = expected_restored_values[canonical_role]

        # 1. Duplicate declaration of alias + canonical role fails fast
        with pytest.raises(tc.TsvContractError) as dup_exc:
            tc._validate_mapping_desk_columns({"ColA": alias_key, "ColB": canonical_role})
        assert dup_exc.value.error_code == "INVALID_STATE", (alias_key, canonical_role)

        # 2. Custom [desk_columns] header mapped to alias restores exact non-blank persisted SQLite value
        case_dir = tmp_path / f"alias_{alias_key}"
        case_dir.mkdir()
        (case_dir / "results").mkdir()
        base_fields = [
            "TokenOrder",
            "SentenceSourceIndex",
            "SentenceSource",
            "Quotation",
            "WordSource",
            "WordDestination",
        ]
        filtered_fields = [f for f in base_fields if f.lower() != canon_header.lower()]
        custom_col = f"Custom_{alias_key}"
        mapping_lines = ["[fields]"]
        mapping_lines.extend(f"{f} = {i + 1}" for i, f in enumerate(filtered_fields))
        mapping_lines.append("[desk_columns]")
        mapping_lines.append(f"{custom_col} = {alias_key}")
        mapping_file = case_dir / "anki-mapping.ini"
        mapping_file.write_text("\n".join(mapping_lines) + "\n", encoding="utf-8")

        db_file = case_dir / "desk.db"
        paths = {
            "base_dir": case_dir,
            "kardenwort_workspace": case_dir,
            "anki_mapping_file": mapping_file,
            "sqlite_db_path": db_file,
            "results_dir": case_dir / "results",
        }
        adapter = desk.SqliteStorageAdapter(config=None, resolved_paths=paths, db_path=db_file)
        zid = f"202612231520{idx:02d}"
        adapter.db.save_session_bundle(
            session={
                "zid": zid,
                "slug": f"alias-{alias_key}",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "Das Haus.",
            },
            sentences=[{
                "sentence_index": 1,
                "sentence_source": "Das Haus.",
                "sentence_destination": "Dom.",
                "text_provenance": "live:google",
            }],
            words=[{
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "word_destination": "dom",
                "classification_oxford": "A2",
                "classification_goethe": "B1",
                "word_provenance": "live:deepl",
            }],
        )
        restored = adapter.restore_session(zid)
        r_headers = restored["headers"]
        r_row = restored["data_rows"][0]
        assert custom_col in r_headers, (alias_key, r_headers)
        assert r_row[r_headers.index(custom_col)] == expected_val, (
            alias_key, canonical_role, r_row[r_headers.index(custom_col)], expected_val
        )

        # 3. When canonical header is already in [fields], alias in [desk_columns] does not duplicate it
        dup_file = case_dir / "dup-mapping.ini"
        dup_lines = ["[fields]"]
        dup_lines.extend(f"{f} = {i + 1}" for i, f in enumerate(base_fields))
        if canon_header not in base_fields:
            dup_lines.append(f"{canon_header} = {len(base_fields) + 1}")
        dup_lines.append("[desk_columns]")
        dup_lines.append(f"{custom_col} = {alias_key}")
        dup_file.write_text("\n".join(dup_lines) + "\n", encoding="utf-8")
        dedup_headers = desk.resolve_canonical_anki_headers({"anki_mapping_file": dup_file}, None)
        assert custom_col not in dedup_headers, (alias_key, dedup_headers)


def _cold_sql_read_session_snapshot(db_file: Path, zid: str) -> dict[str, Any]:
    """Independent direct cold SQLite read-only oracle using zero production extraction/restore helpers."""
    import json as _json
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = _sqlite3.Row
    try:
        sess_row = conn.execute(
            "SELECT slug, source_language, target_language, text_mode, source_raw_text "
            "FROM sessions WHERE zid = ?;",
            (zid,),
        ).fetchone()
        if sess_row is None:
            return {}
        sents = [
            dict(r)
            for r in conn.execute(
                "SELECT sentence_index, sentence_source, sentence_destination, sentence_destination2, "
                "sentence_source_ipa, sentence_source_audio, text_provenance "
                "FROM sentences WHERE session_zid = ? ORDER BY sentence_index ASC;",
                (zid,),
            ).fetchall()
        ]
        words = []
        for r in conn.execute(
            "SELECT sentence_index, token_order, quotation, inflected_form, lemma, pos, gender, "
            "morphology, ipa, word_destination, word_destination_inflected, selected, leitner_box, "
            "leitner_due, deck, classification_oxford, classification_goethe, word_provenance, extra_fields "
            "FROM words WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC, id ASC;",
            (zid,),
        ).fetchall():
            item = dict(r)
            raw_ef = item.get("extra_fields")
            item["extra_fields"] = _json.loads(raw_ef) if raw_ef else None
            words.append(item)
        ov_coords = [
            (int(r[0]), int(r[1]))
            for r in conn.execute(
                "SELECT sentence_index, token_order FROM overview_selections "
                "WHERE session_zid = ? ORDER BY sentence_index ASC, token_order ASC;",
                (zid,),
            ).fetchall()
        ]
        return {"session": dict(sess_row), "sentences": sents, "words": words, "overview": ov_coords}
    finally:
        conn.close()


def _serialize_csv_tsv(headers: Sequence[str], rows: Sequence[Sequence[str]], comment: str | None = None) -> str:
    """Independent stdlib csv.writer TSV serializer (never uses production serializer)."""
    import csv as _csv
    import io as _io

    buf = _io.StringIO()
    if comment is not None:
        buf.write(comment + "\n")
    writer = _csv.writer(buf, delimiter="\t", quoting=_csv.QUOTE_MINIMAL, lineterminator="\n")
    writer.writerow(list(headers))
    for r in rows:
        writer.writerow(list(r))
    return buf.getvalue()


def _author_independent_v3_tsv(
    *,
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    bindings: Sequence[dict[str, Any]],
    session: dict[str, Any],
    sentences: Sequence[dict[str, Any]],
    word_facts_arrays: Sequence[Sequence[Any]],
    row_identities: Sequence[tuple[int, int, str, str, str | None]],
    overview_coords: Sequence[tuple[int, int]] = (),
) -> str:
    """Independently author a v3 Desk TSV string without calling production writer."""
    import json as _json
    import kardenwort_tsv_contracts as tc

    h_sha = tc.compute_tsv_headers_sha256(headers)
    rows_meta = [
        {
            "ordinal": pos,
            "sentence_index": s_idx,
            "token_order": t_ord,
            "quotation": quot,
            "lemma": lemma,
            "row_sha256": tc.compute_tsv_row_sha256(rows[pos], header_count=len(headers)),
            "word_provenance": prov,
        }
        for pos, (s_idx, t_ord, quot, lemma, prov) in enumerate(row_identities)
    ]
    sents_by_idx = {int(s["sentence_index"]): s for s in sentences}
    ov_items = []
    for s_idx, t_ord in sorted(set(overview_coords)):
        members = [r for r in rows_meta if r["sentence_index"] == s_idx and r["token_order"] == t_ord]
        ov_items.append({
            "sentence_index": s_idx,
            "token_order": t_ord,
            "constituents_sha256": tc.compute_overview_slot_constituents_sha256(
                s_idx, t_ord, sents_by_idx[s_idx]["sentence_source"], members
            ),
        })
    f_sha = tc.compute_v3_facts_sha256(h_sha, bindings, rows_meta, word_facts_arrays)
    env = {
        "version": 3,
        "headers_sha256": h_sha,
        "row_count": len(rows),
        "session": session,
        "sentences": list(sentences),
        "rows": rows_meta,
        "overview_selections": ov_items,
        "header_bindings": list(bindings),
        "word_facts": [list(a) for a in word_facts_arrays],
        "facts_sha256": f_sha,
    }
    meta_line = f"{tc.DESK_TSV_META_PREFIX} {_json.dumps(env, ensure_ascii=True, separators=(',', ':'))}"
    return _serialize_csv_tsv(headers, rows, comment=meta_line)


def test_step719_f1_pre_switch_reproduction_and_v3_reader_parity(tmp_path: Path):
    """Step 7.19 Tasks 3.1, 3.2, 3.4: reproduce F1a/F1b v2 loss and verify lossless v3 readers across all routes."""
    import json
    import kardenwort_tsv_contracts as tc
    from kardenwort_desk import TsvStorageAdapter, migrate_tsvs_to_db

    # Audit primary 14-column input & extended 23-column input
    primary_cols = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource",
        "WordDestination", "WordDestinationInflectedForm", "DeskSelected", "LeitnerBox",
        "LeitnerDue", "WordSourcePOS", "WordSourceIPA", "ClassificationOxford", "Note",
    ]
    primary_vals = [
        "10", "7", "Das Haus.", "Haus", "Haus",
        "house", "houses", "1", "4",
        "2027-01-03", "NOUN", "haus", "A2", 'multi\n#text\t"quoted"',
    ]
    ext_cols = primary_cols + [
        "WordSourceInflectedForm", "WordSourceMorphologyAI", "WordSourceGender",
        "ClassificationGoethe", "Deck", "SentenceDestination", "SentenceDestination2",
        "WordSource2", "WordSourceInflectedForm2",
    ]
    ext_vals = list(primary_vals)
    ext_vals[2] = "Die Häuser."
    ext_vals[3] = "Häuser"
    ext_vals.extend(["Häuser", "plural", "n", "B1", "Study", "A", "B", "Independent", "Standalone"])

    full_92_mapping = (ROOT_DIR / "anki-mapping.ini").read_text(encoding="utf-8-sig")
    export_11_mapping = (
        "[fields]\n"
        "TokenOrder\nSentenceSourceIndex\nSentenceSource\nSentenceDestination\n"
        "Quotation\nWordSource\nWordDestination\nWordSourceGender\nDeskSelected\nNote\nDeck\n"
    )
    minimal_7_mapping = (
        "[fields]\n"
        "TokenOrder\nSentenceSourceIndex\nSentenceSource\nQuotation\n"
        "WordSource\nWordDestination\nNote\n"
    )
    first_5_mapping = (
        "[fields]\n"
        "TokenOrder\nSentenceSourceIndex\nSentenceSource\nQuotation\nWordSource\n"
    )

    def _post_tsv(base_url: str, token: str, route: str, body_mode: str, zid: str, text: str) -> tuple[int, dict]:
        if body_mode == "raw":
            st, raw = _admin_raw_request(
                base_url, token, "POST", f"{route}?session_zid={zid}", text.encode("utf-8")
            )
            return st, json.loads(raw.decode("utf-8"))
        return _admin_json_request(
            base_url, token, "POST", route, {"session_zid": zid, "tsv_content": text}
        )

    # 1. Task 3.1: 12 original mapping/route/body cases against current pre-switch v2 writer (4 pass, 8 fail)
    primary_tsv = _serialize_csv_tsv(primary_cols, [primary_vals])
    expected_primary_word = {
        "sentence_index": 7, "token_order": 10, "quotation": "Haus", "inflected_form": None,
        "lemma": "Haus", "pos": "NOUN", "gender": None, "morphology": None, "ipa": "haus",
        "word_destination": "house", "word_destination_inflected": "houses", "selected": 1,
        "leitner_box": 4, "leitner_due": "2027-01-03", "deck": None,
        "classification_oxford": "A2", "classification_goethe": None, "word_provenance": None,
        "extra_fields": {"Note": 'multi\n#text\t"quoted"'},
    }
    routes = (
        ("/api/v1/sessions", "/api/v1/sessions/import-tsv"),
        ("/api/v1/admin/sessions", "/api/v1/admin/sessions/import-tsv"),
    )
    case_results: dict[str, bool] = {}
    seq = 1
    for layout_name, mapping_txt in (
        ("full92", full_92_mapping),
        ("export11", export_11_mapping),
        ("minimal7", minimal_7_mapping),
    ):
        with _AdminControllerFixture(tmp_path / f"f1a_{layout_name}", token="f1a-tok", mapping_text=mapping_txt) as fx:
            db_file = fx.env["resolved_paths"]["sqlite_db_path"]
            for dl_prefix, imp_route in routes:
                for body_mode in ("raw", "json"):
                    z1 = f"2026122331{seq:04d}"
                    z2 = f"2026122332{seq:04d}"
                    seq += 1
                    st1, _ = _post_tsv(fx.base_url, fx.token, imp_route, body_mode, z1, primary_tsv)
                    assert st1 == 200
                    snap1 = _cold_sql_read_session_snapshot(db_file, z1)
                    assert len(snap1["words"]) == 1
                    # Require primary input -> first cold SQLite commit equality before second cycle!
                    assert snap1["words"][0] == expected_primary_word, (layout_name, snap1["words"][0])
                    st_dl, dl_bytes = _admin_raw_request(fx.base_url, fx.token, "GET", f"{dl_prefix}/{z1}/tsv")
                    assert st_dl == 200
                    dl_text = dl_bytes.decode("utf-8")
                    assert '"version":3' in dl_text
                    st2, _ = _post_tsv(
                        fx.base_url, fx.token, imp_route, body_mode, z2, dl_text
                    )
                    assert st2 == 200
                    snap2 = _cold_sql_read_session_snapshot(db_file, z2)
                    assert len(snap2["words"]) == 1
                    key = f"{layout_name}:{dl_prefix}:{body_mode}"
                    case_results[key] = (snap2["words"][0] == snap1["words"][0])

    # Post-switch v3 writer MUST pass ALL 12/12 mapping/route/body cases (4 full + 8 reduced)!
    assert sum(1 for ok in case_results.values() if ok) == 12, case_results

    # 2. Task 3.1 / 4.2: All 23 single-column omissions + first-five layout now pass 100% on live v3 writer
    ext_tsv = _serialize_csv_tsv(ext_cols, [ext_vals])
    expected_ext_word = {
        "sentence_index": 7, "token_order": 10, "quotation": "Häuser", "inflected_form": "Häuser",
        "lemma": "Haus", "pos": "NOUN", "gender": "n", "morphology": "plural", "ipa": "haus",
        "word_destination": "house", "word_destination_inflected": "houses", "selected": 1,
        "leitner_box": 4, "leitner_due": "2027-01-03", "deck": "Study",
        "classification_oxford": "A2", "classification_goethe": "B1", "word_provenance": None,
        "extra_fields": {
            "Note": 'multi\n#text\t"quoted"',
            "WordSource2": "Independent",
            "WordSourceInflectedForm2": "Standalone",
        },
    }
    omission_diffs = 0
    for omit_idx, omit_col in enumerate(ext_cols):
        subset_cols = [c for c in ext_cols if c != omit_col]
        sub_map = "[fields]\n" + "\n".join(subset_cols) + "\n"
        with _AdminControllerFixture(tmp_path / f"omit_{omit_idx:02d}", token="om-tok", mapping_text=sub_map) as fx:
            db_file = fx.env["resolved_paths"]["sqlite_db_path"]
            z1 = f"202612233300{omit_idx:02d}"
            z2 = f"202612233400{omit_idx:02d}"
            st1, _ = _post_tsv(fx.base_url, fx.token, "/api/v1/sessions/import-tsv", "raw", z1, ext_tsv)
            assert st1 == 200
            snap1 = _cold_sql_read_session_snapshot(db_file, z1)
            assert len(snap1["words"]) == 1
            # Require primary extended input -> first cold SQLite commit equality before second cycle!
            assert snap1["words"][0] == expected_ext_word, (omit_col, snap1["words"][0])
            assert snap1["sentences"][0]["sentence_destination"] == "A"
            assert snap1["sentences"][0]["sentence_destination2"] == "B"
            st_dl, dl_bytes = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z1}/tsv")
            assert st_dl == 200
            st2, _ = _post_tsv(
                fx.base_url, fx.token, "/api/v1/sessions/import-tsv", "raw", z2, dl_bytes.decode("utf-8")
            )
            assert st2 == 200
            snap2 = _cold_sql_read_session_snapshot(db_file, z2)
            if snap2["words"][0] != snap1["words"][0]:
                omission_diffs += 1
    assert omission_diffs == 0, f"Expected 0/23 v3 omission mutations, got {omission_diffs}"

    # First-five layout with live v3 writer preserves ALL 13 word facts + extras + sentence destinations!
    v3_ext_facts = [[
        "Häuser", "NOUN", "plural", "haus", "n",
        "house", "houses", 1, 4, "2027-01-03", "Study", "A2", "B1",
    ]]
    v3_ext_sess = {
        "slug": "v3-first5", "source_language": "de", "target_language": "en",
        "text_mode": "single", "source_raw_text": "Die Häuser.",
    }
    v3_ext_sents = [{
        "sentence_index": 7, "sentence_source": "Die Häuser.", "sentence_destination": "A",
        "sentence_destination2": "B", "sentence_source_ipa": None,
        "sentence_source_audio": None, "text_provenance": None,
    }]
    v3_first5_headers = ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource"]
    v3_first5_rows = [["10", "7", "Die Häuser.", "Häuser", "Haus"]]
    v3_first5_bindings = [
        {"index": 0, "header": "TokenOrder", "kind": "relational", "role": "token_order"},
        {"index": 1, "header": "SentenceSourceIndex", "kind": "relational", "role": "sentence_index"},
        {"index": 2, "header": "SentenceSource", "kind": "relational", "role": "sentence_source"},
        {"index": 3, "header": "Quotation", "kind": "relational", "role": "quotation"},
        {"index": 4, "header": "WordSource", "kind": "relational", "role": "lemma"},
    ]
    v3_first5_tsv = _author_independent_v3_tsv(
        headers=v3_first5_headers,
        rows=v3_first5_rows,
        bindings=v3_first5_bindings,
        session=v3_ext_sess,
        sentences=v3_ext_sents,
        word_facts_arrays=v3_ext_facts,
        row_identities=[(7, 10, "Häuser", "Haus", "live:deepl")],
        overview_coords=[(7, 10)],
    )
    with _AdminControllerFixture(tmp_path / "first5_v3", token="f5-tok", mapping_text=first_5_mapping) as fx:
        db_file = fx.env["resolved_paths"]["sqlite_db_path"]
        # First-five live v3 download preserves ALL 13 facts + sentence destinations + extras!
        st_p, _ = _post_tsv(fx.base_url, fx.token, "/api/v1/sessions/import-tsv", "raw", "20261223350001", ext_tsv)
        assert st_p == 200
        s_before = _cold_sql_read_session_snapshot(db_file, "20261223350001")
        assert s_before["words"][0] == expected_ext_word
        _, dl_f5 = _admin_raw_request(fx.base_url, fx.token, "GET", "/api/v1/sessions/20261223350001/tsv")
        assert '"version":3' in dl_f5.decode("utf-8")
        st_f5_in, _ = _post_tsv(
            fx.base_url, fx.token, "/api/v1/sessions/import-tsv", "raw", "20261223350002", dl_f5.decode("utf-8")
        )
        assert st_f5_in == 200
        s_after_v3 = _cold_sql_read_session_snapshot(db_file, "20261223350002")
        assert s_after_v3["words"][0] == s_before["words"][0]
        assert s_after_v3["sentences"][0]["sentence_destination"] == "A"
        assert s_after_v3["sentences"][0]["sentence_destination2"] == "B"

        # Independently authored v3 file preserves ALL 13 facts + overview_selections on BOTH routes & body formats!
        for idx_r, (imp_route, body_mode) in enumerate((
            ("/api/v1/sessions/import-tsv", "raw"),
            ("/api/v1/sessions/import-tsv", "json"),
            ("/api/v1/admin/sessions/import-tsv", "raw"),
            ("/api/v1/admin/sessions/import-tsv", "json"),
        ), start=10):
            zv = f"202612233500{idx_r:02d}"
            st_v, pay_v = _post_tsv(fx.base_url, fx.token, imp_route, body_mode, zv, v3_first5_tsv)
            assert st_v == 200, (imp_route, body_mode, pay_v)
            dv = pay_v.get("data", pay_v)
            assert dv["transport_version"] == 3 and dv["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V3
            assert dv["authoritative_word_facts_available"] is True and dv["header_bindings_available"] is True
            sv = _cold_sql_read_session_snapshot(db_file, zv)
            assert len(sv["words"]) == 1
            for field_name, exp_val in zip(tc.V3_WORD_FACT_FIELDS, v3_ext_facts[0]):
                assert sv["words"][0][field_name] == exp_val, (field_name, sv["words"][0][field_name], exp_val)
            assert sv["sentences"][0]["sentence_destination"] == "A"
            assert sv["sentences"][0]["sentence_destination2"] == "B"
            assert sv["overview"] == [(7, 10)]

    # 3. Task 3.1, 3.4, 4.2, 4.3 (F1b): live v3 download + frozen historical v2 control
    custom_writer_map = (
        "[fields]\nTokenOrder\nSentenceSourceIndex\nSentenceSource\nQuotation\n"
        "WordSource\nCustomValue\nCustomPick\nNote\n"
        "[desk_columns]\nCustomValue=word_destination\nCustomPick=selected\n"
    )
    swapped_receiver_map = (
        "[fields]\nTokenOrder\nSentenceSourceIndex\nSentenceSource\nQuotation\n"
        "WordSource\nCustomValue\nCustomPick\nNote\n"
        "[desk_columns]\nCustomValue=selected\nCustomPick=word_destination\n"
    )
    # 3a. Live v3 download under custom_writer_map preserves 'house' & selected=1 on standard AND swapped receivers!
    with _AdminControllerFixture(tmp_path / "f1b_src", token="w-tok", mapping_text=custom_writer_map) as fx_w:
        st_in, _ = _post_tsv(
            fx_w.base_url, fx_w.token, "/api/v1/sessions/import-tsv", "raw", "20261223360001", primary_tsv
        )
        assert st_in == 200
        st_dl_c, dl_v3_custom = _admin_raw_request(
            fx_w.base_url, fx_w.token, "GET", "/api/v1/sessions/20261223360001/tsv"
        )
        assert st_dl_c == 200 and '"version":3' in dl_v3_custom.decode("utf-8")
    with _AdminControllerFixture(tmp_path / "f1b_std", token="s-tok", mapping_text=full_92_mapping) as fx_s:
        st_s, pay_s = _post_tsv(
            fx_s.base_url, fx_s.token, "/api/v1/sessions/import-tsv", "raw",
            "20261223360002", dl_v3_custom.decode("utf-8"),
        )
        assert st_s == 200 and (pay_s.get("data") or pay_s)["transport_version"] == 3
        snap_std = _cold_sql_read_session_snapshot(fx_s.env["resolved_paths"]["sqlite_db_path"], "20261223360002")
        assert snap_std["words"][0]["word_destination"] == "house" and snap_std["words"][0]["selected"] == 1
        assert "CustomValue" not in (snap_std["words"][0]["extra_fields"] or {})
        assert "CustomPick" not in (snap_std["words"][0]["extra_fields"] or {})
    with _AdminControllerFixture(tmp_path / "f1b_swap", token="sw-tok", mapping_text=swapped_receiver_map) as fx_sw:
        st_sw, pay_sw = _post_tsv(
            fx_sw.base_url, fx_sw.token, "/api/v1/sessions/import-tsv", "raw",
            "20261223360003", dl_v3_custom.decode("utf-8"),
        )
        assert st_sw == 200 and (pay_sw.get("data") or pay_sw)["transport_version"] == 3
        snap_sw = _cold_sql_read_session_snapshot(fx_sw.env["resolved_paths"]["sqlite_db_path"], "20261223360003")
        assert snap_sw["words"][0]["word_destination"] == "house" and snap_sw["words"][0]["selected"] == 1
        assert "CustomValue" not in (snap_sw["words"][0]["extra_fields"] or {})
        assert "CustomPick" not in (snap_sw["words"][0]["extra_fields"] or {})

        # Frozen historical v2 control: strict v2 reader still parses frozen v2 and reports partial quality
        fv2_headers = ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "Note"]
        fv2_rows = [["10", "7", "Das Haus.", "Haus", "Haus", "v2-note"]]
        fv2_meta = {
            "version": 2,
            "headers_sha256": tc.compute_tsv_headers_sha256(fv2_headers),
            "row_count": 1,
            "session": {
                "slug": "frozen-v2-ctrl", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            "sentences": [{
                "sentence_index": 7, "sentence_source": "Das Haus.", "sentence_destination": None,
                "sentence_destination2": None, "sentence_source_ipa": None,
                "sentence_source_audio": None, "text_provenance": None,
            }],
            "rows": [{
                "ordinal": 0, "sentence_index": 7, "token_order": 10, "quotation": "Haus",
                "lemma": "Haus", "row_sha256": tc.compute_tsv_row_sha256(fv2_rows[0], header_count=len(fv2_headers)),
                "word_provenance": None,
            }],
            "overview_selections": [],
        }
        fv2_tsv = _serialize_csv_tsv(
            fv2_headers,
            fv2_rows,
            comment=f"{tc.DESK_TSV_META_PREFIX} {json.dumps(fv2_meta, ensure_ascii=True, separators=(',', ':'))}",
        )
        st_fv2, pay_fv2 = _post_tsv(
            fx_sw.base_url, fx_sw.token, "/api/v1/sessions/import-tsv", "json", "20261223360004", fv2_tsv
        )
        assert st_fv2 == 200
        dfv2 = pay_fv2.get("data", pay_fv2)
        assert dfv2["transport_version"] == 2 and dfv2["transfer_quality"] == tc.TRANSFER_QUALITY_HISTORICAL_V2

    # 3b. Independently authored v3 with CustomValue/CustomPick preserves 'house' & selected=1 on BOTH receivers!
    v3_custom_headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
        "WordSource", "CustomValue", "CustomPick", "Note",
    ]
    v3_custom_rows = [["10", "7", "Das Haus.", "Haus", "Haus", "house", "1", "clean-extra"]]
    v3_custom_bindings = [
        {"index": 0, "header": "TokenOrder", "kind": "relational", "role": "token_order"},
        {"index": 1, "header": "SentenceSourceIndex", "kind": "relational", "role": "sentence_index"},
        {"index": 2, "header": "SentenceSource", "kind": "relational", "role": "sentence_source"},
        {"index": 3, "header": "Quotation", "kind": "relational", "role": "quotation"},
        {"index": 4, "header": "WordSource", "kind": "relational", "role": "lemma"},
        {"index": 5, "header": "CustomValue", "kind": "relational", "role": "word_destination"},
        {"index": 6, "header": "CustomPick", "kind": "relational", "role": "selected"},
        {"index": 7, "header": "Note", "kind": "extra", "role": None},
    ]
    v3_custom_facts = [[None, "NOUN", None, "haus", None, "house", "houses", 1, 4, "2027-01-03", None, "A2", None]]
    v3_custom_tsv = _author_independent_v3_tsv(
        headers=v3_custom_headers,
        rows=v3_custom_rows,
        bindings=v3_custom_bindings,
        session={
            "slug": "v3-custom-f1b", "source_language": "de", "target_language": "en",
            "text_mode": "single", "source_raw_text": "Das Haus.",
        },
        sentences=[{
            "sentence_index": 7, "sentence_source": "Das Haus.", "sentence_destination": None,
            "sentence_destination2": None, "sentence_source_ipa": None,
            "sentence_source_audio": None, "text_provenance": None,
        }],
        word_facts_arrays=v3_custom_facts,
        row_identities=[(7, 10, "Haus", "Haus", None)],
        overview_coords=[(7, 10)],
    )
    for r_name, r_map in (("std_recv", full_92_mapping), ("swap_recv", swapped_receiver_map)):
        with _AdminControllerFixture(tmp_path / f"f1b_v3_{r_name}", token="v3-tok", mapping_text=r_map) as fx_r:
            db_r = fx_r.env["resolved_paths"]["sqlite_db_path"]
            for r_idx, (imp_r, b_mode) in enumerate((
                ("/api/v1/sessions/import-tsv", "raw"),
                ("/api/v1/admin/sessions/import-tsv", "json"),
            ), start=1):
                z_id = f"2026122337000{r_idx}"
                st_ok, pay_ok = _post_tsv(fx_r.base_url, fx_r.token, imp_r, b_mode, z_id, v3_custom_tsv)
                assert st_ok == 200, (r_name, imp_r, pay_ok)
                snap_ok = _cold_sql_read_session_snapshot(db_r, z_id)
                w0 = snap_ok["words"][0]
                assert w0["word_destination"] == "house" and w0["selected"] == 1
                assert w0["word_destination_inflected"] == "houses" and w0["leitner_box"] == 4
                assert w0["extra_fields"] == {"Note": "clean-extra"}
                assert "CustomValue" not in (w0["extra_fields"] or {})
                assert "CustomPick" not in (w0["extra_fields"] or {})
                assert snap_ok["overview"] == [(7, 10)]

    # 4. Task 3.4: HTTP vs CLI migration & TsvStorageAdapter.restore_session parity (independent of companion .txt!)
    mig_dir = tmp_path / "v3_mig_parity"
    mig_results = mig_dir / "results"
    mig_results.mkdir(parents=True)
    mig_zid = "20261223380001"
    (mig_results / f"{mig_zid}-ignored-name.fr.tsv").write_text(v3_custom_tsv, encoding="utf-8")
    # Place a conflicting companion .txt that MUST NOT override authoritative v3 session source_raw_text
    (mig_results / f"{mig_zid}-ignored-name.fr.txt").write_text("STALE COMPANION TEXT", encoding="utf-8")
    swap_map_file = mig_dir / "swapped-mapping.ini"
    swap_map_file.write_text(swapped_receiver_map, encoding="utf-8")
    mig_db_path = mig_dir / "mig.db"
    mig_paths = {"base_dir": mig_dir, "results_dir": mig_results, "anki_mapping_file": swap_map_file,
                 "sqlite_db_path": mig_db_path}

    restored_file = TsvStorageAdapter(config=None, resolved_paths=mig_paths).restore_session(mig_zid)
    assert restored_file["transport_version"] == 3
    assert restored_file["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V3

    mig_res = migrate_tsvs_to_db(mig_results, resolved_paths=mig_paths)
    assert mig_res["ok"] is True and mig_res["migrated_sessions"] == 1
    assert mig_res["migrated_details"][0]["transport_version"] == 3
    assert mig_res["migrated_details"][0]["source_origin"] == "desk_metadata"
    mig_snap = _cold_sql_read_session_snapshot(mig_db_path, mig_zid)
    assert mig_snap["session"]["source_raw_text"] == "Das Haus."
    assert mig_snap["session"]["slug"] == "v3-custom-f1b"
    assert mig_snap["session"]["source_language"] == "de"
    assert mig_snap["words"][0]["word_destination"] == "house"
    assert mig_snap["words"][0]["selected"] == 1
    assert mig_snap["overview"] == [(7, 10)]

    # 5. Task 3.4: Verified local legacy_mapping_path works locally; forbidden over HTTP (allow_path=False)
    local_map = tmp_path / "verified_orig.ini"
    local_map.write_text(custom_writer_map, encoding="utf-8")
    legacy_custom_tsv = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tCustomValue\tCustomPick\n"
        "0\t1\tDas Haus.\tHaus\tHaus\thouse\t1\n"
    )
    local_bundle = desk.parse_tsv_to_bundle(
        legacy_custom_tsv,
        session_zid="20261223380099",
        allow_path=True,
        legacy_mapping_path=local_map,
    )
    assert local_bundle["words"][0]["word_destination"] == "house"
    assert local_bundle["words"][0]["selected"] == 1
    with pytest.raises(desk.StructuredError) as path_exc:
        desk.parse_tsv_to_bundle(
            legacy_custom_tsv,
            session_zid="20261223380098",
            allow_path=False,
            legacy_mapping_path=local_map,
        )
    assert path_exc.value.error_code == desk.ErrorCode.INVALID_PAYLOAD


def test_step719_phase3_invalid_v3_http_cli_and_atomic_rollback_barriers(tmp_path: Path):
    """Step 7.19 Tasks 3.5 & 3.6: 400/409/500 across both aliases, CLI failed accounting, rollback & race barriers."""
    import json
    import sqlite3
    import threading
    import kardenwort_tsv_contracts as tc
    from kardenwort_desk import TsvStorageAdapter, migrate_tsvs_to_db

    v3_headers = ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "WordDestination",
                  "DeskSelected"]
    v3_rows = [["0", "1", "Das Haus.", "Haus", "Haus", "house", "1"]]
    v3_bindings = [
        {"index": 0, "header": "TokenOrder", "kind": "relational", "role": "token_order"},
        {"index": 1, "header": "SentenceSourceIndex", "kind": "relational", "role": "sentence_index"},
        {"index": 2, "header": "SentenceSource", "kind": "relational", "role": "sentence_source"},
        {"index": 3, "header": "Quotation", "kind": "relational", "role": "quotation"},
        {"index": 4, "header": "WordSource", "kind": "relational", "role": "lemma"},
        {"index": 5, "header": "WordDestination", "kind": "relational", "role": "word_destination"},
        {"index": 6, "header": "DeskSelected", "kind": "relational", "role": "selected"},
    ]
    v3_sess = {"slug": "p3-atom", "source_language": "de", "target_language": "en",
               "text_mode": "single", "source_raw_text": "Das Haus."}
    v3_sents = [{
        "sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": None,
        "sentence_destination2": None, "sentence_source_ipa": None,
        "sentence_source_audio": None, "text_provenance": None,
    }]
    v3_facts = [[None, None, None, None, None, "house", None, 1, 1, None, None, None, None]]
    valid_v3_tsv = _author_independent_v3_tsv(
        headers=v3_headers, rows=v3_rows, bindings=v3_bindings, session=v3_sess,
        sentences=v3_sents, word_facts_arrays=v3_facts,
        row_identities=[(1, 0, "Haus", "Haus", None)], overview_coords=[(1, 0)],
    )
    # Tampered v3: visible dest disagrees with word_facts WITH refreshed checksums
    bad_rows = [["0", "1", "Das Haus.", "Haus", "Haus", "WRONG_VISIBLE", "1"]]
    bad_refreshed_v3 = _author_independent_v3_tsv(
        headers=v3_headers, rows=bad_rows, bindings=v3_bindings, session=v3_sess,
        sentences=v3_sents, word_facts_arrays=v3_facts,
        row_identities=[(1, 0, "Haus", "Haus", None)], overview_coords=[(1, 0)],
    )
    # Truncated envelope, duplicate JSON key, unsupported version 4
    bad_trunc_v3 = valid_v3_tsv.splitlines()[0][:35] + "\n" + "\n".join(valid_v3_tsv.splitlines()[1:]) + "\n"
    bad_dup_v3 = (
        f'{tc.DESK_TSV_META_PREFIX} {{"version":3,"version":3}}\n'
        + "\n".join(valid_v3_tsv.splitlines()[1:])
        + "\n"
    )
    meta_v4 = json.loads(valid_v3_tsv.splitlines()[0][len(tc.DESK_TSV_META_PREFIX):].strip())
    meta_v4["version"] = 4
    bad_v4_tsv = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(meta_v4)}\n" + "\n".join(valid_v3_tsv.splitlines()[1:]) + "\n"

    with _AdminControllerFixture(tmp_path / "p3_http", token="p3-tok") as fx:
        db = fx.env["db"]
        db_file = fx.env["resolved_paths"]["sqlite_db_path"]

        # Seed active neighbor and trashed session to prove zero collateral mutation
        active_zid = "20261223390001"
        trash_zid = "20261223390002"
        st_a, _ = _admin_raw_request(
            fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={active_zid}",
            valid_v3_tsv.encode("utf-8"),
        )
        st_t, _ = _admin_raw_request(
            fx.base_url, fx.token, "POST", f"/api/v1/admin/sessions/import-tsv?session_zid={trash_zid}",
            valid_v3_tsv.encode("utf-8"),
        )
        assert st_a == 200 and st_t == 200
        assert db.soft_delete_session(trash_zid) is True
        active_before = _cold_sql_read_session_snapshot(db_file, active_zid)

        # 1. Both HTTP aliases return 400 INVALID_PAYLOAD for every invalid v3 payload and forbidden path param
        for alias_idx, route in enumerate(("/api/v1/sessions/import-tsv", "/api/v1/admin/sessions/import-tsv")):
            for case_idx, bad_payload in enumerate((bad_refreshed_v3, bad_trunc_v3, bad_dup_v3, bad_v4_tsv)):
                target_z = f"20261223391{alias_idx}{case_idx:02d}"
                st_b, raw_b = _admin_raw_request(
                    fx.base_url, fx.token, "POST", f"{route}?session_zid={target_z}", bad_payload.encode("utf-8")
                )
                assert st_b == 400, (route, case_idx, st_b, raw_b)
                assert json.loads(raw_b.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"
                assert _cold_sql_read_session_snapshot(db_file, target_z) == {}

            st_fp, pay_fp = _admin_json_request(
                fx.base_url, fx.token, "POST", route,
                {"session_zid": f"2026122339200{alias_idx}", "tsv_content": valid_v3_tsv,
                 "legacy_mapping_file": "C:/outside.ini"},
            )
            assert st_fp == 400 and pay_fp["error_code"] == "INVALID_PAYLOAD"

            # 2. Genuine collision against active owner AND trashed owner -> 409 ROW_STALE on BOTH aliases
            for occupied_z in (active_zid, trash_zid):
                st_col, raw_col = _admin_raw_request(
                    fx.base_url, fx.token, "POST", f"{route}?session_zid={occupied_z}",
                    valid_v3_tsv.encode("utf-8"),
                )
                assert st_col == 409, (route, occupied_z, st_col, raw_col)
                assert json.loads(raw_col.decode("utf-8"))["error_code"] == "ROW_STALE"

        # 3. Task 3.6: Failure at FINAL overview_selections insert rolls back atomically (0 partial rows, 0 cache/SSE)
        with db.get_connection() as conn:
            conn.execute(
                "CREATE TRIGGER trg_fail_ov_insert BEFORE INSERT ON overview_selections "
                "WHEN NEW.session_zid IN ('20261223393001', '20261223393002') "
                "BEGIN SELECT RAISE(ABORT, 'injected_overview_insert_failure'); END;"
            )
        published_events: list[Any] = []
        dispatcher = getattr(fx.server, "event_dispatcher", None)
        orig_pub = getattr(dispatcher, "publish", None)
        if dispatcher is not None and callable(orig_pub):
            def _spy_publish(*args, **kwargs):
                published_events.append((args, kwargs))
                return orig_pub(*args, **kwargs)
            dispatcher.publish = _spy_publish
        try:
            for r_i, route in enumerate(("/api/v1/sessions/import-tsv", "/api/v1/admin/sessions/import-tsv"), start=1):
                z_fail = f"2026122339300{r_i}"
                st_f, raw_f = _admin_raw_request(
                    fx.base_url, fx.token, "POST", f"{route}?session_zid={z_fail}",
                    valid_v3_tsv.encode("utf-8"),
                )
                assert st_f == 500, (route, st_f, raw_f)
                assert json.loads(raw_f.decode("utf-8"))["status"] == "error"
                # Zero partial rows in sessions, sentences, words, overview_selections!
                ro_c = sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=ro", uri=True)
                try:
                    for tbl, col in (
                        ("sessions", "zid"),
                        ("sentences", "session_zid"),
                        ("words", "session_zid"),
                        ("overview_selections", "session_zid"),
                    ):
                        cnt = ro_c.execute(f"SELECT COUNT(*) FROM {tbl} WHERE {col} = ?;", (z_fail,)).fetchone()[0]
                        assert cnt == 0, (tbl, z_fail, cnt)
                finally:
                    ro_c.close()
                warm_cache = getattr(fx.server, "session_cache", None)
                if isinstance(warm_cache, dict):
                    assert z_fail not in warm_cache
        finally:
            if dispatcher is not None and orig_pub is not None:
                dispatcher.publish = orig_pub
            with db.get_connection() as conn:
                conn.execute("DROP TRIGGER IF EXISTS trg_fail_ov_insert;")
        assert published_events == []

        # 4. Task 3.6: Deterministic barrier concurrent transactions racing on the same explicit ZID
        race_zid = "20261223394001"
        barrier = threading.Barrier(2)
        outcomes: list[tuple[str, int]] = []
        lock = threading.Lock()

        def _racer(route_path: str) -> None:
            barrier.wait(timeout=5.0)
            st_r, _ = _admin_raw_request(
                fx.base_url, fx.token, "POST", f"{route_path}?session_zid={race_zid}",
                valid_v3_tsv.encode("utf-8"),
            )
            with lock:
                outcomes.append((route_path, st_r))

        t1 = threading.Thread(target=_racer, args=("/api/v1/sessions/import-tsv",))
        t2 = threading.Thread(target=_racer, args=("/api/v1/admin/sessions/import-tsv",))
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        assert sorted(code for _, code in outcomes) == [200, 409], outcomes
        race_snap = _cold_sql_read_session_snapshot(db_file, race_zid)
        assert len(race_snap["words"]) == 1 and race_snap["overview"] == [(1, 0)]

        # Active neighbor and trashed session completely untouched
        assert _cold_sql_read_session_snapshot(db_file, active_zid) == active_before
        assert any(s["zid"] == trash_zid for s in db.get_deleted_sessions())

    # 5. Task 3.5: CLI migrate_tsvs_to_db per-file failed accounting & TsvStorageAdapter damage rejection
    cli_dir = tmp_path / "p3_cli_bad"
    cli_results = cli_dir / "results"
    cli_results.mkdir(parents=True)
    bad_file = cli_results / "20261223395001-bad.de.tsv"
    good_file = cli_results / "20261223395002-good.de.tsv"
    bad_file.write_text(bad_refreshed_v3, encoding="utf-8")
    good_file.write_text(valid_v3_tsv, encoding="utf-8")
    bad_bytes_before = bad_file.read_bytes()
    cli_paths = {"base_dir": cli_dir, "results_dir": cli_results, "sqlite_db_path": cli_dir / "cli.db"}

    with pytest.raises(desk.StructuredError) as rest_exc:
        TsvStorageAdapter(config=None, resolved_paths=cli_paths).restore_session("20261223395001")
    assert rest_exc.value.error_code == desk.ErrorCode.INVALID_STATE

    cli_res = migrate_tsvs_to_db(cli_results, resolved_paths=cli_paths)
    assert cli_res["ok"] is False
    assert cli_res["failed_files"] == 1 and cli_res["migrated_sessions"] == 1
    assert any(e.get("zid") == "20261223395001" for e in cli_res["errors"])
    assert bad_file.read_bytes() == bad_bytes_before
    assert _cold_sql_read_session_snapshot(cli_dir / "cli.db", "20261223395001") == {}
    assert len(_cold_sql_read_session_snapshot(cli_dir / "cli.db", "20261223395002")["words"]) == 1


def test_step719_phase4_v3_writer_boundaries_concurrency_restart_and_recovery(tmp_path: Path):
    """Step 7.19 Phase 4 Tasks 4.1, 4.2, 4.5, 4.6: v3 downloads, 10 MiB caps, WAL snapshot, fresh restart, recovery."""
    import csv as _csv
    import io as _io
    import json
    import subprocess
    import sys
    import threading
    import urllib.error
    import urllib.request
    import kardenwort_tsv_contracts as tc
    from kardenwort_desk import SqliteStorageAdapter

    def _raw_get_with_headers(base_url: str, token: str, path: str) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(f"{base_url}{path}", headers={"X-API-Token": token}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()

    reduced_map = (
        "[fields]\nTokenOrder\nSentenceSourceIndex\nSentenceSource\nQuotation\n"
        "WordSource\nCustomTrans\nCustomPick\nNote\n"
        "[desk_columns]\nCustomTrans=word_destination\nCustomPick=selected\n"
    )
    swapped_map = (
        "[fields]\nTokenOrder\nSentenceSourceIndex\nSentenceSource\nQuotation\n"
        "WordSource\nCustomTrans\nCustomPick\nNote\n"
        "[desk_columns]\nCustomTrans=selected\nCustomPick=word_destination\n"
    )

    with _AdminControllerFixture(tmp_path / "p4_main", token="p4-tok", mapping_text=reduced_map) as fx:
        db = fx.env["db"]
        db_file = fx.env["resolved_paths"]["sqlite_db_path"]

        # 1. Task 4.2: rich session covering typed nulls, explicit empty values, quoted Unicode, all 4 selection
        #    combos, zero-word sentence, 2 destinations, independently stored secondary forms
        rich_zid = "20261223410001"
        db.save_session_bundle(
            session={
                "zid": rich_zid, "slug": "p4-rich", "source_language": "de", "target_language": "en",
                "text_mode": "multi", "source_raw_text": "Das Haus.\n\nZero-word.\n\nDie Häuser.",
            },
            sentences=[
                {
                    "session_zid": rich_zid, "sentence_index": 1, "sentence_source": "Das Haus.",
                    "sentence_destination": "The house.", "sentence_destination2": "Home.",
                    "text_provenance": "live:google",
                },
                {
                    "session_zid": rich_zid, "sentence_index": 2, "sentence_source": "Zero-word.",
                    "sentence_destination": None, "sentence_destination2": None,
                },
                {
                    "session_zid": rich_zid, "sentence_index": 3, "sentence_source": "Die Häuser.",
                    "sentence_destination": "Houses.", "sentence_destination2": "Homes.",
                },
            ],
            words=[
                {
                    "session_zid": rich_zid, "sentence_index": 1, "token_order": 0, "quotation": "Das",
                    "inflected_form": None, "lemma": "der", "pos": "DET", "gender": None, "morphology": None,
                    "ipa": None, "word_destination": None, "word_destination_inflected": None,
                    "selected": 0, "leitner_box": 1, "leitner_due": None, "deck": None,
                    "classification_oxford": None, "classification_goethe": None,
                    "extra_fields": {"Note": ""},
                },
                {
                    "session_zid": rich_zid, "sentence_index": 1, "token_order": 1, "quotation": "Haus",
                    "inflected_form": "Haus", "lemma": "Haus", "pos": "NOUN", "gender": "n",
                    "morphology": "sg", "ipa": "haʊs", "word_destination": "house",
                    "word_destination_inflected": "houses", "selected": 1, "leitner_box": 3,
                    "leitner_due": "2027-02-02", "deck": "Core", "classification_oxford": "A1",
                    "classification_goethe": "A1", "word_provenance": "live:deepl",
                    "extra_fields": {
                        "Note": 'line1\r\n#hash\t"quote"\nline3',
                        "WordSource2": "AltHaus",
                        "WordSourceInflectedForm2": "AltHäuser",
                    },
                },
                {
                    "session_zid": rich_zid, "sentence_index": 3, "token_order": 0, "quotation": "Die",
                    "inflected_form": "Die", "lemma": "der", "pos": "DET", "gender": "f",
                    "word_destination": "the", "selected": 0, "leitner_box": 2,
                    "extra_fields": {"WordSource2": "der"},
                },
                {
                    "session_zid": rich_zid, "sentence_index": 3, "token_order": 1, "quotation": "Häuser",
                    "inflected_form": "Häuser", "lemma": "Haus", "pos": "NOUN", "gender": "n",
                    "word_destination": "houses", "selected": 1, "leitner_box": 5,
                    "extra_fields": {"ExtraTag": "not-a-role"},
                },
            ],
        )
        with db.get_connection() as conn:
            # 4 selection combos: (1,0)=neither, (1,1)=child-only, (3,0)=overview-only, (3,1)=both
            db.insert_overview_selections_in_tx(conn, rich_zid, [(3, 0), (3, 1)])

        # Same-state repeated exports + both routes byte-for-byte identical + X-Desk-TSV-Row-Count == "4"
        st1, h1, b1 = _raw_get_with_headers(fx.base_url, fx.token, f"/api/v1/sessions/{rich_zid}/tsv")
        st2, h2, b2 = _raw_get_with_headers(fx.base_url, fx.token, f"/api/v1/admin/sessions/{rich_zid}/tsv")
        st3, h3, b3 = _raw_get_with_headers(fx.base_url, fx.token, f"/api/v1/sessions/{rich_zid}/tsv")
        assert st1 == 200 and st2 == 200 and st3 == 200
        assert b1 == b2 == b3
        assert h1.get("x-desk-tsv-row-count") == "4" and h2.get("x-desk-tsv-row-count") == "4"
        assert h3.get("x-desk-tsv-row-count") == "4"

        # Independently decode artifact via stdlib csv.reader (strip ONLY leading # comment lines, preserve CRLF!)
        dl_text = b1.decode("utf-8")
        first_nl = dl_text.index("\n")
        assert dl_text[:first_nl].startswith(tc.DESK_TSV_META_PREFIX)
        meta_obj = json.loads(dl_text[:first_nl][len(tc.DESK_TSV_META_PREFIX):].strip())
        assert meta_obj["version"] == 3 and meta_obj["row_count"] == 4
        csv_body = dl_text
        while csv_body.startswith("#"):
            csv_body = csv_body.split("\n", 1)[1]
        parsed_csv = list(_csv.reader(_io.StringIO(csv_body, newline=""), delimiter="\t"))
        assert len(parsed_csv) == 5  # 1 header + 4 logical rows despite 3-line Note!

        # 2. Task 4.5: Fresh subprocess restart with swapped mapping imports v3 artifact and verifies cold SQL parity
        fresh_root = tmp_path / "p4_fresh_proc"
        fresh_root.mkdir(parents=True)
        artifact_path = fresh_root / "exported_v3.tsv"
        artifact_path.write_bytes(b1)
        swap_map_path = fresh_root / "swapped.ini"
        swap_map_path.write_text(swapped_map, encoding="utf-8")
        fresh_db_path = fresh_root / "fresh_restart.db"
        fresh_zid = "20261223410099"
        child_code = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "import kardenwort_desk as desk\n"
            "from kardenwort_db import KardenwortDB\n"
            "art, mpath, dbp, zid = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]\n"
            "db = KardenwortDB(db_path=dbp, read_only=False)\n"
            "db.run_migrations()\n"
            "bundle = desk.parse_tsv_to_bundle(art.read_bytes().decode('utf-8'), session_zid=zid, "
            "resolved_paths={'anki_mapping_file': mpath}, allow_path=False)\n"
            "with db.get_connection(zid=zid) as conn:\n"
            "    db.save_session_bundle(session=bundle['session'], sentences=bundle['sentences'], "
            "words=bundle['words'], zid=zid, connection=conn, insert_only=True)\n"
            "    if bundle.get('overview_selections'):\n"
            "        db.insert_overview_selections_in_tx(conn, zid, bundle['overview_selections'], "
            "require_table=True)\n"
            "print(json.dumps({'ok': True, 'transport_version': bundle.get('transport_version')}))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", child_code, str(artifact_path), str(swap_map_path), str(fresh_db_path), fresh_zid],
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        assert json.loads(proc.stdout.strip()) == {"ok": True, "transport_version": 3}

        orig_snap = _cold_sql_read_session_snapshot(db_file, rich_zid)
        fresh_snap = _cold_sql_read_session_snapshot(fresh_db_path, fresh_zid)
        assert fresh_snap == orig_snap
        assert fresh_snap["overview"] == [(3, 0), (3, 1)]
        assert fresh_snap["words"][3]["extra_fields"] == {"ExtraTag": "not-a-role"}

        # 3. Task 4.5: Single-revision snapshot read under a held concurrent update (WAL snapshot barrier!)
        conc_zid = "20261223410002"
        db.save_session_bundle(
            session={
                "zid": conc_zid, "slug": "conc-snap", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            sentences=[{
                "session_zid": conc_zid, "sentence_index": 1, "sentence_source": "Das Haus.",
                "sentence_destination": "Rev1.",
            }],
            words=[{
                "session_zid": conc_zid, "sentence_index": 1, "token_order": 0, "quotation": "Haus",
                "lemma": "Haus", "word_destination": "rev1_house", "selected": 0, "leitner_box": 1,
            }],
        )
        entered_ov = threading.Event()
        release_ov = threading.Event()
        orig_get_ov = SqliteStorageAdapter.get_overview_selection_coords

        def _gated_get_ov(self, session_zid, *args, **kwargs):
            if session_zid == conc_zid:
                entered_ov.set()
                release_ov.wait(timeout=10.0)
            return orig_get_ov(self, session_zid, *args, **kwargs)

        dl_holder: dict[str, Any] = {}
        SqliteStorageAdapter.get_overview_selection_coords = _gated_get_ov
        try:
            def _downloader() -> None:
                dl_holder["res"] = _raw_get_with_headers(
                    fx.base_url, fx.token, f"/api/v1/sessions/{conc_zid}/tsv"
                )

            t_dl = threading.Thread(target=_downloader)
            t_dl.start()
            assert entered_ov.wait(timeout=10.0)
            # Commit revision 2 on a second connection while downloader holds its read snapshot!
            with db.get_connection() as wconn:
                wconn.execute(
                    "UPDATE words SET word_destination = 'rev2_house', selected = 1 "
                    "WHERE session_zid = ?;", (conc_zid,)
                )
                db.insert_overview_selections_in_tx(wconn, conc_zid, [(1, 0)], require_table=True)
            release_ov.set()
            t_dl.join(timeout=15.0)
        finally:
            SqliteStorageAdapter.get_overview_selection_coords = orig_get_ov

        st_c, _hc, bc = dl_holder["res"]
        assert st_c == 200
        c_meta = json.loads(bc.decode("utf-8").splitlines()[0][len(tc.DESK_TSV_META_PREFIX):].strip())
        # Snapshot MUST be pure revision 1: rev1_house, selected=0, overview_selections=[] (NOT mixed with rev2!)
        assert c_meta["word_facts"][0][5] == "rev1_house"
        assert c_meta["word_facts"][0][7] == 0
        assert c_meta["overview_selections"] == []

        # 4. Task 4.1: Ambiguous duplicate identity (409) & unrepresentable stored gender/failure (500) refuse download
        amb_zid = "20261223410003"
        bad_g_zid = "20261223410004"
        for z_init in (amb_zid, bad_g_zid):
            db.save_session_bundle(
                session={
                    "zid": z_init, "slug": "err-case", "source_language": "de", "target_language": "en",
                    "text_mode": "single", "source_raw_text": "Das Haus.",
                },
                sentences=[{"session_zid": z_init, "sentence_index": 1, "sentence_source": "Das Haus."}],
                words=[{
                    "session_zid": z_init, "sentence_index": 1, "token_order": 0,
                    "quotation": "Haus", "lemma": "Haus", "word_destination": "house",
                }],
            )
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO words (session_zid, sentence_index, token_order, quotation, lemma, selected, leitner_box) "
                "VALUES (?, 1, 0, ' Haus ', ' Haus ', 0, 1);", (amb_zid,)
            )
            conn.execute("UPDATE words SET gender = 'm.' WHERE session_zid = ?;", (bad_g_zid,))
        st_amb, _, body_amb = _raw_get_with_headers(fx.base_url, fx.token, f"/api/v1/sessions/{amb_zid}/tsv")
        assert st_amb == 409 and json.loads(body_amb.decode("utf-8"))["error_code"] == "AMBIGUOUS_OCCURRENCE"
        st_bg, _, body_bg = _raw_get_with_headers(fx.base_url, fx.token, f"/api/v1/sessions/{bad_g_zid}/tsv")
        assert st_bg == 500 and json.loads(body_bg.decode("utf-8"))["error_code"] == "INVALID_STATE"

        # 5. Task 4.2: Exact 10 MiB payload boundary (under, exact at, +1 byte over) + expanded JSON raw fallback
        probe_zid = "20261223410005"
        db.save_session_bundle(
            session={
                "zid": probe_zid, "slug": "cap10m", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            sentences=[{"session_zid": probe_zid, "sentence_index": 1, "sentence_source": "Das Haus."}],
            words=[{
                "session_zid": probe_zid, "sentence_index": 1, "token_order": 0, "quotation": "Haus",
                "lemma": "Haus", "word_destination": "house", "extra_fields": {"Note": "x"},
            }],
        )
        st_pr, _, b_pr = _raw_get_with_headers(fx.base_url, fx.token, f"/api/v1/sessions/{probe_zid}/tsv")
        assert st_pr == 200
        # Add exact Note padding to hit MAX_DESK_TSV_PAYLOAD_BYTES - 1, exact, and +1
        base_overhead = len(b_pr) - 1
        target_len = tc.MAX_DESK_TSV_PAYLOAD_BYTES - base_overhead
        for delta, exp_status in ((-1, 200), (0, 200), (1, 500)):
            with db.get_connection() as conn:
                conn.execute(
                    "UPDATE words SET extra_fields = ? WHERE session_zid = ?;",
                    (json.dumps({"Note": "x" * (target_len + delta)}), probe_zid),
                )
            st_cap, h_cap, b_cap = _raw_get_with_headers(fx.base_url, fx.token, f"/api/v1/sessions/{probe_zid}/tsv")
            assert st_cap == exp_status, (delta, st_cap)
            if exp_status == 200:
                assert len(b_cap) == tc.MAX_DESK_TSV_PAYLOAD_BYTES + delta
                assert h_cap.get("x-desk-tsv-row-count") == "1"
            else:
                assert json.loads(b_cap.decode("utf-8"))["error_code"] == "INVALID_STATE"

        # Backslash-heavy v3 payload: raw <= 10 MiB succeeds via raw fallback while JSON-escaped > 10 MiB rejects!
        bs_val = "\\" * (5_400_000)
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE words SET extra_fields = ? WHERE session_zid = ?;",
                (json.dumps({"Note": bs_val}), probe_zid),
            )
        st_bs, _, b_bs = _raw_get_with_headers(fx.base_url, fx.token, f"/api/v1/sessions/{probe_zid}/tsv")
        assert st_bs == 200 and len(b_bs) < tc.MAX_DESK_TSV_PAYLOAD_BYTES
        bs_text = b_bs.decode("utf-8")
        json_wire = json.dumps({"session_zid": "20261223410088", "tsv_content": bs_text}).encode("utf-8")
        assert len(json_wire) > tc.MAX_DESK_TSV_PAYLOAD_BYTES
        st_raw_fb, raw_fb_pay = _admin_raw_request(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv?session_zid=20261223410089", b_bs
        )
        assert st_raw_fb == 200, (st_raw_fb, raw_fb_pay[:200])
        fb_snap = _cold_sql_read_session_snapshot(db_file, "20261223410089")
        assert fb_snap["words"][0]["extra_fields"] == {"Note": bs_val}

        # 6. Task 4.6: Owner-driven read-only historical comparison & recovery into a separate fresh ZID
        imp_loss_zid = "20261223410050"
        db.save_session_bundle(
            session={
                "zid": imp_loss_zid, "slug": "p4-rich", "source_language": "de", "target_language": "en",
                "text_mode": "multi", "source_raw_text": "Das Haus.\n\nZero-word.\n\nDie Häuser.",
            },
            sentences=[{"session_zid": imp_loss_zid, "sentence_index": 1, "sentence_source": "Das Haus."}],
            words=[{
                "session_zid": imp_loss_zid, "sentence_index": 1, "token_order": 1,
                "quotation": "Haus", "lemma": "Haus", "word_destination": "house", "selected": 0, "leitner_box": 1,
            }],
        )
        db_log_path = db_file.parent / "db.log"
        log_before = db_log_path.read_bytes() if db_log_path.exists() else None
        rich_before = _cold_sql_read_session_snapshot(db_file, rich_zid)
        loss_before = _cold_sql_read_session_snapshot(db_file, imp_loss_zid)

        cmp_rep = desk.compare_historical_sessions_readonly(
            db_file, rich_zid, imp_loss_zid, original_mapping_known=False
        )
        assert cmp_rep["comparable"] is True and cmp_rep["identical"] is False
        assert cmp_rep["sentence_diffs"]["missing_in_imported"] == [2, 3]
        assert cmp_rep["overview_selection_diffs"]["missing_in_imported"] == [[3, 0], [3, 1]]
        assert any(u["kind"] == "unknown_original_mapping" for u in cmp_rep["unknown_evidence"])
        assert (db_log_path.read_bytes() if db_log_path.exists() else None) == log_before

        miss_rep = desk.compare_historical_sessions_readonly(db_file, "20261223499999", imp_loss_zid)
        assert miss_rep["comparable"] is False
        assert any(u["kind"] == "missing_original_source" for u in miss_rep["unknown_evidence"])

        # Recover from verified DB source into a fresh distinct ZID -> preserves both originals!
        rec_zid_db = "20261223410051"
        rec_res = desk.recover_session_from_verified_source(db_file, source_zid=rich_zid, target_zid=rec_zid_db)
        assert rec_res["recovered_zid"] == rec_zid_db and rec_res["words"] == 4
        assert _cold_sql_read_session_snapshot(db_file, rec_zid_db) == rich_before
        assert _cold_sql_read_session_snapshot(db_file, rich_zid) == rich_before
        assert _cold_sql_read_session_snapshot(db_file, imp_loss_zid) == loss_before

        # Recover from verified local legacy TSV + verified original mapping into another fresh ZID
        leg_src_tsv = tmp_path / "verified_legacy.tsv"
        leg_src_tsv.write_text(
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tCustomTrans\tCustomPick\n"
            "0\t1\tDas Haus.\tHaus\tHaus\thouse\t1\n",
            encoding="utf-8",
        )
        orig_map_file = tmp_path / "verified_orig_map.ini"
        orig_map_file.write_text(reduced_map, encoding="utf-8")
        rec_zid_tsv = "20261223410052"
        rec_tsv_res = desk.recover_session_from_verified_source(
            db_file, source_tsv_path=leg_src_tsv, legacy_mapping_path=orig_map_file, target_zid=rec_zid_tsv
        )
        assert rec_tsv_res["recovered_zid"] == rec_zid_tsv
        rec_tsv_snap = _cold_sql_read_session_snapshot(db_file, rec_zid_tsv)
        assert rec_tsv_snap["words"][0]["word_destination"] == "house"
        assert rec_tsv_snap["words"][0]["selected"] == 1

        # ZID-prefixed Desk TSV filename recovery into a fresh distinct ZID succeeds and rejects same ZID
        zid_src_tsv = tmp_path / "20261223410080-verified-hist.de.tsv"
        zid_src_tsv.write_text(leg_src_tsv.read_text(encoding="utf-8"), encoding="utf-8")
        rec_zid_prefixed = "20261223410081"
        rec_pref_res = desk.recover_session_from_verified_source(
            db_file, source_tsv_path=zid_src_tsv, legacy_mapping_path=orig_map_file, target_zid=rec_zid_prefixed
        )
        assert rec_pref_res["recovered_zid"] == rec_zid_prefixed
        assert _cold_sql_read_session_snapshot(db_file, rec_zid_prefixed)["words"][0]["word_destination"] == "house"
        with pytest.raises(desk.StructuredError) as same_zid_exc:
            desk.recover_session_from_verified_source(
                db_file, source_tsv_path=zid_src_tsv, legacy_mapping_path=orig_map_file, target_zid="20261223410080"
            )
        assert same_zid_exc.value.error_code == desk.ErrorCode.ROW_STALE

        # Recovery refuses collision with existing owner, missing verified source, unverified legacy headers, bad ZID
        with pytest.raises(desk.StructuredError) as col_exc:
            desk.recover_session_from_verified_source(db_file, source_zid=rich_zid, target_zid=imp_loss_zid)
        assert col_exc.value.error_code == desk.ErrorCode.ROW_STALE
        with pytest.raises(desk.StructuredError) as nf_exc:
            desk.recover_session_from_verified_source(
                db_file, source_tsv_path=tmp_path / "does_not_exist.tsv", target_zid="20261223410053"
            )
        assert nf_exc.value.error_code == desk.ErrorCode.NOT_FOUND
        for rec_rp in (None, {"anki_mapping_file": orig_map_file}):
            with pytest.raises(desk.StructuredError) as unv_exc:
                desk.recover_session_from_verified_source(
                    db_file,
                    source_tsv_path=leg_src_tsv,
                    legacy_mapping_path=None,
                    target_zid="20261223410054",
                    resolved_paths=rec_rp,
                )
            assert unv_exc.value.error_code == desk.ErrorCode.INVALID_PAYLOAD, rec_rp
        for bad_target in ("not-a-zid", "20261223410055\n", "2026122341005"):
            with pytest.raises(desk.StructuredError) as bzid_exc:
                desk.recover_session_from_verified_source(db_file, source_zid=rich_zid, target_zid=bad_target)
            assert bzid_exc.value.error_code == desk.ErrorCode.INVALID_PAYLOAD, bad_target

        # Single metadata JSON parse per v3 import (1x instead of repeated 3x parsing)
        orig_tc_loads = tc.json.loads
        parse_counter = {"n": 0}

        def _counting_loads(*args, **kwargs):
            parse_counter["n"] += 1
            return orig_tc_loads(*args, **kwargs)

        tc.json.loads = _counting_loads
        try:
            desk.parse_tsv_to_bundle(dl_text, session_zid="20261223410095", allow_path=False)
        finally:
            tc.json.loads = orig_tc_loads
        assert parse_counter["n"] == 1

    # 7. Audit hardening: HTTP non-v3 (historical v2 + unversioned) uploads NEVER apply receiver anki-mapping.ini
    with _AdminControllerFixture(tmp_path / "p4_swapped_rx", token="p4-sw", mapping_text=swapped_map) as sw_fx:
        sw_db_file = sw_fx.env["resolved_paths"]["sqlite_db_path"]
        hist_headers = [
            "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
            "WordSource", "CustomTrans", "CustomPick",
        ]
        hist_row = ["0", "1", "Das Haus.", "Haus", "Haus", "house", "1"]
        v2_sha = tc.compute_tsv_row_sha256(hist_row, header_count=len(hist_headers))
        v2_meta = {
            "version": 2,
            "headers_sha256": tc.compute_tsv_headers_sha256(hist_headers),
            "row_count": 1,
            "session": {
                "slug": "hist-v2", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            "sentences": [{
                "sentence_index": 1, "sentence_source": "Das Haus.",
                "sentence_destination": None, "sentence_destination2": None,
                "sentence_source_ipa": None, "sentence_source_audio": None, "text_provenance": None,
            }],
            "overview_selections": [],
            "rows": [{
                "ordinal": 0, "sentence_index": 1, "token_order": 0,
                "quotation": "Haus", "lemma": "Haus", "row_sha256": v2_sha,
                "word_provenance": None, "explicit_extra_keys": [],
            }],
        }
        hist_body = "\t".join(hist_headers) + "\n" + "\t".join(hist_row) + "\n"
        hist_v2_tsv = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(v2_meta, separators=(',', ':'))}\n{hist_body}"

        # 7a. Raw POST /api/v1/sessions/import-tsv (historical v2)
        st_v2_raw, raw_v2_bytes = _admin_raw_request(
            sw_fx.base_url, sw_fx.token, "POST",
            "/api/v1/sessions/import-tsv?session_zid=20261223420001",
            hist_v2_tsv.encode("utf-8"),
        )
        assert st_v2_raw == 200, (st_v2_raw, raw_v2_bytes[:200])
        v2_raw_data = json.loads(raw_v2_bytes.decode("utf-8"))["data"]
        assert v2_raw_data["transport_version"] == 2
        assert set(v2_raw_data["ambiguous_legacy_headers"]) >= {"CustomTrans", "CustomPick"}
        assert v2_raw_data["warnings"]

        # 7b. JSON POST /api/v1/admin/sessions/import-tsv (historical v2)
        st_v2_js, v2_js_pay = _admin_json_request(
            sw_fx.base_url, sw_fx.token, "POST", "/api/v1/admin/sessions/import-tsv",
            {"session_zid": "20261223420002", "tsv_content": hist_v2_tsv},
        )
        assert st_v2_js == 200, (st_v2_js, v2_js_pay)
        v2_js_data = v2_js_pay["data"]
        assert v2_js_data["transport_version"] == 2
        assert set(v2_js_data["ambiguous_legacy_headers"]) >= {"CustomTrans", "CustomPick"}

        # 7c. Raw POST /api/v1/sessions/import-tsv (unversioned historical TSV)
        st_unv, raw_unv_bytes = _admin_raw_request(
            sw_fx.base_url, sw_fx.token, "POST",
            "/api/v1/sessions/import-tsv?session_zid=20261223420003",
            hist_body.encode("utf-8"),
        )
        assert st_unv == 200, (st_unv, raw_unv_bytes[:200])
        unv_data = json.loads(raw_unv_bytes.decode("utf-8"))["data"]
        assert unv_data["transport_version"] is None
        assert set(unv_data["ambiguous_legacy_headers"]) >= {"CustomTrans", "CustomPick"}

        # Cold SQL verification across all three: receiver's swapped mapping was NEVER silently applied!
        for check_zid in ("20261223420001", "20261223420002", "20261223420003"):
            snap = _cold_sql_read_session_snapshot(sw_db_file, check_zid)
            word0 = snap["words"][0]
            assert word0["word_destination"] is None, (check_zid, word0)
            assert word0["selected"] == 0, (check_zid, word0)
            assert word0["extra_fields"].get("CustomTrans") == "house", (check_zid, word0)
            assert word0["extra_fields"].get("CustomPick") == "1", (check_zid, word0)


# =============================================================================
# Step 7.19 Phase 5 Task 5.8 (G7): Reclassified Boundary/Static Controls
# =============================================================================


def test_bcp47_tsv_filename_parser_and_companion_txt_precedence(tmp_path: Path):
    """Step 7.13 Task 1.2: Strict BCP-47 tag validation, bundle filename parsing, and companion .txt precedence."""
    cases = [
        ("20261216120000-hello.en.tsv", "hello", "en"),
        ("20261216120000-hello.de.tsv", "hello", "de"),
        ("20261216120000-hello.und.tsv", "hello", "und"),
        ("20261216120000-text.zh-cn.tsv", "text", "zh-cn"),
        ("20261216120000-ola.pt_br.tsv", "ola", "pt_br"),
        ("20261216120000-text.zh-Hans.tsv", "text", "zh-hans"),
        ("20261216120000-text.sr-Latn.tsv", "text", "sr-latn"),
        ("20261216120000-text.es-419.tsv", "text", "es-419"),
        ("20261216120000-dr.smith.tsv", "dr.smith", ""),
        ("20261216120000-bad.a-.tsv", "bad.a-", ""),
        ("20261216120000-bad.-a.tsv", "bad.-a", ""),
    ]
    for fname, exp_slug, exp_lang in cases:
        slug, lang = desk._parse_tsv_filename_slug_and_language(Path(fname))
        assert (slug, lang) == (exp_slug, exp_lang), f"failed on {fname}"

    assert desk._language_from_tsv_path(Path("20261216120000-dr.smith.tsv")) is None
    assert desk._language_from_tsv_path(Path("20261216120000-text.zh-Hans.tsv")) == "zh-Hans"

    # parse_tsv_to_bundle delegates to unified BCP-47 parser for dotted and regional filenames
    tsv_text = "SentenceSourceIndex\tSentenceSource\tWordSource\n1\tHello.\tHello\n"
    bundle_und = desk.parse_tsv_to_bundle(tsv_text, filename="20261216120000-hello.und.tsv")
    assert bundle_und["session"]["slug"] == "hello"
    assert bundle_und["session"]["source_language"] == "und"

    bundle_pt = desk.parse_tsv_to_bundle(tsv_text, filename="20261216120000-ola.pt_br.tsv")
    assert bundle_pt["session"]["slug"] == "ola"
    assert bundle_pt["session"]["source_language"] == "pt_br"

    bundle_zh = desk.parse_tsv_to_bundle(tsv_text, filename="20261216120000-text.zh-Hans.tsv")
    assert bundle_zh["session"]["slug"] == "text"
    assert bundle_zh["session"]["source_language"] == "zh-hans"

    bundle_dotted = desk.parse_tsv_to_bundle(tsv_text, filename="20261216120000-dr.smith.tsv")
    assert bundle_dotted["session"]["slug"] == "dr.smith"
    assert bundle_dotted["session"]["source_language"] == "en"

    # TsvStorageAdapter.restore_session prefers exact tsv_path.with_suffix(".txt") over earlier sidecars
    res_dir = tmp_path / "results"
    res_dir.mkdir()
    zid = "20261218201000"
    tsv_file = res_dir / f"{zid}-hello.und.tsv"
    tsv_file.write_text(tsv_text, encoding="utf-8")
    (res_dir / f"{zid}-hello.en.txt").write_text("ENGLISH SIDECAR", encoding="utf-8")
    (res_dir / f"{zid}-hello.und.txt").write_text("EXACT SOURCE TEXT", encoding="utf-8")
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict({"settings": {"default_target_language": "en"}})
    tsv_adapter = desk.TsvStorageAdapter(config=cfg, resolved_paths={"results_dir": res_dir})
    restored = tsv_adapter.restore_session(zid, results_dir=res_dir)
    assert restored["slug"] == "hello"
    assert restored["source_language"] == "und"
    assert restored["txt_path"] == res_dir / f"{zid}-hello.und.txt"
    assert restored["source_text"] == "EXACT SOURCE TEXT"

    # When exact .und.txt is absent, prefers <zid>-<slug>.txt over <target_lang>.txt sidecar
    (res_dir / f"{zid}-hello.und.txt").unlink()
    (res_dir / f"{zid}-hello.txt").write_text("SLUG SOURCE TEXT", encoding="utf-8")
    restored_slug_txt = tsv_adapter.restore_session(zid, results_dir=res_dir)
    assert restored_slug_txt["txt_path"] == res_dir / f"{zid}-hello.txt"
    assert restored_slug_txt["source_text"] == "SLUG SOURCE TEXT"


def test_step717_phase1_bundle_contracts_v2_evidence_and_desk_columns(tmp_path: Path):
    """Step 7.17 Phase 1: sparse clears, strict study fields, contraction avail, raw coherence, v2 evidence, aliases."""
    import json

    import kardenwort_bundle_contracts as bc
    import kardenwort_tsv_contracts as tc

    zid = "20261223091001"
    now_iso = "2026-12-23T09:00:00+00:00"
    ex_sents = {1: {"session_zid": zid, "sentence_index": 1, "sentence_source": "Im Haus."}}
    ex_words = [
        {
            "id": 10, "session_zid": zid, "sentence_index": 1, "token_order": 0,
            "quotation": "im", "lemma": "in", "word_destination": "v",
            "selected": 1, "leitner_box": 4,
        },
        {
            "id": 11, "session_zid": zid, "sentence_index": 1, "token_order": 0,
            "quotation": "im", "lemma": "dem", "word_destination": "art",
            "selected": 0, "leitner_box": 2,
        },
    ]

    # 1. Task 1.1a: sparse changed-sentence words enforce uniqueness & shared-quotation consistency
    with pytest.raises(bc.BundleContractError) as dup_exc:
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords=set(),
            session={"zid": zid, "source_raw_text": "Am Haus."},
            sentences=[{"sentence_index": 1, "sentence_source": "Am Haus."}],
            words=[
                {"id": 10, "sentence_index": 1, "token_order": 0, "quotation": "am", "lemma": "in"},
                {"sentence_index": 1, "token_order": 0, "quotation": "am", "lemma": "in"},
            ],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            now_iso=now_iso,
        )
    assert dup_exc.value.error_code == "INVALID_STATE"

    with pytest.raises(bc.BundleContractError) as quot_exc:
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords=set(),
            session={"zid": zid, "source_raw_text": "Am Haus."},
            sentences=[{"sentence_index": 1, "sentence_source": "Am Haus."}],
            words=[
                {"sentence_index": 1, "token_order": 0, "quotation": "q1", "lemma": "an"},
                {"sentence_index": 1, "token_order": 0, "quotation": "q2", "lemma": "dem"},
            ],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            now_iso=now_iso,
        )
    assert quot_exc.value.error_code == "INVALID_STATE"

    # 2. Task 1.1b: strict selected and leitner_box parsers reject malformed non-null values
    for valid_sel, expected_sel in (
        (0, 0), (1, 1), (False, 0), (True, 1), ("0", 0), ("1", 1), ("false", 0), ("TRUE", 1),
    ):
        assert bc.parse_strict_selected(valid_sel, session_zid=zid) == expected_sel
    for bad_sel in ("maybe", "", "2", 2, -1, 1.5, [], {}):
        with pytest.raises(bc.BundleContractError) as sel_exc:
            bc.parse_strict_selected(bad_sel, session_zid=zid)
        assert sel_exc.value.error_code == "INVALID_STATE", bad_sel

    for valid_box, expected_box in ((1, 1), (5, 5), ("3", 3), (" 7 ", 7)):
        assert bc.parse_strict_leitner_box(valid_box, session_zid=zid) == expected_box
    for bad_box in ("bad", "", 0, -5, "-5", True, False, 1.5, "9" * 30):
        with pytest.raises(bc.BundleContractError) as box_exc:
            bc.parse_strict_leitner_box(bad_box, session_zid=zid)
        assert box_exc.value.error_code == "INVALID_STATE", bad_box

    # Sparse new-word insert rejects explicit None for selected/leitner_box
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords=set(),
            session={"zid": zid},
            sentences=None,
            words=[{"sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus", "selected": None}],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            now_iso=now_iso,
        )

    # 3. Task 1.2a: contraction blank-lemma ambiguity evaluated before consumed_ids shrinking
    with pytest.raises(bc.BundleContractError) as shrink_exc:
        bc.plan_sparse_word_merges(
            ex_words,
            [
                {"word_id": 10, "sentence_index": 1, "token_order": 0, "word_destination": "v2"},
                {"sentence_index": 1, "token_order": 0, "word_destination": "hijack"},
            ],
            session_zid=zid,
        )
    assert shrink_exc.value.error_code == "INVALID_STATE"

    ok_updates, ok_inserts = bc.plan_sparse_word_merges(
        ex_words,
        [
            {"word_id": 10, "sentence_index": 1, "token_order": 0, "word_destination": "v2"},
            {"sentence_index": 1, "token_order": 0, "lemma": "dem", "word_destination": "art2"},
        ],
        session_zid=zid,
    )
    assert sorted(u["id"] for u in ok_updates) == [10, 11] and ok_inserts == []

    # 4. Task 1.2d: suffix-repeated multi-sentence source_raw_text passes coherence
    assert bc._is_multi_raw_coherent(
        "He said hello.\nHello.",
        [{"sentence_index": 1, "sentence_source": "He said hello"}, {"sentence_index": 2, "sentence_source": "Hello"}],
    ) is True
    assert bc._is_multi_raw_coherent(
        "Alpha beta.\nGamma delta.",
        [
            {"sentence_index": 0, "sentence_source": "Alpha beta. Gamma delta."},
            {"sentence_index": 1, "sentence_source": "Alpha beta."},
            {"sentence_index": 2, "sentence_source": "Gamma delta."},
        ],
    ) is True
    assert bc._is_multi_raw_coherent(
        "Totally unrelated.",
        [{"sentence_index": 1, "sentence_source": "He said hello"}, {"sentence_index": 2, "sentence_source": "Hello"}],
    ) is False

    # 5. Task 1.3a-c: strict v2 legacy_evidence rejects empty-cell conflict_alias, bad case, unbound role_alias
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource",
        "Quotation", "WordSource", "WordDestination", "Note",
    ]
    rows = [
        ["0", "1", "Das Haus.", "Haus", "Haus", "dom", ""],
        ["1", "1", "Das Haus.", "das", "der", "art", "orig"],
    ]
    plan = tc.build_tsv_header_plan(headers)
    rm = [
        {
            "ordinal": 0, "sentence_index": 1, "token_order": 0,
            "quotation": "Haus", "lemma": "Haus",
            "row_sha256": tc.compute_tsv_row_sha256(rows[0], header_count=len(headers)),
            "word_provenance": None,
        },
        {
            "ordinal": 1, "sentence_index": 1, "token_order": 1,
            "quotation": "das", "lemma": "der",
            "row_sha256": tc.compute_tsv_row_sha256(rows[1], header_count=len(headers)),
            "word_provenance": None,
        },
    ]

    def _v2_with_ev(ev_list: list[dict]) -> str:
        env = {
            "version": 2,
            "headers_sha256": tc.compute_tsv_headers_sha256(plan.clean_headers),
            "row_count": len(rows),
            "session": {
                "slug": "ev-check", "source_language": "de", "target_language": "ru",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            "sentences": [{
                "sentence_index": 1, "sentence_source": "Das Haus.",
                "sentence_destination": None, "sentence_destination2": None,
                "sentence_source_ipa": None, "sentence_source_audio": None,
                "text_provenance": None,
            }],
            "rows": rm,
            "overview_selections": [],
            "legacy_evidence": ev_list,
        }
        return f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env, ensure_ascii=True, separators=(',', ':'))}"

    invalid_evs = [
        ("conflict-padded-target", {
            "ordinal": 0, "key": "NOTE", "value": "INJECTED",
            "target": "  note  ", "kind": "conflict_alias", "row_sha256": rm[0]["row_sha256"],
        }),
        ("conflict-empty-visible-cell", {
            "ordinal": 0, "key": "NOTE", "value": "INJECTED",
            "target": "Note", "kind": "conflict_alias", "row_sha256": rm[0]["row_sha256"],
        }),
        ("conflict-wrong-header-case", {
            "ordinal": 1, "key": "NOTE", "value": "alt",
            "target": "note", "kind": "conflict_alias", "row_sha256": rm[1]["row_sha256"],
        }),
        ("padded-wrong-header-case", {
            "ordinal": 1, "key": " note ", "value": "orig",
            "target": "note", "kind": "padded_header", "row_sha256": rm[1]["row_sha256"],
        }),
        ("role-alias-bogus-target", {
            "ordinal": 0, "key": "lemma", "value": "x",
            "target": "ARBITRARY_BOGUS_TARGET", "kind": "role_alias", "row_sha256": rm[0]["row_sha256"],
        }),
        ("role-alias-wrong-role-target", {
            "ordinal": 0, "key": "lemma", "value": "x",
            "target": "WordDestination", "kind": "role_alias", "row_sha256": rm[0]["row_sha256"],
        }),
    ]
    for label, ev in invalid_evs:
        with pytest.raises(tc.TsvContractError) as ev_exc:
            tc.parse_and_validate_desk_tsv_metadata([_v2_with_ev([ev])], plan, rows, session_zid=zid)
        assert ev_exc.value.error_code == "INVALID_PAYLOAD", label

    valid_parsed = tc.parse_and_validate_desk_tsv_metadata(
        [_v2_with_ev([
            {
                "ordinal": 0, "key": "lemma", "value": "old",
                "target": "lemma", "kind": "role_alias", "row_sha256": rm[0]["row_sha256"],
            },
            {
                "ordinal": 1, "key": "NOTE", "value": "alt",
                "target": "Note", "kind": "conflict_alias", "row_sha256": rm[1]["row_sha256"],
            },
        ])],
        plan,
        rows,
        session_zid=zid,
    )
    assert valid_parsed is not None and len(valid_parsed["legacy_evidence"]) == 2

    # 6. Task 1.3d: _register_unmapped_extra_header prioritizes unpadded keys without bogus padded_header
    base_plan = tc.build_tsv_header_plan(
        ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "WordDestination"]
    )
    proj = tc.classify_stored_extra_fields_for_restore(
        base_plan=base_plan,
        words=[{"lemma": "Haus"}],
        parsed_extras=[{" Note ": "", "note": "important"}],
    )
    assert proj.extra_headers == ("note",)
    assert proj.projected_row_extras[0]["note"] == "important"
    assert all(ev["kind"] != "padded_header" for ev in proj.legacy_evidence)
    assert [(ev["key"], ev["target"], ev["kind"]) for ev in proj.legacy_evidence] == [
        (" Note ", "note", "conflict_alias")
    ]

    # 7. Task 1.3e-f: _ROLE_KEY_ALIASES, _validate_mapping_desk_columns, LHS synonym collision in desk_columns
    assert tc._ROLE_KEY_ALIASES["provenance"] == "word_provenance"
    assert tc._ROLE_KEY_ALIASES["sentence_provenance"] == "text_provenance"
    for dup_map in (
        {"ColA": "provenance", "ColB": "word_provenance"},
        {"ColA": "sentence_provenance", "ColB": "text_provenance"},
        {"ColA": "oxford", "ColB": "classification_oxford"},
    ):
        with pytest.raises(tc.TsvContractError) as map_exc:
            tc._validate_mapping_desk_columns(dup_map)
        assert map_exc.value.error_code == "INVALID_STATE", dup_map

    mapping_path = tmp_path / "alias_collision.ini"
    mapping_path.write_text(
        "[fields]\nQuotation = 1\nWordSource = 2\n[desk_columns]\nLemma = custom_role\nDeck = deck\n",
        encoding="utf-8",
    )
    resolved_headers = desk.resolve_canonical_anki_headers({"anki_mapping_file": mapping_path}, None)
    assert "WordSource" in resolved_headers and "Lemma" not in resolved_headers and "Deck" in resolved_headers
    tc.build_tsv_header_plan(resolved_headers)


def test_step718_v2_legacy_evidence_role_aliases_and_inventory_delimiters(tmp_path: Path):
    """Step 7.18 Task 1.1: v2 conflict_alias explicit_extra_keys, padded_header parity, word_destination, drive RE."""
    import json

    import kardenwort_tsv_contracts as tc
    from scripts import run_quality_gate as rqg

    zid = "20261223150001"
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource",
        "Quotation", "WordSource", "WordDestination", "Note",
    ]
    rows = [
        ["0", "1", "Das Haus.", "Haus", "Haus", "dom", ""],
        ["1", "1", "Das Haus.", "das", "der", "art", "orig"],
    ]
    plan = tc.build_tsv_header_plan(headers)

    def _build_env(explicit_row0: list[str] | None, ev_list: list[dict]) -> str:
        r0: dict = {
            "ordinal": 0, "sentence_index": 1, "token_order": 0,
            "quotation": "Haus", "lemma": "Haus",
            "row_sha256": tc.compute_tsv_row_sha256(rows[0], header_count=len(headers)),
            "word_provenance": None,
        }
        if explicit_row0 is not None:
            r0["explicit_extra_keys"] = explicit_row0
        r1 = {
            "ordinal": 1, "sentence_index": 1, "token_order": 1,
            "quotation": "das", "lemma": "der",
            "row_sha256": tc.compute_tsv_row_sha256(rows[1], header_count=len(headers)),
            "word_provenance": None,
        }
        env = {
            "version": 2,
            "headers_sha256": tc.compute_tsv_headers_sha256(plan.clean_headers),
            "row_count": len(rows),
            "session": {
                "slug": "step718-ev", "source_language": "de", "target_language": "ru",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            "sentences": [{
                "sentence_index": 1, "sentence_source": "Das Haus.",
                "sentence_destination": None, "sentence_destination2": None,
                "sentence_source_ipa": None, "sentence_source_audio": None,
                "text_provenance": None,
            }],
            "rows": [r0, r1],
            "overview_selections": [],
            "legacy_evidence": ev_list,
        }
        return f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env, ensure_ascii=True, separators=(',', ':'))}"

    row0_sha = tc.compute_tsv_row_sha256(rows[0], header_count=len(headers))
    row1_sha = tc.compute_tsv_row_sha256(rows[1], header_count=len(headers))

    # 1. Legitimate empty canonical cell with explicit_extra_keys accepts conflict_alias
    ok_ev = [{
        "ordinal": 0, "key": " Note ", "value": "important",
        "target": "Note", "kind": "conflict_alias", "row_sha256": row0_sha,
    }]
    parsed_ok = tc.parse_and_validate_desk_tsv_metadata([_build_env(["Note"], ok_ev)], plan, rows, session_zid=zid)
    assert parsed_ok is not None and len(parsed_ok["legacy_evidence"]) == 1

    # 2. Forged conflict_alias on empty cell WITHOUT explicit_extra_keys is rejected
    with pytest.raises(tc.TsvContractError) as forged_ca_exc:
        tc.parse_and_validate_desk_tsv_metadata([_build_env(None, ok_ev)], plan, rows, session_zid=zid)
    assert forged_ca_exc.value.error_code == "INVALID_PAYLOAD"

    # 3. Forged padded_header whose value disagrees with visible cell is rejected (both non-empty and empty cells)
    for label, ev in (
        ("padded-tampered-nonempty", {
            "ordinal": 1, "key": " Note ", "value": "TAMPERED",
            "target": "Note", "kind": "padded_header", "row_sha256": row1_sha,
        }),
        ("padded-tampered-empty", {
            "ordinal": 0, "key": " Note ", "value": "TAMPERED",
            "target": "Note", "kind": "padded_header", "row_sha256": row0_sha,
        }),
    ):
        with pytest.raises(tc.TsvContractError) as forged_ph_exc:
            tc.parse_and_validate_desk_tsv_metadata([_build_env(["Note"], [ev])], plan, rows, session_zid=zid)
        assert forged_ph_exc.value.error_code == "INVALID_PAYLOAD", label

    # Matching padded_header value passes
    ok_ph = [{
        "ordinal": 1, "key": " Note ", "value": "orig",
        "target": "Note", "kind": "padded_header", "row_sha256": row1_sha,
    }]
    parsed_ph = tc.parse_and_validate_desk_tsv_metadata([_build_env(None, ok_ph)], plan, rows, session_zid=zid)
    assert parsed_ph is not None and len(parsed_ph["legacy_evidence"]) == 1

    # 4. word_destination role-alias canonicalization and deduplication
    assert tc._ROLE_KEY_ALIASES.get("word_destination") == "word_translation"
    with pytest.raises(tc.TsvContractError) as dup_wd_exc:
        tc._validate_mapping_desk_columns({"ColA": "word_translation", "ColB": "word_destination"})
    assert dup_wd_exc.value.error_code == "INVALID_STATE"

    mp_dup = tmp_path / "wd_dup.ini"
    mp_dup.write_text(
        "[fields]\nQuotation = 1\nWordSource = 2\nWordDestination = 3\n"
        "[desk_columns]\nCustomTrans = word_destination\n",
        encoding="utf-8",
    )
    resolved_dup = desk.resolve_canonical_anki_headers({"anki_mapping_file": mp_dup}, None)
    assert "WordDestination" in resolved_dup and "CustomTrans" not in resolved_dup

    plan_wd = tc.build_tsv_header_plan(
        ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "CustomTrans"],
        role_fields={"word_destination": "CustomTrans"},
    )
    assert plan_wd.col("word_translation") == 5

    # 5. Colon, slash, and underscore embedded-drive, UNC, and POSIX-abs delimiters in quality-gate inventory sanitizer
    for disguised in (
        "tests/unit/test_a.py::test_x[foo:C:\\Users\\foo]",
        "tests/unit/test_a.py::test_x[foo/C:/Users/foo]",
        "tests/unit/test_a.py::test_x[foo:d:/secret]",
        "tests/unit/test_a.py::test_x[foo/Z:\\bar]",
        "tests/unit/test_a.py::test_x[foo_C:\\Users\\foo]",
        "tests/unit/test_a.py::test_x[foo:\\\\server\\share]",
        "tests/unit/test_a.py::test_x[foo/\\\\server\\share\\file]",
        "tests/unit/test_a.py::test_x[foo:/etc/passwd]",
        "tests/unit/test_a.py::test_x[foo:/var/log]",
    ):
        assert rqg._is_forbidden_inventory_string(disguised) is True, disguised
        with pytest.raises(ValueError):
            rqg._validate_inventory_no_private_paths({
                "schema_version": 1,
                "reviewed_revision": "22c6a12",
                "total_collected": 1,
                "populations": {"unit": [disguised]},
                "deselected_by_tier": {"E1": []},
                "item_markers": {disguised: ["unit"]},
            })

    for safe_id in (
        "tests/unit/test_a.py::test_x[foo:bar]",
        "tests/unit/test_a.py::test_x[a1:b/c]",
        "tests/unit/test_a.py::test_x[http://127.0.0.1:8080/api]",
    ):
        assert rqg._is_forbidden_inventory_string(safe_id) is False, safe_id

    # Zero false positives across live reviewed inventory entries
    repo_root = Path(__file__).resolve().parents[2]
    live_inv = json.loads((repo_root / "scripts" / "quality_gate_inventory.json").read_text(encoding="utf-8"))
    rqg._validate_inventory_no_private_paths(live_inv)


def test_step716_phase2_bundle_planner_intent_coherence_extras_and_overview():
    """Step 7.16 Phase 2: Planner checks for intent, anchors, coherence, extras, and 92-col mapping file."""
    import kardenwort_bundle_contracts as bc
    import kardenwort_tsv_contracts as tc

    base_sess = {
        "zid": "20261221101001",
        "slug": "p2-unit",
        "source_language": "de",
        "target_language": "en",
        "text_mode": "multi",
        "source_raw_text": "  Das Haus im Baum.  \n\nDer Hund.",
    }
    ex_sents = {
        1: {"sentence_index": 1, "sentence_source": "  Das Haus im Baum.  ", "sentence_destination": "S1"},
        2: {"sentence_index": 2, "sentence_source": "Der Hund.", "sentence_destination": "S2"},
    }
    ex_words = [
        {
            "id": 1, "session_zid": base_sess["zid"], "sentence_index": 1, "token_order": 3,
            "quotation": "im", "lemma": "in", "word_destination": "in",
            "extra_fields": {"Note": "keep-n", "TextSourceURL": "https://ex.test", "WordSource2": "in2"},
        },
        {
            "id": 2, "session_zid": base_sess["zid"], "sentence_index": 1, "token_order": 3,
            "quotation": "im", "lemma": "dem", "word_destination": "the",
        },
        {
            "id": 3, "session_zid": base_sess["zid"], "sentence_index": 1, "token_order": 8,
            "quotation": "Baum", "lemma": "Baum", "word_destination": "tree",
        },
        {
            "id": 4, "session_zid": base_sess["zid"], "sentence_index": 2, "token_order": 0,
            "quotation": "Hund", "lemma": "Hund", "word_destination": "dog",
        },
    ]

    # 1. Unmarked compatibility write rejects missing sibling, partial contraction, and identity swap
    for bad_words in (
        [ex_words[0], ex_words[1], ex_words[3]],
        [ex_words[0], ex_words[2], ex_words[3]],
        [
            ex_words[0],
            ex_words[1],
            {**ex_words[2], "id": None, "lemma": "Busch", "quotation": "Busch"},
            ex_words[3],
        ],
    ):
        with pytest.raises(bc.BundleContractError) as exc:
            bc.plan_session_bundle_persistence(
                session={"zid": base_sess["zid"]},
                sentences=list(ex_sents.values()),
                words=bad_words,
                save_mode=None,
                insert_only=False,
                existing_session=base_sess,
                existing_sentences_by_idx=ex_sents,
                existing_words=ex_words,
                existing_overview_coords={(1, 3), (2, 0)},
                now_iso="2026-12-21T10:00:00+00:00",
            )
        assert exc.value.error_code == "INVALID_STATE"

    # 2. Explicit empty clear vs blank zero-word sentence vs raw-only drift & whitespace preservation
    empty_plan = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"], "source_raw_text": ""},
        sentences=[],
        words=[],
        save_mode=bc.SAVE_MODE_REPLACE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords={(1, 3), (2, 0)},
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert empty_plan.clear_all_sentences and empty_plan.clear_all_words and empty_plan.clear_all_overview
    assert empty_plan.session_record["source_raw_text"] == ""

    blank_zero_plan = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"], "source_raw_text": ""},
        sentences=[{"sentence_index": 1, "sentence_source": ""}],
        words=[],
        save_mode=bc.SAVE_MODE_REPLACE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords={(1, 3), (2, 0)},
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert len(blank_zero_plan.sentences_to_upsert) == 1
    assert blank_zero_plan.sentences_to_upsert[0]["sentence_source"] == ""
    assert blank_zero_plan.clear_all_words is True
    assert set(blank_zero_plan.overview_coords_to_delete) == {(1, 3), (2, 0)}

    # Unchanged raw formatting preserved when source_raw_text omitted
    keep_raw = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"]},
        sentences=None,
        words=[{"sentence_index": 1, "token_order": 3, "lemma": "in", "extra_fields": {"Note": ""}}],
        save_mode=bc.SAVE_MODE_SPARSE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords={(1, 3), (2, 0)},
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert keep_raw.session_record["source_raw_text"] == base_sess["source_raw_text"]
    assert keep_raw.words_to_update[0]["extra_fields"] == {
        "TextSourceURL": "https://ex.test",
        "WordSource2": "in2",
    }
    assert keep_raw.overview_coords_to_delete == ()

    # Explicit empty WordSource2 preserved in per-key merge
    ws2_keep = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"]},
        sentences=None,
        words=[{"sentence_index": 1, "token_order": 3, "lemma": "in", "extra_fields": {"WordSource2": ""}}],
        save_mode=bc.SAVE_MODE_SPARSE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords=set(),
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert ws2_keep.words_to_update[0]["extra_fields"]["WordSource2"] == ""
    assert ws2_keep.words_to_update[0]["extra_fields"]["Note"] == "keep-n"

    # Padded multi-sentence raw text coherence succeeds; drifting raw text fails
    assert bc.resolve_session_source_raw_text(
        "Alpha beta.\n\nGamma delta.",
        existing_raw_text=None,
        final_sentences=[
            {"sentence_index": 1, "sentence_source": "Alpha beta. Gamma"},
            {"sentence_index": 2, "sentence_source": "beta. Gamma delta."},
        ],
        existing_sentences_by_idx={},
        text_mode="multi",
        has_existing_session=False,
        session_zid="20261221101002",
    ) == "Alpha beta.\n\nGamma delta."
    with pytest.raises(bc.BundleContractError):
        bc.resolve_session_source_raw_text(
            "Alpha beta.\n\nCompletely wrong.",
            existing_raw_text=None,
            final_sentences=[
                {"sentence_index": 1, "sentence_source": "Alpha beta. Gamma"},
                {"sentence_index": 2, "sentence_source": "beta. Gamma delta."},
            ],
            existing_sentences_by_idx={},
            text_mode="multi",
            has_existing_session=False,
            session_zid="20261221101002",
        )

    # 3. Sparse changed sentence rejects omitted words or partial words; clears old sentence when complete
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            session={"zid": base_sess["zid"]},
            sentences=[{"sentence_index": 1, "sentence_source": "Ein Auto."}],
            words=[{"sentence_index": 2, "token_order": 0, "lemma": "Hund", "word_destination": "dog-2"}],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            existing_session=base_sess,
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords={(1, 3), (2, 0)},
            now_iso="2026-12-21T10:00:00+00:00",
        )
    sp_replace_s1 = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"]},
        sentences=[{"sentence_index": 1, "sentence_source": "Ein Auto."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Auto", "lemma": "Auto"}],
        save_mode=bc.SAVE_MODE_SPARSE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords={(1, 3), (2, 0)},
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert sp_replace_s1.changed_sentence_word_clears == (1,)
    assert sp_replace_s1.overview_coords_to_delete == ((1, 3),)

    # 4. Row id / word_id conflict & padded owner/id header plan checks on real 92-col mapping
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            session={"zid": base_sess["zid"]},
            sentences=None,
            words=[{"id": 1, "word_id": 2, "sentence_index": 1, "token_order": 3, "lemma": "in"}],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            existing_session=base_sess,
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords=set(),
            now_iso="2026-12-21T10:00:00+00:00",
        )
    mapping_path = Path(__file__).resolve().parents[2] / "anki-mapping.ini"
    real_mapping = desk.load_anki_mapping(mapping_path)
    real_headers = list(real_mapping["fields"])
    real_roles = desk.get_role_fields(real_mapping, real_headers)
    real_plan = tc.build_tsv_header_plan(real_headers, role_fields=real_roles)
    assert len(real_plan.clean_headers) == 92
    padded_plan = tc.build_tsv_header_plan([" SessionZid ", " word_id ", "TokenOrder", "WordSource"])
    assert padded_plan.col("session_zid") == 0 and 0 in padded_plan.consumed_indices
    assert padded_plan.col("word_id") == 1 and 1 in padded_plan.consumed_indices
    for bad_hdr in (["id", "word_id", "WordSource"], ["pos", "WordSourcePOS", "WordSource"]):
        with pytest.raises(tc.TsvContractError):
            tc.build_tsv_header_plan(bad_hdr)


def test_step720_phase1_tombstone_v3_symmetry_download_tx_path_containment_and_edges(tmp_path: Path, monkeypatch):
    """Step 7.20 Phase 1 Tasks 1.1-1.5: B1-B4 regressions plus all bounded backend/controller edge cases."""
    import sqlite3
    import threading
    import urllib.error
    import urllib.request
    import kardenwort_controller as ctrl
    import kardenwort_tsv_contracts as tc

    def _raw_http(
        base_url: str,
        token: str,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = {"X-API-Token": token}
        if extra_headers:
            hdrs.update(extra_headers)
        req = urllib.request.Request(f"{base_url}{path}", data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()

    with _AdminControllerFixture(tmp_path / "step720_p1", token="step720-p1-tok") as fx:
        db = fx.env["db"]
        adapter = fx.env["adapter"]
        db_file = fx.env["resolved_paths"]["sqlite_db_path"]

        # 1. Task 1.1 (B1): Deselected Overview tombstone (selected=0) neither resurrects nor causes false diff
        z_tomb = "20261225100001"
        z_rec = "20261225100002"
        z_rt = "20261225100003"
        db.save_session_bundle(
            session={
                "zid": z_tomb, "slug": "tombstone", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            sentences=[{
                "session_zid": z_tomb, "sentence_index": 1,
                "sentence_source": "Das Haus.", "sentence_destination": "The house.",
            }],
            words=[
                {
                    "session_zid": z_tomb, "sentence_index": 1, "token_order": 0,
                    "quotation": "Das", "lemma": "der", "word_destination": "the", "selected": 0, "leitner_box": 1,
                },
                {
                    "session_zid": z_tomb, "sentence_index": 1, "token_order": 1,
                    "quotation": "Haus", "lemma": "Haus", "word_destination": "house", "selected": 0, "leitner_box": 1,
                },
            ],
        )
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO overview_selections (session_zid, sentence_index, token_order, selected) "
                "VALUES (?, 1, 0, 0), (?, 1, 1, 1);",
                (z_tomb, z_tomb),
            )
        rec_info = desk.recover_session_from_verified_source(
            db_file, source_zid=z_tomb, target_zid=z_rec
        )
        assert rec_info["recovered_zid"] == z_rec and rec_info["overview_selections"] == 1
        with db.get_connection(read_only=True) as ro_conn:
            rec_ov_rows = ro_conn.execute(
                "SELECT sentence_index, token_order, selected FROM overview_selections "
                "WHERE session_zid = ? ORDER BY sentence_index, token_order;",
                (z_rec,),
            ).fetchall()
        assert [(int(r[0]), int(r[1]), int(r[2])) for r in rec_ov_rows] == [(1, 1, 1)]

        st_dl, hdr_dl, raw_dl = _raw_http(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_tomb}/tsv")
        assert st_dl == 200
        # Task 1.5: CORS Access-Control-Expose-Headers includes download metadata headers
        expose_hdr = hdr_dl.get("access-control-expose-headers", "")
        for exp_h in ("X-Desk-TSV-Row-Count", "Content-Disposition", "X-Kardenwort-Restore-Warnings"):
            assert exp_h in expose_hdr

        st_rt, _, _ = _raw_http(
            fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={z_rt}", body=raw_dl
        )
        assert st_rt == 200
        cmp_rt = desk.compare_historical_sessions_readonly(db_file, z_tomb, z_rt)
        assert cmp_rt["comparable"] is True and cmp_rt["identical"] is True
        assert cmp_rt["overview_selection_diffs"] == {"missing_in_imported": [], "additional_in_imported": []}

        # Missing overview_selections table in legacy SQLite DB is handled cleanly by _read_session_for_comparison
        legacy_db_path = tmp_path / "no_ov_table.db"
        legacy_db = KardenwortDB(db_path=legacy_db_path, read_only=False)
        legacy_db.run_migrations()
        legacy_db.save_session_bundle(
            session={
                "zid": "20261225100009", "slug": "no-ov", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            sentences=[{"session_zid": "20261225100009", "sentence_index": 1, "sentence_source": "Das Haus."}],
            words=[{
                "session_zid": "20261225100009", "sentence_index": 1, "token_order": 0,
                "quotation": "Haus", "lemma": "Haus", "word_destination": "house",
            }],
        )
        with sqlite3.connect(str(legacy_db_path)) as raw_conn:
            raw_conn.execute("DROP TABLE IF EXISTS overview_selection_members;")
            raw_conn.execute("DROP TABLE overview_selections;")
            raw_conn.execute(
                "DELETE FROM _migrations WHERE filename IN ("
                "'20260907042302_overview_selections.sql', "
                "'20261128160500_overview_selections_sentence_index.sql', "
                "'20261226172703_overview_selection_members.sql');"
            )
            raw_conn.commit()
        with legacy_db.get_connection(read_only=True) as ro_leg:
            leg_b, leg_ov = desk._read_session_for_comparison(legacy_db, ro_leg, "20261225100009")
        assert leg_b is not None and leg_ov == []

        # 2. Task 1.2 (B2): Stored sentence [Translation Error] fails fast 500 on download; crafted v3 fails 400
        for z_err, bad_col, bad_val in (
            ("20261225100010", "sentence_destination", "[Translation Error: timeout]"),
            ("20261225100011", "sentence_destination2", "[FAILED]"),
        ):
            db.save_session_bundle(
                session={
                    "zid": z_err, "slug": "sent-err", "source_language": "de", "target_language": "en",
                    "text_mode": "single", "source_raw_text": "Das Haus.",
                },
                sentences=[{"session_zid": z_err, "sentence_index": 1, "sentence_source": "Das Haus."}],
                words=[{
                    "session_zid": z_err, "sentence_index": 1, "token_order": 0,
                    "quotation": "Haus", "lemma": "Haus", "word_destination": "house",
                }],
            )
            with db.get_connection() as conn:
                conn.execute(f"UPDATE sentences SET {bad_col} = ? WHERE session_zid = ?;", (bad_val, z_err))
            st_e, _, body_e = _raw_http(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_err}/tsv")
            assert st_e == 500 and json.loads(body_e.decode("utf-8"))["error_code"] == "INVALID_STATE"

        # Crafted v3 import carrying [Translation Error: injected] with matching visible cell & checksums -> HTTP 400
        dl_comments, dl_headers, dl_rows = tc.parse_logical_tsv_stream(raw_dl.decode("utf-8"))
        dl_meta_line = tc.extract_desk_tsv_metadata_line(dl_comments)
        assert dl_meta_line is not None
        crafted_meta = json.loads(dl_meta_line[len(tc.DESK_TSV_META_PREFIX):].strip())
        sd_idx = dl_headers.index("SentenceDestination")
        crafted_rows = [list(r) for r in dl_rows]
        for idx, r in enumerate(crafted_rows):
            r[sd_idx] = "[Translation Error: injected]"
            crafted_meta["rows"][idx]["row_sha256"] = tc.compute_tsv_row_sha256(r, header_count=len(dl_headers))
        crafted_meta["sentences"][0]["sentence_destination"] = "[Translation Error: injected]"
        crafted_meta["facts_sha256"] = tc.compute_v3_facts_sha256(
            crafted_meta["headers_sha256"],
            crafted_meta["header_bindings"],
            crafted_meta["rows"],
            crafted_meta["word_facts"],
        )
        crafted_bytes = tc.serialize_logical_tsv(
            [f"{tc.DESK_TSV_META_PREFIX} {json.dumps(crafted_meta, ensure_ascii=True, separators=(',', ':'))}"],
            dl_headers,
            crafted_rows,
        ).encode("utf-8")
        st_cr, _, body_cr = _raw_http(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv?session_zid=20261225100012", body=crafted_bytes
        )
        assert st_cr == 400 and json.loads(body_cr.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"
        assert db.get_session_bundle("20261225100012") is None

        # 3. Task 1.3 (B3): Exactly ONE get_connection per TSV download + zero torn slug under concurrent mutation
        z_conc = "20261225100020"
        db.save_session_bundle(
            session={
                "zid": z_conc, "slug": "rev1-slug", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            sentences=[{
                "session_zid": z_conc, "sentence_index": 1,
                "sentence_source": "Das Haus.", "sentence_destination": "The house.",
            }],
            words=[{
                "session_zid": z_conc, "sentence_index": 1, "token_order": 0,
                "quotation": "Haus", "lemma": "Haus", "word_destination": "house",
            }],
        )
        entered_tx = threading.Event()
        release_tx = threading.Event()
        orig_get_conn = KardenwortDB.get_connection
        orig_get_ov = SqliteStorageAdapter.get_overview_selection_coords

        def _gated_ov(self, session_zid, *args, **kwargs):
            if session_zid == z_conc:
                entered_tx.set()
                release_tx.wait(timeout=10.0)
            return orig_get_ov(self, session_zid, *args, **kwargs)

        req_get_conn_calls = 0
        dl_active = threading.Event()

        def _track_get_conn(self, *args, **kwargs):
            nonlocal req_get_conn_calls
            if dl_active.is_set() and kwargs.get("read_only", False) and Path(self.db_path) == Path(db_file):
                req_get_conn_calls += 1
            return orig_get_conn(self, *args, **kwargs)

        conc_res: dict[str, Any] = {}
        KardenwortDB.get_connection = _track_get_conn
        SqliteStorageAdapter.get_overview_selection_coords = _gated_ov
        try:
            def _do_dl() -> None:
                dl_active.set()
                conc_res["res"] = _raw_http(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_conc}/tsv")
                dl_active.clear()

            t_conc = threading.Thread(target=_do_dl)
            t_conc.start()
            assert entered_tx.wait(timeout=10.0)
            with orig_get_conn(db) as wconn:
                wconn.execute(
                    "UPDATE sessions SET slug = 'rev2-slug', source_language = 'fr' WHERE zid = ?;",
                    (z_conc,),
                )
            release_tx.set()
            t_conc.join(timeout=15.0)
        finally:
            KardenwortDB.get_connection = orig_get_conn
            SqliteStorageAdapter.get_overview_selection_coords = orig_get_ov

        st_cc, hdr_cc, body_cc = conc_res["res"]
        assert st_cc == 200
        assert req_get_conn_calls == 1, f"Expected exactly 1 read-only get_connection, got {req_get_conn_calls}"
        cc_meta = json.loads(body_cc.decode("utf-8").splitlines()[0][len(tc.DESK_TSV_META_PREFIX):].strip())
        assert cc_meta["session"]["slug"] == "rev1-slug"
        assert cc_meta["session"]["source_language"] == "de"
        cd_hdr = hdr_cc.get("content-disposition", "")
        assert "rev1-slug" in cd_hdr and ".de.tsv" in cd_hdr
        assert "rev2-slug" not in cd_hdr

        # 4. Task 1.4 (B4): HTTP admission rejects traversal/drive-root/non-string ZID/slug/language -> 400
        for bad_imp_path, bad_body in (
            ("/api/v1/sessions/import-tsv?session_zid=../../escaped_zid", raw_dl),
            ("/api/v1/sessions/import-tsv?session_zid=C:\\Temp\\pwn", raw_dl),
            ("/api/v1/sessions/import-tsv?session_zid=bad.zid", raw_dl),
            ("/api/v1/sessions/import-tsv?session_zid=20261225100030&slug=a/../../../escaped", raw_dl),
            ("/api/v1/sessions/import-tsv?session_zid=20261225100031&language=../de", raw_dl),
        ):
            st_bi, _, b_bi = _raw_http(fx.base_url, fx.token, "POST", bad_imp_path, body=bad_body)
            assert st_bi == 400 and json.loads(b_bi.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD", bad_imp_path

        for bad_proj_payload in (
            {"title": "T", "slug": 123},
            {"title": "T", "slug": True},
            {"title": "T", "slug": "../../escaped"},
            {"title": "T", "slug": "a/b"},
            {"title": "T", "slug": "C:\\Temp\\pwn"},
            {"title": "T", "slug": "has space"},
        ):
            st_p, _, b_p = _raw_http(
                fx.base_url, fx.token, "POST", "/api/v1/admin/projects",
                body=json.dumps(bad_proj_payload).encode("utf-8"),
                extra_headers={"Content-Type": "application/json"},
            )
            assert st_p == 400 and json.loads(b_p.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD", bad_proj_payload

        ok_pid = db.create_project(title="Safe Project", slug="safe-project")
        for bad_upd_slug in (123, "../../escaped", "a/b", "", "   "):
            st_pu, _, b_pu = _raw_http(
                fx.base_url, fx.token, "POST", "/api/v1/admin/projects/update",
                body=json.dumps({"project_id": ok_pid, "slug": bad_upd_slug}).encode("utf-8"),
                extra_headers={"Content-Type": "application/json"},
            )
            assert st_pu == 400 and json.loads(b_pu.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD", bad_upd_slug

        # Defense-in-depth containment against pre-existing poisoned DB rows in export_favorites & aggregate_project
        fav_dir = fx.env["resolved_paths"]["favorites_output_dir"]
        for poisoned_zid, poisoned_slug in (
            ("../../escaped_zid", "ok"),
            ("20261225100040", "a/../../../escaped_slug"),
            ("C:\\Temp\\pwn", "ok"),
        ):
            with db.get_connection() as conn:
                conn.execute(
                    "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text, "
                    "created_at, updated_at) VALUES (?, ?, 'de', 'en', 'single', 'Das Haus.', "
                    "'2026-12-25T10:00:00+00:00', '2026-12-25T10:00:00+00:00');",
                    (poisoned_zid, poisoned_slug),
                )
                conn.execute(
                    "INSERT INTO sentences (session_zid, sentence_index, sentence_source) VALUES (?, 1, 'Das Haus.');",
                    (poisoned_zid,),
                )
                conn.execute(
                    "INSERT INTO words (session_zid, sentence_index, token_order, quotation, lemma, selected) "
                    "VALUES (?, 1, 0, 'Haus', 'Haus', 1);",
                    (poisoned_zid,),
                )
            for save_fav in (True, False):
                with pytest.raises(StructuredError) as ef_exc:
                    adapter.export_favorites(
                        poisoned_zid, language="de", save_to_favorites_override=save_fav, send_to_anki_override=False
                    )
                assert ef_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert not (fav_dir.parent / "escaped_zid.de.tsv").exists()
        assert not (fav_dir.parent / "escaped_slug.de.tsv").exists()

        poisoned_pid = db.create_project(title="Will Poison", slug="will-poison")
        with db.get_connection() as conn:
            conn.execute("UPDATE projects SET slug = 'a/../../../escaped_proj' WHERE id = ?;", (poisoned_pid,))
        with pytest.raises(StructuredError) as ap_exc:
            aggregate_project_materials(
                poisoned_pid, config=fx.env["config"], resolved_paths=fx.env["resolved_paths"], language="de"
            )
        assert ap_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert not (fav_dir.parent / "escaped_proj.de.tsv").exists()

        # 5. Task 1.5: LeitnerBox=0 -> HTTP 400 (never 500) & mixed-case Content-Type: Application/JSON -> HTTP 200
        box0_tsv = (
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tLeitnerBox\n"
            "0\t1\tDas Haus.\tHaus\tHaus\t0\n"
        ).encode("utf-8")
        st_b0, _, b_b0 = _raw_http(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv?session_zid=20261225100050", body=box0_tsv
        )
        assert st_b0 == 400 and json.loads(b_b0.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"
        assert db.get_session_bundle("20261225100050") is None

        z_ct = "20261225100051"
        st_ct, _, b_ct = _raw_http(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv",
            body=json.dumps({"session_zid": z_ct, "tsv_content": raw_dl.decode("utf-8")}).encode("utf-8"),
            extra_headers={"Content-Type": "Application/JSON; charset=utf-8"},
        )
        assert st_ct == 200 and json.loads(b_ct.decode("utf-8"))["data"]["session_zid"] == z_ct

    # 6. Task 1.5: Mixed-case [desk_columns] CustomPos = POS restores populated values & passes v3 download
    mc_map = (
        "[fields]\nTokenOrder\nSentenceSourceIndex\nSentenceSource\nQuotation\n"
        "WordSource\nWordDestination\nCustomPos\n"
        "[desk_columns]\nCustomPos = POS\n"
    )
    with _AdminControllerFixture(tmp_path / "step720_mc_pos", token="mc-pos-tok", mapping_text=mc_map) as fx_mc:
        z_mc = "20261225100060"
        fx_mc.env["db"].save_session_bundle(
            session={
                "zid": z_mc, "slug": "mc-pos", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            sentences=[{"session_zid": z_mc, "sentence_index": 1, "sentence_source": "Das Haus."}],
            words=[{
                "session_zid": z_mc, "sentence_index": 1, "token_order": 0,
                "quotation": "Haus", "lemma": "Haus", "pos": "NOUN", "word_destination": "house",
            }],
        )
        mc_rest = fx_mc.env["adapter"].restore_session(z_mc)
        assert mc_rest["data_rows"][0][mc_rest["headers"].index("CustomPos")] == "NOUN"
        st_mc, _, b_mc = _raw_http(fx_mc.base_url, fx_mc.token, "GET", f"/api/v1/sessions/{z_mc}/tsv")
        assert st_mc == 200

        # 7. Task 1.5: TsvStorageAdapter.restore_session restores v3 without .txt & despite malformed anki-mapping.ini
        flat_dir = tmp_path / "step720_flat_v3"
        flat_res = flat_dir / "results"
        flat_res.mkdir(parents=True)
        bad_ini = flat_dir / "broken-anki-mapping.ini"
        bad_ini.write_text("[fields\nbroken_section_header\n", encoding="utf-8")
        (flat_res / f"{z_mc}-mc-pos.de.tsv").write_bytes(b_mc)
        flat_adapter = TsvStorageAdapter(
            config=None,
            resolved_paths={"base_dir": flat_dir, "results_dir": flat_res, "anki_mapping_file": bad_ini},
        )
        flat_rest = flat_adapter.restore_session(z_mc)
        assert flat_rest["transport_version"] == 3
        assert flat_rest["source_text"] == "Das Haus."
        assert len(flat_rest["data_rows"]) == 1

    # 8. Task 1.5: Thread-safe generate_unique_zid, _reword_failure base_dir redaction, multi-sentence row_provenances
    barrier = threading.Barrier(8)
    emitted_zids: list[str] = []
    emit_lock = threading.Lock()

    def _zid_worker() -> None:
        barrier.wait(timeout=5.0)
        local = [desk.generate_unique_zid() for _ in range(25)]
        with emit_lock:
            emitted_zids.extend(local)

    threads = [threading.Thread(target=_zid_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
    assert len(emitted_zids) == 200 and len(set(emitted_zids)) == 200

    sec_dir = tmp_path / "reword_base_dir_sec"
    sec_dir.mkdir()
    (sec_dir / "local-secrets.ini").write_text("[translation]\napi_key = SUPER_SECRET_KEY_720\n", encoding="utf-8")
    sec_cfg = configparser.ConfigParser()
    sec_cfg["secrets"] = {"secrets_file": "local-secrets.ini"}
    monkeypatch.delenv("KARDENWORT_HOME", raising=False)
    monkeypatch.delenv("KARDENWORT_SECRETS_FILE", raising=False)
    rw_err = ctrl._reword_failure(
        RuntimeError("Provider leaked SUPER_SECRET_KEY_720 in error body"),
        sec_cfg,
        [],
        "Das Haus.",
        "trace-720",
        base_dir=sec_dir,
    )
    assert "SUPER_SECRET_KEY_720" not in str(rw_err)

    ms_restored = {
        "words": [
            {"sentence_index": 1, "token_order": 0, "word_provenance": "live:google"},
            {"sentence_index": 2, "token_order": 0, "word_provenance": "live:deepl"},
            {"sentence_index": 2, "token_order": 1, "word_provenance": "live:argos"},
        ]
    }
    ms_provs = ctrl._build_sqlite_fallback_row_provenances(ms_restored)
    assert ms_provs["1:0"] == "live:google"
    assert ms_provs["2:0"] == "live:deepl"
    assert "0" not in ms_provs and 0 not in ms_provs
    assert ms_provs["2:1"] == "live:argos" and ms_provs["1"] == "live:argos" and ms_provs[1] == "live:argos"
    ms_headers = ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "WordDestination"]
    ms_rows = [
        ["0", "1", "S1.", "Haus", "Haus", "house"],
        ["0", "2", "S2.", "Baum", "Baum", "tree"],
        ["1", "2", "S2.", "Hund", "Hund", "dog"],
    ]
    ms_dict = desk.format_update_rows_dict(ms_rows, ms_headers, {}, row_provenances=ms_provs)
    assert ms_dict[0]["provenance"] == "live:google"
    assert ms_dict[1]["provenance"] == "live:deepl"
    assert ms_dict[2]["provenance"] == "live:argos"


def test_step721_phase1_v1_v2_filename_paths_autoslug_and_dos_stems(tmp_path: Path):
    """Step 7.21 Phase 1 (Items 1-3): v1/v2 & filename path guards, auto-slug cap/export, and DOS stems."""
    import urllib.error
    import urllib.parse
    import urllib.request
    import kardenwort_bundle_contracts as bc
    import kardenwort_tsv_contracts as tc
    from kardenwort_db import QuerySecurityError

    def _raw_http(
        base_url: str,
        token: str,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = {"X-API-Token": token}
        if extra_headers:
            hdrs.update(extra_headers)
        req = urllib.request.Request(f"{base_url}{path}", data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "Quotation",
        "WordSource",
        "WordDestination",
    ]
    rows = [["0", "1", "Das Haus.", "Haus", "Haus", "house"]]
    minimal_tsv = ("\t".join(headers) + "\n" + "\t".join(rows[0]) + "\n").encode("utf-8")
    hdr_sha = tc.compute_tsv_headers_sha256(headers)
    row_sha = tc.compute_tsv_row_sha256(rows[0], header_count=len(headers))

    def _build_versioned_tsv(version: int, slug_val: str, lang_val: str) -> bytes:
        env = {
            "version": version,
            "headers_sha256": hdr_sha,
            "row_count": 1,
            "session": {
                "slug": slug_val,
                "source_language": lang_val,
                "target_language": "en",
                "text_mode": "single",
                "source_raw_text": "Das Haus.",
            },
            "sentences": [
                {
                    "sentence_index": 1,
                    "sentence_source": "Das Haus.",
                    "sentence_destination": None,
                    "sentence_destination2": None,
                    "sentence_source_ipa": None,
                    "sentence_source_audio": None,
                    "text_provenance": None,
                }
            ],
            "rows": [
                {
                    "ordinal": 0,
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Haus",
                    "lemma": "Haus",
                    "row_sha256": row_sha,
                    "word_provenance": None,
                }
            ],
        }
        if version == 2:
            env["overview_selections"] = []
        meta_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env, ensure_ascii=True, separators=(',', ':'))}\n"
        return meta_line.encode("utf-8") + minimal_tsv

    with _AdminControllerFixture(tmp_path / "step721_p1", token="step721-p1-tok") as fx:
        db = fx.env["db"]
        fav_dir = fx.env["resolved_paths"]["favorites_output_dir"]

        # 1. Item 1: Crafted v1/v2 metadata with unsafe slug/source_language fails HTTP 400 and persists 0 rows
        for ver, zid_bad, slug_val, lang_val in (
            (1, "20261225141001", "../../v1_escaped", "de"),
            (1, "20261225141002", "ok", "../de"),
            (2, "20261225141003", "../../v2_escaped", "de"),
            (2, "20261225141004", "ok", "LPT9"),
        ):
            payload = _build_versioned_tsv(ver, slug_val, lang_val)
            st, _, raw = _raw_http(
                fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={zid_bad}", body=payload
            )
            assert st == 400 and json.loads(raw.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"
            assert db.get_session_bundle(zid_bad) is None

        # 2. Item 1: Unsafe filename-derived slugs/langs fail fast without explicit safe override
        for bad_fname, zid_check in (
            ("20261225141011-bad..slug.en.tsv", "20261225141011"),
            ("20261225141012-hello world.en.tsv", "20261225141012"),
            ("20261225141013-CON.en.tsv", "20261225141013"),
            ("20261225141014-ok.con.tsv", "20261225141014"),
        ):
            with pytest.raises(StructuredError) as fn_exc:
                desk.parse_tsv_to_bundle(minimal_tsv.decode("utf-8"), filename=bad_fname, allow_path=False)
            assert fn_exc.value.error_code == ErrorCode.INVALID_PAYLOAD, bad_fname

            q = urllib.parse.urlencode({"filename": bad_fname})
            st, _, raw = _raw_http(
                fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?{q}", body=minimal_tsv
            )
            assert st == 400 and json.loads(raw.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD", bad_fname
            assert db.get_session_bundle(zid_check) is None

        # 3. Item 1 compatibility controls: valid legacy dotted/BCP-47 filenames & explicit safe slug override
        default_lang = fx.env["config"].get("settings", "default_language", fallback="en")
        for ok_fname, exp_zid, exp_slug, exp_lang, extra_qs in (
            ("20261225141021-dr.smith.tsv", "20261225141021", "dr.smith", default_lang, {}),
            ("20261225141022-text.zh-Hans.tsv", "20261225141022", "text", "zh-hans", {}),
            ("20261225141023-ola.pt_br.tsv", "20261225141023", "ola", "pt_br", {}),
            ("20261225141024-hello.und.tsv", "20261225141024", "hello", "und", {}),
            ("20261225141025-hello world.en.tsv", "20261225141025", "clean-name", "en", {"slug": "clean-name"}),
        ):
            params = {"filename": ok_fname, **extra_qs}
            q = urllib.parse.urlencode(params)
            st, _, raw = _raw_http(
                fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?{q}", body=minimal_tsv
            )
            assert st == 200, (ok_fname, st, raw[:200])
            b = db.get_session_bundle(exp_zid)
            assert b is not None
            assert b["session"]["slug"] == exp_slug
            assert b["session"]["source_language"] == exp_lang

        # 4. Item 1 (Owner Option 1): HTTP GET /tsv still streams historical Unicode/quoted slugs with sanitized
        # Content-Disposition, while v3 re-import and disk-writing export_favorites still fail fast on unsafe slugs
        z_hist_q = "20261225141031"
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO sessions (zid, slug, source_language, target_language, text_mode, source_raw_text, "
                "created_at, updated_at) VALUES (?, ?, 'de', 'en', 'single', 'Das Haus.', "
                "'2026-12-25T14:00:00+00:00', '2026-12-25T14:00:00+00:00');",
                (z_hist_q, 'привет"мир'),
            )
            conn.execute(
                "INSERT INTO sentences (session_zid, sentence_index, sentence_source) VALUES (?, 1, 'Das Haus.');",
                (z_hist_q,),
            )
            conn.execute(
                "INSERT INTO words (session_zid, sentence_index, token_order, quotation, lemma, selected) "
                "VALUES (?, 1, 0, 'Haus', 'Haus', 1);",
                (z_hist_q,),
            )
        st_q, hdr_q, raw_q = _raw_http(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_hist_q}/tsv")
        assert st_q == 200 and "filename*=UTF-8''" in hdr_q.get("content-disposition", "")
        st_q_re, _, raw_q_re = _raw_http(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv?session_zid=20261225141032", body=raw_q
        )
        assert st_q_re == 400 and json.loads(raw_q_re.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"
        with pytest.raises(StructuredError) as q_fav_exc:
            fx.env["adapter"].export_favorites(
                z_hist_q, language="de", save_to_favorites_override=True, send_to_anki_override=False
            )
        assert q_fav_exc.value.error_code == ErrorCode.INVALID_PAYLOAD

        # 5. Item 2: 260-char, trailing-separator, and reserved-stem titles auto-slug safely & export cleanly
        z_exp = "20261225141040"
        db.save_session_bundle(
            session={
                "zid": z_exp, "slug": "exp-member", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            sentences=[{"session_zid": z_exp, "sentence_index": 1, "sentence_source": "Das Haus."}],
            words=[{
                "session_zid": z_exp, "sentence_index": 1, "token_order": 0,
                "quotation": "Haus", "lemma": "Haus", "word_destination": "house", "selected": 1,
            }],
        )

        long_pid = db.create_project(title="a" * 260, slug=None)
        long_proj = db.get_project(long_pid)
        assert long_proj is not None
        assert len(long_proj["slug"]) == bc.MAX_PATH_COMPONENT_CHARS
        assert bc.is_safe_path_component(long_proj["slug"])
        assert db.link_session_to_project(long_pid, z_exp) is True
        long_agg = aggregate_project_materials(
            long_pid, config=fx.env["config"], resolved_paths=fx.env["resolved_paths"], language="de"
        )
        long_tsv = Path(long_agg["tsv_path"])
        assert long_tsv.is_file() and long_tsv.resolve().is_relative_to(fav_dir.resolve())

        sep_pid = db.create_project(title=("b" * 127) + " trailing words", slug=None)
        sep_proj = db.get_project(sep_pid)
        assert sep_proj is not None and sep_proj["slug"] == "b" * 127

        for reserved_title in ("CON", "COM1", "nul", "LPT9", "!!!"):
            r_pid = db.create_project(title=reserved_title, slug=None)
            r_proj = db.get_project(r_pid)
            assert r_proj is not None and r_proj["slug"] == "project", reserved_title
            assert db.link_session_to_project(r_pid, z_exp) is True
            r_agg = aggregate_project_materials(
                r_pid, config=fx.env["config"], resolved_paths=fx.env["resolved_paths"], language="de"
            )
            r_tsv = Path(r_agg["tsv_path"])
            assert r_tsv.is_file() and r_tsv.resolve().is_relative_to(fav_dir.resolve())

        # Explicit unsafe/reserved/oversized project slugs still fail fast with HTTP 400 INVALID_PAYLOAD
        for bad_slug in ("CON", "PRN", "COM1.txt", "LPT9", "a" * (bc.MAX_PATH_COMPONENT_CHARS + 1)):
            st_cp, _, raw_cp = _raw_http(
                fx.base_url, fx.token, "POST", "/api/v1/admin/projects",
                body=json.dumps({"title": "Explicit Bad", "slug": bad_slug}).encode("utf-8"),
                extra_headers={"Content-Type": "application/json"},
            )
            assert st_cp == 400 and json.loads(raw_cp.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD", bad_slug
            st_up, _, raw_up = _raw_http(
                fx.base_url, fx.token, "POST", "/api/v1/admin/projects/update",
                body=json.dumps({"project_id": long_pid, "slug": bad_slug}).encode("utf-8"),
                extra_headers={"Content-Type": "application/json"},
            )
            assert st_up == 400 and json.loads(raw_up.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD", bad_slug

        # 6. Item 3: Windows reserved DOS stems rejected across HTTP import & SQLite persistence; safe names pass
        for bad_imp_qs in (
            "session_zid=CON",
            "session_zid=nul",
            "session_zid=COM1",
            "session_zid=20261225141051&slug=PRN",
            "session_zid=20261225141052&slug=COM1.txt",
            "session_zid=20261225141053&language=LPT9",
        ):
            st_bi, _, raw_bi = _raw_http(
                fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?{bad_imp_qs}", body=minimal_tsv
            )
            assert st_bi == 400 and json.loads(raw_bi.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD", bad_imp_qs

        with pytest.raises(QuerySecurityError) as db_zid_exc:
            db.save_session_bundle(
                session={"zid": "CON", "slug": "ok", "source_language": "de", "source_raw_text": "Das Haus."},
                sentences=[{"session_zid": "CON", "sentence_index": 1, "sentence_source": "Das Haus."}],
                words=[{
                    "session_zid": "CON",
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Haus",
                    "lemma": "Haus",
                }],
            )
        assert db_zid_exc.value.error_code == "INVALID_STATE"
        assert db.get_session_bundle("CON") is None

        # Non-reserved identifiers remain accepted end-to-end
        st_ok, _, _ = _raw_http(
            fx.base_url, fx.token, "POST",
            "/api/v1/sessions/import-tsv?session_zid=20261225-con&slug=console&language=de",
            body=minimal_tsv,
        )
        assert st_ok == 200
        ok_bundle = db.get_session_bundle("20261225-con")
        assert ok_bundle is not None and ok_bundle["session"]["slug"] == "console"


def test_step722_phase3_f2_f3_f7_working_files_canonical_lock_and_transfer_protection(tmp_path: Path) -> None:
    """Step 7.22 Tasks 3.1-3.5: Lossless working TSV writes, self-overwrite guard, and versioned transfer protection."""
    import os
    import urllib.error
    import urllib.request
    import kardenwort_tsv_contracts as tsv_contracts
    from kardenwort_desk import (
        StructuredError,
        compute_content_fingerprint,
        core_edit_save,
        core_export,
        load_tsv_rows,
        recover_session_from_verified_source,
        save_tsv_rows_safely,
    )

    with _AdminControllerFixture(tmp_path / "step722_p3", token="step722-p3-tok") as fx:
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]
        db = fx.env["db"]
        fav_dir = desk.resolve_favorites_output_dir(paths, cfg)
        fav_dir.mkdir(parents=True, exist_ok=True)

        # Create isolated TSV-backend config pointing to the same tmp workspace
        tsv_cfg = configparser.ConfigParser()
        for sec in cfg.sections():
            tsv_cfg.add_section(sec)
            for k, v in cfg.items(sec):
                tsv_cfg.set(sec, k, v)
        tsv_cfg.set("storage", "backend", "tsv")
        tsv_cfg.set("settings", "favorites_prefix", "")
        tsv_cfg.set("settings", "send_to_anki_after_export", "false")
        tsv_cfg.set("settings", "save_to_favorites_on_export", "true")
        tsv_paths = dict(paths, storage_backend="tsv")

        # 1. F2: Working TSV preserves CR, LF, CRLF, tabs, quotes, Unicode, preamble, comment-like data,
        #        unknown columns, and literal [Error] notes; unchanged write skipped; fingerprint matches fresh reader.
        working_tsv = tmp_path / "20261225230101-notes.en.tsv"
        comments = ["# preamble line 1", "# preamble line 2"]
        headers = [
            "TokenOrder", "SentenceSourceIndex", "SentenceSource",
            "Quotation", "WordSource", "WordDestination", "DeskSelected", "CustomNote", "#HashCol",
        ]
        alpha_note = "line1\nline2\r\nline3\rlone-cr\ttab \"quoted\" Привет 日本語"
        beta_note = "[Error] use the red key"
        rows = [
            ["0", "1", "Alpha sentence.", "Alpha", "alpha", "alpha-tr", "0", alpha_note, "#leading-hash-data"],
            ["1", "1", "Beta sentence.", "Beta", "beta", "beta-tr", "0", beta_note, "plain-extra"],
        ]
        save_tsv_rows_safely(working_tsv, comments, headers, rows)
        bytes_after_create = working_tsv.read_bytes()

        # Independent parse via tsv_contracts
        c_read, h_read, r_read = tsv_contracts.parse_logical_tsv_stream(
            tsv_contracts.decode_strict_utf8(bytes_after_create)
        )
        assert c_read == comments
        assert h_read == headers
        assert r_read == rows

        # Unchanged working write MUST be skipped (mtime_ns unchanged, bytes identical)
        old_mtime = working_tsv.stat().st_mtime_ns - 5_000_000_000
        os.utime(working_tsv, ns=(old_mtime, old_mtime))
        save_tsv_rows_safely(working_tsv, comments, headers, rows)
        assert working_tsv.stat().st_mtime_ns == old_mtime
        assert working_tsv.read_bytes() == bytes_after_create

        # Save changing ONLY Alpha's selection preserves all untargeted cells & returns matching fingerprint
        fp0 = compute_content_fingerprint(r_read)
        save_res = core_edit_save(
            working_tsv,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "1"}],
            tsv_cfg,
            tsv_paths,
            fingerprint=fp0,
            zid="20261225230101",
            language="en",
        )
        c_after, h_after, r_after = load_tsv_rows(working_tsv)
        assert c_after == comments and h_after == headers
        assert r_after[0][6] == "1"
        assert r_after[0][7] == alpha_note
        assert r_after[0][8] == "#leading-hash-data"
        assert r_after[1][7] == beta_note
        assert save_res["fingerprint"] == compute_content_fingerprint(r_after)

        # Next edit using returned fingerprint succeeds without spurious ROW_STALE
        save_res2 = core_edit_save(
            working_tsv,
            [{"row_id": 1, "sentence_idx": 1, "token_order": 1, "column": "WordDestination", "value": "beta-tr-2"}],
            tsv_cfg,
            tsv_paths,
            fingerprint=save_res["fingerprint"],
            zid="20261225230101",
            language="en",
        )
        assert save_res2["status"] == "success"

        # Study export keeps single physical line per data row while working source retains multiline note
        exp_res = core_export(
            working_tsv,
            [0],
            tsv_cfg,
            tsv_paths,
            fingerprint=save_res2["fingerprint"],
            zid="20261225230101",
            language="en",
        )
        assert exp_res.get("exported_count") == 1
        study_path = Path(str(exp_res["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert study_path.is_file()
        study_raw = study_path.read_text(encoding="utf-8")
        study_lines = study_raw.splitlines()
        assert len(study_lines) == 2  # header + 1 physical data line
        assert study_lines[0].startswith("TokenOrder\t")
        _, _, r_still_multiline = load_tsv_rows(working_tsv)
        assert r_still_multiline[0][7] == alpha_note
        assert r_still_multiline[1][7] == beta_note

        # 2. F2: Source already inside favorites/ with empty prefix is NEVER self-overwritten
        in_fav_src = fav_dir / "20261225230102-infav.en.tsv"
        save_tsv_rows_safely(in_fav_src, comments, headers, rows)
        exp_infav = core_export(
            in_fav_src,
            [0],
            tsv_cfg,
            tsv_paths,
            zid="20261225230102",
            language="en",
        )
        _, _, infav_rows_after = load_tsv_rows(in_fav_src)
        assert len(infav_rows_after) == 2
        assert infav_rows_after[0][6] == "1"
        assert infav_rows_after[1][7] == beta_note
        exported_infav_path = Path(str(exp_infav["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert exported_infav_path.is_file()
        assert not os.path.samefile(in_fav_src, exported_infav_path)
        assert len(exported_infav_path.read_text(encoding="utf-8").splitlines()) == 2

        # 3. F7: Real v3 download across all 3 download aliases -> renamed file protected from in-place edits;
        #        corrupt/duplicate/v4 fail closed; read-only study export skips source selection;
        #        editable import (both HTTP aliases) + CLI recovery preserve sparse facts, Overview, contractions.
        def _http_raw(method: str, path: str, body: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
            req = urllib.request.Request(f"{fx.base_url}{path}", data=body, method=method)
            req.add_header("X-API-Token", fx.token)
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, dict(resp.headers.items()), resp.read()
            except urllib.error.HTTPError as err:
                return err.code, dict(err.headers.items()), err.read()

        src_zid = "20261225230103"
        db.save_session_bundle(
            session={
                "zid": src_zid,
                "slug": "beim-transfer",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "Beim Haus.",
            },
            sentences=[{
                "session_zid": src_zid, "sentence_index": 1,
                "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
            }],
            words=[
                {
                    "session_zid": src_zid, "sentence_index": 1, "token_order": 0,
                    "quotation": "Beim", "lemma": "bei", "word_destination": "pri", "selected": 0,
                    "extra_fields": json.dumps({"CustomNote": "line1\nline2"}),
                },
                {
                    "session_zid": src_zid, "sentence_index": 1, "token_order": 0,
                    "quotation": "Beim", "lemma": "der", "word_destination": "art", "selected": 1,
                },
                {
                    "session_zid": src_zid, "sentence_index": 1, "token_order": 5,
                    "quotation": "Haus", "lemma": "Haus", "word_destination": "dom", "selected": 0,
                    "extra_fields": json.dumps({"CustomNote": "[Error] use the red key"}),
                },
            ],
        )
        with db.get_connection() as conn:
            db.insert_overview_selections_in_tx(conn, src_zid, [(1, 5)], require_table=True)

        dl_bodies: list[bytes] = []
        for dl_url in (
            f"/sessions/{src_zid}/tsv",
            f"/api/v1/sessions/{src_zid}/tsv",
            f"/api/v1/admin/sessions/{src_zid}/tsv",
        ):
            st_dl, _, raw_dl = _http_raw("GET", dl_url)
            assert st_dl == 200, (dl_url, st_dl)
            dl_bodies.append(raw_dl)
        assert dl_bodies[0] == dl_bodies[1] == dl_bodies[2]
        v3_bytes = dl_bodies[0]

        renamed_v3 = tmp_path / "renamed_transfer.de.tsv"
        renamed_v3.write_bytes(v3_bytes)
        meta_before = tsv_contracts.classify_tsv_bytes(v3_bytes)
        assert meta_before["kind"] == "versioned_transfer" and meta_before["version"] == 3

        # Direct in-place edit MUST be refused with conversion guidance; original bytes & checksums intact
        with pytest.raises(StructuredError) as edit_v3_err:
            core_edit_save(
                renamed_v3,
                [{
                    "row_id": 0, "sentence_idx": 1, "token_order": 0,
                    "target_lemma": "bei", "column": "WordDestination", "value": "broken",
                }],
                tsv_cfg,
                tsv_paths,
                language="de",
            )
        assert "import" in edit_v3_err.value.message.lower() or "recover" in edit_v3_err.value.message.lower()
        assert renamed_v3.read_bytes() == v3_bytes
        assert tsv_contracts.classify_tsv_bytes(renamed_v3.read_bytes())["version"] == 3

        # Corrupt, duplicate, and unsupported future-version (v4) envelopes fail closed before write/export
        corrupt_v3 = tmp_path / "corrupt_v3.de.tsv"
        corrupt_v3.write_bytes(v3_bytes.replace(b"dom", b"MUTATED", 1))
        dup_v3 = tmp_path / "dup_v3.de.tsv"
        first_line, rest_bytes = v3_bytes.split(b"\n", 1)
        dup_v3.write_bytes(first_line + b"\n" + first_line + b"\n" + rest_bytes)
        future_v4 = tmp_path / "future_v4.de.tsv"
        future_v4.write_bytes(first_line.replace(b'"version":3', b'"version":4', 1) + b"\n" + rest_bytes)
        for bad_transfer in (corrupt_v3, dup_v3, future_v4):
            bad_before = bad_transfer.read_bytes()
            with pytest.raises(StructuredError):
                core_edit_save(
                    bad_transfer,
                    [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "WordDestination", "value": "x"}],
                    tsv_cfg,
                    tsv_paths,
                    language="de",
                )
            with pytest.raises(StructuredError):
                core_export(bad_transfer, [0], tsv_cfg, tsv_paths, language="de")
            assert bad_transfer.read_bytes() == bad_before

        # Validated read-only study export from renamed v3 writes a distinct file with source_selection_skipped=True
        exp_v3 = core_export(renamed_v3, [1], tsv_cfg, tsv_paths, zid="20261225230199", language="de")
        assert exp_v3.get("source_selection_skipped") is True
        assert renamed_v3.read_bytes() == v3_bytes
        v3_study_path = Path(str(exp_v3["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert v3_study_path.is_file() and not os.path.samefile(renamed_v3, v3_study_path)

        # Supported historical v1 and v2 transfers remain readable, refuse edits, and allow read-only study export
        hist_headers = [
            "SentenceSourceIndex", "TokenOrder", "SentenceSource",
            "Quotation", "WordSource", "WordDestination", "DeskSelected",
        ]
        hist_row = ["1", "0", "Das Haus.", "Haus", "Haus", "dom", "1"]
        hist_hdr_sha = tsv_contracts.compute_tsv_headers_sha256(hist_headers)
        hist_row_sha = tsv_contracts.compute_tsv_row_sha256(hist_row, header_count=len(hist_headers))
        v1_obj = {
            "version": 1,
            "headers_sha256": hist_hdr_sha,
            "row_count": 1,
            "session": {
                "slug": "hist-v1",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "single",
                "source_raw_text": "Das Haus.",
            },
            "sentences": [{
                "sentence_index": 1,
                "sentence_source": "Das Haus.",
                "sentence_destination": "Dom.",
                "sentence_destination2": None,
                "sentence_source_ipa": None,
                "sentence_source_audio": None,
                "text_provenance": None,
            }],
            "rows": [{
                "ordinal": 0,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "row_sha256": hist_row_sha,
                "word_provenance": None,
            }],
        }
        v2_obj = {**v1_obj, "version": 2, "overview_selections": []}
        for ver_num, meta_obj in ((1, v1_obj), (2, v2_obj)):
            h_path = tmp_path / f"hist_v{ver_num}.de.tsv"
            h_bytes = tsv_contracts.serialize_logical_tsv(
                [tsv_contracts.DESK_TSV_META_PREFIX + " " + json.dumps(meta_obj, separators=(",", ":"))],
                hist_headers,
                [hist_row],
            ).encode("utf-8")
            h_path.write_bytes(h_bytes)
            assert tsv_contracts.classify_tsv_bytes(h_bytes)["version"] == ver_num
            with pytest.raises(StructuredError):
                core_edit_save(
                    h_path,
                    [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "WordDestination", "value": "mut"}],
                    tsv_cfg,
                    tsv_paths,
                    language="de",
                )
            assert h_path.read_bytes() == h_bytes
            exp_hist = core_export(h_path, [0], tsv_cfg, tsv_paths, zid=f"2026122523012{ver_num}", language="de")
            assert exp_hist.get("source_selection_skipped") is True
            assert h_path.read_bytes() == h_bytes

        # Editable copy via both HTTP import-tsv aliases + CLI recovery on renamed file
        for idx_imp, (imp_url, fresh_zid) in enumerate(
            (
                ("/api/v1/sessions/import-tsv", "20261225230111"),
                ("/api/v1/admin/sessions/import-tsv", "20261225230112"),
            )
        ):
            st_imp, _, raw_imp = _http_raw(
                "POST",
                f"{imp_url}?session_zid={fresh_zid}",
                body=v3_bytes,
            )
            assert st_imp == 200, (imp_url, st_imp, raw_imp)
            # Edit the new SQLite session and cold-read sparse coords, contractions, and Overview
            core_edit_save(
                fresh_zid,
                [{
                    "row_id": 2, "sentence_idx": 1, "token_order": 5,
                    "column": "WordDestination", "value": f"dom-edited-{idx_imp}",
                }],
                cfg,
                paths,
                language="de",
                explicit_session_key=True,
            )
            fresh_bundle = db.get_session_bundle(fresh_zid)
            assert fresh_bundle is not None
            words_by_key = {(w["sentence_index"], w["token_order"], w["lemma"]): w for w in fresh_bundle["words"]}
            assert (1, 0, "bei") in words_by_key and (1, 0, "der") in words_by_key
            assert words_by_key[(1, 5, "Haus")]["word_destination"] == f"dom-edited-{idx_imp}"
            assert (1, 5) in fx.env["adapter"].get_overview_selection_coords(fresh_zid)

        rec_zid = "20261225230113"
        rec_res = recover_session_from_verified_source(
            db.db_path,
            target_zid=rec_zid,
            source_tsv_path=renamed_v3,
            resolved_paths=paths,
        )
        assert rec_res["recovered_zid"] == rec_zid
        assert rec_res["overview_selections"] == 1
        assert renamed_v3.read_bytes() == v3_bytes
        rec_bundle = db.get_session_bundle(rec_zid)
        assert rec_bundle is not None and len(rec_bundle["words"]) == 3
        assert (1, 5) in fx.env["adapter"].get_overview_selection_coords(rec_zid)


def _step722_p4_post_export(
    base_url: str, token: str, endpoint: str, body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        f"{base_url}{endpoint}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-API-Token": token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _step722_p4_seed_session(
    db: KardenwortDB,
    zid: str,
    slug: str,
    lemma: str,
    word_dest: str,
    *,
    lang: str = "en",
    selected: int = 0,
) -> None:
    db.save_session_bundle(
        session={
            "zid": zid,
            "slug": slug,
            "source_language": lang,
            "target_language": "ru",
            "text_mode": "single",
            "source_raw_text": f"{lemma}.",
        },
        sentences=[{
            "session_zid": zid, "sentence_index": 1,
            "sentence_source": f"{lemma}.", "sentence_destination": f"{word_dest}.",
        }],
        words=[{
            "session_zid": zid,
            "sentence_index": 1,
            "token_order": 0,
            "quotation": lemma,
            "lemma": lemma,
            "word_destination": word_dest,
            "selected": selected,
        }],
    )


def test_step722_phase4_f4_f8_bounded_destination_ownership_and_failure_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.22 Tasks 4.1, 4.2, 4.4: Bounded distinct export ownership, Cat/Dog isolation & detached inputs."""
    import os
    from kardenwort_desk import ErrorCode, StructuredError

    with _AdminControllerFixture(tmp_path / "p4_f4", token="p4-f4-tok") as fx:
        db: KardenwortDB = fx.env["db"]
        adapter: SqliteStorageAdapter = fx.env["adapter"]
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]
        fav_dir = desk.resolve_favorites_output_dir(paths, cfg)
        fav_dir.mkdir(parents=True, exist_ok=True)
        cfg.set("settings", "send_to_anki_after_export", "false")
        cfg.set("settings", "save_to_favorites_on_export", "true")
        cfg.set("settings", "favorites_prefix", "")

        # 1. F4: Cat/Dog ambiguous concatenation via both HTTP endpoints -> distinct recoverable files in either order
        _step722_p4_seed_session(db, "lesson-one", "test", "Cat", "kot")
        _step722_p4_seed_session(db, "lesson", "one-test", "Dog", "sobaka")
        st_cat, pay_cat = _step722_p4_post_export(
            fx.base_url, fx.token, "/session/export",
            {
                "session_zid": "lesson-one", "language": "en",
                "target_coordinates": [{"sentence_idx": 1, "token_order": 0}],
            },
        )
        st_dog, pay_dog = _step722_p4_post_export(
            fx.base_url, fx.token, "/api/v1/export",
            {"session_zid": "lesson", "language": "en", "selected_row_ids": [0]},
        )
        assert st_cat == 200 and st_dog == 200, (pay_cat, pay_dog)
        cat_path = Path(str(pay_cat["data"]["output"]).replace("SUCCESS: Exported to ", "").strip())
        dog_path = Path(str(pay_dog["data"]["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert cat_path.is_file() and dog_path.is_file()
        assert not os.path.samefile(cat_path, dog_path)
        assert "Cat" in cat_path.read_text(encoding="utf-8") and "Dog" not in cat_path.read_text(encoding="utf-8")
        assert "Dog" in dog_path.read_text(encoding="utf-8") and "Cat" not in dog_path.read_text(encoding="utf-8")
        assert cat_path.name.endswith(".en.tsv") and dog_path.name.endswith(".en.tsv")

        # Same-owner repeat export updates the exact same owned path cleanly
        st_cat2, pay_cat2 = _step722_p4_post_export(
            fx.base_url, fx.token, "/session/export",
            {
                "session_zid": "lesson-one", "language": "en",
                "target_coordinates": [{"sentence_idx": 1, "token_order": 0}],
            },
        )
        assert st_cat2 == 200
        cat_path2 = Path(str(pay_cat2["data"]["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert os.path.samefile(cat_path, cat_path2)

        # 2. Case-only difference on Windows ('Lesson' vs 'lesson') and 14-digit vs suffixed twin stay separated
        _step722_p4_seed_session(db, "Lesson", "one-test", "Wolf", "volk")
        st_wolf, pay_wolf = _step722_p4_post_export(
            fx.base_url, fx.token, "/session/export",
            {
                "session_zid": "Lesson", "language": "en",
                "target_coordinates": [{"sentence_idx": 1, "token_order": 0}],
            },
        )
        assert st_wolf == 200
        wolf_path = Path(str(pay_wolf["data"]["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert wolf_path.is_file() and not os.path.samefile(wolf_path, dog_path)
        assert "Dog" in dog_path.read_text(encoding="utf-8")
        assert "Wolf" in wolf_path.read_text(encoding="utf-8")

        base_zid = "20261225231001"
        twin_zid = "20261225231001-1"
        _step722_p4_seed_session(db, base_zid, "1-fox", "Fox", "lisa")
        _step722_p4_seed_session(db, twin_zid, "fox", "Bear", "medved")
        r_base = adapter.export_favorites(base_zid, selected_row_ids=[0], language="en")
        r_twin = adapter.export_favorites(twin_zid, selected_row_ids=[0], language="en")
        base_path = Path(str(r_base["output"]).replace("SUCCESS: Exported to ", "").strip())
        twin_path = Path(str(r_twin["output"]).replace("SUCCESS: Exported to ", "").strip())
        # Legacy unambiguous 14-digit name stays flat; suffixed twin stays contained and distinct
        assert base_path == fav_dir / f"{base_zid}-1-fox.en.tsv"
        assert not os.path.samefile(base_path, twin_path)
        assert desk.extract_zid(base_path) == base_zid
        assert desk.extract_zid(twin_path) == base_zid
        assert "Fox" in base_path.read_text(encoding="utf-8") and "Bear" in twin_path.read_text(encoding="utf-8")

        # 3. F8: Overlength 128-char ZID + 128-char slug publishes safely into bounded contained path;
        #        when destination is rejected (unsafe prefix), cold read MUST keep selected=0 and 0 dispatches.
        long_zid = "z" * 128
        long_slug = "s" * 128
        _step722_p4_seed_session(db, long_zid, long_slug, "Whale", "kit", selected=0)
        cfg.set("settings", "favorites_prefix", "../escape_")
        with pytest.raises(StructuredError) as bad_pref_err:
            adapter.export_favorites(long_zid, selected_row_ids=[0], language="en")
        assert bad_pref_err.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert db.get_words_by_session(long_zid)[0]["selected"] == 0

        cfg.set("settings", "favorites_prefix", "")
        st_long, pay_long = _step722_p4_post_export(
            fx.base_url, fx.token, "/session/export",
            {"session_zid": long_zid, "language": "en", "target_coordinates": [{"sentence_idx": 1, "token_order": 0}]},
        )
        assert st_long == 200, pay_long
        long_path = Path(str(pay_long["data"]["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert long_path.is_file() and long_path.resolve().is_relative_to(fav_dir.resolve())
        assert long_path.name.endswith(".en.tsv")
        assert db.get_words_by_session(long_zid)[0]["selected"] == 1

        # 4. Detached import uses an operation-owned immutable input file across overlapping exports
        det_zid = "20261225231002"
        db.save_session_bundle(
            session={
                "zid": det_zid, "slug": "detached-own", "source_language": "en",
                "target_language": "ru", "text_mode": "single", "source_raw_text": "One. Two.",
            },
            sentences=[
                {"session_zid": det_zid, "sentence_index": 1, "sentence_source": "One."},
                {"session_zid": det_zid, "sentence_index": 2, "sentence_source": "Two."},
            ],
            words=[
                {
                    "session_zid": det_zid, "sentence_index": 1, "token_order": 0,
                    "quotation": "One", "lemma": "One", "word_destination": "odin", "selected": 0,
                },
                {
                    "session_zid": det_zid, "sentence_index": 2, "token_order": 0,
                    "quotation": "Two", "lemma": "Two", "word_destination": "dva", "selected": 0,
                },
            ],
        )
        captured_detached_paths: list[Path] = []

        def _fake_detached_runner(tsv_in, *_args, **_kwargs):
            captured_detached_paths.append(Path(tsv_in))
            return (9991, str(Path(tsv_in).with_suffix(".log")))

        monkeypatch.setattr(desk, "run_detached_import", _fake_detached_runner)
        r_det1 = adapter.export_favorites(
            det_zid, target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
            language="en", send_to_anki_override=True,
        )
        r_det2 = adapter.export_favorites(
            det_zid, target_coordinates=[{"sentence_idx": 2, "token_order": 0}],
            language="en", send_to_anki_override=True,
        )
        assert r_det1["delivery_state"] == "import_started" and r_det2["delivery_state"] == "import_started"
        assert len(captured_detached_paths) == 2
        assert not os.path.samefile(captured_detached_paths[0], captured_detached_paths[1])
        assert "One" in captured_detached_paths[0].read_text(encoding="utf-8")
        assert "Two" not in captured_detached_paths[0].read_text(encoding="utf-8")
        assert "Two" in captured_detached_paths[1].read_text(encoding="utf-8")


def test_step722_phase4_f5_f8_single_snapshot_admission_and_fault_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.22 Tasks 4.1, 4.3, 4.5: Single-snapshot SQLite export admission, stale 409 & fault boundaries."""
    import os
    from kardenwort_desk import StructuredError, canonical_sqlite_fingerprint

    with _AdminControllerFixture(tmp_path / "p4_f5", token="p4-f5-tok") as fx:
        db: KardenwortDB = fx.env["db"]
        adapter: SqliteStorageAdapter = fx.env["adapter"]
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]
        fav_dir = desk.resolve_favorites_output_dir(paths, cfg)
        fav_dir.mkdir(parents=True, exist_ok=True)
        cfg.set("settings", "send_to_anki_after_export", "false")
        cfg.set("settings", "save_to_favorites_on_export", "true")
        cfg.set("settings", "favorites_prefix", "")

        # 1. F5: Concurrent Save mutates WordDestination before export -> BOTH endpoints return 409 ROW_STALE
        #        with zero file output and zero selection mutation.
        f5_zid = "20261225231011"
        _step722_p4_seed_session(db, f5_zid, "snap-race", "Haus", "OLD-DEST", selected=0)
        fp_old = canonical_sqlite_fingerprint(adapter.restore_session(f5_zid))

        # Mutate WordDestination from a second independent connection
        with db.get_connection() as conn2:
            conn2.execute("UPDATE words SET word_destination = 'NEW-EDIT' WHERE session_zid = ?;", (f5_zid,))

        for endpoint, body in (
            (
                "/session/export",
                {
                    "session_zid": f5_zid, "language": "en", "fingerprint": fp_old,
                    "target_coordinates": [{"sentence_idx": 1, "token_order": 0}],
                },
            ),
            (
                "/api/v1/export",
                {"session_zid": f5_zid, "language": "en", "fingerprint": fp_old, "selected_row_ids": [0]},
            ),
        ):
            st_stale, pay_stale = _step722_p4_post_export(fx.base_url, fx.token, endpoint, body)
            assert st_stale == 409 and pay_stale.get("error_code") == "ROW_STALE", (endpoint, st_stale, pay_stale)
        assert db.get_words_by_session(f5_zid)[0]["selected"] == 0
        assert not (fav_dir / f"{f5_zid}-snap-race.en.tsv").exists()

        # Admitted export with fresh fingerprint exports exact admitted value and commits selected=1
        fp_fresh = canonical_sqlite_fingerprint(adapter.restore_session(f5_zid))
        st_ok, pay_ok = _step722_p4_post_export(
            fx.base_url, fx.token, "/session/export",
            {
                "session_zid": f5_zid, "language": "en", "fingerprint": fp_fresh,
                "target_coordinates": [{"sentence_idx": 1, "token_order": 0}],
            },
        )
        assert st_ok == 200, pay_ok
        pub_path = Path(str(pay_ok["data"]["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert pub_path.is_file() and "NEW-EDIT" in pub_path.read_text(encoding="utf-8")
        assert db.get_words_by_session(f5_zid)[0]["selected"] == 1
        prior_bytes = pub_path.read_bytes()

        # 2. Failed os.replace on first & repeat export keeps selected=0, preserves prior file, 0 scratch/dispatches.
        rep_zid = "20261225231012"
        _step722_p4_seed_session(db, rep_zid, "fail-first", "Tree", "derevo", selected=0)
        importer_hits: list[Any] = []
        monkeypatch.setattr(desk, "run_detached_import", lambda *a, **kw: (importer_hits.append(a) or (1, "log")))

        with monkeypatch.context() as mp:
            mp.setattr(os, "replace", lambda src, dst: (_ for _ in ()).throw(PermissionError("Simulated replace deny")))
            # First export fails -> selected stays 0, no artifact
            with pytest.raises(StructuredError):
                adapter.export_favorites(rep_zid, selected_row_ids=[0], language="en", send_to_anki_override=True)
            assert db.get_words_by_session(rep_zid)[0]["selected"] == 0
            assert not (fav_dir / f"{rep_zid}-fail-first.en.tsv").exists()

            # Repeat export on existing f5_zid fails -> prior artifact preserved bit-for-bit
            with db.get_connection() as conn_rst:
                conn_rst.execute("UPDATE words SET selected = 0 WHERE session_zid = ?;", (f5_zid,))
            with pytest.raises(StructuredError):
                adapter.export_favorites(f5_zid, selected_row_ids=[0], language="en", send_to_anki_override=True)
            assert db.get_words_by_session(f5_zid)[0]["selected"] == 0
            assert pub_path.read_bytes() == prior_bytes

        assert importer_hits == []
        assert list(fav_dir.glob(".kwtmp.*")) == []

        # 3. Failed importer launch AFTER successful publication + selection commit reports export_effects clearly
        def _boom_import(*_a, **_kw):
            raise RuntimeError("AnkiConnect process failed to spawn")

        with monkeypatch.context() as mp:
            mp.setattr(desk, "run_detached_import", _boom_import)
            with pytest.raises(StructuredError) as imp_err:
                adapter.export_favorites(rep_zid, selected_row_ids=[0], language="en", send_to_anki_override=True)
        effects = (imp_err.value.details or {}).get("export_effects") or {}
        assert effects.get("prepared") is True
        assert effects.get("favorites_saved") is True
        assert effects.get("import_state") == "unknown"
        assert effects.get("published_artifact") and Path(effects["published_artifact"]).is_file()
        assert db.get_words_by_session(rep_zid)[0]["selected"] == 1


def test_step722_phase4_f5_f8_post_publication_commit_failure_and_hardlink_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.22 Tasks 4.2, 4.5: Post-publication commit failure preserves artifact; hardlinked file refused."""
    import contextlib
    import os
    import sqlite3
    from kardenwort_desk import ErrorCode, StructuredError

    with _AdminControllerFixture(tmp_path / "p4_commit", token="p4-com-tok") as fx:
        db: KardenwortDB = fx.env["db"]
        adapter: SqliteStorageAdapter = fx.env["adapter"]
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]
        fav_dir = desk.resolve_favorites_output_dir(paths, cfg)
        fav_dir.mkdir(parents=True, exist_ok=True)
        cfg.set("settings", "send_to_anki_after_export", "true")
        cfg.set("settings", "save_to_favorites_on_export", "true")
        cfg.set("settings", "favorites_prefix", "")

        # 1. Hardlinked pre-existing file at legacy flat destination is refused BEFORE selection or overwrite
        hl_zid = "20261225231021"
        _step722_p4_seed_session(db, hl_zid, "hl-guard", "River", "reka", selected=0)
        unrelated = tmp_path / "unrelated_owner.tsv"
        unrelated.write_text("UNRELATED-OWNER-DATA\n", encoding="utf-8")
        legacy_target = fav_dir / f"{hl_zid}-hl-guard.en.tsv"
        os.link(unrelated, legacy_target)
        with pytest.raises(StructuredError) as hl_err:
            adapter.export_favorites(hl_zid, selected_row_ids=[0], language="en")
        assert hl_err.value.error_code == ErrorCode.INVALID_STATE
        assert unrelated.read_text(encoding="utf-8") == "UNRELATED-OWNER-DATA\n"
        assert db.get_words_by_session(hl_zid)[0]["selected"] == 0

        # 2. Failed SQLite commit AFTER os.replace keeps published file, selected=0, and skips dispatch
        cf_zid = "20261225231022"
        _step722_p4_seed_session(db, cf_zid, "commit-fail", "Stone", "kamen", selected=0)
        importer_hits: list[Any] = []
        monkeypatch.setattr(desk, "run_detached_import", lambda *a, **kw: (importer_hits.append(a) or (1, "log")))

        orig_tx = adapter.db.transaction

        @contextlib.contextmanager
        def _failing_commit_tx(*a, **kw):
            with orig_tx(*a, **kw) as conn:
                yield conn
                raise sqlite3.OperationalError("Simulated commit I/O failure after publication")

        with monkeypatch.context() as mp:
            mp.setattr(adapter.db, "transaction", _failing_commit_tx)
            with pytest.raises(StructuredError) as cf_err:
                adapter.export_favorites(cf_zid, selected_row_ids=[0], language="en")

        effects = (cf_err.value.details or {}).get("export_effects") or {}
        assert effects.get("prepared") is True
        assert effects.get("favorites_saved") is True
        assert effects.get("source_selection_state") == "failed"
        assert effects.get("import_state") == "not_requested"
        pub_file = Path(str(effects.get("published_artifact") or ""))
        assert pub_file.is_file() and "Stone" in pub_file.read_text(encoding="utf-8")
        assert importer_hits == []
        assert db.get_words_by_session(cf_zid)[0]["selected"] == 0


def test_step722_phase6_f12_project_aggregate_role_and_header_alignment(tmp_path: Path) -> None:
    """Step 7.22 Tasks 6.4-6.5: aggregate_project_materials aligns extras, moved roles, Overview & contractions."""
    import csv
    from kardenwort_desk import ErrorCode, StructuredError

    with _AdminControllerFixture(tmp_path / "p6_f12", token="p6-f12-tok") as fx:
        db: KardenwortDB = fx.env["db"]
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]

        # Seed Bird (CustomA=ValA) and Cloud (CustomB=ValB) plus contraction Beim (bei/der) and Overview selection
        z_bird = "20261225232101"
        z_cloud = "20261225232102"
        db.save_session_bundle(
            session={
                "zid": z_bird, "slug": "bird", "source_language": "en",
                "target_language": "ru", "text_mode": "single", "source_raw_text": "Beim Bird.",
            },
            sentences=[{"session_zid": z_bird, "sentence_index": 1, "sentence_source": "Beim Bird."}],
            words=[
                {
                    "session_zid": z_bird, "sentence_index": 1, "token_order": 0,
                    "quotation": "Beim", "lemma": "bei", "word_destination": "pri", "selected": 0,
                    "extra_fields": json.dumps({"CustomA": "ValBei"}),
                },
                {
                    "session_zid": z_bird, "sentence_index": 1, "token_order": 0,
                    "quotation": "Beim", "lemma": "der", "word_destination": "art", "selected": 1,
                    "extra_fields": json.dumps({"CustomA": "ValDer"}),
                },
                {
                    "session_zid": z_bird, "sentence_index": 1, "token_order": 1,
                    "quotation": "Bird", "lemma": "bird", "word_destination": "ptitsa", "selected": 0,
                    "extra_fields": json.dumps({"CustomA": "ValA"}),
                },
            ],
        )
        # Select Bird via Overview only (child selected=0, Overview (1,1)=selected)
        with db.get_connection() as conn:
            db.insert_overview_selections_in_tx(conn, z_bird, [(1, 1)], require_table=True)

        db.save_session_bundle(
            session={
                "zid": z_cloud, "slug": "cloud", "source_language": "en",
                "target_language": "ru", "text_mode": "single", "source_raw_text": "Cloud.",
            },
            sentences=[{"session_zid": z_cloud, "sentence_index": 1, "sentence_source": "Cloud."}],
            words=[{
                "session_zid": z_cloud, "sentence_index": 1, "token_order": 0,
                "quotation": "Cloud", "lemma": "cloud", "word_destination": "oblako", "selected": 1,
                "extra_fields": json.dumps({"CustomB": "ValB"}),
            }],
        )

        # 1. Test BOTH member orders ([Bird, Cloud] and [Cloud, Bird]) -> CustomA & CustomB aligned
        for label, order_zids in (("bird-first", (z_bird, z_cloud)), ("cloud-first", (z_cloud, z_bird))):
            root_id = db.create_project(title=f"Root-{label}", slug=f"root-{label}", description="Root desc")
            child_a = db.create_project(
                title="PartA", slug=f"parta-{label}", parent_id=root_id, description="PartA desc"
            )
            child_b = db.create_project(
                title="PartB", slug=f"partb-{label}", parent_id=root_id, description="PartB desc"
            )
            assert db.link_session_to_project(child_a, order_zids[0]) is True
            assert db.link_session_to_project(child_b, order_zids[1]) is True

            agg = aggregate_project_materials(
                root_id, config=cfg, resolved_paths=paths, language="en", export_all=False
            )
            tsv_file = Path(agg["tsv_path"])
            json_file = Path(agg["json_path"])
            assert tsv_file.is_file() and json_file.is_file()

            records = list(csv.DictReader(tsv_file.read_text(encoding="utf-8").splitlines(), delimiter="\t"))
            header_row = tsv_file.read_text(encoding="utf-8").splitlines()[0].split("\t")
            assert "CustomA" in header_row and "CustomB" in header_row, header_row

            by_lemma = {r["WordSource"]: r for r in records}
            # Contraction 'der' (child) + 'bird' (Overview) + 'cloud' (child); 'bei' unselected
            assert set(by_lemma.keys()) == {"der", "bird", "cloud"}, by_lemma
            assert by_lemma["bird"]["CustomA"] == "ValA" and by_lemma["bird"]["CustomB"] == ""
            assert by_lemma["der"]["CustomA"] == "ValDer" and by_lemma["der"]["CustomB"] == ""
            assert by_lemma["cloud"]["CustomB"] == "ValB" and by_lemma["cloud"]["CustomA"] == ""

            # Verify deterministic member ordering and hierarchical deck paths
            expected_order = ["der", "bird", "cloud"] if label == "bird-first" else ["cloud", "der", "bird"]
            assert [r["WordSource"] for r in records] == expected_order
            bird_suffix = f"Root-{label}::PartA" if label == "bird-first" else f"Root-{label}::PartB"
            cloud_suffix = f"Root-{label}::PartB" if label == "bird-first" else f"Root-{label}::PartA"
            assert by_lemma["bird"]["Deck"].endswith(bird_suffix)
            assert by_lemma["cloud"]["Deck"].endswith(cloud_suffix)

            meta_json = json.loads(json_file.read_text(encoding="utf-8"))
            assert meta_json["total_sessions"] == 2
            assert meta_json["total_words"] == 3
            assert agg["total_words"] == 3

        # 1b. Homogeneous compatibility (two members with identical headers) preserves schema cleanly
        z_homo1 = "20261225232103"
        z_homo2 = "20261225232104"
        _step722_p4_seed_session(db, z_homo1, "homo-1", "Oak", "dub", selected=1)
        _step722_p4_seed_session(db, z_homo2, "homo-2", "Pine", "sosna", selected=1)
        homo_pid = db.create_project(title="HomoRoot", slug="homo-root")
        assert db.link_session_to_project(homo_pid, z_homo1) is True
        assert db.link_session_to_project(homo_pid, z_homo2) is True
        homo_agg = aggregate_project_materials(homo_pid, config=cfg, resolved_paths=paths, language="en")
        homo_lines = Path(homo_agg["tsv_path"]).read_text(encoding="utf-8").splitlines()
        homo_rows = list(csv.DictReader(homo_lines, delimiter="\t"))
        assert [r["WordSource"] for r in homo_rows] == ["Oak", "Pine"]
        assert homo_agg["total_sessions"] == 2 and homo_agg["total_words"] == 2

        # 1c. Legacy export-blocked extra_fields fails closed BEFORE publishing any TSV/JSON artifact
        z_legacy = "20261225232105"
        _step722_p4_seed_session(db, z_legacy, "legacy-block", "Blocked", "blok", selected=1)
        with db.get_connection() as conn:
            conn.execute(
                "UPDATE words SET extra_fields = ? WHERE session_zid = ?;",
                (json.dumps({"WordSource": {"nested": "unrepresentable"}}), z_legacy),
            )
        blk_pid = db.create_project(title="BlockedRoot", slug="blocked-root")
        assert db.link_session_to_project(blk_pid, z_legacy) is True
        fav_dir = desk.resolve_favorites_output_dir(paths, cfg)
        before_files = set(fav_dir.rglob("*")) if fav_dir.exists() else set()
        with pytest.raises(StructuredError) as blk_err:
            aggregate_project_materials(blk_pid, config=cfg, resolved_paths=paths, language="en")
        assert blk_err.value.error_code == ErrorCode.AMBIGUOUS_OCCURRENCE
        after_files = set(fav_dir.rglob("*")) if fav_dir.exists() else set()
        assert after_files == before_files

        # 2. Moved selected/deck columns + conflicting normalized duplicate rejected before publication
        import kardenwort_tsv_contracts as tsv_contracts

        m1_headers = ["WordSource", "WordDestination", "CustomA", "Deck", "DeskSelected"]
        m2_headers = ["DeskSelected", "Deck", "WordSource", "CustomB", "WordDestination"]
        moved_roles = {
            "lemma": "WordSource", "word_translation": "WordDestination",
            "deck": "Deck", "selected": "DeskSelected",
        }
        plan = tsv_contracts.plan_project_aggregate_layout([
            {"headers": m1_headers, "roles": moved_roles},
            {"headers": m2_headers, "roles": moved_roles},
        ], canonical_base=["WordSource", "WordDestination", "Deck", "DeskSelected"])
        assert plan["headers"] == ["WordSource", "WordDestination", "Deck", "DeskSelected", "CustomA", "CustomB"]
        remapped_m1 = tsv_contracts.remap_project_aggregate_row(
            ["bird", "ptitsa", "ValA", "", "1"], plan["layout_maps"][tuple(m1_headers)], len(plan["headers"])
        )
        remapped_m2 = tsv_contracts.remap_project_aggregate_row(
            ["1", "", "cloud", "ValB", "oblako"], plan["layout_maps"][tuple(m2_headers)], len(plan["headers"])
        )
        assert remapped_m1 == ["bird", "ptitsa", "", "1", "ValA", ""]
        assert remapped_m2 == ["cloud", "oblako", "", "1", "", "ValB"]

        # Conflicting normalized duplicate column fails closed before publication
        with pytest.raises(tsv_contracts.TsvContractError):
            tsv_contracts.plan_project_aggregate_layout([
                {"headers": ["WordSource", "CustomA", " customa "], "roles": {"lemma": "WordSource"}},
            ], canonical_base=["WordSource"])

        # Incompatible role binding (same column -> two roles AND same role -> two columns) fails closed
        with pytest.raises(tsv_contracts.TsvContractError):
            tsv_contracts.plan_project_aggregate_layout([
                {"headers": ["WordSource", "MyCol"], "roles": {"lemma": "WordSource", "deck": "MyCol"}},
                {"headers": ["WordSource", "mycol"], "roles": {"lemma": "WordSource", "selected": "mycol"}},
            ], canonical_base=["WordSource"])
        with pytest.raises(tsv_contracts.TsvContractError):
            tsv_contracts.plan_project_aggregate_layout([
                {"headers": ["WordSource", "DeckA"], "roles": {"lemma": "WordSource", "deck": "DeckA"}},
                {"headers": ["WordSource", "DeckB"], "roles": {"lemma": "WordSource", "deck": "DeckB"}},
            ], canonical_base=["WordSource"])

        # 3. End-to-end aggregate_project_materials with moved DeskSelected & Deck columns via custom anki-mapping.ini
        moved_mapping = (
            "[fields]\n"
            "DeskSelected =\n"
            "Deck =\n"
            "WordSource =\n"
            "WordDestination =\n"
            "SentenceSource =\n"
            "SentenceSourceIndex =\n"
            "TokenOrder =\n"
            "Quotation =\n"
            "[desk_columns]\n"
            "DeskSelected = selected\n"
            "Deck = deck\n"
            "WordSource = lemma\n"
            "WordDestination = word_translation\n"
            "SentenceSource = sentence\n"
            "SentenceSourceIndex = sentence_idx\n"
            "TokenOrder = token_order\n"
            "Quotation = quotation\n"
        )
        moved_env = _make_project_env(tmp_path / "moved_roles", mapping_text=moved_mapping)
        m_db: KardenwortDB = moved_env["db"]
        z_m1 = "20261225232106"
        z_m2 = "20261225232107"
        m_db.save_session_bundle(
            session={
                "zid": z_m1, "slug": "m-bird", "source_language": "en",
                "target_language": "ru", "text_mode": "single", "source_raw_text": "Bird.",
            },
            sentences=[{"session_zid": z_m1, "sentence_index": 1, "sentence_source": "Bird."}],
            words=[{
                "session_zid": z_m1, "sentence_index": 1, "token_order": 0,
                "quotation": "Bird", "lemma": "bird", "word_destination": "ptitsa",
                "selected": 1, "extra_fields": json.dumps({"CustomA": "ValA"}),
            }],
        )
        m_db.save_session_bundle(
            session={
                "zid": z_m2, "slug": "m-cloud", "source_language": "en",
                "target_language": "ru", "text_mode": "single", "source_raw_text": "Cloud.",
            },
            sentences=[{"session_zid": z_m2, "sentence_index": 1, "sentence_source": "Cloud."}],
            words=[{
                "session_zid": z_m2, "sentence_index": 1, "token_order": 0,
                "quotation": "Cloud", "lemma": "cloud", "word_destination": "oblako",
                "selected": 1, "extra_fields": json.dumps({"CustomB": "ValB"}),
            }],
        )
        m_pid = m_db.create_project(title="MovedRoles", slug="moved-roles")
        assert m_db.link_session_to_project(m_pid, z_m1) is True
        assert m_db.link_session_to_project(m_pid, z_m2) is True
        m_agg = aggregate_project_materials(
            m_pid, config=moved_env["config"], resolved_paths=moved_env["resolved_paths"], language="en"
        )
        m_lines = Path(m_agg["tsv_path"]).read_text(encoding="utf-8").splitlines()
        assert m_lines[0].split("\t")[:2] == ["DeskSelected", "Deck"]
        m_recs = list(csv.DictReader(m_lines, delimiter="\t"))
        assert [(r["WordSource"], r["DeskSelected"], r["CustomA"], r["CustomB"]) for r in m_recs] == [
            ("bird", "1", "ValA", ""),
            ("cloud", "1", "", "ValB"),
        ]
        assert all(r["Deck"].endswith("MovedRoles") for r in m_recs)


def test_step723_phase2_a7_working_tsv_strict_selectors_headers_and_multi_row_undo(tmp_path: Path) -> None:
    """Step 7.23 Phase 2 (A7/D1): Working TSV strict lemma/coord/flag/header checks and multi-row Undo."""
    import kardenwort_tsv_contracts as tsv_contracts
    from kardenwort_desk import (
        ErrorCode,
        StructuredError,
        compute_content_fingerprint,
        core_edit_save,
        save_tsv_rows_safely,
    )

    cfg, paths, _, _ = desk.load_config()
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    cfg.set("storage", "backend", "tsv")
    cfg.set("settings", "results_dir", str(results_dir))
    paths = dict(paths, storage_backend="tsv", results_dir=results_dir)

    def _independent_read(tsv_file: Path) -> tuple[bytes, list[str], list[str], list[list[str]], str]:
        raw = tsv_file.read_bytes()
        comments_r, headers_r, rows_r = tsv_contracts.parse_logical_tsv_stream(
            tsv_contracts.decode_strict_utf8(raw)
        )
        return raw, comments_r, headers_r, rows_r, compute_content_fingerprint(rows_r)

    # 1. Core A7 counterexample: Cat alone at (1, 0) with BOM, CRLF, comments, #HashCol, multiline & [Error]
    tsv_a7 = results_dir / "20261226024227-a7.en.tsv"
    comments = ["# a7 preamble"]
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
        "WordSource", "WordDestination", "DeskSelected", "CustomNote", "#HashCol",
    ]
    note_multi = 'line1\nline2\r\n"quoted"\t[Error] keep literal'
    init_rows = [
        ["0", "1", "Cat sits.", "Cat", "Cat", "for Cat", "0", note_multi, "#hash-val"],
    ]
    tsv_a7.write_bytes(
        tsv_contracts.serialize_logical_tsv(
            comments, headers, init_rows, line_ending="\r\n", include_bom=True
        ).encode("utf-8")
    )
    raw0, _, _, _, fp0 = _independent_read(tsv_a7)

    sel_cat = {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "1"}
    a7_rejected_batches = [
        # Wrong lemma on sole candidate at (1, 0)
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Dog",
          "column": "WordDestination", "value": "for Dog"}],
        # Wrong lemma after valid selection delta in same batch
        [sel_cat, {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Dog",
                   "column": "WordDestination", "value": "for Dog"}],
        # Wrong lemma through _delete
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Dog",
          "column": "_delete", "value": True}],
        # Wrong lemma in row-only mode
        [{"row_id": 0, "sentence_idx": None, "token_order": None, "target_lemma": "Dog",
          "column": "WordDestination", "value": "for Dog"}],
        # Blank & non-string target_lemma
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "   ",
          "column": "WordDestination", "value": "bad"}],
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": 42,
          "column": "WordDestination", "value": "bad"}],
        # Bool, negative, and OOB row_id on _delete and row-only edit
        [{"row_id": True, "column": "_delete", "value": True}],
        [{"row_id": False, "column": "_delete", "value": True}],
        [{"row_id": -1, "column": "_delete", "value": True}],
        [{"row_id": 99, "column": "_delete", "value": True}],
        [{"row_id": True, "column": "WordDestination", "value": "bad"}],
        # Unverifiable word_id on working TSV
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "word_id": 1,
          "column": "WordDestination", "value": "bad"}],
        # Strict overview & sentence conflict & non-bool delete value
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "overview": "false",
          "column": "DeskSelected", "value": "1"}],
        [{"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
          "column": "DeskSelected", "value": "1"}],
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": "false"}],
        # Double-delete & edit-after-delete in one batch
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": True},
        ],
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "WordDestination", "value": "late"},
        ],
        # Unvalidated restore payloads
        [{"row_id": 0, "column": "_delete", "value": False, "restore": []}],
        [{"row_id": 0, "column": "_delete", "value": False, "restore": ["bad"]}],
        [{"row_id": 0, "column": "_delete", "value": False, "restore": [{"row_id": True, "values": ["x"]}]}],
        [{"row_id": 0, "column": "_delete", "value": False, "restore": [{"row_id": 0, "values": [123]}]}],
    ]
    for bad_batch in a7_rejected_batches:
        with pytest.raises(StructuredError):
            core_edit_save(tsv_a7, bad_batch, cfg, paths, fingerprint=fp0, language="en")
        raw_now, _, _, _, fp_now = _independent_read(tsv_a7)
        assert raw_now == raw0 and fp_now == fp0, bad_batch

    # Stale fingerprint & non-editable column still reject cleanly
    with pytest.raises(StructuredError) as stale_exc:
        core_edit_save(
            tsv_a7,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Cat",
              "column": "WordDestination", "value": "stale"}],
            cfg, paths, fingerprint="deadbeef", language="en",
        )
    assert stale_exc.value.error_code == ErrorCode.ROW_STALE
    with pytest.raises(StructuredError) as nonedit_exc:
        core_edit_save(
            tsv_a7,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "SentenceSource", "value": "x"}],
            cfg, paths, fingerprint=fp0, language="en",
        )
    assert nonedit_exc.value.error_code == ErrorCode.DESK_FAILED

    # 2. Missing lemma header when target_lemma supplied -> INVALID_PAYLOAD
    tsv_nolem = results_dir / "20261226024228-nolem.en.tsv"
    save_tsv_rows_safely(
        tsv_nolem, [], ["TokenOrder", "SentenceSourceIndex", "WordDestination", "DeskSelected"],
        [["0", "1", "val0", "0"]],
    )
    raw_nl0, _, _, _, fp_nl0 = _independent_read(tsv_nolem)
    with pytest.raises(StructuredError) as nl_exc:
        core_edit_save(
            tsv_nolem,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Cat",
              "column": "WordDestination", "value": "x"}],
            cfg, paths, fingerprint=fp_nl0, language="en",
        )
    assert nl_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert tsv_nolem.read_bytes() == raw_nl0

    # 3. Valid siblings on tsv_a7: matching normalized lemma, rename+edit in one batch, row-only edit,
    #    DeskSelected="" unselect, BOM/CRLF/comments/multiline/[Error]/#HashCol preserved, valid next Save
    res_ok = core_edit_save(
        tsv_a7,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": " cat ",
             "column": "WordSource", "value": "Feline"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Cat",
             "column": "WordDestination", "value": "for Feline"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "1"},
        ],
        cfg, paths, fingerprint=fp0, language="en",
    )
    raw1, c1, h1, r1, fp1 = _independent_read(tsv_a7)
    has_bom1, eol1 = tsv_contracts.detect_tsv_file_conventions(raw1)
    assert has_bom1 is True and eol1 == "\r\n"
    assert c1 == comments and h1 == headers
    assert r1[0][4] == "Feline" and r1[0][5] == "for Feline" and r1[0][6] == "1"
    assert r1[0][7] == note_multi and r1[0][8] == "#hash-val"
    assert res_ok["fingerprint"] == fp1

    # Valid row-only edit + DeskSelected="" unselect using returned fingerprint
    res_ok2 = core_edit_save(
        tsv_a7,
        [
            {"row_id": 0, "target_lemma": "feline", "column": "WordDestination", "value": "for Feline 2"},
            {"row_id": 0, "column": "DeskSelected", "value": ""},
        ],
        cfg, paths, fingerprint=fp1, language="en",
    )
    _, _, _, r2, fp2 = _independent_read(tsv_a7)
    assert r2[0][5] == "for Feline 2" and r2[0][6] == ""
    assert res_ok2["fingerprint"] == fp2

    # 4. Renamed mapped headers (SentenceSourceIndex, TokenOrder, WordSource, DeskSelected)
    renamed_map_path = tmp_path / "renamed-anki-mapping.ini"
    renamed_map_path.write_text(
        "[fields]\nSentIdx\nTokPos\nLemmaCol\nWordDestination\nSelFlag\n\n"
        "[desk_columns]\nLemmaCol = lemma\nWordDestination = word_translation\nSelFlag = selected\n\n"
        "[fields_mapping.word]\nSentIdx = sentence_index\nTokPos = token_order\n\n"
        "[desk_editable]\neditable_columns = LemmaCol, WordDestination, SelFlag\n",
        encoding="utf-8",
    )
    ren_paths = dict(paths, anki_mapping_file=renamed_map_path)
    tsv_ren = results_dir / "20261226024229-ren.en.tsv"
    save_tsv_rows_safely(
        tsv_ren, [], ["SentIdx", "TokPos", "LemmaCol", "WordDestination", "SelFlag"],
        [["1", "0", "Cat", "for Cat", "0"]],
    )
    raw_r0, _, _, _, fp_r0 = _independent_read(tsv_ren)
    with pytest.raises(StructuredError):
        core_edit_save(
            tsv_ren,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Dog",
              "column": "WordDestination", "value": "bad"}],
            cfg, ren_paths, fingerprint=fp_r0, language="en",
        )
    assert tsv_ren.read_bytes() == raw_r0
    res_ren = core_edit_save(
        tsv_ren,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Cat",
             "column": "WordDestination", "value": "renamed-ok"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "DeskSelected", "value": "1"},
        ],
        cfg, ren_paths, fingerprint=fp_r0, language="en",
    )
    _, _, _, r_ren, fp_ren = _independent_read(tsv_ren)
    assert r_ren == [["1", "0", "Cat", "renamed-ok", "1"]]
    assert res_ren["fingerprint"] == fp_ren

    # 5. Real shared slot Beim (bei/der) + 4-row multi-row reverse Undo including deleted tail row
    tsv_undo = results_dir / "20261226024230-undo.de.tsv"
    undo_rows = [
        ["0", "1", "Beim Haus und Baum.", "Beim", "bei", "pri", "0", "n0", "#h0"],
        ["0", "1", "Beim Haus und Baum.", "Beim", "der", "art", "0", "n1", "#h1"],
        ["1", "1", "Beim Haus und Baum.", "Haus", "Haus", "dom", "0", "n2", "#h2"],
        ["2", "1", "Beim Haus und Baum.", "Baum", "Baum", "derevo", "0", "n3", "#h3"],
    ]
    save_tsv_rows_safely(tsv_undo, comments, headers, undo_rows)
    _, _, _, _, fp_u0 = _independent_read(tsv_undo)

    # Edit ONLY der in shared slot (1, 0)
    res_sh = core_edit_save(
        tsv_undo,
        [{"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der",
          "column": "WordDestination", "value": "art-edited"}],
        cfg, paths, fingerprint=fp_u0, language="de",
    )
    _, _, _, r_u1, fp_u1 = _independent_read(tsv_undo)
    assert r_u1[0][5] == "pri" and r_u1[1][5] == "art-edited" and res_sh["fingerprint"] == fp_u1

    # Delete middle (row_id=1: der) and tail (row_id=3: Baum)
    res_del = core_edit_save(
        tsv_undo,
        [
            {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der",
             "column": "_delete", "value": True},
            {"row_id": 3, "sentence_idx": 1, "token_order": 2, "target_lemma": "Baum",
             "column": "_delete", "value": True},
        ],
        cfg, paths, fingerprint=fp_u1, language="de",
    )
    raw_short, _, _, r_short, fp_short = _independent_read(tsv_undo)
    assert [row[4] for row in r_short] == ["bei", "Haus"]
    rec_der = res_del["deleted_rows"][0]["restore"][0]
    rec_baum = res_del["deleted_rows"][1]["restore"][0]

    # Duplicate or impossible positions reject whole Undo without changing shortened file
    for bad_undo in (
        [{"row_id": 0, "column": "_delete", "value": False, "restore": [rec_baum, rec_baum]}],
        [{"row_id": 0, "column": "_delete", "value": False,
          "restore": [{"row_id": 9, "values": list(rec_baum["values"])}]}],
        [{"row_id": 0, "column": "_delete", "value": False,
          "restore": [{"row_id": 1, "values": list(r_short[0])}]}],  # duplicate exact (1, 0, bei)
    ):
        with pytest.raises(StructuredError):
            core_edit_save(tsv_undo, bad_undo, cfg, paths, fingerprint=fp_short, language="de")
        assert tsv_undo.read_bytes() == raw_short

    # Reverse multi-row Undo (tail row_id=3 BEFORE middle row_id=1) restores exact original order & values!
    res_undo = core_edit_save(
        tsv_undo,
        [{"row_id": 0, "column": "_delete", "value": False, "restore": [rec_baum, rec_der]}],
        cfg, paths, fingerprint=fp_short, language="de",
    )
    _, _, _, r_restored, fp_restored = _independent_read(tsv_undo)
    assert r_restored == r_u1
    assert res_undo["fingerprint"] == fp_restored


def _step724_p3_independent_read(
    tsv_file: Path,
) -> tuple[bytes, list[str], list[str], list[list[str]], str, bool, str]:
    import kardenwort_tsv_contracts as tsv_contracts
    from kardenwort_desk import compute_content_fingerprint

    raw = tsv_file.read_bytes()
    has_bom, eol = tsv_contracts.detect_tsv_file_conventions(raw)
    comments_r, headers_r, rows_r = tsv_contracts.parse_logical_tsv_stream(
        tsv_contracts.decode_strict_utf8(raw)
    )
    return raw, comments_r, headers_r, rows_r, compute_content_fingerprint(rows_r), has_bom, eol


def _step724_p3_make_owned_tsv_env(
    root: Path,
    *,
    mapping_path: Path | None = None,
) -> tuple[Path, configparser.ConfigParser, dict[str, Any], Path]:
    root.mkdir(parents=True, exist_ok=True)
    results_dir = root / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    favorites_dir = root / "favorites"
    favorites_dir.mkdir(parents=True, exist_ok=True)
    secrets_path = root / "secrets.ini"
    secrets_path.write_text("", encoding="utf-8")
    eff_mapping = mapping_path or (ROOT_DIR / "anki-mapping.ini")
    cfg_path = root / "config.ini"
    cfg_obj = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    cfg_obj.read_dict({
        "storage": {
            "backend": "tsv",
            "sqlite_db_path": str(root / "unused.db"),
        },
        "secrets": {"secrets_file": str(secrets_path)},
        "environment": {"kardenwort_workspace": str(root)},
        "project_structure": {
            "generated_results_dir": str(results_dir),
            "anki_mapping_file": str(eff_mapping),
        },
        "settings": {
            "anki_mapping_file": str(eff_mapping),
            "favorites_output_dir": str(favorites_dir),
            "results_dir": str(results_dir),
        },
    })
    with cfg_path.open("w", encoding="utf-8") as fh:
        cfg_obj.write(fh)
    cfg, paths, _, _ = desk.load_config(str(cfg_path))
    cfg.set("storage", "backend", "tsv")
    cfg.set("settings", "results_dir", str(results_dir))
    paths = dict(paths, storage_backend="tsv", results_dir=results_dir, anki_mapping_file=eff_mapping)
    return cfg_path, cfg, paths, results_dir


def _step724_p3_run_cli_edit_save(
    cfg_path: Path,
    deltas_path: Path,
    zid: str,
    lang: str,
    tsv_file: Path,
    tmp_dir: Path,
) -> tuple[int, str, str, dict[str, Any]]:
    import os
    import subprocess
    import sys

    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    for key in ("SSLKEYLOGFILE", "PYTEST_ADDOPTS", "KARDENWORT_SECRETS_FILE"):
        env.pop(key, None)
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    cmd = [
        sys.executable,
        "-B",
        str(Path(desk.__file__).resolve()),
        "--config",
        str(cfg_path),
        "edit-save",
        "--deltas",
        str(deltas_path),
        "--zid",
        zid,
        "--language",
        lang,
        "--tsv",
        str(tsv_file),
    ]
    proc = subprocess.run(cmd, cwd=str(ROOT_DIR), env=env, capture_output=True, text=True, timeout=60)
    raw_json = (proc.stdout.strip() if proc.returncode == 0 else proc.stderr.strip()) or "{}"
    parsed = json.loads(raw_json)
    return proc.returncode, proc.stdout, proc.stderr, parsed


def test_step724_phase3_r3_working_tsv_direct_and_cli_renamed_deletion_roundtrip(tmp_path: Path) -> None:
    """Step 7.24 Phase 3 (R3, R3a, R3b): Working TSV rename+Delete returns directly reversible Undo."""
    import copy
    import kardenwort_tsv_contracts as tsv_contracts
    from kardenwort_desk import core_edit_save, save_tsv_rows_safely

    default_headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
        "WordSource", "WordDestination", "DeskSelected",
    ]
    base_rows = [
        ["0", "1", "Das Haus ist gross.", "Haus", "Haus", "дом", "1"],
        ["0", "2", "Der Baum ist alt.", "Baum", "Baum", "дерево", "0"],
    ]

    # 1. R3 Direct API (default headers): rename Haus->Heim + Delete Haus, then reverse ONLY value=False
    _, cfg_d, paths_d, res_d = _step724_p3_make_owned_tsv_env(tmp_path / "r3_direct")
    tsv_dir = res_d / "20261227130001-r3dir.de.tsv"
    save_tsv_rows_safely(tsv_dir, [], default_headers, base_rows)
    _, _, _, _, fp0, _, _ = _step724_p3_independent_read(tsv_dir)

    act1_batch = [
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
         "column": "WordSource", "value": "Heim"},
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
         "column": "_delete", "value": True},
    ]
    act1_snapshot = copy.deepcopy(act1_batch)
    res1 = core_edit_save(tsv_dir, act1_batch, cfg_d, paths_d, fingerprint=fp0, zid="20261227130001", language="de")
    assert act1_batch == act1_snapshot  # submitted request must remain immutable
    assert res1["status"] == "success"
    assert len(res1["deleted_rows"]) == 1
    _, _, _, rows1, fp1, _, _ = _step724_p3_independent_read(tsv_dir)
    assert rows1 == [base_rows[1]]
    assert res1["fingerprint"] == fp1

    emitted = res1["deleted_rows"][0]
    assert emitted["target_lemma"] == "Heim"
    assert emitted["row_id"] == 0 and emitted["sentence_idx"] == 1 and emitted["token_order"] == 0
    assert emitted["column"] == "_delete" and emitted["value"] is True
    assert emitted["restore"] == [
        {"row_id": 0, "values": ["0", "1", "Das Haus ist gross.", "Haus", "Heim", "дом", "1"]}
    ]

    undo_item = dict(emitted, value=False)
    res2 = core_edit_save(tsv_dir, [undo_item], cfg_d, paths_d, fingerprint=fp1, zid="20261227130001", language="de")
    assert res2["status"] == "success"
    _, _, _, rows2, fp2, _, _ = _step724_p3_independent_read(tsv_dir)
    assert rows2 == [
        ["0", "1", "Das Haus ist gross.", "Haus", "Heim", "дом", "1"],
        ["0", "2", "Der Baum ist alt.", "Baum", "Baum", "дерево", "0"],
    ]
    assert res2["fingerprint"] == fp2

    # Duplicate same-field rename in one batch fails closed (F8/D8 breaking admission), while
    # sequential rename + Delete (Heim -> Huette, then Huette -> Domizil + Delete) round-trips cleanly
    dup_chain_batch = [
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
         "column": "WordSource", "value": "Huette"},
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
         "column": "WordSource", "value": "Domizil"},
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
         "column": "_delete", "value": True},
    ]
    raw_before_dup = tsv_dir.read_bytes()
    with pytest.raises(StructuredError) as dup_tsv_exc:
        core_edit_save(
            tsv_dir, dup_chain_batch, cfg_d, paths_d, fingerprint=fp2, zid="20261227130001", language="de"
        )
    assert dup_tsv_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert tsv_dir.read_bytes() == raw_before_dup

    step1_tsv = core_edit_save(
        tsv_dir,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
          "column": "WordSource", "value": "Huette"}],
        cfg_d, paths_d, fingerprint=fp2, zid="20261227130001", language="de",
    )
    chain_batch = [
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Huette",
         "column": "WordSource", "value": "Domizil"},
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Huette",
         "column": "_delete", "value": True},
    ]
    chain_res = core_edit_save(
        tsv_dir, chain_batch, cfg_d, paths_d, fingerprint=step1_tsv["fingerprint"], zid="20261227130001", language="de"
    )
    assert chain_res["deleted_rows"][0]["target_lemma"] == "Domizil"
    chain_undo = core_edit_save(
        tsv_dir, [dict(chain_res["deleted_rows"][0], value=False)],
        cfg_d, paths_d, fingerprint=chain_res["fingerprint"], zid="20261227130001", language="de",
    )
    _, _, _, rows_chain, fp_chain, _, _ = _step724_p3_independent_read(tsv_dir)
    assert rows_chain[0][4] == "Domizil" and rows_chain[1][4] == "Baum"
    assert chain_undo["fingerprint"] == fp_chain

    # Ordinary qualified delete without rename keeps request target; unqualified delete omits target_lemma
    ord_del = core_edit_save(
        tsv_dir,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Domizil",
          "column": "_delete", "value": True}],
        cfg_d, paths_d, fingerprint=fp_chain, zid="20261227130001", language="de",
    )
    assert ord_del["deleted_rows"][0]["target_lemma"] == "Domizil"
    ord_undo = core_edit_save(
        tsv_dir, [dict(ord_del["deleted_rows"][0], value=False)],
        cfg_d, paths_d, fingerprint=ord_del["fingerprint"], zid="20261227130001", language="de",
    )
    unq_del = core_edit_save(
        tsv_dir,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "_delete", "value": True}],
        cfg_d, paths_d, fingerprint=ord_undo["fingerprint"], zid="20261227130001", language="de",
    )
    assert "target_lemma" not in unq_del["deleted_rows"][0]
    unq_undo = core_edit_save(
        tsv_dir, [dict(unq_del["deleted_rows"][0], value=False)],
        cfg_d, paths_d, fingerprint=unq_del["fingerprint"], zid="20261227130001", language="de",
    )
    _, _, _, rows_unq, fp_unq, _, _ = _step724_p3_independent_read(tsv_dir)
    assert rows_unq == rows_chain and unq_undo["fingerprint"] == fp_unq

    # 2. R3 Real Subprocess CLI (default headers) on a separate fresh copy
    cli_root = tmp_path / "r3_cli_default"
    cfg_cli_path, _, _, res_cli = _step724_p3_make_owned_tsv_env(cli_root)
    tsv_cli = res_cli / "20261227130002-r3cli.de.tsv"
    save_tsv_rows_safely(tsv_cli, [], default_headers, base_rows)
    a1_json = cli_root / "action1_rename_delete.json"
    a1_json.write_text(json.dumps(act1_snapshot, ensure_ascii=False), encoding="utf-8")
    rc1, _, _, out1 = _step724_p3_run_cli_edit_save(
        cfg_cli_path, a1_json, "20261227130002", "de", tsv_cli, cli_root / "t"
    )
    assert rc1 == 0 and out1["status"] == "success", out1
    _, _, _, cli_rows1, cli_fp1, _, _ = _step724_p3_independent_read(tsv_cli)
    assert cli_rows1 == [base_rows[1]] and out1["fingerprint"] == cli_fp1
    cli_emitted = out1["deleted_rows"][0]
    assert cli_emitted["target_lemma"] == "Heim"
    assert cli_emitted["restore"] == [
        {"row_id": 0, "values": ["0", "1", "Das Haus ist gross.", "Haus", "Heim", "дом", "1"]}
    ]

    a2_json = cli_root / "action2_undo_delete.json"
    a2_json.write_text(json.dumps([dict(cli_emitted, value=False)], ensure_ascii=False), encoding="utf-8")
    rc2, _, _, out2 = _step724_p3_run_cli_edit_save(
        cfg_cli_path, a2_json, "20261227130002", "de", tsv_cli, cli_root / "t"
    )
    assert rc2 == 0 and out2["status"] == "success", out2
    _, _, _, cli_rows2, cli_fp2, _, _ = _step724_p3_independent_read(tsv_cli)
    assert cli_rows2 == [
        ["0", "1", "Das Haus ist gross.", "Haus", "Heim", "дом", "1"],
        ["0", "2", "Der Baum ist alt.", "Baum", "Baum", "дерево", "0"],
    ]
    assert out2["fingerprint"] == cli_fp2

    # 3. R3a Mapped/reordered headers (lemma after unrelated column), BOM, CRLF, comments, multiline, unknown cols
    mapped_ini = tmp_path / "r3a_mapped_anki.ini"
    mapped_ini.write_text(
        "[fields]\nUnknownNote\nSentIdx\nTokPos\nQuotation\nOtherExtra\nLemmaCol\nTransCol\nSelFlag\n#HashCol\n\n"
        "[desk_columns]\nLemmaCol = lemma\nTransCol = word_translation\nSelFlag = selected\n\n"
        "[fields_mapping.word]\nSentIdx = sentence_index\nTokPos = token_order\n\n"
        "[desk_editable]\neditable_columns = LemmaCol, TransCol, SelFlag\n",
        encoding="utf-8",
    )
    r3a_comments = ["# r3a preamble 1", "# r3a preamble 2"]
    r3a_headers = [
        "UnknownNote", "SentIdx", "TokPos", "Quotation",
        "OtherExtra", "LemmaCol", "TransCol", "SelFlag", "#HashCol",
    ]
    r3a_multiline = 'line1\nline2\r\n"quoted"\t[Error] keep literal'
    r3a_rows = [
        [r3a_multiline, "1", "0", "Haus", "extra-1", "Haus", "дом", "0", "#hash-haus"],
        ["plain-2", "2", "0", "Baum", "extra-2", "Baum", "дерево", "0", "#hash-baum"],
    ]
    r3a_act1 = [
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
         "column": "DeskSelected", "value": "1"},  # selection alias targeting SelFlag
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
         "column": "LemmaCol", "value": "Heim"},
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
         "column": "_delete", "value": True},
    ]

    # 3a. Direct API on mapped/reordered lossless fixture
    _, cfg_m, paths_m, res_m = _step724_p3_make_owned_tsv_env(tmp_path / "r3a_direct", mapping_path=mapped_ini)
    tsv_map_dir = res_m / "20261227130003-r3amap.de.tsv"
    tsv_map_dir.write_bytes(
        tsv_contracts.serialize_logical_tsv(
            r3a_comments, r3a_headers, r3a_rows, line_ending="\r\n", include_bom=True
        ).encode("utf-8")
    )
    _, _, _, _, fp_m0, bom_m0, eol_m0 = _step724_p3_independent_read(tsv_map_dir)
    assert bom_m0 is True and eol_m0 == "\r\n"

    res_m1 = core_edit_save(
        tsv_map_dir, r3a_act1, cfg_m, paths_m, fingerprint=fp_m0, zid="20261227130003", language="de"
    )
    assert res_m1["deleted_rows"][0]["target_lemma"] == "Heim"
    res_m2 = core_edit_save(
        tsv_map_dir, [dict(res_m1["deleted_rows"][0], value=False)],
        cfg_m, paths_m, fingerprint=res_m1["fingerprint"], zid="20261227130003", language="de",
    )
    _, c_m2, h_m2, rows_m2, fp_m2, bom_m2, eol_m2 = _step724_p3_independent_read(tsv_map_dir)
    assert bom_m2 is True and eol_m2 == "\r\n"
    assert c_m2 == r3a_comments and h_m2 == r3a_headers
    assert rows_m2 == [
        [r3a_multiline, "1", "0", "Haus", "extra-1", "Heim", "дом", "1", "#hash-haus"],
        ["plain-2", "2", "0", "Baum", "extra-2", "Baum", "дерево", "0", "#hash-baum"],
    ]
    assert res_m2["fingerprint"] == fp_m2

    # 3b. Real subprocess CLI on mapped/reordered lossless fixture
    mcli_root = tmp_path / "r3a_cli_mapped"
    cfg_mcli, _, _, res_mcli = _step724_p3_make_owned_tsv_env(mcli_root, mapping_path=mapped_ini)
    tsv_map_cli = res_mcli / "20261227130004-r3amcli.de.tsv"
    tsv_map_cli.write_bytes(
        tsv_contracts.serialize_logical_tsv(
            r3a_comments, r3a_headers, r3a_rows, line_ending="\r\n", include_bom=True
        ).encode("utf-8")
    )
    ma1_json = mcli_root / "action1_mapped.json"
    ma1_json.write_text(json.dumps(r3a_act1, ensure_ascii=False), encoding="utf-8")
    mrc1, _, _, mout1 = _step724_p3_run_cli_edit_save(
        cfg_mcli, ma1_json, "20261227130004", "de", tsv_map_cli, mcli_root / "t"
    )
    assert mrc1 == 0 and mout1["deleted_rows"][0]["target_lemma"] == "Heim", mout1
    ma2_json = mcli_root / "action2_mapped.json"
    ma2_json.write_text(
        json.dumps([dict(mout1["deleted_rows"][0], value=False)], ensure_ascii=False), encoding="utf-8"
    )
    mrc2, _, _, mout2 = _step724_p3_run_cli_edit_save(
        cfg_mcli, ma2_json, "20261227130004", "de", tsv_map_cli, mcli_root / "t"
    )
    assert mrc2 == 0 and mout2["status"] == "success", mout2
    _, c_mc2, h_mc2, rows_mc2, fp_mc2, bom_mc2, eol_mc2 = _step724_p3_independent_read(tsv_map_cli)
    assert bom_mc2 is True and eol_mc2 == "\r\n" and c_mc2 == r3a_comments and h_mc2 == r3a_headers
    assert rows_mc2 == rows_m2 and mout2["fingerprint"] == fp_mc2

    # 3c. [fields_mapping.word]-only custom lemma mapping & default WordSource+WordSource2 positive control
    fm_ini = tmp_path / "r3a_fm_only.ini"
    fm_ini.write_text(
        "[fields]\nNoteCol\nTokenOrder\nSentenceSourceIndex\nCustomHeadword\nWordDestination\nDeskSelected\n\n"
        "[fields_mapping.word]\nCustomHeadword = lemma\n\n"
        "[desk_editable]\neditable_columns = CustomHeadword, WordDestination, DeskSelected\n",
        encoding="utf-8",
    )
    _, cfg_fm, paths_fm, res_fm = _step724_p3_make_owned_tsv_env(tmp_path / "r3a_fm", mapping_path=fm_ini)
    tsv_fm = res_fm / "20261227130005-r3afm.de.tsv"
    save_tsv_rows_safely(
        tsv_fm,
        [],
        ["NoteCol", "TokenOrder", "SentenceSourceIndex", "CustomHeadword", "WordDestination", "DeskSelected"],
        [["n0", "0", "1", "Haus", "дом", "1"], ["n1", "0", "2", "Baum", "дерево", "0"]],
    )
    fm_del = core_edit_save(
        tsv_fm,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
             "column": "CustomHeadword", "value": "Heim"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
             "column": "_delete", "value": True},
        ],
        cfg_fm, paths_fm, zid="20261227130005", language="de",
    )
    assert fm_del["deleted_rows"][0]["target_lemma"] == "Heim"
    fm_undo = core_edit_save(
        tsv_fm, [dict(fm_del["deleted_rows"][0], value=False)],
        cfg_fm, paths_fm, fingerprint=fm_del["fingerprint"], zid="20261227130005", language="de",
    )
    _, _, _, rows_fm, fp_fm, _, _ = _step724_p3_independent_read(tsv_fm)
    assert [r[3] for r in rows_fm] == ["Heim", "Baum"] and fm_undo["fingerprint"] == fp_fm

    # Real default anki-mapping.ini with BOTH WordSource and WordSource2 MUST remain valid
    tsv_ws2 = res_d / "20261227130006-ws2.de.tsv"
    save_tsv_rows_safely(
        tsv_ws2,
        [],
        ["TokenOrder", "SentenceSourceIndex", "Quotation", "WordSource", "WordSource2",
         "WordDestination", "DeskSelected"],
        [
            ["0", "1", "Haus", "Haus", "Haus2", "дом", "1"],
            ["0", "2", "Baum", "Baum", "Baum2", "дерево", "0"],
        ],
    )
    ws2_del = core_edit_save(
        tsv_ws2,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
             "column": "WordSource", "value": "Heim"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
             "column": "_delete", "value": True},
        ],
        cfg_d, paths_d, zid="20261227130006", language="de",
    )
    assert ws2_del["deleted_rows"][0]["target_lemma"] == "Heim"
    ws2_undo = core_edit_save(
        tsv_ws2, [dict(ws2_del["deleted_rows"][0], value=False)],
        cfg_d, paths_d, fingerprint=ws2_del["fingerprint"], zid="20261227130006", language="de",
    )
    _, _, _, rows_ws2, fp_ws2, _, _ = _step724_p3_independent_read(tsv_ws2)
    assert rows_ws2[0][3] == "Heim" and rows_ws2[0][4] == "Haus2" and ws2_undo["fingerprint"] == fp_ws2

    # 4. R3b Multi-row delete (first row + renamed final row), reverse-order restore, Beim shared token,
    #    and qualified row-only edit + rename-delete roundtrip
    tsv_r3b = res_d / "20261227130007-r3b.de.tsv"
    r3b_init = [
        ["0", "1", "Beim Haus und Baum.", "Beim", "bei", "pri", "1"],
        ["0", "1", "Beim Haus und Baum.", "Beim", "der", "art", "0"],
        ["1", "1", "Beim Haus und Baum.", "Haus", "Haus", "дом", "0"],
        ["2", "1", "Beim Haus und Baum.", "Baum", "Baum", "дерево", "1"],
    ]
    save_tsv_rows_safely(tsv_r3b, [], default_headers, r3b_init)
    _, _, _, _, fp_b0, _, _ = _step724_p3_independent_read(tsv_r3b)

    res_b1 = core_edit_save(
        tsv_r3b,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
             "column": "_delete", "value": True},
            {"row_id": 3, "sentence_idx": 1, "token_order": 2, "target_lemma": "Baum",
             "column": "WordSource", "value": "Birke"},
            {"row_id": 3, "sentence_idx": 1, "token_order": 2, "target_lemma": "Baum",
             "column": "WordDestination", "value": "берёза"},
            {"row_id": 3, "sentence_idx": 1, "token_order": 2, "target_lemma": "Baum",
             "column": "_delete", "value": True},
        ],
        cfg_d, paths_d, fingerprint=fp_b0, zid="20261227130007", language="de",
    )
    _, _, _, rows_b1, fp_b1, _, _ = _step724_p3_independent_read(tsv_r3b)
    assert [r[4] for r in rows_b1] == ["der", "Haus"]
    assert rows_b1[0] == r3b_init[1]  # shared-token sibling der untouched
    assert len(res_b1["deleted_rows"]) == 2
    item_bei, item_birke = res_b1["deleted_rows"]
    assert item_bei["target_lemma"] == "bei" and item_bei["restore"][0]["row_id"] == 0
    assert item_birke["target_lemma"] == "Birke" and item_birke["restore"][0]["row_id"] == 3

    # Reverse-order restore (final row Birke before first row bei) restores exact logical order
    res_b2 = core_edit_save(
        tsv_r3b,
        [dict(item_birke, value=False), dict(item_bei, value=False)],
        cfg_d, paths_d, fingerprint=fp_b1, zid="20261227130007", language="de",
    )
    _, _, _, rows_b2, fp_b2, _, _ = _step724_p3_independent_read(tsv_r3b)
    assert rows_b2 == [
        r3b_init[0],
        r3b_init[1],
        r3b_init[2],
        ["2", "1", "Beim Haus und Baum.", "Baum", "Birke", "берёза", "1"],
    ]
    assert res_b2["fingerprint"] == fp_b2

    # Allowed qualified row-only edit & qualified row-only rename+Delete+Undo
    res_ro_edit = core_edit_save(
        tsv_r3b,
        [{"row_id": 2, "target_lemma": "Haus", "column": "WordDestination", "value": "жилище"}],
        cfg_d, paths_d, fingerprint=fp_b2, zid="20261227130007", language="de",
    )
    res_ro_del = core_edit_save(
        tsv_r3b,
        [
            {"row_id": 2, "target_lemma": "Haus", "column": "WordSource", "value": "Heim"},
            {"row_id": 2, "target_lemma": "Haus", "column": "_delete", "value": True},
        ],
        cfg_d, paths_d, fingerprint=res_ro_edit["fingerprint"], zid="20261227130007", language="de",
    )
    assert res_ro_del["deleted_rows"][0]["target_lemma"] == "Heim"
    res_ro_undo = core_edit_save(
        tsv_r3b, [dict(res_ro_del["deleted_rows"][0], value=False)],
        cfg_d, paths_d, fingerprint=res_ro_del["fingerprint"], zid="20261227130007", language="de",
    )
    _, _, _, rows_b3, fp_b3, _, _ = _step724_p3_independent_read(tsv_r3b)
    assert [r[4] for r in rows_b3] == ["bei", "der", "Heim", "Birke"]
    assert rows_b3[2][5] == "жилище" and res_ro_undo["fingerprint"] == fp_b3


def test_step724_phase3_r3_working_tsv_strict_rejections_races_and_transfer_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.24 Phase 3 (R3c, R3d): Strict validation, ambiguous headers, races, failed replace, and v3 guard."""
    import os
    import kardenwort_tsv_contracts as tsv_contracts
    from kardenwort_desk import core_edit_save, save_tsv_rows_safely

    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
        "WordSource", "WordDestination", "DeskSelected",
    ]
    base_rows = [
        ["0", "1", "Das Haus ist gross.", "Haus", "Haus", "дом", "1"],
        ["0", "2", "Der Baum ist alt.", "Baum", "Baum", "дерево", "0"],
    ]
    cfg_path, cfg, paths, results_dir = _step724_p3_make_owned_tsv_env(tmp_path / "r3cd")

    # 1. R3c: Altered inverse (Haus substituted for Heim) & strict selector/type/boolean/position/batch controls
    tsv_c = results_dir / "20261227130010-r3c.de.tsv"
    save_tsv_rows_safely(tsv_c, [], headers, base_rows)
    _, _, _, _, fp_c0, _, _ = _step724_p3_independent_read(tsv_c)

    del_res = core_edit_save(
        tsv_c,
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
             "column": "WordSource", "value": "Heim"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
             "column": "_delete", "value": True},
        ],
        cfg, paths, fingerprint=fp_c0, zid="20261227130010", language="de",
    )
    raw_short, _, _, _, fp_short, _, _ = _step724_p3_independent_read(tsv_c)
    good_emitted = del_res["deleted_rows"][0]
    assert good_emitted["target_lemma"] == "Heim"

    valid_baum_edit = {
        "row_id": 0, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
        "column": "WordDestination", "value": "should-not-commit",
    }
    altered_haus_undo = dict(good_emitted, target_lemma="Haus", value=False)
    for bad_batch in (
        [altered_haus_undo],
        [valid_baum_edit, altered_haus_undo],
        # Wrong token & foreign sentence on Undo and on edit
        [dict(good_emitted, token_order=9, value=False)],
        [valid_baum_edit, dict(good_emitted, token_order=9, value=False)],
        [dict(good_emitted, sentence_idx=2, value=False)],
        [valid_baum_edit, dict(good_emitted, sentence_idx=2, value=False)],
        [valid_baum_edit, {"row_id": 0, "sentence_idx": 2, "token_order": 9, "target_lemma": "Baum",
                           "column": "WordDestination", "value": "bad-tok"}],
        [valid_baum_edit, {"row_id": 0, "sentence_idx": 9, "token_order": 0, "target_lemma": "Baum",
                           "column": "WordDestination", "value": "bad-sent"}],
        # Invalid cell types on restore and on edit
        [valid_baum_edit, dict(good_emitted, value=False, restore=[{"row_id": 0, "values": [123, "1"]}])],
        [valid_baum_edit, {"row_id": 0, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                           "column": "WordSource", "value": 123}],
        [valid_baum_edit, {"row_id": 0, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                           "column": "WordDestination", "value": ["bad"]}],
        # Bad booleans
        [valid_baum_edit, {"row_id": 0, "sentence_idx": 2, "token_order": 0, "column": "_delete", "value": "false"}],
        [valid_baum_edit, {"row_id": 0, "sentence_idx": 2, "token_order": 0, "column": "_delete", "value": 1}],
        [valid_baum_edit, {"row_id": 0, "sentence_idx": 2, "token_order": 0, "overview": "false",
                           "column": "DeskSelected", "value": "1"}],
        [valid_baum_edit, {"row_id": True, "column": "_delete", "value": True}],
        # Duplicate & impossible restore positions
        [valid_baum_edit, dict(good_emitted, value=False,
                               restore=[good_emitted["restore"][0], good_emitted["restore"][0]])],
        [valid_baum_edit, dict(good_emitted, value=False,
                               restore=[{"row_id": 99, "values": list(good_emitted["restore"][0]["values"])}])],
        [valid_baum_edit, dict(good_emitted, value=False,
                               restore=[{"row_id": -1, "values": list(good_emitted["restore"][0]["values"])}])],
        # Double Delete & edit after Delete
        [
            valid_baum_edit,
            {"row_id": 0, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
             "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
             "column": "_delete", "value": True},
        ],
        [
            valid_baum_edit,
            {"row_id": 0, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
             "column": "_delete", "value": True},
            {"row_id": 0, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
             "column": "WordDestination", "value": "late"},
        ],
    ):
        with pytest.raises(StructuredError):
            core_edit_save(tsv_c, bad_batch, cfg, paths, fingerprint=fp_short, zid="20261227130010", language="de")
        raw_now, _, _, _, fp_now, _, _ = _step724_p3_independent_read(tsv_c)
        assert raw_now == raw_short and fp_now == fp_short, bad_batch

    # Altered inverse via real subprocess CLI exits 1 with INVALID_PAYLOAD and leaves bytes unchanged
    bad_cli_json = tmp_path / "r3cd" / "bad_altered_inverse.json"
    bad_cli_json.write_text(json.dumps([altered_haus_undo], ensure_ascii=False), encoding="utf-8")
    rc_bad, _, _, err_bad = _step724_p3_run_cli_edit_save(
        cfg_path, bad_cli_json, "20261227130010", "de", tsv_c, tmp_path / "r3cd" / "t"
    )
    assert rc_bad == 1 and err_bad["error_code"] == "INVALID_PAYLOAD"
    assert "TSV Undo lemma mismatch" in err_bad["message"]
    assert tsv_c.read_bytes() == raw_short

    # Unrepresentable blank renamed deletion & colliding shared-token deletion inverses reject pre-write
    tsv_col = results_dir / "20261227130011-r3col.de.tsv"
    save_tsv_rows_safely(
        tsv_col,
        [],
        headers,
        [
            ["0", "1", "Beim Haus.", "Beim", "bei", "pri", "1"],
            ["0", "1", "Beim Haus.", "Beim", "der", "art", "0"],
        ],
    )
    raw_col0, _, _, _, fp_col0, _, _ = _step724_p3_independent_read(tsv_col)
    for bad_inv_batch in (
        # Blank lemma before qualified Delete
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
             "column": "WordSource", "value": "   "},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
             "column": "_delete", "value": True},
        ],
        # Renamed deletion collides with surviving sibling (1, 0, der)
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
             "column": "WordSource", "value": "der"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
             "column": "_delete", "value": True},
        ],
        # Two renamed deletions collide with each other at (1, 0, neu)
        [
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
             "column": "WordSource", "value": "neu"},
            {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "bei",
             "column": "_delete", "value": True},
            {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der",
             "column": "WordSource", "value": "neu"},
            {"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "der",
             "column": "_delete", "value": True},
        ],
    ):
        with pytest.raises(StructuredError) as inv_exc:
            core_edit_save(
                tsv_col, bad_inv_batch, cfg, paths, fingerprint=fp_col0, zid="20261227130011", language="de"
            )
        assert inv_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert tsv_col.read_bytes() == raw_col0

    # 2. R3c: Missing, duplicate, and ambiguous headers all reject with exact bytes preserved
    hdr_cases: list[tuple[str, list[str], list[list[str]], list[dict[str, Any]]]] = [
        (
            "missing_lemma_for_target",
            ["TokenOrder", "SentenceSourceIndex", "WordDestination", "DeskSelected"],
            [["0", "1", "дом", "1"]],
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
              "column": "WordDestination", "value": "x"}],
        ),
        (
            "missing_coord_header",
            ["WordSource", "WordDestination", "DeskSelected"],
            [["Haus", "дом", "1"]],
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
              "column": "WordDestination", "value": "x"}],
        ),
        (
            "dup_wordsource",
            ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordSource", "WordDestination", "DeskSelected"],
            [["0", "1", "Haus", "Haus", "дом", "1"]],
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
              "column": "WordDestination", "value": "x"}],
        ),
        (
            "dup_wordsource_ci",
            ["TokenOrder", "SentenceSourceIndex", "WordSource", "wordsource", "WordDestination", "DeskSelected"],
            [["0", "1", "Haus", "Haus", "дом", "1"]],
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
              "column": "WordDestination", "value": "x"}],
        ),
        (
            "ambig_lemma_roles",
            ["TokenOrder", "SentenceSourceIndex", "WordSource", "Lemma", "WordDestination", "DeskSelected"],
            [["0", "1", "Haus", "Haus", "дом", "1"]],
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
              "column": "WordDestination", "value": "x"}],
        ),
        (
            "ambig_sent_roles",
            ["TokenOrder", "SentenceSourceIndex", "sentence_idx", "WordSource", "WordDestination", "DeskSelected"],
            [["0", "1", "1", "Haus", "дом", "1"]],
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
              "column": "WordDestination", "value": "x"}],
        ),
        (
            "ambig_tok_roles",
            ["TokenOrder", "token_order", "SentenceSourceIndex", "WordSource", "WordDestination", "DeskSelected"],
            [["0", "0", "1", "Haus", "дом", "1"]],
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
              "column": "WordDestination", "value": "x"}],
        ),
        (
            "ambig_sel_roles",
            ["TokenOrder", "SentenceSourceIndex", "WordSource", "WordDestination", "DeskSelected", "Selected"],
            [["0", "1", "Haus", "дом", "1", "0"]],
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
              "column": "WordDestination", "value": "x"}],
        ),
    ]
    for idx_h, (slug_h, bad_hdrs, bad_rows, bad_deltas) in enumerate(hdr_cases, start=20):
        tsv_h = results_dir / f"202612271300{idx_h}-{slug_h}.de.tsv"
        tsv_h.write_bytes(
            tsv_contracts.serialize_logical_tsv([], bad_hdrs, bad_rows, line_ending="\n").encode("utf-8")
        )
        raw_h0 = tsv_h.read_bytes()
        with pytest.raises(StructuredError):
            core_edit_save(tsv_h, bad_deltas, cfg, paths, zid=f"202612271300{idx_h}", language="de")
        assert tsv_h.read_bytes() == raw_h0, slug_h

    # Ambiguous custom mapped lemma header alongside WordSource also rejects with unchanged bytes
    amb_ini = tmp_path / "r3cd" / "amb_mapped.ini"
    amb_ini.write_text(
        "[fields]\nTokenOrder\nSentenceSourceIndex\nLemmaCol\nWordSource\nWordDestination\nDeskSelected\n\n"
        "[desk_columns]\nLemmaCol = lemma\nWordDestination = word_translation\nDeskSelected = selected\n\n"
        "[desk_editable]\neditable_columns = LemmaCol, WordSource, WordDestination, DeskSelected\n",
        encoding="utf-8",
    )
    _, cfg_amb, paths_amb, res_amb = _step724_p3_make_owned_tsv_env(tmp_path / "r3cd_amb", mapping_path=amb_ini)
    tsv_amb = res_amb / "20261227130030-ambmap.de.tsv"
    tsv_amb.write_bytes(
        tsv_contracts.serialize_logical_tsv(
            [], ["TokenOrder", "SentenceSourceIndex", "LemmaCol", "WordSource", "WordDestination", "DeskSelected"],
            [["0", "1", "Haus", "Haus", "дом", "1"]], line_ending="\n",
        ).encode("utf-8")
    )
    raw_amb0 = tsv_amb.read_bytes()
    with pytest.raises(StructuredError) as amb_exc:
        core_edit_save(
            tsv_amb,
            [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
              "column": "WordDestination", "value": "x"}],
            cfg_amb, paths_amb, zid="20261227130030", language="de",
        )
    assert amb_exc.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert tsv_amb.read_bytes() == raw_amb0

    # 3. R3d: Second writer between reads (stale fingerprint), failed atomic replacement, and v3 transfer guard
    tsv_d = results_dir / "20261227130031-r3d.de.tsv"
    save_tsv_rows_safely(tsv_d, [], headers, base_rows)
    _, _, _, _, fp_d0, _, _ = _step724_p3_independent_read(tsv_d)

    # Competing writer commits edit on Baum; Writer A fails with ROW_STALE and Writer B's edit survives
    res_writer_b = core_edit_save(
        tsv_d,
        [{"row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
          "column": "WordDestination", "value": "writer-b-edit"}],
        cfg, paths, fingerprint=fp_d0, zid="20261227130031", language="de",
    )
    raw_wb, _, _, rows_wb, fp_wb, _, _ = _step724_p3_independent_read(tsv_d)
    assert res_writer_b["fingerprint"] == fp_wb and rows_wb[1][5] == "writer-b-edit"
    with pytest.raises(StructuredError) as stale_exc:
        core_edit_save(
            tsv_d,
            [
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "WordSource", "value": "Heim"},
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "_delete", "value": True},
            ],
            cfg, paths, fingerprint=fp_d0, zid="20261227130031", language="de",
        )
    assert stale_exc.value.error_code == ErrorCode.ROW_STALE
    assert tsv_d.read_bytes() == raw_wb

    # Failed atomic replacement preserves prior bytes, cleans temp file, releases lock for next valid Save
    real_replace = os.replace
    fail_once = {"active": True}

    def _fail_replace_once(src, dst):
        if fail_once["active"] and Path(dst).resolve() == tsv_d.resolve():
            fail_once["active"] = False
            raise OSError("simulated atomic replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_replace_once)
    with pytest.raises(OSError, match="simulated atomic replace failure"):
        core_edit_save(
            tsv_d,
            [
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "WordSource", "value": "Heim"},
                {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                 "column": "_delete", "value": True},
            ],
            cfg, paths, fingerprint=fp_wb, zid="20261227130031", language="de",
        )
    assert tsv_d.read_bytes() == raw_wb
    assert not list(results_dir.glob(".kwtmp.*"))
    # Subsequent valid Save succeeds after failed replace (lock released cleanly)
    after_fail = core_edit_save(
        tsv_d,
        [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
          "column": "WordDestination", "value": "post-fail-ok"}],
        cfg, paths, fingerprint=fp_wb, zid="20261227130031", language="de",
    )
    _, _, _, rows_after_fail, fp_after_fail, _, _ = _step724_p3_independent_read(tsv_d)
    assert rows_after_fail[0][5] == "post-fail-ok" and after_fail["fingerprint"] == fp_after_fail

    # Versioned v3 Desk transfer TSV remains ineligible as a working file (direct AND CLI)
    v3_zid = "20261227130032"
    v3_session = {
        "session_zid": v3_zid,
        "source_language": "de",
        "target_language": "ru",
        "slug": "v3guard",
        "source_text": "Das Haus ist gross.",
    }
    v3_sentences = [{"sentence_index": 1, "sentence_source": "Das Haus ist gross."}]
    v3_words = [{
        "sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus",
        "word_destination": "дом", "selected": 1, "leitner_box": 1,
    }]
    v3_rows = [["0", "1", "Das Haus ist gross.", "Haus", "Haus", "дом", "1"]]
    v3_comment = tsv_contracts.build_desk_tsv_metadata_comment(
        session=v3_session,
        sentences=v3_sentences,
        words=v3_words,
        headers=headers,
        data_rows=v3_rows,
        overview_selections=[],
    )
    tsv_v3 = results_dir / f"{v3_zid}-v3guard.de.tsv"
    tsv_v3.write_bytes(
        tsv_contracts.serialize_logical_tsv([v3_comment], headers, v3_rows, line_ending="\n").encode("utf-8")
    )
    raw_v3 = tsv_v3.read_bytes()
    v3_delta = [
        {"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
         "column": "WordSource", "value": "Heim"},
    ]
    with pytest.raises(StructuredError) as v3_exc:
        core_edit_save(tsv_v3, v3_delta, cfg, paths, zid=v3_zid, language="de")
    assert v3_exc.value.error_code == ErrorCode.INVALID_STATE
    assert tsv_v3.read_bytes() == raw_v3

    v3_cli_json = tmp_path / "r3cd" / "v3_delta.json"
    v3_cli_json.write_text(json.dumps(v3_delta, ensure_ascii=False), encoding="utf-8")
    rc_v3, _, _, err_v3 = _step724_p3_run_cli_edit_save(
        cfg_path, v3_cli_json, v3_zid, "de", tsv_v3, tmp_path / "r3cd" / "t"
    )
    assert rc_v3 == 1 and err_v3["error_code"] == "INVALID_STATE"
    assert tsv_v3.read_bytes() == raw_v3


def _step723_p3_read_study_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    import csv

    raw_text = path.read_text(encoding="utf-8")
    with path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh, delimiter="\t"))
    assert rows and raw_text, f"Empty study artifact: {path}"
    headers = rows[0]
    return headers, [dict(zip(headers, r)) for r in rows[1:]]


def _step723_p3_http_raw(
    base_url: str, token: str, method: str, path: str, body: bytes | None = None
) -> tuple[int, dict[str, str], bytes]:
    import urllib.error
    import urllib.request

    req = urllib.request.Request(f"{base_url}{path}", data=body, method=method)
    req.add_header("X-API-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


def test_step723_phase3_a1_recovery_transfer_and_unproven_favorites_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 3 (A1/D2): Recovery transfers and unproven Favorites stay byte-identical across all producers."""
    import os
    import subprocess
    from types import SimpleNamespace
    import kardenwort_export_publication as export_pub
    import kardenwort_tsv_contracts as tsv_contracts

    with _AdminControllerFixture(tmp_path / "p3_a1", token="p3-a1-tok") as fx:
        db: KardenwortDB = fx.env["db"]
        adapter: SqliteStorageAdapter = fx.env["adapter"]
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]
        fav_dir = desk.resolve_favorites_output_dir(paths, cfg)
        fav_dir.mkdir(parents=True, exist_ok=True)
        cfg.set("settings", "send_to_anki_after_export", "false")
        cfg.set("settings", "save_to_favorites_on_export", "true")
        cfg.set("settings", "favorites_prefix", "")

        # 1. Valid siblings: unused flat destination + verified same-owner repeat stay legacy_flat
        valid_zid = "20261226024229"
        _step722_p4_seed_session(db, valid_zid, "valid-flat", "Fox", "lisa", lang="en", selected=0)
        res_valid1 = adapter.export_favorites(
            valid_zid, target_coordinates=[{"sentence_idx": 1, "token_order": 0}], language="en"
        )
        valid_path = Path(str(res_valid1["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert valid_path == fav_dir / f"{valid_zid}-valid-flat.en.tsv"
        assert res_valid1["destination_mode"] == "legacy_flat"
        assert res_valid1["destination_relocated"] is False
        _, valid_recs = _step723_p3_read_study_rows(valid_path)
        assert [r["WordSource"] for r in valid_recs] == ["Fox"]

        res_valid2 = adapter.export_favorites(
            valid_zid, target_coordinates=[{"sentence_idx": 1, "token_order": 0}], language="en"
        )
        valid_path2 = Path(str(res_valid2["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert os.path.samefile(valid_path, valid_path2)
        assert res_valid2["destination_mode"] == "legacy_flat"
        assert res_valid2["destination_reason"] == "verified_same_owner_repeat"

        # 2. A1 Core across HTTP /session/export, HTTP /api/v1/export, direct adapter, working TSV, CLI, project
        cat_zid = "20261226024227"
        dog_zid = "20261226024228"
        _step722_p4_seed_session(db, cat_zid, "lesson", "Cat", "kot", lang="en", selected=0)
        _step722_p4_seed_session(db, dog_zid, "lesson", "Dog", "sobaka", lang="en", selected=0)

        st_dl, _, dog_v3_bytes = _step723_p3_http_raw(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{dog_zid}/tsv")
        assert st_dl == 200 and len(dog_v3_bytes) > 0
        prospective_flat = fav_dir / f"{cat_zid}-lesson.en.tsv"
        prospective_flat.write_bytes(dog_v3_bytes)

        # HTTP /session/export preserves Dog transfer & writes Cat to owner_contained
        st_exp, pay_exp = _step722_p4_post_export(
            fx.base_url,
            fx.token,
            "/session/export",
            {
                "session_zid": cat_zid,
                "language": "en",
                "target_coordinates": [{"sentence_idx": 1, "token_order": 0}],
            },
        )
        assert st_exp == 200, pay_exp
        assert prospective_flat.read_bytes() == dog_v3_bytes
        cat_out = Path(str(pay_exp["data"]["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert cat_out.is_file() and not os.path.samefile(cat_out, prospective_flat)
        _, cat_recs = _step723_p3_read_study_rows(cat_out)
        assert [r["WordSource"] for r in cat_recs] == ["Cat"]
        assert pay_exp["data"].get("destination_mode") == "owner_contained"
        assert pay_exp["data"].get("destination_relocated") is True
        assert pay_exp["data"].get("destination_reason") == "protected_transfer_at_flat_destination"
        assert "_kardenwort_exports" not in str(pay_exp["data"].get("destination_reason"))

        # HTTP /api/v1/export (with required selected_row_ids) + direct adapter preserve Dog and update Cat's owned path
        st_v1, pay_v1 = _step722_p4_post_export(
            fx.base_url, fx.token, "/api/v1/export",
            {"session_zid": cat_zid, "language": "en", "selected_row_ids": [0]},
        )
        assert st_v1 == 200, pay_v1
        assert prospective_flat.read_bytes() == dog_v3_bytes
        cat_v1_out = Path(str(pay_v1["data"]["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert os.path.samefile(cat_v1_out, cat_out)

        res_direct = adapter.export_favorites(cat_zid, selected_row_ids=[0], language="en")
        assert prospective_flat.read_bytes() == dog_v3_bytes
        assert os.path.samefile(Path(str(res_direct["output"]).replace("SUCCESS: Exported to ", "").strip()), cat_out)

        # Dog recovery file MUST still re-import cleanly into a fresh SQLite session
        st_reimp, _, raw_reimp = _step723_p3_http_raw(
            fx.base_url,
            fx.token,
            "POST",
            "/api/v1/sessions/import-tsv?session_zid=20261226024230",
            body=prospective_flat.read_bytes(),
        )
        assert st_reimp == 200, (st_reimp, raw_reimp)
        reimp_bundle = db.get_session_bundle("20261226024230")
        assert reimp_bundle is not None and [w["lemma"] for w in reimp_bundle["words"]] == ["Dog"]

        # 3. Transfer variants: corrupt, duplicate-marker, historical v1/v2, unsupported v4/v5, stale-proof-claimed
        first_line, rest_bytes = dog_v3_bytes.split(b"\n", 1)
        hist_headers = [
            "SentenceSourceIndex", "TokenOrder", "SentenceSource", "Quotation", "WordSource", "DeskSelected"
        ]
        hist_row = ["1", "0", "Dog.", "Dog", "Dog", "1"]
        v1_obj = {
            "version": 1,
            "headers_sha256": tsv_contracts.compute_tsv_headers_sha256(hist_headers),
            "row_count": 1,
            "session": {
                "slug": "hv1", "source_language": "en", "target_language": "ru",
                "text_mode": "single", "source_raw_text": "Dog.",
            },
            "sentences": [{
                "sentence_index": 1, "sentence_source": "Dog.", "sentence_destination": None,
                "sentence_destination2": None, "sentence_source_ipa": None,
                "sentence_source_audio": None, "text_provenance": None,
            }],
            "rows": [{
                "ordinal": 0, "sentence_index": 1, "token_order": 0, "quotation": "Dog", "lemma": "Dog",
                "row_sha256": tsv_contracts.compute_tsv_row_sha256(hist_row, header_count=len(hist_headers)),
                "word_provenance": None,
            }],
        }
        v1_bytes = tsv_contracts.serialize_logical_tsv(
            [tsv_contracts.DESK_TSV_META_PREFIX + " " + json.dumps(v1_obj, separators=(",", ":"))],
            hist_headers,
            [hist_row],
        ).encode("utf-8")
        v2_bytes = tsv_contracts.serialize_logical_tsv(
            [tsv_contracts.DESK_TSV_META_PREFIX + " " + json.dumps(
                {**v1_obj, "version": 2, "overview_selections": []}, separators=(",", ":")
            )],
            hist_headers,
            [hist_row],
        ).encode("utf-8")
        variants = (
            ("20261226024231", "corrupt", dog_v3_bytes.replace(b"sobaka", b"TAMPER", 1)),
            ("20261226024232", "dup", first_line + b"\n" + first_line + b"\n" + rest_bytes),
            ("20261226024233", "hist-v1", v1_bytes),
            ("20261226024234", "hist-v2", v2_bytes),
            ("20261226024235", "v4-unsup", first_line.replace(b'"version":3', b'"version":4', 1) + b"\n" + rest_bytes),
            ("20261226024236", "v5-future", first_line.replace(b'"version":3', b'"version":5', 1) + b"\n" + rest_bytes),
        )
        for v_zid, v_slug, v_bytes in variants:
            _step722_p4_seed_session(db, v_zid, v_slug, "Cat", "kot", lang="en", selected=0)
            flat_v = fav_dir / f"{v_zid}-{v_slug}.en.tsv"
            flat_v.write_bytes(v_bytes)
            r_v = adapter.export_favorites(v_zid, selected_row_ids=[0], language="en")
            assert flat_v.read_bytes() == v_bytes, f"Variant {v_slug} was modified!"
            out_v = Path(str(r_v["output"]).replace("SUCCESS: Exported to ", "").strip())
            assert out_v.is_file() and not os.path.samefile(out_v, flat_v)
            assert r_v["destination_mode"] == "owner_contained"

        # 4. Stale-proof-claimed transfer: even if a valid .kwmeta claims that path, transfer check runs FIRST!
        stale_zid = "20261226024237"
        _step722_p4_seed_session(db, stale_zid, "stale-proof", "Cat", "kot", lang="en", selected=0)
        r_seed = adapter.export_favorites(stale_zid, selected_row_ids=[0], language="en")
        stale_flat = Path(str(r_seed["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert stale_flat == fav_dir / f"{stale_zid}-stale-proof.en.tsv"
        # Replace flat file with a recovery transfer AND fabricate matching .kwmeta proof for stale_zid!
        stale_flat.write_bytes(dog_v3_bytes)
        st_tr = os.lstat(stale_flat)
        canon_stale = export_pub.canonical_path_str(stale_flat)
        stale_plan = tsv_contracts.plan_session_export_destination(
            stale_zid, "stale-proof", "en", "", save_to_favorites=True,
            db_identity=export_pub.canonical_path_str(db.db_path),
        )
        export_pub._write_private_json_atomic(
            fav_dir,
            "proof",
            export_pub._dest_token(canon_stale),
            {
                "schema_version": 1,
                "owner": stale_plan["owner"],
                "canonical_dest": canon_stale,
                "operation_id": "stale_op",
                "st_dev": int(st_tr.st_dev),
                "st_ino": int(st_tr.st_ino),
                "size": len(dog_v3_bytes),
                "mtime_ns": int(st_tr.st_mtime_ns),
                "sha256": export_pub._sha256_bytes(dog_v3_bytes),
            },
            label="test stale proof",
        )
        r_after_stale = adapter.export_favorites(stale_zid, selected_row_ids=[0], language="en")
        assert stale_flat.read_bytes() == dog_v3_bytes
        out_stale = Path(str(r_after_stale["output"]).replace("SUCCESS: Exported to ", "").strip())
        assert not os.path.samefile(out_stale, stale_flat)
        assert r_after_stale["destination_mode"] == "owner_contained"

        # 5. Bounded-path (owner_contained) occupied by transfer -> REFUSED with INVALID_STATE, selected=0, 0 dispatch
        bnd_zid = "20261226024238-suf"
        _step722_p4_seed_session(db, bnd_zid, "bounded-tr", "Cat", "kot", lang="en", selected=0)
        bnd_plan = tsv_contracts.plan_session_export_destination(
            bnd_zid, "bounded-tr", "en", "", save_to_favorites=True,
            db_identity=export_pub.canonical_path_str(db.db_path),
        )
        bnd_target = fav_dir.joinpath(*bnd_plan["owner_rel_parts"])
        bnd_target.parent.mkdir(parents=True, exist_ok=True)
        bnd_target.write_bytes(dog_v3_bytes)
        dispatch_hits: list[Any] = []
        monkeypatch.setattr(desk, "run_detached_import", lambda *a, **kw: (dispatch_hits.append(a) or (42, "log")))
        with pytest.raises(StructuredError) as bnd_err:
            adapter.export_favorites(bnd_zid, selected_row_ids=[0], language="en", send_to_anki_override=True)
        assert bnd_err.value.error_code == ErrorCode.INVALID_STATE
        assert bnd_target.read_bytes() == dog_v3_bytes
        assert db.get_words_by_session(bnd_zid)[0]["selected"] == 0
        assert dispatch_hits == []

        # 6. Project destination occupied by transfer -> transfer preserved, BOTH project TSV and JSON move together!
        proj_id = db.create_project(title="ProjA1", slug="proj-a1", description="ProjA1 desc")
        assert db.link_session_to_project(proj_id, cat_zid) is True
        proj_flat_tsv = fav_dir / f"{proj_id}-proj-a1.en.tsv"
        proj_flat_tsv.write_bytes(dog_v3_bytes)
        agg_res = aggregate_project_materials(proj_id, config=cfg, resolved_paths=paths, language="en")
        assert proj_flat_tsv.read_bytes() == dog_v3_bytes
        agg_tsv = Path(agg_res["tsv_path"])
        agg_json = Path(agg_res["json_path"])
        assert agg_tsv.is_file() and agg_json.is_file()
        assert agg_tsv.parent == agg_json.parent
        assert agg_tsv.stem == agg_json.stem
        assert not os.path.samefile(agg_tsv, proj_flat_tsv)
        assert agg_res["destination_mode"] == "owner_contained"
        assert agg_res["destination_relocated"] is True
        assert not (fav_dir / f"{proj_id}-proj-a1.en.json").exists()

        # CLI cmd_export_project_deck also honors unified paired ownership
        cli_cfg_path = tmp_path / "cli_a1.ini"
        kw_ws = tmp_path / "kw_ws_a1"
        kw_ws.mkdir(exist_ok=True)
        (kw_ws / "config.ini").write_text("[settings]\ndefault_language = en\n", encoding="utf-8")
        cli_cfg_path.write_text(
            f"[environment]\nkardenwort_workspace = {kw_ws}\n"
            f"[project_structure]\ngenerated_results_dir = {paths['results_dir']}\n"
            f"[storage]\nbackend = sqlite\nsqlite_db_path = {db.db_path}\n"
            f"[settings]\ndefault_language = en\nfavorites_output_dir = {fav_dir}\n"
            f"anki_mapping_file = {paths['anki_mapping_file']}\n"
            f"save_to_favorites_on_export = true\nsend_to_anki_after_export = false\n",
            encoding="utf-8",
        )
        proj_args = SimpleNamespace(
            config=cli_cfg_path, project_id=proj_id, language="en", send_to_anki=False, zid=None, json_output=True
        )
        with pytest.raises(SystemExit) as proj_exit:
            desk.cmd_export_project_deck(proj_args)
        assert proj_exit.value.code == 0
        assert proj_flat_tsv.read_bytes() == dog_v3_bytes

        # 7. CLI cmd_export_selected & cmd_import_selected protect transfer at flat destination
        cli_zid = "20261226024239"
        _step722_p4_seed_session(db, cli_zid, "cli-sel", "Cat", "kot", lang="en", selected=1)
        cli_flat = fav_dir / f"{cli_zid}-cli-sel.en.tsv"
        cli_flat.write_bytes(dog_v3_bytes)
        sel_args = SimpleNamespace(config=cli_cfg_path, language="en", files=[cli_zid], trace_id=None, pause=False)
        desk.cmd_export_selected(sel_args)
        assert cli_flat.read_bytes() == dog_v3_bytes
        assert dispatch_hits == []
        desk.cmd_import_selected(sel_args)
        assert cli_flat.read_bytes() == dog_v3_bytes
        assert len(dispatch_hits) == 1

        # 8. Upgrade visibility: pre-upgrade unproven Favorites file (no .kwmeta) stays byte-identical,
        #    new output relocates to bounded owner dir, reports destination_mode & reason, importer finds it,
        #    and export.js surfaces the relocation notice without leaking private paths!
        upg_zid = "20261226024240"
        _step722_p4_seed_session(db, upg_zid, "pre-upgrade", "Cat", "kot", lang="en", selected=0)
        old_flat = fav_dir / f"{upg_zid}-pre-upgrade.en.tsv"
        old_pre_bytes = b"TokenOrder\tWordSource\tWordDestination\tDeskSelected\n0\tOldCat\told-kot\t1\n"
        old_flat.write_bytes(old_pre_bytes)
        dispatch_hits.clear()
        res_upg = adapter.export_favorites(upg_zid, selected_row_ids=[0], language="en", send_to_anki_override=True)
        assert old_flat.read_bytes() == old_pre_bytes
        relocated_path = Path(res_upg["tsv"])
        assert relocated_path.is_file() and not os.path.samefile(relocated_path, old_flat)
        assert res_upg["destination_mode"] == "owner_contained"
        assert res_upg["destination_relocated"] is True
        assert res_upg["destination_reason"] == "unproven_or_foreign_flat_destination"
        assert len(dispatch_hits) == 1
        imp_input = Path(dispatch_hits[0][0])
        assert imp_input.is_file() and "Cat" in imp_input.read_text(encoding="utf-8")

        # Verify web/js/features/export.js surfaces relocation message cleanly (zero private paths)
        export_js_src = (ROOT_DIR / "web" / "js" / "features" / "export.js").read_text(encoding="utf-8")
        node_probe = (
            "const vm = require('vm');\n"
            "const ctx = { window: {} };\n"
            "vm.runInNewContext(" + json.dumps(export_js_src) + ", ctx);\n"
            "const out = ctx.window.ExportOperation.classify({ ok: true, data: { status: 'success', data: "
            + json.dumps({
                "session_zid": upg_zid,
                "delivery_state": "favorites_saved",
                "exported_count": 1,
                "destination_mode": "owner_contained",
                "destination_relocated": True,
                "destination_reason": "unproven_or_foreign_flat_destination",
            })
            + " } }, { session: " + json.dumps(upg_zid) + " });\n"
            "process.stdout.write(JSON.stringify(out));\n"
        )
        node_res = subprocess.run(["node", "-e", node_probe], capture_output=True, text=True, check=True, timeout=10)
        ui_out = json.loads(node_res.stdout)
        assert ui_out["phase"] == "succeeded"
        assert "separate owner folder" in ui_out["message"]
        assert "_kardenwort_exports" not in ui_out["message"]
        assert str(fav_dir) not in ui_out["message"]


def test_step723_phase3_a3_colliding_sources_companions_boundaries_and_crash_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 3 (A3/D2): Colliding sources, paired companions, boundaries, faults & crash window."""
    import os
    import sys
    import uuid
    from types import SimpleNamespace
    import kardenwort_export_publication as export_pub
    import kardenwort_tsv_contracts as tsv_contracts
    from kardenwort_desk import core_export, load_tsv_rows, save_tsv_rows_safely

    env = _make_project_env(tmp_path / "p3_a3")
    cfg = env["config"]
    paths = dict(env["resolved_paths"], storage_backend="tsv")
    cfg.set("storage", "backend", "tsv")
    cfg.set("settings", "favorites_prefix", "")
    cfg.set("settings", "send_to_anki_after_export", "false")
    cfg.set("settings", "save_to_favorites_on_export", "true")
    cfg.set("settings", "copy_source_txt_to_favorites_on_export", "true")
    fav_dir = env["favorites_dir"]

    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource",
        "Quotation", "WordSource", "WordDestination", "DeskSelected",
    ]
    base_name = "20261226024227-lesson.en.tsv"
    dir_a = tmp_path / "dirA"
    dir_b = tmp_path / "dirB"
    dir_a.mkdir()
    dir_b.mkdir()
    tsv_a = dir_a / base_name
    tsv_b = dir_b / base_name
    save_tsv_rows_safely(
        tsv_a, [], headers,
        [
            ["0", "1", "Cat Other.", "Cat", "Cat", "kot", "0"],
            ["1", "1", "Cat Other.", "Other", "Other", "drugoi", "0"],
        ],
    )
    save_tsv_rows_safely(
        tsv_b, [], headers,
        [
            ["0", "1", "Dog Other.", "Dog", "Dog", "sobaka", "0"],
            ["1", "1", "Dog Other.", "Other", "Other", "drugoi", "0"],
        ],
    )
    (dir_a / "20261226024227-lesson.en.txt").write_text("Source A text.\n", encoding="utf-8")
    (dir_a / "20261226024227-other.txt").write_text("UNRELATED SIBLING A\n", encoding="utf-8")
    (dir_a / "20261226024227-lesson.ru.txt").write_text("TRANSLATION SIDECAR A\n", encoding="utf-8")
    (dir_b / "20261226024227-lesson.en.txt").write_text("Source B text.\n", encoding="utf-8")

    # 1. A/B/A order: both owners and their companion TXTs survive independently; unrelated same-ZID TXTs untouched
    res_a1 = core_export(tsv_a, [0], cfg, paths, zid="20261226024227", language="en")
    path_a1 = Path(str(res_a1["output"]).replace("SUCCESS: Exported to ", "").strip())
    comp_a1 = Path(res_a1["companion_txt"])
    res_b1 = core_export(tsv_b, [0], cfg, paths, zid="20261226024227", language="en")
    path_b1 = Path(str(res_b1["output"]).replace("SUCCESS: Exported to ", "").strip())
    comp_b1 = Path(res_b1["companion_txt"])
    res_a2 = core_export(tsv_a, [0], cfg, paths, zid="20261226024227", language="en")
    path_a2 = Path(str(res_a2["output"]).replace("SUCCESS: Exported to ", "").strip())

    assert not os.path.samefile(path_a1, path_b1)
    assert not os.path.samefile(comp_a1, comp_b1)
    assert path_b1.parent == comp_b1.parent and path_b1.stem == comp_b1.stem
    assert os.path.samefile(path_a1, path_a2)
    _, recs_a = _step723_p3_read_study_rows(path_a2)
    _, recs_b = _step723_p3_read_study_rows(path_b1)
    assert [r["WordSource"] for r in recs_a] == ["Cat"]
    assert [r["WordSource"] for r in recs_b] == ["Dog"]
    assert comp_a1.read_text(encoding="utf-8") == "Source A text.\n"
    assert comp_b1.read_text(encoding="utf-8") == "Source B text.\n"
    assert not (fav_dir / "20261226024227-other.txt").exists()
    assert not (fav_dir / "20261226024227-lesson.ru.txt").exists()

    # 2. B/A/B order in a fresh Favorites dir + foreign companion TXT forces BOTH TSV & TXT to paired bounded stem!
    fav_bab = tmp_path / "fav_bab"
    paths_bab = dict(paths, favorites_output_dir=fav_bab)
    res_b_f = core_export(tsv_b, [0], cfg, paths_bab, zid="20261226024227", language="en")
    res_a_f = core_export(tsv_a, [0], cfg, paths_bab, zid="20261226024227", language="en")
    res_b_f2 = core_export(tsv_b, [0], cfg, paths_bab, zid="20261226024227", language="en")
    assert Path(res_b_f["tsv"]) == fav_bab / base_name
    assert os.path.samefile(Path(res_b_f["tsv"]), Path(res_b_f2["tsv"]))
    assert not os.path.samefile(Path(res_a_f["tsv"]), Path(res_b_f["tsv"]))
    assert [r["WordSource"] for r in _step723_p3_read_study_rows(Path(res_a_f["tsv"]))[1]] == ["Cat"]
    assert [r["WordSource"] for r in _step723_p3_read_study_rows(Path(res_b_f2["tsv"]))[1]] == ["Dog"]

    fav_comp_occ = tmp_path / "fav_comp_occ"
    fav_comp_occ.mkdir()
    foreign_txt = fav_comp_occ / "20261226024227-lesson.en.txt"
    foreign_txt.write_text("FOREIGN-TXT-OWNER\n", encoding="utf-8")
    res_pair_move = core_export(
        tsv_a, [0], cfg, dict(paths, favorites_output_dir=fav_comp_occ), zid="20261226024227", language="en"
    )
    assert foreign_txt.read_text(encoding="utf-8") == "FOREIGN-TXT-OWNER\n"
    assert not (fav_comp_occ / base_name).exists(), "TSV must move together with companion TXT!"
    moved_tsv = Path(res_pair_move["tsv"])
    moved_txt = Path(res_pair_move["companion_txt"])
    assert moved_tsv.parent == moved_txt.parent and moved_tsv.stem == moved_txt.stem
    assert moved_txt.read_text(encoding="utf-8") == "Source A text.\n"

    # 3. Disabled Favorites NEVER creates favorites/ directory (both TSV and SQLite); disabled TXT copies zero TXT
    absent_fav = tmp_path / "never_created_favorites"
    cfg_nofav = configparser.ConfigParser(interpolation=None)
    for sec in cfg.sections():
        cfg_nofav.add_section(sec)
        for k, v in cfg.items(sec):
            cfg_nofav.set(sec, k, v)
    cfg_nofav.set("settings", "save_to_favorites_on_export", "false")
    res_nofav = core_export(
        tsv_a, [0], cfg_nofav, dict(paths, favorites_output_dir=absent_fav), zid="20261226024227", language="en"
    )
    assert res_nofav["delivery_state"] == "ready"
    assert not absent_fav.exists()

    cfg_notxt = configparser.ConfigParser(interpolation=None)
    for sec in cfg.sections():
        cfg_notxt.add_section(sec)
        for k, v in cfg.items(sec):
            cfg_notxt.set(sec, k, v)
    cfg_notxt.set("settings", "copy_source_txt_to_favorites_on_export", "false")
    fav_notxt = tmp_path / "fav_notxt"
    res_notxt = core_export(
        tsv_a, [0], cfg_notxt, dict(paths, favorites_output_dir=fav_notxt), zid="20261226024227", language="en"
    )
    assert "companion_txt" not in res_notxt
    assert list(fav_notxt.rglob("*.txt")) == []

    # 4. External edit & identical-bytes new-identity (new st_ino) replacement are NOT silently adopted!
    fav_id = tmp_path / "fav_identity"
    paths_id = dict(paths, favorites_output_dir=fav_id)
    r_id1 = core_export(tsv_a, [0], cfg_notxt, paths_id, zid="20261226024227", language="en")
    flat_id = Path(r_id1["tsv"])
    assert flat_id == fav_id / base_name
    exact_bytes = flat_id.read_bytes()
    # Replace with IDENTICAL BYTES under a NEW file identity (delete + recreate via fresh file)
    alt_holder = tmp_path / "recreated_same_bytes.tmp"
    alt_holder.write_bytes(exact_bytes)
    os.unlink(flat_id)
    os.replace(alt_holder, flat_id)
    r_id2 = core_export(tsv_a, [0], cfg_notxt, paths_id, zid="20261226024227", language="en")
    assert flat_id.read_bytes() == exact_bytes
    assert not os.path.samefile(Path(r_id2["tsv"]), flat_id)
    assert r_id2["destination_mode"] == "owner_contained"

    # External edit of bounded owned file refuses with INVALID_STATE (never overwrites!)
    bounded_id_path = Path(r_id2["tsv"])
    edited_bytes = bounded_id_path.read_bytes() + b"# user note\n"
    bounded_id_path.write_bytes(edited_bytes)
    with pytest.raises(StructuredError) as ext_err:
        core_export(tsv_a, [0], cfg_notxt, paths_id, zid="20261226024227", language="en")
    assert ext_err.value.error_code == ErrorCode.INVALID_STATE
    assert bounded_id_path.read_bytes() == edited_bytes

    # 5. Hardlinked targets at BOTH flat AND bounded destinations refuse with INVALID_STATE (never divert!)
    fav_hl = tmp_path / "fav_hl"
    fav_hl.mkdir()
    hl_src = tmp_path / "hardlink_external.tsv"
    hl_src.write_text("KEEP-ME\n", encoding="utf-8")
    os.link(hl_src, fav_hl / base_name)
    with pytest.raises(StructuredError) as hl_flat_err:
        core_export(
            tsv_a, [0], cfg_notxt, dict(paths, favorites_output_dir=fav_hl),
            zid="20261226024227", language="en",
        )
    assert hl_flat_err.value.error_code == ErrorCode.INVALID_STATE
    assert hl_src.read_text(encoding="utf-8") == "KEEP-ME\n"
    assert not (fav_hl / "_kardenwort_exports").exists()

    # Hardlinked target at bounded (owner_contained) destination ALSO refuses with INVALID_STATE
    hl_bnd_plan = tsv_contracts.plan_tsv_working_export_destination(
        tsv_a.name, canonical_source_path=export_pub.canonical_path_str(tsv_a),
        lang="en", fav_prefix="", save_to_favorites=True,
    )
    fav_hl_bnd = tmp_path / "fav_hl_bnd"
    fav_hl_bnd.mkdir()
    (fav_hl_bnd / base_name).write_text("UNRELATED-FLAT\n", encoding="utf-8")
    hl_bnd_target = fav_hl_bnd.joinpath(*hl_bnd_plan["study"]["owner_rel_parts"])
    hl_bnd_target.parent.mkdir(parents=True, exist_ok=True)
    os.link(hl_src, hl_bnd_target)
    with pytest.raises(StructuredError) as hl_bnd_err:
        core_export(
            tsv_a, [0], cfg_notxt, dict(paths, favorites_output_dir=fav_hl_bnd),
            zid="20261226024227", language="en",
        )
    assert hl_bnd_err.value.error_code == ErrorCode.INVALID_STATE
    assert hl_src.read_text(encoding="utf-8") == "KEEP-ME\n"

    # Corrupt .kwmeta proof at bounded owned destination refuses adoption with INVALID_STATE
    fav_corrupt_meta = tmp_path / "fav_corrupt_meta"
    r_cm = core_export(
        tsv_a, [0], cfg_notxt, dict(paths, favorites_output_dir=fav_corrupt_meta),
        zid="20261226024227", language="en",
    )
    cm_dest = Path(r_cm["tsv"])
    cm_proof = export_pub.read_ownership_proof(fav_corrupt_meta, export_pub.canonical_path_str(cm_dest))
    assert cm_proof["status"] == "valid"
    cm_proof["path"].write_text("{CORRUPT-JSON", encoding="utf-8")
    cm_orig_bytes = cm_dest.read_bytes()
    r_cm2 = core_export(
        tsv_a, [0], cfg_notxt, dict(paths, favorites_output_dir=fav_corrupt_meta),
        zid="20261226024227", language="en",
    )
    assert cm_dest.read_bytes() == cm_orig_bytes
    assert not os.path.samefile(Path(r_cm2["tsv"]), cm_dest) and r_cm2["destination_mode"] == "owner_contained"

    # 6. Two distinct SQLite databases sharing ONE favorites/ directory stay isolated
    shared_fav = tmp_path / "shared_two_dbs_fav"
    env_db1 = _make_project_env(tmp_path / "db1_env")
    env_db2 = _make_project_env(tmp_path / "db2_env")
    env_db1["resolved_paths"]["favorites_output_dir"] = shared_fav
    env_db2["resolved_paths"]["favorites_output_dir"] = shared_fav
    _step722_p4_seed_session(env_db1["db"], "20261226024250", "shared", "CatDB1", "k1", lang="en", selected=1)
    _step722_p4_seed_session(env_db2["db"], "20261226024250", "shared", "DogDB2", "d2", lang="en", selected=1)
    r_db1 = env_db1["adapter"].export_favorites("20261226024250", selected_row_ids=[0], language="en")
    r_db2 = env_db2["adapter"].export_favorites("20261226024250", selected_row_ids=[0], language="en")
    p_db1, p_db2 = Path(r_db1["tsv"]), Path(r_db2["tsv"])
    assert not os.path.samefile(p_db1, p_db2)
    assert [r["WordSource"] for r in _step723_p3_read_study_rows(p_db1)[1]] == ["CatDB1"]
    assert [r["WordSource"] for r in _step723_p3_read_study_rows(p_db2)[1]] == ["DogDB2"]

    # 7. Windows NTFS directory junction refused BEFORE .resolve() + execute_selected_pipeline external TSV
    if sys.platform == "win32":
        import _winapi

        real_outside = tmp_path / "outside_dir"
        real_outside.mkdir()
        junc_fav = tmp_path / "junc_fav_root"
        junc_fav.mkdir()
        junc_sub = junc_fav / "_kardenwort_exports"
        _winapi.CreateJunction(str(real_outside), str(junc_sub))
        try:
            with pytest.raises(StructuredError) as junc_err:
                core_export(
                    tsv_a, [0], cfg_notxt, dict(paths, favorites_output_dir=junc_fav),
                    zid="20261226024227", language="en",
                )
            assert junc_err.value.error_code == ErrorCode.INVALID_STATE
            # Junction as source parent in execute_selected_pipeline is refused before .resolve()!
            junc_src_dir = tmp_path / "junc_src_dir"
            _winapi.CreateJunction(str(dir_a), str(junc_src_dir))
            try:
                with pytest.raises(StructuredError) as src_junc_err:
                    core_export(
                        junc_src_dir / base_name, [0], cfg_notxt, paths_id, zid="20261226024227", language="en"
                    )
                assert src_junc_err.value.error_code == ErrorCode.INVALID_STATE
            finally:
                os.rmdir(junc_src_dir)
        finally:
            os.rmdir(junc_sub)

    # External TSV passed to cmd_export_selected under SQLite backend routes to execute_export
    ext_tsv = tmp_path / "ext_cli_dir" / "20261226024250-ext-only.en.tsv"
    ext_tsv.parent.mkdir()
    save_tsv_rows_safely(
        ext_tsv, [], headers, [["0", "1", "ExternalWord.", "ExternalWord", "ExternalWord", "vnesh", "1"]]
    )
    ext_fav = tmp_path / "ext_cli_fav"
    kw_ws = tmp_path / "kw_ws_ext"
    kw_ws.mkdir()
    (kw_ws / "config.ini").write_text("[settings]\ndefault_language = en\n", encoding="utf-8")
    ext_cfg_path = tmp_path / "ext_cli.ini"
    ext_cfg_path.write_text(
        f"[environment]\nkardenwort_workspace = {kw_ws}\n"
        f"[project_structure]\ngenerated_results_dir = {env_db1['results_dir']}\n"
        f"[storage]\nbackend = sqlite\nsqlite_db_path = {env_db1['db'].db_path}\n"
        f"[settings]\ndefault_language = en\nfavorites_output_dir = {ext_fav}\n"
        f"anki_mapping_file = {env_db1['resolved_paths']['anki_mapping_file']}\n"
        f"save_to_favorites_on_export = true\nsend_to_anki_after_export = false\n",
        encoding="utf-8",
    )
    desk.cmd_export_selected(
        SimpleNamespace(config=ext_cfg_path, language="en", files=[str(ext_tsv)], trace_id=None, pause=False)
    )
    ext_out = ext_fav / ext_tsv.name
    assert ext_out.is_file()
    assert [r["WordSource"] for r in _step723_p3_read_study_rows(ext_out)[1]] == ["ExternalWord"]

    # Direct save_tsv_rows_safely(..., purpose=STUDY) protects foreign existing files
    direct_foreign = tmp_path / "direct_study_foreign.en.tsv"
    direct_foreign.write_text("FOREIGN-DATA\n", encoding="utf-8")
    with pytest.raises(StructuredError) as dir_study_err:
        save_tsv_rows_safely(
            direct_foreign, [], headers, [["0", "1", "S.", "W", "W", "t", "1"]],
            purpose=tsv_contracts.TSV_WRITE_PURPOSE_STUDY,
        )
    assert dir_study_err.value.error_code == ErrorCode.INVALID_STATE
    assert direct_foreign.read_text(encoding="utf-8") == "FOREIGN-DATA\n"

    # 8. Fixed created_by_us cleanup on FileExistsError in BOTH _stage_bytes_exclusive & save_tsv_rows_safely
    fixed_hex = "deadbeef1234"
    collide_target = tmp_path / "collide_working.en.tsv"
    existing_tmp = collide_target.parent / f".kwtmp.{os.getpid()}.{fixed_hex}.tmp"
    existing_tmp.write_bytes(b"COMPETING-WRITER-SCRATCH")
    with monkeypatch.context() as mp:
        mp.setattr(uuid, "uuid4", lambda: SimpleNamespace(hex=fixed_hex + "0" * 20))
        with pytest.raises(FileExistsError):
            desk._stage_bytes_exclusive(collide_target, b"NEW-DATA")
        assert existing_tmp.read_bytes() == b"COMPETING-WRITER-SCRATCH"
        with pytest.raises(FileExistsError):
            save_tsv_rows_safely(collide_target, [], headers, [["0", "1", "S.", "W", "W", "t", "1"]])
        assert existing_tmp.read_bytes() == b"COMPETING-WRITER-SCRATCH"
    existing_tmp.unlink()

    # 9. Competing fresh-name win at actual os.link boundary WITH send_to_anki=False
    fav_race_pub = tmp_path / "fav_race_pub"
    env_r = _make_project_env(tmp_path / "race_pub_env")
    env_r["resolved_paths"]["favorites_output_dir"] = fav_race_pub
    race_zid = "20261226024255"
    _step722_p4_seed_session(env_r["db"], race_zid, "race-win", "Loser", "l", lang="en", selected=0)
    orig_os_link = os.link

    def _competing_winner_link(src, dst):
        Path(dst).write_bytes(b"COMPETING-WINNER-BYTES")
        return orig_os_link(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "link", _competing_winner_link)
        with pytest.raises(StructuredError) as win_err:
            env_r["adapter"].export_favorites(
                race_zid, selected_row_ids=[0], language="en", send_to_anki_override=False
            )
    assert win_err.value.error_code == ErrorCode.INVALID_STATE
    winner_file = fav_race_pub / f"{race_zid}-race-win.en.tsv"
    assert winner_file.read_bytes() == b"COMPETING-WINNER-BYTES"
    assert env_r["db"].get_words_by_session(race_zid)[0]["selected"] == 0

    # 10. Proof-write failure after single-file publish preserves artifact, reports partial effects, blocks adoption
    fav_pf = tmp_path / "fav_proof_fail"
    pf_zid = "20261226024256"
    env_r["resolved_paths"]["favorites_output_dir"] = fav_pf
    _step722_p4_seed_session(env_r["db"], pf_zid, "proof-fail", "ProofWord", "pw", lang="en", selected=0)
    orig_write_priv = export_pub._write_private_json_atomic

    def _fail_final_proof(root_dir, kind, token, payload, *, label):
        if kind == "proof":
            raise PermissionError("Simulated .kwmeta proof write denial")
        return orig_write_priv(root_dir, kind, token, payload, label=label)

    with monkeypatch.context() as mp:
        mp.setattr(export_pub, "_write_private_json_atomic", _fail_final_proof)
        with pytest.raises(StructuredError) as pf_err:
            env_r["adapter"].export_favorites(
                pf_zid, selected_row_ids=[0], language="en", send_to_anki_override=False
            )
    assert pf_err.value.error_code == ErrorCode.DESK_FAILED
    pf_effects = (pf_err.value.details or {}).get("export_effects") or {}
    pf_pub = Path(str(pf_effects.get("published_artifact") or ""))
    assert pf_pub.is_file() and "ProofWord" in pf_pub.read_text(encoding="utf-8")
    assert env_r["db"].get_words_by_session(pf_zid)[0]["selected"] == 0
    # Next export MUST NOT silently adopt the unproven file (moves to bounded owner dir instead!)
    pf_bytes = pf_pub.read_bytes()
    r_pf_next = env_r["adapter"].export_favorites(
        pf_zid, selected_row_ids=[0], language="en", send_to_anki_override=False
    )
    assert pf_pub.read_bytes() == pf_bytes
    assert r_pf_next["destination_mode"] == "owner_contained" and r_pf_next["destination_relocated"] is True

    # 11. Crash-window recovery:
    #     (a) Crash between public claim and .kwmeta finalization (st_nlink == 1, .kwpend present)
    #     (b) Crash between os.link and unlinking staged_path (st_nlink == 2, staged_path in .m/s/ matches .kwpend)
    fav_cr = tmp_path / "fav_crash"
    env_r["resolved_paths"]["favorites_output_dir"] = fav_cr
    cr1_zid = "20261226024257"
    _step722_p4_seed_session(env_r["db"], cr1_zid, "crash-proof", "CrashOne", "c1", lang="en", selected=0)
    r_cr1 = env_r["adapter"].export_favorites(cr1_zid, selected_row_ids=[0], language="en")
    cr1_dest = Path(r_cr1["tsv"])
    cr1_canon = export_pub.canonical_path_str(cr1_dest)
    cr1_tok = export_pub._dest_token(cr1_canon)
    cr1_proof = export_pub.read_ownership_proof(fav_cr, cr1_canon)
    assert cr1_proof["status"] == "valid"
    cr1_bytes = cr1_dest.read_bytes()
    # Simulate crash between publish and proof write: delete .kwmeta, leave valid .kwpend!
    cr1_proof["path"].unlink()
    orig_write_priv(
        fav_cr,
        "pending",
        cr1_tok,
        {
            "schema_version": 1,
            "owner": cr1_proof["data"]["owner"],
            "canonical_dest": cr1_canon,
            "operation_id": "crash_op_1",
            "staged_path": "",
            "expected_size": len(cr1_bytes),
            "expected_sha256": export_pub._sha256_bytes(cr1_bytes),
        },
        label="crash1 pending",
    )
    r_cr1_rec = env_r["adapter"].export_favorites(cr1_zid, selected_row_ids=[0], language="en")
    assert os.path.samefile(Path(r_cr1_rec["tsv"]), cr1_dest)
    assert r_cr1_rec["destination_mode"] == "legacy_flat"
    assert export_pub.read_ownership_proof(fav_cr, cr1_canon)["status"] == "valid"

    # (b) Simulate crash between os.link(staged, dest) and unlinking staged_path (st_nlink == 2)
    cr2_zid = "20261226024258"
    _step722_p4_seed_session(env_r["db"], cr2_zid, "crash-link", "CrashTwo", "c2", lang="en", selected=0)
    r_cr2 = env_r["adapter"].export_favorites(cr2_zid, selected_row_ids=[0], language="en")
    cr2_dest = Path(r_cr2["tsv"])
    cr2_canon = export_pub.canonical_path_str(cr2_dest)
    cr2_tok = export_pub._dest_token(cr2_canon)
    cr2_proof = export_pub.read_ownership_proof(fav_cr, cr2_canon)
    cr2_bytes = cr2_dest.read_bytes()
    cr2_proof["path"].unlink()
    staged_leftover, _ = export_pub._private_meta_path(fav_cr, "staging", "crash_leftover", label="crash2 stage")
    staged_leftover.parent.mkdir(parents=True, exist_ok=True)
    os.link(cr2_dest, staged_leftover)
    assert os.lstat(cr2_dest).st_nlink == 2
    orig_write_priv(
        fav_cr,
        "pending",
        cr2_tok,
        {
            "schema_version": 1,
            "owner": cr2_proof["data"]["owner"],
            "canonical_dest": cr2_canon,
            "operation_id": "crash_op_2",
            "staged_path": str(staged_leftover),
            "expected_size": len(cr2_bytes),
            "expected_sha256": export_pub._sha256_bytes(cr2_bytes),
        },
        label="crash2 pending",
    )
    # Same owner recovers cleanly: unlinks staged_leftover, confirms st_nlink == 1, finalizes .kwmeta!
    r_cr2_rec = env_r["adapter"].export_favorites(cr2_zid, selected_row_ids=[0], language="en")
    assert os.path.samefile(Path(r_cr2_rec["tsv"]), cr2_dest)
    assert r_cr2_rec["destination_mode"] == "legacy_flat"
    assert not staged_leftover.exists()
    assert os.lstat(cr2_dest).st_nlink == 1
    assert export_pub.read_ownership_proof(fav_cr, cr2_canon)["status"] == "valid"

    # Real foreign hardlink (outside .m/s/) STILL fails closed with INVALID_STATE!
    foreign_hl_copy = tmp_path / "foreign_hl_target.tsv"
    os.link(cr2_dest, foreign_hl_copy)
    with pytest.raises(StructuredError) as real_hl_err:
        env_r["adapter"].export_favorites(cr2_zid, selected_row_ids=[0], language="en")
    assert real_hl_err.value.error_code == ErrorCode.INVALID_STATE
    foreign_hl_copy.unlink()
    assert len(load_tsv_rows(tsv_a)[2]) == 2


def test_step723_phase3_a3_lock_order_cross_process_contention_and_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 3 (Task 3.5): Dual-order concurrent writers, shared cross-process .kwlock, timeout & eviction."""
    import os
    import subprocess
    import sys
    import threading
    import kardenwort_export_publication as export_pub
    from kardenwort_desk import (
        canonical_multi_file_lock,
        check_coordination_busy,
        core_export,
        load_tsv_rows,
        save_tsv_rows_safely,
    )

    lock_root = tmp_path / "shared_lock_root"
    monkeypatch.setenv("KARDENWORT_LOCK_DIR", str(lock_root))

    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource",
        "Quotation", "WordSource", "WordDestination", "DeskSelected",
    ]
    base_name = "20261226024227-lesson.en.tsv"

    # 1. Two writers coordinated in BOTH orders (A-first and B-first) at admission & publication
    for order_label in ("A_first", "B_first"):
        env = _make_project_env(tmp_path / f"race_{order_label}")
        cfg = env["config"]
        paths = dict(env["resolved_paths"], storage_backend="tsv")
        cfg.set("storage", "backend", "tsv")
        cfg.set("settings", "favorites_prefix", "")
        cfg.set("settings", "send_to_anki_after_export", "false")
        cfg.set("settings", "save_to_favorites_on_export", "true")
        dir_a = tmp_path / f"race_{order_label}_A"
        dir_b = tmp_path / f"race_{order_label}_B"
        dir_a.mkdir()
        dir_b.mkdir()
        tsv_a = dir_a / base_name
        tsv_b = dir_b / base_name
        save_tsv_rows_safely(tsv_a, [], headers, [["0", "1", "Cat.", "Cat", "Cat", "kot", "0"]])
        save_tsv_rows_safely(tsv_b, [], headers, [["0", "1", "Dog.", "Dog", "Dog", "sobaka", "0"]])

        first_preflight_done = threading.Event()
        release_first = threading.Event()
        second_preflight_done = threading.Event()
        orig_preflight = export_pub.preflight_publication_set
        preflight_calls: list[str] = []
        call_lock = threading.Lock()

        def _gated_preflight(*a, **kw):
            res = orig_preflight(*a, **kw)
            with call_lock:
                idx = len(preflight_calls)
                preflight_calls.append(res["mode"])
            if idx == 0:
                first_preflight_done.set()
                assert release_first.wait(timeout=10)
            elif idx == 1:
                second_preflight_done.set()
            return res

        first_tsv, second_tsv = (tsv_a, tsv_b) if order_label == "A_first" else (tsv_b, tsv_a)
        out_first: list[Any] = []
        out_second: list[Any] = []

        def _run_writer(sink, src_tsv):
            try:
                sink.append(core_export(src_tsv, [0], cfg, paths, zid="20261226024227", language="en"))
            except Exception as exc:
                sink.append(exc)

        with monkeypatch.context() as mp:
            mp.setattr(export_pub, "preflight_publication_set", _gated_preflight)
            t1 = threading.Thread(target=_run_writer, args=(out_first, first_tsv))
            t2 = threading.Thread(target=_run_writer, args=(out_second, second_tsv))
            t1.start()
            assert first_preflight_done.wait(timeout=10)
            t2.start()
            assert second_preflight_done.wait(timeout=10)
            release_first.set()
            t1.join(timeout=15)
            t2.join(timeout=15)

        assert len(out_first) == 1 and isinstance(out_first[0], dict), out_first
        assert len(out_second) == 1 and isinstance(out_second[0], dict), out_second
        p1, p2 = Path(out_first[0]["tsv"]), Path(out_second[0]["tsv"])
        assert p1.is_file() and p2.is_file() and not os.path.samefile(p1, p2)
        exp1 = "Cat" if first_tsv == tsv_a else "Dog"
        exp2 = "Dog" if first_tsv == tsv_a else "Cat"
        assert [r["WordSource"] for r in _step723_p3_read_study_rows(p1)[1]] == [exp1]
        assert [r["WordSource"] for r in _step723_p3_read_study_rows(p2)[1]] == [exp2]
        # Both sources committed DeskSelected='1' cleanly
        assert load_tsv_rows(tsv_a)[2][0][6] == "1"
        assert load_tsv_rows(tsv_b)[2][0][6] == "1"

    # 2. Idle lock eviction: zero leaked entries in _CANONICAL_LOCK_ENTRIES once locks release
    assert export_pub.active_canonical_lock_count() == 0

    # 3. canonical_multi_file_lock NEVER degrades to no-op SqliteStorageAdapter.file_lock
    sql_env = _make_project_env(tmp_path / "sql_lock_check")
    probe_file = tmp_path / "sql_lock_probe.tsv"
    probe_file.write_text("x\n", encoding="utf-8")
    _, expected_kwlock = export_pub.canonical_file_lock_target(probe_file)
    with canonical_multi_file_lock([probe_file], adapter=sql_env["adapter"]):
        assert expected_kwlock.is_file()
        assert expected_kwlock.parent == lock_root / "kardenwort_desk_locks"
        assert export_pub.active_canonical_lock_count() >= 1
    assert export_pub.active_canonical_lock_count() == 0

    # 4. .worker.lock & .intellifiller.lock sentinels remain at exact sibling paths and check_coordination_busy works
    sentinel_src = tmp_path / "sentinel_dir" / "20261226024227-sent.en.tsv"
    sentinel_src.parent.mkdir()
    sentinel_src.write_text("x\n", encoding="utf-8")
    worker_sentinel = Path(str(sentinel_src) + ".worker.lock")
    _, sent_lock_path = export_pub.canonical_file_lock_target(worker_sentinel)
    assert os.path.normcase(str(sent_lock_path)) == os.path.normcase(os.path.realpath(str(worker_sentinel)))
    # Hold sentinel in a child process and verify check_coordination_busy detects it
    holder_env = {**os.environ, "KARDENWORT_LOCK_DIR": str(lock_root)}
    hold_script = (
        "import sys; from pathlib import Path; import kardenwort_desk as d\n"
        "p = Path(sys.argv[1])\n"
        "with d.file_lock(p):\n"
        "    print('LOCKED', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    proc_sent = subprocess.Popen(
        [sys.executable, "-B", "-c", hold_script, str(worker_sentinel)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(ROOT_DIR),
        env=holder_env,
    )
    try:
        assert proc_sent.stdout is not None and proc_sent.stdout.readline().strip() == "LOCKED"
        assert check_coordination_busy(sentinel_src) is True
    finally:
        if proc_sent.stdin is not None:
            proc_sent.stdin.write("go\n")
            proc_sent.stdin.flush()
        proc_sent.wait(timeout=10)
    assert check_coordination_busy(sentinel_src) is False

    # 5. Two REAL OS subprocesses with DIFFERENT results_dir exporting into SAME favorites/ share ONE .kwlock,
    #    write ZERO lock files into favorites/ or source dirs, AND enforce bounded LK_NBLCK lock timeout!
    shared_fav_xp = tmp_path / "xp_shared_fav"
    shared_fav_xp.mkdir()
    res_dir_1 = tmp_path / "xp_results_1"
    res_dir_2 = tmp_path / "xp_results_2"
    res_dir_1.mkdir()
    res_dir_2.mkdir()
    src_xp_1 = tmp_path / "xp_src_1" / base_name
    src_xp_2 = tmp_path / "xp_src_2" / base_name
    src_xp_1.parent.mkdir()
    src_xp_2.parent.mkdir()
    save_tsv_rows_safely(src_xp_1, [], headers, [["0", "1", "SubOne.", "SubOne", "SubOne", "s1", "0"]])
    save_tsv_rows_safely(src_xp_2, [], headers, [["0", "1", "SubTwo.", "SubTwo", "SubTwo", "s2", "0"]])

    # Verify bounded LK_NBLCK lock timeout across two OS processes on shared .kwlock
    target_flat_xp = shared_fav_xp / base_name
    proc_hold = subprocess.Popen(
        [sys.executable, "-B", "-c", hold_script, str(target_flat_xp)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(ROOT_DIR),
        env=holder_env,
    )
    try:
        assert proc_hold.stdout is not None and proc_hold.stdout.readline().strip() == "LOCKED"
        with pytest.raises(export_pub.ExportPublicationError) as to_err:
            with export_pub.canonical_file_lock(target_flat_xp, timeout_seconds=0.12):
                pass
        assert to_err.value.error_code == "ROW_BUSY"
    finally:
        if proc_hold.stdin is not None:
            proc_hold.stdin.write("go\n")
            proc_hold.stdin.flush()
        proc_hold.wait(timeout=10)

    # Now launch two concurrent OS processes with DIFFERENT results_dir exporting into shared_fav_xp!
    xp_worker = (
        "import configparser, json, sys; from pathlib import Path\n"
        "import kardenwort_desk as d, kardenwort_export_publication as ep\n"
        "src, res_d, fav_d, map_f = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])\n"
        "cfg = configparser.ConfigParser(interpolation=None)\n"
        "cfg.read_dict({'storage': {'backend': 'tsv'}, 'settings': {'favorites_prefix': '', "
        "'save_to_favorites_on_export': 'true', 'send_to_anki_after_export': 'false', "
        "'default_language': 'en', 'anki_mapping_file': str(map_f)}})\n"
        "paths = {'storage_backend': 'tsv', 'results_dir': res_d, 'generated_results_dir': res_d, "
        "'favorites_output_dir': fav_d, 'anki_mapping_file': map_f}\n"
        "_, lpath = ep.canonical_file_lock_target(fav_d / src.name)\n"
        "out = d.core_export(src, [0], cfg, paths, zid='20261226024227', language='en')\n"
        "print(json.dumps({'tsv': out['tsv'], 'lock': str(lpath)}), flush=True)\n"
    )
    map_file = tmp_path / "xp_mapping.ini"
    map_file.write_text(EXPORT_MAPPING, encoding="utf-8")
    p1_proc = subprocess.Popen(
        [sys.executable, "-B", "-c", xp_worker, str(src_xp_1), str(res_dir_1), str(shared_fav_xp), str(map_file)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(ROOT_DIR), env=holder_env,
    )
    p2_proc = subprocess.Popen(
        [sys.executable, "-B", "-c", xp_worker, str(src_xp_2), str(res_dir_2), str(shared_fav_xp), str(map_file)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(ROOT_DIR), env=holder_env,
    )
    out1_s, err1_s = p1_proc.communicate(timeout=20)
    out2_s, err2_s = p2_proc.communicate(timeout=20)
    assert p1_proc.returncode == 0, (out1_s, err1_s)
    assert p2_proc.returncode == 0, (out2_s, err2_s)
    j1 = json.loads(out1_s.strip().splitlines()[-1])
    j2 = json.loads(out2_s.strip().splitlines()[-1])
    assert j1["lock"] == j2["lock"]
    assert Path(j1["lock"]).parent == lock_root / "kardenwort_desk_locks"
    assert not os.path.samefile(Path(j1["tsv"]), Path(j2["tsv"]))
    assert [r["WordSource"] for r in _step723_p3_read_study_rows(Path(j1["tsv"]))[1]] == ["SubOne"]
    assert [r["WordSource"] for r in _step723_p3_read_study_rows(Path(j2["tsv"]))[1]] == ["SubTwo"]
    # Zero .kwlock or .lock files created in favorites/ or either source directory
    assert list(shared_fav_xp.rglob("*.kwlock")) == [] and list(shared_fav_xp.rglob("*.lock")) == []
    assert list(src_xp_1.parent.glob("*.kwlock")) == [] and list(src_xp_1.parent.glob("*.lock")) == []
    assert list(src_xp_2.parent.glob("*.kwlock")) == [] and list(src_xp_2.parent.glob("*.lock")) == []
    # Zero .tsv/.json/.txt/.kwtmp files inside private .m/ metadata storage
    meta_root = shared_fav_xp / "_kardenwort_exports" / ".m"
    if meta_root.exists():
        bad_priv = [
            p.name for p in meta_root.rglob("*")
            if p.is_file() and (p.suffix.lower() in (".tsv", ".json", ".txt") or p.name.startswith(".kwtmp."))
        ]
        assert bad_priv == []
    assert export_pub.active_canonical_lock_count() == 0

    # 6. Windows os.rename fallback when os.link raises EXDEV (hardlinks unsupported) remains atomic & exclusive
    if os.name == "nt":
        import errno

        fav_exdev = tmp_path / "fav_exdev"
        env_exdev = _make_project_env(tmp_path / "exdev_env")
        env_exdev["resolved_paths"]["favorites_output_dir"] = fav_exdev
        ex_zid = "20261226024260"
        _step722_p4_seed_session(env_exdev["db"], ex_zid, "exdev-fb", "ExdevWord", "ex", lang="en", selected=0)
        with monkeypatch.context() as mp:
            mp.setattr(os, "link", lambda s, d: (_ for _ in ()).throw(OSError(errno.EXDEV, "Cross-device link")))
            r_ex = env_exdev["adapter"].export_favorites(
                ex_zid, selected_row_ids=[0], language="en", send_to_anki_override=False
            )
        ex_dest = Path(r_ex["tsv"])
        assert ex_dest.is_file() and "ExdevWord" in ex_dest.read_text(encoding="utf-8")
        assert export_pub.read_ownership_proof(fav_exdev, export_pub.canonical_path_str(ex_dest))["status"] == "valid"
        assert export_pub.active_canonical_lock_count() == 0


def _step723_p4_seed_two_word_session(
    db: KardenwortDB, zid: str, slug: str, word1: str, word2: str, *, lang: str = "en", selected1: int = 0
) -> None:
    db.save_session_bundle(
        session={
            "zid": zid, "slug": slug, "source_language": lang, "target_language": "ru",
            "text_mode": "single", "source_raw_text": f"{word1}. {word2}.",
        },
        sentences=[
            {"session_zid": zid, "sentence_index": 1, "sentence_source": f"{word1}."},
            {"session_zid": zid, "sentence_index": 2, "sentence_source": f"{word2}."},
        ],
        words=[
            {
                "session_zid": zid, "sentence_index": 1, "token_order": 0,
                "quotation": word1, "lemma": word1, "word_destination": f"tr_{word1}", "selected": selected1,
            },
            {
                "session_zid": zid, "sentence_index": 2, "token_order": 0,
                "quotation": word2, "lemma": word2, "word_destination": f"tr_{word2}", "selected": 0,
            },
        ],
    )


def _step723_p4_write_two_row_tsv(path: Path, word1: str, word2: str, *, sel1: str = "0", sel2: str = "0") -> None:
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
        "WordSource", "WordDestination", "DeskSelected",
    ]
    rows = [
        ["0", "1", f"{word1}.", word1, word1, f"tr_{word1}", sel1],
        ["1", "1", f"{word2}.", word2, word2, f"tr_{word2}", sel2],
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    desk.save_tsv_rows_safely(path, [], headers, rows)


def test_step723_phase4_a4_delayed_importer_isolation_and_runner_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 4 (A4/D3): Delayed importers read exact admitted bytes across SQLite, TSV, and project CLI."""
    import threading
    from types import SimpleNamespace
    import kardenwort_export_publication as export_pub

    # 1. Working TSV matrix: detached AND synchronous, Favorites ON and OFF (A4 primary baseline corruption)
    for detach_mode in (True, False):
        for save_fav in (True, False):
            tag = f"tsv_d{int(detach_mode)}_f{int(save_fav)}"
            env = _make_project_env(tmp_path / tag)
            cfg = env["config"]
            paths = env["resolved_paths"]
            cfg.set("storage", "backend", "tsv")
            paths["storage_backend"] = "tsv"
            cfg.set("settings", "favorites_prefix", "")
            cfg.set("settings", "save_to_favorites_on_export", str(save_fav).lower())
            cfg.set("settings", "send_to_anki_after_export", "true")
            cfg.set("settings", "detach_import_on_send", str(detach_mode).lower())
            if not save_fav:
                paths["favorites_output_dir"] = tmp_path / f"{tag}_unused_fav"
            src_tsv = tmp_path / f"{tag}_src" / "20261226024227-lesson.en.tsv"
            _step723_p4_write_two_row_tsv(src_tsv, "Cat", "Other")

            entered1 = threading.Event()
            release1 = threading.Event()
            observed_t: list[tuple[Path, str]] = []
            c_idx = 0
            c_lock = threading.Lock()

            def _delayed_tsv_consumer(in_path, *_a, **_kw):
                nonlocal c_idx
                with c_lock:
                    c_idx += 1
                    idx = c_idx
                p = Path(in_path)
                assert export_pub.active_canonical_lock_count() == 0
                if idx == 1:
                    entered1.set()
                    assert release1.wait(timeout=10)
                observed_t.append((p, p.read_text(encoding="utf-8")))
                return (9200 + idx, str(p.parent / "20261226024227-import.log")) if detach_mode else (True, "ok")

            hook_name = "run_detached_import" if detach_mode else "run_synchronous_import"
            with monkeypatch.context() as mp:
                mp.setattr(desk, hook_name, _delayed_tsv_consumer)
                out1_box: list[dict[str, Any]] = []
                err1_box: list[BaseException] = []

                def _tsv_first() -> None:
                    try:
                        out1_box.append(
                            desk.core_export(src_tsv, [0], cfg, paths, zid="20261226024227", language="en")
                        )
                    except BaseException as exc:
                        err1_box.append(exc)

                t1 = threading.Thread(target=_tsv_first)
                t1.start()
                assert entered1.wait(timeout=10), f"{tag}: TSV first consumer never entered"
                out2 = desk.core_export(src_tsv, [1], cfg, paths, zid="20261226024227", language="en")
                release1.set()
                t1.join(timeout=10)
                assert not err1_box, err1_box
                assert len(out1_box) == 1
                out1 = out1_box[0]

            assert len(observed_t) == 2
            by_order = sorted(observed_t, key=lambda item: ("Other" in item[1], str(item[0])))
            p_cat, txt_cat = by_order[0]
            p_oth, txt_oth = by_order[1]
            assert "Cat" in txt_cat and "Other" not in txt_cat, (tag, txt_cat)
            assert "Other" in txt_oth and "Cat" not in txt_oth, (tag, txt_oth)
            assert p_cat.parent != p_oth.parent
            assert "detached_import" in p_cat.parts and "detached_import" in p_oth.parts
            pub_path = Path(out2["tsv"])
            assert "detached_import" not in pub_path.parts
            assert "Other" in pub_path.read_text(encoding="utf-8")
            if detach_mode:
                assert "detached_import" not in str(out1.get("log") or "")
                assert p_cat.is_file() and p_oth.is_file()
            else:
                assert not p_cat.exists() and not p_cat.parent.exists()
                assert not p_oth.exists() and not p_oth.parent.exists()
            if not save_fav:
                assert not desk.resolve_favorites_output_dir(paths, cfg).exists()

    # 2. SQLite matrix: detached AND synchronous, Favorites ON and OFF
    for detach_mode in (True, False):
        for save_fav in (True, False):
            tag = f"sq_d{int(detach_mode)}_f{int(save_fav)}"
            env = _make_project_env(tmp_path / tag)
            db: KardenwortDB = env["db"]
            adapter: SqliteStorageAdapter = env["adapter"]
            cfg = env["config"]
            cfg.set("settings", "favorites_prefix", "")
            cfg.set("settings", "save_to_favorites_on_export", str(save_fav).lower())
            cfg.set("settings", "send_to_anki_after_export", "true")
            cfg.set("settings", "detach_import_on_send", str(detach_mode).lower())
            if not save_fav:
                env["resolved_paths"]["favorites_output_dir"] = tmp_path / f"{tag}_unused_fav"
            zid = f"20261226040{int(detach_mode)}{int(save_fav)}1"
            _step723_p4_seed_two_word_session(db, zid, f"a4-{tag}", "Cat", "Other")

            entered1 = threading.Event()
            release1 = threading.Event()
            observed: list[tuple[Path, str]] = []
            call_count = 0
            call_lock = threading.Lock()

            def _delayed_consumer(in_path, *_a, **_kw):
                nonlocal call_count
                with call_lock:
                    call_count += 1
                    idx = call_count
                p = Path(in_path)
                assert export_pub.active_canonical_lock_count() == 0, "Locks must be released before importer launch"
                if idx == 1:
                    entered1.set()
                    assert release1.wait(timeout=10), "Timed out waiting for second export"
                text = p.read_text(encoding="utf-8")
                observed.append((p, text))
                return (9100 + idx, str(p.parent / f"{zid}-import.log")) if detach_mode else (True, "ok")

            hook_name = "run_detached_import" if detach_mode else "run_synchronous_import"
            with monkeypatch.context() as mp:
                mp.setattr(desk, hook_name, _delayed_consumer)
                res1_box: list[dict[str, Any]] = []
                err1_box: list[BaseException] = []

                def _run_first() -> None:
                    try:
                        res1_box.append(
                            adapter.export_favorites(
                                zid, target_coordinates=[{"sentence_idx": 1, "token_order": 0}],
                                language="en", save_to_favorites_override=save_fav, send_to_anki_override=True,
                            )
                        )
                    except BaseException as exc:
                        err1_box.append(exc)

                t1 = threading.Thread(target=_run_first)
                t1.start()
                assert entered1.wait(timeout=10), f"{tag}: first consumer never entered"

                res2 = adapter.export_favorites(
                    zid, target_coordinates=[{"sentence_idx": 2, "token_order": 0}],
                    language="en", save_to_favorites_override=save_fav, send_to_anki_override=True,
                )
                release1.set()
                t1.join(timeout=10)
                assert not err1_box, err1_box
                assert len(res1_box) == 1
                res1 = res1_box[0]

            assert len(observed) == 2, tag
            by_order = sorted(observed, key=lambda item: ("Other" in item[1], str(item[0])))
            p_cat, txt_cat = by_order[0]
            p_oth, txt_oth = by_order[1]
            assert "Cat" in txt_cat and "Other" not in txt_cat, (tag, txt_cat)
            assert "Other" in txt_oth and "Cat" not in txt_oth, (tag, txt_oth)
            assert p_cat.parent != p_oth.parent, (tag, p_cat, p_oth)
            assert "detached_import" in p_cat.parts and "detached_import" in p_oth.parts, (tag, p_cat, p_oth)
            pub_path = Path(res2["tsv"])
            assert "detached_import" not in pub_path.parts
            assert "Other" in pub_path.read_text(encoding="utf-8")
            assert "detached_input_tsv" not in res1 and "detached_input_tsv" not in res2
            if detach_mode:
                assert "detached_import" not in str(res1.get("log") or "")
                assert p_cat.is_file() and p_oth.is_file()
            else:
                assert not p_cat.exists() and not p_cat.parent.exists()
                assert not p_oth.exists() and not p_oth.parent.exists()
            if not save_fav:
                assert not desk.resolve_favorites_output_dir(env["resolved_paths"], cfg).exists()

    # 3. cmd_export_project_deck --send-to-anki stages BOTH TSV and matching JSON into one exclusive <op_id> dir
    proj_env = _make_project_env(tmp_path / "proj_a4")
    p_db: KardenwortDB = proj_env["db"]
    p_cfg = proj_env["config"]
    p_paths = proj_env["resolved_paths"]
    p_cfg.set("settings", "favorites_prefix", "")
    pid = p_db.create_project("BookA4", slug="book-a4", description="Gen 1 desc")
    s1 = "20261226040501"
    s2 = "20261226040502"
    _step722_p4_seed_session(p_db, s1, "ch1", "Cat", "kot", lang="en", selected=1)
    p_db.link_session_to_project(pid, s1)

    p_entered = threading.Event()
    p_release = threading.Event()
    p_observed: list[tuple[Path, str, dict[str, Any]]] = []
    p_calls = 0
    p_lock = threading.Lock()

    def _delayed_proj_consumer(in_path, *_a, **_kw):
        nonlocal p_calls
        with p_lock:
            p_calls += 1
            idx = p_calls
        p = Path(in_path)
        j = p.with_suffix(".json")
        assert export_pub.active_canonical_lock_count() == 0
        if idx == 1:
            p_entered.set()
            assert p_release.wait(timeout=10)
        assert j.is_file(), f"Matching sibling JSON missing in private dir: {j}"
        p_observed.append((p, p.read_text(encoding="utf-8"), json.loads(j.read_text(encoding="utf-8"))))
        return (9300 + idx, str(p.parent / f"project_{pid}-import.log"))

    def _run_proj_cli(out_list: list[dict[str, Any]], err_list: list[BaseException]) -> None:
        args = SimpleNamespace(
            config=None, project_id=pid, language="en",
            send_to_anki=True, json_output=True, json=False, zid=None,
        )
        try:
            with pytest.raises(SystemExit) as se:
                desk.cmd_export_project_deck(args)
            assert se.value.code == 0
            out_list.append({"ok": True})
        except BaseException as exc:
            err_list.append(exc)

    with monkeypatch.context() as mp:
        mp.setattr(desk, "load_config", lambda _c=None: (p_cfg, p_paths, {}, {}))
        mp.setattr(desk, "run_detached_import", _delayed_proj_consumer)
        o1: list[dict[str, Any]] = []
        e1: list[BaseException] = []
        t_proj = threading.Thread(target=_run_proj_cli, args=(o1, e1))
        t_proj.start()
        assert p_entered.wait(timeout=10), "Project delayed consumer never entered"

        # Mutate project for generation 2 while first detached reader is waiting
        _step722_p4_seed_session(p_db, s2, "ch2", "Dog", "sobaka", lang="en", selected=1)
        p_db.link_session_to_project(pid, s2)
        p_db.update_project(pid, {"description": "Gen 2 desc"})
        o2: list[dict[str, Any]] = []
        e2: list[BaseException] = []
        _run_proj_cli(o2, e2)
        assert not e2, e2

        p_release.set()
        t_proj.join(timeout=10)
        assert not e1, e1

    assert len(p_observed) == 2
    p_by_gen = sorted(p_observed, key=lambda item: item[2]["total_words"])
    (pt1, ptxt1, pjson1), (pt2, ptxt2, pjson2) = p_by_gen
    assert "detached_import" in pt1.parts and "detached_import" in pt2.parts
    assert pt1.parent != pt2.parent
    assert "Cat" in ptxt1 and "Dog" not in ptxt1 and pjson1["total_words"] == 1
    assert pjson1["deck_descriptions"].get("English::BookA4") == "Gen 1 desc"
    assert "Cat" in ptxt2 and "Dog" in ptxt2 and pjson2["total_words"] == 2
    assert pjson2["deck_descriptions"].get("English::BookA4") == "Gen 2 desc"

    # 4. export_selection_mode='all' also isolates delayed consumer bytes for SQLite & working TSV
    all_env = _make_project_env(tmp_path / "a4_all_mode")
    a_db, a_adapter, a_cfg = all_env["db"], all_env["adapter"], all_env["config"]
    a_cfg.set("settings", "favorites_prefix", "")
    a_cfg.set("settings", "export_selection_mode", "all")
    a_cfg.set("settings", "send_to_anki_after_export", "true")
    a_cfg.set("settings", "detach_import_on_send", "true")
    a_zid = "20261226040599"
    _step723_p4_seed_two_word_session(a_db, a_zid, "all-mode", "Cat", "Other")
    all_seen: list[tuple[Path, str]] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            desk,
            "run_detached_import",
            lambda p, *_a, **_kw: (
                all_seen.append((Path(p), Path(p).read_text(encoding="utf-8")))
                or (9401, str(Path(p).parent / "a.log"))
            ),
        )
        r_all = a_adapter.export_favorites(a_zid, selected_row_ids=None, language="en", send_to_anki_override=True)
    assert r_all["delivery_state"] == "import_started" and len(all_seen) == 1
    assert "detached_import" in all_seen[0][0].parts
    assert "Cat" in all_seen[0][1] and "Other" in all_seen[0][1]
    assert export_pub.active_canonical_lock_count() == 0


def test_step723_phase4_a5_project_snapshot_windows_preflight_and_f12_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 4 (A5/D3): Windows open-JSON preflight, single-snapshot reads, stale rejection & F12."""
    import os
    import threading
    import kardenwort_export_publication as export_pub
    from kardenwort_desk import ErrorCode, StructuredError

    with _AdminControllerFixture(tmp_path / "p4_a5", token="p4-a5-tok") as fx:
        db: KardenwortDB = fx.env["db"]
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]
        cfg.set("settings", "favorites_prefix", "")
        fav_dir = desk.resolve_favorites_output_dir(paths, cfg)

        # 1. Valid sibling: export project with 1 word ("Cat"), verify TSV + JSON coherence
        pid = db.create_project("BookA5", slug="book-a5", description="Desc V1")
        s1 = "20261226050101"
        _step722_p4_seed_session(db, s1, "ch1", "Cat", "kot", lang="en", selected=1)
        db.link_session_to_project(pid, s1)
        r1 = desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
        tsv_path = Path(r1["tsv_path"])
        json_path = Path(r1["json_path"])
        assert tsv_path.is_file() and json_path.is_file()
        assert json.loads(json_path.read_text(encoding="utf-8"))["total_words"] == 1
        orig_tsv_bytes = tsv_path.read_bytes()
        orig_json_bytes = json_path.read_bytes()

        # 2. A5 Reproduction: add Dog, hold existing JSON open without delete sharing on Windows
        s2 = "20261226050102"
        _step722_p4_seed_session(db, s2, "ch2", "Dog", "sobaka", lang="en", selected=1)
        db.link_session_to_project(pid, s2)
        db.update_project(pid, {"description": "Desc V2"})

        if os.name == "nt":
            with open(json_path, "r", encoding="utf-8"):
                # Direct call must refuse cleanly leaving BOTH files byte-identical (no torn 2-word TSV / 1-word JSON)
                with pytest.raises(StructuredError) as direct_err:
                    desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
                assert direct_err.value.error_code in (
                    ErrorCode.ROW_BUSY, ErrorCode.INVALID_STATE, ErrorCode.DESK_FAILED
                )
                assert tsv_path.read_bytes() == orig_tsv_bytes, "Torn pair! TSV was mutated while JSON was open"
                assert json_path.read_bytes() == orig_json_bytes

                # HTTP route POST /api/v1/admin/projects/export-deck also refuses cleanly with zero torn bytes
                st_http, pay_http = _step722_p4_post_export(
                    fx.base_url, fx.token, "/api/v1/admin/projects/export-deck",
                    {"project_id": pid, "language": "en"},
                )
                assert st_http in (409, 500), (st_http, pay_http)
                assert pay_http.get("status") == "error"
                assert tsv_path.read_bytes() == orig_tsv_bytes
                assert json_path.read_bytes() == orig_json_bytes

            # After closing the open JSON handle, retry at the SAME paths succeeds with both words & V2 description
            st_ok, pay_ok = _step722_p4_post_export(
                fx.base_url, fx.token, "/api/v1/admin/projects/export-deck",
                {"project_id": pid, "language": "en"},
            )
            assert st_ok == 200, pay_ok
            assert Path(pay_ok["data"]["tsv_path"]) == tsv_path
            assert Path(pay_ok["data"]["json_path"]) == json_path
            _, rows_ok = _step723_p3_read_study_rows(tsv_path)
            assert [r["WordSource"] for r in rows_ok] == ["Cat", "Dog"]
            meta_ok = json.loads(json_path.read_text(encoding="utf-8"))
            assert meta_ok["total_words"] == 2
            assert meta_ok["deck_descriptions"].get("English::BookA5") == "Desc V2"

        # 3. Route language validation rejects malformed/unsafe language payloads with 400 INVALID_PAYLOAD
        for bad_lang in ("", "   ", 123, True, "../evil", "en/de", "bad lang"):
            st_bad, pay_bad = _step722_p4_post_export(
                fx.base_url, fx.token, "/api/v1/admin/projects/export-deck",
                {"project_id": pid, "language": bad_lang},
            )
            assert st_bad == 400 and pay_bad.get("error_code") == "INVALID_PAYLOAD", (bad_lang, st_bad, pay_bad)

        # 4. Stale snapshot race: hold an old snapshot while a newer export publishes -> old must reject ROW_STALE
        snap_paused = threading.Event()
        snap_resume = threading.Event()
        orig_synth = desk.synthesize_project_deck_descriptions
        paused_once = False

        def _pause_after_synth(*args, **kwargs):
            nonlocal paused_once
            out = orig_synth(*args, **kwargs)
            if not paused_once:
                paused_once = True
                snap_paused.set()
                assert snap_resume.wait(timeout=10)
            return out

        stale_err_box: list[BaseException] = []
        with monkeypatch.context() as mp:
            mp.setattr(desk, "synthesize_project_deck_descriptions", _pause_after_synth)

            def _old_exporter() -> None:
                try:
                    desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
                except BaseException as exc:
                    stale_err_box.append(exc)

            t_old = threading.Thread(target=_old_exporter)
            t_old.start()
            assert snap_paused.wait(timeout=10), "Old snapshot never paused"

            # Newer export adds Bird + Desc V3 and publishes cleanly
            s3 = "20261226050103"
            _step722_p4_seed_session(db, s3, "ch3", "Bird", "ptitsa", lang="en", selected=1)
            db.link_session_to_project(pid, s3)
            db.update_project(pid, {"description": "Desc V3"})
            r_new = desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
            assert r_new["total_words"] == 3
            v3_tsv = tsv_path.read_bytes()
            v3_json = json_path.read_bytes()

            snap_resume.set()
            t_old.join(timeout=10)

        assert len(stale_err_box) == 1 and isinstance(stale_err_box[0], StructuredError), stale_err_box
        assert stale_err_box[0].error_code == ErrorCode.ROW_STALE, stale_err_box[0]
        assert tsv_path.read_bytes() == v3_tsv and json_path.read_bytes() == v3_json

        # 5. Concurrent edit DURING single read-only SQLite snapshot cannot mix generations
        orig_synth_2 = desk.synthesize_project_deck_descriptions
        mutated_mid_read = False

        def _mutate_during_read(*args, **kwargs):
            nonlocal mutated_mid_read
            assert kwargs.get("connection") is not None, "synthesize_project_deck_descriptions must share snapshot conn"
            if not mutated_mid_read:
                mutated_mid_read = True
                # Commit a new description on an independent writer connection while our read tx is open
                db.update_project(pid, {"description": "Desc V4 Concurrent"})
            return orig_synth_2(*args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(desk, "synthesize_project_deck_descriptions", _mutate_during_read)
            r_snap = desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
        assert r_snap["deck_descriptions"].get("English::BookA5") == "Desc V3", (
            f"Mixed generation! Read transaction saw concurrent write: {r_snap['deck_descriptions']}"
        )
        assert export_pub.active_canonical_lock_count() == 0
        assert fav_dir.is_dir()


def _step723_p4_invoke_real_runner_discovery(
    tsv_path: Path,
    *,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Exercise the real kardenwort_runner.run_importer_script discovery logic cleanly inside the firewall."""
    import configparser
    import importlib.util
    import subprocess
    import sys
    from types import SimpleNamespace

    runner_file = ROOT_DIR.parent / "20241223170748-kardenwort" / "src" / "kardenwort" / "core" / "kardenwort_runner.py"
    assert runner_file.is_file(), f"Missing real kardenwort_runner.py at {runner_file}"
    spec = importlib.util.spec_from_file_location("_kw_runner_boundary_probe", str(runner_file))
    assert spec is not None and spec.loader is not None
    runner_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner_mod)

    captured_cmd: list[list[str]] = []
    fake_cfg = configparser.ConfigParser(interpolation=None)
    fake_cfg.read_dict({
        "scripts": {"importer_script_filename": "importer_stub.py"},
        "anki_importer_settings": {"note_type": "Basic"},
        "project_structure": {"generated_results_dir": "results"},
    })
    runner_args = SimpleNamespace(
        anki_markdown_decks=False,
        anki_create_subdecks=False,
        anki_parent_deck="",
        suspend_cards=False,
        zid=None,
        trace_id=None,
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            runner_mod.subprocess,
            "run",
            lambda cmd, **_kw: (captured_cmd.append(list(cmd)) or subprocess.CompletedProcess(cmd, 0)),
        )
        runner_mod.run_importer_script(
            str(tsv_path),
            runner_args,
            Path(sys.executable),
            tmp_path / "kw_ws",
            tmp_path / "imp_ws",
            fake_cfg,
        )
    assert len(captured_cmd) == 1
    cmd = captured_cmd[0]
    tsv_arg = cmd[cmd.index("--path") + 1] if "--path" in cmd else ""
    meta_arg = cmd[cmd.index("--deck-metadata-file") + 1] if "--deck-metadata-file" in cmd else ""
    return {
        "argv": cmd,
        "tsv_arg": tsv_arg,
        "meta_arg": meta_arg,
        "tsv_text": Path(tsv_arg).read_text(encoding="utf-8") if tsv_arg and Path(tsv_arg).is_file() else "",
        "meta_json": (
            json.loads(Path(meta_arg).read_text(encoding="utf-8"))
            if meta_arg and Path(meta_arg).is_file()
            else None
        ),
    }


def test_step723_phase4_a4_staging_lifecycle_cleanup_prune_and_runner_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 4 (Task 4.2/A4): Op-dir collisions, cleanup, prune immunity, extraction-only & runner."""
    import contextlib
    import os
    import sqlite3
    import sys
    from types import SimpleNamespace
    import kardenwort_export_publication as export_pub
    from kardenwort_desk import ErrorCode, StructuredError

    env = _make_project_env(tmp_path / "a4_life")
    db: KardenwortDB = env["db"]
    adapter: SqliteStorageAdapter = env["adapter"]
    cfg = env["config"]
    paths = env["resolved_paths"]
    results_dir = desk.resolve_results_dir(paths, cfg)
    cfg.set("settings", "favorites_prefix", "")
    cfg.set("settings", "save_to_favorites_on_export", "true")
    cfg.set("settings", "send_to_anki_after_export", "true")

    # 1. Pre-existing <op_id> dir is rejected as collision even when target filename inside it is free
    collision_op = "op_fixed_collision_01"
    pre_dir = results_dir / "_kardenwort_exports" / "detached_import" / collision_op
    pre_dir.mkdir(parents=True, exist_ok=True)
    sentinel = pre_dir / "keep.txt"
    sentinel.write_text("KEEP-ME", encoding="utf-8")
    with pytest.raises(StructuredError) as col_err:
        desk._stage_operation_detached_copy(
            results_dir, "20261226041001", "20261226041001-a.en.tsv", b"data\n", op_id=collision_op
        )
    assert col_err.value.error_code == ErrorCode.INVALID_STATE
    assert sentinel.read_text(encoding="utf-8") == "KEEP-ME"

    # 2. Incomplete multi-file preparation cleans owned files and empty <op_id> dir
    orig_replace = os.replace
    replace_hits = 0

    def _fail_second_replace(src, dst):
        nonlocal replace_hits
        replace_hits += 1
        if replace_hits == 2:
            raise OSError("Simulated second sibling replace failure")
        return orig_replace(src, dst)

    incomp_op = "op_incomplete_pair_02"
    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _fail_second_replace)
        with pytest.raises(OSError):
            desk._stage_operation_detached_copy(
                results_dir, "20261226041002", "1-book.en.tsv", b"tsv\n",
                op_id=incomp_op, extra_files={"1-book.en.json": b"{}"},
            )
    assert not (results_dir / "_kardenwort_exports" / "detached_import" / incomp_op).exists()

    # 3. Source commit failure (SQLite) cleans staged <op_id> dir, preserves public artifact, starts 0 importers
    cf_zid = "20261226041003"
    _step722_p4_seed_session(db, cf_zid, "cf-clean", "Stone", "kamen", lang="en", selected=0)
    det_root = results_dir / "_kardenwort_exports" / "detached_import"
    before_ops = {p.name for p in det_root.iterdir()} if det_root.exists() else set()
    orig_tx = adapter.db.transaction

    @contextlib.contextmanager
    def _fail_commit_tx(*a, **kw):
        with orig_tx(*a, **kw) as conn:
            yield conn
            raise sqlite3.OperationalError("Simulated commit failure")

    dispatch_hits: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(adapter.db, "transaction", _fail_commit_tx)
        mp.setattr(desk, "run_detached_import", lambda *a, **kw: dispatch_hits.append(a) or (1, "log"))
        with pytest.raises(StructuredError) as cf_err:
            adapter.export_favorites(cf_zid, selected_row_ids=[0], language="en", send_to_anki_override=True)
    assert dispatch_hits == []
    assert cf_err.value.details["export_effects"]["source_selection_state"] == "failed"
    assert "detached_import" not in cf_err.value.details["export_effects"]["published_artifact"]
    after_ops = {p.name for p in det_root.iterdir()} if det_root.exists() else set()
    assert after_ops == before_ops, f"Leaked staged dir on pre-launch commit failure: {after_ops - before_ops}"

    # 4. Launch failure / uncertain acknowledgement retains private input, keeps public artifact, zero auto-resend
    unc_zid = "20261226041004"
    _step722_p4_seed_session(db, unc_zid, "unc-launch", "River", "reka", lang="en", selected=0)
    unc_calls: list[Path] = []

    def _boom_launch(in_p, *_a, **_kw):
        unc_calls.append(Path(in_p))
        raise RuntimeError("Simulated launch ack lost")

    with monkeypatch.context() as mp:
        mp.setattr(desk, "run_detached_import", _boom_launch)
        with pytest.raises(StructuredError) as unc_err:
            adapter.export_favorites(unc_zid, selected_row_ids=[0], language="en", send_to_anki_override=True)
    assert len(unc_calls) == 1 and unc_calls[0].is_file(), "Uncertain launch must retain private input"
    fx_unc = unc_err.value.details["export_effects"]
    assert fx_unc["import_state"] == "unknown"
    assert fx_unc["source_selection_state"] == "committed"
    assert "detached_import" not in fx_unc["published_artifact"]

    # Explicit resend creates a distinct fresh <op_id> dir and dispatches cleanly
    resend_calls: list[Path] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            desk,
            "run_detached_import",
            lambda p, *_a, **_kw: (resend_calls.append(Path(p)) or (77, str(Path(p).parent / "r.log"))),
        )
        r_res = adapter.export_favorites(unc_zid, selected_row_ids=[0], language="en", send_to_anki_override=True)
    assert r_res["delivery_state"] == "import_started"
    assert len(resend_calls) == 1 and resend_calls[0].parent != unc_calls[0].parent

    # 5. Working TSV execute_export forwards explicit published_artifact & source_selection_state on import failure
    tsv_env = _make_project_env(tmp_path / "a4_tsv_fail")
    t_cfg, t_paths = tsv_env["config"], tsv_env["resolved_paths"]
    t_cfg.set("storage", "backend", "tsv")
    t_paths["storage_backend"] = "tsv"
    t_cfg.set("settings", "send_to_anki_after_export", "true")
    t_cfg.set("settings", "detach_import_on_send", "false")
    t_cfg.set("settings", "favorites_prefix", "")
    src_f = tmp_path / "a4_tsv_fail_src" / "20261226041005-fail.en.tsv"
    _step723_p4_write_two_row_tsv(src_f, "Oak", "Pine")
    sync_seen: list[Path] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            desk,
            "run_synchronous_import",
            lambda p, *_a, **_kw: (sync_seen.append(Path(p)) or (False, "importer fail")),
        )
        with pytest.raises(StructuredError) as tf_err:
            desk.core_export(src_f, [0], t_cfg, t_paths, zid="20261226041005", language="en")
    tf_fx = tf_err.value.details["export_effects"]
    assert tf_fx["import_state"] == "failed" and tf_fx["source_selection_state"] == "committed"
    assert "detached_import" not in tf_fx["published_artifact"]
    assert Path(tf_fx["published_artifact"]).is_file()
    assert len(sync_seen) == 1 and not sync_seen[0].exists() and not sync_seen[0].parent.exists()

    # 6. prune_stale_results_artifacts NEVER deletes detached_import by age (even max_age_seconds=0 & old mtime)
    old_ts = 1_600_000_000
    os.utime(unc_calls[0], (old_ts, old_ts))
    os.utime(unc_calls[0].parent, (old_ts, old_ts))
    os.utime(results_dir / "_kardenwort_exports", (old_ts, old_ts))
    desk.prune_stale_results_artifacts(results_dir, max_age_seconds=0)
    assert unc_calls[0].is_file(), "prune_stale_results_artifacts must never prune detached_import by age"

    # 7. cmd_export_selected is strictly extraction-only (zero importer dispatches)
    sel_hits: list[Any] = []
    sel_zid = "20261226041006"
    _step722_p4_seed_session(db, sel_zid, "sel-only", "Moon", "luna", lang="en", selected=1)
    with monkeypatch.context() as mp:
        mp.setattr(desk, "load_config", lambda _c=None: (cfg, paths, {}, {}))
        mp.setattr(desk, "run_detached_import", lambda *a, **kw: sel_hits.append(a) or (1, "log"))
        mp.setattr(desk, "run_synchronous_import", lambda *a, **kw: sel_hits.append(a) or (True, "ok"))
        desk.cmd_export_selected(SimpleNamespace(config=None, language="en", files=[sel_zid], pause=False))
    assert sel_hits == [], "cmd_export_selected must never dispatch an importer"

    # 8. Real kardenwort_runner.py discovery at the subprocess CLI boundary:
    #    capture exact subprocess cmd from run_synchronous_import / run_detached_import, then feed the exact --tsv
    #    argument into real kardenwort_runner.run_importer_script to verify --deck-metadata-file discovery!
    import subprocess as _sp

    run_env = _make_project_env(tmp_path / "a4_runner")
    r_db: KardenwortDB = run_env["db"]
    r_adapter: SqliteStorageAdapter = run_env["adapter"]
    r_cfg, r_paths = run_env["config"], run_env["resolved_paths"]
    r_paths["kardenwort_workspace"] = tmp_path / "fake_kw_ws"
    r_paths["kardenwort_python"] = Path(sys.executable)
    r_cfg.set("settings", "favorites_prefix", "")
    r_cfg.set("settings", "save_to_favorites_on_export", "true")
    r_cfg.set("settings", "send_to_anki_after_export", "true")
    r_cfg.set("settings", "detach_import_on_send", "false")

    # 8a. Study export with a foreign sibling JSON in favorites/ must NOT forward --deck-metadata-file
    study_zid = "20261226041008"
    _step722_p4_seed_session(r_db, study_zid, "plain-study", "Sun", "solntse", lang="en", selected=0)
    r_fav = desk.resolve_favorites_output_dir(r_paths, r_cfg)
    r_fav.mkdir(parents=True, exist_ok=True)
    foreign_json = r_fav / f"{study_zid}-plain-study.en.json"
    foreign_json.write_text('{"deck_descriptions":{"Foreign":"Do not use"}}', encoding="utf-8")
    study_recs: list[dict[str, Any]] = []

    def _capture_sync_cmd(cmd, **_kw):
        assert "--import-only" in cmd and "--tsv" in cmd
        tsv_in = Path(cmd[cmd.index("--tsv") + 1])
        study_recs.append(_step723_p4_invoke_real_runner_discovery(tsv_in, tmp_path=tmp_path, monkeypatch=monkeypatch))
        return _sp.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    with monkeypatch.context() as mp:
        mp.setattr(desk.subprocess, "run", _capture_sync_cmd)
        r_study = r_adapter.export_favorites(
            study_zid, selected_row_ids=[0], language="en", send_to_anki_override=True
        )
    assert r_study["delivery_state"] == "import_complete" and len(study_recs) == 1
    study_rec = study_recs[0]
    assert "detached_import" in Path(study_rec["tsv_arg"]).parts
    assert study_rec["meta_arg"] == "" and "--deck-metadata-file" not in study_rec["argv"]
    assert "Sun" in study_rec["tsv_text"]

    # 8b. Project deck CLI --send-to-anki launches runner with matching private TSV + JSON across two generations
    r_pid = r_db.create_project("RealRunnerBook", slug="rr-book", description="Runner Desc V1")
    rs1 = "20261226041009"
    _step722_p4_seed_session(r_db, rs1, "rr-ch1", "Star", "zvezda", lang="en", selected=1)
    r_db.link_session_to_project(r_pid, rs1)
    proj_cmds: list[list[str]] = []

    class _FakePopen:
        pid = 42421

    def _capture_popen(cmd, **_kw):
        proj_cmds.append(list(cmd))
        return _FakePopen()

    with monkeypatch.context() as mp:
        mp.setattr(desk, "load_config", lambda _c=None: (r_cfg, r_paths, {}, {}))
        mp.setattr(desk.subprocess, "Popen", _capture_popen)
        with pytest.raises(SystemExit) as se_p1:
            desk.cmd_export_project_deck(
                SimpleNamespace(
                    config=None, project_id=r_pid, language="en",
                    send_to_anki=True, json_output=True, json=False, zid=None,
                )
            )
        assert se_p1.value.code == 0
        # Publish generation 2 BEFORE running real runner discovery on generation 1's captured --tsv argument!
        rs2 = "20261226041010"
        _step722_p4_seed_session(r_db, rs2, "rr-ch2", "Comet", "kometa", lang="en", selected=1)
        r_db.link_session_to_project(r_pid, rs2)
        r_db.update_project(r_pid, {"description": "Runner Desc V2"})
        with pytest.raises(SystemExit) as se_p2:
            desk.cmd_export_project_deck(
                SimpleNamespace(
                    config=None, project_id=r_pid, language="en",
                    send_to_anki=True, json_output=True, json=False, zid=None,
                )
            )
        assert se_p2.value.code == 0

    assert len(proj_cmds) == 2
    tsv_gen1 = Path(proj_cmds[0][proj_cmds[0].index("--tsv") + 1])
    tsv_gen2 = Path(proj_cmds[1][proj_cmds[1].index("--tsv") + 1])
    assert tsv_gen1.parent != tsv_gen2.parent
    rec1 = _step723_p4_invoke_real_runner_discovery(tsv_gen1, tmp_path=tmp_path, monkeypatch=monkeypatch)
    rec2 = _step723_p4_invoke_real_runner_discovery(tsv_gen2, tmp_path=tmp_path, monkeypatch=monkeypatch)
    assert "detached_import" in Path(rec1["tsv_arg"]).parts and "detached_import" in Path(rec1["meta_arg"]).parts
    assert Path(rec1["tsv_arg"]).with_suffix(".json") == Path(rec1["meta_arg"])
    assert "Star" in rec1["tsv_text"] and "Comet" not in rec1["tsv_text"]
    assert rec1["meta_json"]["total_words"] == 1
    assert rec1["meta_json"]["deck_descriptions"].get("English::RealRunnerBook") == "Runner Desc V1"
    assert "Star" in rec2["tsv_text"] and "Comet" in rec2["tsv_text"]
    assert rec2["meta_json"]["total_words"] == 2
    assert rec2["meta_json"]["deck_descriptions"].get("English::RealRunnerBook") == "Runner Desc V2"
    assert export_pub.active_canonical_lock_count() == 0


def test_step723_phase4_a5_paired_journal_rollback_restart_blocking_and_companions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 4 (Task 4.5/A5): Paired journaled rollback, provenance guard, restart block & companions."""
    import os
    import kardenwort_export_publication as export_pub
    from kardenwort_desk import ErrorCode, StructuredError

    env = _make_project_env(tmp_path / "a5_rb")
    db: KardenwortDB = env["db"]
    cfg, paths = env["config"], env["resolved_paths"]
    cfg.set("settings", "favorites_prefix", "")
    fav_dir = desk.resolve_favorites_output_dir(paths, cfg)

    pid = db.create_project("RollbackBook", slug="rb-book", description="V1")
    s1 = "20261226051001"
    _step722_p4_seed_session(db, s1, "rb1", "Cat", "kot", lang="en", selected=1)
    db.link_session_to_project(pid, s1)

    # 1. Fresh pair (prior absence): fail component 2 replacement -> component 1 removed cleanly, retry succeeds!
    orig_pub_fresh = export_pub._publish_fresh_exclusive
    fresh_hits = 0

    def _fail_second_fresh(staged, dest, staged_id):
        nonlocal fresh_hits
        fresh_hits += 1
        if fresh_hits == 2:
            raise OSError("Simulated fresh component 2 failure")
        return orig_pub_fresh(staged, dest, staged_id)

    with monkeypatch.context() as mp:
        mp.setattr(export_pub, "_publish_fresh_exclusive", _fail_second_fresh)
        with pytest.raises(StructuredError) as f_err:
            desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
    assert f_err.value.details.get("rollback_state") == "restored"
    assert not (fav_dir / "1-rb-book.en.tsv").exists()
    assert not (fav_dir / "1-rb-book.en.json").exists()
    assert list((fav_dir / "_kardenwort_exports" / ".m" / "j").glob("*.kwjournal")) == []

    # Same-path retry succeeds cleanly after fresh rollback
    r_v1 = desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
    tsv_p, json_p = Path(r_v1["tsv_path"]), Path(r_v1["json_path"])
    v1_tsv_bytes, v1_json_bytes = tsv_p.read_bytes(), json_p.read_bytes()

    # Add Dog for V2 repeat-export failure tests
    s2 = "20261226051002"
    _step722_p4_seed_session(db, s2, "rb2", "Dog", "sobaka", lang="en", selected=1)
    db.link_session_to_project(pid, s2)
    db.update_project(pid, {"description": "V2"})

    # 2. Interrupt staging -> zero public changes, zero leftover journal/backups
    with monkeypatch.context() as mp:
        mp.setattr(
            export_pub,
            "stage_bytes_exclusive_private",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("Stage boom")),
        )
        with pytest.raises(OSError):
            desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
    assert tsv_p.read_bytes() == v1_tsv_bytes and json_p.read_bytes() == v1_json_bytes
    assert list((fav_dir / "_kardenwort_exports" / ".m" / "j").glob("*.kwjournal")) == []

    # 3. Post-preflight component 1 & 2 replace failures on existing pair -> restore cleanly & regenerate proofs!
    orig_replace = os.replace

    def _fail_tsv_replace(src, dst):
        if Path(dst) == tsv_p:
            raise PermissionError("Simulated post-preflight TSV lock")
        return orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _fail_tsv_replace)
        with pytest.raises(StructuredError) as r1_err:
            desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
    assert r1_err.value.details.get("rollback_state") == "restored"
    assert tsv_p.read_bytes() == v1_tsv_bytes and json_p.read_bytes() == v1_json_bytes

    def _fail_json_replace(src, dst):
        if Path(dst) == json_p:
            raise PermissionError("Simulated post-preflight JSON lock")
        return orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _fail_json_replace)
        with pytest.raises(StructuredError) as r2_err:
            desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
    assert r2_err.value.details.get("rollback_state") == "restored"
    assert tsv_p.read_bytes() == v1_tsv_bytes and json_p.read_bytes() == v1_json_bytes
    assert export_pub.read_ownership_proof(fav_dir, export_pub.canonical_path_str(tsv_p))["status"] == "valid"
    assert list((fav_dir / "_kardenwort_exports" / ".m" / "j").glob("*.kwjournal")) == []
    assert list((fav_dir / "_kardenwort_exports" / ".m" / "b").glob("*.kwbak")) == []

    # 4. Proof write failure on component 1 AND component 2 -> rolls back cleanly and same-path retry succeeds!
    orig_proof = export_pub._write_pair_member_proof
    for fail_on in (1, 2):
        proof_hits = 0

        def _fail_nth_proof(root_dir, item, op_id, *, label, _target=fail_on):
            nonlocal proof_hits
            proof_hits += 1
            if proof_hits == _target:
                raise OSError(f"Simulated proof write {_target} failure")
            return orig_proof(root_dir, item, op_id, label=label)

        with monkeypatch.context() as mp:
            mp.setattr(export_pub, "_write_pair_member_proof", _fail_nth_proof)
            with pytest.raises(StructuredError) as pr_err:
                desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
        assert pr_err.value.details.get("rollback_state") == "restored", fail_on
        assert tsv_p.read_bytes() == v1_tsv_bytes and json_p.read_bytes() == v1_json_bytes

    # 4b. Interrupt rollback itself (restore failure) -> retains .kwjournal + .kwbak and blocks single & paired reuse!
    env_rb_fail = _make_project_env(tmp_path / "a5_rb_itself")
    rf_db, rf_cfg, rf_paths = env_rb_fail["db"], env_rb_fail["config"], env_rb_fail["resolved_paths"]
    rf_cfg.set("settings", "favorites_prefix", "")
    rf_fav = desk.resolve_favorites_output_dir(rf_paths, rf_cfg)
    rf_pid = rf_db.create_project("RbFailBook", slug="rbf-book")
    rfs1 = "20261226051031"
    _step722_p4_seed_session(rf_db, rfs1, "rf1", "Owl", "sova", lang="en", selected=1)
    rf_db.link_session_to_project(rf_pid, rfs1)
    rf_r1 = desk.aggregate_project_materials(rf_pid, config=rf_cfg, resolved_paths=rf_paths, language="en")
    rf_json = Path(rf_r1["json_path"])
    rfs2 = "20261226051032"
    _step722_p4_seed_session(rf_db, rfs2, "rf2", "Hawk", "yastreb", lang="en", selected=1)
    rf_db.link_session_to_project(rf_pid, rfs2)

    def _deny_rf_json(src, dst):
        if Path(dst) == rf_json:
            raise PermissionError("Deny JSON")
        return orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _deny_rf_json)
        mp.setattr(
            export_pub,
            "_restore_prior_member_from_backup",
            lambda *a, **kw: (_ for _ in ()).throw(OSError("Rollback disk I/O error")),
        )
        with pytest.raises(StructuredError) as rbf_err:
            desk.aggregate_project_materials(rf_pid, config=rf_cfg, resolved_paths=rf_paths, language="en")
    assert rbf_err.value.details.get("rollback_state") == "uncertain"
    assert len(list((rf_fav / "_kardenwort_exports" / ".m" / "j").glob("*.kwjournal"))) == 1
    assert len(list((rf_fav / "_kardenwort_exports" / ".m" / "b").glob("*.kwbak"))) >= 1
    with pytest.raises(StructuredError) as rbf_blk:
        desk.aggregate_project_materials(rf_pid, config=rf_cfg, resolved_paths=rf_paths, language="en")
    assert rbf_blk.value.error_code == ErrorCode.INVALID_STATE

    # Verify CLI & native UI structured error reporting exposes operation_id, components, and zero private paths
    from types import SimpleNamespace
    import io
    import sys

    cli_stderr = io.StringIO()
    with monkeypatch.context() as mp:
        mp.setattr(desk, "load_config", lambda _c=None: (rf_cfg, rf_paths, {}, {}))
        mp.setattr(sys, "stderr", cli_stderr)
        with pytest.raises(SystemExit) as cli_se:
            desk.cmd_export_project_deck(
                SimpleNamespace(
                    config=None, project_id=rf_pid, language="en",
                    send_to_anki=False, json_output=True, json=False, zid=None,
                )
            )
    assert cli_se.value.code == 1
    cli_err_obj = json.loads(cli_stderr.getvalue().strip().splitlines()[-1])
    assert cli_err_obj["error_code"] == "INVALID_STATE"
    assert cli_err_obj["details"]["operation_id"] and cli_err_obj["details"]["reconciliation"]
    assert "_kardenwort_exports" not in cli_stderr.getvalue()

    # Same-path retry after regenerated proofs succeeds cleanly!
    r_v2 = desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
    assert Path(r_v2["tsv_path"]) == tsv_p and Path(r_v2["json_path"]) == json_p
    assert r_v2["total_words"] == 2

    # 5. Provenance-checked rollback vs external replacement WITH IDENTICAL BYTES under a NEW inode!
    #    Component 1 gets replaced externally with identical bytes before component 2 fails -> MUST preserve it,
    #    mark rollback uncertain, retain .kwjournal + .kwbak, and block single & paired reuse across restart!
    s3 = "20261226051003"
    _step722_p4_seed_session(db, s3, "rb3", "Bird", "ptitsa", lang="en", selected=1)
    db.link_session_to_project(pid, s3)
    ext_replaced = False
    ext_inode_box: list[tuple[int, int]] = []

    def _replace_with_external_identical_bytes(src, dst):
        nonlocal ext_replaced
        if Path(dst) == json_p and not ext_replaced:
            ext_replaced = True
            # Swap component 1 with a brand-new inode containing the EXACT SAME bytes just published
            ident_bytes = tsv_p.read_bytes()
            ext_tmp = tmp_path / "ext_identical.tmp"
            ext_tmp.write_bytes(ident_bytes)
            orig_replace(ext_tmp, tsv_p)
            st_ext = os.lstat(tsv_p)
            ext_inode_box.append((int(st_ext.st_dev), int(st_ext.st_ino)))
            raise PermissionError("Simulated JSON replace fail after external identical-byte TSV swap")
        return orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _replace_with_external_identical_bytes)
        with pytest.raises(StructuredError) as ext_err:
            desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
    ext_details = ext_err.value.details
    assert ext_details["rollback_state"] == "uncertain"
    assert ext_details["operation_id"]
    assert ext_details["reconciliation"]
    assert ext_details["export_effects"]["prepared"] is True
    comp_states = {c["role"]: c for c in ext_details["components"]}
    assert comp_states["project_tsv"]["state"] == "preserved_external"
    assert comp_states["project_tsv"]["label"] == tsv_p.name
    assert "_kardenwort_exports" not in json.dumps(ext_details)
    # Competing external file identity survived untouched (was NOT overwritten by rollback)
    st_after = os.lstat(tsv_p)
    assert (int(st_after.st_dev), int(st_after.st_ino)) == ext_inode_box[0]
    # .kwjournal and .kwbak retained, blocking BOTH paired and single-file reuse across restarts!
    j_files = list((fav_dir / "_kardenwort_exports" / ".m" / "j").glob("*.kwjournal"))
    b_files = list((fav_dir / "_kardenwort_exports" / ".m" / "b").glob("*.kwbak"))
    assert len(j_files) == 1 and len(b_files) >= 1
    with pytest.raises(StructuredError) as blk_pair:
        desk.aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="en")
    assert blk_pair.value.error_code == ErrorCode.INVALID_STATE
    with pytest.raises(export_pub.ExportPublicationError) as blk_single:
        export_pub.preflight_publication_set(
            fav_dir,
            ({
                "role": "study_tsv",
                "owner": {"kind": "other", "canonical_dest": str(tsv_p)},
                "flat_rel_parts": (tsv_p.name,),
                "owner_rel_parts": ("_kardenwort_exports", "other", "a" * 32, tsv_p.name),
                "is_tsv": True,
            },),
            label="single blocked test",
        )
    assert blk_single.value.error_code == "INVALID_STATE"

    # 6. Interrupted interval between public write and journal ack retains journal & blocks reuse
    env_j = _make_project_env(tmp_path / "a5_jack")
    j_db, j_cfg, j_paths = env_j["db"], env_j["config"], env_j["resolved_paths"]
    j_cfg.set("settings", "favorites_prefix", "")
    j_fav = desk.resolve_favorites_output_dir(j_paths, j_cfg)
    j_pid = j_db.create_project("JackBook", slug="jack-book")
    js1 = "20261226051011"
    _step722_p4_seed_session(j_db, js1, "j1", "Fox", "lisa", lang="en", selected=1)
    j_db.link_session_to_project(j_pid, js1)
    orig_write_j = export_pub._write_pair_journal
    j_calls = 0

    def _fail_post_write_journal_ack(root_dir, op_id, journal_doc, *, label):
        nonlocal j_calls
        j_calls += 1
        # Call 1 = prepared, Call 2 = replacing comp 0, Call 3 = post-write replaced ack for comp 0 -> FAIL!
        if j_calls == 3:
            raise OSError("Simulated crash between public write and journal ack")
        return orig_write_j(root_dir, op_id, journal_doc, label=label)

    with monkeypatch.context() as mp:
        mp.setattr(export_pub, "_write_pair_journal", _fail_post_write_journal_ack)
        with pytest.raises(StructuredError) as jack_err:
            desk.aggregate_project_materials(j_pid, config=j_cfg, resolved_paths=j_paths, language="en")
    assert jack_err.value.details.get("rollback_state") == "uncertain"
    assert len(list((j_fav / "_kardenwort_exports" / ".m" / "j").glob("*.kwjournal"))) == 1
    with pytest.raises(StructuredError) as jack_blk:
        desk.aggregate_project_materials(j_pid, config=j_cfg, resolved_paths=j_paths, language="en")
    assert jack_blk.value.error_code == ErrorCode.INVALID_STATE

    # 7. Corrupt / malformed .kwjournal blocks reuse with INVALID_STATE and is never deleted or auto-restored
    corrupt_j = list((j_fav / "_kardenwort_exports" / ".m" / "j").glob("*.kwjournal"))[0]
    corrupt_j.write_text("{CORRUPT-NOT-JSON", encoding="utf-8")
    with pytest.raises(StructuredError) as cor_err:
        desk.aggregate_project_materials(j_pid, config=j_cfg, resolved_paths=j_paths, language="en")
    assert cor_err.value.error_code == ErrorCode.INVALID_STATE
    assert corrupt_j.is_file() and corrupt_j.read_text(encoding="utf-8") == "{CORRUPT-NOT-JSON"

    # 8. Companion pair (study_tsv + companion_txt): rollback on companion failure + source-commit failure
    c_env = _make_project_env(tmp_path / "a5_comp")
    c_cfg, c_paths = c_env["config"], c_env["resolved_paths"]
    c_cfg.set("storage", "backend", "tsv")
    c_paths["storage_backend"] = "tsv"
    c_cfg.set("settings", "favorites_prefix", "")
    c_cfg.set("settings", "save_to_favorites_on_export", "true")
    c_cfg.set("settings", "send_to_anki_after_export", "true")
    c_cfg.set("settings", "copy_source_txt_to_favorites_on_export", "true")
    c_fav = desk.resolve_favorites_output_dir(c_paths, c_cfg)
    c_src_dir = tmp_path / "a5_comp_src"
    c_tsv = c_src_dir / "20261226051021-comp.en.tsv"
    c_txt = c_src_dir / "20261226051021-comp.en.txt"
    _step723_p4_write_two_row_tsv(c_tsv, "Leaf", "Root")
    c_txt.write_text("Leaf. Root.", encoding="utf-8")
    comp_dispatches: list[Any] = []

    with monkeypatch.context() as mp:
        mp.setattr(desk, "run_detached_import", lambda *a, **kw: comp_dispatches.append(a) or (1, "log"))
        r_c1 = desk.core_export(c_tsv, [0], c_cfg, c_paths, zid="20261226051021", language="en")
    c_pub_tsv = Path(r_c1["tsv"])
    c_pub_txt = Path(r_c1["companion_txt"])
    c1_tsv_bytes, c1_txt_bytes = c_pub_tsv.read_bytes(), c_pub_txt.read_bytes()
    assert len(comp_dispatches) == 1

    # Fail companion TXT replacement on repeat export -> study TSV rolls back cleanly, 0 new dispatches!
    c_txt.write_text("Leaf. Root. Updated.", encoding="utf-8")

    def _fail_comp_txt(src, dst):
        if Path(dst) == c_pub_txt:
            raise PermissionError("Simulated companion TXT replace deny")
        return orig_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(os, "replace", _fail_comp_txt)
        mp.setattr(desk, "run_detached_import", lambda *a, **kw: comp_dispatches.append(a) or (2, "log"))
        with pytest.raises(StructuredError) as comp_err:
            desk.core_export(c_tsv, [1], c_cfg, c_paths, zid="20261226051021", language="en")
    assert comp_err.value.details.get("rollback_state") == "restored"
    assert c_pub_tsv.read_bytes() == c1_tsv_bytes and c_pub_txt.read_bytes() == c1_txt_bytes
    assert len(comp_dispatches) == 1

    # Fail working-TSV source commit AFTER successful companion pair publication -> pair stays published, 0 importers!
    orig_save_tsv = desk.save_tsv_rows_safely

    def _fail_working_source_commit(path, *a, **kw):
        if kw.get("purpose") == "working" and Path(path) == c_tsv:
            raise OSError("Simulated working source commit fail")
        return orig_save_tsv(path, *a, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(desk, "save_tsv_rows_safely", _fail_working_source_commit)
        mp.setattr(desk, "run_detached_import", lambda *a, **kw: comp_dispatches.append(a) or (3, "log"))
        with pytest.raises(StructuredError) as src_fail_err:
            desk.core_export(c_tsv, [1], c_cfg, c_paths, zid="20261226051021", language="en")
    assert src_fail_err.value.details["export_effects"]["source_selection_state"] == "failed"
    assert src_fail_err.value.details["export_effects"]["import_state"] == "not_requested"
    assert "Root" in c_pub_tsv.read_text(encoding="utf-8")
    assert "Updated." in c_pub_txt.read_text(encoding="utf-8")
    assert len(comp_dispatches) == 1
    assert c_fav.is_dir() and export_pub.active_canonical_lock_count() == 0


def test_step723_phase5_a6_beim_project_aggregate_synthesis_and_fingerprint(tmp_path: Path) -> None:
    """Step 7.23 Phase 5 Tasks 5.1 & 5.5 (A6): Project export, synthesis, materialization & fingerprint on Beim."""
    import csv

    with _AdminControllerFixture(tmp_path / "a6_proj") as fx:
        env = fx.env
        db, cfg, paths, adapter = env["db"], env["config"], env["resolved_paths"], env["adapter"]
        cfg.set("settings", "favorites_prefix", "")
        cfg.set("settings", "save_to_favorites_on_export", "true")
        cfg.set("settings", "send_to_anki_after_export", "false")

        pid = db.create_project("BeimBook", slug="beim-book")
        s1_zid = "20261226060201"
        s2_zid = "20261226060202"
        adapter.save_session(
            session_zid=s1_zid,
            slug="beim-ch1",
            source_language="de",
            target_language="ru",
            text_mode="multi",
            source_raw_text="Beim Haus.\nAm Baum.",
            sentences=[
                {"sentence_index": 1, "sentence_source": "Beim Haus.", "sentence_destination": "At the house."},
                {"sentence_index": 2, "sentence_source": "Am Baum.", "sentence_destination": "At the tree."},
            ],
            words=[
                {
                    "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                    "lemma": "bei", "word_destination": "at", "selected": 0,
                },
                {
                    "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                    "lemma": "der", "word_destination": "the", "selected": 0,
                },
                {
                    "sentence_index": 1, "token_order": 1, "quotation": "Haus",
                    "lemma": "Haus", "word_destination": "house", "selected": 0,
                },
                {
                    "sentence_index": 2, "token_order": 0, "quotation": "Baum",
                    "lemma": "Baum", "word_destination": "tree", "selected": 0,
                },
            ],
        )
        adapter.save_session(
            session_zid=s2_zid,
            slug="vogel-ch2",
            source_language="de",
            target_language="ru",
            text_mode="single",
            source_raw_text="Der Vogel.",
            sentences=[
                {"sentence_index": 1, "sentence_source": "Der Vogel.", "sentence_destination": "The bird."},
            ],
            words=[
                {
                    "sentence_index": 1, "token_order": 0, "quotation": "Vogel",
                    "lemma": "Vogel", "word_destination": "bird", "selected": 1,
                    "extra_fields": {"CustomTag": "sky"},
                },
            ],
        )
        db.link_session_to_project(pid, s1_zid, order_index=0)
        db.link_session_to_project(pid, s2_zid, order_index=1)

        # Select ONLY der from Beim in Overview (both child flags remain 0)
        assert adapter.update_word_selection(
            s1_zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
        ) is True

        # Explicit 1-card export yields only der
        exp1 = adapter.export_favorites(
            s1_zid,
            target_coordinates=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "der"}],
            language="de",
            overview=True,
        )
        with open(exp1["tsv"], "r", encoding="utf-8", newline="") as fh:
            rows_exp1 = [r for r in csv.reader(fh, delimiter="\t") if r and not r[0].startswith("#")]
        assert [r[rows_exp1[0].index("WordSource")] for r in rows_exp1[1:]] == ["der"]

        # Selected-only project export MUST emit ONLY der (never bei) + Vogel with aligned CustomTag
        agg = aggregate_project_materials(pid, config=cfg, resolved_paths=paths, language="de", export_all=False)
        with open(agg["tsv_path"], "r", encoding="utf-8", newline="") as fh:
            agg_rows = [r for r in csv.reader(fh, delimiter="\t") if r and not r[0].startswith("#")]
        hdrs = agg_rows[0]
        lem_col = hdrs.index("WordSource")
        tag_col = hdrs.index("CustomTag")
        exported_pairs = [(r[lem_col], r[tag_col]) for r in agg_rows[1:]]
        assert exported_pairs == [("der", ""), ("Vogel", "sky")], f"A6 project leak: {exported_pairs}"

        # Child words.selected on s1 remains 0 for both bei and der
        s1_words = {
            (w["sentence_index"], w["token_order"], w["lemma"]): w["selected"]
            for w in db.get_words_by_session(s1_zid)
        }
        assert s1_words[(1, 0, "bei")] == 0 and s1_words[(1, 0, "der")] == 0

        # selected_count counts distinct selected slots (1 for partial der at (1, 0))
        page_sessions, _ = db.search_sessions(project_id=pid)
        sel_count_by_zid = {s["zid"]: s["selected_count"] for s in page_sessions}
        assert sel_count_by_zid[s1_zid] == 1 and sel_count_by_zid[s2_zid] == 1
        tree_nodes = db.get_project_tree(pid)
        tree_sel = {s["session_zid"]: s["selected_count"] for s in tree_nodes[0]["sessions"]}
        assert tree_sel[s1_zid] == 1 and tree_sel[s2_zid] == 1

        # Fingerprint changes when Overview switches der -> bei at identical (1, 0), invalidating reuse!
        with db.get_connection(read_only=True) as ro_conn:
            fp_der = db.compute_project_synthesis_inputs_fingerprint(pid, connection=ro_conn)
        assert fp_der is not None

        st_m1, pay_m1 = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/synthesize",
            {"project_id": pid, "materialize": True, "language": "de", "enrich_headings": False},
        )
        assert st_m1 == 200 and pay_m1["data"]["materialized"] is True
        mat_zid_1 = pay_m1["data"]["session_zid"]
        fresh_ad = SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=db.db_path)
        mat_restored_1 = fresh_ad.restore_session(mat_zid_1, include_overview_selections=True)
        mat_sel_1 = [w["lemma"] for w in mat_restored_1["words"] if int(w.get("selected") or 0) == 1]
        assert mat_sel_1 == ["der", "Vogel"], f"Materialized session widened: {mat_sel_1}"
        mat_child_1 = {w["lemma"]: w["selected"] for w in db.get_words_by_session(mat_zid_1)}
        assert mat_child_1["bei"] == 0 and mat_child_1["der"] == 0

        # Switch Overview selection on s1 from der -> bei at identical (1, 0)
        assert adapter.update_word_selection(
            s1_zid, 0, 0, False, target_sentence_idx=1, overview=True, target_lemma="der"
        ) is True
        assert adapter.update_word_selection(
            s1_zid, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei"
        ) is True
        with db.get_connection(read_only=True) as ro_conn:
            fp_bei = db.compute_project_synthesis_inputs_fingerprint(pid, connection=ro_conn)
        assert fp_bei != fp_der, "Switching der -> bei at (1, 0) failed to invalidate synthesis fingerprint!"

        # Explicit reuse of mat_zid_1 MUST NOT reuse stale der selection; fresh synthesis yields bei + Vogel
        st_m2, pay_m2 = _admin_json_request(
            fx.base_url, fx.token, "POST", "/api/v1/admin/projects/synthesize",
            {"project_id": pid, "materialize": True, "language": "de", "enrich_headings": False},
        )
        assert st_m2 == 200 and pay_m2["data"]["reused"] is False
        mat_zid_2 = pay_m2["data"]["session_zid"]
        assert mat_zid_2 != mat_zid_1
        mat_restored_2 = fresh_ad.restore_session(mat_zid_2, include_overview_selections=True)
        mat_sel_2 = [w["lemma"] for w in mat_restored_2["words"] if int(w.get("selected") or 0) == 1]
        assert mat_sel_2 == ["bei", "Vogel"], f"Switched materialized session wrong: {mat_sel_2}"


def test_step723_phase5_a6_comparison_recovery_transfer_block_and_render_refusal(tmp_path: Path) -> None:
    """Step 7.23 Phase 5 Task 5.5 (A6): Comparison, recovery, Phase-5 transfer block, & render refusal."""
    import sqlite3

    with _AdminControllerFixture(tmp_path / "a6_cmp") as fx:
        env = fx.env
        db, cfg, paths, adapter = env["db"], env["config"], env["resolved_paths"], env["adapter"]
        db_file = db.db_path
        pid = db.create_project("RefusalBook", slug="refusal-book")

        z_der = "20261226060301"
        z_bei = "20261226060302"
        z_whole = "20261226060303"
        z_empty = "20261226060304"
        z_rec = "20261226060305"

        for sz, slug in (
            (z_der, "beim-der"), (z_bei, "beim-bei"), (z_whole, "beim-whole"), (z_empty, "beim-empty")
        ):
            adapter.save_session(
                session_zid=sz,
                slug=slug,
                source_language="de",
                target_language="ru",
                text_mode="multi",
                source_raw_text="Beim Haus.\nEin Baum.",
                sentences=[
                    {"sentence_index": 1, "sentence_source": "Beim Haus.", "sentence_destination": "Dom."},
                    {"sentence_index": 2, "sentence_source": "Ein Baum.", "sentence_destination": "Tree."},
                ],
                words=[
                    {
                        "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                        "lemma": "bei", "word_destination": "at", "selected": 0,
                    },
                    {
                        "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                        "lemma": "der", "word_destination": "the", "selected": 0,
                    },
                    {
                        "sentence_index": 1, "token_order": 1, "quotation": "Haus",
                        "lemma": "Haus", "word_destination": "house", "selected": 0,
                    },
                    {
                        "sentence_index": 2, "token_order": 0, "quotation": "Baum",
                        "lemma": "Baum", "word_destination": "tree", "selected": 0,
                    },
                ],
            )
        db.link_session_to_project(pid, z_der, order_index=0)

        assert adapter.update_word_selection(
            z_der, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
        ) is True
        assert adapter.update_word_selection(
            z_bei, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei"
        ) is True
        assert adapter.update_word_selection(
            z_whole, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei"
        ) is True
        assert adapter.update_word_selection(
            z_whole, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
        ) is True

        # 1. Comparison detects der vs bei at identical (1, 0) slot!
        cmp_diff = desk.compare_historical_sessions_readonly(db_file, z_der, z_bei)
        assert cmp_diff["comparable"] is True and cmp_diff["identical"] is False
        assert cmp_diff["overview_selection_diffs"] == {
            "missing_in_imported": [[1, 0, "der"]],
            "additional_in_imported": [[1, 0, "bei"]],
        }
        cmp_whole = desk.compare_historical_sessions_readonly(db_file, z_der, z_whole)
        assert cmp_whole["identical"] is False
        assert cmp_whole["overview_selection_diffs"] == {
            "missing_in_imported": [[1, 0, "der"]],
            "additional_in_imported": [[1, 0]],
        }

        # 2. Recovery from verified SQLite source into fresh owner preserves ONLY der (never widens to bei)
        rec_out = desk.recover_session_from_verified_source(db_file, source_zid=z_der, target_zid=z_rec)
        assert rec_out["recovered_zid"] == z_rec and rec_out["overview_selections"] == 1
        cmp_rec = desk.compare_historical_sessions_readonly(db_file, z_der, z_rec)
        assert cmp_rec["comparable"] is True and cmp_rec["identical"] is True
        fresh_ad = SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=db_file)
        rec_restored = fresh_ad.restore_session(z_rec, include_overview_selections=True)
        assert [w["lemma"] for w in rec_restored["words"] if int(w.get("selected") or 0) == 1] == ["der"]
        assert all(w["selected"] == 0 for w in db.get_words_by_session(z_rec))

        # 3. Phase 6 conditional v4: partial session downloads as exact_v4 across all 3 GET aliases
        snap_der = fresh_ad.build_download_transfer_snapshot(z_der)
        assert snap_der["overview_selection_coords"] == [(1, 0, "der")]
        for dl_route in (
            f"/sessions/{z_der}/tsv",
            f"/api/v1/sessions/{z_der}/tsv",
            f"/api/v1/admin/sessions/{z_der}/tsv",
        ):
            st_b, raw_b = _admin_raw_request(fx.base_url, fx.token, "GET", dl_route)
            assert st_b == 200 and b"# kardenwort-desk-tsv-meta:" in raw_b, (dl_route, st_b, raw_b[:200])
            dl_meta_v4 = json.loads(
                raw_b.decode("utf-8").splitlines()[0][len("# kardenwort-desk-tsv-meta:"):].strip()
            )
            assert dl_meta_v4["version"] == 4 and len(dl_meta_v4["overview_members"]) == 1

        # Empty and whole-slot sessions STILL download cleanly as v3
        for ok_z in (z_whole, z_empty):
            st_ok, raw_ok = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{ok_z}/tsv")
            assert st_ok == 200 and b"# kardenwort-desk-tsv-meta:" in raw_ok, (ok_z, st_ok)
            dl_meta_v3 = json.loads(
                raw_ok.decode("utf-8").splitlines()[0][len("# kardenwort-desk-tsv-meta:"):].strip()
            )
            assert dl_meta_v3["version"] == 3 and "overview_members" not in dl_meta_v3

        # 4. Container render flow on valid der-only Beim marks ONLY der selected in Overview
        if not cfg.has_section("sentences_mode"):
            cfg.add_section("sentences_mode")
        cfg.set("sentences_mode", "enabled", "true")
        cfg.set("sentences_mode", "min_sentences", "2")
        cfg.set("sentences_mode", "multi_mode_decompose", "true")
        cfg.set("sentences_mode", "delivery_mode", "container")
        restored_der = fresh_ad.restore_session(z_der, include_overview_selections=False)
        html_ok = desk.run_render_flow(
            restored_der["source_text"],
            "de",
            z_der,
            "multi",
            cfg,
            paths,
            read_only=True,
            spawn_children=False,
        )
        assert html_ok and "Beim" in html_ok
        entries_der = set(fresh_ad.get_overview_selection_entries(z_der))
        h_der = restored_der["headers"]
        rows_der = restored_der["data_rows"]
        col_tok = h_der.index("TokenOrder")
        col_s = h_der.index("SentenceSourceIndex")
        col_sel = h_der.index("DeskSelected")
        col_lem = h_der.index("WordSource")
        idx_bei = [i for i, r in enumerate(rows_der) if r[col_lem] == "bei"][0]
        idx_der = [i for i, r in enumerate(rows_der) if r[col_lem] == "der"][0]
        assert desk._overview_row_is_selected(
            rows_der, [idx_der], "0", col_tok, col_sel, entries_der, True, col_index=col_s, col_lemma=col_lem
        ) == "1"
        assert desk._overview_row_is_selected(
            rows_der, [idx_bei], "0", col_tok, col_sel, entries_der, True, col_index=col_s, col_lemma=col_lem
        ) == "0"

        # 5. Damaged upgraded DB (delete sole detail row for z_der) fails closed with INVALID_STATE everywhere
        with sqlite3.connect(str(db_file)) as raw_c:
            raw_c.execute("DELETE FROM overview_selection_members WHERE session_zid = ?;", (z_der,))
            raw_c.commit()

        with pytest.raises(StructuredError) as cmp_dmg:
            desk.compare_historical_sessions_readonly(db_file, z_der, z_bei)
        assert cmp_dmg.value.error_code == ErrorCode.INVALID_STATE

        with pytest.raises(StructuredError) as rec_dmg:
            desk.recover_session_from_verified_source(db_file, source_zid=z_der, target_zid="20261226060309")
        assert rec_dmg.value.error_code == ErrorCode.INVALID_STATE

        st_dl_dmg, raw_dl_dmg = _admin_raw_request(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_der}/tsv")
        assert st_dl_dmg == 500 and json.loads(raw_dl_dmg.decode("utf-8"))["error_code"] == "INVALID_STATE"

        st_syn_dmg, pay_syn_dmg = _admin_json_request(
            fx.base_url, fx.token, "GET", f"/api/v1/admin/projects/synthesize?project_id={pid}&language=de"
        )
        assert st_syn_dmg == 500 and pay_syn_dmg.get("error_code") == "INVALID_STATE"

        with pytest.raises(StructuredError) as ren_dmg:
            desk.run_render_flow(
                restored_der["source_text"],
                "de",
                z_der,
                "multi",
                cfg,
                paths,
                read_only=True,
                spawn_children=False,
            )
        assert ren_dmg.value.error_code == ErrorCode.INVALID_STATE


def test_step723_phase6_a6_v4_transport_aliases_mappings_recovery_and_shared_selection(tmp_path: Path) -> None:
    """Step 7.23 Phase 6 (Tasks 6.2-6.4 / A6): v4 transport across all aliases, changed mappings, & shared_selection."""
    import copy
    import urllib.error
    import urllib.request
    import kardenwort_tsv_contracts as tc
    from kardenwort_db import KardenwortDB

    def _raw_http(
        base_url: str,
        token: str,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {"X-API-Token": token}
        if extra_headers:
            headers.update(extra_headers)
        req = urllib.request.Request(f"{base_url}{path}", data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, hdrs, resp.read()
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return exc.code, hdrs, exc.read()

    # 1. Server shared_selection projection qualifies shared Overview slots ("s:t:lemma") and keeps unshared ("s:t")
    sample_words = [
        {"sentence_index": 1, "token_order": 0, "lemma": "bei", "pos": "ADP", "selected": 0},
        {"sentence_index": 1, "token_order": 0, "lemma": "der", "pos": "DET", "selected": 0},
        {"sentence_index": 1, "token_order": 1, "lemma": "Haus", "pos": "NOUN", "selected": 0},
        {
            "sentence_index": 2, "token_order": 0,
            "lemma": "\u039b\u038c\u0393\u039f\u03a3", "pos": "NOUN", "selected": 0,
        },
        {"sentence_index": 2, "token_order": 0, "lemma": "\u03ba\u03b1\u03af", "pos": "CCONJ", "selected": 0},
    ]
    proj_partial = desk.project_shared_selection(
        sample_words,
        overview_selections=[(1, 0, "der"), (1, 1), (2, 0, "\u039b\u038c\u0393\u039f\u03a3")],
    )
    assert set(proj_partial["overview_selections"].keys()) == {
        "1:0:der", "1:1", "2:0:\u03bb\u03cc\u03b3\u03bf\u03c2"
    }, proj_partial["overview_selections"]
    assert proj_partial["overview_selections"]["1:0:der"]["target_lemma"] == "der"
    assert "target_lemma" not in proj_partial["overview_selections"]["1:1"]
    assert proj_partial["overview_selections"]["2:0:\u03bb\u03cc\u03b3\u03bf\u03c2"]["target_lemma"] == (
        "\u03bb\u03cc\u03b3\u03bf\u03c2"
    )

    # Whole shared slot expands to both qualified members without falling back to bare "1:0"
    proj_whole_shared = desk.project_shared_selection(sample_words, overview_selections=[(1, 0), (1, 1)])
    assert set(proj_whole_shared["overview_selections"].keys()) == {"1:0:bei", "1:0:der", "1:1"}

    # 2. Live HTTP v4 round-trip across ALL 3 GET aliases & BOTH POST aliases (raw + JSON) under changed mappings
    with _AdminControllerFixture(tmp_path / "p6_v4") as fx:
        env = fx.env
        db, cfg, paths, adapter = env["db"], env["config"], env["resolved_paths"], env["adapter"]
        map_path = Path(paths["anki_mapping_file"])
        map_path.write_text(
            "[fields]\nTokenOrder\nSentenceSourceIndex\nSentenceSource\nSentenceDestination\n"
            "Quotation\nWordSource\nCustomValue\nCustomPick\nLeitnerBox\nNote\n"
            "[desk_columns]\nCustomValue = word_translation\nCustomPick = selected\n",
            encoding="utf-8",
        )

        # Seed: 4 child/Overview flag combos + sparse coords + 2 partial Unicode slots + 1 whole slot
        z_src = "20261226062001"
        z_whole = "20261226062002"
        z_empty = "20261226062003"
        adapter.save_session(
            session_zid=z_src,
            slug="beim-v4-src",
            source_language="de",
            target_language="ru",
            text_mode="multi",
            source_raw_text="Beim Haus.\n\u0414\u043e\u043c-\u0441\u0430\u0434.\n\u00dcberm Baum.",
            sentences=[
                {"sentence_index": 1, "sentence_source": "Beim Haus.", "sentence_destination": "U doma."},
                {
                    "sentence_index": 3, "sentence_source": "\u0414\u043e\u043c-\u0441\u0430\u0434.",
                    "sentence_destination": "Dom-sad.",
                },
                {"sentence_index": 5, "sentence_source": "\u00dcberm Baum.", "sentence_destination": "Nad derevom."},
            ],
            words=[
                # (1, 0) partial Overview (der only); child=0 for both -> (0,0) and (0,1)
                {
                    "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                    "lemma": "bei", "word_destination": "at", "selected": 0, "leitner_box": 1,
                    "extra_fields": {"Note": "line1\nline2"},
                },
                {
                    "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                    "lemma": "der", "word_destination": "the", "selected": 0, "leitner_box": 2,
                    "extra_fields": {"Note": "partial-der"},
                },
                # (1, 7) whole Overview + child=1 -> (1,1)
                {
                    "sentence_index": 1, "token_order": 7, "quotation": "Haus",
                    "lemma": "Haus", "word_destination": "house", "selected": 1, "leitner_box": 3,
                },
                # (3, 0) partial Cyrillic Overview (\u0434\u043e\u043c only) + child=1 on \u0441\u0430\u0434 -> (1,0)
                {
                    "sentence_index": 3, "token_order": 0, "quotation": "\u0414\u043e\u043c",
                    "lemma": "\u0434\u043e\u043c", "word_destination": "home", "selected": 0, "leitner_box": 1,
                },
                {
                    "sentence_index": 3, "token_order": 0, "quotation": "\u0414\u043e\u043c",
                    "lemma": "\u0441\u0430\u0434", "word_destination": "garden", "selected": 1, "leitner_box": 4,
                },
                # (5, 2) partial German umlaut Overview (\u00fcber only)
                {
                    "sentence_index": 5, "token_order": 2, "quotation": "\u00dcberm",
                    "lemma": "\u00fcber", "word_destination": "over", "selected": 0, "leitner_box": 1,
                },
                {
                    "sentence_index": 5, "token_order": 2, "quotation": "\u00dcberm",
                    "lemma": "der", "word_destination": "art5", "selected": 0, "leitner_box": 1,
                },
            ],
        )
        assert adapter.update_word_selection(
            z_src, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
        )
        assert adapter.update_word_selection(
            z_src, 0, 7, True, target_sentence_idx=1, overview=True, target_lemma="Haus"
        )
        assert adapter.update_word_selection(
            z_src, 0, 0, True, target_sentence_idx=3, overview=True, target_lemma="\u0434\u043e\u043c"
        )
        assert adapter.update_word_selection(
            z_src, 0, 2, True, target_sentence_idx=5, overview=True, target_lemma="\u00fcber"
        )

        # Valid whole-slot and empty sibling sessions MUST emit exact_v3 (version 3)
        for sz, is_whole in ((z_whole, True), (z_empty, False)):
            adapter.save_session(
                session_zid=sz, slug=f"sib-{sz}", source_language="de", target_language="ru",
                text_mode="single", source_raw_text="Beim Haus.",
                sentences=[{"sentence_index": 1, "sentence_source": "Beim Haus.", "sentence_destination": "Dom."}],
                words=[
                    {
                        "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                        "lemma": "bei", "word_destination": "at", "selected": 0,
                    },
                    {
                        "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                        "lemma": "der", "word_destination": "the", "selected": 0,
                    },
                ],
            )
            if is_whole:
                assert adapter.update_word_selection(
                    sz, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="bei"
                )
                assert adapter.update_word_selection(
                    sz, 0, 0, True, target_sentence_idx=1, overview=True, target_lemma="der"
                )
            st_sib, hdr_sib, raw_sib = _raw_http(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{sz}/tsv")
            assert st_sib == 200 and hdr_sib.get("x-desk-tsv-row-count") == "2"
            sib_meta = json.loads(raw_sib.decode("utf-8").splitlines()[0][len(tc.DESK_TSV_META_PREFIX):].strip())
            assert sib_meta["version"] == 3 and "overview_members" not in sib_meta

        # All 3 GET download aliases return byte-identical exact_v4 payloads & accurate X-Desk-TSV-Row-Count
        dl_bytes_list = []
        for dl_route in (
            f"/sessions/{z_src}/tsv",
            f"/api/v1/sessions/{z_src}/tsv",
            f"/api/v1/admin/sessions/{z_src}/tsv",
        ):
            st_dl, hdr_dl, raw_dl = _raw_http(fx.base_url, fx.token, "GET", dl_route)
            assert st_dl == 200, (dl_route, st_dl, raw_dl[:200])
            assert hdr_dl.get("x-desk-tsv-row-count") == "7"
            dl_bytes_list.append(raw_dl)
        assert dl_bytes_list[0] == dl_bytes_list[1] == dl_bytes_list[2]
        v4_bytes = dl_bytes_list[0]
        v4_text = v4_bytes.decode("utf-8")
        v4_meta_obj = json.loads(v4_text.splitlines()[0][len(tc.DESK_TSV_META_PREFIX):].strip())
        assert v4_meta_obj["version"] == 4
        assert len(v4_meta_obj["overview_members"]) == 3

        # REVERSE the receiving mapping before importing so receiver roles directly conflict with writer!
        map_path.write_text(
            "[fields]\nTokenOrder\nSentenceSourceIndex\nSentenceSource\nSentenceDestination\n"
            "Quotation\nWordSource\nCustomValue\nCustomPick\nLeitnerBox\nNote\n"
            "[desk_columns]\nCustomValue = selected\nCustomPick = word_translation\n",
            encoding="utf-8",
        )

        # Both POST import aliases in BOTH raw and JSON body formats (4 imports) -> exact_v4 & identical cold reads!
        imp_targets = (
            ("20261226062011", "/api/v1/sessions/import-tsv", "raw"),
            ("20261226062012", "/api/v1/sessions/import-tsv", "json"),
            ("20261226062013", "/api/v1/admin/sessions/import-tsv", "raw"),
            ("20261226062014", "/api/v1/admin/sessions/import-tsv", "json"),
        )
        for imp_zid, imp_route, fmt in imp_targets:
            if fmt == "raw":
                st_i, _, b_i = _raw_http(
                    fx.base_url, fx.token, "POST", f"{imp_route}?session_zid={imp_zid}", body=v4_bytes
                )
            else:
                st_i, _, b_i = _raw_http(
                    fx.base_url, fx.token, "POST", imp_route,
                    body=json.dumps({"session_zid": imp_zid, "tsv_content": v4_text}).encode("utf-8"),
                    extra_headers={"Content-Type": "application/json"},
                )
            assert st_i == 200, (imp_route, fmt, st_i, b_i)
            imp_data = json.loads(b_i.decode("utf-8"))["data"]
            assert imp_data["transport_version"] == 4
            assert imp_data["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V4
            assert imp_data["warnings"] == []
            cmp_1 = desk.compare_historical_sessions_readonly(db.db_path, z_src, imp_zid)
            assert cmp_1["comparable"] is True and cmp_1["identical"] is True, (imp_zid, cmp_1)

        # Second cold transfer cycle: re-download first import & re-import into fresh owner under reversed mapping
        st_dl2, _, raw_dl2 = _raw_http(fx.base_url, fx.token, "GET", "/api/v1/sessions/20261226062011/tsv")
        assert st_dl2 == 200
        z_cycle2 = "20261226062019"
        st_i2, _, b_i2 = _raw_http(
            fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={z_cycle2}", body=raw_dl2
        )
        assert st_i2 == 200
        d_i2 = json.loads(b_i2.decode("utf-8"))["data"]
        assert d_i2["transport_version"] == 4 and d_i2["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V4
        cmp_2 = desk.compare_historical_sessions_readonly(db.db_path, z_src, z_cycle2)
        assert cmp_2["comparable"] is True and cmp_2["identical"] is True, cmp_2

        # File restore (TsvStorageAdapter.restore_session), historical migration, & recovery on v4 without mapping
        v4_dir = tmp_path / "v4_files"
        v4_dir.mkdir()
        z_mig = "20261226062025"
        v4_file = v4_dir / f"{z_mig}-renamed.de.tsv"
        v4_file.write_bytes(v4_bytes)
        tsv_adapter = desk.TsvStorageAdapter(config=cfg, resolved_paths={"results_dir": v4_dir})
        restored_file = tsv_adapter.restore_session(z_mig, results_dir=v4_dir)
        assert restored_file["transport_version"] == 4
        assert restored_file["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V4
        assert restored_file["overview_selections"] == [
            (1, 0, "der"), (1, 7), (3, 0, "\u0434\u043e\u043c"), (5, 2, "\u00fcber")
        ]

        # Transfer immutability & source-skip messaging on v4 file (under TSV backend)
        tsv_cfg = configparser.ConfigParser()
        tsv_cfg.read_dict({sec: dict(cfg.items(sec)) for sec in cfg.sections()})
        if not tsv_cfg.has_section("storage"):
            tsv_cfg.add_section("storage")
        tsv_cfg.set("storage", "backend", "tsv")
        tsv_paths = dict(paths, results_dir=v4_dir, storage_backend="tsv")
        with pytest.raises(StructuredError) as edit_v4_exc:
            desk.core_edit_save(
                v4_file,
                [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "column": "CustomValue", "value": "x"}],
                config=tsv_cfg,
                resolved_paths=tsv_paths,
                language="de",
            )
        assert "import" in edit_v4_exc.value.message.lower() or "recover" in edit_v4_exc.value.message.lower()
        assert v4_file.read_bytes() == v4_bytes
        exp_v4_res = desk.core_export(
            v4_file,
            selected_row_ids=[],
            config=tsv_cfg,
            resolved_paths=tsv_paths,
            language="de",
            target_coordinates=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "der"}],
        )
        assert exp_v4_res["source_selection_skipped"] is True
        assert v4_file.read_bytes() == v4_bytes

        # Historical migration (migrate_tsvs_to_db) preserves exact_v4 and exact partial members
        mig_res = desk.migrate_tsvs_to_db(v4_dir, config=cfg, resolved_paths=paths)
        assert mig_res["ok"] is True and mig_res["migrated_sessions"] == 1
        assert mig_res["migrated_details"][0]["transport_version"] == 4
        assert mig_res["migrated_details"][0]["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V4
        assert desk.compare_historical_sessions_readonly(db.db_path, z_src, z_mig)["identical"] is True

        # Recovery (recover_session_from_verified_source) from v4 file without receiver mapping preserves exact_v4
        z_rec_v4 = "20261226062026"
        rec_v4 = desk.recover_session_from_verified_source(
            db.db_path, target_zid=z_rec_v4, source_tsv_path=v4_file, resolved_paths=paths
        )
        assert rec_v4["transport_version"] == 4 and rec_v4["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V4
        assert desk.compare_historical_sessions_readonly(db.db_path, z_src, z_rec_v4)["identical"] is True

        # Failed insert rollback: BEFORE INSERT trigger on overview_selections rolls back entire v4 import!
        z_fail_tx = "20261226062029"
        with db.get_connection() as conn:
            conn.execute(
                "CREATE TRIGGER trg_abort_v4_ov BEFORE INSERT ON overview_selections "
                f"WHEN NEW.session_zid = '{z_fail_tx}' "
                "BEGIN SELECT RAISE(ABORT, 'simulated v4 ov failure'); END;"
            )
        try:
            st_rb, _, _ = _raw_http(
                fx.base_url, fx.token, "POST", f"/api/v1/sessions/import-tsv?session_zid={z_fail_tx}", body=v4_bytes
            )
            assert st_rb >= 400
            ro_db = KardenwortDB(db_path=db.db_path, read_only=True)
            assert ro_db.get_session_bundle(z_fail_tx) is None
            with ro_db.get_connection(read_only=True) as ro_c:
                assert ro_c.execute(
                    "SELECT COUNT(*) FROM overview_selection_members WHERE session_zid = ?;", (z_fail_tx,)
                ).fetchone()[0] == 0
        finally:
            with db.get_connection() as conn:
                conn.execute("DROP TRIGGER IF EXISTS trg_abort_v4_ov;")

        # Corrupt v4 import rejected HTTP 400 INVALID_PAYLOAD before any DB effect
        bad_meta = copy.deepcopy(v4_meta_obj)
        bad_meta["overview_members"] = bad_meta["overview_members"][:1]
        lines_v4 = v4_text.splitlines()
        bad_v4_bytes = (
            f"{tc.DESK_TSV_META_PREFIX} {json.dumps(bad_meta, ensure_ascii=True, separators=(',', ':'))}\n"
            + "\n".join(lines_v4[1:]) + "\n"
        ).encode("utf-8")
        st_bad, _, body_bad = _raw_http(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv?session_zid=20261226062030", body=bad_v4_bytes
        )
        assert st_bad == 400 and json.loads(body_bad.decode("utf-8"))["error_code"] == "INVALID_PAYLOAD"
        assert db.get_session_bundle("20261226062030") is None

        # Historical v1 and v2 imports remain supported with explicit transfer_quality diagnostics
        map_path.write_text(
            "[fields]\nTokenOrder\nSentenceSourceIndex\nSentenceSource\nSentenceDestination\n"
            "Quotation\nWordSource\nWordDestination\nDeskSelected\n",
            encoding="utf-8",
        )
        st_w3, _, raw_w3 = _raw_http(fx.base_url, fx.token, "GET", f"/api/v1/sessions/{z_whole}/tsv")
        assert st_w3 == 200
        w3_lines = raw_w3.decode("utf-8").splitlines()
        w3_meta = json.loads(w3_lines[0][len(tc.DESK_TSV_META_PREFIX):].strip())
        v1_meta = {
            "version": 1,
            "headers_sha256": w3_meta["headers_sha256"],
            "row_count": w3_meta["row_count"],
            "session": w3_meta["session"],
            "sentences": w3_meta["sentences"],
            "rows": w3_meta["rows"],
        }
        v1_tsv = (
            f"{tc.DESK_TSV_META_PREFIX} {json.dumps(v1_meta, ensure_ascii=True, separators=(',', ':'))}\n"
            + "\n".join(w3_lines[1:]) + "\n"
        ).encode("utf-8")
        st_v1, _, b_v1 = _raw_http(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv?session_zid=20261226062031", body=v1_tsv
        )
        assert st_v1 == 200, (st_v1, b_v1)
        d_v1 = json.loads(b_v1.decode("utf-8"))["data"]
        assert d_v1["transport_version"] == 1 and d_v1["overview_selections_mode"] == "unavailable"
        assert d_v1["transfer_quality"] == tc.TRANSFER_QUALITY_HISTORICAL_V1

        v2_meta = dict(v1_meta, version=2, overview_selections=w3_meta["overview_selections"])
        v2_tsv = (
            f"{tc.DESK_TSV_META_PREFIX} {json.dumps(v2_meta, ensure_ascii=True, separators=(',', ':'))}\n"
            + "\n".join(w3_lines[1:]) + "\n"
        ).encode("utf-8")
        st_v2, _, b_v2 = _raw_http(
            fx.base_url, fx.token, "POST", "/api/v1/sessions/import-tsv?session_zid=20261226062032", body=v2_tsv
        )
        assert st_v2 == 200, (st_v2, b_v2)
        d_v2 = json.loads(b_v2.decode("utf-8"))["data"]
        assert d_v2["transport_version"] == 2 and d_v2["overview_selections_mode"] == "exact_metadata"
        assert d_v2["transfer_quality"] == tc.TRANSFER_QUALITY_HISTORICAL_V2
        assert adapter.get_overview_selection_coords("20261226062032") == {(1, 0)}


def test_step723_phase8a_sec3_to_sec8_publication_hardening_and_tsv_save_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 8A (SEC-3..8): Transfer-before-hardlink, fail-closed provenance, NUL, bounds & locks."""
    import os
    import kardenwort_export_publication as ep
    import kardenwort_tsv_contracts as tc

    root = tmp_path / "fav_root"
    root.mkdir()
    owner = tc.build_sqlite_session_export_owner(
        db_identity="db_sec", session_zid="20261226210201", namespace="favorites", lang="en", prefix=""
    )
    flat_rel = ("20261226210201-sec3.en.tsv",)
    owner_rel = ("_kardenwort_exports", "s", "a" * 16, "20261226210201-sec3.en.tsv")
    spec = {
        "role": "study_tsv",
        "owner": owner,
        "flat_rel_parts": flat_rel,
        "owner_rel_parts": owner_rel,
        "is_tsv": True,
    }

    # 1. SEC-3: Hardlinked protected transfer TSV with matching .kwpend MUST fail closed, NEVER recover/adopt
    dest = root / flat_rel[0]
    transfer_bytes = (
        "# kardenwort-desk-tsv-meta: {\"version\":3}\n"
        "TokenOrder\tSentenceSourceIndex\tWordSource\n0\t1\tProtected\n"
    ).encode("utf-8")
    staged_path, _ = ep.stage_bytes_exclusive_private(root, "sec3_stage", transfer_bytes, label="sec3 stage")
    os.link(staged_path, dest)
    assert os.lstat(dest).st_nlink == 2
    canon_dest = os.path.normcase(str(dest.resolve()))
    ep._write_private_json_atomic(
        root,
        "pending",
        ep._dest_token(canon_dest),
        {
            "schema_version": ep.PROOF_SCHEMA_VERSION,
            "owner": dict(owner),
            "canonical_dest": canon_dest,
            "operation_id": "op_sec3",
            "staged_path": str(staged_path),
            "expected_size": len(transfer_bytes),
            "expected_sha256": ep._sha256_bytes(transfer_bytes),
        },
        label="sec3 pending",
    )
    with pytest.raises(ep.ExportPublicationError) as sec3_exc:
        ep.preflight_publication_set(root, (spec,), label="sec3")
    assert sec3_exc.value.error_code == "INVALID_STATE"
    assert dest.read_bytes() == transfer_bytes
    assert staged_path.exists()
    os.unlink(staged_path)
    os.unlink(dest)

    # 2. SEC-4: _verify_our_published_provenance fails closed when published_st_dev or published_st_ino is None
    prov_file = root / "prov_target.tsv"
    prov_bytes = b"TokenOrder\tWordSource\n0\tCat\n"
    prov_file.write_bytes(prov_bytes)
    prov_st = os.lstat(prov_file)
    prov_sha = ep._sha256_bytes(prov_bytes)
    assert ep._verify_our_published_provenance(
        prov_file, {"published_st_dev": None, "published_st_ino": int(prov_st.st_ino), "intended_sha256": prov_sha}
    ) is False
    assert ep._verify_our_published_provenance(
        prov_file, {"published_st_dev": int(prov_st.st_dev), "published_st_ino": None, "intended_sha256": prov_sha}
    ) is False
    assert ep._verify_our_published_provenance(
        prov_file,
        {"published_st_dev": int(prov_st.st_dev), "published_st_ino": int(prov_st.st_ino), "intended_sha256": prov_sha},
    ) is True

    # 3. SEC-5: Embedded NUL bytes raise fail-closed ExportPublicationError / StructuredError (never ValueError)
    with pytest.raises(ep.ExportPublicationError) as nul_lstat:
        ep._lstat_or_missing(Path(str(root / "bad\x00name.tsv")), label="nul test")
    assert nul_lstat.value.error_code == "INVALID_STATE"
    assert ep._validate_pending_dict({
        "schema_version": ep.PROOF_SCHEMA_VERSION,
        "owner": dict(owner),
        "canonical_dest": canon_dest,
        "operation_id": "op_nul",
        "staged_path": str(root / "bad\x00.kwstage"),
        "expected_size": 10,
        "expected_sha256": "a" * 64,
    }) is None
    assert ep._validated_pending_staged_path(root, str(root / "bad\x00.kwstage")) is None
    assert ep._validated_backup_path(root, str(root / "bad\x00.kwbak")) is None
    with pytest.raises(StructuredError) as nul_src:
        desk._validate_existing_source_path(str(root / "bad\x00.tsv"), label="working TSV")
    assert nul_src.value.error_code == ErrorCode.INVALID_PAYLOAD

    # 4. SEC-6: ExportPublicationError messages omit raw OSError filesystem paths
    raw_err = OSError(f"[WinError 5] Access denied: '{root / '_kardenwort_exports' / '.m' / 'secret.kwmeta'}'")
    clean_rb_err = ep._build_clean_rollback_error(
        raw_err, "op_sec6", [{"role": "study_tsv", "label": "a.tsv", "state": "restored"}]
    )
    assert "_kardenwort_exports" not in clean_rb_err.message and str(root) not in clean_rb_err.message
    non_file_dir = root / "dir_as_file.tsv"
    non_file_dir.mkdir()
    with pytest.raises(ep.ExportPublicationError) as read_err:
        ep._read_existing_or_fail(non_file_dir, label="sec6 read")
    assert str(root) not in read_err.value.message

    # 5. SEC-7: > 1 MiB .kwmeta / .kwpend / .kwjournal rejected fail-closed; oversized flat file diverts cleanly
    oversize_meta = b"{" + (b" " * (ep.MAX_PRIVATE_META_BYTES + 64)) + b"}"
    big_dest = root / "20261226210202-big.en.tsv"
    big_canon = os.path.normcase(str(big_dest.resolve()))
    big_tok = ep._dest_token(big_canon)
    p_proof, _ = ep._private_meta_path(root, "proof", big_tok, label="big proof")
    p_proof.parent.mkdir(parents=True, exist_ok=True)
    p_proof.write_bytes(oversize_meta)
    assert ep.read_ownership_proof(root, big_canon)["status"] == "corrupt"
    p_pend, _ = ep._private_meta_path(root, "pending", big_tok, label="big pend")
    p_pend.write_bytes(oversize_meta)
    assert ep.read_pending_proof(root, big_canon)["status"] == "corrupt"
    p_journ, _ = ep._private_meta_path(root, "journal", "op_big_j", label="big journal")
    p_journ.parent.mkdir(parents=True, exist_ok=True)
    p_journ.write_bytes(oversize_meta)
    with pytest.raises(ep.ExportPublicationError) as j_big_exc:
        ep._check_unfinished_journals_for_dest(root, big_canon)
    assert j_big_exc.value.error_code == "INVALID_STATE"
    p_journ.unlink()
    p_proof.unlink()
    p_pend.unlink()

    # Oversized flat destination diverts cleanly without exceeding read cap
    monkeypatch.setattr(ep, "MAX_EXISTING_DEST_READ_BYTES", 2048)
    big_dest.write_bytes(b"TokenOrder\tWordSource\n" + (b"0\tWord\n" * 600))
    big_spec = {
        "role": "study_tsv",
        "owner": owner,
        "flat_rel_parts": (big_dest.name,),
        "owner_rel_parts": ("_kardenwort_exports", "s", "b" * 16, big_dest.name),
        "is_tsv": True,
    }
    big_adm = ep.preflight_publication_set(root, (big_spec,), label="big flat")
    assert big_adm["mode"] == tc.EXPORT_DEST_MODE_OWNER_CONTAINED and big_adm["relocated"] is True
    # Oversized flat file with transfer marker still classifies as protected_transfer_at_flat_destination
    big_dest.write_bytes(b"# kardenwort-desk-tsv-meta: {\"version\":3}\n" + (b"0\tWord\n" * 600))
    big_adm2 = ep.preflight_publication_set(root, (big_spec,), label="big transfer")
    assert big_adm2["reason"] == "protected_transfer_at_flat_destination"

    # 6. SEC-8: Repeat identity checks (st_size, st_mtime_ns) + parent ancestry + expected_id + lock symlink + TSV save
    rep_file = root / "repeat_check.tsv"
    rep_file.write_bytes(b"abc")
    prior_st = os.lstat(rep_file)
    # Modify size in-place (same inode on Windows/POSIX!)
    with open(rep_file, "wb") as fh:
        fh.write(b"abcdef")
    with pytest.raises(ep.ExportPublicationError) as rep_sz_exc:
        ep._assert_repeat_identity_unchanged(
            rep_file, prior_st, label="rep size", root_dir=root, rel_parts=(rep_file.name,)
        )
    assert rep_sz_exc.value.error_code == "INVALID_STATE"

    # Same size, mutated mtime_ns -> rejected
    rep_file.write_bytes(b"abc")
    prior_st2 = os.lstat(rep_file)
    os.utime(rep_file, ns=(prior_st2.st_atime_ns, prior_st2.st_mtime_ns + 5_000_000_000))
    with pytest.raises(ep.ExportPublicationError) as rep_mt_exc:
        ep._assert_repeat_identity_unchanged(
            rep_file, prior_st2, label="rep mtime", root_dir=root, rel_parts=(rep_file.name,)
        )
    assert rep_mt_exc.value.error_code == "INVALID_STATE"

    # _finalize_pending_recovery passes expected_id to _cleanup_owned_path
    seen_cleanup_ids: list[Any] = []
    real_cleanup = ep._cleanup_owned_path

    def _spy_cleanup(path: Any, expected_id: Any = None) -> None:
        if path is not None and str(path).endswith(".kwstage"):
            seen_cleanup_ids.append(expected_id)
        real_cleanup(path, expected_id)

    monkeypatch.setattr(ep, "_cleanup_owned_path", _spy_cleanup)
    rec_dest = root / "20261226210203-rec.en.tsv"
    rec_bytes = b"TokenOrder\tWordSource\n0\tCat\n"
    rec_staged, rec_staged_id = ep.stage_bytes_exclusive_private(root, "rec_stage", rec_bytes, label="rec")
    os.link(rec_staged, rec_dest)
    rec_canon = os.path.normcase(str(rec_dest.resolve()))
    ep._finalize_pending_recovery(
        root_dir=root,
        dest_real=rec_dest,
        canonical_dest=rec_canon,
        pending={
            "owner": dict(owner),
            "operation_id": "op_rec8",
            "expected_sha256": ep._sha256_bytes(rec_bytes),
        },
        staged_to_unlink=rec_staged,
        staged_expected_id=rec_staged_id,
        expected_bytes=rec_bytes,
        label="rec8",
    )
    assert seen_cleanup_ids == [rec_staged_id]

    # canonical_file_lock rejects non-directory/symlink lock dir or non-regular lock file
    bad_lock_root = tmp_path / "bad_lock_env"
    bad_lock_root.mkdir()
    (bad_lock_root / "kardenwort_desk_locks").write_text("not a dir", encoding="utf-8")
    monkeypatch.setenv("KARDENWORT_LOCK_DIR", str(bad_lock_root))
    with pytest.raises(ep.ExportPublicationError) as lock_exc:
        with ep.canonical_file_lock(root / "any.tsv"):
            pass
    assert lock_exc.value.error_code == "INVALID_STATE"
    monkeypatch.delenv("KARDENWORT_LOCK_DIR", raising=False)

    # TSV core_edit_save applies validate_source_file_boundary (rejects non-regular dir & NUL path)
    cfg = configparser.ConfigParser()
    cfg.read_dict({"storage": {"backend": "tsv"}, "settings": {"default_language": "en"}})
    map_p = tmp_path / "m.ini"
    map_p.write_text(
        "[fields]\nTokenOrder\nWordSource\nDeskSelected\n[desk_editable]\neditable_columns=WordSource\n",
        encoding="utf-8",
    )
    tsv_paths = {
        "results_dir": tmp_path,
        "generated_results_dir": tmp_path,
        "kardenwort_workspace": tmp_path,
        "anki_mapping_file": map_p,
        "storage_backend": "tsv",
    }
    with pytest.raises(StructuredError) as dir_save_exc:
        desk.core_edit_save(non_file_dir, [], cfg, tsv_paths, language="en")
    assert dir_save_exc.value.error_code == ErrorCode.INVALID_STATE
    with pytest.raises(StructuredError) as nul_save_exc:
        desk.core_edit_save(str(root / "bad\x00.tsv"), [], cfg, tsv_paths, language="en")
    assert nul_save_exc.value.error_code == ErrorCode.INVALID_PAYLOAD


def test_step723_phase8a_code1_spec_w2_proof_failure_and_custom_tsv_lemma_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 8A (CODE-1, SPEC-W2): Proof-failure effects/rollback & [fields_mapping.word] TSV lemma."""
    import kardenwort_export_publication as ep

    with _AdminControllerFixture(tmp_path / "p8a_c1w2", token="p8a-c1w2-tok") as fx:
        db: KardenwortDB = fx.env["db"]
        adapter: SqliteStorageAdapter = fx.env["adapter"]
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]
        fav_dir = desk.resolve_favorites_output_dir(paths, cfg)
        fav_dir.mkdir(parents=True, exist_ok=True)
        cfg.set("settings", "send_to_anki_after_export", "false")
        cfg.set("settings", "save_to_favorites_on_export", "true")
        cfg.set("settings", "favorites_prefix", "")

        # 1. CODE-1: Single-file proof failure on SQLite (rolled-back selection) AND working TSV
        sq_zid = "20261226210301"
        _step722_p4_seed_session(db, sq_zid, "proof-sq", "Cat", "kot", lang="en", selected=0)
        real_write_priv = ep._write_private_json_atomic
        fail_proof_flag = {"active": True}

        def _fail_final_proof(root_dir, kind, token, payload, *, label):
            if fail_proof_flag["active"] and kind == "proof":
                raise OSError(f"simulated proof failure at {root_dir / '_kardenwort_exports' / '.m' / 'p'}")
            return real_write_priv(root_dir, kind, token, payload, label=label)

        monkeypatch.setattr(ep, "_write_private_json_atomic", _fail_final_proof)
        with pytest.raises(StructuredError) as sq_pf_exc:
            adapter.export_favorites(
                sq_zid, target_coordinates=[{"sentence_idx": 1, "token_order": 0}], language="en"
            )
        sq_fx = sq_pf_exc.value.details["export_effects"]
        assert sq_fx["proof_failed"] is True
        assert sq_fx["import_state"] == "not_requested"
        assert sq_fx["source_selection_state"] == "failed", sq_fx
        assert sq_fx.get("reconciliation") and "_kardenwort_exports" not in sq_pf_exc.value.message
        assert db.get_words_by_session(sq_zid)[0]["selected"] == 0  # SQLite TX rolled back!

        # Working TSV proof failure -> source_selection_state == "skipped", import_state == "not_requested"
        tsv_dir = tmp_path / "tsv_pf"
        tsv_dir.mkdir()
        tsv_pf = tsv_dir / "20261226210302-pf.en.tsv"
        tsv_pf.write_text(
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\tDeskSelected\n"
            "0\t1\tDog.\tDog\tDog\tsobaka\t0\n",
            encoding="utf-8",
        )
        with pytest.raises(StructuredError) as tsv_pf_exc:
            desk.execute_export(
                tsv_pf, [0], cfg, paths, tsv_dir, "20261226210302", "en", False, None, None, None,
                save_to_favorites_override=True, send_to_anki_override=False,
            )
        tsv_fx = tsv_pf_exc.value.details["export_effects"]
        assert tsv_fx["proof_failed"] is True
        assert tsv_fx["import_state"] == "not_requested"
        assert tsv_fx["source_selection_state"] == "skipped"
        assert tsv_fx.get("reconciliation")
        fail_proof_flag["active"] = False

        # 2. SPEC-W2: Custom lemma column mapped ONLY in [fields_mapping.word] works for TSV edit/delete/Undo
        w2_map = tmp_path / "w2_mapping.ini"
        w2_map.write_text(
            "[fields]\nTokenOrder\nSentenceSourceIndex\nCustomHeadword\nWordDestination\nDeskSelected\n"
            "[fields_mapping.word]\nCustomHeadword = lemma\n"
            "[desk_editable]\neditable_columns = WordDestination, CustomHeadword\n",
            encoding="utf-8",
        )
        w2_cfg = configparser.ConfigParser()
        w2_cfg.read_dict({sec: dict(cfg.items(sec)) for sec in cfg.sections()})
        w2_cfg.set("storage", "backend", "tsv")
        w2_paths = dict(paths, anki_mapping_file=w2_map, storage_backend="tsv")
        w2_tsv = tmp_path / "20261226210303-w2.en.tsv"
        w2_tsv.write_text(
            "TokenOrder\tSentenceSourceIndex\tCustomHeadword\tWordDestination\tDeskSelected\n"
            "0\t1\tAlpha\told_a\t0\n"
            "0\t1\tBeta\told_b\t0\n",
            encoding="utf-8",
        )
        w2_orig = w2_tsv.read_bytes()
        with pytest.raises(StructuredError) as w2_miss:
            desk.core_edit_save(
                w2_tsv,
                [{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Gamma",
                  "column": "WordDestination", "value": "bad"}],
                w2_cfg, w2_paths, language="en",
            )
        assert w2_miss.value.error_code == ErrorCode.NOT_FOUND
        assert w2_tsv.read_bytes() == w2_orig
        w2_ed = desk.core_edit_save(
            w2_tsv,
            [{"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "Beta",
              "column": "WordDestination", "value": "new_b"}],
            w2_cfg, w2_paths, language="en",
        )
        assert w2_ed["status"] == "success"
        assert "Beta\tnew_b" in w2_tsv.read_text(encoding="utf-8")
        w2_del = desk.core_edit_save(
            w2_tsv,
            [{"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "Beta",
              "column": "_delete", "value": True}],
            w2_cfg, w2_paths, language="en",
        )
        assert len(w2_del["deleted_rows"]) == 1
        w2_undo = desk.core_edit_save(
            w2_tsv,
            [{"row_id": 1, "sentence_idx": 1, "token_order": 0, "target_lemma": "Beta",
              "column": "_delete", "value": False, "restore": w2_del["deleted_rows"][0]["restore"]}],
            w2_cfg, w2_paths, language="en",
        )
        assert w2_undo["status"] == "success"
        assert "Beta\tnew_b" in w2_tsv.read_text(encoding="utf-8")


def test_step723_phase8a_spec_w3_w4d_companion_components_and_cli_edit_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 7.23 Phase 8A (SPEC-W3, SPEC-W4d): Companion post-publish components, edge refusals & cmd_edit_save CLI."""
    import os
    from types import SimpleNamespace

    with _AdminControllerFixture(tmp_path / "p8a_w3w4d", token="p8a-w3w4d-tok") as fx:
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]
        fav_dir = desk.resolve_favorites_output_dir(paths, cfg)
        fav_dir.mkdir(parents=True, exist_ok=True)
        cfg.set("settings", "send_to_anki_after_export", "false")
        cfg.set("settings", "save_to_favorites_on_export", "true")
        cfg.set("settings", "favorites_prefix", "")
        cfg.set("settings", "copy_source_txt_to_favorites_on_export", "true")

        comp_dir = tmp_path / "comp_w3"
        comp_dir.mkdir()
        comp_tsv = comp_dir / "20261226210304-story.en.tsv"
        comp_txt = comp_dir / "20261226210304-story.en.txt"
        comp_tsv.write_text(
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\tDeskSelected\n"
            "0\t1\tBird.\tBird\tBird\tptitsa\t0\n",
            encoding="utf-8",
        )
        comp_txt.write_text("Bird.\n", encoding="utf-8")

        # 1. SPEC-W3: Post-publish working-TSV source-commit failure includes study_tsv + companion_txt components
        real_save_tsv = desk.save_tsv_rows_safely
        fail_working = {"active": True}

        def _fail_working_commit(*args, **kwargs):
            if fail_working["active"] and kwargs.get("purpose") == "working":
                raise OSError("simulated working TSV write lock")
            return real_save_tsv(*args, **kwargs)

        monkeypatch.setattr(desk, "save_tsv_rows_safely", _fail_working_commit)
        with pytest.raises(StructuredError) as src_fail_exc:
            desk.execute_export(
                comp_tsv, [0], cfg, paths, comp_dir, "20261226210304", "en", False, None, None, None,
                save_to_favorites_override=True, send_to_anki_override=False,
            )
        sf_fx = src_fail_exc.value.details["export_effects"]
        assert sf_fx["source_selection_state"] == "failed" and sf_fx["import_state"] == "not_requested"
        sf_roles = {c["role"]: c for c in sf_fx.get("components", [])}
        assert set(sf_roles.keys()) == {"study_tsv", "companion_txt"}, sf_fx
        assert sf_roles["study_tsv"]["state"] == "published" and sf_roles["companion_txt"]["state"] == "published"
        assert all("\\" not in c["label"] and "/" not in c["label"] for c in sf_fx["components"])
        fail_working["active"] = False

        # 2. SPEC-W3: Post-publish sync importer failure & detached uncertainty include study_tsv + companion_txt
        monkeypatch.setattr(desk, "run_synchronous_import", lambda *a, **kw: (False, "simulated sync fail"))
        monkeypatch.setattr(
            desk, "run_detached_import", lambda *a, **kw: (_ for _ in ()).throw(OSError("detached launch lost"))
        )
        cfg.set("settings", "detach_import_on_send", "false")
        try:
            with pytest.raises(StructuredError) as sync_f_exc:
                desk.execute_export(
                    comp_tsv, [0], cfg, paths, comp_dir, "20261226210305", "en", False, None, None, None,
                    save_to_favorites_override=True, send_to_anki_override=True,
                )
            sy_fx = sync_f_exc.value.details["export_effects"]
            assert sy_fx["import_state"] == "failed"
            assert {c["role"] for c in sy_fx.get("components", [])} == {"study_tsv", "companion_txt"}, sy_fx

            cfg.set("settings", "detach_import_on_send", "true")
            with pytest.raises(StructuredError) as det_u_exc:
                desk.execute_export(
                    comp_tsv, [0], cfg, paths, comp_dir, "20261226210306", "en", False, None, None, None,
                    save_to_favorites_override=True, send_to_anki_override=True,
                )
            du_fx = det_u_exc.value.details["export_effects"]
            assert du_fx["import_state"] == "unknown"
            assert {c["role"] for c in du_fx.get("components", [])} == {"study_tsv", "companion_txt"}, du_fx
        finally:
            cfg.set("settings", "detach_import_on_send", "true")

        # 3. SPEC-W4d: Same-ZID non-matching TXTs never glob-copied, ambiguous companion refused, aliasing & uncertain
        import kardenwort_tsv_contracts as tc

        amb_dir = tmp_path / "amb_comp"
        amb_dir.mkdir()
        amb_tsv = amb_dir / "20261226210307-amb.en.tsv"
        amb_tsv.write_text(comp_tsv.read_text(encoding="utf-8"), encoding="utf-8")
        (amb_dir / "20261226210307-amb-a.en.txt").write_text("A\n", encoding="utf-8")
        (amb_dir / "20261226210307-amb-b.en.txt").write_text("B\n", encoding="utf-8")
        non_glob_res = desk.execute_export(
            amb_tsv, [0], cfg, paths, amb_dir, "20261226210307", "en", False, None, None, None,
            save_to_favorites_override=True, send_to_anki_override=False,
        )
        assert "companion_txt" not in non_glob_res
        assert not (fav_dir / "20261226210307-amb-a.en.txt").exists()
        assert not (fav_dir / "20261226210307-amb-b.en.txt").exists()
        with pytest.raises(tc.TsvContractError) as amb_c_exc:
            tc.select_companion_source_txt(
                amb_tsv.name,
                zid="20261226210307",
                slug="amb",
                source_lang="en",
                target_lang="ru",
                dir_txt_names=["20261226210307-amb.en.txt", "20261226210307-AMB.en.txt"],
            )
        assert amb_c_exc.value.error_code == "INVALID_STATE"

        alias_tsv = fav_dir / "20261226210308-alias.en.tsv"
        alias_txt = fav_dir / "20261226210308-alias.en.txt"
        alias_tsv.write_text(comp_tsv.read_text(encoding="utf-8"), encoding="utf-8")
        alias_txt.write_text("Original companion.\n", encoding="utf-8")
        alias_res = desk.execute_export(
            alias_tsv, [0], cfg, paths, fav_dir, "20261226210308", "en", False, None, None, None,
            save_to_favorites_override=True, send_to_anki_override=False,
        )
        assert alias_res["destination_mode"] == "owner_contained" and alias_res["destination_relocated"] is True
        assert alias_txt.read_text(encoding="utf-8") == "Original companion.\n"

        # Uncertain companion journal blocks subsequent execute_export reuse
        unc_dir = tmp_path / "unc_comp"
        unc_dir.mkdir()
        unc_tsv = unc_dir / "20261226210309-unc.en.tsv"
        unc_txt = unc_dir / "20261226210309-unc.en.txt"
        unc_tsv.write_text(comp_tsv.read_text(encoding="utf-8"), encoding="utf-8")
        unc_txt.write_text("Uncertain companion.\n", encoding="utf-8")
        j_dir = fav_dir / "_kardenwort_exports" / ".m" / "j"
        j_dir.mkdir(parents=True, exist_ok=True)
        unc_dest_canon = os.path.normcase(str((fav_dir / unc_txt.name).resolve()))
        (j_dir / "op_unc_comp.kwjournal").write_text(
            json.dumps({
                "schema_version": 1,
                "operation_id": "op_unc_comp",
                "state": "uncertain",
                "destinations": [unc_dest_canon],
                "owners": [],
                "components": [{"role": "companion_txt", "label": unc_txt.name}],
            }),
            encoding="utf-8",
        )
        with pytest.raises(StructuredError) as unc_blk_exc:
            desk.execute_export(
                unc_tsv, [0], cfg, paths, unc_dir, "20261226210309", "en", False, None, None, None,
                save_to_favorites_override=True, send_to_anki_override=False,
            )
        assert unc_blk_exc.value.error_code == ErrorCode.INVALID_STATE
        assert "op_unc_comp" in unc_blk_exc.value.message

        # 4. SPEC-W4d: cmd_edit_save CLI works on valid deltas and exits non-zero on contradictory batch (0 mocks!)
        cli_cfg = configparser.ConfigParser()
        cli_cfg.read_dict({sec: dict(cfg.items(sec)) for sec in cfg.sections()})
        cli_cfg.set("storage", "backend", "tsv")
        if not cli_cfg.has_section("environment"):
            cli_cfg.add_section("environment")
        cli_cfg.set("environment", "kardenwort_workspace", str(tmp_path))
        if not cli_cfg.has_section("project_structure"):
            cli_cfg.add_section("project_structure")
        cli_cfg.set("project_structure", "anki_mapping_file", str(paths["anki_mapping_file"]))
        cli_cfg.set("project_structure", "generated_results_dir", str(tmp_path / "cli_results"))
        cli_tsv = tmp_path / "20261226210310-cli.en.tsv"
        cli_tsv.write_text(
            "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\tDeskSelected\n"
            "0\t1\tFox.\tFox\tFox\told_fox\t0\n",
            encoding="utf-8",
        )
        cli_cfg_path = tmp_path / "cli_edit_save.ini"
        with open(cli_cfg_path, "w", encoding="utf-8") as fh:
            cli_cfg.write(fh)
        deltas_ok = tmp_path / "deltas_ok.json"
        deltas_ok.write_text(
            json.dumps([{"row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Fox",
                         "column": "WordDestination", "value": "cli_fox"}]),
            encoding="utf-8",
        )
        deltas_bad = tmp_path / "deltas_bad.json"
        deltas_bad.write_text(
            json.dumps([{"row_id": 0, "sentence_idx": 1, "target_sentence_idx": 2, "token_order": 0,
                         "column": "WordDestination", "value": "bad_cli"}]),
            encoding="utf-8",
        )
        desk.cmd_edit_save(
            SimpleNamespace(config=str(cli_cfg_path), deltas=str(deltas_ok), zid=None, tsv=str(cli_tsv),
                            language="en", trace_id=None)
        )
        assert "Fox\tcli_fox" in cli_tsv.read_text(encoding="utf-8")
        before_bad_cli = cli_tsv.read_bytes()
        with pytest.raises(SystemExit) as bad_cli_exit:
            desk.cmd_edit_save(
                SimpleNamespace(config=str(cli_cfg_path), deltas=str(deltas_bad), zid=None, tsv=str(cli_tsv),
                                language="en", trace_id=None)
            )
        assert bad_cli_exit.value.code == 1
        assert cli_tsv.read_bytes() == before_bad_cli


def test_step723_phase8c_sec8b4_sec8b6_zero_inode_bounded_reads_and_lock_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.23 Phase 8C (SEC-8B-3/4/6, SEC-8B-I1..I3, CODE-8B-2/3): Positive inode, bounded reads, & lock id."""
    import json
    import os
    import stat
    import subprocess
    from types import SimpleNamespace
    import kardenwort_export_publication as ep

    sample = tmp_path / "sample.tsv"
    sample.write_bytes(b"TokenOrder\tWordSource\n0\tCat\n")
    real_st = os.lstat(sample)
    zero_st = SimpleNamespace(st_dev=0, st_ino=0, st_mode=real_st.st_mode, st_size=real_st.st_size)

    # 1. SEC-8B-3: Bounded-read helpers reject NUL paths fail-closed (never uncaught ValueError)
    nul_path = Path(str(sample) + "\x00bad")
    for call in (
        lambda: ep._read_bounded_bytes(nul_path, max_bytes=128, label="test"),
        lambda: ep._read_existing_head_or_fail(nul_path, label="test"),
        lambda: ep._stream_file_sha256_and_size(nul_path, label="test"),
    ):
        with pytest.raises(ep.ExportPublicationError) as nul_exc:
            call()
        assert nul_exc.value.error_code == "INVALID_STATE"

    # 2. SEC-8B-4: Strictly positive non-bool ints required across all identity matchers
    bad_pairs = ((0, 0), (42, 0), (0, 99), (-1, 10), (True, 1), (1, False), (None, 1), (1, None))
    for st_obj in (real_st, zero_st):
        for dev, ino in bad_pairs:
            assert ep._published_identity_matches(st_obj, {"published_st_dev": dev, "published_st_ino": ino}) is False
            assert ep._prior_identity_matches(st_obj, {"prior_st_dev": dev, "prior_st_ino": ino}) is False
            assert (
                ep._repeat_identity_and_proof_match(
                    {"st": st_obj, "sha256": "a", "operation_id": "op1"},
                    {"st_dev": dev, "st_ino": ino, "sha256": "a", "operation_id": "op1"},
                )
                is False
            )
            assert ep._identity_matches(st_obj, (dev, ino)) is False
            assert ep._file_identity_matches_proof({"st_dev": dev, "st_ino": ino}, st_obj) is False

    # Valid positive non-bool pair matches cleanly
    pos_dev, pos_ino = int(real_st.st_dev), int(real_st.st_ino)
    assert pos_dev > 0 and pos_ino > 0
    assert ep._published_identity_matches(real_st, {"published_st_dev": pos_dev, "published_st_ino": pos_ino}) is True
    assert ep._prior_identity_matches(real_st, {"prior_st_dev": pos_dev, "prior_st_ino": pos_ino}) is True
    assert (
        ep._repeat_identity_and_proof_match(
            {"st": real_st, "sha256": "a", "operation_id": "op1"},
            {"st_dev": pos_dev, "st_ino": pos_ino, "sha256": "a", "operation_id": "op1"},
        )
        is True
    )
    assert ep._identity_matches(real_st, (pos_dev, pos_ino)) is True
    assert ep._file_identity_matches_proof({"st_dev": pos_dev, "st_ino": pos_ino}, real_st) is True
    assert ep._identity_matches(real_st, None) is True

    # 3. SEC-8B-6: Zero remaining raw .read_bytes() calls in kardenwort_export_publication.py
    ep_src = (ROOT_DIR / "kardenwort_export_publication.py").read_text(encoding="utf-8")
    assert ".read_bytes(" not in ep_src

    # 4. SEC-8B-I1..I3: _read_existing_or_fail uses _is_valid_real_reg & _open_non_symlink_lock_file checks post-open id
    reparse_st = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o644,
        st_size=10,
        st_file_attributes=ep._REPARSE_ATTR,
        st_reparse_tag=0,
        st_dev=pos_dev,
        st_ino=pos_ino,
    )
    lock_file = tmp_path / "post_open.kwlock"
    orig_lstat = ep._lstat_or_missing
    calls = {"n": 0}

    def _lstat_swap(path: Path, *, label: str):
        if path == sample:
            return reparse_st
        if path == lock_file:
            calls["n"] += 1
            if calls["n"] >= 2:
                return SimpleNamespace(
                    st_mode=stat.S_IFREG | 0o600,
                    st_size=0,
                    st_file_attributes=0,
                    st_reparse_tag=0,
                    st_dev=pos_dev,
                    st_ino=pos_ino + 999999,
                )
        return orig_lstat(path, label=label)

    monkeypatch.setattr(ep, "_lstat_or_missing", _lstat_swap)
    with pytest.raises(ep.ExportPublicationError) as reg_exc:
        ep._read_existing_or_fail(sample, label="reparse test")
    assert reg_exc.value.error_code == "INVALID_STATE"

    with pytest.raises(ep.ExportPublicationError) as lock_exc:
        ep._open_non_symlink_lock_file(lock_file)
    assert lock_exc.value.error_code == "INVALID_STATE"
    monkeypatch.undo()

    # Normal lock open passes post-open identity check cleanly
    fh = ep._open_non_symlink_lock_file(tmp_path / "good.kwlock")
    fh.close()

    # 5. CODE-8B-2 & CODE-8B-3: export_import_failure components & decomposed export.js/article.js behavioral parity
    err = desk.export_import_failure(
        True,
        "failed",
        published_artifact=str(sample),
        components=[{"role": "study_tsv", "label": str(sample), "state": "published"}],
    )
    assert err.details["components"] == [{"role": "study_tsv", "label": "sample.tsv", "state": "published"}]
    assert "Anki import failed" in err.details["reconciliation"]

    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const expCtx = { window: {} };
vm.runInNewContext(fs.readFileSync('web/js/features/export.js', 'utf8'), expCtx);
const cProof = expCtx.window.ExportOperation.classify({
  ok: false,
  data: { status: 'error', details: { export_effects: {
    prepared: true, favorites_saved: true, import_state: 'not_requested',
    proof_failed: true, source_selection_state: 'failed', published_artifact: 'C:\\x\\a.tsv',
    reconciliation: 'Check file.'
  }}}
}, { session: 's1' });
const cNotReq = expCtx.window.ExportOperation.classify({
  ok: false,
  data: { status: 'error', details: { export_effects: {
    prepared: true, favorites_saved: false, import_state: 'not_requested',
    published_artifact: 'C:\\x\\b.tsv'
  }}}
}, { session: 's1' });

const artSrc = fs.readFileSync('web/dict/article.js', 'utf8');
const artCtx = {
  window: { KardenwortSelectionMembership: {} },
  document: { querySelectorAll: () => [], addEventListener: () => {} },
  console,
  setTimeout,
  clearTimeout,
};
vm.runInNewContext(
  artSrc.replace(/\}\)\(\);\s*$/, 'window.__artTest = { formatArticleExportEffects }; })();'),
  artCtx
);
const f = artCtx.window.__artTest.formatArticleExportEffects;
const aProof = f({ details: { export_effects: {
  prepared: true, proof_failed: true, source_selection_state: 'failed',
  import_state: 'not_requested', published_artifact: 'C:\\x\\a.tsv', reconciliation: 'Check file.'
}}}, {});
const aComp = f({ details: { export_effects: {
  prepared: true, operation_id: 'op1',
  components: [{ role: 'study_tsv', label: 'C:\\x\\a.tsv', state: 'published' }],
  reconciliation: 'Fix pair.'
}}}, {});
const aNotReq = f({ details: { export_effects: {
  prepared: true, import_state: 'not_requested', published_artifact: 'C:\\x\\b.tsv'
}}}, {});
process.stdout.write(JSON.stringify({ cProof, cNotReq, aProof, aComp, aNotReq }));
"""
    node_res = json.loads(
        subprocess.run(["node", "-e", node_script], cwd=ROOT_DIR, check=True, capture_output=True, text=True).stdout
    )
    assert node_res["cProof"]["phase"] == "partial" and "ownership proof failed" in node_res["cProof"]["message"]
    assert "Anki import outcome unknown" not in node_res["cProof"]["message"]
    assert node_res["cNotReq"]["phase"] == "partial" and "Anki import was not started" in node_res["cNotReq"]["message"]
    assert "ownership proof failed" in node_res["aProof"] and "rolled back" in node_res["aProof"]
    assert "Export incomplete [op1] (a.tsv: published). Fix pair." == node_res["aComp"]
    assert "Anki import was not started" in node_res["aNotReq"]


def test_step723_phase8e_sec8d5_zero_inode_and_regular_file_repeat_and_pending_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.23 Phase 8E (SEC-8D-5): Zero-inode & non-regular refusal in repeat, pending, and proof checks."""
    import hashlib
    import os
    import stat
    from types import SimpleNamespace
    import kardenwort_export_publication as ep

    root_dir = tmp_path / "fav_8e"
    root_dir.mkdir()
    sample = root_dir / "20261227000010-sample.en.tsv"
    payload = b"TokenOrder\tWordSource\n0\tCat\n"
    sample.write_bytes(payload)
    real_st = os.lstat(sample)
    pos_dev, pos_ino = int(real_st.st_dev), int(real_st.st_ino)
    assert pos_dev > 0 and pos_ino > 0

    # 1. _validate_proof_dict rejects zero/negative/bool st_dev or st_ino while allowing valid size=0
    base_proof = {
        "schema_version": ep.PROOF_SCHEMA_VERSION,
        "owner": {"kind": "session"},
        "canonical_dest": str(sample),
        "operation_id": "op_8e",
        "st_dev": pos_dev,
        "st_ino": pos_ino,
        "size": 0,
        "mtime_ns": int(real_st.st_mtime_ns),
        "sha256": hashlib.sha256(b"").hexdigest(),
    }
    assert ep._validate_proof_dict(base_proof) is not None
    for bad_dev, bad_ino in ((0, 0), (pos_dev, 0), (0, pos_ino), (-1, pos_ino), (True, pos_ino), (pos_dev, False)):
        bad_doc = dict(base_proof, st_dev=bad_dev, st_ino=bad_ino)
        assert ep._validate_proof_dict(bad_doc) is None, (bad_dev, bad_ino)

    # 2. _assert_repeat_identity_unchanged requires regular unshared file, positive matching (dev,ino), & size/mtime
    ep._assert_repeat_identity_unchanged(sample, real_st, label="valid repeat")
    zero_st = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o644, st_nlink=1, st_dev=0, st_ino=0,
        st_size=len(payload), st_mtime_ns=real_st.st_mtime_ns,
    )
    dir_st = SimpleNamespace(
        st_mode=stat.S_IFDIR | 0o755, st_nlink=1, st_dev=pos_dev, st_ino=pos_ino,
        st_size=len(payload), st_mtime_ns=real_st.st_mtime_ns,
    )
    nlink2_st = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o644, st_nlink=2, st_dev=pos_dev, st_ino=pos_ino,
        st_size=len(payload), st_mtime_ns=real_st.st_mtime_ns,
    )
    changed_mtime_st = SimpleNamespace(
        st_mode=stat.S_IFREG | 0o644, st_nlink=1, st_dev=pos_dev, st_ino=pos_ino,
        st_size=len(payload), st_mtime_ns=real_st.st_mtime_ns + 1,
    )
    for cur_st, prior_st in (
        (zero_st, zero_st),
        (dir_st, real_st),
        (nlink2_st, real_st),
        (changed_mtime_st, real_st),
    ):
        monkeypatch.setattr(ep, "_lstat_or_missing", lambda _p, *, label, _s=cur_st: _s)
        with pytest.raises(ep.ExportPublicationError) as rep_exc:
            ep._assert_repeat_identity_unchanged(sample, prior_st, label="repeat check")
        assert rep_exc.value.error_code == "INVALID_STATE"
    monkeypatch.undo()

    # 3. _try_recover_pending_for_owner & _finalize_pending_recovery refuse non-positive (st_dev, st_ino)
    canonical_dest = os.path.normcase(str(sample))
    owner = {"kind": "session", "session_zid": "20261227000010"}
    pend_doc = {
        "schema_version": ep.PROOF_SCHEMA_VERSION,
        "owner": owner,
        "canonical_dest": canonical_dest,
        "operation_id": "op_pend_8e",
        "staged_path": "",
        "expected_size": len(payload),
        "expected_sha256": hashlib.sha256(payload).hexdigest(),
    }
    ep._write_private_json_atomic(root_dir, "pending", ep._dest_token(canonical_dest), pend_doc, label="pending")
    assert (
        ep._try_recover_pending_for_owner(
            root_dir=root_dir,
            dest_real=sample,
            target_st=zero_st,
            owner=owner,
            canonical_dest=canonical_dest,
            mutate=False,
            label="pending zero",
            existing_bytes=payload,
        )
        is None
    )

    orig_lstat = ep._lstat_or_missing
    monkeypatch.setattr(
        ep,
        "_lstat_or_missing",
        lambda p, *, label: zero_st if p == sample else orig_lstat(p, label=label),
    )
    with pytest.raises(ep.ExportPublicationError) as fin_exc:
        ep._finalize_pending_recovery(
            root_dir=root_dir,
            dest_real=sample,
            canonical_dest=canonical_dest,
            pending=pend_doc,
            staged_to_unlink=None,
            expected_bytes=payload,
            label="finalize zero",
        )
    assert fin_exc.value.error_code == "INVALID_STATE"


def test_step723_phase8g_sec8f3_paired_zero_inode_non_regular_and_hardlink_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.23 Phase 8G (SEC-8F-3/CODE-8E-3): Paired proof, replace, and rollback enforce positive unshared reg."""
    import hashlib
    import os
    import stat
    from types import SimpleNamespace
    import kardenwort_export_publication as ep

    root_dir = tmp_path / "fav_8g"
    root_dir.mkdir()
    dest = root_dir / "20261227000020-pair.en.tsv"
    payload = b"TokenOrder\tWordSource\n0\tCat\n"
    dest.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    real_st = os.lstat(dest)
    pos_dev, pos_ino = int(real_st.st_dev), int(real_st.st_ino)
    assert pos_dev > 0 and pos_ino > 0

    bad_stats = (
        ("zero_inode", SimpleNamespace(
            st_mode=stat.S_IFREG | 0o644, st_nlink=1, st_dev=0, st_ino=0,
            st_size=len(payload), st_mtime_ns=real_st.st_mtime_ns,
        )),
        ("dir_mode", SimpleNamespace(
            st_mode=stat.S_IFDIR | 0o755, st_nlink=1, st_dev=pos_dev, st_ino=pos_ino,
            st_size=len(payload), st_mtime_ns=real_st.st_mtime_ns,
        )),
        ("symlink_mode", SimpleNamespace(
            st_mode=stat.S_IFLNK | 0o777, st_nlink=1, st_dev=pos_dev, st_ino=pos_ino,
            st_size=len(payload), st_mtime_ns=real_st.st_mtime_ns,
        )),
        ("hardlink_nlink2", SimpleNamespace(
            st_mode=stat.S_IFREG | 0o644, st_nlink=2, st_dev=pos_dev, st_ino=pos_ino,
            st_size=len(payload), st_mtime_ns=real_st.st_mtime_ns,
        )),
    )

    state: dict[str, Any] = {"target": None, "override": None}
    orig_lstat = ep._lstat_or_missing

    def _patched_lstat(path_arg: Path, *, label: str):
        if state["target"] is not None and path_arg == state["target"]:
            return state["override"]
        return orig_lstat(path_arg, label=label)

    monkeypatch.setattr(ep, "_lstat_or_missing", _patched_lstat)

    canonical_dest = os.path.normcase(str(dest))
    item_proof = {
        "dest": dest,
        "canonical_dest": canonical_dest,
        "rechecked": {"spec": {"owner": {"kind": "project", "project_id": 1}}},
        "payload_sha": sha,
        "payload_bytes": payload,
    }

    # 1. _write_pair_member_proof & _verify_restored_member_stat refuse zero-inode, non-regular, and st_nlink != 1
    for label, bad_st in bad_stats:
        state["target"] = dest
        state["override"] = bad_st
        with pytest.raises(ep.ExportPublicationError) as pf_exc:
            ep._write_pair_member_proof(root_dir, item_proof, f"op_pf_{label}", label="pair proof")
        assert pf_exc.value.error_code == "INVALID_STATE", label
        assert ep._verify_restored_member_stat(dest, sha, len(payload)) is None, label

    # Valid positive unshared regular file succeeds for both proof write and restored stat check
    state["target"] = None
    ep._write_pair_member_proof(root_dir, item_proof, "op_pf_ok", label="pair proof")
    proof_read = ep.read_ownership_proof(root_dir, canonical_dest)
    assert proof_read["status"] == "valid"
    assert ep._verify_restored_member_stat(dest, sha, len(payload)) is not None

    # 2. _replace_pair_member_public refuses zero-inode, non-regular, and st_nlink != 1 after publish
    for idx, (label, bad_st) in enumerate(bad_stats):
        fresh_dest = root_dir / f"2026122700002{idx}-fresh.en.tsv"
        staged_p, staged_id = ep.stage_bytes_exclusive_private(root_dir, f"st8g_{idx}", payload, label="stage")
        state["target"] = fresh_dest
        state["override"] = bad_st
        replace_item = {
            "dest": fresh_dest,
            "staged_path": staged_p,
            "staged_id": staged_id,
            "rechecked": {"status": "fresh"},
        }
        with pytest.raises(ep.ExportPublicationError) as rep_exc:
            ep._replace_pair_member_public(root_dir, replace_item, label="pair replace")
        assert rep_exc.value.error_code == "INVALID_STATE", label

    # Valid fresh pair replace returns positive unshared regular stat
    state["target"] = None
    ok_dest = root_dir / "20261227000029-fresh-ok.en.tsv"
    ok_staged, ok_staged_id = ep.stage_bytes_exclusive_private(root_dir, "st8g_ok", payload, label="stage")
    ok_st = ep._replace_pair_member_public(
        root_dir,
        {"dest": ok_dest, "staged_path": ok_staged, "staged_id": ok_staged_id, "rechecked": {"status": "fresh"}},
        label="pair replace",
    )
    assert ep._has_positive_reg_stat(ok_st) and getattr(ok_st, "st_nlink", 1) == 1


def test_step723_phase8i_sec8h2_execute_export_bounded_companion_and_classify_tsv_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.23 Phase 8I (SEC-8H-2/CODE-8H-I1): execute_export companion & _classify_tsv_source_file bounded reads."""
    import configparser
    import os
    import stat
    from types import SimpleNamespace
    import kardenwort_desk as desk
    import kardenwort_export_publication as ep

    ws_root = tmp_path / "ws_8i_exp"
    res_dir = ws_root / "results"
    fav_dir = ws_root / "favorites"
    res_dir.mkdir(parents=True)
    fav_dir.mkdir(parents=True)

    tsv_path = res_dir / "20261227000030-cat.en.tsv"
    tsv_path.write_text(
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tWordSource\tWordDestination\tDeskSelected\n"
        "0\t1\tCat.\tCat\tKot\t1\n",
        encoding="utf-8",
    )
    comp_txt = res_dir / "20261227000030-cat.en.txt"
    comp_txt.write_text("X" * 128, encoding="utf-8")

    cfg = configparser.ConfigParser()
    cfg["storage"] = {"backend": "tsv"}
    cfg["settings"] = {
        "default_target_language": "ru",
        "save_to_favorites_on_export": "true",
        "send_to_anki_after_export": "false",
        "copy_source_txt_to_favorites_on_export": "true",
    }
    rp = {
        "results_dir": str(res_dir),
        "generated_results_dir": str(res_dir),
        "favorites_dir": str(fav_dir),
        "kardenwort_workspace": str(ws_root),
        "anki_mapping_file": str(ROOT_DIR / "anki-mapping.ini"),
        "storage_backend": "tsv",
    }

    # 1. execute_export refuses oversized companion_src under lock without publishing to Favorites
    monkeypatch.setattr(desk, "MAX_COMPANION_SOURCE_TXT_BYTES", 32)
    with pytest.raises(desk.StructuredError) as cap_err:
        desk.execute_export(
            tsv_path,
            [0],
            cfg,
            rp,
            res_dir,
            "20261227000030",
            "en",
            False,
            None,
            None,
            None,
            save_to_favorites_override=True,
            send_to_anki_override=False,
        )
    assert cap_err.value.error_code == desk.ErrorCode.INVALID_STATE
    assert list(fav_dir.glob("*.tsv")) == [] and list(fav_dir.glob("*.txt")) == []

    # Valid bounded companion succeeds and publishes paired study TSV + companion TXT
    comp_txt.write_text("Cat.", encoding="utf-8")
    ok_res = desk.execute_export(
        tsv_path,
        [0],
        cfg,
        rp,
        res_dir,
        "20261227000030",
        "en",
        False,
        None,
        None,
        None,
        save_to_favorites_override=True,
        send_to_anki_override=False,
    )
    assert ok_res["delivery_state"] == "favorites_saved"
    assert Path(ok_res["companion_txt"]).read_text(encoding="utf-8") == "Cat."

    # 2. _classify_tsv_source_file & TsvStorageAdapter reject symlinks and oversized TSVs
    orig_lstat = ep._lstat_or_missing
    symlink_override = SimpleNamespace(
        st_mode=stat.S_IFLNK | 0o777, st_nlink=1, st_dev=1, st_ino=88, st_size=16, st_mtime_ns=1
    )
    target_key = os.path.normcase(os.path.abspath(str(tsv_path)))
    sym_state = {"active": True}

    def _sym_ep_lstat(path_arg: Path, *, label: str):
        if sym_state["active"] and os.path.normcase(os.path.abspath(str(path_arg))) == target_key:
            return symlink_override
        return orig_lstat(path_arg, label=label)

    monkeypatch.setattr(ep, "_lstat_or_missing", _sym_ep_lstat)
    with pytest.raises(desk.StructuredError) as cls_sym:
        desk._classify_tsv_source_file(tsv_path)
    assert cls_sym.value.error_code == desk.ErrorCode.INVALID_STATE

    tsv_adapter = desk.TsvStorageAdapter(resolved_paths=rp)
    with pytest.raises(desk.StructuredError) as load_sym:
        tsv_adapter.load_tsv_rows(tsv_path)
    assert load_sym.value.error_code == desk.ErrorCode.INVALID_STATE
    sym_state["active"] = False

    # Oversized working TSV rejected by _classify_tsv_source_file; missing raises DESK_FAILED; small valid passes
    monkeypatch.setattr(ep, "MAX_EXISTING_DEST_READ_BYTES", 64)
    with pytest.raises(desk.StructuredError) as cls_cap:
        desk._classify_tsv_source_file(tsv_path)
    assert cls_cap.value.error_code == desk.ErrorCode.INVALID_STATE

    with pytest.raises(desk.StructuredError) as cls_miss:
        desk._classify_tsv_source_file(res_dir / "missing.tsv")
    assert cls_miss.value.error_code == desk.ErrorCode.DESK_FAILED

    small_tsv = res_dir / "20261227000031-small.en.tsv"
    small_tsv.write_text("WordSource\tWordDestination\nCat\tKot\n", encoding="utf-8")
    classified = desk._classify_tsv_source_file(small_tsv)
    assert classified["kind"] == "plain_working" and len(classified["data_rows"]) == 1


def _save_admission_seed_haus_baum_tsv(root: Path, zid: str = "20261228101001"):
    cfg_path, cfg, paths, results_dir = _step724_p3_make_owned_tsv_env(root / "work")
    tsv_file = results_dir / f"{zid}-dir.de.tsv"
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
        "WordSource", "WordDestination", "DeskSelected",
    ]
    rows = [
        ["0", "1", "Das Haus.", "Haus", "Haus", "dom", "1"],
        ["0", "2", "Der Baum.", "Baum", "Baum", "derevo", "0"],
    ]
    desk.save_tsv_rows_safely(tsv_file, [], headers, rows)
    return cfg_path, cfg, paths, tsv_file, zid


def test_save_admission_f1_tsv_blank_and_whitespace_lemma_rejected(tmp_path: Path) -> None:
    """F1 TSV & CLI: Empty or whitespace-only lemma without Delete fails with INVALID_PAYLOAD and unchanged bytes."""
    for idx, bad_val in enumerate(("", "   ", "\ufeff", "\u0085")):
        sub = tmp_path / f"f1_tsv_{idx}"
        cfg_path, cfg, paths, tsv_file, zid = _save_admission_seed_haus_baum_tsv(sub, f"202612281011{idx:02d}")
        raw_before, _, _, _, fp_before, _, _ = _step724_p3_independent_read(tsv_file)
        batch = [
            {
                "row_id": 1, "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum",
                "column": "WordDestination", "value": "must-not-write",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordSource", "value": bad_val,
            },
        ]
        with pytest.raises(StructuredError) as exc_info:
            desk.core_edit_save(tsv_file, batch, cfg, paths, language="de", fingerprint=fp_before)
        assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD, (bad_val, exc_info.value.error_code)
        raw_after, _, _, _, fp_after, _, _ = _step724_p3_independent_read(tsv_file)
        assert raw_after == raw_before and fp_after == fp_before

        if idx == 0:
            deltas_file = sub / "f1_cli.json"
            deltas_file.write_text(json.dumps(batch), encoding="utf-8")
            rc, _out, _err, parsed = _step724_p3_run_cli_edit_save(
                cfg_path, deltas_file, zid, "de", tsv_file, sub / "cli_tmp"
            )
            assert rc != 0 and parsed.get("error_code") == "INVALID_PAYLOAD", (rc, parsed)
            assert tsv_file.read_bytes() == raw_before


def test_save_admission_f2_tsv_invalid_selection_preserves_selected(tmp_path: Path) -> None:
    """F2 TSV & CLI: Unknown selection text, unsupported ints, and whitespace fail closed with unchanged bytes."""
    for idx, bad_val in enumerate(("oops", 2, "   ", 1.0, [], {})):
        sub = tmp_path / f"f2_tsv_{idx}"
        cfg_path, cfg, paths, tsv_file, zid = _save_admission_seed_haus_baum_tsv(sub, f"202612281012{idx:02d}")
        raw_before, _, _, rows_before, fp_before, _, _ = _step724_p3_independent_read(tsv_file)
        assert rows_before[0][6] == "1" and rows_before[1][6] == "0"
        delta = {
            "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
            "column": "DeskSelected", "value": bad_val,
        }
        with pytest.raises(StructuredError) as exc_info:
            desk.core_edit_save(tsv_file, [delta], cfg, paths, language="de", fingerprint=fp_before)
        assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD, (bad_val, exc_info.value.error_code)
        raw_after, _, _, rows_after, fp_after, _, _ = _step724_p3_independent_read(tsv_file)
        assert raw_after == raw_before and fp_after == fp_before and rows_after[0][6] == "1"

        if idx == 0:
            deltas_file = sub / "f2_cli.json"
            deltas_file.write_text(json.dumps([delta]), encoding="utf-8")
            rc, _out, _err, parsed = _step724_p3_run_cli_edit_save(
                cfg_path, deltas_file, zid, "de", tsv_file, sub / "cli_tmp"
            )
            assert rc != 0 and parsed.get("error_code") == "INVALID_PAYLOAD", (rc, parsed)
            assert tsv_file.read_bytes() == raw_before


def test_save_admission_f1_f2_tsv_valid_controls(tmp_path: Path) -> None:
    """F1/F2 TSV positive controls: valid selection clears/sets, empty translation, and valid rename."""
    _cfg_path, cfg, paths, tsv_file, _zid = _save_admission_seed_haus_baum_tsv(tmp_path, "20261228101300")
    _, _, _, _, fp, _, _ = _step724_p3_independent_read(tsv_file)
    res_clear = desk.core_edit_save(
        tsv_file,
        [
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "DeskSelected", "value": "",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordDestination", "value": "",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordSource", "value": "Heim",
            },
        ],
        cfg,
        paths,
        language="de",
        fingerprint=fp,
    )
    assert res_clear["status"] == "success"
    _, _, _, rows_after, fp_after, _, _ = _step724_p3_independent_read(tsv_file)
    assert res_clear["fingerprint"] == fp_after
    assert rows_after[0][4:7] == ["Heim", "", ""]
    assert rows_after[1][4:7] == ["Baum", "derevo", "0"]


def test_save_admission_f7_tsv_unicode_boundary_consecutive_rename(tmp_path: Path) -> None:
    """F7 TSV: Leading U+FEFF and U+0085 normalize cleanly so the next rename targeting Heim succeeds."""
    for idx, padded in enumerate(("\ufeffHeim", "\u0085Heim", " Heim ")):
        sub = tmp_path / f"f7_tsv_{idx}"
        _cfg_path, cfg, paths, tsv_file, _zid = _save_admission_seed_haus_baum_tsv(sub, f"202612281017{idx:02d}")
        _, _, _, _, fp0, _, _ = _step724_p3_independent_read(tsv_file)
        res1 = desk.core_edit_save(
            tsv_file,
            [{
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordSource", "value": padded,
            }],
            cfg,
            paths,
            language="de",
            fingerprint=fp0,
        )
        _, _, _, rows1, fp1, _, _ = _step724_p3_independent_read(tsv_file)
        assert res1["fingerprint"] == fp1
        assert rows1[0][4] == "Heim", (ascii(padded), ascii(rows1[0][4]))
        assert rows1[1][4] == "Baum"

        res2 = desk.core_edit_save(
            tsv_file,
            [{
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Heim",
                "column": "WordSource", "value": "Villa",
            }],
            cfg,
            paths,
            language="de",
            fingerprint=fp1,
        )
        _, _, _, rows2, fp2, _, _ = _step724_p3_independent_read(tsv_file)
        assert res2["fingerprint"] == fp2
        assert [rows2[0][4], rows2[1][4]] == ["Villa", "Baum"]


def test_save_admission_f8_tsv_duplicate_ordinary_assignment_rejected(tmp_path: Path) -> None:
    """F8 TSV: Duplicate ordinary text assignments to one resolved row fail atomically with INVALID_PAYLOAD."""
    for idx, second_val in enumerate(("Hof", "Heim")):
        sub = tmp_path / f"f8_tsv_{idx}"
        _cfg_path, cfg, paths, tsv_file, _zid = _save_admission_seed_haus_baum_tsv(sub, f"202612281018{idx:02d}")
        raw_before, _, _, _, fp_before, _, _ = _step724_p3_independent_read(tsv_file)
        batch = [
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordSource", "value": "Heim",
            },
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
                "column": "WordSource", "value": second_val,
            },
        ]
        with pytest.raises(StructuredError) as exc_info:
            desk.core_edit_save(tsv_file, batch, cfg, paths, language="de", fingerprint=fp_before)
        assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert tsv_file.read_bytes() == raw_before


def test_save_admission_f9_tsv_non_string_types_control(tmp_path: Path) -> None:
    """F9 TSV positive control: TSV already rejects boolean and object values for text fields with INVALID_PAYLOAD."""
    for idx, (col, bad_val) in enumerate((("WordSource", False), ("WordSource", {}), ("WordDestination", {}))):
        sub = tmp_path / f"f9_tsv_ctrl_{idx}"
        cfg_path, cfg, paths, tsv_file, zid = _save_admission_seed_haus_baum_tsv(sub, f"202612281019{idx:02d}")
        raw_before, _, _, _, fp_before, _, _ = _step724_p3_independent_read(tsv_file)
        delta = {
            "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
            "column": col, "value": bad_val,
        }
        with pytest.raises(StructuredError) as exc_info:
            desk.core_edit_save(tsv_file, [delta], cfg, paths, language="de", fingerprint=fp_before)
        assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD
        assert tsv_file.read_bytes() == raw_before

        if idx == 0:
            deltas_file = sub / "f9_cli.json"
            deltas_file.write_text(json.dumps([delta]), encoding="utf-8")
            rc, _out, _err, parsed = _step724_p3_run_cli_edit_save(
                cfg_path, deltas_file, zid, "de", tsv_file, sub / "cli_tmp"
            )
            assert rc != 0 and parsed.get("error_code") == "INVALID_PAYLOAD"
            assert tsv_file.read_bytes() == raw_before


def test_save_admission_f9_tsv_null_value_returns_invalid_payload(tmp_path: Path) -> None:
    """F9 TSV: Explicit null value on a text field returns INVALID_PAYLOAD (not INVALID_STATE)."""
    _cfg_path, cfg, paths, tsv_file, _zid = _save_admission_seed_haus_baum_tsv(tmp_path, "20261228101999")
    raw_before, _, _, _, fp_before, _, _ = _step724_p3_independent_read(tsv_file)
    delta = {
        "row_id": 0, "sentence_idx": 1, "token_order": 0, "target_lemma": "Haus",
        "column": "WordSource", "value": None,
    }
    with pytest.raises(StructuredError) as exc_info:
        desk.core_edit_save(tsv_file, [delta], cfg, paths, language="de", fingerprint=fp_before)
    assert exc_info.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert tsv_file.read_bytes() == raw_before


def _save_admission_seed_beim_tsv(root: Path, zid: str = "20261228101310"):
    cfg_path, cfg, paths, results_dir = _step724_p3_make_owned_tsv_env(root / "work")
    tsv_file = results_dir / f"{zid}-beim.de.tsv"
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
        "WordSource", "WordDestination", "DeskSelected",
    ]
    rows = [
        ["0", "1", "Beim Haus.", "Beim", "bei", "u", "1"],
        ["0", "1", "Beim Haus.", "Beim", "der", "etot", "0"],
        ["0", "2", "Der Baum.", "Baum", "Baum", "derevo", "0"],
    ]
    desk.save_tsv_rows_safely(tsv_file, [], headers, rows)
    return cfg_path, cfg, paths, tsv_file, zid


def test_save_admission_f13_tsv_rename_chain_both_orders_and_stale_fingerprint(tmp_path: Path) -> None:
    """F10/F13 TSV: Both rename-chain orders preserve row identity/fields; stale fingerprint and word_id fail closed."""
    # 1. Acyclic chain in both submission orders produces identical rows, translations, selections, and fingerprint
    order_outputs: list[list[list[str]]] = []
    for idx, reverse_input in enumerate((False, True)):
        sub = tmp_path / f"tsv_chain_{idx}"
        _cfg_path, cfg, paths, tsv_file, _zid = _save_admission_seed_beim_tsv(sub, f"2026122810131{idx}")
        _, _, _, _, fp0, _, _ = _step724_p3_independent_read(tsv_file)
        d_bei = {
            "row_id": 0, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "bei", "column": "WordSource", "value": "der",
        }
        d_der = {
            "row_id": 1, "sentence_idx": 1, "token_order": 0,
            "target_lemma": "der", "column": "WordSource", "value": "das",
        }
        batch = [d_der, d_bei] if reverse_input else [d_bei, d_der]
        res = desk.core_edit_save(tsv_file, batch, cfg, paths, language="de", fingerprint=fp0)
        _, _, _, rows_after, fp_after, _, _ = _step724_p3_independent_read(tsv_file)
        assert res["fingerprint"] == fp_after
        assert [r[4:7] for r in rows_after] == [
            ["der", "u", "1"],
            ["das", "etot", "0"],
            ["Baum", "derevo", "0"],
        ]
        order_outputs.append(rows_after)
    assert order_outputs[0] == order_outputs[1]

    # 2. Two-way swap [bei -> der, der -> bei]: atomic swap OR structured INVALID_PAYLOAD (never server error)
    sub_swap = tmp_path / "tsv_swap"
    _cfg_s, cfg_s, paths_s, tsv_swap, _zid_s = _save_admission_seed_beim_tsv(sub_swap, "20261228101312")
    raw_s0, _, _, _, fp_s0, _, _ = _step724_p3_independent_read(tsv_swap)
    try:
        res_s = desk.core_edit_save(
            tsv_swap,
            [
                {
                    "row_id": 0, "sentence_idx": 1, "token_order": 0,
                    "target_lemma": "bei", "column": "WordSource", "value": "der",
                },
                {
                    "row_id": 1, "sentence_idx": 1, "token_order": 0,
                    "target_lemma": "der", "column": "WordSource", "value": "bei",
                },
            ],
            cfg_s,
            paths_s,
            language="de",
            fingerprint=fp_s0,
        )
    except StructuredError as swap_err:
        assert swap_err.error_code == ErrorCode.INVALID_PAYLOAD
        assert tsv_swap.read_bytes() == raw_s0
    else:
        _, _, _, rows_s, fp_s1, _, _ = _step724_p3_independent_read(tsv_swap)
        assert res_s["fingerprint"] == fp_s1
        assert [r[4:7] for r in rows_s[:2]] == [["der", "u", "1"], ["bei", "etot", "0"]]

    # 3. Real final collision rejects with INVALID_PAYLOAD and unchanged bytes
    sub_col = tmp_path / "tsv_collision"
    _cfg_c, cfg_c, paths_c, tsv_col, _zid_c = _save_admission_seed_beim_tsv(sub_col, "20261228101313")
    raw_c0, _, _, _, fp_c0, _, _ = _step724_p3_independent_read(tsv_col)
    with pytest.raises(StructuredError) as col_err:
        desk.core_edit_save(
            tsv_col,
            [
                {
                    "row_id": 0, "sentence_idx": 1, "token_order": 0,
                    "target_lemma": "bei", "column": "WordSource", "value": "same",
                },
                {
                    "row_id": 1, "sentence_idx": 1, "token_order": 0,
                    "target_lemma": "der", "column": "WordSource", "value": "same",
                },
            ],
            cfg_c,
            paths_c,
            language="de",
            fingerprint=fp_c0,
        )
    assert col_err.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert tsv_col.read_bytes() == raw_c0

    # 4. Stale fingerprint after source name reuse rejects with ROW_STALE and unchanged bytes; word_id rejected
    sub_stale = tmp_path / "tsv_stale"
    _cfg_st, cfg_st, paths_st, tsv_stale, _zid_st = _save_admission_seed_beim_tsv(sub_stale, "20261228101314")
    _, _, _, _, fp_initial, _, _ = _step724_p3_independent_read(tsv_stale)
    desk.core_edit_save(
        tsv_stale,
        [
            {
                "row_id": 0, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "bei", "column": "WordSource", "value": "neben",
            },
            {
                "row_id": 1, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "der", "column": "WordSource", "value": "bei",
            },
        ],
        cfg_st,
        paths_st,
        language="de",
        fingerprint=fp_initial,
    )
    raw_after_reuse, _, _, _, fp_current, _, _ = _step724_p3_independent_read(tsv_stale)
    with pytest.raises(StructuredError) as stale_err:
        desk.core_edit_save(
            tsv_stale,
            [{
                "row_id": 0, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "bei", "column": "WordDestination", "value": "stale-overwrite",
            }],
            cfg_st,
            paths_st,
            language="de",
            fingerprint=fp_initial,
        )
    assert stale_err.value.error_code == ErrorCode.ROW_STALE
    assert tsv_stale.read_bytes() == raw_after_reuse

    with pytest.raises(StructuredError) as wid_err:
        desk.core_edit_save(
            tsv_stale,
            [{
                "row_id": 0, "word_id": 1, "sentence_idx": 1, "token_order": 0,
                "target_lemma": "neben", "column": "WordDestination", "value": "bad-wid",
            }],
            cfg_st,
            paths_st,
            language="de",
            fingerprint=fp_current,
        )
    assert wid_err.value.error_code == ErrorCode.INVALID_PAYLOAD
    assert tsv_stale.read_bytes() == raw_after_reuse


def test_save_admission_f18_http_both_export_routes_reject_stale_owner_and_mixed_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F18 HTTP RED: Both /session/export & /api/v1/export reject stale/mixed word_id before selection/TSV/importer."""
    import csv

    with _AdminControllerFixture(tmp_path / "f18_http", token="f18-http-token") as fx:
        cfg = fx.env["config"]
        paths = fx.env["resolved_paths"]
        fav_dir = tmp_path / "f18_http" / "favorites"
        fav_dir.mkdir(parents=True, exist_ok=True)
        cfg.set("settings", "favorites_dir", str(fav_dir))
        cfg.set("settings", "favorites_prefix", "")
        cfg.set("settings", "save_to_favorites_on_export", "true")
        cfg.set("settings", "send_to_anki_after_export", "true")
        paths["favorites_dir"] = fav_dir

        importer_calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            desk,
            "dispatch_export_import",
            lambda *a, **kw: (importer_calls.append({"args": a, "kwargs": kw}) or (4242, "fake-import.log")),
        )

        db: KardenwortDB = fx.env["db"]
        db_file = Path(paths["sqlite_db_path"])
        zid = "20261228151320"
        db.save_session_bundle(
            session={
                "zid": zid, "slug": f"beim-f18-{zid}",
                "source_language": "de", "target_language": "ru",
                "text_mode": "multi", "source_raw_text": "Beim Haus.\nDer Baum.",
            },
            sentences=[
                {
                    "session_zid": zid, "sentence_index": 1,
                    "sentence_source": "Beim Haus.", "sentence_destination": "U doma.",
                },
                {
                    "session_zid": zid, "sentence_index": 2,
                    "sentence_source": "Der Baum.", "sentence_destination": "Derevo.",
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
                    "session_zid": zid, "sentence_index": 1, "token_order": 1,
                    "quotation": "Haus", "inflected_form": "Haus", "lemma": "Haus",
                    "pos": "NOUN", "word_destination": "dom", "selected": 0,
                },
                {
                    "session_zid": zid, "sentence_index": 2, "token_order": 0,
                    "quotation": "Baum", "inflected_form": "Baum", "lemma": "Baum",
                    "pos": "NOUN", "word_destination": "derevo", "selected": 1,
                },
            ],
        )

        def _cold_words() -> list[dict[str, Any]]:
            ro = KardenwortDB(db_path=db_file, read_only=True)
            return sorted(ro.get_words_by_session(zid), key=lambda w: w["id"])

        w0 = _cold_words()
        id_bei, id_der, id_haus, id_baum = w0[0]["id"], w0[1]["id"], w0[2]["id"], w0[3]["id"]

        # Seed a baseline published artifact via valid export of Baum so we prove previous bytes stay untouched
        st_init, pay_init = _admin_json_request(
            fx.base_url,
            fx.token,
            "POST",
            "/session/export",
            {
                "session_zid": zid, "language": "de", "selected_row_ids": [3],
                "target_coordinates": [{
                    "sentence_idx": 2, "token_order": 0, "target_lemma": "Baum", "word_id": id_baum,
                }],
            },
        )
        assert st_init == 200, (st_init, pay_init)
        assert len(importer_calls) == 1

        # Reassign spelling: bei (id_bei) -> neben, der (id_der) -> bei
        for wid, old_l, new_l, rid in ((id_bei, "bei", "neben", 0), (id_der, "der", "bei", 1)):
            st_ren, pay_ren = _admin_json_request(
                fx.base_url,
                fx.token,
                "POST",
                "/session/save",
                {
                    "session_zid": zid, "language": "de",
                    "deltas": [{
                        "row_id": rid, "word_id": wid, "sentence_idx": 1, "token_order": 0,
                        "target_lemma": old_l, "column": "WordSource", "value": new_l,
                    }],
                },
            )
            assert st_ren == 200, (old_l, new_l, st_ren, pay_ren)

        fav_before = {str(p.relative_to(fav_dir)): p.read_bytes() for p in sorted(fav_dir.rglob("*.tsv"))}
        words_before = [(w["id"], w["lemma"], w["selected"]) for w in _cold_words()]
        imp_before = len(importer_calls)

        # Both routes MUST reject stale single member AND mixed valid+stale batch before any effects
        for route in ("/session/export", "/api/v1/export"):
            stale_single = {
                "session_zid": zid, "language": "de", "selected_row_ids": [0],
                "target_coordinates": [{
                    "sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": id_bei,
                }],
            }
            st_s, pay_s = _admin_json_request(fx.base_url, fx.token, "POST", route, stale_single)
            assert st_s in (400, 409), (route, "stale_single", st_s, pay_s)
            assert [(w["id"], w["lemma"], w["selected"]) for w in _cold_words()] == words_before
            assert {str(p.relative_to(fav_dir)): p.read_bytes() for p in sorted(fav_dir.rglob("*.tsv"))} == fav_before
            assert len(importer_calls) == imp_before

            mixed_batch = {
                "session_zid": zid, "language": "de", "selected_row_ids": [0, 2],
                "target_coordinates": [
                    {"sentence_idx": 1, "token_order": 1, "target_lemma": "Haus", "word_id": id_haus},
                    {"sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": id_bei},
                ],
            }
            st_m, pay_m = _admin_json_request(fx.base_url, fx.token, "POST", route, mixed_batch)
            assert st_m in (400, 409), (route, "mixed_batch", st_m, pay_m)
            assert [(w["id"], w["lemma"], w["selected"]) for w in _cold_words()] == words_before
            assert {str(p.relative_to(fav_dir)): p.read_bytes() for p in sorted(fav_dir.rglob("*.tsv"))} == fav_before
            assert len(importer_calls) == imp_before

        # Positive control: Valid current targets (neben + Haus) succeed on both routes and never include 'art'
        for idx_r, route in enumerate(("/session/export", "/api/v1/export"), 1):
            valid_body = {
                "session_zid": zid, "language": "de", "selected_row_ids": [0, 2],
                "target_coordinates": [
                    {"sentence_idx": 1, "token_order": 0, "target_lemma": "neben", "word_id": id_bei},
                    {"sentence_idx": 1, "token_order": 1, "target_lemma": "Haus", "word_id": id_haus},
                ],
            }
            st_v, pay_v = _admin_json_request(fx.base_url, fx.token, "POST", route, valid_body)
            assert st_v == 200, (route, st_v, pay_v)
            assert len(importer_calls) == imp_before + idx_r
            exported_tsv = Path(pay_v["data"]["favorites_path"])
            with exported_tsv.open(encoding="utf-8-sig", newline="") as stream:
                out_pairs = [(r["WordSource"], r["WordDestination"]) for r in csv.DictReader(stream, delimiter="\t")]
            assert out_pairs == [("neben", "pri"), ("Haus", "dom")], (route, out_pairs)
            assert next(w for w in _cold_words() if w["id"] == id_der)["selected"] == 0
