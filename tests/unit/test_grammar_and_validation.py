"""Canonical pure unit suite for grammar metadata, POS ordering, validation, and b64util (UC-01, UC-04, UC-06)."""
from __future__ import annotations

import io
import json
import wave

import pytest

import b64util
import kardenwort_audio as audio_contract
import kardenwort_desk as desk
import kardenwort_grammar as grammar
import kardenwort_translation_validation as tv


# ---------------------------------------------------------------------------
# 1. Grammar metadata, gender normalization, and tooltips (UC-01, UC-04)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("m", "m"),
        ("m.", "m"),
        ("masc", "m"),
        ("Masculine", "m"),
        ("der", "m"),
        ("f", "f"),
        ("f.", "f"),
        ("fem", "f"),
        ("FEMININE", "f"),
        ("die", "f"),
        ("n", "n"),
        ("n.", "n"),
        ("neut", "n"),
        ("neuter", "n"),
        ("das", "n"),
        (None, None),
        ("", None),
        ("   ", None),
        ("none", None),
        ("None", None),
        ("null", None),
        ("n/a", None),
        ("-", None),
        ("plural", None),
    ],
)
def test_normalize_gender_code_aliases_and_non_nouns(raw, expected):
    """UC-04: Gender normalization canonicalizes German noun codes and maps non-noun placeholders to None."""
    assert grammar.normalize_gender_code(raw) == expected


@pytest.mark.parametrize(
    "lemma,gender_code,expected",
    [
        ("Realismus", "m", "-ismus"),
        ("Frühling", "m", "-ling"),
        ("Geschäftspartner", "m", "-partner"),
        ("Demonstrant", "m", "-ant"),
        ("Student", "m", "-ent"),
        ("Journalist", "m", "-ist"),
        ("Motor", "m", "-or"),
        ("Freundschaft", "f", "-schaft"),
        ("Freiheit", "f", "-heit"),
        ("Möglichkeit", "f", "-keit"),
        ("Übung", "f", "-ung"),
        ("Nation", "f", "-ion"),
        ("Realität", "f", "-tät"),
        ("Lehrerin", "f", "-in"),
        ("Mädchen", "n", "-chen"),
        ("Fräulein", "n", "-lein"),
        ("Instrument", "n", "-ment"),
        ("Eigentum", "n", "-tum"),
        ("Museum", "n", "-um"),
        # Excluded non-agent -in / -ent stems
        ("Kinn", "f", None),
        ("Benzin", "f", None),
        ("Berlin", "f", None),
        ("Moment", "m", None),
        ("Dokument", "m", None),
        ("Argument", "m", None),
        # Minimum-length and mismatched-gender guards
        ("in", "f", None),
        ("um", "n", None),
        ("Freiheit", "m", None),
        ("", "f", None),
        (None, "m", None),
    ],
)
def test_detect_german_gender_suffix_rules_and_exclusions(lemma, gender_code, expected):
    """UC-01: German derivational suffix detection honors exclusions, length thresholds, and gender alignment."""
    assert grammar.detect_german_gender_suffix(lemma, gender_code) == expected


@pytest.mark.parametrize(
    "lemma,gender,lang,pos,expected",
    [
        ("Hund", "m", "de", None, "der Hund"),
        ("Katze", "f", "de", None, "die Katze"),
        ("Haus", "n", "de", None, "das Haus"),
        ("Hund", "masc.", "de", "n.", "der Hund"),
        ("Katze", "die", "de", "NOUN", "die Katze"),
        ("der Hund", "m", "de", "n.", "der Hund"),
        ("der", "m", "de", "art.", "der"),
        ("die", "f", "de", "art.", "die"),
        ("das", "n", "de", None, "das"),
        ("er", "m", "de", "pron.", "er"),
        ("sie", "f", "de", None, "sie"),
        ("laufen", "m", "de", "v.", "laufen"),
        ("schnell", "n", "de", "adv.", "schnell"),
        ("dog", "m", "en", "n.", "dog"),
        ("maison", "f", "fr", "n.", "maison"),
        ("", "m", "de", "n.", ""),
    ],
)
def test_format_lemma_article_tooltip_pos_and_language_gating(lemma, gender, lang, pos, expected):
    """UC-01: Lemma article tooltip prepends der/die/das only for German nominal headwords."""
    assert grammar.format_lemma_article_tooltip(lemma, gender=gender, lang=lang, pos=pos) == expected


