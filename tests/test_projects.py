import os
import sys
import json
import pytest
from pathlib import Path
from datetime import datetime, timezone

# Add project root to sys.path
root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

from kardenwort_db import (
    KardenwortDB,
    QueryExecutionError,
    QuerySecurityError,
)
from kardenwort_desk import (
    SqliteStorageAdapter,
    resolve_project_deck_path,
    synthesize_project_deck_descriptions,
    aggregate_project_materials,
    synthesize_project_materials,
)


@pytest.fixture
def temp_project_env(tmp_path):
    """Fixture providing isolated DB, storage adapter, and results/favorites paths."""
    db_file = tmp_path / "data" / "test_kardenwort.db"
    migrations_dir = root_dir / "schemas" / "migrations"
    results_dir = tmp_path / "results"
    favorites_dir = tmp_path / "favorites"
    results_dir.mkdir(parents=True, exist_ok=True)
    favorites_dir.mkdir(parents=True, exist_ok=True)

    resolved_paths = {
        "sqlite_db_path": str(db_file),
        "db_path": str(db_file),
        "results_dir": str(results_dir),
        "favorites_output_dir": str(favorites_dir),
        "migrations_dir": str(migrations_dir),
    }

    db = KardenwortDB(
        db_path=db_file,
        migrations_dir=migrations_dir,
        resolved_paths=resolved_paths,
    )
    db.run_migrations()

    adapter = SqliteStorageAdapter(resolved_paths=resolved_paths, db_path=db_file)

    return {
        "db": db,
        "adapter": adapter,
        "resolved_paths": resolved_paths,
        "tmp_path": tmp_path,
        "favorites_dir": favorites_dir,
    }


# ---------------------------------------------------------------------------
# Unit Tests: Project Hierarchy, CRUD & Path Resolution
# ---------------------------------------------------------------------------
def test_project_crud_and_nesting(temp_project_env):
    db: KardenwortDB = temp_project_env["db"]

    # 1. Create root project
    p1 = db.create_project(title="Faust", description="Goethe's Tragedy")
    assert p1 > 0
    proj1 = db.get_project(p1)
    assert proj1 is not None
    assert proj1["title"] == "Faust"
    assert proj1["slug"] == "faust"
    assert proj1["parent_id"] is None

    # 2. Create nested child projects
    p2 = db.create_project(title="Act 1", parent_id=p1, description="First Act")
    p3 = db.create_project(title="Act 2", parent_id=p1, description="Second Act")
    p4 = db.create_project(title="Scene 1", parent_id=p2, description="Night")

    assert p2 > 0 and p3 > 0 and p4 > 0

    # 3. Path resolution
    path_nodes = db.get_project_path(p4)
    titles = [n["title"] for n in path_nodes]
    assert titles == ["Faust", "Act 1", "Scene 1"]

    deck_path = resolve_project_deck_path(p4, db, language="de")
    assert deck_path == "German::Faust::Act 1::Scene 1"

    # 4. Project tree retrieval
    tree = db.get_project_tree(p1)
    assert len(tree) == 1
    root_node = tree[0]
    assert root_node["title"] == "Faust"
    assert len(root_node["children"]) == 2
    act1_node = next(c for c in root_node["children"] if c["title"] == "Act 1")
    assert len(act1_node["children"]) == 1
    assert act1_node["children"][0]["title"] == "Scene 1"


def test_session_linking_and_reordering(temp_project_env):
    db: KardenwortDB = temp_project_env["db"]

    # Setup project and 3 mock sessions
    pid = db.create_project(title="German Short Stories", slug="short-stories")
    s1 = "20260821100001"
    s2 = "20260821100002"
    s3 = "20260821100003"

    for zid, slug in [(s1, "story-1"), (s2, "story-2"), (s3, "story-3")]:
        db.insert_session({
            "zid": zid,
            "slug": slug,
            "source_language": "de",
            "source_raw_text": f"Text for {slug}",
        })

    # Link sessions to project
    assert db.link_session_to_project(pid, s1)
    assert db.link_session_to_project(pid, s2)
    assert db.link_session_to_project(pid, s3)

    sessions = db.get_project_sessions(pid)
    assert len(sessions) == 3
    assert [s["session_zid"] for s in sessions] == [s1, s2, s3]

    # Reorder sessions: s3, s1, s2
    assert db.reorder_project_sessions(pid, [s3, s1, s2])
    reordered = db.get_project_sessions(pid)
    assert [s["session_zid"] for s in reordered] == [s3, s1, s2]

    # Unlink s1
    assert db.unlink_session_from_project(pid, s1)
    remaining = db.get_project_sessions(pid)
    assert [s["session_zid"] for s in remaining] == [s3, s2]


def test_soft_deletion_and_restore_sessions(temp_project_env):
    db: KardenwortDB = temp_project_env["db"]

    zid = "20260821120000"
    db.insert_session({
        "zid": zid,
        "slug": "soft-delete-test",
        "source_language": "de",
        "source_raw_text": "Ein Test.",
    })

    assert db.get_session(zid) is not None
    assert len(db.list_sessions()) >= 1

    # Soft delete session
    assert db.soft_delete_session(zid)

    # Regular lookup must NOT return soft-deleted session
    assert db.get_session(zid) is None
    assert all(s["zid"] != zid for s in db.list_sessions())

    # Deleted sessions list should find it
    deleted = db.get_deleted_sessions()
    assert any(s["zid"] == zid for s in deleted)

    # Restore session
    assert db.restore_session(zid)
    assert db.get_session(zid) is not None
    assert any(s["zid"] == zid for s in db.list_sessions())


def test_soft_delete_and_restore_project_hierarchy(temp_project_env):
    db: KardenwortDB = temp_project_env["db"]

    p_root = db.create_project(title="Root Book")
    p_chap = db.create_project(title="Chapter 1", parent_id=p_root)
    p_sec = db.create_project(title="Section A", parent_id=p_chap)

    # Soft delete root project (cascades down subtree)
    assert db.soft_delete_project(p_root)

    assert db.get_project(p_root) is None
    assert db.get_project(p_chap) is None
    assert db.get_project(p_sec) is None

    # Restore bottom section (should restore ancestors when restore_parents=True)
    assert db.restore_project(p_sec, restore_parents=True)

    assert db.get_project(p_root) is not None
    assert db.get_project(p_chap) is not None
    assert db.get_project(p_sec) is not None


