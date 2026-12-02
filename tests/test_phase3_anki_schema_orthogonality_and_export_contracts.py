"""Phase 3 contracts: 92-column Anki schema parity, orthogonal column mapping, and Line-1 Anki TSV exports."""

import configparser
import csv
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import kardenwort_controller as ctrl
import kardenwort_desk as desk
from kardenwort_db import KardenwortDB
from tests.test_release_audit_regressions import audit_page  # noqa: F401


REPO_ROOT = Path(__file__).resolve().parents[1]


def _minimal_config(tmp_path, *, backend="tsv", mapping_path=None, batch_size=25):
    cfg = configparser.ConfigParser()
    cfg.read_dict(
        {
            "settings": {
                "default_language": "de",
                "default_target_language": "ru",
                "anki_mapping_file": str(mapping_path) if mapping_path else str(tmp_path / "missing-anki-mapping.ini"),
                "favorites_output_dir": str(tmp_path / "favorites"),
                "results_dir": str(tmp_path / "results"),
                "save_to_favorites_on_export": "true",
                "send_to_anki_after_export": "false",
                "intellifiller_batch_size": str(batch_size),
            },
            "storage": {"backend": backend},
            "services": {"intellifiller_server_url": "http://127.0.0.1:59999/enrich"},
            "languages": {"de_prompt": "default_prompt"},
            "timeouts": {"intellifiller_timeout": "30"},
            "server": {"update_delivery": "desktop_file"},
        }
    )
    return cfg


def _minimal_paths(tmp_path, *, mapping_path=None):
    db_file = tmp_path / "data" / "kardenwort.db"
    results_dir = tmp_path / "results"
    fav_dir = tmp_path / "favorites"
    results_dir.mkdir(parents=True, exist_ok=True)
    fav_dir.mkdir(parents=True, exist_ok=True)
    return {
        "kardenwort_workspace": tmp_path,
        "sqlite_db_path": db_file,
        "db_path": db_file,
        "results_dir": results_dir,
        "favorites_output_dir": fav_dir,
        "migrations_dir": REPO_ROOT / "schemas" / "migrations",
        "anki_mapping_file": mapping_path if mapping_path else (tmp_path / "missing-anki-mapping.ini"),
    }


