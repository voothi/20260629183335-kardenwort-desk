"""Canonical pure unit suite for preference, state, theme, boundary, and config invariants (UC-09, UC-01, UC-03)."""
from __future__ import annotations

import configparser
import itertools
from pathlib import Path

import pytest

import kardenwort_configuration as cfg_patch
import kardenwort_desk as desk
from kardenwort_preference_contract import configured_preferences, parse_preference_command
import kardenwort_restore_projection as restore_proj
import kardenwort_state_contract as state_contract
import kardenwort_theme as theme_contract
from tests.schema_validator import assert_dataclass_schema_parity, validate_dataclass


# ---------------------------------------------------------------------------
# 1. Preference contract (kardenwort_preference_contract, UC-09)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("false", False),
        ("no", False),
        ("off", False),
        ("0", False),
        (0, False),
        (False, False),
        (" true ", True),
        ("YES", True),
        ("on", True),
        (1, True),
    ],
)
def test_preference_boolean_vocabulary_normalization(value, expected):
    """UC-09.2: Explicit boolean vocabulary normalizes deterministically for preference commands."""
    cmd = parse_preference_command({"section": "rendering", "key": "filter_selected_only", "value": value})
    assert cmd.section == "rendering"
    assert cmd.key == "filter_selected_only"
    assert cmd.selected is expected
    assert cmd.value == ("true" if expected else "false")


@pytest.mark.parametrize(
    "key,value,expected_section,expected_selected",
    [
        ("auto_save_on_edit", True, "ui", True),
        ("auto_save_on_close", "off", "ui", False),
        ("highlight_same_lemma", "yes", "rendering", True),
        ("auto_inject_updates", "1", "rendering", True),
        ("theme", "light", "ui", "light"),
        ("theme", "compact", "ui", "compact"),
        ("default_zoom", "125", "rendering", 125),
        ("default_zoom", 10, "rendering", 10),
        ("default_zoom", 500, "rendering", 500),
        ("default_language", "en-US", "settings", "en-us"),
    ],
)
def test_preference_omitted_section_and_alias_forms(key, value, expected_section, expected_selected):
    """UC-09.2: Keyed and alias preference commands infer canonical sections and normalize values."""
    keyed = parse_preference_command({"key": key, "value": value})
    assert (keyed.section, keyed.key, keyed.selected) == (expected_section, key, expected_selected)
    aliased = parse_preference_command({f" {key.upper()} ": value})
    assert (aliased.section, aliased.key, aliased.selected) == (expected_section, key, expected_selected)


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        True,
        "true",
        {},
        {"filter_selected_only": True, "highlight_same_lemma": True},
        {"section": [], "key": "filter_selected_only", "value": True},
        {"section": "rendering", "key": ["filter_selected_only"], "value": True},
        {"key": None, "theme": "light"},
        {"key": "theme"},
        {"section": "rendering", "key": "theme", "value": "light"},
        {"section": "ui", "default_zoom": 125},
        {"key": "unknown_pref", "value": "x"},
        {"key": "default_language", "value": "und"},
        {"key": "default_language", "value": "123"},
        {"key": "default_zoom", "value": True},
        {"key": "default_zoom", "value": 9},
        {"key": "default_zoom", "value": 501},
        {"key": "theme", "value": "neon"},
    ],
)
def test_preference_command_rejects_malformed_or_disallowed_inputs(body):
    """UC-09.2: Malformed, ambiguous, out-of-range, or undetermined-language preference payloads fail fast."""
    with pytest.raises(ValueError):
        parse_preference_command(body)


def test_configured_preferences_defaults_and_overrides():
    """UC-09.2: configured_preferences reads typed defaults and overrides from in-memory ConfigParser."""
    cp = configparser.ConfigParser()
    cp.read_dict(
        {
            "ui": {"theme": "light"},
            "rendering": {"default_zoom": "140"},
            "settings": {"default_language": "en"},
        }
    )
    resolved = configured_preferences(cp)
    assert resolved["theme"] == "light"
    assert resolved["default_zoom"] == 140
    assert resolved["default_language"] == "en"
    assert resolved["auto_save_on_close"] is True
    assert resolved["highlight_same_lemma"] is False


