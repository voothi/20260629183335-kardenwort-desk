"""Phase 1 reproduction tests for Task 1.3: enrichment, provenance, WordFill, lemma loops, blank lines, and transport."""
import configparser
import json
import threading
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import kardenwort_desk as desk
import kardenwort_enrichment as enrichment
import kardenwort_progressive_completion as progressive
import kardenwort_reword as reword
from kardenwort_db import KardenwortDB
from tests.controller_test_support import owned_configuration
from tests.enrichment_test_support import enrichment_engine


ENRICH_HEADERS = [
    "TokenOrder",
    "Quotation",
    "WordSource",
    "WordDestination",
    "WordSourceIPA",
    "WordSourceMorphologyAI",
    "SentenceSourceIndex",
    "SentenceSource",
    "SentenceDestination",
    "DeskSelected",
]


def _build_sqlite_env(tmp_path: Path, wordfill_enabled: bool = False):
    config, paths, _ = owned_configuration(tmp_path, "", "sqlite")
    mapping_file = tmp_path / "mapping.ini"
    mapping_file.write_text(
        "[fields]\n"
        + "\n".join(ENRICH_HEADERS)
        + "\n[desk_columns]\n"
        "WordSource=lemma\n"
        "WordDestination=word_translation\n"
        "WordSourceIPA=ipa\n"
        "WordSourceMorphologyAI=morphology\n"
        "SentenceSourceIndex=sentence_index\n"
        "SentenceSource=sentence\n"
        "SentenceDestination=sentence_destination\n"
        "DeskSelected=selected\n"
        "[desk_editable]\n"
        "editable_columns=WordDestination\n",
        encoding="utf-8",
    )
    config.read_dict({
        "settings": {
            "default_language": "de",
            "default_target_language": "ru",
            "anki_mapping_file": str(mapping_file),
        },
        "triggers": {
            "run_text_translation": "auto",
            "run_lemma_base_translation": "auto",
            "run_lemma_enrichment": "auto",
        },
        "pipeline": {
            "lemma_base_provider": "google",
            "text_base_provider": "google",
            "progressive_text_translation": "false",
        },
        "languages": {
            "de_prompt": "de_default",
        },
        "classification": {"enabled": "false"},
        "wordfill": {
            "enabled": "true" if wordfill_enabled else "false",
            "scan_match_language": "true",
            "target_quality": "any",
        },
        "environment": {"kardenwort_workspace": str(tmp_path)},
    })
    paths["anki_mapping_file"] = mapping_file
    paths["kardenwort_workspace"] = tmp_path
    adapter = desk.SqliteStorageAdapter(config, paths)
    return config, paths, adapter


def test_stage3_sqlite_enrichment_populates_missing_ipa_and_morphology_when_destination_filled(tmp_path):
    """Stage 3 SQLite enrichment must still enrich rows missing IPA/morphology when WordDestination is already filled."""
    rows = [["0", "Haus", "Haus", "дом", "", "", "1", "Haus.", "Дом.", "0"]]
    roles = {
        "lemma": "WordSource",
        "word_translation": "WordDestination",
        "ipa": "WordSourceIPA",
        "morphology": "WordSourceMorphologyAI",
        "sentence_index": "SentenceSourceIndex",
    }
    selection = reword.RewordSelection(((1, 0),), (0,), (), ())
    filtered = enrichment.eligible_selection(rows, ENRICH_HEADERS, selection, roles, prompt="de_default", reprocess=False)
    assert filtered.rows == (0,)

    config, paths, adapter = _build_sqlite_env(tmp_path)
    zid = "20261128161201"
    adapter.save_session(
        session_zid=zid,
        slug="stage3-ipa-morph",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus.",
        headers=ENRICH_HEADERS,
        data_rows=rows,
        sentences=[{"sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": "Дом."}],
        zid=zid,
    )

    dispatched = []

    def provider(req_rows):
        dispatched.extend(item["WordSource"] for item in req_rows)
        return [
            {
                "row_id": item["row_id"],
                "WordDestination": "дом",
                "WordSourceIPA": "/haʊs/",
                "WordSourceMorphologyAI": "Subst. n.",
            }
            for item in req_rows
        ]

    if not config.has_section("services"):
        config.add_section("services")
    with enrichment_engine(config, provider) as server:
        server.release.set()
        args = Namespace(zid=zid, language="de", target_lang="ru", prompt="de_default", reprocess=False)
        tsv_stub = paths["results_dir"] / f"{zid}-stage3-ipa-morph.de.tsv"
        result = desk._progressive_worker_stage_enrichment(
            tsv_stub, args, config, paths, [list(rows[0])], ENRICH_HEADERS, roles, stage_name="enrichment"
        )
        assert getattr(result, "error", None) is None

    assert dispatched == ["Haus"]
    words = adapter.db.get_words_by_session(zid)
    assert words[0]["ipa"] == "/haʊs/"
    assert words[0]["morphology"] == "Subst. n."


