"""Canonical pure unit suite for tokenization, Core parity, compound anchors, and bijectivity (UC-03)."""
from __future__ import annotations

import json
from pathlib import Path
import random
import re
import subprocess
import sys

import pytest

import kardenwort_desk as desk
import kardenwort_reword as reword
import text_tokenizer as tok


_CORE_SRC_DIR = Path(__file__).resolve().parents[3] / "20241223170748-kardenwort" / "src"
_COMPOSITE_SPLIT_RE = re.compile(r'[_.\-/:#@\\()\[\]{}"\'<>]+')


def _import_core_module():
    """Import sibling kardenwort Core module purely in-process without spawning subprocesses."""
    if not _CORE_SRC_DIR.is_dir():
        pytest.skip(f"Sibling kardenwort Core src directory not available at {_CORE_SRC_DIR}")
    core_str = str(_CORE_SRC_DIR)
    if core_str not in sys.path:
        sys.path.insert(0, core_str)
    from kardenwort.core import kardenwort as core  # noqa: E402
    return core


# ---------------------------------------------------------------------------
# 1. Pure character classification, casing, and invisible character stripping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "char,expected",
    [
        ("a", True),
        ("Z", True),
        ("9", True),
        ("ä", True),
        ("Ö", True),
        ("ü", True),
        ("ß", True),
        ("ẞ", True),
        ("ж", True),
        ("Я", True),
        ("ё", True),
        ("Ё", True),
        ("'", False),
        ("’", False),
        ("‘", False),
        ("`", False),
        ("´", False),
        ("ʼ", False),
        ("!", False),
        (" ", False),
        ("", False),
        (None, False),
    ],
)
def test_is_word_char_classification(char, expected):
    """UC-03: Word-character classification covers ASCII, German umlauts/Eszett, and Cyrillic."""
    assert tok.is_word_char(char) is expected


def test_utf8_to_lower_and_strip_invisible_chars():
    """UC-03: Lowercasing maps ÄÖÜẞ and Cyrillic Ё cleanly; zero-width/BOM characters strip idempotently."""
    assert tok.utf8_to_lower("HELLO") == "hello"
    assert tok.utf8_to_lower("ÄÖÜẞ") == "äöüß"
    assert tok.utf8_to_lower("АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ") == "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
    raw = "\ufeffget\u200bHTTP\u200c\u200dResponse"
    assert tok.strip_invisible_chars(raw) == "getHTTPResponse"
    assert tok.strip_invisible_chars("") == ""
    assert tok.strip_invisible_chars(None) == ""


# ---------------------------------------------------------------------------
# 2. CamelCase, acronyms, possessives, informal contractions, and identifiers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "word,expected",
    [
        ("", []),
        (None, []),
        ("simple", ["simple"]),
        ("camelCase", ["camel", "Case"]),
        ("PascalCase", ["Pascal", "Case"]),
        ("HTMLParser", ["HTML", "Parser"]),
        ("getHTTPResponse", ["get", "HTTP", "Response"]),
        ("ÜbungTest", ["Übung", "Test"]),
        ("всёХорошо", ["всё", "Хорошо"]),
        ("приветЁлка", ["привет", "Ёлка"]),
        ("GROẞE", ["GROẞE"]),
        ("get\u200bHTTP\ufeffResponse", ["get", "HTTP", "Response"]),
        ("MULTI", ["MULTI"]),
        ("LLMs", ["LLMs"]),
        ("GPUs", ["GPUs"]),
        ("APIs", ["APIs"]),
        ("AI's", ["AI's"]),
        ("GPU’s", ["GPU’s"]),
        ("MP3s", ["MP3s"]),
        ("3Ds", ["3Ds"]),
        ("B2Bs", ["B2Bs"]),
        ("B2B's", ["B2B's"]),
        ("4Ks", ["4Ks"]),
        ("5Gs", ["5Gs"]),
    ],
)
def test_split_camel_case_preserves_acronyms_and_handles_multilingual_boundaries(word, expected):
    """UC-03.2: Uniform structural camelCase decomposition keeps plural/possessive acronyms intact."""
    assert tok.split_camel_case(word) == expected


@pytest.mark.parametrize(
    "word,expected",
    [
        ("dont", ["do", "nt"]),
        ("Ive", ["I", "ve"]),
        ("didnt", ["did", "nt"]),
        ("cant", ["ca", "nt"]),
        ("wont", ["wo", "nt"]),
        ("youre", ["you", "re"]),
        ("theyre", ["they", "re"]),
        ("Couldve", ["Could", "ve"]),
        ("don't", []),
        ("I’ve", []),
        ("", []),
    ],
)
def test_split_informal_contractions_preserves_casing(word, expected):
    """UC-03.2: Informal apostrophe-less contractions split cleanly while apostrophe forms stay intact."""
    assert tok.split_informal_contraction(word) == expected


