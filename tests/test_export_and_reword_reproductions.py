"""Phase 1 reproduction tests for Task 1.2: export_favorites schema purity and export_explicit_targets constraints."""
import configparser

import pytest

import kardenwort_desk as desk
import kardenwort_reword as reword


MAPPING_WITHOUT_TOKEN_ORDER = """[fields]
Quotation
WordSource
WordDestination
SentenceSourceIndex
SentenceSource
DeskSelected
[desk_columns]
WordSource=lemma
WordDestination=word_translation
SentenceSourceIndex=sentence_index
SentenceSource=sentence
DeskSelected=selected
"""


def test_export_favorites_omits_synthetic_token_order_from_tsv(tmp_path):
    """export_favorites must write TSV strictly matching restored['headers'] without synthetic TokenOrder."""
    mapping_path = tmp_path / "anki-mapping.ini"
    mapping_path.write_text(MAPPING_WITHOUT_TOKEN_ORDER, encoding="utf-8")

    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "settings": {
            "default_language": "de",
            "default_target_language": "ru",
            "anki_mapping_file": str(mapping_path),
            "save_to_favorites_on_export": "true",
            "export_selection_mode": "selected",
        },
        "storage": {"backend": "sqlite"},
    })
    fav_dir = tmp_path / "favorites"
    resolved_paths = {
        "sqlite_db_path": tmp_path / "kardenwort.db",
        "anki_mapping_file": mapping_path,
        "favorites_output_dir": fav_dir,
        "base_dir": tmp_path,
        "results_dir": tmp_path / "results",
        "storage_backend": "sqlite",
    }
    adapter = desk.SqliteStorageAdapter(config=cfg, resolved_paths=resolved_paths)
    zid = "20261128161101"
    adapter.save_session(
        session_zid=zid,
        slug="export-parity",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus. Baum.",
        sentences=[
            {"sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": "Дом."},
            {"sentence_index": 2, "sentence_source": "Baum.", "sentence_destination": "Дерево."},
        ],
        words=[
            {"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "word_destination": "дом", "selected": 0},
            {"sentence_index": 2, "token_order": 0, "quotation": "Baum", "lemma": "Baum", "word_destination": "дерево", "selected": 0},
        ],
        zid=zid,
    )

    restored = adapter.restore_session(zid)
    assert "TokenOrder" not in restored["headers"]

    result = adapter.export_favorites(
        session_zid=zid,
        target_coordinates=[{"session_zid": zid, "sentence_idx": 2, "token_order": 0}],
        save_to_favorites_override=True,
        send_to_anki_override=False,
        zid=zid,
    )
    assert result.get("delivery_state") == "favorites_saved"
    exported_files = list(fav_dir.glob("*.tsv"))
    assert len(exported_files) == 1

    _comments, exported_headers, exported_rows = desk.load_tsv_rows(exported_files[0])
    assert "TokenOrder" not in exported_headers
    assert exported_headers == restored["headers"]
    assert len(exported_rows) == 1
    assert len(exported_rows[0]) == len(exported_headers)
    assert exported_rows[0][exported_headers.index("WordSource")] == "Baum"
    assert exported_rows[0][exported_headers.index("DeskSelected")] == "1"


def test_export_explicit_targets_enforces_visual_sentence_constraints():
    """export_explicit_targets must reject a visual descriptor whose sentence_idx contradicts visual_manifest."""
    keys = [(1, 0), (2, 0)]
    visual_manifest = {0: (0,), 1: (1,)}

    with pytest.raises(reword.InvalidRewordTarget):
        reword.export_explicit_targets(
            keys,
            targets=[{"visual_idx": 0, "sentence_idx": 2}],
            visual_manifest=visual_manifest,
        )