def test_format_pos_gender_tooltips_badges_and_grammar_payload():
    """UC-01: POS/gender tooltips, gender badges, AI provenance detection, and JSON grammar payload."""
    assert grammar.format_pos_tooltip("n.") == "Noun"
    assert grammar.format_pos_tooltip("PROPN") == "Noun"
    assert grammar.format_pos_tooltip("AUX") == "Verb"
    assert grammar.format_pos_tooltip("ADP") == "Preposition"
    assert grammar.format_pos_tooltip("DET") == "Article"
    assert grammar.format_pos_tooltip("CCONJ") == "Conjunction"
    assert grammar.format_pos_tooltip("art., pron.") == "Article, Pronoun"
    assert grammar.format_pos_tooltip("") == ""

    assert grammar.format_gender_tooltip("m", "Hund") == "Masculine"
    assert grammar.format_gender_tooltip("f", "Freiheit") == "Feminine (Suffix: -heit)"
    assert grammar.format_gender_tooltip("n", "Haus", provenance="live:intellifiller") == (
        "Neuter (AI: IntelliFiller)"
    )
    assert grammar.format_gender_tooltip("f", "Freiheit", provenance="live:ai") == (
        "Feminine (AI: IntelliFiller · Suffix: -heit)"
    )
    assert grammar.format_gender_tooltip("unknown", "Haus") == ""

    assert grammar.format_gender_badge("m") == '<span class="kw-gender kw-gender-m">m</span>'
    assert grammar.format_gender_badge("f.") == '<span class="kw-gender kw-gender-f">f</span>'
    assert grammar.format_gender_badge("das") == '<span class="kw-gender kw-gender-n">n</span>'
    assert grammar.format_gender_badge("none") == ""

    assert grammar.is_ai_provenance("live:intellifiller") is True
    assert grammar.is_ai_provenance("ai") is True
    assert grammar.is_ai_provenance("live:ai") is True
    assert grammar.is_ai_provenance("live:google") is False
    assert grammar.is_ai_provenance("corpus:wordfill") is False
    assert grammar.is_ai_provenance(None) is False

    payload = grammar.get_grammar_payload()
    expected_keys = {
        "pos_full_name_map",
        "gender_full_name_map",
        "german_articles",
        "german_pronouns",
        "noun_tags",
        "non_noun_tags",
        "suffixes_masculine",
        "suffixes_feminine",
        "suffixes_neuter",
        "suffix_excluded_in",
        "suffix_excluded_ent",
    }
    assert set(payload) == expected_keys
    assert json.loads(json.dumps(payload)) == payload


# ---------------------------------------------------------------------------
# 2. POS display order, normalization, and pure Desk linguistic helpers (UC-01)
# ---------------------------------------------------------------------------


def test_pos_display_order_sort_and_normalization():
    """UC-01: POS display ordering places art./pron./det./prep. before alphabetical remaining tags."""
    assert desk.POS_DISPLAY_ORDER == {"art.": 0, "pron.": 1, "det.": 2, "prep.": 3}
    assert desk.sort_pos_tags(["v.", "n.", "prep.", "art.", "adj.", "pron.", "det."]) == [
        "art.",
        "pron.",
        "det.",
        "prep.",
        "adj.",
        "n.",
        "v.",
    ]
    assert desk.normalize_pos_tag("NOUN") == "n."
    assert desk.normalize_pos_tag("VERB, NOUN") == "v., n."
    assert desk.normalize_pos_tag("art.") == "art."
    assert desk.normalize_pos_tag("") == ""
    assert desk.normalize_pos_tag(None) == ""


def test_pure_desk_linguistic_helpers_and_tooltips():
    """UC-01/UC-04: Pure bracket sanitizer, sequential aggregator, classification tooltip, and inflected bolding."""
    assert desk.sanitize_bracketed_field("[Haus]") == "Haus"
    assert desk.sanitize_bracketed_field("Er [geht] nach Hause") == "Er geht nach Hause"
    assert desk.sanitize_bracketed_field("") == ""
    assert desk.sanitize_bracketed_field(None) == ""

    aggregated = desk.aggregate_sequential_distinct(
        [(2, "во время, В"), (1, "в"), (3, "при")],
        delimiter=", ",
        split_subtokens=True,
    )
    assert aggregated == "в, во время, при"
    assert desk.aggregate_sequential_distinct([]) == ""

    assert desk.format_classification_tooltip("oxford:B2") == "Oxford: B2"
    assert desk.format_classification_tooltip("A1", role="ClassificationGoethe") == "Goethe: A1"
    assert desk.format_classification_tooltip("") == ""

    assert desk.to_unicode_bold("Cat") == "\U0001D5D6\U0001D5EE\U0001D601"
    sent_de = "Er steht jeden Tag früh auf."
    tip_sep = desk.format_inflected_sentence_tooltip(sent_de, "aufstehen + steht auf", token_order="0")
    lines = tip_sep.split("\n")
    assert lines[0] == desk.to_unicode_bold("aufstehen + steht auf")
    assert lines[1] == f"Er {desk.to_unicode_bold('steht')} jeden Tag früh {desk.to_unicode_bold('auf')}."

    slug = "20261009000137-harden-bifurcated-failover-and-task-scoped-cooldowns"
    sent_slug = f"Archive with /opsx:archive {slug}."
    tip_slug = desk.format_inflected_sentence_tooltip(sent_slug, slug, lemma="task")
    assert desk.to_unicode_bold("task") in tip_slug.split("\n")[1]
    assert desk.to_unicode_bold("20261009000137") not in tip_slug.split("\n")[1]