# ---------------------------------------------------------------------------
# Integration Tests: Bottom-Up Material Synthesis & Anki Import Compatibility
# ---------------------------------------------------------------------------
def test_bottom_up_material_aggregation_and_anki_metadata(temp_project_env):
    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]
    resolved_paths = temp_project_env["resolved_paths"]

    # 1. Build project structure: Book -> Chapter 1 & Chapter 2
    book_id = db.create_project(title="Faust", description="Goethe's Magnum Opus", slug="faust")
    chap1_id = db.create_project(title="Prolog im Himmel", parent_id=book_id, description="Heavenly Prologue")
    chap2_id = db.create_project(title="Nacht", parent_id=book_id, description="Faust at night")

    # 2. Populate 2 sessions with words
    s1_zid = "20260821140001"
    s2_zid = "20260821140002"

    adapter.save_session(
        session_zid=s1_zid,
        slug="prolog",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Die Sonne tönt nach alter Weise.",
        headers=["Quotation", "WordSource", "WordDestination", "DeskSelected", "SentenceSource", "Deck"],
        data_rows=[
            ["Die", "der", "The", "1", "Die Sonne tönt nach alter Weise.", ""],
            ["Sonne", "Sonne", "Sun", "1", "Die Sonne tönt nach alter Weise.", ""],
            ["tönt", "tönen", "sounds", "0", "Die Sonne tönt nach alter Weise.", ""],
        ],
    )

    adapter.save_session(
        session_zid=s2_zid,
        slug="nacht",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Habe nun, ach! Philosophie studiert.",
        headers=["Quotation", "WordSource", "WordDestination", "DeskSelected", "SentenceSource", "Deck"],
        data_rows=[
            ["Philosophie", "Philosophie", "Philosophy", "1", "Habe nun, ach! Philosophie studiert.", ""],
            ["studiert", "studieren", "studied", "1", "Habe nun, ach! Philosophie studiert.", ""],
        ],
    )

    # Link sessions
    db.link_session_to_project(chap1_id, s1_zid, order_index=0)
    db.link_session_to_project(chap2_id, s2_zid, order_index=0)

    # 3. Test export_favorites on a single session linked to project
    res_single = adapter.export_favorites(s1_zid, language="German")
    fav_files = list(temp_project_env["favorites_dir"].glob("*.tsv"))
    assert len(fav_files) >= 1

    # Read exported single TSV to verify Deck header contains project path
    exported_tsv_lines = fav_files[0].read_text(encoding="utf-8").strip().splitlines()
    data_lines = [l for l in exported_tsv_lines if not l.startswith("#")]
    headers = data_lines[0].split("\t")
    deck_idx = headers.index("Deck")
    first_data_row = data_lines[1].split("\t")
    assert first_data_row[deck_idx] == "German::Faust::Prolog im Himmel"

    # 4. Synthesize entire project deck
    agg_result = aggregate_project_materials(
        project_id=book_id,
        resolved_paths=resolved_paths,
        language="German",
    )

    assert agg_result["ok"] is True
    assert agg_result["total_sessions"] == 2
    # 2 selected from s1 + 2 selected from s2 = 4 total words
    assert agg_result["total_words"] == 4

    tsv_path = Path(agg_result["tsv_path"])
    json_path = Path(agg_result["json_path"])
    assert tsv_path.exists()
    assert json_path.exists()

    # 5. Validate companion JSON description structure for anki-csv-importer.py
    metadata = json.loads(json_path.read_text(encoding="utf-8"))
    assert "deck_descriptions" in metadata
    descriptions = metadata["deck_descriptions"]
    assert "German::Faust" in descriptions
    assert descriptions["German::Faust"] == "Goethe's Magnum Opus"
    assert "German::Faust::Prolog im Himmel" in descriptions
    assert descriptions["German::Faust::Prolog im Himmel"] == "Heavenly Prologue"
    assert "German::Faust::Nacht" in descriptions
    assert descriptions["German::Faust::Nacht"] == "Faust at night"

    # 6. Validate TSV content and hierarchical deck assignments
    tsv_content = tsv_path.read_text(encoding="utf-8").strip().splitlines()
    tsv_data = [l for l in tsv_content if not l.startswith("#")]
    agg_headers = tsv_data[0].split("\t")
    agg_deck_idx = agg_headers.index("Deck")
    quot_idx = agg_headers.index("Quotation")

    deck_values = {row.split("\t")[quot_idx]: row.split("\t")[agg_deck_idx] for row in tsv_data[1:]}
    assert deck_values["Die"] == "German::Faust::Prolog im Himmel"
    assert deck_values["Sonne"] == "German::Faust::Prolog im Himmel"
    assert deck_values["Philosophie"] == "German::Faust::Nacht"
    assert deck_values["studiert"] == "German::Faust::Nacht"


def test_cli_project_commands(temp_project_env, monkeypatch):
    from types import SimpleNamespace
    from kardenwort_desk import (
        cmd_create_project,
        cmd_list_projects,
        cmd_link_session,
        cmd_reorder_session,
        cmd_export_project_deck,
    )

    db: KardenwortDB = temp_project_env["db"]
    resolved_paths = temp_project_env["resolved_paths"]

    # 1. Test cmd_create_project
    args_create = SimpleNamespace(
        config=None,
        title="Test Book",
        slug="test-book",
        parent_id=None,
        description="Book Description",
        order_index=0,
        zid=None,
        json_output=True,
    )
    # Mock sys.exit to avoid exiting test runner
    monkeypatch.setattr(sys, "exit", lambda code=0: None)
    monkeypatch.setattr(
        "kardenwort_desk.load_config",
        lambda p: (None, resolved_paths, None, None)
    )

    cmd_create_project(args_create)
    projects = db.list_projects()
    assert any(p["title"] == "Test Book" for p in projects)
    p_obj = next(p for p in projects if p["title"] == "Test Book")
    pid = p_obj["id"]

    # 2. Test cmd_list_projects
    args_list = SimpleNamespace(
        config=None,
        parent_id="all",
        include_deleted=False,
        tree=True,
        zid=None,
        json_output=True,
    )
    cmd_list_projects(args_list)

    # 3. Create session & link via cmd_link_session
    s_zid = "20260821150001"
    db.insert_session({
        "zid": s_zid,
        "slug": "chapter-one",
        "source_language": "de",
        "source_raw_text": "Sample text",
    })

    args_link = SimpleNamespace(
        config=None,
        project_id=pid,
        session_zid=s_zid,
        zid=s_zid,
        order_index=1,
        json_output=True,
    )
    cmd_link_session(args_link)

    links = db.get_project_sessions(pid)
    assert len(links) == 1
    assert links[0]["session_zid"] == s_zid

    # 4. Test cmd_reorder_session
    s_zid2 = "20260821150002"
    db.insert_session({
        "zid": s_zid2,
        "slug": "chapter-two",
        "source_language": "de",
        "source_raw_text": "Sample text 2",
    })
    db.link_session_to_project(pid, s_zid2)

    args_reorder = SimpleNamespace(
        config=None,
        project_id=pid,
        session_zids=[s_zid2, s_zid],
        zid=None,
        json_output=True,
    )
    cmd_reorder_session(args_reorder)
    reordered_links = db.get_project_sessions(pid)
    assert [l["session_zid"] for l in reordered_links] == [s_zid2, s_zid]

    # 5. Test cmd_export_project_deck
    args_export = SimpleNamespace(
        config=None,
        project_id=pid,
        language="German",
        send_to_anki=False,
        zid=None,
        json_output=True,
    )
    cmd_export_project_deck(args_export)
    fav_files = list(temp_project_env["favorites_dir"].glob("*.tsv"))
    assert len(fav_files) >= 1


