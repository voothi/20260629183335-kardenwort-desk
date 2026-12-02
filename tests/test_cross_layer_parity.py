"""
test_cross_layer_parity.py
Verifies cross-layer parity contracts:
1. Core (kardenwort.core.kardenwort + spaCy) vs Desk (text_tokenizer.py) dual-tokenizer parity.
2. Server-rendered <tr> attributes (kardenwort_desk.py) vs client JS <tr> attributes
   (web/js/app.js hydration and web/js/components/WorkspaceTabs.js tab switching).
"""

import configparser
import json
from pathlib import Path
import re
import sys
from bs4 import BeautifulSoup
import pytest
import spacy

import kardenwort_desk as kd
from kardenwort_desk import (
    SEC_AUDIO,
    SEC_CLASSIFICATION,
    SEC_LANGUAGES,
    SEC_PIPELINE,
    SEC_RENDERING,
    SEC_SENTENCES_MODE,
    SEC_SETTINGS,
    SEC_STORAGE,
    SEC_TOKEN_MAPPINGS,
    SEC_TRANSLATION,
    SEC_TRIGGERS,
)
import text_tokenizer as tok
from tests.render_test_support import seed_render_rows
from tests.sqlite_document_support import island


ROOT_DIR = Path(__file__).resolve().parent.parent
CORE_SRC_DIR = ROOT_DIR.parent / "20241223170748-kardenwort" / "src"

assert CORE_SRC_DIR.is_dir(), f"Sibling kardenwort Core src directory not found at {CORE_SRC_DIR}"
if str(CORE_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_SRC_DIR))

from kardenwort.core import kardenwort as core  # noqa: E402


_NLP_MODELS: dict[str, object] = {}


def _get_core_nlp(lang: str):
    if lang not in _NLP_MODELS:
        _NLP_MODELS[lang] = core.configure_spacy_model(spacy.blank(lang))
    return _NLP_MODELS[lang]


def _core_orthographic_words(lang: str, text: str) -> list[str]:
    """
    Tokenizes text through kardenwort Core spaCy configuration + hyphen retokenization,
    collapsing attached apostrophe clitics (e.g. "don"+"'t" -> "don't", "cat"+"'s" -> "cat's")
    so orthographic word boundaries can be compared 1-to-1 against text_tokenizer.build_word_list.
    """
    nlp = _get_core_nlp(lang)
    doc = core.retokenize_hyphenated_compounds(nlp(text))
    words: list[str] = []
    i = 0
    tokens = list(doc)
    while i < len(tokens):
        current = tokens[i]
        if current.is_space:
            i += 1
            continue
        merged_text = current.text
        tail = current
        while i + 1 < len(tokens):
            nxt = tokens[i + 1]
            nxt_text = nxt.text
            is_attached_clitic = (
                tail.whitespace_ == ""
                and not nxt.is_space
                and (
                    nxt_text.lower() == "n't"
                    or (len(nxt_text) > 1 and nxt_text[0] in tok.APOSTROPHE_CHARS and any(c.isalnum() for c in nxt_text))
                )
            )
            if is_attached_clitic and any(tok.is_word_char(c) for c in merged_text):
                merged_text += nxt_text
                tail = nxt
                i += 1
            else:
                break
        if any(tok.is_word_char(c) for c in merged_text):
            words.append(merged_text)
        i += 1
    return words


def _core_decomposed_subtokens(lang: str, text: str) -> list[str]:
    """
    Replicates kardenwort Core's composite decomposition pipeline from
    retokenize_hyphenated_compounds -> is_composite_token -> delimiter split -> split_camel_case.
    """
    nlp = _get_core_nlp(lang)
    doc = core.retokenize_hyphenated_compounds(nlp(text))
    subtokens: list[str] = []
    for token in doc:
        if token.is_space or not any(tok.is_word_char(c) for c in token.text):
            continue
        if core.is_composite_token(token.text):
            parts = re.split(r'[_.\-/:#@\\()\[\]{}"\'<>]+', token.text)
            for part in parts:
                if not part:
                    continue
                camel_parts = core.split_camel_case(part)
                if len(camel_parts) > 1:
                    subtokens.extend(camel_parts)
                else:
                    subtokens.append(part)
        else:
            subtokens.append(token.text)
    return subtokens