def _write_custom_mapping(path: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                "[fields]",
                "CustomQuot",
                "CustomLemma",
                "CustomInflected",
                "CustomInflected2",
                "CustomTrans",
                "CustomIPA",
                "CustomMorph",
                "CustomPOS",
                "CustomGender",
                "CustomSentSrc",
                "CustomSentDest",
                "CustomSentDest2",
                "CustomSentIdx",
                "CustomTokenOrder",
                "CustomSelected",
                "",
                "[fields_mapping.word]",
                "CustomSentIdx=sentence_index",
                "",
                "[fields_mapping.sentence]",
                "CustomSentSrc=source_sentence",
                "CustomSentDest=destination_sentence",
                "",
                "[desk_columns]",
                "CustomQuot=quotation",
                "CustomLemma=lemma",
                "CustomInflected=inflected",
                "CustomInflected2=inflected2",
                "CustomTrans=word_translation",
                "CustomIPA=ipa",
                "CustomMorph=morphology",
                "CustomPOS=pos",
                "CustomGender=gender",
                "CustomSentSrc=sentence_source",
                "CustomSentDest=sentence_destination",
                "CustomSentDest2=sentence_destination2",
                "CustomSentIdx=sentence_index",
                "CustomTokenOrder=token_order",
                "CustomSelected=selected",
                "",
                "[desk_editable]",
                "editable_columns=CustomLemma,CustomTrans,CustomInflected,CustomSelected",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_canonical_anki_92_headers_parity_with_anki_mapping_ini():
    """Single-source CANONICAL_ANKI_92_HEADERS must match repo anki-mapping.ini [fields] (92 cols)."""
    mapping = desk.load_anki_mapping(REPO_ROOT / "anki-mapping.ini")
    actual_fields = list(mapping["fields"].keys())

    assert len(actual_fields) == 92
    assert list(desk.CANONICAL_ANKI_92_HEADERS) == actual_fields
    assert desk.CANONICAL_ANKI_92_HEADERS[-2:] == ("WordSourcePOS", "WordSourceGender")


def test_all_three_fallback_anki_headers_preserve_92_columns(tmp_path):
    """When anki-mapping.ini is absent, all 3 fallback paths emit all 92 columns incl. POS and Gender."""
    paths = _minimal_paths(tmp_path)
    cfg = _minimal_config(tmp_path, backend="sqlite")
    db = KardenwortDB(db_path=paths["sqlite_db_path"], migrations_dir=paths["migrations_dir"], resolved_paths=paths)
    db.run_migrations()
    adapter = desk.SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=paths["sqlite_db_path"])

    expected_tail = ["ClassificationOxford", "ClassificationGoethe", "WordSourcePOS", "WordSourceGender"]

    # 1. SqliteStorageAdapter.restore_session fallback
    zid = "20261202100001"
    adapter.save_session(
        session_zid=zid,
        slug="fallback-parity",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Das Haus.",
        sentences=[{"sentence_index": 1, "sentence_source": "Das Haus."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "selected": 1}],
    )
    restored = adapter.restore_session(zid)
    assert restored["headers"][:92][-4:] == expected_tail
    assert "WordSourcePOS" in restored["headers"]
    assert "WordSourceGender" in restored["headers"]

    # 2. aggregate_project_materials fallback (0-session empty project)
    empty_pid = db.create_project(title="Empty Fallback Project", slug="empty-fallback")
    agg = desk.aggregate_project_materials(project_id=empty_pid, config=cfg, resolved_paths=paths, language="de")
    agg_lines = Path(agg["tsv_path"]).read_text(encoding="utf-8").splitlines()
    assert not agg_lines[0].startswith("#")
    agg_headers = agg_lines[0].split("\t")
    assert len(agg_headers) == 92
    assert agg_headers[-4:] == expected_tail

    # 3. synthesize_project_materials fallback (0-session empty project)
    synth = desk.synthesize_project_materials(project_id=empty_pid, db=db, config=cfg, resolved_paths=paths, language="de")
    assert len(synth["headers"]) == 92
    assert synth["headers"][-4:] == expected_tail


def test_controller_enrichment_queue_sqlite_uses_configured_custom_lemma_field(tmp_path):
    """EnrichmentQueue._execute_enrich_lemma must use configured lemma role field instead of 'WordSource'."""
    mapping_path = _write_custom_mapping(tmp_path / "anki-mapping.ini")
    paths = _minimal_paths(tmp_path, mapping_path=mapping_path)
    cfg = _minimal_config(tmp_path, backend="sqlite", mapping_path=mapping_path)
    eq = ctrl.EnrichmentQueue(config=cfg, resolved_paths=paths, max_workers=1)

    captured = {}

    def fake_query(**kwargs):
        captured["rows"] = kwargs["rows"]
        return {
            "status": "success",
            "enriched_rows": [
                {
                    "row_id": 0,
                    "CustomTrans": "дом",
                    "CustomIPA": "/haʊ̯s/",
                    "CustomMorph": "das Haus",
                    "CustomPOS": "NOUN",
                    "CustomGender": "n",
                }
            ],
        }

    try:
        with patch.object(ctrl, "query_intellifiller_server", side_effect=fake_query):
            result = eq._execute_enrich_lemma("Haus", language="de", prompt_name="test_prompt", zid="20261202100002")
    finally:
        eq.shutdown(wait=True)

    assert captured["rows"] == [{"row_id": 0, "CustomLemma": "Haus"}]
    assert "WordSource" not in captured["rows"][0]
    assert result["CustomTrans"] == "дом"
    assert result["CustomGender"] == "n"


