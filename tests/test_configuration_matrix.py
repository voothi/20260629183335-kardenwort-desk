"""
test_configuration_matrix.py
Verifies pairwise configuration testing across multi-modal modes, providers, themes, and audio engines.
Codifies the protocol defined in configuration-matrix-testing/SKILL.md.
"""

from itertools import combinations, product
import configparser
import sys
import pytest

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
from tests.render_test_support import seed_render_rows
from tests.sqlite_document_support import island


@pytest.fixture(autouse=True)
def mock_async_workers(monkeypatch):
    """Ensure async background subprocesses and sidecars do not spawn during matrix tests."""
    monkeypatch.setattr(kd, "run_progressive_worker_async", lambda *args, **kwargs: None)


def _build_matrix_test_env(
    tmp_path,
    mode: str,
    provider: str,
    theme: str,
    audio: str,
    *,
    zid: str = "20261202063000",
):
    db_path = tmp_path / f"matrix-{zid}.db"

    config = configparser.ConfigParser()
    config.add_section(SEC_SETTINGS)
    config.set(SEC_SETTINGS, "default_language", "de")
    config.set(SEC_SETTINGS, "default_target_language", "ru")

    config.add_section(SEC_STORAGE)
    config.set(SEC_STORAGE, "backend", "sqlite")
    config.set(SEC_STORAGE, "sqlite_path", str(db_path))

    config.add_section(SEC_RENDERING)
    config.set(SEC_RENDERING, "theme", theme)
    config.set(SEC_RENDERING, "highlight_engine", "hover_highlight")
    config.set(SEC_RENDERING, "display_mode", "monolithic")

    config.add_section(SEC_SENTENCES_MODE)
    config.set(
        SEC_SENTENCES_MODE,
        "enabled",
        "true" if mode in ("multi", "sentences", "overview") else "false",
    )
    config.set(SEC_SENTENCES_MODE, "delivery_mode", "container")
    config.set(SEC_SENTENCES_MODE, "multi_mode_sentence_decomposition", "true")

    config.add_section(SEC_TRANSLATION)
    config.set(SEC_TRANSLATION, "provider", provider)

    config.add_section(SEC_PIPELINE)
    config.set(SEC_PIPELINE, "text_base_provider", provider)
    config.set(SEC_PIPELINE, "lemma_base_provider", provider)
    config.set(SEC_PIPELINE, "progressive_text_translation", "false")

    config.add_section(SEC_TRIGGERS)
    config.set(SEC_TRIGGERS, "run_text_translation", "manual")
    config.set(SEC_TRIGGERS, "run_lemma_base_translation", "manual")
    config.set(SEC_TRIGGERS, "run_lemma_enrichment", "manual")

    config.add_section(SEC_AUDIO)
    config.set(SEC_AUDIO, "playback_engine", audio)

    config.add_section(SEC_TOKEN_MAPPINGS)
    config.set(SEC_TOKEN_MAPPINGS, "enabled", "true")
    config.set(SEC_TOKEN_MAPPINGS, "apostrophe_chars", "', ’, ‘, `, ´, ʼ")
    config.set(SEC_TOKEN_MAPPINGS, "split_gap_limit", "3")

    config.add_section(SEC_CLASSIFICATION)
    config.set(SEC_CLASSIFICATION, "enabled", "false")

    config.add_section(SEC_LANGUAGES)
    config.set(SEC_LANGUAGES, "de_prompt", "de_prompt")
    config.set(SEC_LANGUAGES, "en_prompt", "en_prompt")

    mapping = configparser.ConfigParser()
    mapping.optionxform = str
    mapping.add_section("fields")
    for field_name in (
        "TokenOrder",
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordDestination",
        "WordSourcePOS",
        "WordSourceMorphologyAI",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "DeskSelected",
    ):
        mapping.set("fields", field_name, "")
    mapping.add_section("desk_columns")
    mapping.set("desk_columns", "WordSource", "lemma")
    mapping.set("desk_columns", "WordSourceInflectedForm", "inflected")
    mapping.set("desk_columns", "WordDestination", "word_translation")
    mapping.set("desk_columns", "WordSourceMorphologyAI", "morphology")
    mapping.add_section("roles")
    mapping.set("roles", "lemma", "WordSource")
    mapping.set("roles", "inflected", "WordSourceInflectedForm")
    mapping.set("roles", "word_translation", "WordDestination")
    mapping.set("roles", "sentence_index", "SentenceSourceIndex")
    mapping.set("roles", "sentence_source", "SentenceSource")
    mapping.set("roles", "sentence_destination", "SentenceDestination")

    mapping_file = tmp_path / "mapping.ini"
    with open(mapping_file, "w", encoding="utf-8") as f:
        mapping.write(f)

    resolved_paths = {
        "base_dir": tmp_path,
        "kardenwort_workspace": tmp_path,
        "results_dir": tmp_path,
        "anki_mapping_file": str(mapping_file),
        "kardenwort_python": sys.executable,
        "sqlite_db_path": db_path,
        "storage_backend": "sqlite",
    }

    source_text = "Der Hund schläft. Die Katze wacht."
    headers = [
        "TokenOrder",
        "Quotation",
        "WordSource",
        "WordSourceInflectedForm",
        "WordDestination",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "DeskSelected",
    ]
    rows = [
        ["0", "Hund", "Hund", "Hund", "собака", "1", "Der Hund schläft.", "Собака спит.", "1"],
        ["1", "Katze", "Katze", "Katze", "кошка", "2", "Die Katze wacht.", "Кошка бодрствует.", "0"],
    ]
    seed_render_rows(
        config,
        resolved_paths,
        zid,
        source_text,
        "de",
        headers,
        rows,
        text_mode=mode,
    )

    return config, resolved_paths, source_text