@pytest.mark.parametrize(
    "word",
    [
        "camelCase",
        "PascalCase",
        "HTTPServer",
        "APIs",
        "XMLHttpRequest",
        "DeskStartup",
        "BarBaz",
        "HTML5Parser",
        "ÜbungTest",
        "word",
    ],
)
def test_core_and_desk_split_camel_case_parity(word):
    assert core.split_camel_case(word) == tok.split_camel_case(word)


def test_core_and_desk_informal_contraction_and_safeguard_parity():
    text = "id wed were ill well shell dont Ive didnt cant wont youre theyre"
    nlp_en = _get_core_nlp("en")
    core_doc_words = [t.text for t in core.retokenize_hyphenated_compounds(nlp_en(text)) if not t.is_space]
    desk_words = tok.build_word_list(text)
    assert core_doc_words == desk_words
    assert core_doc_words == [
        "id",
        "wed",
        "were",
        "ill",
        "well",
        "shell",
        "do",
        "nt",
        "I",
        "ve",
        "did",
        "nt",
        "ca",
        "nt",
        "wo",
        "nt",
        "you",
        "re",
        "they",
        "re",
    ]


@pytest.mark.parametrize(
    "lang,sample",
    [
        ("en", "well-known"),
        ("en", "state-of-the-art"),
        ("de", "E-Mail-Verkehr"),
        ("de", "hat-alles"),
        ("en", "snake_case_name"),
        ("en", "foo_BarBaz"),
        ("en", "test_tray_startup.py::test_fn"),
    ],
)
def test_core_and_desk_composite_and_hyphenated_subtoken_parity(lang, sample):
    nlp = _get_core_nlp(lang)
    doc = core.retokenize_hyphenated_compounds(nlp(sample))
    non_space = [t.text for t in doc if not t.is_space]
    assert non_space == [sample]
    assert core.is_composite_token(non_space[0]) is True

    core_parts = _core_decomposed_subtokens(lang, sample)
    assert core_parts == tok.extract_identifier_subtokens(sample)
    assert core_parts == tok.build_word_list(sample)

    tagged_tokens = tok.build_word_list_internal(sample, True)
    kd.tag_server_compound_tokens(tagged_tokens)
    word_tokens = [item for item in tagged_tokens if item.get("is_word")]
    assert [item["text"] for item in word_tokens] == core_parts
    assert all(item.get("is_in_compound") is True for item in word_tokens)
    assert {item.get("compound_text") for item in word_tokens} == {sample}

    # Numeric ranges and spaced dashes must remain unmerged by Core retokenizer.
    assert [t.text for t in core.retokenize_hyphenated_compounds(nlp("2024-2026")) if not t.is_space] == [
        "2024",
        "-",
        "2026",
    ]
    assert [t.text for t in core.retokenize_hyphenated_compounds(nlp("A - B -- C")) if not t.is_space] == [
        "A",
        "-",
        "B",
        "--",
        "C",
    ]


@pytest.mark.parametrize(
    "lang,text",
    [
        ("de", 'Er sagte: "Wie geht\'s?" (Äpfel, Öl, Übung!)'),
        ("en", 'She\'s testing (brackets) and [quotes] in "Berlin".'),
        ("en", "I don't know if cat's toy is here."),
        ("de", "Der Hund schläft; die Katze wacht!"),
    ],
)
def test_core_and_desk_german_english_punctuation_and_contraction_parity(lang, text):
    assert _core_orthographic_words(lang, text) == tok.build_word_list(text)


_REQUIRED_TR_ATTRS = (
    "data-row-id",
    "data-token-order",
    "data-sentence-idx",
    "data-occurrence-targets",
    "data-selected",
)
_ALL_TR_ATTRS = _REQUIRED_TR_ATTRS + ("data-all-row-ids", "data-occ")
_JSON_TR_ATTRS = {"data-occurrence-targets", "data-occ"}


def _normalize_tr_attrs(attrs: dict[str, str | None], *, keys: tuple[str, ...]) -> dict[str, object]:
    normalized: dict[str, object] = {}
    for key in keys:
        if key not in attrs or attrs[key] is None:
            continue
        raw = attrs[key]
        if key in _JSON_TR_ATTRS:
            normalized[key] = json.loads(raw)
        else:
            normalized[key] = str(raw)
    return normalized


def _extract_tr_attrs_from_html(html_fragment: str, *, keys: tuple[str, ...]) -> list[dict[str, object]]:
    soup = BeautifulSoup(html_fragment, "html.parser")
    rows = soup.select("tr[data-row-id]")
    return [_normalize_tr_attrs(dict(row.attrs), keys=keys) for row in rows]