def test_controller_enrichment_queue_legacy_http_and_tsv_use_configured_custom_fields(tmp_path):
    """EnrichmentQueue._execute_legacy_enrich_lemma must honor custom role columns in HTTP & ephemeral TSV."""
    mapping_path = _write_custom_mapping(tmp_path / "anki-mapping.ini")
    paths = _minimal_paths(tmp_path, mapping_path=mapping_path)
    cfg = _minimal_config(tmp_path, backend="tsv", mapping_path=mapping_path)
    eq = ctrl.EnrichmentQueue(config=cfg, resolved_paths=paths, max_workers=1)

    captured_http = {}
    captured_tsv_headers = []

    def fake_http_query(**kwargs):
        captured_http["rows"] = kwargs["rows"]
        return {
            "status": "success",
            "enriched_rows": [
                {
                    "row_id": 0,
                    "CustomTrans": "дерево",
                    "CustomIPA": "/baʊ̯m/",
                    "CustomMorph": "der Baum",
                    "CustomPOS": "NOUN",
                    "CustomGender": "m",
                }
            ],
        }

    def fake_headless(**kwargs):
        tsv_path = Path(kwargs["tsv_path"])
        comments, headers, rows = desk.load_tsv_rows(tsv_path)
        captured_tsv_headers.extend(headers)
        idx_map = {h: i for i, h in enumerate(headers)}
        row = list(rows[0])
        row[idx_map["CustomTrans"]] = "книга"
        row[idx_map["CustomIPA"]] = "/buːx/"
        row[idx_map["CustomMorph"]] = "das Buch"
        row[idx_map["CustomPOS"]] = "NOUN"
        row[idx_map["CustomGender"]] = "n"
        desk.save_tsv_rows_safely(tsv_path, comments, headers, [row])
        return True

    try:
        with patch.object(ctrl, "query_intellifiller_server", side_effect=fake_http_query):
            http_res = eq._execute_legacy_enrich_lemma("Baum", language="de", zid="20261202100003")

        with patch.object(ctrl, "query_intellifiller_server", side_effect=RuntimeError("http down")), patch.object(
            ctrl, "run_headless_intellifiller", side_effect=fake_headless
        ):
            tsv_res = eq._execute_legacy_enrich_lemma("Buch", language="de", zid="20261202100004")
    finally:
        eq.shutdown(wait=True)

    http_keys = set(captured_http["rows"][0].keys())
    assert {"row_id", "CustomLemma", "CustomTrans", "CustomIPA", "CustomMorph", "CustomPOS", "CustomGender"} <= http_keys
    assert "WordSource" not in http_keys
    assert "WordDestination" not in http_keys
    assert http_res == {
        "CustomTrans": "дерево",
        "CustomIPA": "/baʊ̯m/",
        "CustomMorph": "der Baum",
        "CustomPOS": "NOUN",
        "CustomGender": "m",
    }

    assert captured_tsv_headers == ["CustomLemma", "CustomTrans", "CustomIPA", "CustomMorph", "CustomPOS", "CustomGender"]
    assert tsv_res == {
        "CustomTrans": "книга",
        "CustomIPA": "/buːx/",
        "CustomMorph": "das Buch",
        "CustomPOS": "NOUN",
        "CustomGender": "n",
    }