# ---------------------------------------------------------------------------
# 2. Client view state & theme contracts (UC-01, UC-03, UC-09)
# ---------------------------------------------------------------------------


def test_state_contract_client_and_occurrence_identities():
    """UC-01/UC-07: Client view state enforces 32-hex client IDs and positive occurrence coordinates."""
    valid_id = "0123456789abcdef" * 2
    assert state_contract.client_identity(valid_id) == valid_id
    for bad_id in ("", "ABCDEF" + "0" * 26, "a" * 31, "a" * 33, "g" * 32, 123, None):
        with pytest.raises(ValueError):
            state_contract.client_identity(bad_id)

    assert state_contract.occurrence_identity({"sentence_idx": 1, "token_order": 0}) == (1, 0)
    assert state_contract.occurrence_identity({"sentence_idx": "3", "token_order": "12"}) == (3, 12)
    for bad_occ in (
        "not-a-dict",
        {"sentence_idx": 0, "token_order": 0},
        {"sentence_idx": -1, "token_order": 0},
        {"sentence_idx": 1, "token_order": -1},
        {"sentence_idx": True, "token_order": 0},
        {"sentence_idx": 1, "token_order": False},
        {"sentence_idx": 1},
        {"sentence_idx": "١", "token_order": "0"},
    ):
        with pytest.raises(ValueError):
            state_contract.occurrence_identity(bad_occ)


def test_theme_contract_validation_resolution_and_style_generation():
    """UC-03.4: Theme color validator accepts safe CSS colors, resolves aliases, and blocks CSS injection."""
    valid_colors = (
        "#fff",
        "#1234",
        "#1a2b3c",
        "#1a2b3c80",
        "rgb(10, 20, 30)",
        "rgba(10, 20, 30, 0.5)",
        "hsl(120, 50%, 40%)",
        "transparent",
    )
    for good in valid_colors:
        assert theme_contract.validate_color(good) == good

    for bad in ("red; background: url(x)", "<script>", "#12345", "javascript:alert(1)", "notacolor"):
        with pytest.raises(ValueError):
            theme_contract.validate_color(bad)

    cp = configparser.ConfigParser()
    cp.read_dict(
        {
            "theme_dark": {"bg_color": "#111111", "text_color": "#eeeeee"},
            "theme_light": {"bg_color": "#ffffff", "row_hover": "rgba(0, 0, 0, 0.05)"},
        }
    )
    dark_colors = theme_contract.resolve_theme_colors(cp, "dark")
    assert dark_colors["bg-color"] == "#111111"
    assert dark_colors["bg-primary"] == "#111111"
    assert dark_colors["text-main"] == "#eeeeee"

    light_colors = theme_contract.resolve_theme_colors(cp, "light")
    white_colors = theme_contract.resolve_theme_colors(cp, "white")
    assert light_colors == white_colors
    assert light_colors["bg-hover"] == "rgba(0, 0, 0, 0.05)"
    assert theme_contract.resolve_theme_colors(cp, "compact") == {}

    style = theme_contract.theme_style(dark_colors, "dark")
    assert style.startswith('<style id="configured-theme">body.theme-dark{')
    assert "--bg-color:#111111;" in style
    assert theme_contract.theme_style({}, "dark") == ""

    with pytest.raises(ValueError):
        theme_contract.theme_style({"unknown-prop": "#fff"}, "dark")
    with pytest.raises(ValueError):
        theme_contract.theme_style({"bg-color": "#fff"}, "invalid-theme")


# ---------------------------------------------------------------------------
# 3. Line-preserving INI patcher & orthogonal key independence (UC-09)
# ---------------------------------------------------------------------------