# 18 Pairwise Covering Combinations across canonical axes:
# - Mode: single, multi, sentences, overview (container / browser host)
# - Provider: google, deepl, argos, intellifiller
# - Theme: dark, light, white, compact
# - Audio [audio] playback_engine: anki_tts_cli, browser_tts, stateless_gtts
PAIRWISE_CONFIG_MATRIX = [
    ("multi", "intellifiller", "light", "anki_tts_cli"),
    ("single", "google", "dark", "anki_tts_cli"),
    ("single", "deepl", "light", "browser_tts"),
    ("single", "argos", "white", "stateless_gtts"),
    ("multi", "google", "white", "browser_tts"),
    ("multi", "deepl", "dark", "stateless_gtts"),
    ("sentences", "google", "light", "stateless_gtts"),
    ("sentences", "deepl", "white", "anki_tts_cli"),
    ("sentences", "argos", "dark", "browser_tts"),
    ("overview", "argos", "compact", "anki_tts_cli"),
    ("single", "intellifiller", "compact", "browser_tts"),
    ("overview", "intellifiller", "dark", "stateless_gtts"),
    ("multi", "google", "compact", "stateless_gtts"),
    ("overview", "google", "light", "browser_tts"),
    ("multi", "argos", "light", "anki_tts_cli"),
    ("sentences", "deepl", "compact", "anki_tts_cli"),
    ("sentences", "intellifiller", "white", "anki_tts_cli"),
    ("overview", "deepl", "white", "anki_tts_cli"),
]


@pytest.mark.parametrize("mode,provider,theme,audio", PAIRWISE_CONFIG_MATRIX)
def test_configuration_matrix_pairwise_rendering(tmp_path, mode, provider, theme, audio):
    """
    Verifies that every pairwise combination of canonical display mode, provider,
    visual theme, and audio playback_engine initializes via SQLite and renders cleanly.
    """
    zid = "20261202063001"
    config, resolved_paths, source_text = _build_matrix_test_env(
        tmp_path=tmp_path,
        mode=mode,
        provider=provider,
        theme=theme,
        audio=audio,
        zid=zid,
    )

    html_out = kd.run_render_flow(
        text=source_text,
        language="de",
        zid=zid,
        text_mode=mode,
        config=config,
        resolved_paths=resolved_paths,
        theme=theme,
        tsv_path=zid,
        spawn_children=False,
        wordfill_cfg={"enabled": False},
    )

    assert html_out is not None
    assert len(html_out) > 0
    assert f"theme-{theme}" in html_out
    assert "source-container" in html_out or "source-text" in html_out
    assert "lemma-table" in html_out

    ui_cfg = island(html_out, "ui-config")
    boot = island(html_out, "kardenwort-bootstrap")
    token_map = island(html_out, "token-map")
    session_data = island(html_out, "session-data")

    assert ui_cfg["storage_backend"] == "sqlite"
    assert ui_cfg["state_authority"] == "sqlite"
    assert session_data["theme"] == theme
    assert ui_cfg["audio_playback_engine"] == audio
    assert isinstance(token_map, list) and len(token_map) > 0
    assert session_data["zid"] == zid

    if mode in ("multi", "sentences", "overview"):
        assert len(boot.get("sentence_cards", [])) >= 3

    assert list(tmp_path.glob("*.tsv")) == []