def test_synthesize_project_materials_and_reader_view(temp_project_env):
    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]
    resolved_paths = temp_project_env["resolved_paths"]

    # 1. Create Book with 2 chapters
    book_id = db.create_project(title="Faust", slug="faust", description="Goethe's Tragedy")
    c1_id = db.create_project(title="Chapter 1", parent_id=book_id, slug="ch1")
    c2_id = db.create_project(title="Chapter 2", parent_id=book_id, slug="ch2")

    # 2. Add sessions to chapters
    s1_zid = "20260822100001"
    s2_zid = "20260822100002"

    adapter.save_session(
        session_zid=s1_zid,
        slug="ch1-sess",
        source_language="de",
        source_raw_text="Erster Satz im ersten Kapitel.",
        headers=["Quotation", "WordSource", "DeskSelected", "SentenceSource", "SentenceSourceIndex", "Deck"],
        data_rows=[
            ["Erster", "erst", "1", "Erster Satz im ersten Kapitel.", "1", ""],
            ["Satz", "Satz", "0", "Erster Satz im ersten Kapitel.", "1", ""],
        ],
    )

    adapter.save_session(
        session_zid=s2_zid,
        slug="ch2-sess",
        source_language="de",
        source_raw_text="Zweiter Satz im zweiten Kapitel.",
        headers=["Quotation", "WordSource", "DeskSelected", "SentenceSource", "SentenceSourceIndex", "Deck"],
        data_rows=[
            ["Zweiter", "zweit", "1", "Zweiter Satz im zweiten Kapitel.", "1", ""],
            ["Satz", "Satz", "1", "Zweiter Satz im zweiten Kapitel.", "1", ""],
        ],
    )

    db.link_session_to_project(c1_id, s1_zid, order_index=0)
    db.link_session_to_project(c2_id, s2_zid, order_index=1)

    # 3. Test synthesize_project_materials
    synthesized = synthesize_project_materials(
        project_id=book_id,
        db=db,
        resolved_paths=resolved_paths,
        language="German",
    )

    assert synthesized["ok"] is True
    assert synthesized["project_id"] == book_id
    assert synthesized["project_title"] == "Faust"
    assert synthesized["total_sessions"] == 2
    # 5 unique lemmas: erst, Satz, zweit + Faust, Chapter
    assert synthesized["total_words"] == 5

    # Check continuous Markdown text contains hierarchical headings without blank line padding
    expected_text = "# Faust\n## Chapter 1\nErster Satz im ersten Kapitel.\n## Chapter 2\nZweiter Satz im zweiten Kapitel."
    assert synthesized["source_text"] == expected_text
    assert synthesized["source_raw_text"] == expected_text

    # Check sentence records alignment
    assert len(synthesized["sentences"]) == 5
    assert synthesized["sentences"][0]["sentence_source"] == "# Faust"
    assert synthesized["sentences"][0]["sentence_index"] == 1
    assert synthesized["sentences"][1]["sentence_source"] == "## Chapter 1"
    assert synthesized["sentences"][1]["sentence_index"] == 2
    assert synthesized["sentences"][2]["sentence_source"] == "Erster Satz im ersten Kapitel."
    assert synthesized["sentences"][2]["sentence_index"] == 3
    assert synthesized["sentences"][3]["sentence_source"] == "## Chapter 2"
    assert synthesized["sentences"][3]["sentence_index"] == 4
    assert synthesized["sentences"][4]["sentence_source"] == "Zweiter Satz im zweiten Kapitel."
    assert synthesized["sentences"][4]["sentence_index"] == 5

    # Check hierarchical deck paths in data rows
    headers = synthesized["headers"]
    deck_idx = headers.index("Deck")
    quot_idx = headers.index("Quotation")

    deck_map = {r[quot_idx]: r[deck_idx] for r in synthesized["data_rows"]}
    assert deck_map["Erster"] == "German::Faust::Chapter 1"
    assert deck_map["Zweiter"] == "German::Faust::Chapter 2"
    assert deck_map["Faust"] == "German::Faust"
    assert deck_map["Chapter"] == "German::Faust::Chapter 1" or "German::Faust" in deck_map["Chapter"]

    # Check chapter metadata
    assert len(synthesized["chapters"]) == 2
    assert synthesized["chapters"][0]["deck"] == "German::Faust::Chapter 1"
    assert synthesized["chapters"][1]["deck"] == "German::Faust::Chapter 2"