def test_patch_ini_value_preserves_formatting_bom_and_orthogonal_keys():
    """UC-09.2: Scoped INI patching preserves comments, CRLF/BOM, and unrelated orthogonal configuration sections."""
    initial = (
        "\ufeff# Global config\r\n"
        "[settings]\r\n"
        "default_language = de\r\n"
        "\r\n"
        "[pipeline]\r\n"
        "text_base_provider = google\r\n"
        "\r\n"
        "[rendering]\r\n"
        "highlight_same_lemma = false\r\n"
        "\r\n"
        "[ui]\r\n"
        "theme = dark\r\n"
        "\r\n"
        "[audio]\r\n"
        "playback_engine = anki_tts_cli\r\n"
    )
    updated = cfg_patch.patch_ini_value(initial, "ui", "theme", "light")
    assert updated.startswith("\ufeff# Global config\r\n")
    assert "theme = light\r\n" in updated
    assert "default_language = de\r\n" in updated
    assert "text_base_provider = google\r\n" in updated
    assert "highlight_same_lemma = false\r\n" in updated
    assert "playback_engine = anki_tts_cli\r\n" in updated

    added_key = cfg_patch.patch_ini_value("[rendering]\ntheme = dark\n", "rendering", "default_zoom", "120")
    assert "default_zoom = 120\n" in added_key
    added_sec = cfg_patch.patch_ini_value("[rendering]\ntheme = dark\n", "custom", "flag", "true")
    assert "[custom]\nflag = true\n" in added_sec

    with pytest.raises(ValueError):
        cfg_patch.patch_ini_value(initial, "ui", "theme", "light\n[evil]\nkey = 1")
    with pytest.raises(ValueError):
        cfg_patch.patch_ini_value(initial, "ui", "theme", "light\rbad")


# ---------------------------------------------------------------------------
# 4. SentenceBoundaryConfig fail-fast validation (UC-09)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["single", "multi", "both", "MULTI", "BOTH"])
def test_sentence_boundary_config_accepts_single_multi_and_both(mode):
    """UC-09: SentenceBoundaryConfig accepts single|multi|both, parses abbreviations, and stays immutable."""
    cp = configparser.ConfigParser()
    cp.read_dict(
        {
            desk.SEC_SETTINGS: {
                "anki_context_mode": mode,
                "anki_abbrev_list": "Dr. Prof. z.B.",
                "anki_context_words_before": "2",
                "anki_context_words_after": "3",
                "anki_context_max_words": "20",
                "anki_translated_context_words_before": "1",
                "anki_translated_context_words_after": "2",
                "anki_translated_context_max_words": "25",
            }
        }
    )
    sbc = desk.SentenceBoundaryConfig.from_config(cp)
    assert sbc.context_mode == mode.lower()
    assert sbc.abbrev_set == frozenset({"dr", "prof", "z.b"})
    assert (sbc.words_before, sbc.words_after, sbc.max_words) == (2, 3, 20)
    assert (sbc.translated_words_before, sbc.translated_words_after, sbc.translated_max_words) == (1, 2, 25)
    assert desk.SentenceBoundaryConfig.from_config(sbc) is sbc

    with pytest.raises(AttributeError):
        sbc.terminators = "."