@pytest.mark.parametrize("theme", ["dark", "light", "white", "compact"])
def test_configuration_matrix_browser_themes_and_canonical_scenario(page, tmp_path, theme):
    """
    Verifies live browser hydration, token table initialization, and highlight overlays
    with storage=sqlite, mode=multi, provider=intellifiller, and playback_engine=anki_tts_cli
    across all 4 canonical themes including compact.
    """
    zid = "20261202063002"
    config, resolved_paths, source_text = _build_matrix_test_env(
        tmp_path=tmp_path,
        mode="multi",
        provider="intellifiller",
        theme=theme,
        audio="anki_tts_cli",
        zid=zid,
    )

    html_out = kd.run_render_flow(
        text=source_text,
        language="de",
        zid=zid,
        text_mode="multi",
        config=config,
        resolved_paths=resolved_paths,
        theme=theme,
        tsv_path=zid,
        spawn_children=False,
        wordfill_cfg={"enabled": False},
    )

    pageerrors = []
    page.on("pageerror", lambda err: pageerrors.append(str(err)))
    page.set_content(html_out)
    page.wait_for_selector("#lemma-table tbody tr[data-row-id]")
    page.wait_for_selector("#source-container span.word")

    assert pageerrors == []
    assert page.evaluate("theme => document.body.classList.contains('theme-' + theme)", theme) is True
    assert page.evaluate("window.__CONFIG__.storage_backend") == "sqlite"
    assert page.evaluate("window.__CONFIG__.state_authority") == "sqlite"
    assert page.evaluate("window.__CONFIG__.audio_playback_engine") == "anki_tts_cli"
    assert page.evaluate("window.WorkspaceTabs.getCards().length") >= 3

    page.evaluate("window.WorkspaceTabs.switchToTab(3)")
    katze_span = page.locator('#source-container span.word:has-text("Katze")').first
    katze_span.click()
    assert "highlight-orange-active" in (katze_span.get_attribute("class") or "")


def test_orthogonal_key_independence(tmp_path):
    """
    Verifies that mutating any configuration dimension (e.g. theme) strictly
    preserves orthogonal dimensions (e.g. provider, audio playback_engine, storage, delivery_mode).
    """
    config, _, _ = _build_matrix_test_env(
        tmp_path=tmp_path,
        mode="multi",
        provider="google",
        theme="dark",
        audio="anki_tts_cli",
        zid="20261202063003",
    )

    initial_provider = config.get(SEC_TRANSLATION, "provider")
    initial_audio = config.get(SEC_AUDIO, "playback_engine")
    initial_storage = config.get(SEC_STORAGE, "backend")
    initial_delivery = config.get(SEC_SENTENCES_MODE, "delivery_mode")
    initial_lang = config.get(SEC_SETTINGS, "default_language")

    config.set(SEC_RENDERING, "theme", "compact")

    assert config.get(SEC_RENDERING, "theme") == "compact"
    assert config.get(SEC_TRANSLATION, "provider") == initial_provider
    assert config.get(SEC_AUDIO, "playback_engine") == initial_audio
    assert config.get(SEC_STORAGE, "backend") == initial_storage == "sqlite"
    assert config.get(SEC_SENTENCES_MODE, "delivery_mode") == initial_delivery == "container"
    assert config.get(SEC_SETTINGS, "default_language") == initial_lang
    assert not config.has_option(SEC_AUDIO, "player")


def test_configuration_matrix_contains_every_axis_pair():
    axes = [{row[index] for row in PAIRWISE_CONFIG_MATRIX} for index in range(4)]
    assert axes == [
        {"single", "multi", "sentences", "overview"},
        {"google", "deepl", "argos", "intellifiller"},
        {"dark", "light", "white", "compact"},
        {"anki_tts_cli", "browser_tts", "stateless_gtts"},
    ]
    for first, second in combinations(range(4), 2):
        expected = set(product(axes[first], axes[second]))
        actual = {(row[first], row[second]) for row in PAIRWISE_CONFIG_MATRIX}
        assert actual == expected, (first, second, expected - actual)