def test_cli_project_reader_integration(temp_project_env, monkeypatch):
    from types import SimpleNamespace
    from kardenwort_desk import cmd_desk, cmd_restore

    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]
    resolved_paths = temp_project_env["resolved_paths"]

    pid = db.create_project(title="CLI Book", slug="cli-book")
    sid = "20260822120001"
    adapter.save_session(
        session_zid=sid,
        slug="cli-sess",
        source_language="de",
        source_raw_text="CLI Text",
        headers=["Quotation", "WordSource", "DeskSelected", "SentenceSource", "SentenceSourceIndex", "Deck"],
        data_rows=[["CLI", "cli", "1", "CLI Text", "1", ""]],
    )
    db.link_session_to_project(pid, sid)

    monkeypatch.setattr(
        "kardenwort_desk.load_config",
        lambda p: (None, resolved_paths, None, None)
    )

    # 1. Test cmd_desk with --project and --no-gui
    args_desk = SimpleNamespace(
        config=None,
        project=pid,
        file=[],
        text_mode="multi",
        language="German",
        no_gui=True,
        theme="dark",
        bypass_lang_check=True,
        zid=None,
        trace_id=None,
        json_output=True,
    )
    cmd_desk(args_desk)

    # 2. Test cmd_restore with --project and --no-gui
    args_restore = SimpleNamespace(
        config=None,
        project=pid,
        file=[],
        zid=None,
        no_gui=True,
        language="German",
        json_output=True,
    )
    cmd_restore(args_restore)


def test_synthesize_project_materials_frequency_sorting(temp_project_env, monkeypatch):
    from kardenwort_desk import synthesize_project_materials, sort_rows_by_frequency

    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]
    tmp_path = temp_project_env["tmp_path"]
    resolved_paths = dict(temp_project_env["resolved_paths"])
    resolved_paths["kardenwort_workspace"] = tmp_path
    resolved_paths["kardenwort_python"] = "python"

    # Mock subprocess for sort-frequency returning a deterministic frequency order
    def mock_subprocess_run(cmd, *args, **kwargs):
        from types import SimpleNamespace
        order = ["the", "button", "attribute", "modal", "Freq", "Project"]
        input_data = kwargs.get("input", "")
        if not input_data and len(args) > 0:
            input_data = args[0]
        words = [w.strip() for w in input_data.splitlines() if w.strip()]
        sorted_w = sorted(words, key=lambda x: order.index(x) if x in order else 999)
        return SimpleNamespace(stdout="\n".join(sorted_w) + "\n")

    monkeypatch.setattr("subprocess.run", mock_subprocess_run)

    pid = db.create_project(title="Freq Project", slug="freq-project")
    sid1 = "20260822130001"
    sid2 = "20260822130002"

    adapter.save_session(
        session_zid=sid1,
        slug="sess1",
        source_language="en",
        source_raw_text="Sentence 1",
        headers=["Quotation", "WordSource", "DeskSelected", "SentenceSource", "SentenceSourceIndex", "Deck"],
        data_rows=[
            ["modal", "modal", "1", "Sentence 1", "1", ""],
            ["attribute", "attribute", "1", "Sentence 1", "1", ""],
        ],
    )
    adapter.save_session(
        session_zid=sid2,
        slug="sess2",
        source_language="en",
        source_raw_text="Sentence 2",
        headers=["Quotation", "WordSource", "DeskSelected", "SentenceSource", "SentenceSourceIndex", "Deck"],
        data_rows=[
            ["the", "the", "1", "Sentence 2", "1", ""],
            ["button", "button", "1", "Sentence 2", "1", ""],
        ],
    )

    db.link_session_to_project(pid, sid1, order_index=0)
    db.link_session_to_project(pid, sid2, order_index=1)

    import configparser
    cfg = configparser.ConfigParser()
    cfg.add_section("languages")
    cfg.set("languages", "en_lemma_index", "data/en/freq.csv")

    # Ensure fake lemma index exists
    freq_dir = tmp_path / "data" / "en"
    freq_dir.mkdir(parents=True, exist_ok=True)
    (freq_dir / "freq.csv").write_text("the\nbutton\nattribute\nmodal\nFreq\nProject\n", encoding="utf-8")

    synthesized = synthesize_project_materials(
        project_id=pid,
        db=db,
        config=cfg,
        resolved_paths=resolved_paths,
        language="en",
    )

    assert synthesized["ok"] is True
    lemmas = [r[1] for r in synthesized["data_rows"]]
    # Expected order: the (#0), button (#1), attribute (#2), modal (#3), Freq (#4), Project (#5)
    assert lemmas == ["the", "button", "attribute", "modal", "Freq", "Project"]


def test_synthesize_project_materials_unlisted_compound_word_frequency_sorting(temp_project_env, monkeypatch):
    from kardenwort_desk import synthesize_project_materials

    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]
    tmp_path = temp_project_env["tmp_path"]
    resolved_paths = dict(temp_project_env["resolved_paths"])
    resolved_paths["kardenwort_workspace"] = tmp_path
    resolved_paths["kardenwort_python"] = "python"

    def mock_subprocess_run(cmd, *args, **kwargs):
        from types import SimpleNamespace
        order = ["the", "window", "Strict", "Freq", "Project"]
        input_data = kwargs.get("input", "")
        if not input_data and len(args) > 0:
            input_data = args[0]
        words = [w.strip() for w in input_data.splitlines() if w.strip()]
        sorted_w = sorted(words, key=lambda x: (x not in order, order.index(x) if x in order else 0, x.lower()))
        return SimpleNamespace(stdout="\n".join(sorted_w) + "\n")

    monkeypatch.setattr("subprocess.run", mock_subprocess_run)

    pid = db.create_project(title="Strict Freq Project", slug="strict-freq-project")
    sid1 = "20260822140001"

    adapter.save_session(
        session_zid=sid1,
        slug="sess1",
        source_language="en",
        source_raw_text="Sentence 1",
        headers=["Quotation", "WordSource", "DeskSelected", "SentenceSource", "SentenceSourceIndex", "Deck"],
        data_rows=[
            ["kardenwort-window", "kardenwort-window", "1", "Sentence 1", "1", ""],
            ["window", "window", "1", "Sentence 1", "1", ""],
            ["the", "the", "1", "Sentence 1", "1", ""],
            ["superfluous", "superfluous", "1", "Sentence 1", "1", ""],
        ],
    )

    db.link_session_to_project(pid, sid1, order_index=0)

    import configparser
    cfg = configparser.ConfigParser()
    cfg.add_section("languages")
    cfg.set("languages", "en_lemma_index", "data/en/freq.csv")

    freq_dir = tmp_path / "data" / "en"
    freq_dir.mkdir(parents=True, exist_ok=True)
    (freq_dir / "freq.csv").write_text("the\nwindow\nStrict\nFreq\nProject\n", encoding="utf-8")

    synthesized = synthesize_project_materials(
        project_id=pid,
        db=db,
        config=cfg,
        resolved_paths=resolved_paths,
        language="en",
    )

    assert synthesized["ok"] is True
    lemmas = [r[1] for r in synthesized["data_rows"]]
    # Expected order: ranked lemmas (the, window, Strict, Freq, Project), followed by unlisted compound and unknown words at the bottom
    assert lemmas == ["the", "window", "Strict", "Freq", "Project", "kardenwort-window", "superfluous"]