# ---------------------------------------------------------------------------
# 3. Stored translation validation vs ordinary prose (UC-06)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected_rate_limit,expected_failure",
    [
        ("HTTP 429 Too Many Requests", True, True),
        ("  http 429 too many requests  ", True, True),
        ("Error calling Gemini API: HTTP 429 Too Many Requests", True, True),
        ("Error calling provider: HTTP 429", True, True),
        ("[FAILED]", False, True),
        ("[Error: provider timeout]", False, True),
        ("[Translation Error: upstream reset]", False, True),
        # Ordinary prose, lesson text, and ellipsis translations must NEVER be flagged
        ("house", False, False),
        ("Wait...", False, False),
        ("usw...", False, False),
        ("HTTP", False, False),
        ("429", False, False),
        ("HTTP 429", False, False),
        ("HTTP 429 error code", False, False),
        ("See HTTP 429 Too Many Requests in the manual", False, False),
        ("Error calling a friend", False, False),
        ("HTTP 404 Not Found", False, False),
        ("", False, False),
        (None, False, False),
        (429, False, False),
    ],
)
def test_translation_validation_distinguishes_failures_from_prose(
    value,
    expected_rate_limit,
    expected_failure,
):
    """UC-06: Whole-field 429 and failure markers are classified strictly without false positives on prose."""
    assert tv.is_stored_rate_limit_failure(value) is expected_rate_limit
    assert tv.is_stored_translation_failure(value) is expected_failure


def test_unfinished_translation_and_non_mutating_sanitization():
    """UC-06: Unfinished detection covers empty/skeleton/failed cells; projection sanitization never mutates input."""
    assert tv.is_unfinished_translation(None) is True
    assert tv.is_unfinished_translation("   ") is True
    assert tv.is_unfinished_translation('<span class="skeleton-loader"></span>') is True
    assert tv.is_unfinished_translation("HTTP 429 Too Many Requests") is True
    assert tv.is_unfinished_translation("[Translation Error: timeout]") is True
    assert tv.is_unfinished_translation("Wait...") is False
    assert tv.is_unfinished_translation("See HTTP 429 Too Many Requests in the manual") is False

    row = ["Haus", "[FAILED]", "дом"]
    assert tv.is_field_empty(row, -1) is True
    assert tv.is_field_empty(row, 5) is True
    assert tv.is_field_empty(row, 1) is True
    assert tv.is_field_empty(row, 2) is False
    assert tv.is_field_empty(None, 0) is True

    assert tv.sanitize_translation_value(None) == ""
    assert tv.sanitize_translation_value("HTTP 429 Too Many Requests") == ""
    assert tv.sanitize_translation_value("Wait...") == "Wait..."

    original = {
        "0": {"trans": "HTTP 429 Too Many Requests", "pos": "n."},
        "1": {"trans": "дом", "pos": "n."},
        "meta": "keep",
    }
    sanitized = tv.sanitize_occurrence_translations(original)
    assert sanitized["0"]["trans"] == ""
    assert sanitized["1"]["trans"] == "дом"
    assert sanitized["meta"] == "keep"
    # Verify original storage dict was NOT mutated
    assert original["0"]["trans"] == "HTTP 429 Too Many Requests"
    assert tv.sanitize_occurrence_translations("not-a-dict") == "not-a-dict"


# ---------------------------------------------------------------------------
# 4. Base64 IPC codec (UC-01)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "plain ascii",
        "Haus, Äpfel, GROẞE, дом, ёлка",
        '{"zid":"20261214222022","text":"Line 1\\nLine 2","ok":true}',
        "tab\tseparated\r\nmultiline & symbols <>\"'",
    ],
)
def test_b64util_utf8_roundtrip_and_ascii_output(payload):
    """UC-01: Base64 IPC helper round-trips UTF-8 payloads cleanly through pure ASCII strings."""
    encoded = b64util.encode(payload)
    assert isinstance(encoded, str)
    assert encoded.isascii()
    assert b64util.decode(encoded) == payload


def test_b64util_none_handling():
    """UC-01: Base64 IPC helper normalizes None inputs to empty strings."""
    assert b64util.encode(None) == ""
    assert b64util.decode(None) == ""