@pytest.mark.parametrize("safeguard", sorted(tok.SAFEGUARD_WORDS))
def test_safeguard_homographs_are_never_decomposed(safeguard):
    """UC-03.2: Homograph safeguard words (id, wed, were, ill, well, shell, etc.) must never split."""
    assert tok.split_informal_contraction(safeguard) == []
    assert tok.split_informal_contraction(safeguard.capitalize()) == []
    assert tok.build_word_list(safeguard) == [safeguard]


def test_decompose_and_extract_identifier_subtokens():
    """UC-03.2: Composite identifiers decompose uniformly across snake, kebab, dot, slash, and camelCase."""
    assert tok.decompose_identifier("") == []
    assert tok.decompose_identifier(None) == []
    assert tok.decompose_identifier("__init__") == ["init"]
    assert tok.decompose_identifier("ExecutionContext.from_config") == [
        "ExecutionContext",
        "Execution",
        "Context",
        "from",
        "config",
    ]
    assert tok.decompose_identifier("openspec/changes/specs/spec.md") == [
        "openspec",
        "changes",
        "specs",
        "spec",
        "md",
    ]
    assert tok.decompose_identifier(r"openspec\specs\spec.md") == ["openspec", "specs", "spec", "md"]
    assert tok.decompose_identifier("20260815131120-token-mapping") == ["20260815131120", "token", "mapping"]
    assert tok.decompose_identifier("UTF8String") == ["UTF8String", "UTF8", "String"]

    assert tok.extract_identifier_subtokens("split_camel_case(raw_word)") == [
        "split",
        "camel",
        "case",
        "raw",
        "word",
    ]
    assert tok.extract_identifier_subtokens("per-window") == ["per", "window"]
    assert tok.extract_identifier_subtokens("БыстрыйПоиск") == ["Быстрый", "Поиск"]
    assert tok.extract_identifier_subtokens("UTF8String") == ["UTF8", "String"]


def test_build_word_list_internal_ass_tags_apostrophes_and_sub_logical_index():
    """UC-03.2: Scanner atomizes ASS tags and line breaks, keeps typographic apostrophes, and stays monotonic."""
    text = "Let’s test {lang} {\\an8} \\N display = 'none' Version 2.0 !!!!!!!!!!!!! end"
    tokens = tok.build_word_list_internal(text, keep_spaces=True)
    assert "".join(item["text"] for item in tokens) == text

    word_texts = [item["text"] for item in tokens if item["is_word"]]
    assert word_texts == ["Let’s", "test", "lang", "display", "none", "Version", "2", "0", "end"]

    non_words = [item["text"] for item in tokens if not item["is_word"]]
    assert "{\\an8}" in non_words
    assert "\\N" in non_words
    assert "{" in non_words and "}" in non_words

    # Verify >9 consecutive non-word symbols preserve strict monotonicity strictly in (base, base + 1)
    trailing_non_words = [
        item["logical_idx"]
        for item in tokens
        if not item["is_word"] and item["logical_idx"] is not None and 8.0 < item["logical_idx"] < 9.0
    ]
    assert len(trailing_non_words) >= 13
    assert trailing_non_words == sorted(trailing_non_words)
    assert len(set(trailing_non_words)) == len(trailing_non_words)


def test_build_orthographic_spans_and_tag_server_compound_tokens():
    """UC-03.2: Orthographic spans preserve connectors; server compound tagger marks full compound chains."""
    ortho = tok.build_orthographic_token_spans("Expression snake_case.py {\\b1}bold{\\b0}")
    assert [item["text"] for item in ortho if item["is_word"]] == ["Expression", "snake_case.py", "bold"]
    assert [item["text"] for item in ortho if item["text"].startswith("{\\")] == ["{\\b1}", "{\\b0}"]
    assert tok.build_orthographic_word_list("a_b c.d") == ["a_b", "c.d"]

    sample = "foo_BarBaz-test"
    internal = tok.build_word_list_internal(sample, keep_spaces=True)
    desk.tag_server_compound_tokens(internal)
    word_tokens = [item for item in internal if item["is_word"]]
    assert [item["text"] for item in word_tokens] == ["foo", "Bar", "Baz", "test"]
    assert all(item["is_in_compound"] is True for item in word_tokens)
    assert {item["compound_text"] for item in word_tokens} == {sample}
    assert len({item["compound_id"] for item in word_tokens}) == 1


# ---------------------------------------------------------------------------
# 3. Core tokenizer parity (pure in-process import, zero subprocesses)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "word",
    [
        "camelCase",
        "PascalCase",
        "HTTPServer",
        "APIs",
        "XMLHttpRequest",
        "HTML5Parser",
        "ÜbungTest",
        "MP3s",
        "3Ds",
        "B2Bs",
        "3D's",
        "MP3's",
        "самолёт",
        "ребёнок",
        "вперёд",
        "Всё",
        "Ёлка",
        "GROẞE",
        "всёХорошо",
        "приветЁлка",
        "get\u200bHTTP\ufeffResponse",
    ],
)
def test_core_and_desk_split_camel_case_parity(word):
    """UC-03.2: Desk text_tokenizer.split_camel_case matches kardenwort Core 1-to-1."""
    core = _import_core_module()
    assert core.split_camel_case(word) == tok.split_camel_case(word)