@pytest.mark.parametrize(
    "section,option,value",
    [
        (desk.SEC_SENTENCES_MODE, "terminators", ""),
        (desk.SEC_SENTENCES_MODE, "terminators", "   "),
        (desk.SEC_SENTENCES_MODE, "terminators", '""'),
        (desk.SEC_SETTINGS, "anki_sentence_terminators", ""),
        (desk.SEC_SETTINGS, "anki_sentence_terminators", "   "),
        (desk.SEC_SENTENCES_MODE, "punctuation_marks", ""),
        (desk.SEC_SENTENCES_MODE, "punctuation_marks", "   "),
        (desk.SEC_SETTINGS, "anki_context_mode", "invalid"),
        (desk.SEC_SETTINGS, "anki_context_mode", ""),
        (desk.SEC_SETTINGS, "anki_context_words_before", "abc"),
        (desk.SEC_SETTINGS, "anki_context_words_after", "1.5"),
        (desk.SEC_SETTINGS, "anki_context_max_words", ""),
        (desk.SEC_SETTINGS, "anki_context_words_before", "-1"),
        (desk.SEC_SETTINGS, "anki_translated_context_words_before", "NaN"),
        (desk.SEC_SETTINGS, "anki_translated_context_words_after", "two"),
        (desk.SEC_SETTINGS, "anki_translated_context_max_words", "-1"),
    ],
)
def test_sentence_boundary_config_fails_fast_on_invalid_values(section, option, value):
    """UC-09: Empty terminators, invalid context modes, and non-int/negative counts fail fast with ValueError."""
    cp = configparser.ConfigParser()
    cp.add_section(desk.SEC_SETTINGS)
    cp.add_section(desk.SEC_SENTENCES_MODE)
    cp.set(section, option, value)
    with pytest.raises(ValueError):
        desk.SentenceBoundaryConfig.from_config(cp)


def test_sentence_boundary_config_defaults_when_options_absent():
    """UC-09: Absent INI options resolve to deterministic SentenceBoundaryConfig defaults."""
    sbc = desk.SentenceBoundaryConfig.from_config(configparser.ConfigParser())
    assert sbc.terminators == ".!?:"
    assert sbc.context_mode == "single"
    assert sbc.abbrev_set is None
    assert sbc.words_before == 0


# ---------------------------------------------------------------------------
# 5. Pure config-relative path resolution (zero filesystem I/O, UC-09)
# ---------------------------------------------------------------------------


def test_config_relative_path_resolution_for_wordfill_and_results():
    """UC-09: Relative scan_roots, sqlite_db_path, and results dirs resolve against base_dir with zero I/O."""
    base_dir = Path("C:/virtual_workspace/kardenwort-desk")
    abs_root = Path("C:/virtual_workspace/absolute-corpus")
    cp = configparser.ConfigParser()
    cp.read_dict(
        {
            desk.SEC_SETTINGS: {"default_target_language": "uk"},
            desk.SEC_STORAGE: {"backend": "sqlite", "sqlite_db_path": "data/custom.db"},
            desk.SEC_WORDFILL: {
                "enabled": "true",
                "scan_roots": f"../repo1\n./repo2, bare_corpus, {abs_root}",
                "scan_depth": "2",
            },
        }
    )
    wf = desk.resolve_wordfill_config(cp, resolved_paths={"base_dir": base_dir})
    assert wf["enabled"] is True
    assert wf["storage_backend"] == "sqlite"
    assert wf["target_language"] == "uk"
    assert wf["sqlite_db_path"] == (base_dir / "data/custom.db").resolve()
    assert wf["scan_roots"] == [
        (base_dir / "../repo1").resolve(),
        (base_dir / "./repo2").resolve(),
        (base_dir / "bare_corpus").resolve(),
        abs_root.resolve(),
    ]

    kw_cfg = configparser.ConfigParser()
    kw_cfg.read_dict({desk.SEC_PROJECT_STRUCTURE: {"generated_results_dir": "custom_out"}})
    ws = Path("C:/virtual_workspace/kw-core")
    assert desk.resolve_results_dir({"generated_results_dir": base_dir / "gen"}, kw_cfg) == (base_dir / "gen").resolve()
    assert desk.resolve_results_dir({"results_dir": base_dir / "res"}, kw_cfg) == (base_dir / "res").resolve()
    assert desk.resolve_results_dir({"kardenwort_workspace": ws}, kw_cfg) == (ws / "custom_out").resolve()
    assert desk.resolve_results_dir({"base_dir": base_dir}, kw_cfg) == (base_dir / "results").resolve()


