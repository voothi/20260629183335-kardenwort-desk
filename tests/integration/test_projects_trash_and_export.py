"""Canonical integration suite for project hierarchy, Admin trash/purge, export, and router parity.

Covers UC-08 and UC-12 on real isolated SQLite and TSV workspaces with zero DB mocks
and zero sleeps.
"""
from __future__ import annotations

import configparser
import json
from pathlib import Path
from typing import Any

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
    synth_zid = "20261214110099"
    adapter.save_session(
        session_zid=synth_zid,
        slug=synth["slug"],
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text=synth["source_raw_text"],
        headers=synth_headers,
        data_rows=synth["data_rows"],
        synthesized_project_id=root_id,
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