def test_sort_rows_by_frequency_strict_compound_integration():
    import sys
    from pathlib import Path
    import configparser
    from kardenwort_desk import sort_rows_by_frequency, load_config

    _, capabilities, _, _ = load_config(Path(__file__).resolve().parents[1] / 'config.ini')
    kardenwort_ws = Path(capabilities['kardenwort_workspace'])
    kardenwort_script = kardenwort_ws / "src" / "kardenwort" / "core" / "kardenwort.py"
    if not kardenwort_script.exists():
        pytest.skip("Kardenwort workspace not found")

    cfg = configparser.ConfigParser()
    cfg.add_section("languages")
    cfg.set("languages", "en_lemma_index", "data/en/20260717113656-english-word-freq-list-370k.csv")

    resolved_paths = {
        "kardenwort_python": sys.executable,
        "kardenwort_workspace": str(kardenwort_ws),
    }

    headers = ["WordSource", "SentenceSource"]
    data_rows = [
        ["kardenwort-window", "Sentence with kardenwort-window"],
        ["the", "Sentence with the"],
        ["window", "Sentence with window"],
        ["superfluous", "Sentence with superfluous"],
    ]

    sorted_rows = sort_rows_by_frequency(
        data_rows=data_rows,
        headers=headers,
        lang="en",
        config=cfg,
        resolved_paths=resolved_paths,
        role_fields={"lemma": "WordSource"}
    )

    lemmas = [r[0] for r in sorted_rows]
    # 'the' is rank 1, 'window' is rank 680, while 'kardenwort-window' and 'superfluous' are unranked
    assert lemmas[0] == "the"
    assert lemmas[1] == "window"
    assert set(lemmas[2:]) == {"kardenwort-window", "superfluous"}



def test_hierarchical_markdown_headings_and_parallel_translation(temp_project_env, monkeypatch):
    import configparser
    from kardenwort_desk import synthesize_project_materials

    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]
    resolved_paths = temp_project_env["resolved_paths"]

    # Mock translation provider
    def mock_translate_text(text, source, target, config, resolved_paths, provider, zid=None, trace_id=None):
        return f"[{target}] {text}"

    monkeypatch.setattr("kardenwort_desk.translate_text", mock_translate_text)

    cfg = configparser.ConfigParser()
    cfg.add_section("settings")
    cfg.set("settings", "default_target_language", "ru")
    cfg.add_section("pipeline")
    cfg.set("pipeline", "translation_provider", "mock")

    # Construct 3-level tree: Book -> Volume 1 -> Chapter 1 -> Section 1.1
    book_id = db.create_project(title="Faust Complete", slug="faust-complete")
    vol1_id = db.create_project(title="Volume 1", parent_id=book_id, slug="vol1")
    ch1_id = db.create_project(title="Chapter 1", parent_id=vol1_id, slug="ch1")
    sec1_id = db.create_project(title="1 1", parent_id=ch1_id, slug="sec1")  # Numeric title

    sid = "20260822160001"
    adapter.save_session(
        session_zid=sid,
        slug="sec1-sess",
        source_language="de",
        source_raw_text="Habe nun, ach! Philosophie studiert.",
        headers=["Quotation", "WordSource", "DeskSelected", "SentenceSource", "SentenceSourceIndex", "Deck"],
        data_rows=[
            ["Philosophie", "Philosophie", "1", "Habe nun, ach! Philosophie studiert.", "1", ""],
            ["studiert", "studieren", "1", "Habe nun, ach! Philosophie studiert.", "1", ""],
        ],
    )
    db.link_session_to_project(sec1_id, sid, order_index=0)

    synthesized = synthesize_project_materials(
        project_id=book_id,
        db=db,
        config=cfg,
        resolved_paths=resolved_paths,
        language="de",
    )

    assert synthesized["ok"] is True

    # 1. Check hierarchical markdown heading depths (# Faust Complete, ## Volume 1, ### Chapter 1, #### 1 1)
    expected_text = "# Faust Complete\n## Volume 1\n### Chapter 1\n#### 1 1\nHabe nun, ach! Philosophie studiert."
    assert synthesized["source_text"] == expected_text

    # 2. Check sentence translations are aligned
    sents = synthesized["sentences"]
    assert len(sents) == 5
    assert sents[0]["sentence_source"] == "# Faust Complete"
    assert sents[0]["sentence_destination"] == "[ru] # Faust Complete"
    assert sents[1]["sentence_source"] == "## Volume 1"
    assert sents[1]["sentence_destination"] == "[ru] ## Volume 1"
    assert sents[2]["sentence_source"] == "### Chapter 1"
    assert sents[2]["sentence_destination"] == "[ru] ### Chapter 1"
    assert sents[3]["sentence_source"] == "#### 1 1"
    assert sents[3]["sentence_destination"] == "[ru] #### 1 1"
    assert sents[4]["sentence_source"] == "Habe nun, ach! Philosophie studiert."

    # 3. Check heading lemmas are present and numeric '1 1' produced no invalid tokens
    lemmas = [r[1] for r in synthesized["data_rows"]]
    assert "Faust" in lemmas
    assert "Complete" in lemmas
    assert "Volume" in lemmas
    assert "Chapter" in lemmas
    assert "Philosophie" in lemmas
    assert "studieren" in lemmas
    assert "1" not in lemmas