# ---------------------------------------------------------------------------
# 6. Fast pairwise/combinatorial configuration matrix invariants (UC-09)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flags", list(itertools.product([True, False], repeat=4)))
def test_runtime_token_and_batch_merge_config_matrices(flags):
    """UC-09: RuntimeTokenConfig and BatchMergeConfig resolve all 16 boolean permutations cleanly."""
    f0, f1, f2, f3 = flags
    cp = configparser.ConfigParser()
    cp.read_dict(
        {
            desk.SEC_SETTINGS: {
                "combine_source_words": str(f0),
                "filter_inflected_by_window": str(f1),
                "combine_source_words_prefer_lowercase": str(f2),
            },
            desk.SEC_TOKEN_MAPPINGS: {"enabled": str(f3)},
            desk.SEC_MERGE: {
                "deduplicate": str(f0),
                "deduplicate_by_lemma": str(f1),
                "sort_frequency": str(f2),
                "combine_source_words_prefer_lowercase": str(f3),
            },
        }
    )
    rt = desk.RuntimeTokenConfig.from_config(cp)
    assert (rt.combine_source_words, rt.filter_by_window, rt.prefer_lowercase, rt.token_mappings_enabled) == flags
    bm = desk.BatchMergeConfig.from_config(cp)
    assert (bm.deduplicate, bm.deduplicate_by_lemma, bm.sort_frequency, bm.prefer_lowercase) == flags


@pytest.mark.parametrize(
    "enabled,preserve,add_parts,skip_frac,mask_unk",
    [
        (False, True, True, True, True),
        (True, False, False, False, False),
        (True, True, False, True, False),
        (True, False, True, False, True),
        (True, True, True, True, True),
    ],
)
def test_de_gcs_config_pairwise_cli_args(enabled, preserve, add_parts, skip_frac, mask_unk):
    """UC-09: DeGCSConfig emits deterministic CLI flags across pairwise boolean settings."""
    cp = configparser.ConfigParser()
    cp.read_dict(
        {
            desk.SEC_SETTINGS: {
                "de_gcs": str(enabled),
                "de_gcs_preserve_compound_word": str(preserve),
                "de_gcs_add_parts_to_wordlist": str(add_parts),
                "de_gcs_skip_merge_fractions": str(skip_frac),
                "de_gcs_mask_unknown_parts": str(mask_unk),
            }
        }
    )
    cfg = desk.DeGCSConfig.from_config(cp)
    args = cfg.to_cli_args()
    if not enabled:
        assert args == []
    else:
        assert args[0] == "--de-gcs"
        assert ("--de-gcs-preserve-compound-word" in args) is preserve
        assert ("--de-gcs-add-parts-to-wordlist" in args) is add_parts
        assert ("--de-gcs-skip-merge-fractions" in args) is skip_frac
        assert ("--de-gcs-mask-unknown-parts" in args) is mask_unk