def test_progressive_sqlite_planners_preserve_per_chunk_failover_provenance():
    """SQLite progressive planners must retain each ProvenanceString's exact failover provenance."""
    data_rows = [
        ["0", "Haus", "Haus", "", "1"],
        ["1", "Baum", "Baum", "", "1"],
    ]
    occurrence_keys = [(1, 0), (1, 1)]
    lemma_translations = {
        "Haus": desk.ProvenanceString("дом", provenance="live:deepl"),
        "Baum": desk.ProvenanceString("дерево", provenance="live:google"),
    }

    patches, updates = desk._plan_cli_lemma_chunk_updates(
        data_rows,
        col_lemma=2,
        col_word_dest=3,
        eligible_rows={0, 1},
        occurrence_keys=occurrence_keys,
        lemma_translations=lemma_translations,
        fast_prov="live:google",
    )
    assert [u["updates"]["word_provenance"] for u in updates] == ["live:deepl", "live:google"]

    row_provs = {}
    occ_provs = {}
    rows_copy = [list(r) for r in data_rows]
    desk._apply_cli_lemma_chunk_patches(
        rows_copy,
        col_word_dest=3,
        patches=patches,
        fast_prov="live:google",
        row_provenances=row_provs,
        occurrence_provenances=occ_provs,
        occurrence_keys=occurrence_keys,
    )
    assert occ_provs[("1", "0")] == "live:deepl"
    assert occ_provs[("1", "1")] == "live:google"

    # Also verify pure planner in kardenwort_progressive_completion
    prog_patches, prog_updates = progressive.plan_chunk_word_updates(
        data_rows,
        col_lemma=2,
        col_word_dest=3,
        occurrence_keys=occurrence_keys,
        chunk_trans=lemma_translations,
        chunk_prov="live:google",
        is_sqlite=True,
    )
    assert [u["updates"]["word_provenance"] for u in prog_updates] == ["live:deepl", "live:google"]

    prog_rows = [list(r) for r in data_rows]
    prog_row_provs = {}
    prog_occ_provs = {}
    progressive.apply_committed_chunk_patches(
        prog_rows,
        prog_patches,
        col_word_dest=3,
        col_token_order=0,
        chunk_prov="live:google",
        sess_row_provs=prog_row_provs,
        occurrence_provs=prog_occ_provs,
    )
    assert prog_occ_provs[("1", "0")] == "live:deepl"
    assert prog_occ_provs[("1", "1")] == "live:google"