def test_core_and_desk_invisible_chars_and_composite_decomposition_parity():
    """UC-03.2: Desk and Core agree on invisible stripping, composite detection, and subtoken order."""
    core = _import_core_module()
    raw = "\ufeffÄpfel\u200bund\u200dЁлка"
    assert core.strip_invisible_chars(raw) == tok.strip_invisible_chars(raw)

    composites = (
        "well-known",
        "state-of-the-art",
        "E-Mail-Verkehr",
        "snake_case_name",
        "foo_BarBaz",
        "test_tray_startup.py::test_fn",
    )
    for sample in composites:
        assert core.is_composite_token(sample) is True
        core_parts: list[str] = []
        for piece in _COMPOSITE_SPLIT_RE.split(sample):
            if not piece:
                continue
            camel = core.split_camel_case(piece)
            core_parts.extend(camel if len(camel) > 1 else [piece])
        assert core_parts == tok.extract_identifier_subtokens(sample)
        assert core_parts == tok.build_word_list(sample)

    for plain in ("Haus", "laufen", "simple", "LLMs"):
        assert core.is_composite_token(plain) is False


@pytest.mark.parametrize(
    "lemma,raw_token,default_pos",
    [
        ("der", "dem", "pron."),
        ("bei", "beim", "n."),
        ("es", "es", "v."),
        ("be", "'re", "pron."),
        ("not", "n't", "v."),
        ("i", "I", "n."),
        ("haus", "Haus", "n."),
    ],
)
def test_core_and_desk_contraction_constituent_pos_parity(lemma, raw_token, default_pos):
    """UC-03.2: Contraction constituent POS resolution matches between Core and Desk."""
    core = _import_core_module()
    assert core.resolve_contraction_constituent_pos(lemma, raw_token, default_pos) == (
        desk.resolve_contraction_constituent_pos(lemma, raw_token, default_pos)
    )


# ---------------------------------------------------------------------------
# 4. Compound-only occurrence anchor narrowing (ae3cc8a, UC-03)
# ---------------------------------------------------------------------------


def test_compound_only_occurrence_anchor_narrowing_and_fail_fast():
    """UC-03.2: Compound-only anchor narrows by visual/sentence/WordSource2 and fails fast when ambiguous."""
    rows = [
        ["multi-token", "multi-token", "мульти-токен", "0", "multi-token and multi-token.", "1", "0"],
        ["multi-token", "multi-token", "мульти-токен", "0", "multi-token and multi-token.", "1", "5"],
        ["multi-token", "multi-token", "мульти-токен", "0", "multi-token and multi-token.", "1", "0"],
        ["multi-token", "multi-token", "мульти-токен", "0", "multi-token second sentence.", "2", "0"],
    ]

    assert desk.resolve_compound_only_occurrence_anchor(
        [0, 2], rows, col_index=5, col_token_order=6, source_sentence_idx=1, visual_idx=0
    ) == (1, "0")
    assert desk.resolve_compound_only_occurrence_anchor(
        [0, 3], rows, col_index=5, col_token_order=6, source_sentence_idx=2, visual_idx=10
    ) == (2, "0")
    assert desk.resolve_compound_only_occurrence_anchor(
        [0, 1],
        rows,
        col_index=5,
        col_token_order=6,
        source_sentence_idx=1,
        bound_visual_by_row={"1": [6, 8]},
        visual_idx=6,
    ) == (1, "5")

    with pytest.raises(ValueError, match="Ambiguous compound occurrence anchor"):
        desk.resolve_compound_only_occurrence_anchor(
            [0, 1], rows, col_index=5, col_token_order=6, source_sentence_idx=1, visual_idx=0
        )


def test_compound_anchor_narrows_relemmatized_subtoken_via_wordsource2():
    """UC-03.2: WordSource2 composite-origin and subtoken-origin narrowing resolves without row-0 guessing."""
    rows = [
        ["Cutting-edge", "cutting-edge", "cut", "2", "4"],
        ["Cutting-edge", "cutting-edge", "cutting-edge", "2", "12"],
        ["Cutting-edge", "cutting-edge", "edge", "2", "8"],
        ["multi-token", "multi-token", "multi-token", "1", "0"],
        ["multi-token", "multi-token", "multi-token", "1", "5"],
    ]

    assert desk.resolve_compound_only_occurrence_anchor(
        [0, 1],
        rows,
        col_index=3,
        col_token_order=4,
        source_sentence_idx=2,
        visual_idx=11,
        col_word_source2=2,
        lower_clean="cutting",
        comp_clean="cuttingedge",
    ) == (2, "12")

    assert desk.resolve_compound_only_occurrence_anchor(
        [0, 2],
        rows,
        col_index=3,
        col_token_order=4,
        source_sentence_idx=2,
        visual_idx=11,
        col_word_source2=2,
        lower_clean="cutting",
        comp_clean="cuttingedge",
    ) == (2, "4")

    assert desk.resolve_compound_only_occurrence_anchor(
        [0, 2],
        rows,
        col_index=3,
        col_token_order=4,
        source_sentence_idx=2,
        visual_idx=13,
        col_word_source2=2,
        lower_clean="edge",
        comp_clean="cuttingedge",
    ) == (2, "8")

    with pytest.raises(ValueError, match="Ambiguous compound occurrence anchor"):
        desk.resolve_compound_only_occurrence_anchor(
            [3, 4],
            rows,
            col_index=3,
            col_token_order=4,
            source_sentence_idx=1,
            visual_idx=0,
            col_word_source2=2,
            lower_clean="multi",
            comp_clean="multitoken",
        )