@pytest.mark.parametrize("text_mode", ["single", "multi"])
@pytest.mark.parametrize("sentences_enabled", [True, False])
@pytest.mark.parametrize("dedup_scope", ["sentence", "global", "none"])
@pytest.mark.parametrize("combine_sw", [True, False])
def test_execution_context_and_mode_dispatcher_matrix(text_mode, sentences_enabled, dedup_scope, combine_sw):
    """UC-01/UC-09: ModeDispatcher routes all 24 mode/scope combinations deterministically and stays immutable."""
    cp = configparser.ConfigParser()
    cp.read_dict(
        {
            desk.SEC_SETTINGS: {"combine_source_words": str(combine_sw)},
            desk.SEC_SENTENCES_MODE: {
                "enabled": str(sentences_enabled),
                "deduplication_scope": dedup_scope,
            },
        }
    )
    ctx = desk.ExecutionContext.from_config(text_mode, cp)
    strategy = desk.ModeDispatcher.get_strategy(ctx)
    result = desk.ModeDispatcher.dispatch(ctx)

    assert result.mode == ctx.mode
    assert result.combine_source_words is combine_sw
    if text_mode == "multi" and sentences_enabled:
        if dedup_scope == "sentence":
            assert ctx.mode == desk.OperationalMode.MULTI_SENTENCE_LOCAL_DEDUP
            assert isinstance(strategy, desk.SentenceLocalDedupStrategy)
        else:
            assert ctx.mode == desk.OperationalMode.MULTI_GLOBAL_COMBINED
            assert isinstance(strategy, desk.MultiGlobalCombinedStrategy)
    else:
        assert ctx.mode == desk.OperationalMode.MONOLITHIC_LIVE
        assert isinstance(strategy, desk.MonolithicLiveStrategy)

    with pytest.raises(AttributeError):
        ctx.mode = desk.OperationalMode.MONOLITHIC_LIVE
    with pytest.raises(AttributeError):
        result.combine_source_words = not combine_sw


def test_sentences_mode_config_delivery_and_tab_bar_invariants():
    """UC-01/UC-09: SentencesModeConfig handles delivery_mode, legacy web_tab_mode, and tab_bar_position safely."""
    cp = configparser.ConfigParser()
    cp.read_dict({desk.SEC_SENTENCES_MODE: {"delivery_mode": "multi_window", "tab_bar_position": "bottom"}})
    smc = desk.SentencesModeConfig.from_config(cp)
    assert smc.delivery_mode == "multi_window"
    assert smc.web_tab_mode == "tabs"
    assert smc.tab_bar_position == "bottom"
    assert desk.SentencesModeConfig.from_config(smc) is smc

    legacy_cp = configparser.ConfigParser()
    legacy_cp.read_dict({desk.SEC_SENTENCES_MODE: {"web_tab_mode": "tabs", "tab_bar_position": "bogus"}})
    legacy_smc = desk.SentencesModeConfig.from_config(legacy_cp)
    assert legacy_smc.delivery_mode == "multi_window"
    assert legacy_smc.tab_bar_position == "top"


@pytest.mark.parametrize(
    "combine_sw,filter_win,pref_lc,dedup_lem",
    [
        (True, True, True, True),
        (True, False, False, False),
        (False, True, False, True),
        (False, False, True, False),
    ],
)
def test_deduplicate_rows_bounded_output_invariant(combine_sw, filter_win, pref_lc, dedup_lem):
    """UC-09: Deduplication output row count is strictly positive and never exceeds input row count."""
    cp = configparser.ConfigParser()
    cp.read_dict(
        {
            desk.SEC_SETTINGS: {
                "combine_source_words": str(combine_sw),
                "filter_inflected_by_window": str(filter_win),
                "combine_source_words_prefer_lowercase": str(pref_lc),
            },
            desk.SEC_MERGE: {"deduplicate_by_lemma": str(dedup_lem)},
        }
    )
    raw = [
        ["run", "verb", "runs"],
        ["run", "verb", "running"],
        ["house", "noun", "houses"],
        ["House", "noun", "house"],
    ]
    out = desk.deduplicate_rows(raw, col_word_source=0, col_pos=1, col_inflected=2, config=cp)
    assert 0 < len(out) <= len(raw)