# ---------------------------------------------------------------------------
# 5. Pure audio request and bounded media contracts (UC-10, Step 7.5 Task 5.3)
# ---------------------------------------------------------------------------


def _make_pcm_wav(frames: int = 80) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as media:
        media.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        media.writeframes(b"\x00\x00" * frames)
    return buf.getvalue()


def _make_valid_mp3_frame() -> bytes:
    # MPEG1 Layer III, 128 kbps (bitrate index 9), 44100 Hz (rate index 0), no padding -> 417 bytes
    header = (0x7FF << 21) | (3 << 19) | (1 << 17) | (1 << 16) | (9 << 12) | (0 << 10)
    size = audio_contract.mp3_frame_size(header)
    assert size == 417
    return header.to_bytes(4, "big") + (b"\x00" * (size - 4))


def test_audio_playback_engine_and_request_contracts():
    """UC-10: playback_engine, audio_request, and checked_text validate inputs fail-fast."""
    assert audio_contract.playback_engine(None) == "anki_tts_cli"
    assert audio_contract.playback_engine("   ") == "anki_tts_cli"
    assert audio_contract.playback_engine("BROWSER_TTS") == "browser_tts"
    assert audio_contract.playback_engine("stateless_gtts") == "stateless_gtts"
    with pytest.raises(audio_contract.AudioError) as bad_eng:
        audio_contract.playback_engine("invalid_engine")
    assert bad_eng.value.code == "CONFIGURATION_ERROR"

    assert audio_contract.audio_request({"text": "  Haus  ", "language": "de-DE"}) == ("Haus", "de-DE")
    assert audio_contract.audio_request({"text": "Tree", "lang": "en"}) == ("Tree", "en")
    with pytest.raises(audio_contract.AudioError) as non_dict:
        audio_contract.audio_request(["not-a-dict"])
    assert non_dict.value.code == "INVALID_PAYLOAD"
    with pytest.raises(audio_contract.AudioError) as empty_txt:
        audio_contract.audio_request({"text": "   ", "language": "de"})
    assert empty_txt.value.code == "MISSING_FIELD"
    with pytest.raises(audio_contract.AudioError) as nul_txt:
        audio_contract.audio_request({"text": "Ha\x00us", "language": "de"})
    assert nul_txt.value.code == "INVALID_PAYLOAD"
    with pytest.raises(audio_contract.AudioError) as long_txt:
        audio_contract.checked_text("a" * (audio_contract.MAX_TEXT + 1))
    assert long_txt.value.code == "INVALID_PAYLOAD"
    with pytest.raises(audio_contract.AudioError) as bad_lang:
        audio_contract.audio_request({"text": "Haus", "language": "bad lang!"})
    assert bad_lang.value.code == "INVALID_PAYLOAD"


def test_audio_wav_mp3_and_bounded_media_type_contracts():
    """UC-10: wav_type, mp3_type (with ID3v2/ID3v1 TAG), and media_type reject corrupt/oversize payloads."""
    wav_bytes = _make_pcm_wav()
    assert audio_contract.wav_type(wav_bytes) == "audio/wav"
    assert audio_contract.media_type(wav_bytes) == "audio/wav"
    with pytest.raises(audio_contract.AudioError):
        audio_contract.wav_type(b"RIFFtruncated")
    with pytest.raises(audio_contract.AudioError):
        audio_contract.wav_type(_make_pcm_wav(frames=0))

    frame = _make_valid_mp3_frame()
    assert audio_contract.mp3_type(frame) == "audio/mpeg"
    assert audio_contract.media_type(frame) == "audio/mpeg"

    # ID3v2 header (size = 4 synchsafe bytes -> 12 bytes payload) + frame + 128-byte ID3v1 TAG
    id3_header = b"ID3\x03\x00\x00\x00\x00\x00\x0c" + (b"\x00" * 12)
    id3v1_tag = b"TAG" + (b"\x00" * 125)
    assert audio_contract.id3_offset(id3_header + frame) == 22
    assert audio_contract.media_type(id3_header + frame + id3v1_tag) == "audio/mpeg"

    with pytest.raises(audio_contract.AudioError):
        audio_contract.id3_offset(b"ID3\x03\x00\x00\x80\x00\x00\x00")
    with pytest.raises(audio_contract.AudioError):
        audio_contract.mp3_header(0x00000000)
    with pytest.raises(audio_contract.AudioError):
        audio_contract.mp3_type(frame[:-2])
    with pytest.raises(audio_contract.AudioError):
        audio_contract.media_type(b"")
    with pytest.raises(audio_contract.AudioError):
        audio_contract.media_type(b"\x00" * (audio_contract.MAX_BYTES + 1))