def test_wordfill_target_language_isolation_and_unfinished_cell_healing(tmp_path):
    """WordFill must scope by target_language across callers and heal [FAILED]/HTTP 429/skeleton cells."""
    config, paths, adapter = _build_sqlite_env(tmp_path, wordfill_enabled=True)

    wf_cfg = desk.resolve_wordfill_config(config, paths)
    assert wf_cfg.get("target_language") == "ru"

    # Seed historical de->en session only (must NOT leak into a de->ru session)
    adapter.save_session(
        session_zid="20261128161210",
        slug="hist-en",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text="Haus.",
        sentences=[{"sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": "House."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "house"}],
        zid="20261128161210",
    )

    # Create target de->ru session with empty destination
    zid_ru = "20261128161211"
    ru_rows = [["0", "Haus", "Haus", "", "", "", "1", "Haus.", "", "0"]]
    adapter.save_session(
        session_zid=zid_ru,
        slug="curr-ru",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus.",
        headers=ENRICH_HEADERS,
        data_rows=ru_rows,
        sentences=[{"sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": ""}],
        zid=zid_ru,
    )

    roles = {
        "lemma": "WordSource",
        "word_translation": "WordDestination",
        "ipa": "WordSourceIPA",
        "morphology": "WordSourceMorphologyAI",
        "sentence_index": "SentenceSourceIndex",
    }
    tsv_stub = paths["results_dir"] / f"{zid_ru}-curr-ru.de.tsv"
    desk._run_cli_progressive_wordfill(
        tsv_stub, config, paths, adapter, zid_ru, True,
        ru_rows, ENRICH_HEADERS, roles, [(1, 0)],
        col_lemma=2, col_word_dest=3, col_token_order=0,
        lang="de", row_provenances={}, occurrence_provenances={},
    )
    assert ru_rows[0][3] == ""

    # apply_wordfill_to_rows must overwrite unfinished markers ([FAILED], HTTP 429, skeleton-loader, [Translation Error])
    dirty_rows = [
        ["Haus", "[FAILED]"],
        ["Haus", "HTTP 429 Too Many Requests"],
        ["Haus", "[Translation Error: timeout]"],
        ["Haus", '<span class="skeleton-loader"></span>'],
        ["Haus", "существующий"],
    ]
    desk.apply_wordfill_to_rows(dirty_rows, ["WordSource", "WordDestination"], {"WordDestination": "дом"})
    assert [row[1] for row in dirty_rows] == ["дом", "дом", "дом", "дом", "существующий"]