def test_deduplicate_and_represent_different_inflected_forms():
    from kardenwort_desk import deduplicate_rows_by_lemma

    headers = ["Quotation", "WordSource", "WordSourceInflectedForm", "SentenceSourceIndex"]

    # 1. Test multiple English forms merging into single lemma (e.g. 'goes', 'went', 'gone' -> 'go', 'the', 'The' -> 'the')
    en_rows = [
        ["The", "the", "The", "1"],
        ["the", "the", "the", "2"],
        ["goes", "go", "goes", "1"],
        ["went", "go", "went", "2"],
        ["gone", "go", "gone", "3"],
        ["e. g.", "example", "e. g.", "1"],
        ["for example", "example", "for example", "2"],
    ]

    deduped_en = deduplicate_rows_by_lemma(en_rows, headers)
    assert len(deduped_en) == 3  # 'the', 'go', 'example'

    the_row = next(r for r in deduped_en if r[1] == "the")
    assert the_row[2] == "the"  # Lowercase preferred

    go_row = next(r for r in deduped_en if r[1] == "go")
    # All distinct inflected forms are represented
    assert "goes" in go_row[2] and "went" in go_row[2] and "gone" in go_row[2]

    example_row = next(r for r in deduped_en if r[1] == "example")
    assert "e. g." in example_row[2] and "for example" in example_row[2]

    # 2. Test German forms merging into single lemma ('ging', 'geht', 'gegangen' -> 'gehen', 'z. B.' -> 'Beispiel')
    de_rows = [
        ["geht", "gehen", "geht", "1"],
        ["ging", "gehen", "ging", "2"],
        ["gegangen", "gehen", "gegangen", "3"],
        ["z. B.", "Beispiel", "z. B.", "1"],
        ["zum Beispiel", "Beispiel", "zum Beispiel", "2"],
    ]

    deduped_de = deduplicate_rows_by_lemma(de_rows, headers)
    assert len(deduped_de) == 2

    gehen_row = next(r for r in deduped_de if r[1] == "gehen")
    assert "geht" in gehen_row[2] and "ging" in gehen_row[2] and "gegangen" in gehen_row[2]

    beispiel_row = next(r for r in deduped_de if r[1] == "Beispiel")
    assert "z. B." in beispiel_row[2] and "zum Beispiel" in beispiel_row[2]


def test_project_synthesis_and_deck_export_transfers_overview_selections(temp_project_env):
    """
    Verifies that words selected in constituent sessions' Overview tabs (overview_selections)
    as well as sentence tabs are preserved when synthesizing project materials and exporting decks.
    """
    db = temp_project_env["db"]
    adapter = temp_project_env["adapter"]
    resolved_paths = temp_project_env["resolved_paths"]

    # 1. Create a project
    pid = db.create_project(title="Selection Transfer Test", slug="sel-transfer")
    assert pid is not None

    # 2. Create session 1 with word 'haus' marked selected via overview_selections
    s1_zid = "20260928092001"
    adapter.save_session(
        session_zid=s1_zid,
        slug="sess-1",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus ist gross.",
        sentences=[{"sentence_index": 1, "sentence_source": "Das Haus ist gross."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "haus", "selected": 0}],
    )
    # Mark in overview_selections
    adapter.update_word_selection(s1_zid, sentence_idx=0, token_order=0, selected=1)

    # 3. Create session 2 with word 'buch' marked selected directly in words table
    s2_zid = "20260928092002"
    adapter.save_session(
        session_zid=s2_zid,
        slug="sess-2",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Ein neues Buch.",
        sentences=[{"sentence_index": 1, "sentence_source": "Ein neues Buch."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Buch", "lemma": "buch", "selected": 1}],
    )

    # Link both sessions to project
    db.link_session_to_project(pid, s1_zid, order_index=1)
    db.link_session_to_project(pid, s2_zid, order_index=2)

    # 4. Synthesize project materials
    synth = synthesize_project_materials(pid, db=db, resolved_paths=resolved_paths, language="de")
    assert synth["ok"] is True
    headers = synth["headers"]
    sel_idx = headers.index("DeskSelected") if "DeskSelected" in headers else headers.index("selected")
    lem_idx = headers.index("WordSource") if "WordSource" in headers else headers.index("lemma")

    rows_by_lemma = {r[lem_idx].lower(): r for r in synth["data_rows"]}
    assert "haus" in rows_by_lemma
    assert "buch" in rows_by_lemma
    assert rows_by_lemma["haus"][sel_idx] == "1"
    assert rows_by_lemma["buch"][sel_idx] == "1"

    # 5. Export project deck (export_all=False -> only selected words)
    deck_mat = aggregate_project_materials(pid, resolved_paths=resolved_paths, language="de", export_all=False)
    assert deck_mat["ok"] is True
    tsv_lines = Path(deck_mat["tsv_path"]).read_text(encoding="utf-8").strip().splitlines()
    data_lines = [l for l in tsv_lines if not l.startswith("#")]
    tsv_headers = data_lines[0].split("\t")
    tsv_lem_idx = tsv_headers.index("WordSource") if "WordSource" in tsv_headers else tsv_headers.index("lemma")
    deck_lemmas = [l.split("\t")[tsv_lem_idx].lower() for l in data_lines[1:]]
    assert "haus" in deck_lemmas
    assert "buch" in deck_lemmas


def test_synthesize_project_materials_inferred_german_language_and_frequency_sorting(temp_project_env):
    """
    Verify that when language=None, synthesize_project_materials automatically infers
    source_language='de' from constituent German sessions and sorts Tab 1 by German frequency.
    """
    from kardenwort_desk import synthesize_project_materials
    import configparser

    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]
    tmp_path = temp_project_env["tmp_path"]
    resolved_paths = dict(temp_project_env["resolved_paths"])
    resolved_paths["kardenwort_workspace"] = tmp_path

    pid = db.create_project(title="German Inferred Project", slug="german-inferred")
    sid1 = "20260928120001"
    sid2 = "20260928120002"

    adapter.save_session(
        session_zid=sid1,
        slug="sess-de-1",
        source_language="de",
        source_raw_text="Ein Satz",
        headers=["WordSource", "SentenceSourceIndex"],
        data_rows=[
            ["Haus", "1"],
            ["und", "1"],
        ],
    )
    adapter.save_session(
        session_zid=sid2,
        slug="sess-de-2",
        source_language="de",
        source_raw_text="Der Hund",
        headers=["WordSource", "SentenceSourceIndex"],
        data_rows=[
            ["der", "1"],
            ["Hund", "1"],
        ],
    )

    db.link_session_to_project(pid, sid1, order_index=0)
    db.link_session_to_project(pid, sid2, order_index=1)

    cfg = configparser.ConfigParser()
    cfg.add_section("settings")
    # Default language in settings is 'en' to test that session language takes priority
    cfg.set("settings", "default_language", "en")
    cfg.add_section("languages")
    cfg.set("languages", "de_lemma_index", "data/de/freq.csv")

    freq_dir = tmp_path / "data" / "de"
    freq_dir.mkdir(parents=True, exist_ok=True)
    # German frequency rank: der (0), und (1), Haus (2), Hund (3)
    (freq_dir / "freq.csv").write_text("der\nund\nHaus\nHund\nGerman\nInferred\nProject\n", encoding="utf-8")

    synthesized = synthesize_project_materials(
        project_id=pid,
        db=db,
        config=cfg,
        resolved_paths=resolved_paths,
        language=None,
    )

    assert synthesized["ok"] is True
    assert synthesized["source_language"] == "de"
    lemmas = [r[0] for r in synthesized["data_rows"]]
    # 'der' and 'und' must appear at the top in German frequency order
    assert lemmas[0] == "der"
    assert lemmas[1] == "und"


def test_synthesize_project_materials_inferred_english_language_and_frequency_sorting(temp_project_env):
    """
    Verify that when language=None, synthesize_project_materials automatically infers
    source_language='en' from constituent English sessions and sorts Tab 1 by English frequency.
    """
    from kardenwort_desk import synthesize_project_materials
    import configparser

    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]
    tmp_path = temp_project_env["tmp_path"]
    resolved_paths = dict(temp_project_env["resolved_paths"])
    resolved_paths["kardenwort_workspace"] = tmp_path

    pid = db.create_project(title="English Inferred Project", slug="english-inferred")
    sid1 = "20260928130001"

    adapter.save_session(
        session_zid=sid1,
        slug="sess-en-1",
        source_language="en",
        source_raw_text="The quick dog",
        headers=["WordSource", "SentenceSourceIndex"],
        data_rows=[
            ["dog", "1"],
            ["the", "1"],
            ["quick", "1"],
        ],
    )

    db.link_session_to_project(pid, sid1, order_index=0)

    cfg = configparser.ConfigParser()
    cfg.add_section("settings")
    # Default language in settings is 'de' to test that session language takes priority
    cfg.set("settings", "default_language", "de")
    cfg.add_section("languages")
    cfg.set("languages", "en_lemma_index", "data/en/freq.csv")

    freq_dir = tmp_path / "data" / "en"
    freq_dir.mkdir(parents=True, exist_ok=True)
    # English frequency rank: the (0), dog (1), quick (2)
    (freq_dir / "freq.csv").write_text("the\ndog\nquick\nEnglish\nInferred\nProject\n", encoding="utf-8")

    synthesized = synthesize_project_materials(
        project_id=pid,
        db=db,
        config=cfg,
        resolved_paths=resolved_paths,
        language=None,
    )

    assert synthesized["ok"] is True
    assert synthesized["source_language"] == "en"
    lemmas = [r[0] for r in synthesized["data_rows"]]
    assert lemmas[0] == "the"
    assert lemmas[1] == "dog"