def test_ui_provider_chain_lookup_helpers_and_restore_projection():
    """UC-09: Orthogonal text/lemma chains, UI defaults, lookup normalization, fingerprints, and restore index."""
    ui_def = desk.resolve_ui_config(None)
    assert ui_def["theme"] == "dark" and ui_def["default_zoom"] == 100 and ui_def["auto_save_on_close"] is True

    cp = configparser.ConfigParser()
    cp.read_dict(
        {
            desk.SEC_PIPELINE: {
                "text_provider_chain": "deepl, google, argos",
                "lemma_provider_chain": "google, argos",
                "failover_strategy": "chain",
            }
        }
    )
    assert desk.resolve_provider_chain(cp, task_type="text") == (["deepl", "google", "argos"], "chain")
    assert desk.resolve_provider_chain(cp, task_type="lemma") == (["google", "argos"], "chain")

    assert desk.parse_sections_list("lemmas, source", ["source", "translation", "lemmas"]) == ["lemmas", "source"]
    assert desk.parse_columns_list("lemma, translation", ["inflected", "lemma", "translation"]) == [
        "lemma",
        "translation",
    ]
    assert desk.SentenceMatchStrategy.from_str("checksum") is desk.SentenceMatchStrategy.CHECKSUM
    assert desk.SentenceMatchStrategy.from_str("unknown") is desk.SentenceMatchStrategy.NORMALIZED

    assert desk.normalize_sentence_for_lookup("\ufeff##  Hello\u200b   “world”  ") == 'Hello "world"'
    fp1 = desk.compute_content_fingerprint([["Haus", "дом"]], "Дом.")
    fp2 = desk.compute_content_fingerprint([["Haus", "домик"]], "Дом.")
    assert fp1 != fp2 and len(fp1) == 40

    desk.reject_undetermined_language("de")
    with pytest.raises(desk.StructuredError) as exc_info:
        desk.reject_undetermined_language("und")
    assert exc_info.value.error_code == desk.ErrorCode.INVALID_PAYLOAD.value

    indexed = restore_proj.case_insensitive_fields({"WordSource": None, "wordsource": "fallback", "POS": "n."})
    assert indexed == {"wordsource": None, "pos": "n."}


def test_owner_checklist_config_provenance_and_schema_alignments():
    """Task 3.3 (Owner Items 5A, 10A, 11A, 12A, 13A): template, provenance, defaults, and HoverHighlightConfig."""
    repo_root = Path(__file__).resolve().parents[2]
    tpl_text = (repo_root / "config.ini.template").read_text(encoding="utf-8-sig")

    # Item 5A: stale monolithic-incompatibility comment updated for container progressive streaming
    assert "fundamentally incompatible with progressive" not in tpl_text

    # Item 10A: no fabricated cached:sqlite provenance when text_provenance is absent
    sent_map, prov = desk._validated_lookup_sentence_match(
        [{"sentence_destination": "Dom.", "text_provenance": None}]
    )
    assert sent_map == {0: "Dom.", "FULL_TEXT": "Dom."}
    assert prov is None

    # Item 11A: empty-config preference and storage defaults match config.ini.template
    empty_cp = configparser.ConfigParser(interpolation=None)
    assert configured_preferences(empty_cp)["default_language"] == "en"
    assert desk.storage_backend_setting(empty_cp, {}) == "sqlite"

    # Item 12A: dead fallback_to_tsv removed from [storage] in config.ini.template
    tpl_cp = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    tpl_cp.read_string(tpl_text)
    assert not tpl_cp.has_option("storage", "fallback_to_tsv")

    # Item 13A: hover_highlight* documented in [rendering] and validated by HoverHighlightConfig + JSON Schema
    assert tpl_cp.get("rendering", "hover_highlight") == "true"
    assert tpl_cp.get("rendering", "hover_highlight_bookmarks") == "3"
    assert tpl_cp.get("rendering", "hover_highlight_rainbow") == "true"

    parsed = desk.HoverHighlightConfig.from_config(tpl_cp)
    assert parsed == desk.HoverHighlightConfig(enabled=True, bookmarks=3, rainbow=True)
    assert_dataclass_schema_parity(desk.HoverHighlightConfig)
    validate_dataclass(parsed)

    bad_cp = configparser.ConfigParser(interpolation=None)
    bad_cp.read_dict({"rendering": {"hover_highlight_bookmarks": "0"}})
    with pytest.raises(ValueError, match="hover_highlight_bookmarks"):
        desk.HoverHighlightConfig.from_config(bad_cp)