def test_desk_format_update_rows_and_write_update_js_honor_custom_role_fields(tmp_path):
    """format_update_rows_dict & write_update_js must prioritize configured role_fields over literal names."""
    mapping_path = _write_custom_mapping(tmp_path / "anki-mapping.ini")
    cfg = _minimal_config(tmp_path, backend="tsv", mapping_path=mapping_path)
    mapping = desk.load_anki_mapping(mapping_path)
    headers = [
        "CustomQuot",
        "CustomLemma",
        "CustomInflected",
        "CustomInflected2",
        "CustomTrans",
        "CustomIPA",
        "CustomMorph",
        "CustomPOS",
        "CustomGender",
        "CustomSentSrc",
        "CustomSentDest",
        "SentenceDestination",  # Deliberately empty decoy column to prove custom role takes precedence
        "CustomSentIdx",
        "CustomTokenOrder",
    ]
    role_fields = desk.get_role_fields(mapping, headers)
    rows = [[
        "Häusern",
        "Haus",
        "Häusern",
        "Haus",
        "дом",
        "/haʊ̯s/",
        "das Haus",
        "NOUN",
        "n",
        "In den Häusern brennt Licht.",
        "В домах горит свет.",
        "",
        "1",
        "5",
    ]]

    formatted = desk.format_update_rows_dict(rows, headers, role_fields)
    r0 = formatted[0]
    assert r0["lemma"] == "Haus"
    assert r0["inflected"] == "Häusern"
    assert r0["trans"] == "дом"
    assert r0["ipa"] == "/haʊ̯s/"
    assert r0["morph"] == "das Haus"
    assert r0["pos"] == "n."
    assert r0["gender"] == "n"
    assert r0["sentence_idx"] == "1"
    assert r0["token_order"] == "5"
    assert r0["sentence_source"] == "In den Häusern brennt Licht."

    tsv_path = tmp_path / "20261202100005-custom.de.tsv"
    js_path = desk.write_update_js(
        tsv_path,
        rows,
        headers,
        role_fields,
        stage="finished",
        status="success",
        source_text="In den Häusern brennt Licht.",
        config=cfg,
        emit_controller=False,
    )
    assert js_path is not None and js_path.exists()
    content = js_path.read_text(encoding="utf-8")
    payload = json.loads(content[content.index("{", content.index("window.receiveUpdate(")) : content.rindex(");")])
    assert payload["translatedText"] == "В домах горит свет."


def test_render_flows_expose_all_orthogonal_role_columns_and_role_fields_in_config(tmp_path):
    """run_render_flow must expose full role_fields and *_col_name keys on window.__CONFIG__ / #ui-config."""
    mapping_path = _write_custom_mapping(tmp_path / "anki-mapping.ini")
    cfg, paths, _, _ = desk.load_config()
    cfg.set("storage", "backend", "tsv")
    cfg.set("settings", "anki_mapping_file", str(mapping_path))
    cfg.set("sentences_mode", "enabled", "false")
    paths["storage_backend"] = "tsv"
    paths["anki_mapping_file"] = mapping_path

    tsv = tmp_path / "20261202100006-ortho.de.tsv"
    tsv.write_text(
        "CustomQuot\tCustomLemma\tCustomInflected\tCustomTrans\tCustomIPA\tCustomMorph\tCustomPOS\tCustomGender\tCustomSentIdx\tCustomSentSrc\tCustomSentDest\tCustomSelected\n"
        "Haus\tHaus\tHaus\tдом\t/haʊ̯s/\tdas Haus\tNOUN\tn\t1\tDas Haus.\tДом.\t1\n",
        encoding="utf-8",
    )
    html_out = desk.run_render_flow(
        text="Das Haus.",
        language="de",
        zid="20261202100006",
        text_mode="single",
        config=cfg,
        resolved_paths=paths,
        tsv_path=str(tsv),
        spawn_children=False,
    )
    marker = '<script id="ui-config" type="application/json">'
    start = html_out.index(marker) + len(marker)
    end = html_out.index("</script>", start)
    ui_cfg = json.loads(html_out[start:end].strip())

    assert ui_cfg["lemma_col_name"] == "CustomLemma"
    assert ui_cfg["inflected_col_name"] == "CustomInflected"
    assert ui_cfg["trans_col_name"] == "CustomTrans"
    assert ui_cfg["ipa_col_name"] == "CustomIPA"
    assert ui_cfg["morph_col_name"] == "CustomMorph"
    assert ui_cfg["pos_col_name"] == "CustomPOS"
    assert ui_cfg["gender_col_name"] == "CustomGender"
    assert ui_cfg["sentence_index_col_name"] == "CustomSentIdx"
    assert ui_cfg["role_fields"]["word_translation"] == "CustomTrans"