def test_synthesize_project_materials_preserves_sentence_local_rows_across_sessions(temp_project_env):
    """
    Verify that synthesize_project_materials retains sentence-local data rows
    across constituent sessions without dropping repeated vocabulary, and that
    total_words accurately reports distinct lemmas.
    """
    from kardenwort_desk import synthesize_project_materials, _run_render_flow_impl
    import json
    import re

    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]
    tmp_path = temp_project_env["tmp_path"]
    resolved_paths = dict(temp_project_env["resolved_paths"])
    resolved_paths["kardenwort_workspace"] = tmp_path
    anki_mapping = tmp_path / "anki_mapping.ini"
    anki_mapping.write_text("", encoding="utf-8")
    resolved_paths["anki_mapping_file"] = anki_mapping

    pid = db.create_project(title="Repeated Words Project", slug="repeat-proj")
    sid1 = "20260929110001"
    sid2 = "20260929110002"

    # Session 1 has 'be' and 'complete'
    adapter.save_session(
        session_zid=sid1,
        slug="sess-repeat-1",
        source_language="en",
        source_raw_text="are complete.",
        headers=["Quotation", "WordSource", "SentenceSourceIndex", "DeskSelected"],
        data_rows=[
            ["are", "be", "1", "1"],
            ["complete", "complete", "1", "1"],
        ],
        sentences=[{
            "session_zid": sid1,
            "sentence_index": 1,
            "sentence_source": "are complete.",
            "sentence_destination": "являются полными.",
        }],
    )

    # Session 2 repeats 'are complete.' and adds 'review'
    adapter.save_session(
        session_zid=sid2,
        slug="sess-repeat-2",
        source_language="en",
        source_raw_text="are complete.\nready for review.",
        headers=["Quotation", "WordSource", "SentenceSourceIndex", "DeskSelected"],
        data_rows=[
            ["are", "be", "1", "1"],
            ["complete", "complete", "1", "1"],
            ["ready", "ready", "2", "1"],
            ["review", "review", "2", "1"],
        ],
        sentences=[
            {
                "session_zid": sid2,
                "sentence_index": 1,
                "sentence_source": "are complete.",
                "sentence_destination": "являются полными.",
            },
            {
                "session_zid": sid2,
                "sentence_index": 2,
                "sentence_source": "ready for review.",
                "sentence_destination": "готовы к рассмотрению.",
            },
        ],
    )

    db.link_session_to_project(pid, sid1, order_index=0)
    db.link_session_to_project(pid, sid2, order_index=1)

    synthesized = synthesize_project_materials(
        project_id=pid,
        db=db,
        resolved_paths=resolved_paths,
        language="en",
    )

    assert synthesized["ok"] is True
    # 4 unique lemmas: be, complete, ready, review (+ project title words 'Repeated', 'Words', 'Project')
    assert synthesized["total_words"] == 7

    # Data rows must contain all 6 constituent session rows + 3 title heading rows
    s_col = synthesized["headers"].index("SentenceSourceIndex")
    w_col = synthesized["headers"].index("WordSource")
    
    rows_by_sent = {}
    for r in synthesized["data_rows"]:
        s_idx = r[s_col]
        rows_by_sent.setdefault(s_idx, []).append(r[w_col])

    # Sentence 1: '# Repeated Words Project' (3 title words)
    assert len(rows_by_sent["1"]) == 3
    # Sentence 2 (from sid1): 'are complete.' (be, complete)
    assert "be" in rows_by_sent["2"]
    assert "complete" in rows_by_sent["2"]
    # Sentence 3 (from sid2 sent 1): 'are complete.' (be, complete preserved, not dropped!)
    assert "be" in rows_by_sent["3"]
    assert "complete" in rows_by_sent["3"]
    # Sentence 4 (from sid2 sent 2): 'ready for review.' (ready, review)
    assert "ready" in rows_by_sent["4"]
    assert "review" in rows_by_sent["4"]

    # Render into container HTML and check cards
    synth_zid = "20260929119999"
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    tsv_path = results_dir / f"{synth_zid}.en.tsv"
    tsv_lines = ["\t".join(synthesized["headers"])] + ["\t".join(r) for r in synthesized["data_rows"]]
    tsv_path.write_text("\n".join(tsv_lines) + "\n", encoding="utf-8")

    adapter.save_session(
        session_zid=synth_zid,
        zid=synth_zid,
        slug="synth-rendered",
        source_language="en",
        source_raw_text=synthesized["source_text"],
        headers=synthesized["headers"],
        data_rows=synthesized["data_rows"],
        sentences=synthesized["sentences"],
    )

    import configparser
    cfg = configparser.ConfigParser()
    cfg.add_section("settings")
    cfg.set("settings", "default_target_language", "ru")
    cfg.add_section("sentences_mode")
    cfg.set("sentences_mode", "enabled", "true")
    cfg.set("sentences_mode", "delivery_mode", "container")
    cfg.set("sentences_mode", "deduplication_scope", "sentence")
    cfg.add_section("storage")
    cfg.set("storage", "sqlite_db_path", str(db.db_path))
    cfg.add_section("languages")
    cfg.set("languages", "en_prompt", "dummy")

    html = _run_render_flow_impl(
        synthesized["source_text"],
        "en",
        synth_zid,
        "multi",
        config=cfg,
        resolved_paths=resolved_paths,
        theme="dark",
        tsv_path=tsv_path,
        spawn_children=False,
    )

    m = re.search(r'id="sentence-cards"[^>]*>(.*?)</script>', html, re.DOTALL)
    assert m is not None
    cards = json.loads(m.group(1).strip())
    # 5 cards: 1 master card + 4 sentence cards
    assert len(cards) == 5

    card_words_by_sent = {c["sentence_idx"]: [w["lemma"] for w in c["words"]] for c in cards if c["sentence_idx"] > 0}
    # Every child card has its words populated!
    assert "be" in card_words_by_sent[2]
    assert "complete" in card_words_by_sent[2]
    assert "be" in card_words_by_sent[3]
    assert "complete" in card_words_by_sent[3]
    assert "ready" in card_words_by_sent[4]
    assert "review" in card_words_by_sent[4]