def _extract_tr_attrs_from_page(page, *, keys: tuple[str, ...]) -> list[dict[str, object]]:
    raw_rows = page.evaluate(
        """(attrKeys) => Array.from(document.querySelectorAll('#lemma-table tbody tr[data-row-id]')).map(tr => {
            const out = {};
            for (const key of attrKeys) {
                if (tr.hasAttribute(key)) out[key] = tr.getAttribute(key);
            }
            return out;
        })""",
        list(keys),
    )
    return [_normalize_tr_attrs(row, keys=keys) for row in raw_rows]


def _build_sqlite_tr_fixture(tmp_path, *, text: str, rows: list[list[str]], text_mode: str, zid: str):
    db_path = tmp_path / f"tr-parity-{zid}.db"
    cfg = configparser.ConfigParser()
    cfg.read_dict(
        {
            SEC_SETTINGS: {
                "default_language": "de",
                "default_target_language": "ru",
                "unify_article_pronoun_lemmas": "false",
                "deduplicate_pos_aware": "true",
            },
            SEC_STORAGE: {"backend": "sqlite", "sqlite_path": str(db_path)},
            SEC_RENDERING: {"theme": "dark", "display_mode": "monolithic"},
            SEC_SENTENCES_MODE: {
                "enabled": "true" if text_mode == "multi" else "false",
                "delivery_mode": "container",
                "multi_mode_sentence_decomposition": "true",
            },
            SEC_TRANSLATION: {"provider": "google"},
            SEC_PIPELINE: {
                "text_base_provider": "google",
                "lemma_base_provider": "google",
                "progressive_text_translation": "false",
            },
            SEC_TRIGGERS: {
                "run_text_translation": "manual",
                "run_lemma_base_translation": "manual",
                "run_lemma_enrichment": "manual",
            },
            SEC_AUDIO: {"playback_engine": "anki_tts_cli"},
            SEC_TOKEN_MAPPINGS: {"enabled": "true"},
            SEC_CLASSIFICATION: {"enabled": "false"},
            SEC_LANGUAGES: {"de_prompt": "de_prompt", "en_prompt": "en_prompt"},
        }
    )

    mapping = configparser.ConfigParser()
    mapping.optionxform = str
    mapping.add_section("fields")
    headers = [
        "TokenOrder",
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordSourcePOS",
        "WordDestination",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "DeskSelected",
    ]
    for col in headers:
        mapping.set("fields", col, "")
    mapping.add_section("desk_columns")
    mapping.set("desk_columns", "WordSource", "lemma")
    mapping.set("desk_columns", "WordSourceInflectedForm", "inflected")
    mapping.set("desk_columns", "WordDestination", "word_translation")
    mapping.add_section("roles")
    mapping.set("roles", "lemma", "WordSource")
    mapping.set("roles", "inflected", "WordSourceInflectedForm")
    mapping.set("roles", "word_translation", "WordDestination")
    mapping.set("roles", "pos", "WordSourcePOS")
    mapping.set("roles", "sentence_index", "SentenceSourceIndex")
    mapping.set("roles", "sentence_source", "SentenceSource")
    mapping.set("roles", "sentence_destination", "SentenceDestination")
    mapping.set("roles", "selected", "DeskSelected")
    mapping.set("roles", "token_order", "TokenOrder")

    mapping_file = tmp_path / "mapping.ini"
    with open(mapping_file, "w", encoding="utf-8") as fh:
        mapping.write(fh)

    paths = {
        "base_dir": tmp_path,
        "kardenwort_workspace": tmp_path,
        "results_dir": tmp_path,
        "anki_mapping_file": str(mapping_file),
        "kardenwort_python": sys.executable,
        "sqlite_db_path": db_path,
        "storage_backend": "sqlite",
    }
    seed_render_rows(cfg, paths, zid, text, "de", headers, rows, text_mode=text_mode)
    return kd.run_render_flow(
        text=text,
        language="de",
        zid=zid,
        text_mode=text_mode,
        config=cfg,
        resolved_paths=paths,
        theme="dark",
        tsv_path=zid,
        spawn_children=False,
        seq_num=1,
        wordfill_cfg={"enabled": False},
    )