def test_lemma_table_js_renders_custom_columns_via_role_fields_and_window_config(audit_page):
    """LemmaTable.js must honor custom column names from state.role_fields and window.__CONFIG__."""
    # 1. Via state.role_fields without WordSource/WordDestination literal headers
    res_state = audit_page.evaluate(
        """() => {
            LemmaTable.renderRows({
                headers: [
                    'CustomInflected', 'CustomLemma', 'CustomTrans',
                    'CustomIPA', 'CustomMorph', 'CustomPOS', 'CustomGender',
                    'CustomTokenOrder', 'CustomSentIdx'
                ],
                role_fields: {
                    inflected: 'CustomInflected',
                    lemma: 'CustomLemma',
                    word_translation: 'CustomTrans',
                    ipa: 'CustomIPA',
                    morphology: 'CustomMorph',
                    pos: 'CustomPOS',
                    gender: 'CustomGender',
                    token_order: 'CustomTokenOrder',
                    sentence_index: 'CustomSentIdx'
                },
                data_rows: [
                    ['Häusern', 'Haus', 'дом', '/haʊ̯s/', 'das Haus', 'NOUN', 'n', '19', '3']
                ],
                selected_ids: [0]
            });
            const row = document.querySelector('#lemma-table tbody tr[data-row-id="0"]');
            return {
                tokenOrder: row.dataset.tokenOrder,
                sentenceIdx: row.dataset.sentenceIdx,
                selected: row.dataset.selected,
                lemma: row.querySelector('td.col-lemma').textContent.trim(),
                trans: row.querySelector('td.col-translation').textContent.trim(),
                ipa: row.querySelector('td.col-ipa').textContent.trim(),
                morph: row.querySelector('td.col-morphology').textContent.trim()
            };
        }"""
    )
    assert res_state == {
        "tokenOrder": "19",
        "sentenceIdx": "3",
        "selected": "1",
        "lemma": "Haus",
        "trans": "дом",
        "ipa": "/haʊ̯s/",
        "morph": "das Haus",
    }

    # 2. Via window.__CONFIG__.role_fields fallback when state.role_fields is omitted
    res_cfg = audit_page.evaluate(
        """() => {
            window.__CONFIG__.role_fields = {
                inflected: 'CustomInflected',
                lemma: 'CustomLemma',
                word_translation: 'CustomTrans',
                ipa: 'CustomIPA',
                morphology: 'CustomMorph',
                pos: 'CustomPOS',
                gender: 'CustomGender',
                sentence_index: 'CustomSentIdx'
            };
            window.__CONFIG__.lemma_col_name = 'CustomLemma';
            window.__CONFIG__.inflected_col_name = 'CustomInflected';
            window.__CONFIG__.trans_col_name = 'CustomTrans';
            LemmaTable.renderRows({
                headers: ['CustomInflected', 'CustomLemma', 'CustomTrans', 'CustomSentIdx'],
                data_rows: [['Bäumen', 'Baum', 'дерево', '7']],
                selected_ids: []
            });
            const row = document.querySelector('#lemma-table tbody tr[data-row-id="0"]');
            return {
                sentenceIdx: row.dataset.sentenceIdx,
                lemma: row.querySelector('td.col-lemma').textContent.trim(),
                trans: row.querySelector('td.col-translation').textContent.trim()
            };
        }"""
    )
    assert res_cfg == {"sentenceIdx": "7", "lemma": "Baum", "trans": "дерево"}