def test_synthesized_project_session_isolated_from_library_and_linking(temp_project_env):
    """Materialized project snapshots stay excluded from Sessions Library, cache, and project linking."""
    db: KardenwortDB = temp_project_env["db"]
    adapter: SqliteStorageAdapter = temp_project_env["adapter"]

    pid = db.create_project(title="Isolated Book", slug="isolated-book")
    pid2 = db.create_project(title="Target Book", slug="target-book")
    s_normal = "20261202211001"
    s_synth = "20261202211002"
    headers = ["Quotation", "WordSource", "WordDestination", "DeskSelected", "SentenceSource", "SentenceSourceIndex", "Deck"]

    adapter.save_session(
        session_zid=s_normal,
        slug="normal-chapter",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Der Hund schläft.",
        headers=headers,
        data_rows=[["Hund", "Hund", "собака", "1", "Der Hund schläft.", "1", ""]],
    )
    db.link_session_to_project(pid, s_normal, order_index=0)

    adapter.save_session(
        session_zid=s_synth,
        slug="isolated-book",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Das Haus ist alt.",
        headers=headers,
        data_rows=[["Haus", "Haus", "дом", "1", "Das Haus ist alt.", "1", ""]],
        synthesized_project_id=pid,
    )

    synth_meta = db.get_session(s_synth)
    assert synth_meta is not None
    assert synth_meta["synthesized_project_id"] == pid
    assert db.get_session_bundle(s_synth) is not None

    # Excluded from all Sessions Library queries while normal session stays visible
    listed_zids = {s["zid"] for s in db.list_sessions()}
    counted_zids = {s["zid"] for s in db.list_sessions_with_counts()}
    searched_rows, total_count = db.search_sessions()
    searched_zids = {s["zid"] for s in searched_rows}
    assert s_normal in listed_zids and s_synth not in listed_zids
    assert s_normal in counted_zids and s_synth not in counted_zids
    assert s_normal in searched_zids and s_synth not in searched_zids
    assert total_count == 1

    by_query_rows, by_query_total = db.search_sessions(query=s_synth)
    assert by_query_rows == [] and by_query_total == 0
    unassigned_rows, unassigned_total = db.search_sessions(assigned="unassigned")
    assert all(s["zid"] != s_synth for s in unassigned_rows) and unassigned_total == 0

    # Excluded from lookup cache reuse
    assert adapter.get_cached_session(
        "isolated-book", "de", 3600,
        source_raw_text="Das Haus ist alt.", target_language="ru", text_mode="multi",
    ) is None
    assert adapter.get_cached_session(
        "isolated-book", "de", 3600,
        source_raw_text="", target_language="ru", text_mode="multi",
    ) is None

    # Subsequent Desk edit saves without explicit synthesized_project_id must preserve marker
    adapter.save_session(
        session_zid=s_synth,
        slug="isolated-book",
        source_language="de",
        target_language="ru",
        text_mode="multi",
        source_raw_text="Das Haus ist alt.",
        headers=headers,
        data_rows=[["Haus", "Haus", "дом-edited", "1", "Das Haus ist alt.", "1", ""]],
    )
    assert db.get_session(s_synth)["synthesized_project_id"] == pid
    assert s_synth not in {s["zid"] for s in db.list_sessions()}

    # Explicit single and batch linking must fail cleanly and atomically
    with pytest.raises(QuerySecurityError):
        db.link_session_to_project(pid, s_synth)
    assert all(s["session_zid"] != s_synth for s in db.get_project_sessions(pid))

    with pytest.raises(QuerySecurityError):
        db.link_sessions_batch(pid2, session_zids=[s_normal, s_synth])
    assert db.get_project_sessions(pid2) == []

    # Filter-based linking and batch soft-delete must ignore synthesized snapshots
    linked_de = db.link_sessions_batch(pid2, language="de")
    assert linked_de == 1
    assert [s["session_zid"] for s in db.get_project_sessions(pid2)] == [s_normal]

    deleted_de = db.soft_delete_sessions_batch(language="de")
    assert deleted_de == 1
    assert db.get_session(s_normal) is None
    assert db.get_session(s_synth) is not None