# ---------------------------------------------------------------------------
# 5. Seeded Property Test #1: Tokenizer & Coordinate Bijectivity (>= 250 cases)
# ---------------------------------------------------------------------------

_PROPERTY_ATOMS = (
    "Haus",
    "Äpfel",
    "GROẞE",
    "Ёлка",
    "всёХорошо",
    "camelCase",
    "getHTTPResponse",
    "LLMs",
    "AI's",
    "well-known",
    "snake_case_name",
    "openspec/specs/spec.md",
    "dont",
    "Ive",
    "Let’s",
    "were",
    "well",
    "id",
    "20261214",
    "{lang}",
    "{\\an8}",
    "\\N",
    "...",
    "!!!??!---::;,",
    " ",
    "  ",
    "\u200b",
    "\ufeff",
)


def _generate_random_passage(rng: random.Random) -> list[str]:
    sentence_count = rng.randint(1, 4)
    sentences: list[str] = []
    for _ in range(sentence_count):
        atom_count = rng.randint(2, 12)
        pieces = [rng.choice(_PROPERTY_ATOMS) for _ in range(atom_count)]
        sentence = " ".join(pieces).strip() or "Haus"
        sentences.append(sentence)
    return sentences


def _assert_token_bijectivity(text: str) -> None:
    cleaned = tok.strip_invisible_chars(text)
    internal = tok.build_word_list_internal(text, keep_spaces=True)
    ortho = tok.build_orthographic_token_spans(text)

    assert "".join(item["text"] for item in internal) == cleaned
    assert "".join(item["text"] for item in ortho) == cleaned
    assert [item["visual_idx"] for item in internal] == list(range(1, len(internal) + 1))
    assert [item["visual_idx"] for item in ortho] == list(range(1, len(ortho) + 1))

    word_tokens = [item for item in internal if item["is_word"]]
    assert [item["text"] for item in word_tokens] == tok.build_word_list(text)
    assert tok.build_word_list(text) == tok.build_word_list(cleaned)
    assert [item["logical_idx"] for item in word_tokens] == list(range(1, len(word_tokens) + 1))
    assert all(bool(item["lower_clean"]) for item in word_tokens)

    logical_sequence = [item["logical_idx"] for item in internal if item["logical_idx"] is not None]
    assert logical_sequence == sorted(logical_sequence)
    assert len(set(logical_sequence)) == len(logical_sequence)


def _assert_coordinate_bijectivity(sentences: list[str]) -> None:
    headers = ["SentenceSourceIndex", "TokenOrder", "Quotation", "WordSource"]
    rows: list[list[str]] = []
    expected_coords: list[tuple[int, int]] = []
    for s_idx, sentence in enumerate(sentences, start=1):
        words = tok.build_word_list(sentence)
        for token_order, word in enumerate(words):
            lemma = tok.utf8_to_lower(word)
            rows.append([str(s_idx), str(token_order), word, lemma])
            expected_coords.append((s_idx, token_order))
    if not rows:
        return
    keys = reword.row_keys(rows, headers)
    assert keys == expected_coords
    assert len(set(keys)) == len(keys)
    roundtrip = reword.lookup_occurrences(expected_coords, keys)
    assert roundtrip == tuple(range(len(rows)))


def test_seeded_property_tokenizer_and_coordinate_bijectivity():
    """UC-03: Seeded Property Test #1 verifies tokenizer reconstruction and coordinate bijectivity over 250 inputs."""
    rng = random.Random(20261214)
    for _ in range(250):
        sentences = _generate_random_passage(rng)
        passage = "\n".join(sentences)
        _assert_token_bijectivity(passage)
        _assert_coordinate_bijectivity(sentences)


# ---------------------------------------------------------------------------
# 6. Step-7 JS Slice Behavioral Unit Tests via Node (Step 7.5 Task 5.3)
# ---------------------------------------------------------------------------


def test_step7_js_slices_behavioral_unit_contracts_via_node():
    """Exercise LemmaTable, TranslationView, translation-validation, and audio JS slices directly in Node."""
    repo_root = Path(__file__).resolve().parents[2]
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const root = process.argv[1];