def test_lookup_lemma_loop_heals_unfinished_cells_and_scopes_wordfill_target_language(tmp_path, monkeypatch):
    """run_lookup_flow must scope WordFill by target_language and heal [FAILED]/HTTP 429 in its lemma loop (15153)."""
    config, paths, adapter = _build_sqlite_env(tmp_path, wordfill_enabled=True)
    # Historical de->en entry must not leak into a de->ru lookup
    adapter.save_session(
        session_zid="20261128161215",
        slug="hist-lookup-en",
        source_language="de",
        target_language="en",
        text_mode="single",
        source_raw_text="Haus.",
        sentences=[{"sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": "House."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "house"}],
        zid="20261128161215",
    )

    zid = "20261128161216"
    rows = [
        ["0", "Haus", "Haus", "[FAILED]", "", "", "1", "Haus. Baum.", "", "0"],
        ["1", "Baum", "Baum", "HTTP 429 Too Many Requests", "", "", "1", "Haus. Baum.", "", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug="lookup-heal",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus. Baum.",
        headers=ENRICH_HEADERS,
        data_rows=rows,
        sentences=[{"sentence_index": 1, "sentence_source": "Haus. Baum.", "sentence_destination": ""}],
        zid=zid,
    )
    # Restore sanitized rows normally clears failures, so also simulate pre-sanitized failed cells coming from TSV/load_tsv_rows
    monkeypatch.setattr(adapter, "load_tsv_rows", lambda *_a, **_kw: ([], list(ENRICH_HEADERS), [list(r) for r in rows]))
    monkeypatch.setattr(desk, "get_storage_adapter", lambda *a, **kw: adapter)
    monkeypatch.setattr(desk, "prepare_lookup_tsv", lambda *a, **kw: str(zid))
    monkeypatch.setattr(desk, "translate_source_text", lambda *a, **kw: desk.ProvenanceDict({0: "Дом. Дерево."}, provenance="live:google"))

    translated_lemmas = []

    def fake_translate_lemmas(lemmas, *a, **kw):
        translated_lemmas.extend(lemmas)
        return {"Haus": "дом", "Baum": "дерево"}

    monkeypatch.setattr(desk, "translate_lemmas_fast_path", fake_translate_lemmas)

    goldendict = {"lookup_ttl_seconds": 0, "run_intellifiller": False}
    _c, out_headers, out_rows, _sent = desk.run_lookup_flow(
        "Haus. Baum.", "de", "ru", "html", config, paths, goldendict, zid,
        text_mode="single", no_checksum_lookup=True,
    )
    assert set(translated_lemmas) == {"Haus", "Baum"}
    dest_idx = out_headers.index("WordDestination")
    assert [row[dest_idx] for row in out_rows] == ["дом", "дерево"]


def test_monolithic_render_lemma_loop_heals_failed_cells(tmp_path, monkeypatch):
    """Monolithic render fast-path lemma loop (13106) must collect and heal [FAILED]/HTTP 429 cells."""
    config, paths, adapter = _build_sqlite_env(tmp_path, wordfill_enabled=False)
    config.set("rendering", "display_mode", "monolithic")
    config.set("triggers", "run_text_translation", "manual")
    config.set("triggers", "run_lemma_base_translation", "auto")
    config.set("triggers", "run_lemma_enrichment", "manual")
    config.set("pipeline", "lemma_base_provider", "google")

    zid = "20261128161217"
    rows = [
        ["0", "Haus", "Haus", "[FAILED]", "", "", "1", "Haus. Baum.", "Дом. Дерево.", "0"],
        ["1", "Baum", "Baum", "HTTP 429 Too Many Requests", "", "", "1", "Haus. Baum.", "Дом. Дерево.", "0"],
    ]
    preloaded = {
        "session_zid": zid,
        "slug": "mono-heal",
        "headers": list(ENRICH_HEADERS),
        "data_rows": [list(r) for r in rows],
        "comments": [],
        "sentences": [{"sentence_index": 1, "sentence_source": "Haus. Baum.", "sentence_destination": "Дом. Дерево."}],
        "words": [
            {"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "[FAILED]"},
            {"sentence_index": 1, "token_order": 1, "quotation": "Baum", "lemma": "Baum", "word_destination": "HTTP 429 Too Many Requests"},
        ],
    }
    captured_lemmas = []

    def fake_translate_lemmas(lemmas, *a, **kw):
        captured_lemmas.extend(lemmas)
        return desk.ProvenanceDict({"Haus": "дом", "Baum": "дерево"}, provenance="live:google")

    monkeypatch.setattr(desk, "translate_lemmas_fast_path", fake_translate_lemmas)
    desk._run_render_flow_impl(
        "Haus. Baum.", "de", zid, "single", config, paths,
        preloaded_bundle=preloaded, spawn_children=False,
    )
    assert set(captured_lemmas) == {"Haus", "Baum"}
    words = sorted(adapter.db.get_words_by_session(zid), key=lambda w: w["token_order"])
    assert [w["word_destination"] for w in words] == ["дом", "дерево"]


def test_progressive_intellifiller_lemma_loop_heals_failed_cells_and_finds_morphology_ai(tmp_path, monkeypatch):
    """Progressive intellifiller lemma loop must check WordSourceMorphologyAI and heal [FAILED]/HTTP 429 cells."""
    config, paths, adapter = _build_sqlite_env(tmp_path, wordfill_enabled=False)
    config.set("triggers", "run_text_translation", "manual")
    config.set("triggers", "run_lemma_base_translation", "auto")
    config.set("pipeline", "lemma_base_provider", "intellifiller")

    zid = "20261128161220"
    rows = [
        ["0", "Haus", "Haus", "[FAILED]", "/haʊs/", "Subst.", "1", "Haus. Baum.", "Дом. Дерево.", "0"],
        ["1", "Baum", "Baum", "HTTP 429 Too Many Requests", "/baʊm/", "", "1", "Haus. Baum.", "Дом. Дерево.", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug="morph-ai-heal",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus. Baum.",
        headers=ENRICH_HEADERS,
        data_rows=rows,
        sentences=[{"sentence_index": 1, "sentence_source": "Haus. Baum.", "sentence_destination": "Дом. Дерево."}],
        zid=zid,
    )

    captured = {}

    def fake_stage_enrichment(tsv_path, args, cfg, rp, data_rows, headers, role_fields, stage_name="enrichment", selected_rows=None):
        captured["selected_rows"] = list(selected_rows or [])
        return desk.StageTranslationResult(data_rows, None, None)

    monkeypatch.setattr(desk, "_progressive_worker_stage_enrichment", fake_stage_enrichment)
    # Intentionally omit 'morphology' from role_fields so the default fallback column name is exercised!
    roles_without_morph = {
        "lemma": "WordSource",
        "word_translation": "WordDestination",
        "ipa": "WordSourceIPA",
        "sentence_index": "SentenceSourceIndex",
        "sentence_destination": "SentenceDestination",
    }
    args = Namespace(zid=zid, language="de", target_lang="ru", prompt="de_default", provider="intellifiller", text_mode="single")
    tsv_stub = paths["results_dir"] / f"{zid}-morph-ai-heal.de.tsv"
    desk._progressive_worker_stage_translation_impl(
        tsv_stub, args, config, paths, [list(r) for r in rows], ENRICH_HEADERS, roles_without_morph, zid
    )
    assert captured.get("selected_rows") == [0, 1]


def test_blank_line_sentence_mapping_avoids_collision_and_lookup_persists_multiline(tmp_path, monkeypatch):
    """Blank-line sentence translation persistence must not collide on compact keys and must map multiline lookup cleanly."""
    config, paths, adapter = _build_sqlite_env(tmp_path, wordfill_enabled=False)
    config.set("triggers", "run_text_translation", "auto")
    config.set("triggers", "run_lemma_base_translation", "manual")

    text = "Alpha.\n\nBeta.\n\nGamma."
    zid = "20261128161230"
    rows = [
        ["0", "Alpha", "Alpha", "альфа", "", "", "1", "Alpha.", "", "0"],
        ["1", "Beta", "Beta", "бета", "", "", "2", "Beta.", "", "0"],
        ["2", "Gamma", "Gamma", "гамма", "", "", "3", "Gamma.", "", "0"],
    ]
    adapter.save_session(
        session_zid=zid,
        slug="blank-lines",
        source_language="de",
        target_language="ru",
        text_mode="multiline",
        source_raw_text=text,
        headers=ENRICH_HEADERS,
        data_rows=rows,
        sentences=[
            {"sentence_index": 1, "sentence_source": "Alpha.", "sentence_destination": ""},
            {"sentence_index": 2, "sentence_source": "Beta.", "sentence_destination": ""},
            {"sentence_index": 3, "sentence_source": "Gamma.", "sentence_destination": ""},
        ],
        zid=zid,
    )

    # Case A: Compact keys {0, 1, 2} on text with blank lines ("Alpha.\n\nBeta.\n\nGamma.")
    def fake_translate_compact(*args, **kwargs):
        return desk.ProvenanceDict({0: "Альфа.", 1: "Бета.", 2: "Гамма."}, provenance="live:google")

    monkeypatch.setattr(desk, "translate_source_text", fake_translate_compact)
    roles = {
        "lemma": "WordSource",
        "word_translation": "WordDestination",
        "sentence_index": "SentenceSourceIndex",
        "sentence_destination": "SentenceDestination",
    }
    args = Namespace(zid=zid, language="de", target_lang="ru", prompt="de_default", text_mode="multiline")
    tsv_stub = paths["results_dir"] / f"{zid}-blank-lines.de.tsv"
    res = desk._progressive_worker_stage_translation_impl(
        tsv_stub, args, config, paths, [list(r) for r in rows], ENRICH_HEADERS, roles, zid
    )
    assert res.error is None
    sents = sorted(adapter.db.get_sentences_by_session(zid), key=lambda s: s["sentence_index"])
    assert [s["sentence_destination"] for s in sents] == ["Альфа.", "Бета.", "Гамма."]

    # Case B: Lookup persistence with absolute line keys {0, 2, 4} on blank-line multiline text
    zid_lookup = "20261128161231"
    adapter.save_session(
        session_zid=zid_lookup,
        slug="lookup-blank-lines",
        source_language="de",
        target_language="ru",
        text_mode="multiline",
        source_raw_text=text,
        headers=ENRICH_HEADERS,
        data_rows=[list(r) for r in rows],
        sentences=[
            {"sentence_index": 1, "sentence_source": "Alpha.", "sentence_destination": ""},
            {"sentence_index": 2, "sentence_source": "Beta.", "sentence_destination": ""},
            {"sentence_index": 3, "sentence_source": "Gamma.", "sentence_destination": ""},
        ],
        zid=zid_lookup,
    )
    monkeypatch.setattr(
        desk,
        "translate_source_text",
        lambda *a, **kw: desk.ProvenanceDict({0: "Альфа.", 2: "Бета.", 4: "Гамма."}, provenance="live:google"),
    )
    monkeypatch.setattr(desk, "prepare_lookup_tsv", lambda *a, **kw: str(zid_lookup))
    monkeypatch.setattr(desk, "translate_lemmas_fast_path", lambda lemmas, *a, **kw: {lem: f"tr:{lem}" for lem in lemmas})

    goldendict = {"lookup_ttl_seconds": 0, "run_intellifiller": False}
    desk.run_lookup_flow(
        text, "de", "ru", "html", config, paths, goldendict, zid_lookup,
        text_mode="multiline", no_checksum_lookup=True,
    )
    lookup_sents = sorted(adapter.db.get_sentences_by_session(zid_lookup), key=lambda s: s["sentence_index"])
    assert [s["sentence_destination"] for s in lookup_sents] == ["Альфа.", "Бета.", "Гамма."]

    # Case C: Mixed/ambiguous blank-line key space must fail fast with ValueError
    with pytest.raises(ValueError):
        desk._resolve_sentence_translation_indices(text, "multiline", {0: "Альфа.", 1: "Бета.", 4: "Гамма."})


def test_run_progressive_worker_async_uses_single_loopback_transport_without_urlopen_introspection(tmp_path, monkeypatch):
    """run_progressive_worker_async must use one loopback HTTP transport regardless of urllib.request.urlopen patching."""
    received = []

    class EnqueueHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
            received.append({
                "path": self.path,
                "token": self.headers.get("X-API-Token"),
                "body": json.loads(raw_body.decode("utf-8")),
            })
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"queued"}')

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), EnqueueHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        cfg = configparser.ConfigParser()
        cfg.read_dict({
            "server": {"controller_port": str(port), "api_key": "loopback-secret"},
            "storage": {"backend": "sqlite"},
        })
        resolved_paths = {"config": cfg, "sqlite_db_path": tmp_path / "kardenwort.db", "storage_backend": "sqlite"}
        tsv_path = tmp_path / "20261128161240-transport.de.tsv"
        tsv_path.write_text("Quotation\tWordSource\tWordDestination\n", encoding="utf-8")

        def forbidden_urlopen(*args, **kwargs):
            raise AssertionError("run_progressive_worker_async must not branch onto urllib.request.urlopen")

        monkeypatch.setattr("urllib.request.urlopen", forbidden_urlopen)

        ok = desk.run_progressive_worker_async(
            tsv_path=str(tsv_path),
            language="de",
            target_lang="ru",
            prompt_name="de_default",
            lemmas_provider="google",
            word_translations_empty="True",
            resolved_paths=resolved_paths,
            config=cfg,
        )
        assert ok is True
        assert len(received) == 1
        assert received[0]["path"] == "/session/progressive/enqueue"
        assert received[0]["token"] == "loopback-secret"
        assert received[0]["body"]["session_zid"] == "20261128161240"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