def test_server_and_client_sources_emit_canonical_tr_attributes():
    sources = {
        "kardenwort_desk.py": (ROOT_DIR / "kardenwort_desk.py").read_text(encoding="utf-8"),
        "web/js/app.js": (ROOT_DIR / "web" / "js" / "app.js").read_text(encoding="utf-8"),
        "web/js/components/WorkspaceTabs.js": (
            ROOT_DIR / "web" / "js" / "components" / "WorkspaceTabs.js"
        ).read_text(encoding="utf-8"),
    }
    for rel_path, content in sources.items():
        missing = [attr for attr in _ALL_TR_ATTRS if attr not in content]
        assert missing == [], f"{rel_path} is missing canonical <tr> attribute(s): {missing}"


def test_server_vs_workspace_tabs_tr_attribute_parity(page, tmp_path):
    text = "Am Morgen schläft der Hund.\nBeim Spiel wacht die Katze."
    s1, s2 = text.split("\n")
    rows = [
        ["0", "Am", "der", "Am", "art.", "в", "1", s1, "Утром спит собака.", "1"],
        ["0", "Beim", "der", "Beim", "art.", "во время", "2", s2, "Во время игры кошка бодрствует.", "0"],
        ["4", "Katze", "Katze", "Katze", "noun", "кошка", "2", s2, "Во время игры кошка бодрствует.", "1"],
    ]
    html = _build_sqlite_tr_fixture(
        tmp_path,
        text=text,
        rows=rows,
        text_mode="multi",
        zid="20261202064501",
    )

    soup = BeautifulSoup(html, "html.parser")
    server_overview_tbody = str(soup.select_one("#lemma-table tbody"))
    server_overview_attrs = _extract_tr_attrs_from_html(server_overview_tbody, keys=_ALL_TR_ATTRS)
    assert len(server_overview_attrs) == 2
    assert server_overview_attrs[0]["data-all-row-ids"] == "0,1"
    assert "data-occ" in server_overview_attrs[0]

    cards = island(html, "kardenwort-bootstrap")["sentence_cards"]
    assert len(cards) == 3
    server_card_attrs = {
        int(card["seq_num"]): _extract_tr_attrs_from_html(
            "<table><tbody>" + "".join(w["row_html"] for w in card["words"]) + "</tbody></table>",
            keys=_ALL_TR_ATTRS,
        )
        for card in cards
    }

    pageerrors: list[str] = []
    page.on("pageerror", lambda err: pageerrors.append(str(err)))
    page.set_content(html)
    page.wait_for_selector("#lemma-table tbody tr[data-row-id]")

    assert _extract_tr_attrs_from_page(page, keys=_ALL_TR_ATTRS) == server_overview_attrs

    for seq in (2, 3, 1):
        page.evaluate("seq => window.WorkspaceTabs.switchToTab(seq)", seq)
        page.wait_for_function("seq => window.WorkspaceTabs.getActiveTabSeq() === seq", arg=seq)
        dom_attrs = _extract_tr_attrs_from_page(page, keys=_ALL_TR_ATTRS)
        assert dom_attrs == server_card_attrs[seq], f"Tab seq={seq} <tr> attributes diverged"

    assert pageerrors == []


def test_server_vs_app_js_hydration_tr_attribute_parity(page, tmp_path):
    text = "Der Hund schläft."
    rows = [
        ["1", "Hund", "Hund", "Hund", "noun", "собака", "1", text, "Собака спит.", "1"],
        ["2", "schläft", "schlafen", "schläft", "verb", "спит", "1", text, "Собака спит.", "0"],
    ]
    html = _build_sqlite_tr_fixture(
        tmp_path,
        text=text,
        rows=rows,
        text_mode="single",
        zid="20261202064502",
    )

    soup = BeautifulSoup(html, "html.parser")
    server_tbody = str(soup.select_one("#lemma-table tbody"))
    server_attrs = _extract_tr_attrs_from_html(server_tbody, keys=_REQUIRED_TR_ATTRS)
    assert len(server_attrs) == 2

    empty_tbody_html = re.sub(
        r'(<table[^>]*id="lemma-table"[^>]*>.*?<tbody>)(.*?)(</tbody>)',
        r"\1\3",
        html,
        count=1,
        flags=re.DOTALL,
    )
    assert "<tr" not in str(BeautifulSoup(empty_tbody_html, "html.parser").select_one("#lemma-table tbody"))

    pageerrors: list[str] = []
    page.on("pageerror", lambda err: pageerrors.append(str(err)))
    page.set_content(empty_tbody_html)
    page.wait_for_selector("#lemma-table tbody tr[data-row-id]")

    hydrated_attrs = _extract_tr_attrs_from_page(page, keys=_REQUIRED_TR_ATTRS)
    assert hydrated_attrs == server_attrs
    assert pageerrors == []