const sandbox = {
  console,
  window: {},
  addEventListener: () => {},
  escapeHtml: s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
  AppState: { bootstrap: { ui_config: { audio_rmb_play: true, audio_rmb_source: 'lemma' } } },
  document: {
    addEventListener: () => {},
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  CSS: { escape: s => String(s) },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

for (const rel of [
  'web/js/translation-validation.js',
  'web/js/components/LemmaTable.js',
  'web/js/components/TranslationView.js',
  'web/js/features/audio.js',
]) {
  vm.runInContext(fs.readFileSync(root + '/' + rel, 'utf8'), sandbox, { filename: rel });
}

const tv = sandbox.TranslationValidation;
const lf = sandbox.LemmaFormatters;
const tps = sandbox.TranslationProviderSync;
const ar = sandbox.DeskAudioResolver;

// 1. Ellipsis translations are NOT unfinished; bare legacy Translating... IS unfinished
const res = {
  ellipsisWait: tv.isUnfinishedTranslationText({}, 'Wait...'),
  ellipsisUsw: tv.isUnfinishedTranslationText({}, 'usw...'),
  legacyTranslating: tv.isUnfinishedTranslationText({}, 'Translating...'),
  skeletonMarkup: tv.isUnfinishedTranslationText('<span class="skeleton-loader">Loading</span>'),
  storedErr: tv.isUnfinishedTranslationText('[Translation Error: timeout]'),
  // 2. Unified RMB audio config resolver + DeskAudioResolver parity
  rmbCfgTrue: tv.resolveAudioRmbConfig(
    { AppState: { bootstrap: { ui_config: { audio_rmb_play: true, audio_rmb_source: 'lemma' } } } },
    false,
    'inflection'
  ),
  rmbCfgDefault: tv.resolveAudioRmbConfig({ AppState: { bootstrap: { ui_config: {} } } }, false, 'inflection'),
  audioResolverEnabled: ar.isRmbPlayEnabled(false),
  audioResolverSource: ar.effectiveRmbSource('inflection'),
  // 3. LemmaFormatters tooltips and Owner Decision 4A (zero cached:sqlite tooltip)
  provGoogle: lf.formatProvenanceTooltip('live:google'),
  provCachedSqlite: lf.formatProvenanceTooltip('cached:sqlite'),
  cellTooltipNone: lf.formatTranslationCellTooltip('дом', null),
  genderBadgeM: lf.formatGenderBadge('m'),
  genderBadgeF: lf.formatGenderBadge('f'),
  lemmaTooltipDe: lf.formatLemmaTooltip('Haus', 'n', 'de', 'n.'),
  // 4. TranslationView rewriteSkeletonMarkup handles both <span> and SSR <div> loaders
  rewriteSpan: tps.rewriteSkeletonMarkup(
    '<span class="skeleton-loader" data-skeleton-placeholder="true">Google translating...</span>',
    'Argos translating...',
    'argos'
  ),
  rewriteDiv: tps.rewriteSkeletonMarkup(
    '<div class="skeleton-loader" data-skeleton-placeholder="true">Google translating...</div>',
    'Argos translating...',
    'argos'
  ),
};
process.stdout.write(JSON.stringify(res));
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(repo_root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ellipsisWait"] is False
    assert data["ellipsisUsw"] is False
    assert data["legacyTranslating"] is True
    assert data["skeletonMarkup"] is True
    assert data["storedErr"] is True
    assert data["rmbCfgTrue"] == {"enabled": True, "source": "lemma"}
    assert data["rmbCfgDefault"] == {"enabled": False, "source": "inflection"}
    assert data["audioResolverEnabled"] is True
    assert data["audioResolverSource"] == "lemma"
    assert "Google" in data["provGoogle"]
    assert data["provCachedSqlite"] != "Loaded from session cache (SQLite)"
    assert data["cellTooltipNone"] == "дом"
    assert data["genderBadgeM"] == '<span class="kw-gender kw-gender-m">m</span>'
    assert data["genderBadgeF"] == '<span class="kw-gender kw-gender-f">f</span>'
    assert "das Haus" in data["lemmaTooltipDe"]
    assert "Argos translating..." in data["rewriteSpan"] and "<span" in data["rewriteSpan"]
    assert "Argos translating..." in data["rewriteDiv"] and "<div" in data["rewriteDiv"]


def test_step713_phase3_frontend_validation_watchdog_and_dom_contracts() -> None:
    """Step 7.13 Phase 3: verify provenance, failure settlement, title boundary, storage origin, and watchdog timers."""
    repo_root = Path(__file__).resolve().parents[2]
    node_script = r"""
const fs = require('fs');
const vm = require('vm');
const root = process.argv[1];

const listeners = {};
let timerSeq = 1;
const activeTimers = new Map();
function fakeSetTimeout(fn, delay) {
  const id = timerSeq++;
  activeTimers.set(id, { fn, delay, type: 'timeout' });
  return id;
}
function fakeClearTimeout(id) {
  activeTimers.delete(id);
}
function fakeSetInterval(fn, delay) {
  const id = timerSeq++;
  activeTimers.set(id, { fn, delay, type: 'interval' });
  return id;
}
function fakeClearInterval(id) {
  activeTimers.delete(id);
}

function makeAttrNode(attrs, text, children) {
  const map = Object.assign({}, attrs || {});
  const kids = children || [];
  const classes = new Set((map.class || '').split(/\s+/).filter(Boolean));
  return {
    textContent: text || '',
    classList: { contains: c => classes.has(c), add: c => classes.add(c), remove: c => classes.delete(c) },
    hasAttribute: k => Object.prototype.hasOwnProperty.call(map, k),
    getAttribute: k => (Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null),
    querySelector: sel => {
      if (sel === '[data-provenance]') return kids.find(k => k.hasAttribute('data-provenance')) || null;
      return null;
    },
    querySelectorAll: sel => {
      if (sel === '[data-provenance]') return kids.filter(k => k.hasAttribute('data-provenance'));
      return [];
    },
  };
}

const tdFailedWordTrans = makeAttrNode({ 'data-col': 'word_translation' }, '[FAILED] timeout');
const tdPendingSelf = makeAttrNode({ 'data-col': 'word_translation', 'data-pending': 'true' }, '[FAILED] pending');
const tcNode = makeAttrNode({}, 'HTTP 429 Too Many Requests');
let queriedSelectors = [];

const sandbox = {
  console,
  window: {},
  navigator: { onLine: true },
  location: { protocol: 'http:', origin: 'http://127.0.0.1:18335', href: 'http://127.0.0.1:18335/session/20261218' },
  origin: 'http://127.0.0.1:18335',
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  setInterval: fakeSetInterval,
  clearInterval: fakeClearInterval,
  fetch: () => Promise.resolve({ ok: true }),
  addEventListener: (ev, fn) => {
    listeners[ev] = listeners[ev] || [];
    listeners[ev].push(fn);
  },
  escapeHtml: s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
  AppState: { isFinished: false, rows: {} },
  document: {
    hidden: false,
    body: makeAttrNode({ 'data-zid': '20261218060300' }, ''),
    addEventListener: () => {},
    getElementById: id => (id === 'translation-container' ? tcNode : null),
    querySelector: () => null,
    querySelectorAll: sel => {
      queriedSelectors.push(sel);
      if (sel.indexOf('word_translation') !== -1) return [tdFailedWordTrans, tdPendingSelf];
      return [];
    },
  },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

for (const rel of [
  'web/js/translation-validation.js',
  'web/js/components/TranslationView.js',
  'web/js/services/sse.js',
]) {
  vm.runInContext(fs.readFileSync(root + '/' + rel, 'utf8'), sandbox, { filename: rel });
}

const tv = sandbox.TranslationValidation;
const sl = tv.SkeletonLifecycle;
const tps = sandbox.TranslationProviderSync;

// 1. cellHasProvenance rejects empty/whitespace provenance and accepts trimmed non-empty provenance
const emptyProvCell = makeAttrNode({ 'data-provenance': '' }, '...');
const wsProvCell = makeAttrNode({ 'data-provenance': '   ' }, '...');
const liveProvCell = makeAttrNode({ 'data-provenance': 'live:google' }, '...');
const mixedChildCell = makeAttrNode({}, '...', [
  makeAttrNode({ 'data-provenance': '' }, ''),
  makeAttrNode({ 'data-provenance': 'live:deepl' }, '...'),
]);

const provChecks = {
  emptyUnfinished: tv.isUnfinishedTranslationText(emptyProvCell, '...'),
  wsUnfinished: tv.isUnfinishedTranslationText(wsProvCell, '...'),
  liveUnfinished: tv.isUnfinishedTranslationText(liveProvCell, '...'),
  mixedChildUnfinished: tv.isUnfinishedTranslationText(mixedChildCell, '...'),
};

// 2. countDomTranslationFailures, isCardWordPending, inspectTranslationContainerPending & normalizeCardSkeletons
sandbox._kwWatchdogResolved = false;
const failedCards = [
  { seq_num: 1, sentence_idx: 1, translated_text: 'ok', words: [] },
  {
    seq_num: 2,
    sentence_idx: 2,
    translated_text: '[FAILED] text err',
    words: [
      { row_id: '20', token_order: 0, is_pending: false, translation: 'HTTP 429 Too Many Requests', ipa: '/a/' },
      { row_id: '21', token_order: 1, is_pending: false, translation: '[FAILED] timeout', morphology: 'NOUN' },
      { row_id: '22', token_order: 2, is_pending: false, translation: 'дом', ipa: '/d/' },
    ],
  },
];
const pendingBeforeResolve = sl.countPendingSkeletons(() => failedCards);
const selectorIncludedWordTrans = queriedSelectors.some(s => s.indexOf('td[data-col="word_translation"]') !== -1);
sandbox._kwWatchdogResolved = true;
const pendingAfterResolve = sl.countPendingSkeletons(() => failedCards);
sl.normalizeCardSkeletons('timeout', () => failedCards);
const normalizedWords = failedCards[1].words.map(w => ({
  id: w.row_id,
  trans: w.translation,
  ipa: w.ipa || '',
  morph: w.morphology || '',
}));
const normalizedCardText = failedCards[1].translated_text;

// 3. rewriteSkeletonMarkup preserves data-orig-title and syncs title + data-tooltip on word boundaries
const origWithTitle = '<span class="skeleton-loader" data-orig-title="x" title="Google...">Google...</span>';
const origWithoutTitle = '<span class="skeleton-loader" data-orig-title="x">Google...</span>';
const rewrittenWithTitle = tps.rewriteSkeletonMarkup(origWithTitle, 'Argos...', 'Argos');
const rewrittenWithoutTitle = tps.rewriteSkeletonMarkup(origWithoutTitle, 'Argos...', 'Argos');

// 4. sqlite-state.js hasLegacyStorageOrigin() returns false whenever window.origin === 'null' (data:, file:, about:)
function probeLegacyOrigin(protocol, originVal) {
  let touchedStorage = false;
  const stSandbox = {
    console,
    AbortController,
    performance: { getEntriesByType: () => [] },
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
    location: { protocol, hash: '', href: protocol + '//opaque' },
    origin: originVal,
    history: { replaceState: () => {} },
    crypto: { getRandomValues: arr => { for (let i = 0; i < arr.length; i++) arr[i] = i + 1; return arr; } },
    localStorage: {
      getItem: () => { touchedStorage = true; return null; },
      removeItem: () => { touchedStorage = true; },
    },
    sessionStorage: {
      getItem: () => { touchedStorage = true; return null; },
      removeItem: () => { touchedStorage = true; },
    },
  };
  stSandbox.window = stSandbox;
  stSandbox.globalThis = stSandbox;
  vm.createContext(stSandbox);
  vm.runInContext(
    fs.readFileSync(root + '/web/js/features/sqlite-state.js', 'utf8'),
    stSandbox,
    { filename: 'web/js/features/sqlite-state.js' }
  );
  const client = stSandbox.SqliteState.create({
    zid: '20261218060300',
    connected: true,
    ui: { state_authority: 'sqlite', client_view_enabled: true },
    send: () => Promise.resolve({ active_card: 1, active_tokens: [], revision: 1, browser_imported: false }),
    restore: () => false,
    capture: () => ({ active_card: 1, active_tokens: [] }),
  });
  return client.start().then(() => touchedStorage);
}

// 5. DeskWatchdog: StaleStatusRead retries cleanupOrphanSkeletons on next heartbeat + stopPolling clears focus timer
let cleanupCalls = 0;
let stalePhase = true;
let stripCalls = 0;
let countCallsRun1 = 0;
let countCallsRun2 = 0;
let reconnectCalls = 0;
sandbox.SSEBridge.connect = () => {};
sandbox.SSEBridge.reconnect = () => { reconnectCalls += 1; };
sandbox.SSEBridge.subscribe = () => () => {};
sandbox.SSEBridge.isHttpOriginOrConfiguredBase = () => true;

function makeWatchdogDeps(countFn) {
  return {
    serverUrl: 'http://127.0.0.1:18335',
    fallbackZid: '20261218060300',
    isServerDisabled: () => false,
    readBootstrapTimeoutMs: () => 5000,
    countPendingSkeletons: countFn,
    stripSkeletonPlaceholderNode: () => { stripCalls += 1; },
    readSessionStatus: () => {
      cleanupCalls += 1;
      if (stalePhase) {
        stalePhase = false;
        const err = new Error('stale');
        err.name = 'StaleStatusRead';
        return Promise.reject(err);
      }
      return Promise.resolve({ ok: true, data: { stage: 'error', is_finished: false } });
    },
    isSavePending: () => false,
    isStreamRecoverySyncing: () => false,
    getLastManualStatusAt: () => null,
    backendHeaders: h => h || {},
    getApiToken: () => '',
    updateSyncFeedback: () => {},
  };
}

// Run 1 attaches listeners; Run 2 must refresh activeWatchdogCountPending binding
sandbox.DeskWatchdog.init(makeWatchdogDeps(() => { countCallsRun1 += 1; return 1; }));
sandbox.DeskWatchdog.init(makeWatchdogDeps(() => { countCallsRun2 += 1; return 1; }));
const count1BeforeEvents = countCallsRun1;
const count2BeforeEvents = countCallsRun2;

// Trigger focus -> schedules 150ms focusDebounceTimer -> stopPolling() cancels it before firing
(listeners.focus || []).forEach(fn => fn());
const focusTimersBeforeStop = Array.from(activeTimers.values()).filter(t => t.delay === 150).length;
sandbox.DeskWatchdog.stopPolling();
const focusTimersAfterStop = Array.from(activeTimers.values()).filter(t => t.delay === 150).length;
// Flush any remaining 150ms timers (should be none)
for (const [id, t] of Array.from(activeTimers.entries())) {
  if (t.delay === 150) { activeTimers.delete(id); t.fn(); }
}
const focusBindingUsedRun2 = (countCallsRun2 > count2BeforeEvents) && (countCallsRun1 === count1BeforeEvents);
const pollTimerAfterFocusStop = sandbox._kwSkeletonPollTimer;

// Trigger budget expiry (elapsed = 5000ms < hardCeiling 65000ms) -> call #1 aborts with StaleStatusRead
sandbox._kwAdvanceActiveElapsedMs(5000);
sandbox._kwPollSessionStatus();

Promise.resolve()
  .then(() => new Promise(r => process.nextTick(r)))
  .then(() => new Promise(r => process.nextTick(r)))
  .then(() => {
    const afterStale = {
      isHeartbeat: Boolean(sandbox._kwIsHeartbeat),
      resolved: Boolean(sandbox._kwWatchdogResolved),
      cleanupCalls,
    };
    // Next heartbeat poll at elapsed 8000ms (still < 65000ms) must retry cleanupOrphanSkeletons()
    sandbox._kwAdvanceActiveElapsedMs(3000);
    sandbox._kwPollSessionStatus();
    return new Promise(r => process.nextTick(r))
      .then(() => new Promise(r => process.nextTick(r)))
      .then(() => afterStale);
  })
  .then(async afterStale => {
    const dataNullTouched = await probeLegacyOrigin('data:', 'null');
    const fileNullTouched = await probeLegacyOrigin('file:', 'null');
    const httpValidTouched = await probeLegacyOrigin('http:', 'http://127.0.0.1:18335');
    const out = {
      provChecks,
      pendingBeforeResolve,
      pendingAfterResolve,
      selectorIncludedWordTrans,
      normalizedWords,
      normalizedCardText,
      rewrittenWithTitle,
      rewrittenWithoutTitle,
      storageOrigin: { dataNullTouched, fileNullTouched, httpValidTouched },
      focusDebounce: {
        focusTimersBeforeStop,
        focusTimersAfterStop,
        focusBindingUsedRun2,
        pollTimerAfterFocusStop,
        reconnectCalls,
      },
      staleCleanup: {
        afterStale,
        afterRetryResolved: Boolean(sandbox._kwWatchdogResolved),
        afterRetryCleanupCalls: cleanupCalls,
      },
    };
    process.stdout.write(JSON.stringify(out));
  })
  .catch(err => {
    process.stderr.write(String(err && err.stack || err));
    process.exit(1);
  });
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(repo_root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    # 1. cellHasProvenance non-empty trimmed check
    assert data["provChecks"] == {
        "emptyUnfinished": True,
        "wsUnfinished": True,
        "liveUnfinished": False,
        "mixedChildUnfinished": False,
    }, data["provChecks"]

    # 2. Failure count + direct td pending exclusion + _kwWatchdogResolved suppression + normalization
    # Before resolve: 1 td failure (tdPendingSelf excluded) + 1 tc failure + 2 inactive words + 1 inactive text = 5
    assert data["selectorIncludedWordTrans"] is True
    assert data["pendingBeforeResolve"] == 5, data
    assert data["pendingAfterResolve"] == 0, data
    assert data["normalizedCardText"] == ""
    assert data["normalizedWords"] == [
        {"id": "20", "trans": "", "ipa": "/a/", "morph": ""},
        {"id": "21", "trans": "", "ipa": "", "morph": "NOUN"},
        {"id": "22", "trans": "дом", "ipa": "/d/", "morph": ""},
    ], data["normalizedWords"]

    # 3. Word-boundary title= & data-tooltip sync preserving data-orig-title="x"
    assert 'data-orig-title="x"' in data["rewrittenWithTitle"], data["rewrittenWithTitle"]
    assert 'title="Argos..."' in data["rewrittenWithTitle"], data["rewrittenWithTitle"]
    assert 'data-tooltip="Argos"' in data["rewrittenWithTitle"], data["rewrittenWithTitle"]
    assert 'data-orig-title="x"' in data["rewrittenWithoutTitle"], data["rewrittenWithoutTitle"]
    assert 'title="Argos..."' in data["rewrittenWithoutTitle"], data["rewrittenWithoutTitle"]
    assert 'data-tooltip="Argos"' in data["rewrittenWithoutTitle"], data["rewrittenWithoutTitle"]

    # 4. hasLegacyStorageOrigin() rejects window.origin === 'null' across data: and file:
    assert data["storageOrigin"] == {
        "dataNullTouched": False,
        "fileNullTouched": False,
        "httpValidTouched": True,
    }, data["storageOrigin"]

    # 5. focusDebounceTimer cancelled by stopPolling() + refreshed countPending binding
    assert data["focusDebounce"] == {
        "focusTimersBeforeStop": 1,
        "focusTimersAfterStop": 0,
        "focusBindingUsedRun2": True,
        "pollTimerAfterFocusStop": None,
        "reconnectCalls": 0,
    }, data["focusDebounce"]

    # 6. StaleStatusRead retries cleanupOrphanSkeletons() on next heartbeat poll (#1 stale, #2 retry, #3 post-timeout)
    assert data["staleCleanup"] == {
        "afterStale": {"isHeartbeat": True, "resolved": False, "cleanupCalls": 1},
        "afterRetryResolved": True,
        "afterRetryCleanupCalls": 3,
    }, data["staleCleanup"]