def test_anki_tsv_exports_start_on_line_1_with_zero_comment_lines_and_sanitized_newlines(tmp_path):
    """All Anki TSV exports must start directly on Line 1 with the header (no # lines) and sanitize newlines."""
    real_mapping = REPO_ROOT / "anki-mapping.ini"
    paths = _minimal_paths(tmp_path, mapping_path=real_mapping)
    cfg = _minimal_config(tmp_path, backend="sqlite", mapping_path=real_mapping)

    db = KardenwortDB(db_path=paths["sqlite_db_path"], migrations_dir=paths["migrations_dir"], resolved_paths=paths)
    db.run_migrations()
    adapter = desk.SqliteStorageAdapter(config=cfg, resolved_paths=paths, db_path=paths["sqlite_db_path"])

    zid = "20261202100007"
    pid = db.create_project(title="Export Contract Book", slug="export-contract")
    adapter.save_session(
        session_zid=zid,
        slug="newline-check",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Zeile 1.\nZeile 2.",
        sentences=[{"sentence_index": 1, "sentence_source": "Zeile 1.\r\nZeile 2.", "sentence_destination": "Строка 1.\nСтрока 2."}],
        words=[
            {
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Zeile",
                "inflected_form": "Zeile",
                "lemma": "Zeile",
                "word_destination": "строка\r\nперевод\nлиния",
                "morphology": "die Zeile\rFeminine",
                "pos": "NOUN",
                "gender": "f",
                "selected": 1,
            }
        ],
    )
    db.link_session_to_project(pid, zid, order_index=0)

    # A. SqliteStorageAdapter.export_favorites: read RAW without stripping '#'
    res_sqlite = adapter.export_favorites(zid, selected_row_ids=[0], send_to_anki_override=False, language="de")
    assert res_sqlite["delivery_state"] == "favorites_saved"
    sqlite_export_path = paths["favorites_output_dir"] / f"{zid}-newline-check.de.tsv"
    assert sqlite_export_path.exists()
    raw_sqlite_lines = sqlite_export_path.read_text(encoding="utf-8").splitlines()
    assert not raw_sqlite_lines[0].startswith("#")
    assert raw_sqlite_lines[0].startswith("Quotation\t")
    assert len(raw_sqlite_lines[0].split("\t")) == 92
    assert len(raw_sqlite_lines) == 2
    assert "строка перевод линия" in raw_sqlite_lines[1]
    assert "die Zeile Feminine" in raw_sqlite_lines[1]

    # B. TSV execute_export: working TSV has '# language=de' comment, export TSV MUST NOT inherit '#' lines
    working_tsv = tmp_path / "20261202100008-tsv-export.de.tsv"
    tsv_headers = ["Quotation", "WordSource", "WordDestination", "SentenceSource", "DeskSelected", "TokenOrder"]
    tsv_comments = ["# language=de"]
    tsv_rows = [["Haus", "Haus", "дом\r\nжилище", "Das Haus.\nGross.", "0", "0"]]
    desk.save_tsv_rows_safely(working_tsv, tsv_comments, tsv_headers, tsv_rows)

    res_tsv = desk.execute_export(
        working_tsv,
        [0],
        cfg,
        paths,
        paths["results_dir"],
        "20261202100008",
        "de",
        False,
        tsv_rows,
        tsv_headers,
        tsv_comments,
        save_to_favorites_override=True,
        send_to_anki_override=False,
    )
    assert res_tsv["delivery_state"] == "favorites_saved"
    tsv_export_path = paths["favorites_output_dir"] / working_tsv.name
    assert tsv_export_path.exists()
    raw_tsv_lines = tsv_export_path.read_text(encoding="utf-8").splitlines()
    assert not raw_tsv_lines[0].startswith("#")
    assert raw_tsv_lines[0].split("\t") == tsv_headers
    assert len(raw_tsv_lines) == 2
    assert "дом жилище" in raw_tsv_lines[1]
    # Source working TSV preserves its own working comments
    assert working_tsv.read_text(encoding="utf-8").splitlines()[0] == "# language=de"

    # C. aggregate_project_materials: raw Line 1 MUST start with header, zero '# Aggregated Project Deck'
    agg = desk.aggregate_project_materials(project_id=pid, config=cfg, resolved_paths=paths, language="de")
    raw_agg_lines = Path(agg["tsv_path"]).read_text(encoding="utf-8").splitlines()
    assert not raw_agg_lines[0].startswith("#")
    assert raw_agg_lines[0].startswith("Quotation\t")
    assert len(raw_agg_lines[0].split("\t")) == 92
    assert len(raw_agg_lines) == 2
    with open(agg["tsv_path"], "r", encoding="utf-8", newline="") as f:
        parsed_rows = list(csv.reader(f, delimiter="\t"))
    assert len(parsed_rows) == 2
