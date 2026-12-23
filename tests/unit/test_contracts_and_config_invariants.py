"""Canonical pure unit suite for preference, state, theme, boundary, and config invariants (UC-09, UC-01, UC-03)."""
from __future__ import annotations

import configparser
import itertools
import logging
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

import kardenwort_configuration as cfg_patch
import kardenwort_controller_routes as ctrl_routes
import kardenwort_delivery as delivery
import kardenwort_desk as desk
import kardenwort_enrichment as enrichment
import kardenwort_isolation as isolation_cfg
import kardenwort_lemma_routing as lemma_routing
import kardenwort_lookup_flow as lookup_flow
from kardenwort_preference_contract import configured_preferences, parse_preference_command
import kardenwort_restore_projection as restore_proj
import kardenwort_reword as reword
import kardenwort_secrets as secrets_store
import kardenwort_state_contract as state_contract
import kardenwort_state_runtime as state_runtime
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
    "combine_sw,filter_win,pref_lc,dedup_lem,expected",
    [
        (True, True, True, True, [["run", "verb", "running, runs"], ["House", "noun", "houses, house"]]),
        (True, False, False, False, [["run", "verb", "running, runs"], ["House", "noun", "houses, house"]]),
        (
            False,
            True,
            False,
            True,
            [
                ["run", "verb", "runs"],
                ["run", "verb", "running"],
                ["House", "noun", "houses"],
                ["house", "noun", "house"],
            ],
        ),
        (
            False,
            False,
            True,
            False,
            [
                ["run", "verb", "runs"],
                ["run", "verb", "running"],
                ["House", "noun", "houses"],
                ["house", "noun", "house"],
            ],
        ),
    ],
)
def test_deduplicate_rows_bounded_output_invariant(combine_sw, filter_win, pref_lc, dedup_lem, expected):
    """UC-09: Deduplication deterministically merges/preserves rows and honors lowercase preference."""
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
        ["House", "noun", "houses"],
        ["house", "noun", "house"],
    ]
    out = desk.deduplicate_rows(raw, col_word_source=0, col_pos=1, col_inflected=2, config=cp)
    assert out == expected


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


# ---------------------------------------------------------------------------
# 6. Pure extracted slices: lookup_flow, lemma_routing, controller_routes
# ---------------------------------------------------------------------------


def test_lookup_flow_pure_core_planning_and_row_helpers():
    """Step 7/7 Task 2.1: Pure lookup-flow normalization, cache policy, row application, and persist plans."""
    assert lookup_flow.strip_invisible_lookup_chars("\ufeffHello\u200b\u200c\u200d") == "Hello"
    assert lookup_flow.strip_invisible_lookup_chars("") == ""

    assert (
        lookup_flow.resolve_lookup_strategy({"sentence_match_strategy": "checksum"}, "normalized", None, True)
        == "none"
    )
    assert (
        lookup_flow.resolve_lookup_strategy({}, "normalized", desk.SentenceMatchStrategy.CHECKSUM, False)
        == "checksum"
    )
    assert (
        lookup_flow.resolve_lookup_strategy({"sentence_match_strategy": "EXACT"}, "normalized", None, False)
        == "exact"
    )
    assert lookup_flow.resolve_lookup_strategy({}, None, None, False) == "normalized"

    assert lookup_flow.resolve_allow_checksum_fallback({"allow_checksum_fallback": False}, True, True) is True
    assert lookup_flow.resolve_allow_checksum_fallback({"allow_checksum_fallback": False}, True, None) is False
    assert lookup_flow.resolve_allow_checksum_fallback({}, True, None) is True

    assert lookup_flow.should_probe_lookup_cache(60, "normalized", "de") is True
    assert lookup_flow.should_probe_lookup_cache(0, "normalized", "de") is False
    assert lookup_flow.should_probe_lookup_cache(60, "none", "de") is False
    assert lookup_flow.should_probe_lookup_cache(60, "normalized", "   ") is False

    assert lookup_flow.extract_cached_sqlite_zid({"session": {"zid": "20260101000001"}}) == "20260101000001"
    assert lookup_flow.extract_cached_sqlite_zid({"zid": "20260101000002"}) == "20260101000002"
    assert lookup_flow.extract_cached_sqlite_zid(None) is None

    headers = [
        "WordSource",
        "WordDestination",
        "SentenceSourceIndex",
        "TokenOrder",
        "SentenceDestination",
        "WordSourceMorphologyAI",
        "WordSourceIPA",
    ]
    role_fields = {
        "lemma": "WordSource",
        "word_translation": "WordDestination",
        "sentence_destination": "SentenceDestination",
    }
    cols = lookup_flow.resolve_lookup_columns(headers, role_fields)
    assert cols == lookup_flow.LookupColumns(0, 1, 2, 3, 4)

    rows = [
        ["Haus", "", "2", "5", "", "noun", "/haʊs/"],
        ["Baum", "tree", "bad", "", "", "noun", "/baʊm/"],
        ["Haus", "", "2", "9", "", "noun", "/haʊs/"],
    ]
    assert lookup_flow.build_lookup_row_coord(rows, 0, "Haus", cols.col_index, cols.col_token_order) == (2, 5, "haus")
    assert lookup_flow.build_lookup_row_coord(rows, 1, "Baum", cols.col_index, cols.col_token_order) == (1, 1, "baum")
    assert lookup_flow.collect_unique_wordfill_lemmas(rows, cols.col_lemma) == {"Haus": [0, 2], "Baum": [1]}

    def is_empty(row, idx):
        return idx < 0 or len(row) <= idx or not str(row[idx]).strip()

    assert lookup_flow.collect_untranslated_lemmas(rows, cols.col_lemma, cols.col_word_dest, is_empty) == ["Haus"]

    class _TaggedStr(str):
        def __new__(cls, text, provenance):
            obj = super().__new__(cls, text)
            obj.provenance = provenance
            return obj

    rows_snapshot = [list(r) for r in rows]
    projection = lookup_flow.apply_fast_translations_to_rows(
        rows,
        cols,
        {"Haus": _TaggedStr("house", "live:google")},
        "live:fallback",
        is_empty,
        lambda val: not val.strip(),
        lambda r_i, lem: lookup_flow.build_lookup_row_coord(rows, r_i, lem, cols.col_index, cols.col_token_order),
    )
    assert rows == rows_snapshot
    assert projection.rows[0][1] == "house" and projection.rows[2][1] == "house" and projection.rows[1][1] == "tree"
    assert projection.coord_provenances == {
        (2, 5, "haus"): "live:google",
        (2, 9, "haus"): "live:google",
    }
    assert projection.row_provenances == {0: "live:google", 2: "live:google"}

    clear_cols = lookup_flow.resolve_enrichment_clear_columns(
        headers,
        {"WordSourceMorphologyAI": "morphology", "WordSourceIPA": "ipa"},
    )
    assert clear_cols == [5, 6]
    proj_before_clear = [list(r) for r in projection.rows]
    cleared = lookup_flow.clear_unfilled_enrichment_columns(projection.rows, clear_cols, {1})
    assert projection.rows == proj_before_clear
    assert cleared[0][5] == "" and cleared[0][6] == ""
    assert cleared[1][5] == "noun" and cleared[1][6] == "/baʊm/"

    plan_sql = lookup_flow.plan_lookup_enrichment_and_persistence(run_intellifiller=True, is_sqlite=True)
    assert plan_sql == lookup_flow.LookupPersistPlan(True, True, False, False, False)
    plan_tsv = lookup_flow.plan_lookup_enrichment_and_persistence(run_intellifiller=True, is_sqlite=False)
    assert plan_tsv == lookup_flow.LookupPersistPlan(False, False, True, False, True)
    plan_std = lookup_flow.plan_lookup_enrichment_and_persistence(run_intellifiller=False, is_sqlite=True)
    assert plan_std == lookup_flow.LookupPersistPlan(False, False, False, True, True)


def test_lemma_routing_pure_core_failover_and_batch_parsing():
    """Step 7/7 Task 2.1: Pure lemma candidate resolution, cooldown/offline routing, and batch parsing."""
    assert lemma_routing.resolve_lemma_candidates("default", ["deepl", "google", "argos"]) == (
        ["deepl", "google", "argos"],
        "deepl",
    )
    assert lemma_routing.resolve_lemma_candidates("google, argos", ["deepl", "google"]) == (
        ["google", "argos", "deepl"],
        "google",
    )
    assert lemma_routing.resolve_lemma_candidates("argos", ["deepl", "google"]) == (
        ["argos", "deepl", "google"],
        "argos",
    )

    assert lemma_routing.resolve_cycle_recovery_provider(
        "deepl", ["deepl", "google", "argos"], {"deepl"}, "chain", lambda p: p == "google"
    ) == ("argos", True)
    assert lemma_routing.resolve_cycle_recovery_provider(
        "deepl", ["deepl", "google"], {"deepl"}, "strict", lambda _p: False
    ) == (None, True)

    assert (
        lemma_routing.select_cooldown_replacement(
            "deepl", ["deepl", "google", "argos"], set(), "chain", lambda p: p == "deepl"
        )
        == "google"
    )
    assert lemma_routing.chunk_lemmas(["a", "b", "c", "d", "e"], 2) == [["a", "b"], ["c", "d"], ["e"]]
    assert lemma_routing.chunk_lemmas(["a", "b"], 0) == [["a", "b"]]

    assert lemma_routing.build_provider_order("deepl", ["deepl", "google", "argos"], {"google"}, "chain") == [
        "deepl",
        "argos",
    ]
    assert lemma_routing.build_provider_order("deepl", ["deepl", "google"], set(), "strict") == ["deepl"]

    assert (
        lemma_routing.select_tier_fallback_provider(
            "chain", "deepl", ["deepl", "google", "argos"], set(), True, True, {"argos"}, lambda _p: False
        )
        == "argos"
    )
    assert (
        lemma_routing.select_tier_fallback_provider(
            "offline_fallback", "deepl", ["deepl", "google"], set(), True, True, {"argos"}, lambda _p: False
        )
        == "argos"
    )
    assert (
        lemma_routing.find_next_single_provider_index(
            ["deepl", "google", "argos"], 0, "chain", True, True, {"argos"}, lambda _p: False
        )
        == 2
    )
    assert (
        lemma_routing.should_try_terminal_argos("offline_fallback", "deepl", ["deepl"], {"argos"}, ["1.1.1.1"], True)
        is True
    )

    assert lemma_routing.parse_semicolon_batch("house; tree", 2) == ["house", "tree"]
    assert lemma_routing.parse_semicolon_batch("house\ntree", 2) == ["house", "tree"]
    assert lemma_routing.parse_semicolon_batch("only_one", 2) is None
    assert lemma_routing.parse_newline_batch("house\ntree", ["Haus", "Baum"]) == ["house", "tree"]
    assert lemma_routing.parse_newline_batch("Haus\nBaum", ["Haus", "Baum"]) is None
    assert lemma_routing.is_echo_batch(["Haus"], [" Haus "], strip_both=True) is True

    class _ChunkDict(dict):
        provenance = "live:google"
        error = "partial_err"
        envelope = {"code": "ERR_GOOGLE_RATE_LIMIT"}

    acc = lemma_routing.ChunkAccumulator(active_provider="deepl", chunk_prov="live:deepl", visited=set())
    lemma_routing.merge_chunk_result(acc, _ChunkDict(Haus="house"), lambda val, prov: f"{val}@{prov}")
    assert acc.active_provider == "google"
    assert "deepl" in acc.visited
    assert acc.translations == {"Haus": "house@live:google"}
    assert acc.last_error == "partial_err"
    assert acc.last_envelope == {"code": "ERR_GOOGLE_RATE_LIMIT"}
    assert lemma_routing.select_tier3_error({"Haus": "house", "Baum": ""}, ["err1", "err2"]) == "err2"
    assert lemma_routing.select_tier3_error({"Haus": "house"}, ["err1"]) is None


def test_controller_routes_declarative_resolution_and_methods():
    """Step 7/7 Task 2.2: Declarative route resolution for exact, root-query, prefix, pattern, and unknown paths."""
    assert ctrl_routes.resolve_route("/api/v1/health", {}) == ctrl_routes.ResolvedRoute(
        "_route_health", "health", auth_policy="public"
    )
    assert ctrl_routes.resolve_route("/", {}) == ctrl_routes.ResolvedRoute(
        "_route_static_web", "static", auth_policy="public"
    )
    for key in ("text", "session_zid", "zid", "project_id", "project"):
        assert ctrl_routes.resolve_route("/", {key: ["val"]}) == ctrl_routes.ResolvedRoute(
            "_route_lookup_or_session_render", "lookup", auth_policy="browser_or_token"
        )
    assert ctrl_routes.resolve_route("/js/app.js", {}) == ctrl_routes.ResolvedRoute(
        "_route_static_web", "static", auth_policy="public"
    )
    assert ctrl_routes.resolve_route("/assets/logo.svg", {}) == ctrl_routes.ResolvedRoute(
        "_route_static_assets", "static", auth_policy="public"
    )
    assert ctrl_routes.auth_policy_for_path("/api/v1/config") == "get_public_post_token"
    assert ctrl_routes.auth_policy_for_path("/session/save") == "token_required"
    assert ctrl_routes.auth_policy_for_path("/", {"zid": ["20260101000001"]}) == "browser_or_token"
    for token_path in ("/session/create", "/api/v1/render", "/render", "/api/v1/lookup"):
        assert ctrl_routes.auth_policy_for_path(token_path) == "token_required"
    for opt_path in ("/api/v1/queue/status", "/session/queue/status", "/queue/status"):
        assert ctrl_routes.auth_policy_for_path(opt_path) == "optional_token_redacted"

    ws_hit = ctrl_routes.resolve_route("/api/v1/sessions/20260101000001/worker_status", {})
    assert ws_hit is not None and ws_hit.handler_name == "_route_worker_status" and ws_hit.match is not None
    assert ws_hit.match.group(1) == "20260101000001"

    tsv_hit = ctrl_routes.resolve_route("/api/v1/admin/sessions/20260101000002/tsv", {})
    assert tsv_hit is not None and tsv_hit.handler_name == "_route_session_tsv" and tsv_hit.match is not None
    assert tsv_hit.match.group(1) == "20260101000002"

    assert ctrl_routes.resolve_route("/api/v1/nonexistent", {}) is None
    assert ctrl_routes.allowed_methods_for_path("/api/v1/nonexistent") is None
    assert ctrl_routes.allowed_methods_for_path("/api/v1/config") == ("GET", "POST", "OPTIONS")
    assert ctrl_routes.allowed_methods_for_path("/api/v1/sessions/abc/worker_status") == ("GET", "OPTIONS")
    assert "/api/v1/admin/projects/synthesize" in ctrl_routes.all_declared_exact_paths()


# ---------------------------------------------------------------------------
# 7. Cross-platform external secrets store (Step 7.5 Task 1.1)
# ---------------------------------------------------------------------------


def test_secrets_config_schema_parity_and_validation():
    """Step 7.5 Task 1.1: SecretsConfig matches schemas/config/secrets_config.json and rejects invalid paths."""
    assert_dataclass_schema_parity(secrets_store.SecretsConfig)
    default_cfg = secrets_store.SecretsConfig()
    assert default_cfg.secrets_file == "~/.kardenwort/secrets.ini"
    validate_dataclass(default_cfg)

    cp = configparser.ConfigParser(interpolation=None)
    assert secrets_store.SecretsConfig.from_config(cp) == default_cfg
    cp.read_dict({"secrets": {"secrets_file": "~/custom/keys.ini"}})
    custom = secrets_store.SecretsConfig.from_config(cp)
    assert custom.secrets_file == "~/custom/keys.ini"
    assert secrets_store.SecretsConfig.from_config(custom) is custom
    validate_dataclass(custom)

    for bad in ("", "   ", "a\nb", "a\rb"):
        with pytest.raises(ValueError):
            secrets_store.SecretsConfig(secrets_file=bad)


def test_secrets_path_resolution_cross_platform_and_precedence():
    """Step 7.5 Task 1.1: Windows/macOS/Linux default paths and strict override precedence."""
    win_home = PureWindowsPath(r"C:\Users\alice")
    mac_home = PurePosixPath("/Users/alice")
    lin_home = PurePosixPath("/home/alice")

    assert secrets_store.resolve_secrets_path(env={}, home_dir=win_home) == PureWindowsPath(
        r"C:\Users\alice\.kardenwort\secrets.ini"
    )
    assert secrets_store.resolve_secrets_path(env={}, home_dir=mac_home) == PurePosixPath(
        "/Users/alice/.kardenwort/secrets.ini"
    )
    assert secrets_store.resolve_secrets_path(env={}, home_dir=lin_home) == PurePosixPath(
        "/home/alice/.kardenwort/secrets.ini"
    )

    # Default spec in [secrets] is non-explicit
    cp_def = configparser.ConfigParser(interpolation=None)
    cp_def.read_dict({"secrets": {"secrets_file": "~/.kardenwort/secrets.ini"}})
    loc_def, explicit_def = secrets_store.resolve_secrets_location(cp_def, env={}, home_dir=lin_home)
    assert loc_def == PurePosixPath("/home/alice/.kardenwort/secrets.ini")
    assert explicit_def is False

    # Precedence: KARDENWORT_SECRETS_FILE > KARDENWORT_HOME > [secrets] secrets_file > default
    cp_rel = configparser.ConfigParser(interpolation=None)
    cp_rel.read_dict({"secrets": {"secrets_file": "./local-secrets.ini"}})
    base_posix = PurePosixPath("/srv/kardenwort-desk")

    loc_cfg, exp_cfg = secrets_store.resolve_secrets_location(
        cp_rel, base_dir=base_posix, env={}, home_dir=lin_home
    )
    assert loc_cfg == PurePosixPath("/srv/kardenwort-desk/local-secrets.ini") and exp_cfg is True

    loc_home, exp_home = secrets_store.resolve_secrets_location(
        cp_rel,
        base_dir=base_posix,
        env={"KARDENWORT_HOME": "~/kw-alt"},
        home_dir=mac_home,
    )
    assert loc_home == PurePosixPath("/Users/alice/kw-alt/secrets.ini") and exp_home is True

    loc_file, exp_file = secrets_store.resolve_secrets_location(
        cp_rel,
        base_dir=base_posix,
        env={
            "KARDENWORT_SECRETS_FILE": "~/override/exact.ini",
            "KARDENWORT_HOME": "~/kw-alt",
        },
        home_dir=win_home,
    )
    assert loc_file == PureWindowsPath(r"C:\Users\alice\override\exact.ini") and exp_file is True


def test_secrets_lookup_inline_precedence_fail_fast_and_redaction(tmp_path: Path):
    """Step 7.5 Task 1.1: Inline fixtures win, missing default is empty, explicit missing/malformed fail fast."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # Missing default store returns empty cleanly
    empty_cp = configparser.ConfigParser(interpolation=None)
    assert secrets_store.resolve_secret(empty_cp, "server", "api_key", env={}, home_dir=fake_home) == ""

    # Inline ConfigParser value takes precedence over external secrets.ini
    store_path = secrets_store.ensure_secrets_store(fake_home / ".kardenwort" / "secrets.ini")
    store_path.write_text(
        "[server]\napi_key = ext-server-secret\n[intellifiller]\napi_key = ext-llm-secret\n",
        encoding="utf-8",
    )
    inline_cp = configparser.ConfigParser(interpolation=None)
    inline_cp.read_dict({"server": {"api_key": "inline-fixture-token"}})
    assert (
        secrets_store.resolve_secret(inline_cp, "server", "api_key", env={}, home_dir=fake_home)
        == "inline-fixture-token"
    )
    assert (
        secrets_store.resolve_secret(empty_cp, "server", "api_key", env={}, home_dir=fake_home)
        == "ext-server-secret"
    )

    # Redaction collects inline + external + extra without duplicates
    redacted = secrets_store.collect_redaction_secrets(
        inline_cp,
        extra=("ext-server-secret", "extra-token"),
        env={},
        home_dir=fake_home,
    )
    assert redacted == ("ext-server-secret", "extra-token", "inline-fixture-token", "ext-llm-secret")

    # Missing explicit overrides fail fast
    missing_file = tmp_path / "does-not-exist.ini"
    with pytest.raises(ValueError, match="not found"):
        secrets_store.resolve_secret(
            empty_cp,
            "server",
            "api_key",
            env={"KARDENWORT_SECRETS_FILE": str(missing_file)},
            home_dir=fake_home,
        )
    with pytest.raises(ValueError, match="not found"):
        secrets_store.resolve_secret(
            empty_cp,
            "server",
            "api_key",
            env={"KARDENWORT_HOME": str(tmp_path / "missing-home")},
            home_dir=fake_home,
        )
    bad_cfg_cp = configparser.ConfigParser(interpolation=None)
    bad_cfg_cp.read_dict({"secrets": {"secrets_file": str(missing_file)}})
    with pytest.raises(ValueError, match="not found"):
        secrets_store.resolve_secret(bad_cfg_cp, "server", "api_key", env={}, home_dir=fake_home)

    # Malformed secrets.ini fails fast without leaking secret text in the error message
    raw_secret_marker = "SUPER_SECRET_RAW_TOKEN_9988"
    malformed_path = tmp_path / "malformed.ini"
    malformed_path.write_text(f"not_a_section = {raw_secret_marker}\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        secrets_store.load_secrets_config(
            empty_cp,
            env={"KARDENWORT_SECRETS_FILE": str(malformed_path)},
            home_dir=fake_home,
        )
    assert raw_secret_marker not in str(exc_info.value)


def test_secrets_posix_mode_bitmask_audit(tmp_path: Path, caplog):
    """Step 7.5 Task 1.1: POSIX mode checks flag group/world bits (mode & 0o077) and allow 0o600."""
    target = tmp_path / "secrets.ini"
    target.write_text("[server]\napi_key =\n", encoding="utf-8")

    assert secrets_store.is_unsafe_posix_mode(0o100600) is False
    assert secrets_store.is_unsafe_posix_mode(0o600) is False
    for unsafe_mode in (0o100644, 0o100660, 0o100604, 0o100640, 0o100777):
        assert secrets_store.is_unsafe_posix_mode(unsafe_mode) is True

    assert secrets_store.check_posix_permissions(target, os_name="nt", st_mode=0o100644) is None
    assert secrets_store.check_posix_permissions(target, os_name="posix", st_mode=0o100600) is None

    with caplog.at_level(logging.WARNING, logger=secrets_store.logger.name):
        warn_msg = secrets_store.check_posix_permissions(target, os_name="posix", st_mode=0o100644)
    assert warn_msg is not None and "0o644" in warn_msg
    assert any("0o644" in rec.getMessage() for rec in caplog.records)


def test_secrets_tilde_escape_guard_and_delivery_enrichment_base_dir_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Step 7.6 Task 1.4: Repeated separators after ~ cannot escape home_dir; delivery/enrichment honor base_dir."""
    posix_home = PurePosixPath("/home/alice")
    win_home = PureWindowsPath(r"C:\Users\alice")

    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~//etc/secrets.ini"}, home_dir=posix_home
    ) == PurePosixPath("/home/alice/etc/secrets.ini")
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~///etc/secrets.ini"}, home_dir=posix_home
    ) == PurePosixPath("/home/alice/etc/secrets.ini")
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": r"~\\Windows\secrets.ini"}, home_dir=win_home
    ) == PureWindowsPath(r"C:\Users\alice\Windows\secrets.ini")
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~/\\nested/secrets.ini"}, home_dir=posix_home
    ) == PurePosixPath("/home/alice/nested/secrets.ini")
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~/"}, home_dir=posix_home
    ) == posix_home
    assert secrets_store.resolve_secrets_path(
        env={"KARDENWORT_SECRETS_FILE": "~//"}, home_dir=win_home
    ) == win_home

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    empty_cp = configparser.ConfigParser(interpolation=None)
    for bare_tilde in ("~", "~/", "~//"):
        with pytest.raises(ValueError, match="not a regular file"):
            secrets_store.load_secrets_config(
                empty_cp,
                env={"KARDENWORT_SECRETS_FILE": bare_tilde},
                home_dir=fake_home,
            )

    cfg_dir = tmp_path / "cfg_root"
    cfg_dir.mkdir()
    (cfg_dir / "rel-secrets.ini").write_text(
        "[server]\n"
        "api_key = rel-srv-token\n"
        "[intellifiller]\n"
        "api_key = rel-llm-token\n",
        encoding="utf-8",
    )
    other_cwd = tmp_path / "other_cwd"
    other_cwd.mkdir()
    monkeypatch.delenv("KARDENWORT_SECRETS_FILE", raising=False)
    monkeypatch.delenv("KARDENWORT_HOME", raising=False)
    monkeypatch.chdir(other_cwd)

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(
        {
            "secrets": {"secrets_file": "./rel-secrets.ini"},
            "server": {"host": "127.0.0.1", "port": "18335", "api_key": ""},
            "services": {"intellifiller_server_url": "http://127.0.0.1:8083"},
            "intellifiller": {"model": "demo-model", "api_key": ""},
        }
    )

    stage_req = delivery._build_stage_request(cfg, "20261216204612", {"stage": "done"}, base_dir=cfg_dir)
    assert stage_req.get_header("X-api-token") == "rel-srv-token"
    assert enrichment.provider_options(cfg, base_dir=cfg_dir)["api_key"] == "rel-llm-token"

    seen_api_keys: list[str | None] = []

    def _stub_query(*, rows, api_key=None, **_kwargs):
        seen_api_keys.append(api_key)
        return {
            "status": "success",
            "enriched_rows": [
                {"row_id": row["row_id"], "WordDestination": "дом"} for row in rows
            ],
        }

    batch_patches = enrichment.request_batch(
        [{"row_id": 0, "WordSource": "Haus"}],
        "de_default",
        "de",
        cfg,
        _stub_query,
        base_dir=cfg_dir,
    )
    assert batch_patches == {0: {"WordDestination": "дом"}}

    headers = ["WordSource", "WordDestination", "SentenceSourceIndex", "TokenOrder"]
    rows = [["Haus", "", "1", "0"]]
    selection = reword.RewordSelection(keys=((1, 0),), rows=(0,), visuals=(0,), visual_keys=(((1, 0), 0),))
    _, enriched_rows, _ = enrichment.enrich_rows(
        rows, headers, selection, "de", "de_default", cfg, _stub_query, base_dir=cfg_dir,
    )
    assert enriched_rows[0][1] == "дом"
    assert seen_api_keys == ["rel-llm-token", "rel-llm-token"]

    req_key = enrichment.progressive_request_key(
        [{"row_id": 0, "WordSource": "Haus"}],
        "de_default",
        "de",
        "ru",
        cfg,
        base_dir=cfg_dir,
    )
    assert req_key[0][3] == "rel-llm-token"


def test_split_gap_limit_fail_fast_owner_decision_1a(tmp_path: Path):
    """Step 7.5 Task 1.4 (Decision 1A): Invalid split_gap_limit fails fast; absent/empty defaults to 60."""
    assert desk._coerce_split_gap_limit(None) == 60
    assert desk._coerce_split_gap_limit("") == 60
    assert desk._coerce_split_gap_limit("   ") == 60
    assert desk._coerce_split_gap_limit("0") == 0
    assert desk._coerce_split_gap_limit("15") == 15
    assert desk._coerce_split_gap_limit(42) == 42

    for bad_val in ("abc", "-1", "1.5", -5, True, False, 3.14):
        with pytest.raises(ValueError, match="split_gap_limit"):
            desk._coerce_split_gap_limit(bad_val)

    cp_absent = configparser.ConfigParser(interpolation=None)
    desk._migrate_config(cp_absent)
    assert cp_absent.getint(desk.SEC_SETTINGS, "split_gap_limit") == 60

    cp_empty = configparser.ConfigParser(interpolation=None)
    cp_empty.read_dict({desk.SEC_SETTINGS: {"split_gap_limit": ""}})
    desk._migrate_config(cp_empty)
    assert cp_empty.getint(desk.SEC_SETTINGS, "split_gap_limit") == 60

    for bad_ini in ("abc", "-2", "1.5"):
        cp_bad = configparser.ConfigParser(interpolation=None)
        cp_bad.read_dict({desk.SEC_SETTINGS: {"split_gap_limit": bad_ini}})
        with pytest.raises(ValueError, match="split_gap_limit"):
            desk._migrate_config(cp_bad)

    mapping = tmp_path / "anki-mapping.ini"
    mapping.write_text("", encoding="utf-8")
    ini_file = tmp_path / "bad_gap.ini"
    ini_file.write_text(
        "[settings]\nanki_mapping_file = ./anki-mapping.ini\nsplit_gap_limit = abc\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="split_gap_limit"):
        desk.load_config(ini_file)


def test_lookup_flow_nonascii_digits_negative_col_guards_and_lemma_routing_hygiene():
    """Step 7.5 Task 2.2: Non-ASCII digits, negative column sentinels, non-mutation, and rename hygiene."""
    assert lookup_flow.parse_row_nonneg_int(["\u00b2"], 0, 9) == 9
    assert lookup_flow.parse_row_nonneg_int(["\u0661"], 0, 9) == 9
    assert lookup_flow.parse_row_nonneg_int(["42"], -1, 9) == 9
    assert lookup_flow.parse_row_nonneg_int(["42"], -2, 9) == 9
    assert lookup_flow.parse_row_nonneg_int(["42"], 0, 9) == 42

    sentinel_rows = [["Haus", "keep-tail"]]
    assert lookup_flow.collect_unique_wordfill_lemmas(sentinel_rows, -1) == {}
    assert lookup_flow.collect_untranslated_lemmas(sentinel_rows, -1, 1, lambda r, i: True) == []
    assert lookup_flow.collect_untranslated_lemmas(sentinel_rows, 0, -1, lambda r, i: True) == []

    bad_cols = lookup_flow.LookupColumns(-1, -1, -1, -1, -1)
    proj = lookup_flow.apply_fast_translations_to_rows(
        sentinel_rows,
        bad_cols,
        {"keep-tail": "CORRUPTED"},
        "live:google",
        lambda r, i: True,
        lambda v: not v.strip(),
        lambda r_i, lem: (1, r_i, lem),
    )
    assert proj.rows == [["Haus", "keep-tail"]]
    assert proj.coord_provenances == {} and proj.row_provenances == {}
    assert sentinel_rows == [["Haus", "keep-tail"]]

    cleared = lookup_flow.clear_unfilled_enrichment_columns(sentinel_rows, [-1, -2], set())
    assert cleared == [["Haus", "keep-tail"]]
    assert sentinel_rows == [["Haus", "keep-tail"]]

    assert hasattr(lemma_routing, "_find_future_uncompleted_index")
    assert not hasattr(lemma_routing, "_find_future_uncooked_index")
    assert lemma_routing.should_probe_host_offline("offline_fallback", "argos", set(), True) is False
    assert lemma_routing.should_probe_host_offline("chain", "argos", set(), True) is False
    assert lemma_routing.should_probe_host_offline("offline_fallback", "google", {"argos"}, True) is False
    assert lemma_routing.should_probe_host_offline("offline_fallback", "google", set(), False) is True
    assert lemma_routing.should_probe_host_offline("chain", "google", set(), True) is True
    assert lemma_routing.should_probe_host_offline("chain", "google", set(), False) is False


def test_state_runtime_owner_empty_backend_and_item11a_default_alignment():
    """Step 7.5 Task 2.3: Empty paths['storage_backend'] falls back to config; Item 11A defaults align."""
    cfg_default = configparser.ConfigParser(interpolation=None)
    assert state_runtime._has_preference_owner(cfg_default, {"storage_backend": ""}) is True
    assert state_runtime._has_preference_owner(cfg_default, {"storage_backend": "   "}) is True
    assert state_runtime._has_preference_owner(cfg_default, {"storage_backend": "tsv"}) is False

    cfg_tsv = configparser.ConfigParser(interpolation=None)
    cfg_tsv.read_dict({"storage": {"backend": "tsv"}})
    assert state_runtime._has_preference_owner(cfg_tsv, {"storage_backend": ""}) is False
    assert state_runtime._has_preference_owner(cfg_tsv, {"storage_backend": "sqlite"}) is True

    cfg_batch = configparser.ConfigParser(interpolation=None)
    cfg_batch.read_dict({"translation": {"lemma_batch_size": "0"}})
    assert desk._parse_lemma_batch_size(cfg_batch) == 0
    cfg_batch.set("translation", "lemma_batch_size", "15")
    assert desk._parse_lemma_batch_size(cfg_batch) == 15
    for neg in ("-1", "-5", "-0"):
        cfg_batch.set("translation", "lemma_batch_size", neg)
        with pytest.raises(ValueError, match="lemma_batch_size"):
            desk._parse_lemma_batch_size(cfg_batch)

    srv_defaults = desk._resolve_lookup_server_settings({}, None, "", "20261216000001", "20261216000001")
    assert srv_defaults["is_interactive"] is True

    # Owner Decision 4A: no synthetic SQLite cache tooltip attribution
    assert desk.format_provenance_tooltip("cached:sqlite") != "Loaded from session cache (SQLite)"
    assert desk.format_translation_cell_tooltip("дом", None) == "дом"


# ---------------------------------------------------------------------------
# 8. Self-declared port derivation & testing isolation (Step 7.5 Task 4.1)
# ---------------------------------------------------------------------------


def test_testing_isolation_config_schema_parity_and_validation():
    """Step 7.5 Task 4.1: TestingIsolationConfig matches JSON Schema and validates port invariants."""
    assert_dataclass_schema_parity(isolation_cfg.TestingIsolationConfig)
    default_cfg = isolation_cfg.TestingIsolationConfig()
    validate_dataclass(default_cfg)
    assert isolation_cfg.TestingIsolationConfig.from_config(default_cfg) is default_cfg

    cp = configparser.ConfigParser(interpolation=None)
    cp.read_dict(
        {
            "server": {"port": "18335"},
            "testing": {
                "controller_port": "28335",
                "spacy_twin_port": "28081",
                "translation_twin_port": "28082",
                "intellifiller_twin_port": "28083",
                "anki_connect_twin_port": "28765",
                "extra_protected_ports": "9100, 9200",
            },
        }
    )
    parsed = isolation_cfg.TestingIsolationConfig.from_config(cp)
    assert parsed == isolation_cfg.TestingIsolationConfig(
        controller_port=28335,
        spacy_twin_port=28081,
        translation_twin_port=28082,
        intellifiller_twin_port=28083,
        anki_connect_twin_port=28765,
        extra_protected_ports=(9100, 9200),
    )
    validate_dataclass(parsed)

    with pytest.raises(ValueError):
        isolation_cfg.TestingIsolationConfig(controller_port=80)
    with pytest.raises(ValueError):
        isolation_cfg.TestingIsolationConfig(controller_port=70000)
    with pytest.raises(ValueError):
        isolation_cfg.TestingIsolationConfig(controller_port=True)
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.TestingIsolationConfig(controller_port=9100, extra_protected_ports=(9100,))


def test_derive_protected_ports_dynamic_zero_hardcoded_defaults():
    """Step 7.5 Task 4.1: Protected ports are derived dynamically from config with zero hardcoded magic ports."""
    empty_cp = configparser.ConfigParser(interpolation=None)
    assert isolation_cfg.derive_protected_ports(empty_cp) == frozenset()

    custom_cp = configparser.ConfigParser(interpolation=None)
    custom_cp.read_dict(
        {
            "server": {"port": "19444", "controller_port": "19445"},
            "services": {
                "spacy_server_url": "http://127.0.0.1:9081/process",
                "translation_server_url": "http://localhost:9082/translate",
                "intellifiller_server_url": "http://127.0.0.1:9083/enrich",
                "anki_connect_url": "http://127.0.0.1:9765",
            },
            "intellifiller": {"base_url": "http://127.0.0.1:11434/v1"},
            "testing": {"extra_protected_ports": "9100, 9200, 9100"},
        }
    )
    assert isolation_cfg.derive_protected_ports(custom_cp) == frozenset(
        {19444, 19445, 9081, 9082, 9083, 9765, 11434, 9100, 9200}
    )

    remote_llm_cp = configparser.ConfigParser(interpolation=None)
    remote_llm_cp.read_dict(
        {
            "server": {"port": "19555"},
            "intellifiller": {"base_url": "https://api.openai.com:443/v1"},
        }
    )
    assert isolation_cfg.derive_protected_ports(remote_llm_cp) == frozenset({19555})


def test_resolve_testing_port_validation_and_collision_fail_fast():
    """Step 7.5 Task 4.1: resolve_testing_port defaults to 0, validates bounds, and fails fast on live collisions."""
    cp = configparser.ConfigParser(interpolation=None)
    cp.read_dict(
        {
            "server": {"port": "18335"},
            "services": {"spacy_server_url": "http://127.0.0.1:8081/process"},
            "testing": {"controller_port": "", "spacy_twin_port": "28081"},
        }
    )
    assert isolation_cfg.resolve_testing_port(cp, "controller_port") == 0
    assert isolation_cfg.resolve_testing_port(cp, "translation_twin_port") == 0
    assert isolation_cfg.resolve_testing_port(cp, "spacy_twin_port") == 28081

    with pytest.raises(ValueError, match="Unknown"):
        isolation_cfg.resolve_testing_port(cp, "not_a_port_key")

    for bad_raw in ("80", "1023", "65536", "-1", "abc"):
        bad_cp = configparser.ConfigParser(interpolation=None)
        bad_cp.read_dict({"testing": {"controller_port": bad_raw}})
        with pytest.raises(ValueError, match="controller_port"):
            isolation_cfg.resolve_testing_port(bad_cp, "controller_port")

    with pytest.raises(ValueError, match="controller_port"):
        isolation_cfg.resolve_testing_port({"testing": {"controller_port": True}}, "controller_port")

    collision_cp = configparser.ConfigParser(interpolation=None)
    collision_cp.read_dict(
        {
            "server": {"port": "18335"},
            "services": {"spacy_server_url": "http://127.0.0.1:8081/process"},
            "testing": {"controller_port": "18335", "spacy_twin_port": "8081"},
        }
    )
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.resolve_testing_port(collision_cp, "controller_port")
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.resolve_testing_port(collision_cp, "spacy_twin_port")


def test_isolation_urlsplit_fail_fast_and_pairwise_collisions():
    """Step 7.8 Task 1.1: urlsplit userinfo/IPv6 parsing, :100000/:abc/-0 fail-fast, pairwise [testing] collisions."""
    userinfo_cp = configparser.ConfigParser(interpolation=None)
    userinfo_cp.read_dict(
        {
            "services": {
                "spacy_server_url": "http://[::1]:8081/process",
                "translation_server_url": "http://user:pass@127.0.0.1:8083/enrich",
                "intellifiller_server_url": "http://user:pass@127.0.0.1/no-port",
                "anki_connect_url": "http://[::1]/no-port",
            },
            "intellifiller": {"base_url": "http://user:pass@[::1]:8084/v1"},
        }
    )
    assert isolation_cfg.derive_protected_ports(userinfo_cp) == frozenset({8081, 8083, 8084})

    for bad_url in (
        "http://127.0.0.1:100000/process",
        "http://127.0.0.1:abc/process",
        "http://127.0.0.1:0/process",
        "http://127.0.0.1:-0/process",
        "http://127.0.0.1:/process",
        "http://127.0.0.1:80:90/process",
        "http://[::1/process",
        "http://[::1]extra/process",
    ):
        bad_url_cp = configparser.ConfigParser(interpolation=None)
        bad_url_cp.read_dict({"services": {"spacy_server_url": bad_url}})
        with pytest.raises(ValueError):
            isolation_cfg.derive_protected_ports(bad_url_cp)

    neg_zero_server = configparser.ConfigParser(interpolation=None)
    neg_zero_server.read_dict({"server": {"port": "-0"}})
    with pytest.raises(ValueError, match="port"):
        isolation_cfg.derive_protected_ports(neg_zero_server)

    neg_zero_extra = configparser.ConfigParser(interpolation=None)
    neg_zero_extra.read_dict({"testing": {"extra_protected_ports": "-0"}})
    with pytest.raises(ValueError, match="extra_protected_ports"):
        isolation_cfg.derive_protected_ports(neg_zero_extra)

    neg_zero_testing = configparser.ConfigParser(interpolation=None)
    neg_zero_testing.read_dict({"testing": {"controller_port": "-0"}})
    with pytest.raises(ValueError, match="controller_port"):
        isolation_cfg.resolve_testing_port(neg_zero_testing, "controller_port")

    # Multiple zero (ephemeral) ports remain valid; pairwise non-zero collisions raise ValueError
    assert isolation_cfg.TestingIsolationConfig(controller_port=0, spacy_twin_port=0).controller_port == 0
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.TestingIsolationConfig(controller_port=28081, spacy_twin_port=28081)
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.TestingIsolationConfig(spacy_twin_port=28082, translation_twin_port=28082)

    dup_cp = configparser.ConfigParser(interpolation=None)
    dup_cp.read_dict(
        {
            "testing": {
                "controller_port": "28335",
                "spacy_twin_port": "28335",
            }
        }
    )
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.TestingIsolationConfig.from_config(dup_cp)

    # Centralized OFFLINE_MOCK_PORT (59999) rejection and existing-instance protected_ports re-validation
    mock_cp = configparser.ConfigParser(interpolation=None)
    mock_cp.read_dict({"testing": {"controller_port": str(isolation_cfg.OFFLINE_MOCK_PORT)}})
    with pytest.raises(ValueError, match="OFFLINE_MOCK_PORT"):
        isolation_cfg.resolve_testing_port(mock_cp, "controller_port")
    with pytest.raises(ValueError, match="OFFLINE_MOCK_PORT"):
        isolation_cfg.TestingIsolationConfig(spacy_twin_port=isolation_cfg.OFFLINE_MOCK_PORT)

    existing_cfg = isolation_cfg.TestingIsolationConfig(controller_port=28081)
    assert isolation_cfg.TestingIsolationConfig.from_config(existing_cfg, protected_ports={29999}) is existing_cfg
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.TestingIsolationConfig.from_config(existing_cfg, protected_ports={28081})


def test_offline_probe_predicates_and_storage_backend_empty_override():
    """Step 7.7 Task 1.3: Offline probe short-circuit predicates and storage_backend_setting empty-override parity."""
    offline_set = {"argos"}
    assert lemma_routing.should_probe_offline_fallback("offline_fallback", "google", offline_set) is True
    assert lemma_routing.should_probe_offline_fallback("offline_fallback", "argos", offline_set) is False
    assert lemma_routing.should_probe_offline_fallback("chain", "google", offline_set) is False
    assert lemma_routing.should_probe_offline_fallback("offline_fallback", "google", set()) is False

    assert lemma_routing.find_future_offline_candidate(["deepl", "google"], 1, offline_set) is None
    assert lemma_routing.find_future_offline_candidate(["deepl", "google", "argos"], 1, offline_set) == 2
    assert lemma_routing.find_future_offline_candidate(["argos", "google"], 1, offline_set) is None

    assert lemma_routing.has_remaining_offline_candidate(["deepl", "google"], set(), offline_set) is False
    assert lemma_routing.has_remaining_offline_candidate(["deepl", "argos"], {"argos"}, offline_set) is False
    assert lemma_routing.has_remaining_offline_candidate(["deepl", "argos"], {"deepl"}, offline_set) is True

    assert lemma_routing.should_probe_host_offline(
        "chain", "google", set(), True, candidates=["google", "deepl"], offline_providers=offline_set
    ) is False
    assert lemma_routing.should_probe_host_offline(
        "chain", "google", {"argos"}, True, candidates=["google", "deepl", "argos"], offline_providers=offline_set
    ) is False
    assert lemma_routing.should_probe_host_offline(
        "chain", "google", set(), True, candidates=["google", "deepl", "argos"], offline_providers=offline_set
    ) is True
    assert lemma_routing.should_probe_host_offline(
        "chain", "argos", set(), True, candidates=["argos", "google"], offline_providers=offline_set
    ) is False

    assert lemma_routing.should_probe_single_failover_offline(
        ["deepl", "google"], 0, "deepl", "chain", True, offline_set
    ) is False
    assert lemma_routing.should_probe_single_failover_offline(
        ["argos", "google"], 0, "argos", "chain", True, offline_set
    ) is False
    assert lemma_routing.should_probe_single_failover_offline(
        ["deepl", "google", "argos"], 0, "deepl", "chain", True, offline_set
    ) is True

    cfg_tsv = configparser.ConfigParser(interpolation=None)
    cfg_tsv.read_dict({"storage": {"backend": "tsv"}})
    assert desk.storage_backend_setting(cfg_tsv, {"storage_backend": ""}) == "tsv"
    assert desk.storage_backend_setting(cfg_tsv, {"storage_backend": "   "}) == "tsv"
    assert desk.storage_backend_setting(cfg_tsv, {"storage_backend": "sqlite"}) == "sqlite"
    assert desk.storage_backend_setting(configparser.ConfigParser(interpolation=None), {}) == "sqlite"


def test_run_goldens_cli_mutual_exclusion_and_output_verification(tmp_path: Path):
    """Step 7.8 Task 1.4: Mutually exclusive --isolated/--live-unsafe flags and strict HTML/SQLite golden verifier."""
    import sqlite3
    from profiling import run_goldens

    parser = run_goldens.build_arg_parser()
    assert parser.parse_args([]).live_unsafe is False
    iso_args = parser.parse_args(["--isolated"])
    assert iso_args.isolated is True and iso_args.live_unsafe is False
    live_args = parser.parse_args(["--live-unsafe"])
    assert live_args.live_unsafe is True and live_args.isolated is False
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--isolated", "--live-unsafe"])
    assert exc_info.value.code == 2

    class _SmcStub:
        def get_expected_window_count(self, n: int) -> int:
            return n + 1

    zid = "20261217120001"
    db_path = tmp_path / "golden_check.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE sessions (zid TEXT PRIMARY KEY)")
        conn.execute(
            "CREATE TABLE sentences (session_zid TEXT, sentence_index INTEGER, sentence_destination TEXT)"
        )
        conn.execute("CREATE TABLE words (session_zid TEXT, lemma TEXT, word_destination TEXT)")
        conn.execute("INSERT INTO sessions (zid) VALUES (?)", (zid,))
        conn.execute(
            "INSERT INTO sentences (session_zid, sentence_index, sentence_destination) VALUES (?, 1, 'tr1')",
            (zid,),
        )
        conn.execute(
            "INSERT INTO sentences (session_zid, sentence_index, sentence_destination) VALUES (?, 2, 'tr2')",
            (zid,),
        )
        conn.execute(
            "INSERT INTO words (session_zid, lemma, word_destination) VALUES (?, 'house', 'дом')",
            (zid,),
        )
        conn.commit()
    finally:
        conn.close()

    bootstrap_tag = f'<script id="kardenwort-bootstrap" type="application/json">{{"zid": "{zid}"}}</script>'
    valid_html = f"<!DOCTYPE html><html><body>{bootstrap_tag}<div>{zid}</div></body></html>"
    html_bytes, db_sents, db_words, passed = run_goldens._verify_isolated_golden_output(
        valid_html,
        db_path,
        zid,
        "First sentence.\nSecond sentence.",
        ["s1", "s2"],
        3,
        _SmcStub(),
        spacy_requests=1,
        translation_requests=1,
        expect_text_translations=True,
        expect_word_translations=True,
    )
    assert html_bytes == len(valid_html.encode("utf-8"))
    assert db_sents == 2 and db_words == 1 and passed is True

    # Rejects empty HTML, missing <html>, missing ZID, missing/invalid bootstrap JSON, ZID mismatch
    bad_htmls = (
        "",
        "   ",
        f"<div>{zid}</div>",
        "<html><body>no-id</body></html>",
        f"<html><body><div>{zid}</div></body></html>",
        f'<html><body><script id="kardenwort-bootstrap">{{bad json</script><div>{zid}</div></body></html>',
        (
            '<html><body><script id="kardenwort-bootstrap">'
            f'{{"zid":"99999999999999"}}</script><div>{zid}</div></body></html>'
        ),
    )
    for bad_html in bad_htmls:
        with pytest.raises(AssertionError):
            run_goldens._verify_isolated_golden_output(
                bad_html, db_path, zid, "Hello world.", ["s1", "s2"], 3, _SmcStub()
            )
    # Rejects per-fixture bounds violation, zero twin traffic, window mismatch, missing DB, sentence mismatch
    with pytest.raises(AssertionError, match="outside"):
        run_goldens._verify_isolated_golden_output(
            valid_html,
            db_path,
            zid,
            "Hello world.",
            ["s1", "s2"],
            3,
            _SmcStub(),
            fixture_name="20260807190100-golden.en",
        )
    with pytest.raises(AssertionError, match="SpaCy"):
        run_goldens._verify_isolated_golden_output(
            valid_html, db_path, zid, "Hello world.", ["s1", "s2"], 3, _SmcStub(), spacy_requests=0
        )
    with pytest.raises(AssertionError, match="Translation"):
        run_goldens._verify_isolated_golden_output(
            valid_html,
            db_path,
            zid,
            "Hello world.",
            ["s1", "s2"],
            3,
            _SmcStub(),
            translation_requests=0,
            expect_text_translations=True,
        )
    with pytest.raises(AssertionError):
        run_goldens._verify_isolated_golden_output(
            valid_html, db_path, zid, "Hello world.", ["s1", "s2"], 2, _SmcStub()
        )
    with pytest.raises(AssertionError):
        run_goldens._verify_isolated_golden_output(
            valid_html, tmp_path / "missing.db", zid, "Hello world.", ["s1", "s2"], 3, _SmcStub()
        )
    with pytest.raises(AssertionError):
        run_goldens._verify_isolated_golden_output(
            valid_html, db_path, zid, "Hello world.", ["s1"], 2, _SmcStub()
        )

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE sentences SET sentence_destination = ''")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(AssertionError, match="sentence translations"):
        run_goldens._verify_isolated_golden_output(
            valid_html,
            db_path,
            zid,
            "Hello world.",
            ["s1", "s2"],
            3,
            _SmcStub(),
            expect_text_translations=True,
        )

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM words")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(AssertionError):
        run_goldens._verify_isolated_golden_output(
            valid_html, db_path, zid, "Hello world.", ["s1", "s2"], 3, _SmcStub()
        )


def test_quality_gate_non_silent_skip_failures_and_allow_skip_opt_in(tmp_path: Path):
    """Step 7.8 Task 1.5: Unconfigured holdout, all-skipped E5, missing openspec, and missing clone DB fail."""
    from scripts import run_quality_gate as rqg

    assert rqg.parse_args(["--tier", "holdout"]).allow_skip is False
    assert rqg.parse_args(["--tier", "holdout", "--allow-skip"]).allow_skip is True

    assert rqg._run_holdout(compact=True, allow_skip=False, env={}) == 1
    assert rqg._run_holdout(compact=True, allow_skip=True, env={}) == 0

    missing_db = tmp_path / "missing_live.db"
    assert rqg._run_clone(compact=True, allow_skip=False, live_db_path=missing_db) == 1
    assert rqg._run_clone(compact=True, allow_skip=True, live_db_path=missing_db) == 0

    all_skipped = rqg.StepOutcome("E5", True, 0.5, "10 skipped in 0.50s", details="10 skipped in 0.50s")
    e5_fail = rqg._evaluate_e5_outcome(all_skipped, allow_skip=False)
    assert e5_fail.ok is False and e5_fail.skipped is False
    e5_opt = rqg._evaluate_e5_outcome(all_skipped, allow_skip=True)
    assert e5_opt.ok is True and e5_opt.skipped is True

    # Step 7.13 Task 4.1: partial skips ALSO fail under allow_skip=False across E5, clone, holdout, and E0
    partial_skip = rqg.StepOutcome(
        "clone", True, 0.7, "1 passed, 2 skipped in 0.70s", details="1 passed, 2 skipped in 0.70s"
    )
    partial_fail = rqg._evaluate_skip_sensitive_outcome(partial_skip, allow_skip=False, hint="fix skips")
    assert partial_fail.ok is False and partial_fail.skipped is False
    partial_opt = rqg._evaluate_skip_sensitive_outcome(partial_skip, allow_skip=True, hint="fix skips")
    assert partial_opt.ok is True and partial_opt.skipped is True

    e5_passed = rqg.StepOutcome("E5", True, 1.0, "11 passed in 1.00s", details="11 passed in 1.00s")
    assert rqg._evaluate_e5_outcome(e5_passed, allow_skip=False) == e5_passed

    # Passing _run_subprocess prefers stdout summary over trailing stderr warnings
    assert rqg._select_subprocess_summary(
        "[PASS] isolated goldens (10 fixture(s))",
        "DeprecationWarning: trailing stderr noise",
        ok=True,
        returncode=0,
    ) == "[PASS] isolated goldens (10 fixture(s))"
    assert "fatal stderr" in rqg._select_subprocess_summary("partial stdout", "fatal stderr", ok=False, returncode=1)

    # Auto-discovery of sibling wiki/ when openspec/ exists
    from tests.static import test_docs_and_intent_hygiene as wiki_mod

    vault_like = tmp_path / "vault"
    (vault_like / "openspec").mkdir(parents=True)
    (vault_like / "wiki").mkdir(parents=True)
    (vault_like / "wiki" / "index.md").write_text("---\nokf_version: '0.3'\n---\n", encoding="utf-8")
    assert rqg._discover_wiki_root(vault_like, env={}) == (vault_like / "wiki").resolve()
    assert wiki_mod.resolve_wiki_root(vault_like, env={}) == (vault_like / "wiki").resolve()
    assert wiki_mod.resolve_wiki_root(tmp_path / "no-openspec", env={}) is None

    os_fail = rqg._step_openspec_validate(allow_skip=False, openspec_dir_exists=True, openspec_cmd=None)
    assert os_fail.ok is False and os_fail.skipped is False
    os_opt = rqg._step_openspec_validate(allow_skip=True, openspec_dir_exists=True, openspec_cmd=None)
    assert os_opt.ok is True and os_opt.skipped is True

    assert rqg._resolve_openspec_validate_inputs(
        True, rqg._UNSET, resolve_cmd=lambda: ["openspec"]
    ) == (True, ["openspec"])
    assert rqg._resolve_openspec_validate_inputs(
        True, None, resolve_cmd=lambda: ["openspec"]
    ) == (True, None)


def test_port_allocators_reject_reserved_and_exhausted_ranges(tmp_path: Path):
    """Step 7.9/7.10/7.12: Zero-socket checks for reserved, firewall-protected, exhausted, and mixed twin ports."""
    from http.server import BaseHTTPRequestHandler
    from kardenwort_isolation import OFFLINE_MOCK_PORT
    from profiling import run_goldens
    from tests.browser_test_server import create_browser_test_server
    from tests.fixtures.sidecar_twins import _plan_suite_twin_kwargs
    from tests.live_asset_firewall import LiveAssetPolicy, temporary_firewall_policy

    with pytest.raises(ValueError, match="reserved or protected"):
        create_browser_test_server(BaseHTTPRequestHandler, port=OFFLINE_MOCK_PORT)
    with pytest.raises(ValueError, match="reserved or protected"):
        create_browser_test_server(BaseHTTPRequestHandler, port=28081, excluded_ports={28081})
    with pytest.raises(RuntimeError, match="unblocked ephemeral"):
        create_browser_test_server(BaseHTTPRequestHandler, excluded_ports=range(49152, 65536))
    with pytest.raises(ValueError, match="OFFLINE_MOCK_PORT"):
        run_goldens._bind_isolated_enqueue_server(OFFLINE_MOCK_PORT, frozenset(), "tok")
    with pytest.raises(ValueError, match="live protected port"):
        run_goldens._bind_isolated_enqueue_server(28081, frozenset({28081}), "tok")

    # Step 7.10: create_browser_test_server enforces active firewall protected_ports automatically
    fake_root = tmp_path / "fake-fw-repo"
    fake_root.mkdir()
    (fake_root / "config.ini").write_text(
        "[server]\nport = 18335\n[testing]\nextra_protected_ports = 54321\n",
        encoding="utf-8",
    )
    fake_policy = LiveAssetPolicy.from_repo(fake_root)
    with temporary_firewall_policy(fake_policy):
        with pytest.raises(ValueError, match="reserved or protected"):
            create_browser_test_server(BaseHTTPRequestHandler, port=54321)

    # Step 7.12: mixed ephemeral + explicit twin port planning excludes sibling explicit ports & rejects duplicates
    mixed_plan = _plan_suite_twin_kwargs(
        (
            ("spacy", None, 0),
            ("translation", None, 52101),
            ("intellifiller", None, 0),
            ("ankiconnect", {"port": 52102}, 0),
        ),
        protected_ports=(18335, 8081),
    )
    assert set(mixed_plan["spacy"]["excluded_ports"]) == {18335, 8081, 52101, 52102}
    assert set(mixed_plan["intellifiller"]["excluded_ports"]) == {18335, 8081, 52101, 52102}
    assert mixed_plan["translation"]["port"] == 52101
    assert set(mixed_plan["translation"]["excluded_ports"]) == {18335, 8081, 52102}
    assert mixed_plan["ankiconnect"]["port"] == 52102
    assert set(mixed_plan["ankiconnect"]["excluded_ports"]) == {18335, 8081, 52101}
    with pytest.raises(ValueError, match="collides with twin spacy"):
        _plan_suite_twin_kwargs(
            (
                ("spacy", {"port": 52101}, 0),
                ("translation", None, 52101),
                ("intellifiller", None, 0),
                ("ankiconnect", None, 0),
            ),
            protected_ports=(18335,),
        )


def test_benchmark_storage_case_zids_are_distinct_and_valid():
    """E7 benchmark storage cases derive distinct 14-digit ZIDs per backend and size."""
    from scripts import benchmark_release_interactions as bench

    zids = [
        bench._storage_case_zid(backend_idx, size_idx)
        for backend_idx in (0, 1)
        for size_idx in (0, 1, 2)
    ]
    assert len(set(zids)) == 6
    assert all(len(z) == 14 and z.isascii() and z.isdigit() for z in zids)

    # Step 7.13 Task 4.2: conservative p95_ms latency budget enforcement and CLI flags
    parser = bench.build_arg_parser()
    defaults = parser.parse_args([])
    assert defaults.budget_scale == 1.0 and defaults.no_enforce_budgets is False
    tuned = parser.parse_args(["--budget-scale", "1.5", "--no-enforce-budgets"])
    assert tuned.budget_scale == 1.5 and tuned.no_enforce_budgets is True

    passing_result = {
        "browser": [
            {
                "rows": 100,
                "mode": "lookup",
                "python_render_ms": 120.0,
                "page_initialize_ms": 800.0,
                "operations": {"membership": {"p95_ms": 40.0}},
            },
            {
                "rows": 1000,
                "mode": "container",
                "python_render_ms": 450.0,
                "page_initialize_ms": 1500.0,
                "operations": {"bulk": {"p95_ms": 200.0}},
            },
            {
                "rows": 5000,
                "mode": "lookup",
                "python_render_ms": 900.0,
                "page_initialize_ms": 4500.0,
                "operations": {"filter": {"p95_ms": 850.0}},
            },
        ],
        "storage": [
            {"backend": "sqlite", "rows": 1000, "cold": {"p95_ms": 120.0}, "warm": {"p95_ms": 20.0}},
        ],
    }
    assert bench.evaluate_latency_budgets(passing_result) == []

    breaching_result = {
        "browser": [
            {
                "rows": 100,
                "mode": "lookup",
                "python_render_ms": 2500.0,
                "page_initialize_ms": 12000.0,
                "operations": {"membership": {"p95_ms": 300.0}},
            },
        ],
        "storage": [
            {"backend": "sqlite", "rows": 100, "cold": {"p95_ms": 1500.0}, "warm": {"p95_ms": 1200.0}},
        ],
    }
    violations = bench.evaluate_latency_budgets(breaching_result)
    assert len(violations) == 5, violations
    assert bench.evaluate_latency_budgets(breaching_result, budget_scale=2.0) == []
    with pytest.raises(ValueError, match="positive"):
        bench.evaluate_latency_budgets(passing_result, budget_scale=0.0)


def test_bcp47_tsv_filename_parser_and_companion_txt_precedence(tmp_path: Path):
    """Step 7.13 Task 1.2: Strict BCP-47 tag validation, bundle filename parsing, and companion .txt precedence."""
    cases = [
        ("20261216120000-hello.en.tsv", "hello", "en"),
        ("20261216120000-hello.de.tsv", "hello", "de"),
        ("20261216120000-hello.und.tsv", "hello", "und"),
        ("20261216120000-text.zh-cn.tsv", "text", "zh-cn"),
        ("20261216120000-ola.pt_br.tsv", "ola", "pt_br"),
        ("20261216120000-text.zh-Hans.tsv", "text", "zh-hans"),
        ("20261216120000-text.sr-Latn.tsv", "text", "sr-latn"),
        ("20261216120000-text.es-419.tsv", "text", "es-419"),
        ("20261216120000-dr.smith.tsv", "dr.smith", ""),
        ("20261216120000-bad.a-.tsv", "bad.a-", ""),
        ("20261216120000-bad.-a.tsv", "bad.-a", ""),
    ]
    for fname, exp_slug, exp_lang in cases:
        slug, lang = desk._parse_tsv_filename_slug_and_language(Path(fname))
        assert (slug, lang) == (exp_slug, exp_lang), f"failed on {fname}"

    assert desk._language_from_tsv_path(Path("20261216120000-dr.smith.tsv")) is None
    assert desk._language_from_tsv_path(Path("20261216120000-text.zh-Hans.tsv")) == "zh-Hans"

    # parse_tsv_to_bundle delegates to unified BCP-47 parser for dotted and regional filenames
    tsv_text = "SentenceSourceIndex\tSentenceSource\tWordSource\n1\tHello.\tHello\n"
    bundle_und = desk.parse_tsv_to_bundle(tsv_text, filename="20261216120000-hello.und.tsv")
    assert bundle_und["session"]["slug"] == "hello"
    assert bundle_und["session"]["source_language"] == "und"

    bundle_pt = desk.parse_tsv_to_bundle(tsv_text, filename="20261216120000-ola.pt_br.tsv")
    assert bundle_pt["session"]["slug"] == "ola"
    assert bundle_pt["session"]["source_language"] == "pt_br"

    bundle_zh = desk.parse_tsv_to_bundle(tsv_text, filename="20261216120000-text.zh-Hans.tsv")
    assert bundle_zh["session"]["slug"] == "text"
    assert bundle_zh["session"]["source_language"] == "zh-hans"

    bundle_dotted = desk.parse_tsv_to_bundle(tsv_text, filename="20261216120000-dr.smith.tsv")
    assert bundle_dotted["session"]["slug"] == "dr.smith"
    assert bundle_dotted["session"]["source_language"] == "en"

    # TsvStorageAdapter.restore_session prefers exact tsv_path.with_suffix(".txt") over earlier sidecars
    res_dir = tmp_path / "results"
    res_dir.mkdir()
    zid = "20261218201000"
    tsv_file = res_dir / f"{zid}-hello.und.tsv"
    tsv_file.write_text(tsv_text, encoding="utf-8")
    (res_dir / f"{zid}-hello.en.txt").write_text("ENGLISH SIDECAR", encoding="utf-8")
    (res_dir / f"{zid}-hello.und.txt").write_text("EXACT SOURCE TEXT", encoding="utf-8")
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict({"settings": {"default_target_language": "en"}})
    tsv_adapter = desk.TsvStorageAdapter(config=cfg, resolved_paths={"results_dir": res_dir})
    restored = tsv_adapter.restore_session(zid, results_dir=res_dir)
    assert restored["slug"] == "hello"
    assert restored["source_language"] == "und"
    assert restored["txt_path"] == res_dir / f"{zid}-hello.und.txt"
    assert restored["source_text"] == "EXACT SOURCE TEXT"

    # When exact .und.txt is absent, prefers <zid>-<slug>.txt over <target_lang>.txt sidecar
    (res_dir / f"{zid}-hello.und.txt").unlink()
    (res_dir / f"{zid}-hello.txt").write_text("SLUG SOURCE TEXT", encoding="utf-8")
    restored_slug_txt = tsv_adapter.restore_session(zid, results_dir=res_dir)
    assert restored_slug_txt["txt_path"] == res_dir / f"{zid}-hello.txt"
    assert restored_slug_txt["source_text"] == "SLUG SOURCE TEXT"


def test_task_1_4_backend_secrets_isolation_and_config_hygiene(tmp_path: Path, monkeypatch):
    """Step 7.13 Task 1.4: blank-line alignment, secrets ~user/explicit, isolation ipaddress/union, backend hygiene."""
    import ast
    import kardenwort_db

    # 1. parse_source_sentences drops blank lines in multi mode even with multi_mode_remove_empty_lines = false
    for decompose in ("false", "true"):
        cp_multi = configparser.ConfigParser(interpolation=None)
        cp_multi.read_dict(
            {
                "settings": {"multi_mode_remove_empty_lines": "false"},
                "sentences_mode": {"multi_mode_decompose": decompose},
            }
        )
        sents, synced_text, _ = desk.parse_source_sentences("A.\n\nB.", "multi", cp_multi)
        assert sents == ["A.", "B."]
        assert synced_text == "A.\nB."

    # 2. kardenwort_secrets rejects ~user/... and marks explicit non-default syntax matching default_path as explicit
    lin_home = PurePosixPath("/home/alice")
    for bad_tilde in ("~bob/secrets.ini", "~alice"):
        cp_tilde = configparser.ConfigParser(interpolation=None)
        cp_tilde.read_dict({"secrets": {"secrets_file": bad_tilde}})
        with pytest.raises(ValueError, match="named-user tilde"):
            secrets_store.resolve_secrets_location(cp_tilde, env={}, home_dir=lin_home)

    cp_abs_default = configparser.ConfigParser(interpolation=None)
    cp_abs_default.read_dict({"secrets": {"secrets_file": "/home/alice/.kardenwort/secrets.ini"}})
    abs_path, abs_explicit = secrets_store.resolve_secrets_location(cp_abs_default, env={}, home_dir=lin_home)
    assert abs_path == PurePosixPath("/home/alice/.kardenwort/secrets.ini")
    assert abs_explicit is True

    missing_explicit_cfg = configparser.ConfigParser(interpolation=None)
    missing_explicit_cfg.read_dict(
        {"secrets": {"secrets_file": str(tmp_path / ".kardenwort" / "secrets.ini")}}
    )
    with pytest.raises(ValueError, match="not found"):
        secrets_store.load_secrets_config(missing_explicit_cfg, env={}, home_dir=tmp_path)

    # 3. kardenwort_isolation ipaddress loopback, schemeless/empty-host rejection, and protected port union
    valid_loopbacks = (
        "localhost",
        "localhost.",
        "127.0.0.1",
        "127.4.5.6",
        "::1",
        "[0:0:0:0:0:0:0:1]",
        "[::ffff:127.0.0.1]",
    )
    for valid_lb in valid_loopbacks:
        assert isolation_cfg._is_loopback_host(valid_lb) is True, valid_lb
    for invalid_lb in ("127.example.com", "[::ffff:192.168.1.1]", "example.com", ""):
        assert isolation_cfg._is_loopback_host(invalid_lb) is False, invalid_lb

    for bad_url in ("127.0.0.1:8081", "localhost:8081", "http://:8081", "http://[]:8081"):
        bad_url_cp = configparser.ConfigParser(interpolation=None)
        bad_url_cp.read_dict({"services": {"spacy_server_url": bad_url}})
        with pytest.raises(ValueError):
            isolation_cfg.derive_protected_ports(bad_url_cp)

    union_cp = configparser.ConfigParser(interpolation=None)
    union_cp.read_dict(
        {
            "server": {"port": "18335"},
            "testing": {"controller_port": "18335"},
        }
    )
    with pytest.raises(ValueError, match="collides"):
        isolation_cfg.TestingIsolationConfig.from_config(union_cp, protected_ports={29999})

    # 4. get_deepl_key normalizes str base_dir; run_google_translation does not resolve deepl_key
    dl_cfg = configparser.ConfigParser(interpolation=None)
    dl_cfg.read_dict({"environment": {"deepl_settings_file": "missing-deepl.ini"}})
    assert desk.get_deepl_key(dl_cfg, str(tmp_path)) is None

    deepl_lookups: list[object] = []
    seen_google_kwargs: list[dict[str, object]] = []
    monkeypatch.setattr(desk, "get_deepl_key", lambda *a, **kw: deepl_lookups.append(a) or "SHOULD_NOT_BE_READ")
    ok_google = {"status": "success", "translated_text": "ok", "provider": "google"}
    monkeypatch.setattr(
        desk,
        "query_translation_server",
        lambda *a, **kw: seen_google_kwargs.append(kw) or ok_google,
    )
    g_cfg = configparser.ConfigParser(interpolation=None)
    g_cfg.read_dict({"services": {"translation_server_url": "http://127.0.0.1:18082"}})
    assert str(desk.run_google_translation("Hi", "en", "ru", g_cfg, {"base_dir": str(tmp_path)})) == "ok"
    assert deepl_lookups == []
    assert seen_google_kwargs[0]["deepl_api_key"] is None

    # 5. _fast_path_run_tier3_concurrent collects thread errors via future.result()
    err_exc = desk.TranslationException("rate limited", envelope={"code": "ERR_GOOGLE_RATE_LIMIT"})
    t3_cfg = configparser.ConfigParser(interpolation=None)
    t3_cfg.read_dict({"pipeline": {"failover_strategy": "strict", "lemma_provider_chain": "google"}})
    ctx = desk._LemmaFastPathCtx(
        source="de",
        target="ru",
        config=t3_cfg,
        resolved_paths={},
        zid="20261218201401",
        on_failover=None,
        strategy="strict",
        candidates=["google"],
        active_provider="google",
        prov_tag="live:google",
        visited=set(),
        check_ips=[],
        provider_order=["google"],
        extra_kwargs={},
    )
    monkeypatch.setattr(desk, "_fast_path_try_single_candidate", lambda _c, _l, _p: (False, "", "live:google", err_exc))
    t3_res = desk._fast_path_run_tier3_concurrent(ctx, ["Haus", "Baum"], [])
    assert t3_res.error is err_exc

    # 6. _parse_row_nonneg_int delegates (CC == 1), get_db_logger removed, [secrets] comments cover all 3 sections
    assert desk._parse_row_nonneg_int(["\u00b2"], 0, 7) == 7
    assert desk._parse_row_nonneg_int(["42"], -1, 7) == 7
    assert desk._parse_row_nonneg_int(["42"], 0, 7) == 42
    assert not hasattr(kardenwort_db, "get_db_logger")

    desk_src = Path(desk.__file__).read_text(encoding="utf-8-sig")
    tree = ast.parse(desk_src)
    fn_node = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_parse_row_nonneg_int"
    )
    assert len(fn_node.body) == 1 and isinstance(fn_node.body[0], ast.Return)

    repo_root = Path(desk.__file__).resolve().parent
    for cfg_name in ("config.ini", "config.ini.template"):
        cfg_text = (repo_root / cfg_name).read_text(encoding="utf-8-sig")
        secrets_block = cfg_text.split("[secrets]", 1)[1].split("[services]", 1)[0]
        assert "[server]" in secrets_block and "[deepl]" in secrets_block and "[intellifiller]" in secrets_block


def test_admin_contracts_pure_scope_decoder_and_hierarchy_validators():
    """Step 7.14 Phase 1: Direct unit coverage for pure kardenwort_admin_contracts helpers."""
    import kardenwort_admin_contracts as ac

    # 1. Batch scope valid decoding: explicit dedup/exclusions, aliases, global filter, legacy booleans
    exp = ac.decode_batch_scope({"session_zids": ["s2", "s1", "s2"], "excluded_zids": ["s1"]})
    assert exp == ac.BatchScope("explicit", ("s2",), None, ("s1",))

    all_ex = ac.decode_batch_scope({"mode": "explicit", "zids": ["s1"], "excluded_zids": ["s1"]})
    assert all_ex == ac.BatchScope("explicit", (), None, ("s1",))

    glob = ac.decode_batch_scope(
        {
            "mode": "all_matching",
            "filter": {"query": " abc ", "language": "de", "assigned": "ASSIGNED", "project_id": 7},
            "excluded_zids": ["s9"],
        }
    )
    assert glob == ac.BatchScope("all_matching", (), ac.BatchFilter("abc", "de", True, 7), ("s9",))

    legacy_true = ac.decode_batch_scope({"all_matching": True, "filter": {}})
    assert legacy_true == ac.BatchScope("all_matching", (), ac.BatchFilter(), ())

    legacy_false = ac.decode_batch_scope({"all_matching": False, "session_zids": ["s1"]})
    assert legacy_false == ac.BatchScope("explicit", ("s1",), None, ())

    for bad_body in (
        {"mode": "explicit", "session_zids": [], "all_matching": "false"},
        {"mode": "all_matching", "all_matching": True, "filter": {}},
        {"mode": "all_matching", "all_matching": False, "filter": {}},
        {"all_matching": True},
        {"session_zids": ["s1"], "zids": ["s1"]},
        {"mode": "explicit", "session_zids": ["s1"], "filter": {}},
        {"mode": "all_matching", "filter": {"assigned": "unassignd"}},
        {"mode": "all_matching", "filter": {"assigned": 1}},
        {"mode": "all_matching", "filter": {"language": "all"}},
        {"mode": "all_matching", "filter": {"extra": "bad"}},
    ):
        with pytest.raises(ac.AdminContractError) as exc:
            ac.decode_batch_scope(bad_body)
        assert exc.value.error_code == "INVALID_PAYLOAD"

    # 2. Pure hierarchy assignment, restore, path, and diagnostic analysis
    active = {1: None, 2: 1, 3: 2, 4: None}
    ac.validate_project_parent_assignment(active, 2, 4)
    ac.validate_project_parent_assignment(active, 2, None)
    for target, parent in ((1, 1), (1, 2), (1, 3), (2, 999)):
        with pytest.raises(ac.AdminContractError):
            ac.validate_project_parent_assignment(active, target, parent)

    all_proj = {1: (None, "2026-01-01"), 2: (1, "2026-01-01")}
    assert ac.plan_and_validate_project_restore(all_proj, 2, restore_parents=True) == ((2,), (1,))
    with pytest.raises(ac.AdminContractError):
        ac.plan_and_validate_project_restore(all_proj, 2, restore_parents=False)

    damaged_rows = [
        {"id": 1, "parent_id": None, "title": "Ok"},
        {"id": 2, "parent_id": 3, "title": "CycA"},
        {"id": 3, "parent_id": 2, "title": "CycB"},
        {"id": 4, "parent_id": 99, "title": "Dangling"},
    ]
    diag = ac.diagnose_project_graph(damaged_rows)
    assert diag["ok"] is False
    assert diag["cycles"] == [[2, 3]]
    assert diag["dangling_parents"] == [{"project_id": 4, "parent_id": 99}]
    assert diag["unreachable_project_ids"] == [2, 3, 4]
    with pytest.raises(ac.AdminContractError):
        ac.resolve_project_ancestor_path({r["id"]: r for r in damaged_rows}, 2)
    with pytest.raises(ac.AdminContractError):
        ac.build_validated_project_tree(damaged_rows, {})
    assert len(ac.build_validated_project_tree(damaged_rows, {}, project_id=1)) == 1


def test_bundle_contracts_pure_ownership_and_seeded_sentence_reducer_permutations():
    """Step 7.14 Tasks 2.1-2.3: Direct unit & seeded permutation checks for kardenwort_bundle_contracts."""
    import random
    import kardenwort_bundle_contracts as bc

    # 1. Parent & child ownership validation
    assert bc.validate_parent_session_zid("20261219210001") == "20261219210001"
    for bad_parent in ("", "   ", "00000000000000", " 20261219210001", None, 123):
        with pytest.raises(bc.BundleContractError):
            bc.validate_parent_session_zid(bad_parent)

    bc.validate_child_owner({"sentence_index": 1}, "A", kind="sentences", index=0)
    bc.validate_child_owner({"session_zid": "A"}, "A", kind="sentences", index=0)
    for bad_owner in (None, "", "   ", "B", 99):
        with pytest.raises(bc.BundleContractError):
            bc.validate_child_owner({"session_zid": bad_owner}, "A", kind="words", index=0)

    # 2. Contraction shared coordinates allowed for distinct lemmas; duplicates/mismatched quotations rejected
    bc.validate_unique_occurrence_coords([(1, 0, "in", "Im"), (1, 0, "der", "Im")], "A")
    with pytest.raises(bc.BundleContractError):
        bc.validate_unique_occurrence_coords([(1, 0, "in", "Im"), (1, 0, "in", "Im")], "A")
    with pytest.raises(bc.BundleContractError):
        bc.validate_unique_occurrence_coords([(1, 0, "in", "Im"), (1, 0, "der", "Am")], "A")
    with pytest.raises(bc.BundleContractError):
        bc.validate_word_sentence_references([1, 2], {1}, "A")

    # 3. Seeded permutations over tabular sentence observations produce identical independent expected output
    rng = random.Random(2026121922)
    existing = {
        "sentence_source": "... prev Das Haus. next ...",
        "sentence_destination": "Old dest.",
        "sentence_destination2": "Old dest2.",
        "sentence_source_ipa": "/old-ipa/",
        "sentence_source_audio": "[sound:old.mp3]",
        "text_provenance": "live:google",
    }
    base_obs = [
        bc.SentenceObservation(
            sentence_source=bc.classify_tabular_source("... prev Das Haus. next ..."),
            sentence_destination=bc.classify_tabular_dest("Edited dest.", present=True, clear_empty=False),
            sentence_destination2=bc.OMITTED_FACT,
            sentence_source_ipa=bc.classify_tabular_optional_text("/edited-ipa/", present=True),
            sentence_source_audio=bc.OMITTED_FACT,
            text_provenance=bc.classify_tabular_optional_text("live:deepl", present=True),
        ),
        bc.SentenceObservation(
            sentence_source=bc.OMITTED_FACT,
            sentence_destination=bc.OMITTED_FACT,
            sentence_destination2=bc.classify_tabular_dest("Edited dest2.", present=True, clear_empty=False),
            sentence_source_ipa=bc.OMITTED_FACT,
            sentence_source_audio=bc.OMITTED_FACT,
            text_provenance=bc.OMITTED_FACT,
        ),
        bc.SentenceObservation(
            sentence_source=bc.classify_tabular_source("... prev Das Haus. next ..."),
            sentence_destination=bc.classify_tabular_dest("Edited dest.", present=True, clear_empty=False),
            sentence_destination2=bc.OMITTED_FACT,
            sentence_source_ipa=bc.OMITTED_FACT,
            sentence_source_audio=bc.OMITTED_FACT,
            text_provenance=bc.OMITTED_FACT,
        ),
    ]
    expected_out = {
        "session_zid": "A",
        "sentence_index": 1,
        "sentence_source": "... prev Das Haus. next ...",
        "sentence_destination": "Edited dest.",
        "sentence_destination2": "Edited dest2.",
        "sentence_source_ipa": "/edited-ipa/",
        "sentence_source_audio": "[sound:old.mp3]",
        "text_provenance": "live:deepl",
    }
    for _ in range(18):
        perm = list(base_obs)
        rng.shuffle(perm)
        actual = bc.reconcile_sentence_group(
            perm,
            session_zid="A",
            sentence_index=1,
            existing_sentence=existing,
        )
        assert actual == expected_out

    # 4. Contradictory clear vs explicit value and conflicting provenance reject in every order
    clear_vs_val = [
        bc.SentenceObservation(
            bc.OMITTED_FACT,
            bc.classify_tabular_dest("", present=True, clear_empty=True),
            bc.OMITTED_FACT,
            bc.OMITTED_FACT,
            bc.OMITTED_FACT,
            bc.OMITTED_FACT,
        ),
        bc.SentenceObservation(
            bc.OMITTED_FACT,
            bc.classify_tabular_dest("Live dest.", present=True, clear_empty=True),
            bc.OMITTED_FACT,
            bc.OMITTED_FACT,
            bc.OMITTED_FACT,
            bc.OMITTED_FACT,
        ),
    ]
    for order in (clear_vs_val, list(reversed(clear_vs_val))):
        with pytest.raises(bc.BundleContractError) as exc:
            bc.reconcile_sentence_group(order, session_zid="A", sentence_index=1, existing_sentence=existing)
        assert exc.value.details.get("field") == "sentence_destination"

    # 5. Direct duplicate records coalesce omitted fields and apply explicit empty clear only to its field
    direct_recs = [
        {"sentence_index": 1, "sentence_source": "... prev Das Haus. next ...", "sentence_source_ipa": ""},
        {"sentence_index": 1, "sentence_source": "... prev Das Haus. next ...", "sentence_destination": "D1"},
    ]
    res_d1 = bc.reconcile_direct_sentences(direct_recs, session_zid="A", existing_by_idx={1: existing})
    res_d2 = bc.reconcile_direct_sentences(list(reversed(direct_recs)), session_zid="A", existing_by_idx={1: existing})
    assert res_d1 == res_d2
    assert res_d1[0]["sentence_source_ipa"] == ""
    assert res_d1[0]["sentence_source_audio"] == "[sound:old.mp3]"

    # 6. Hybrid media merge coalesces tabular media and rejects conflicting explicit media
    auth = [{"sentence_index": 1, "sentence_source": "... prev Das Haus. next ...", "sentence_destination": "D1"}]
    hyb = bc.reconcile_hybrid_sentences(auth, {1: base_obs}, session_zid="A", existing_by_idx={1: existing})
    assert hyb[0]["sentence_source_ipa"] == "/edited-ipa/"
    assert hyb[0]["sentence_source_audio"] == "[sound:old.mp3]"

    conflict_auth = [
        {
            "sentence_index": 1,
            "sentence_source": "... prev Das Haus. next ...",
            "sentence_destination": "D1",
            "sentence_source_ipa": "/different-ipa/",
        }
    ]
    with pytest.raises(bc.BundleContractError):
        bc.reconcile_hybrid_sentences(conflict_auth, {1: base_obs}, session_zid="A", existing_by_idx={1: existing})

    # Non-matching tabular source rows in hybrid mode stay non-authoritative in any order
    non_matching_obs = bc.SentenceObservation(
        sentence_source=bc.classify_tabular_source("Unrelated placeholder."),
        sentence_destination=bc.OMITTED_FACT,
        sentence_destination2=bc.OMITTED_FACT,
        sentence_source_ipa=bc.classify_tabular_optional_text("/ignored/", present=True),
        sentence_source_audio=bc.OMITTED_FACT,
        text_provenance=bc.OMITTED_FACT,
    )
    hyb_with_non_match_a = bc.reconcile_hybrid_sentences(
        auth, {1: [base_obs[0], non_matching_obs]}, session_zid="A", existing_by_idx={1: existing}
    )
    hyb_with_non_match_b = bc.reconcile_hybrid_sentences(
        auth, {1: [non_matching_obs, base_obs[0]]}, session_zid="A", existing_by_idx={1: existing}
    )
    assert hyb_with_non_match_a == hyb_with_non_match_b
    assert hyb_with_non_match_a[0]["sentence_source_ipa"] == "/edited-ipa/"

    # Direct low-level DB mode preserves stored failure markers while rejecting conflicting records
    raw_failed = bc.reconcile_direct_sentences(
        [{"sentence_index": 1, "sentence_source": "S1", "sentence_destination": "[FAILED]"}],
        session_zid="A",
        existing_by_idx={},
        scrub_stored_failures=False,
    )
    assert raw_failed[0]["sentence_destination"] == "[FAILED]"
    scrubbed_failed = bc.reconcile_direct_sentences(
        [{"sentence_index": 1, "sentence_source": "S1", "sentence_destination": "[FAILED]"}],
        session_zid="A",
        existing_by_idx={},
        scrub_stored_failures=True,
    )
    assert scrubbed_failed[0]["sentence_destination"] == ""
    with pytest.raises(bc.BundleContractError):
        bc.reconcile_direct_sentences(
            [
                {"sentence_index": 1, "sentence_source": "S1", "sentence_destination": "[FAILED]"},
                {"sentence_index": 1, "sentence_source": "S1", "sentence_destination": "Live."},
            ],
            session_zid="A",
            existing_by_idx={},
            scrub_stored_failures=False,
        )


def test_step715_phase3_bundle_contracts_intent_f2_f3_hybrid_and_sparse():
    """Step 7.15 Tasks 3.3-3.4: Pure authority for intent, F2/F3 source rules, holistic, hybrid & sparse."""
    import kardenwort_bundle_contracts as bc

    # 1. Save intent resolution across valid modes and ambiguous combinations
    i_struct = bc.resolve_save_intent(
        bc.SAVE_MODE_REPLACE,
        has_sentences=True, has_words=True, has_headers=False, has_data_rows=False,
    )
    assert i_struct.input_kind == "structured" and i_struct.replace_sentences and i_struct.replace_words

    i_proj = bc.resolve_save_intent(
        bc.SAVE_MODE_PROJECTION,
        has_sentences=False, has_words=False, has_headers=True, has_data_rows=True,
        has_existing_session=True,
    )
    assert not i_proj.replace_sentences and not i_proj.replace_words
    assert i_proj.tabular_authority == bc.TABULAR_AUTHORITY_PROJECTION

    i_sparse = bc.resolve_save_intent(
        bc.SAVE_MODE_SPARSE,
        has_sentences=False, has_words=True, has_headers=False, has_data_rows=False,
        has_existing_session=True, has_existing_words=True,
    )
    assert not i_sparse.replace_sentences and not i_sparse.replace_words

    for bad_intent_kwargs in (
        {"save_mode": "bogus", "has_sentences": True, "has_words": True, "has_headers": False, "has_data_rows": False},
        {
            "save_mode": bc.SAVE_MODE_SPARSE, "insert_only": True,
            "has_sentences": True, "has_words": True, "has_headers": False, "has_data_rows": False,
            "has_existing_session": True,
        },
        {"save_mode": None, "has_sentences": False, "has_words": False, "has_headers": True, "has_data_rows": False},
        {"save_mode": None, "has_sentences": False, "has_words": True, "has_headers": True, "has_data_rows": True},
        {
            "save_mode": None, "has_sentences": True, "has_words": False, "has_headers": False, "has_data_rows": False,
            "has_existing_session": True, "has_existing_words": True,
        },
        {
            "save_mode": None, "has_sentences": False, "has_words": True, "has_headers": False, "has_data_rows": False,
            "has_existing_session": True, "has_existing_words": True,
        },
    ):
        with pytest.raises(bc.BundleContractError) as intent_exc:
            bc.resolve_save_intent(**bad_intent_kwargs)
        assert intent_exc.value.error_code == "INVALID_STATE"

    # 2. F2 source classification (omitted, None, wrong types, explicit blanks)
    existing_s1 = {
        "sentence_source": "Das Haus.",
        "sentence_destination": "The house.",
        "sentence_destination2": "That is the house.",
        "sentence_source_ipa": "/das haus/",
        "sentence_source_audio": "[sound:haus.mp3]",
        "text_provenance": "live:old",
    }
    with pytest.raises(bc.BundleContractError):
        bc.reconcile_direct_sentences(
            [{"sentence_index": 1, "sentence_destination": "New"}],
            session_zid="A", existing_by_idx={1: existing_s1}, require_source=True,
        )
    inh = bc.reconcile_direct_sentences(
        [{"sentence_index": 1, "sentence_destination": "New"}],
        session_zid="A", existing_by_idx={1: existing_s1}, require_source=False, allow_sparse_inherit=True,
    )
    assert inh[0]["sentence_source"] == "Das Haus."
    assert inh[0]["sentence_destination"] == "New"
    assert inh[0]["sentence_destination2"] == "That is the house."
    assert inh[0]["text_provenance"] is None
    with pytest.raises(bc.BundleContractError):
        bc.reconcile_direct_sentences(
            [{"sentence_index": 9, "sentence_destination": "New"}],
            session_zid="A", existing_by_idx={1: existing_s1}, require_source=False, allow_sparse_inherit=True,
        )
    for bad_src in (None, 123, True, ["x"], {"a": 1}):
        with pytest.raises(bc.BundleContractError):
            bc.reconcile_direct_sentences(
                [{"sentence_index": 1, "sentence_source": bad_src}],
                session_zid="A", existing_by_idx={1: existing_s1}, require_source=False, allow_sparse_inherit=True,
            )
    for blank_src in ("", "   "):
        bl = bc.reconcile_direct_sentences(
            [{"sentence_index": 1, "sentence_source": blank_src, "sentence_destination": "Blank."}],
            session_zid="A", existing_by_idx={1: existing_s1}, require_source=True,
        )[0]
        assert bl["sentence_source"] == blank_src
        assert bl["sentence_destination"] == "Blank."
        assert bl["sentence_destination2"] is None
        assert bl["sentence_source_ipa"] is None
        assert bl["sentence_source_audio"] is None
        assert bl["text_provenance"] is None

    # 3. F3 source change invalidates all dependent fields; same-source IPA clear preserves dest & prov
    replaced = bc.reconcile_direct_sentences(
        [{"sentence_index": 1, "sentence_source": "Ein Auto."}],
        session_zid="A", existing_by_idx={1: existing_s1},
    )[0]
    assert replaced["sentence_source"] == "Ein Auto."
    assert replaced["sentence_destination"] is None
    assert replaced["sentence_destination2"] is None
    assert replaced["sentence_source_ipa"] is None
    assert replaced["sentence_source_audio"] is None
    assert replaced["text_provenance"] is None

    ipa_cleared = bc.reconcile_direct_sentences(
        [{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_source_ipa": ""}],
        session_zid="A", existing_by_idx={1: existing_s1},
    )[0]
    assert ipa_cleared["sentence_source_ipa"] == ""
    assert ipa_cleared["sentence_destination"] == "The house."
    assert ipa_cleared["text_provenance"] == "live:old"

    one_cleared = bc.reconcile_direct_sentences(
        [{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": ""}],
        session_zid="A", existing_by_idx={1: existing_s1},
    )[0]
    assert one_cleared["sentence_destination"] == ""
    assert one_cleared["sentence_destination2"] == "That is the house."
    assert one_cleared["text_provenance"] == "live:old"

    both_cleared = bc.reconcile_direct_sentences(
        [{
            "sentence_index": 1, "sentence_source": "Das Haus.",
            "sentence_destination": "", "sentence_destination2": "",
        }],
        session_zid="A", existing_by_idx={1: existing_s1},
    )[0]
    assert both_cleared["sentence_destination"] == ""
    assert both_cleared["sentence_destination2"] == ""
    assert both_cleared["text_provenance"] is None

    # 4. Holistic overview detection (strict structural evidence; disabled in explicit_mode)
    existing_multi = {
        1: {"sentence_source": "Satz eins."},
        2: {"sentence_source": "Satz zwei."},
    }
    single_change_grp = {
        1: [bc.SentenceObservation(
            bc.classify_tabular_source("Geaendert eins."),
            bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT,
        )],
    }
    assert bc.detect_holistic_overview_indices(single_change_grp, existing_multi) == set()
    banner_grp = {
        1: [bc.SentenceObservation(
            bc.classify_tabular_source("Holistic banner"),
            bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT,
        )],
        2: [bc.SentenceObservation(
            bc.classify_tabular_source("Holistic banner"),
            bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT,
        )],
    }
    assert bc.detect_holistic_overview_indices(banner_grp, existing_multi) == {1, 2}
    echo_grp = {
        1: [bc.SentenceObservation(
            bc.classify_tabular_source("Satz eins. Satz zwei."),
            bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT,
        )],
    }
    assert bc.detect_holistic_overview_indices(
        echo_grp, existing_multi, session_source_raw_text="Satz eins.\nSatz zwei."
    ) == {1}

    # 5. Authoritative hybrid merges padded alias cleanly and rejects disagreements
    auth_pad = [{
        "sentence_index": 1, "sentence_source": "Das Haus.",
        "sentence_destination": "The house.", "sentence_destination2": "That is the house.",
    }]
    padded_obs = [bc.SentenceObservation(
        bc.classify_tabular_source("Das Haus."),
        bc.classify_tabular_dest("That is the house.", present=True, clear_empty=False),
        bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT,
    )]
    hyb_pad = bc.reconcile_hybrid_sentences(
        auth_pad, {1: padded_obs}, session_zid="A", existing_by_idx={1: existing_s1},
        tabular_authority=bc.TABULAR_AUTHORITY_AUTHORITATIVE,
    )
    assert hyb_pad[0]["sentence_destination"] == "The house."
    assert hyb_pad[0]["sentence_destination2"] == "That is the house."

    disagree_obs = [bc.SentenceObservation(
        bc.classify_tabular_source("Das Haus."),
        bc.classify_tabular_dest("Different house.", present=True, clear_empty=False),
        bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT, bc.OMITTED_FACT,
    )]
    with pytest.raises(bc.BundleContractError):
        bc.reconcile_hybrid_sentences(
            auth_pad, {1: disagree_obs}, session_zid="A", existing_by_idx={1: existing_s1},
            tabular_authority=bc.TABULAR_AUTHORITY_AUTHORITATIVE,
        )

    # 6. source_raw_text coherence and sparse word merge planning (contraction & ambiguity)
    assert bc.resolve_session_source_raw_text(
        "Das Haus.", existing_raw_text="Das Haus.",
        final_sentences=[{"sentence_index": 1, "sentence_source": "Ein Auto."}],
        existing_sentences_by_idx={1: {"sentence_source": "Das Haus."}},
        text_mode="single", has_existing_session=True, session_zid="A",
    ) == "Ein Auto."
    with pytest.raises(bc.BundleContractError):
        bc.resolve_session_source_raw_text(
            "Ein Fahrrad.", existing_raw_text="Das Haus.",
            final_sentences=[{"sentence_index": 1, "sentence_source": "Ein Auto."}],
            existing_sentences_by_idx={1: {"sentence_source": "Das Haus."}},
            text_mode="single", has_existing_session=True, session_zid="A",
        )

    ex_words = [
        {
            "id": 10, "session_zid": "A", "sentence_index": 1, "token_order": 0,
            "quotation": "Im", "lemma": "in", "word_destination": "v", "word_provenance": "live:old",
        },
        {
            "id": 11, "session_zid": "A", "sentence_index": 1, "token_order": 0,
            "quotation": "Im", "lemma": "der", "word_destination": "art", "word_provenance": "live:old",
        },
    ]
    updates, inserts = bc.plan_sparse_word_merges(
        ex_words,
        [{"sentence_index": 1, "token_order": 0, "lemma": "in", "word_destination": "vo"}],
        session_zid="A",
    )
    assert inserts == [] and len(updates) == 1
    assert updates[0]["id"] == 10 and updates[0]["word_destination"] == "vo"
    assert updates[0]["word_provenance"] is None
    with pytest.raises(bc.BundleContractError):
        bc.plan_sparse_word_merges(
            ex_words,
            [{"sentence_index": 1, "token_order": 0, "word_destination": "ambig"}],
            session_zid="A",
        )
    with pytest.raises(bc.BundleContractError):
        bc.plan_sparse_word_merges(
            ex_words,
            [{"sentence_index": 1, "token_order": 0, "quotation": "Am", "lemma": "an", "word_destination": "na"}],
            session_zid="A",
        )
    single_non_contr = [{
        "id": 12, "session_zid": "A", "sentence_index": 1, "token_order": 1,
        "quotation": "Haus", "lemma": "Haus", "word_destination": "dom", "word_provenance": "live:old",
    }]
    sc_updates, sc_inserts = bc.plan_sparse_word_merges(
        single_non_contr,
        [{"sentence_index": 1, "token_order": 1, "word_destination": "dom-new"}],
        session_zid="A",
    )
    assert sc_inserts == [] and len(sc_updates) == 1
    assert sc_updates[0]["id"] == 12 and sc_updates[0]["lemma"] == "Haus"
    assert sc_updates[0]["word_destination"] == "dom-new"
    assert sc_updates[0]["word_provenance"] is None


def test_tsv_contracts_pure_identity_logical_stream_and_companion_matching():
    """Step 7.14 Tasks 3.1-3.4: Pure unit invariants for kardenwort_tsv_contracts."""
    import kardenwort_tsv_contracts as tc

    # 1. Import identity resolution, sentinel rejection, and contradiction detection
    assert tc.resolve_import_identity(filename="20261219220001-slug.de.tsv") == ("20261219220001", True)
    assert tc.resolve_import_identity(
        query_session_zid="20261219220001",
        body_zid="20261219220001",
        filename="20261219220001-slug.de.tsv",
    ) == ("20261219220001", True)
    assert tc.resolve_import_identity(filename="unnumbered.de.tsv") == (None, False)
    for bad_kwargs in (
        {"query_session_zid": "00000000000000"},
        {"filename": "00000000000000-bad.de.tsv"},
        {"body_session_zid": "20261219220001", "body_zid": "20261219220002"},
        {"query_session_zid": "20261219220001", "filename": "20261219220002-x.de.tsv"},
        {"body_session_zid": 12345},
    ):
        with pytest.raises(tc.TsvContractError) as exc:
            tc.resolve_import_identity(**bad_kwargs)
        assert exc.value.error_code == "INVALID_PAYLOAD"

    # 2. Strict UTF-8 decode & logical quoted TSV stream round-trip
    with pytest.raises(tc.TsvContractError):
        tc.decode_strict_utf8(b"\xff\xfe\x80")

    headers = ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "WordSource"]
    rows = [
        ["0", "1", 'Line A\n# hash inside\n\nWith\ttab and "quote"', "Haus"],
        ["1", "2", 'Line B\r\nSecond', "Baum"],
    ]
    serialized = "\ufeff# meta line\n" + tc.serialize_logical_tsv([], headers, rows)
    comments, parsed_h, parsed_r = tc.parse_logical_tsv_stream(serialized)
    assert comments == ["# meta line"]
    assert parsed_h == headers
    assert parsed_r == rows

    # Malformed quoting, duplicate mapped headers, and bad coordinates fail with INVALID_PAYLOAD
    for bad_tsv in (
        'A\tB\n1\t"unterminated',
        'A\tB\n1\t"closed"garbage\n',
    ):
        with pytest.raises(tc.TsvContractError):
            tc.parse_logical_tsv_stream(bad_tsv)

    with pytest.raises(tc.TsvContractError):
        tc.validate_tsv_headers_and_rows(["WordSource", "wordsource"], [["a", "b"]], role_fields={})
    with pytest.raises(tc.TsvContractError):
        tc.validate_tsv_headers_and_rows(["TokenOrder", "token_order"], [["0", "0"]], role_fields={})
    with pytest.raises(tc.TsvContractError):
        tc.validate_tsv_headers_and_rows(["WordSource"], [["a", "extra"]], role_fields={})

    assert tc.resolve_tsv_sentence_indices(
        ["0", "0", "1"], ["A", "A", "B"], session_zid="X", has_sent_idx_col=True
    ) == [1, 1, 2]
    assert tc.resolve_tsv_sentence_indices(
        ["1", "2"], ["Same", "Same"], session_zid="X", has_sent_idx_col=True
    ) == [1, 2]
    with pytest.raises(tc.TsvContractError):
        tc.resolve_tsv_sentence_indices(["abc"], ["A"], session_zid="X", has_sent_idx_col=True)
    with pytest.raises(tc.TsvContractError):
        tc.resolve_tsv_sentence_indices(["1", ""], ["A", "B"], session_zid="X", has_sent_idx_col=True)

    # 3. Companion source ranking, prefix non-fallback, ambiguity, and strict text validation
    files = [
        "20261219220001-dr.smith.ru.txt",
        "20261219220001-other.fr.txt",
        "20261219220001-dr.smith.txt",
        "20261219220001-dr.smith.de.txt",
    ]
    assert tc.select_companion_source_txt(
        "20261219220001-dr.smith.de.tsv",
        zid="20261219220001",
        slug="dr.smith",
        source_lang="de",
        target_lang="ru",
        dir_txt_names=files,
    ) == ("20261219220001-dr.smith.de.txt", "companion_exact")

    assert tc.select_companion_source_txt(
        "20261219220001-dr.smith.de.tsv",
        zid="20261219220001",
        slug="dr.smith",
        source_lang="de",
        target_lang="ru",
        dir_txt_names=files[:-1],
    ) == ("20261219220001-dr.smith.txt", "companion_unsuffixed")

    assert tc.select_companion_source_txt(
        "20261219220001-dr.smith.de.tsv",
        zid="20261219220001",
        slug="dr.smith",
        source_lang="de",
        target_lang="ru",
        dir_txt_names=files[:-2],
    ) == (None, None)

    with pytest.raises(tc.TsvContractError):
        tc.select_companion_source_txt(
            "20261219220001-dr.smith.de.tsv",
            zid="20261219220001",
            slug="dr.smith",
            source_lang="de",
            target_lang="ru",
            dir_txt_names=["20261219220001-dr.smith.de.txt", "20261219220001-dr.smith.DE.txt"],
        )

    assert tc.validate_companion_source_text(
        "\ufeffGuten Tag.".encode("utf-8"), filename="a.txt", has_nonempty_sentences=True
    ) == "Guten Tag."
    with pytest.raises(tc.TsvContractError):
        tc.validate_companion_source_text(b"   ", filename="a.txt", has_nonempty_sentences=True)
    with pytest.raises(tc.TsvContractError):
        tc.reconstruct_migration_source_text(
            [{"sentence_index": 1, "sentence_source": ""}], filename="a.tsv"
        )


def test_e7_benchmark_and_golden_completeness_scale_cleanup_and_asset_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Step 7.14 Tasks 5.1-5.2: Reject missing/invalid metrics, bad scales, incomplete runs and failed cleanup."""
    import math
    import shutil
    import sqlite3

    from profiling import run_goldens
    from scripts import benchmark_release_interactions as bench
    from tests.live_asset_firewall import (
        diff_protected_assets,
        isolate_logging_env,
        snapshot_protected_assets,
    )

    # 1. Non-positive, non-finite, or boolean budget scales fail explicitly.
    valid_min = {
        "browser": [
            {
                "rows": 100,
                "mode": "lookup",
                "python_render_ms": 10.0,
                "page_initialize_ms": 100.0,
                "operations": {op: {"p95_ms": 5.0} for op in bench.REQUIRED_BROWSER_OPERATIONS},
            },
            {
                "rows": 100,
                "mode": "container",
                "python_render_ms": 12.0,
                "page_initialize_ms": 110.0,
                "operations": {op: {"p95_ms": 6.0} for op in bench.REQUIRED_BROWSER_OPERATIONS},
            },
        ],
        "storage": [
            {
                "backend": "sqlite",
                "rows": 100,
                "cold": {"p95_ms": 20.0},
                "warm": {"p95_ms": 5.0},
                "two_clients": {"p95_ms": 10.0},
                "eight_clients": {"p95_ms": 15.0},
            },
            {
                "backend": "tsv",
                "rows": 100,
                "cold": {"p95_ms": 25.0},
                "warm": {"p95_ms": 8.0},
                "two_clients": {"p95_ms": 12.0},
                "eight_clients": {"p95_ms": 18.0},
            },
        ],
    }
    assert bench.evaluate_latency_budgets(valid_min, require_complete=True, expected_sizes=[100]) == []
    for bad_scale in (0.0, -1.5, math.nan, math.inf, -math.inf, True):
        with pytest.raises(ValueError, match="budget_scale"):
            bench.evaluate_latency_budgets(valid_min, budget_scale=bad_scale)

    # 2. Missing cases, missing metrics, negative or non-finite durations never default to 0.0.
    empty_violations = bench.evaluate_latency_budgets({"browser": [], "storage": []})
    assert any("missing required browser" in v for v in empty_violations)
    assert any("missing required storage" in v for v in empty_violations)

    missing_metric = {
        "browser": [
            {
                "rows": 100,
                "mode": "lookup",
                "page_initialize_ms": -1.0,
                "operations": {"membership": {"p95_ms": math.nan}},
            }
        ],
        "storage": [{"backend": "sqlite", "rows": 100, "cold": {}, "warm": {"p95_ms": math.inf}}],
    }
    metric_violations = bench.evaluate_latency_budgets(
        missing_metric, require_complete=True, expected_sizes=[100]
    )
    assert any("missing required metric 'python_render_ms'" in v for v in metric_violations)
    assert any("invalid metric 'page_initialize_ms'" in v for v in metric_violations)
    assert any("missing required operation(s)" in v for v in metric_violations)
    assert any("invalid metric 'p95_ms'" in v for v in metric_violations)
    assert any("missing required browser benchmark case: rows=100, mode=container" in v for v in metric_violations)
    assert any("missing required storage benchmark case: backend=tsv, rows=100" in v for v in metric_violations)

    # 3. Golden summary completeness requires all 10 fixtures when unfiltered & rejects invalid elapsed_ms.
    fake_runs = [{"dir": Path("20260807190100-golden.en")}]
    partial_entries = [
        {"fixture": "20260807190100-golden.en", "elapsed_ms": -2.0, "checks_passed": True, "html_bytes": 0}
    ]
    golden_errs = run_goldens._validate_golden_summary_entries(
        fake_runs, partial_entries, require_all_fixtures=True, dry_run=False
    )
    assert any("missing required golden fixture(s)" in e for e in golden_errs)
    assert any("invalid elapsed_ms" in e for e in golden_errs)
    assert any("invalid html_bytes" in e for e in golden_errs)

    # 4. Cleanup verification fails honestly when removal fails instead of ignoring errors.
    victim = tmp_path / "temp-out" / "run-1"
    victim.mkdir(parents=True)
    (victim / "measurements.json").write_text("{}", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(shutil, "rmtree", lambda p: (_ for _ in ()).throw(PermissionError("locked")))
        ok_b, err_b = bench._cleanup_default_temp_dir(victim)
        ok_g, err_g = run_goldens._cleanup_default_temp_dir(victim)
    assert ok_b is False and "PermissionError" in (err_b or "")
    assert ok_g is False and "PermissionError" in (err_g or "")
    assert bench._cleanup_default_temp_dir(victim) == (True, None)
    assert not victim.exists()

    # 5. Logging env isolation clears SSLKEYLOGFILE and redirects CHROME_LOG_FILE to owned directory.
    iso_env, chrome_log = isolate_logging_env(
        tmp_path / "owned-logs", base_env={"SSLKEYLOGFILE": "C:/leaked/tls.log", "OTHER": "1"}
    )
    assert "SSLKEYLOGFILE" not in iso_env
    assert iso_env["CHROME_LOG_FILE"] == str(chrome_log)
    assert chrome_log.parent == (tmp_path / "owned-logs").resolve()

    # 6. Owned reproduction of log-append and SQLite WAL/SHM sidecar observation without touching secrets.
    fake_repo = tmp_path / "owned-repo"
    (fake_repo / "data").mkdir(parents=True)
    (fake_repo / "results").mkdir()
    (fake_repo / "favorites").mkdir()
    (fake_repo / "config.ini").write_text(
        "[storage]\nsqlite_db_path = data/owned.db\n[settings]\nanki_mapping_file = anki-mapping.ini\n",
        encoding="utf-8",
    )
    (fake_repo / "anki-mapping.ini").write_text("[fields]\nWordSource\n", encoding="utf-8")
    (fake_repo / "debug.log").write_text("line1\n", encoding="utf-8")
    owned_db = fake_repo / "data" / "owned.db"
    c = sqlite3.connect(str(owned_db))
    c.execute("PRAGMA journal_mode=WAL;")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY);")
    c.commit()
    c.close()

    snap_before = snapshot_protected_assets(fake_repo)
    assert "secrets" not in " ".join(snap_before.keys())
    # Reproducing 153-byte log append + WAL-mode mode=ro reader sidecar observation on owned copy.
    (fake_repo / "debug.log").write_text("line1\n[owned-repro] appended line\n", encoding="utf-8")
    ro_conn = sqlite3.connect(f"{owned_db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        ro_conn.execute("SELECT COUNT(*) FROM t;").fetchone()
        snap_during = snapshot_protected_assets(fake_repo)
    finally:
        ro_conn.close()
    deltas = diff_protected_assets(snap_before, snap_during)
    delta_classes = {d["key"]: d["class"] for d in deltas}
    assert delta_classes.get("debug.log") == "log"
    assert snap_during["db_main"]["sha256"] == snap_before["db_main"]["sha256"]
    assert "db_shm" in delta_classes or "db_wal" in delta_classes


def test_entropy_scanner_and_shared_gate_outcome_accounting_negative_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """Step 7.14 Tasks 5.3 & 5.5: Exact entropy identities (>50 items, swaps, stale, scan errors) & mandatory tiers."""
    from scripts import run_quality_gate as rqg

    # 1. Entropy: swapped identity at constant count MUST fail naming BOTH unexpected and stale.
    reviewed = {
        "dupA: a.js, b.js": {"evidence": "caller A", "reason": "distinct contracts"},
        "dupB: a.js, b.js": {"evidence": "caller B", "reason": "distinct contracts"},
    }
    swapped_out = rqg._evaluate_entropy_category(
        "entropy:js_duplicates",
        ["dupA: a.js, b.js", "dupC: a.js, b.js"],
        reviewed,
        elapsed=0.01,
        evidence_ref="scripts/entropy_dispositions.json",
    )
    assert swapped_out.ok is False
    assert "UNEXPECTED: dupC: a.js, b.js" in swapped_out.details
    assert "STALE: dupB: a.js, b.js" in swapped_out.details

    # 2. Entropy: >50 unexpected items MUST ALL appear in compact output (zero 50-item truncation).
    many_items = [f"dup_{i:03d}: a.js, b.js" for i in range(65)]
    many_out = rqg._evaluate_entropy_category(
        "entropy:js_duplicates",
        many_items,
        {},
        elapsed=0.01,
        evidence_ref="scripts/entropy_dispositions.json",
    )
    assert many_out.ok is False
    rqg._print_outcome(many_out, compact=True)
    printed_many = capsys.readouterr().out
    assert "UNEXPECTED: dup_000: a.js, b.js" in printed_many
    assert "UNEXPECTED: dup_064: a.js, b.js" in printed_many

    # 3. Entropy: wildcard or blank evidence/reason dispositions MUST fail explicitly.
    bad_disp = {
        "dup*: a.js, b.js": {"evidence": "x", "reason": "y"},
        "dupEmpty: a.js, b.js": {"evidence": "", "reason": "missing evidence"},
    }
    invalid_out = rqg._evaluate_entropy_category(
        "entropy:js_duplicates",
        [],
        bad_disp,
        elapsed=0.01,
        evidence_ref="scripts/entropy_dispositions.json",
    )
    assert invalid_out.ok is False
    assert "INVALID: wildcard forbidden" in invalid_out.details
    assert "INVALID: disposition 'dupEmpty: a.js, b.js' missing non-empty evidence or reason" in invalid_out.details

    # 4. Entropy: missing JS roots or missing dispositions file produces explicit SCAN_ERROR failure.
    empty_repo = tmp_path / "empty-entropy-repo"
    empty_repo.mkdir()
    assert rqg._run_entropy(compact=True, repo_root=empty_repo, dispositions_path=tmp_path / "nope.json") == 1
    scan_out = capsys.readouterr().out
    assert "SCAN_ERROR:" in scan_out

    # 5. Shared mandatory outcome accounting across E0 static, E1-E5, canonical, clone, holdout.
    for tier in ("pytest:static", "E1", "E2", "E3", "E4", "E5", "canonical:pytest", "clone", "holdout"):
        # Partial skip fails by default; diagnostic --allow-skip marks skipped & non-certifying.
        part = rqg.StepOutcome(tier, True, 0.2, "3 passed, 1 skipped in 0.20s", details="3 passed, 1 skipped in 0.20s")
        assert rqg._evaluate_mandatory_pytest_outcome(part, allow_skip=False, hint="fix").ok is False
        opt = rqg._evaluate_mandatory_pytest_outcome(part, allow_skip=True, hint="fix")
        assert opt.ok is True and opt.skipped is True and "non-certifying" in opt.summary

        # Full skip fails by default.
        full = rqg.StepOutcome(tier, True, 0.2, "4 skipped in 0.20s", details="4 skipped in 0.20s")
        assert rqg._evaluate_mandatory_pytest_outcome(full, allow_skip=False, hint="fix").ok is False

        # Missing/malformed summary ALWAYS fails, even with allow_skip=True.
        malformed = rqg.StepOutcome(tier, True, 0.2, "all good", details="no pytest summary here")
        assert rqg._evaluate_mandatory_pytest_outcome(malformed, allow_skip=False, hint="fix").ok is False
        assert rqg._evaluate_mandatory_pytest_outcome(malformed, allow_skip=True, hint="fix").ok is False

        # Deselected-only (0 passed) ALWAYS fails, even with allow_skip=True.
        desel_zero = rqg.StepOutcome(tier, True, 0.1, "12 deselected in 0.10s", details="12 deselected in 0.10s")
        assert rqg._evaluate_mandatory_pytest_outcome(desel_zero, allow_skip=False, hint="fix").ok is False
        assert rqg._evaluate_mandatory_pytest_outcome(desel_zero, allow_skip=True, hint="fix").ok is False

        # Intentional marker deselection WITH executed passing cases passes cleanly.
        desel_ok = rqg.StepOutcome(
            tier, True, 0.5, "10 passed, 50 deselected in 0.50s", details="10 passed, 50 deselected in 0.50s"
        )
        assert rqg._evaluate_mandatory_pytest_outcome(
            desel_ok, allow_skip=False, hint="fix", expected_deselected=50
        ).ok is True

        # Failing subprocess NEVER erased by allow_skip=True.
        failed_proc = rqg.StepOutcome(
            tier, False, 0.4, "1 failed, 2 skipped in 0.40s", details="FAILED test_x\n1 failed, 2 skipped in 0.40s"
        )
        assert rqg._evaluate_mandatory_pytest_outcome(failed_proc, allow_skip=True, hint="fix").ok is False

    # 6. _dispatch_tier enforces mandatory accounting on E1-E4 and canonical:pytest too.
    import json

    def _fake_tier_subprocess(name, cmd, **kwargs):
        if "--kw-gate-report" not in cmd:
            return rqg.StepOutcome(
                name, True, 0.1, "5 passed, 1 skipped in 0.10s", details="5 passed, 1 skipped in 0.10s"
            )
        report_path = Path(cmd[cmd.index("--kw-gate-report") + 1])
        run_id = cmd[cmd.index("--kw-gate-run-id") + 1]
        mode = cmd[cmd.index("--kw-gate-mode") + 1]
        inv = rqg._load_reviewed_inventory()
        base_name = name.removesuffix(":discover")
        tier_key = {"E1": "unit", "E2": "e2", "E3": "integration", "E4": "e2e"}.get(base_name, "unit")
        selected = list(inv["populations"].get(tier_key, []))
        deselected = list(inv["deselected_by_tier"].get(base_name, []))
        if mode == "collect":
            all_ids = selected + deselected
            payload = {
                "schema_version": 1,
                "run_id": run_id,
                "mode": "collect",
                "finalized": True,
                "exitstatus": 0,
                "collection_errors": [],
                "internal_errors": [],
                "collected_files": sorted({nid.split("::", 1)[0] for nid in all_ids}),
                "selected": all_ids,
                "deselected": [],
                "item_markers": inv.get("item_markers", {}),
                "phases": {},
            }
            report_path.write_text(json.dumps(payload), encoding="utf-8")
            return rqg.StepOutcome(name, True, 0.05, f"{len(all_ids)} tests collected", details="")
        phases = {
            nid: {
                "setup": ["passed"],
                "call": ["skipped" if idx == len(selected) - 1 else "passed"],
                "teardown": ["passed"],
            }
            for idx, nid in enumerate(selected)
        }
        payload = {
            "schema_version": 1,
            "run_id": run_id,
            "mode": "execute",
            "finalized": True,
            "exitstatus": 0,
            "collection_errors": [],
            "internal_errors": [],
            "collected_files": sorted({nid.split("::", 1)[0] for nid in selected + deselected}),
            "selected": selected,
            "deselected": deselected,
            "item_markers": {nid: inv.get("item_markers", {}).get(nid, []) for nid in selected},
            "phases": phases,
        }
        report_path.write_text(json.dumps(payload), encoding="utf-8")
        summary = f"{max(0, len(selected) - 1)} passed, 1 skipped in 0.10s"
        return rqg.StepOutcome(name, True, 0.1, summary, details=summary)

    monkeypatch.setattr(rqg, "_run_subprocess", _fake_tier_subprocess)
    for mandatory_tier in ("E1", "E2", "E3", "E4"):
        assert rqg._dispatch_tier(mandatory_tier, compact=True, allow_skip=False) == 1
        assert rqg._dispatch_tier(mandatory_tier, compact=True, allow_skip=True) == 0

    # 7. E7 rejects diagnostic non-certifying opt-outs even if exit code was 0.
    non_cert_e7 = rqg.StepOutcome(
        "E7:benchmarks",
        True,
        1.0,
        "[PASS] benchmark diagnostic run (non-certifying: --no-enforce-budgets)",
        details="[PASS] benchmark diagnostic run (non-certifying: --no-enforce-budgets)",
    )
    assert rqg._evaluate_e7_step_outcome(non_cert_e7).ok is False

    # 8. Optional linters remain reported separately as skipped without failing E0.
    monkeypatch.setattr(rqg.shutil, "which", lambda tool: None)
    opt_outcomes = rqg._step_optional_modern_linters()
    assert len(opt_outcomes) == 1
    assert opt_outcomes[0].name == "optional:linters" and opt_outcomes[0].ok is True and opt_outcomes[0].skipped is True


def test_narrow_exception_cleanup_and_primary_error_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """Step 7.14 Task 5.4: Narrow cleanup preserves primary errors, re-raises PermissionError & logs bad cfg."""
    import configparser
    import logging
    import os

    import kardenwort_controller as ctrl
    import kardenwort_desk as desk

    # 1. file_lock preserves primary exception even if lock-file removal raises OSError during cleanup.
    target = tmp_path / "locked.tsv"
    target.write_text("x\n", encoding="utf-8")
    real_remove = os.remove

    def _fail_lock_remove(path):
        if str(path).endswith(".lock"):
            raise OSError("simulated locked unlink failure")
        return real_remove(path)

    with monkeypatch.context() as mp:
        mp.setattr(os, "remove", _fail_lock_remove)
        with pytest.raises(RuntimeError, match="primary body error"):
            with desk.file_lock(target):
                raise RuntimeError("primary body error")

    # 2. get_deepl_key propagates PermissionError instead of swallowing it across encoding retries.
    settings_file = tmp_path / "deepl-settings.ini"
    settings_file.write_text("[Security]\nSecretsPath = sec.ini\n", encoding="utf-8")
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict({"environment": {"deepl_settings_file": str(settings_file)}})
    with monkeypatch.context() as mp:
        mp.setattr(
            configparser.ConfigParser,
            "read",
            lambda self, filenames, encoding=None: (_ for _ in ()).throw(PermissionError("firewall blocked secrets")),
        )
        with pytest.raises(PermissionError, match="firewall blocked secrets"):
            desk.get_deepl_key(cfg, tmp_path)

    # 3. ProcessSupervisor.probe_health propagates PermissionError instead of silently returning False.
    sup_cfg = configparser.ConfigParser(interpolation=None)
    sup_cfg.read_dict({"services": {"translation_server_url": "http://127.0.0.1:59123"}})
    sup = ctrl.ProcessSupervisor(sup_cfg, {}, enabled=False)
    try:
        svc = sup.services["translation"]
        with monkeypatch.context() as mp:
            mp.setattr(
                ctrl.urllib.request,
                "urlopen",
                lambda *a, **kw: (_ for _ in ()).throw(PermissionError("firewall blocked port")),
            )
            with pytest.raises(PermissionError, match="firewall blocked port"):
                sup.probe_health(svc, timeout=0.1)
    finally:
        sup.job.close()

    # 4. SentencesModeConfig.from_config logs a warning on malformed config instead of silent pass.
    bad_cfg = configparser.ConfigParser(interpolation=None)
    bad_cfg.read_dict({"sentences_mode": {"enabled": "not-a-boolean"}})
    with caplog.at_level(logging.WARNING, logger="kardenwort_desk"):
        smc = desk.SentencesModeConfig.from_config(bad_cfg)
    assert smc.enabled is False
    assert any("sentences_mode" in rec.getMessage() for rec in caplog.records)

    # 5. TeeLogger.__del__ cleanly handles OSError during finalizer without bare except.
    from profiling import analyze_traces

    class _BadStream:
        closed = False

        def close(self):
            raise OSError("already closed handle")

    tee = analyze_traces.TeeLogger.__new__(analyze_traces.TeeLogger)
    tee.file = _BadStream()
    tee.__del__()


def test_audit_20261220000416_r1_r2_r3_r4_pure_contracts():
    """Audit 20261220000416 (R1-R4): Pure regression controls for 92-col mapping, targets, soft-delete, and typing."""
    import json
    import subprocess
    import kardenwort_admin_contracts as ac
    import kardenwort_tsv_contracts as tc

    # R1: Real tracked 92-column anki-mapping.ini keeps SentenceDestination and SentenceDestination2 distinct
    mapping_path = Path(__file__).resolve().parents[2] / "anki-mapping.ini"
    mapping = desk.load_anki_mapping(mapping_path)
    headers = list(mapping["fields"])
    assert len(headers) == 92
    assert "SentenceDestination" in headers and "SentenceDestination2" in headers
    assert mapping["desk_columns"]["SentenceDestination2"] == "sentence_destination"
    role_fields = desk.get_role_fields(mapping, headers)
    assert role_fields["sentence_destination"] == "SentenceDestination2"
    tc.validate_tsv_headers_and_rows(headers, [[""] * len(headers)], role_fields=role_fields)

    for bad_headers, bad_roles in (
        (["SentenceDestination", "sentencedestination"], {}),
        (["WordSource", "lemma"], {}),
        (["SentenceDestination", "CustomSentDest"], {"sentence_destination": "CustomSentDest"}),
        (["WordSource", "CustomLemma"], {"lemma": "CustomLemma"}),
    ):
        with pytest.raises(tc.TsvContractError) as col_err:
            tc.validate_tsv_headers_and_rows(bad_headers, [[""] * len(bad_headers)], role_fields=bad_roles)
        assert col_err.value.error_code == "INVALID_PAYLOAD"

    # R2: UpdateOperation.targets(work) returns strictly {text, lemmas} with no extra keys
    node_script = (
        "const fs=require('fs'),vm=require('vm'),ctx={window:{},console:console};"
        "vm.runInNewContext(fs.readFileSync('web/js/features/update.js','utf8'),ctx);"
        "const res=ctx.window.UpdateOperation.targets(JSON.parse(process.argv[1]));"
        "process.stdout.write(JSON.stringify({keys:Object.keys(res),value:res}));"
    )
    target_cases = [
        (None, {"text": False, "lemmas": []}),
        (
            {
                "text": {"state": "unknown", "sentence_indices": [1], "buckets": {"unknown": [1]}},
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "unknown"}],
            },
            {"text": False, "lemmas": []},
        ),
        (
            {
                "text": {"state": "failed", "sentence_indices": [1]},
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "Haus"}],
            },
            {
                "text": True,
                "lemmas": [{"sentence_idx": 1, "token_order": 0, "state": "failed", "target_lemma": "Haus"}],
            },
        ),
    ]
    for work_input, expected_val in target_cases:
        proc = subprocess.run(
            ["node", "-e", node_script, json.dumps(work_input)],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        parsed = json.loads(proc.stdout)
        assert parsed["keys"] == ["text", "lemmas"], parsed
        assert parsed["value"] == expected_val, parsed

    # R3: Pure transactional soft-delete planner validates ancestors, cycles, dangling refs, and depth
    healthy = {1: None, 2: 1, 3: 2, 4: None}
    assert ac.plan_and_validate_project_soft_delete(healthy, 1) == (1, 2, 3)
    assert ac.plan_and_validate_project_soft_delete(healthy, 999) == ()

    chain_100 = {i: (None if i == 1 else i - 1) for i in range(1, 102)}
    assert ac.plan_and_validate_project_soft_delete(chain_100, 1) == tuple(range(1, 102))

    chain_101 = {i: (None if i == 1 else i - 1) for i in range(1, 103)}
    for bad_graph, target_id in (
        ({6: 7, 7: 6}, 6),
        ({5: 5}, 5),
        ({6: 7, 7: 6, 8: 7}, 8),
        ({10: 99}, 10),
        (chain_101, 1),
        (chain_101, 102),
    ):
        with pytest.raises(ac.AdminContractError) as sd_err:
            ac.plan_and_validate_project_soft_delete(bad_graph, target_id)
        assert sd_err.value.error_code == "INVALID_STATE"

    # R4: Strict optional string validation and dual query/body filename reconciliation
    assert tc.validate_optional_string_param(None, field_name="x") is None
    assert tc.validate_optional_string_param("  de  ", field_name="x") == "de"
    assert tc.validate_optional_string_param("   ", field_name="x") is None
    for bad_str in (123, True, False, 0, [], {}):
        with pytest.raises(tc.TsvContractError) as str_err:
            tc.validate_optional_string_param(bad_str, field_name="filename")
        assert str_err.value.error_code == "INVALID_PAYLOAD"

    with pytest.raises(tc.TsvContractError) as conflict_err:
        tc.resolve_import_identity(
            query_filename="20261219199901-a.de.tsv",
            body_filename="20261219199902-b.de.tsv",
        )
    assert conflict_err.value.error_code == "INVALID_PAYLOAD"
    assert tc.resolve_import_identity(
        query_filename="20261219199901-a.de.tsv",
        body_filename="20261219199901-b.de.tsv",
    ) == ("20261219199901", True)
    assert tc.resolve_import_identity(
        query_filename="20261219199901-a.de.tsv",
        body_filename="unnumbered.de.tsv",
    ) == ("20261219199901", True)
    for bad_kw in ({"body_filename": 123}, {"filename": True}):
        with pytest.raises(tc.TsvContractError) as kw_err:
            tc.resolve_import_identity(**bad_kw)
        assert kw_err.value.error_code == "INVALID_PAYLOAD"


def test_audit_20261220000416_r5_dead_code_and_strict_utf8_delegation(tmp_path: Path):
    """Audit 20261220000416 R5: Dead TSV helpers removed and strict UTF-8 delegated to tsv_contracts."""
    import ast

    desk_path = Path(__file__).resolve().parents[2] / "kardenwort_desk.py"
    desk_tree = ast.parse(desk_path.read_text(encoding="utf-8-sig"))
    func_names = {
        node.name
        for node in ast.walk(desk_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for dead_name in (
        "_is_translation_sidecar_txt",
        "_resolve_tsv_sentence_index",
        "_build_tsv_sentence_record",
    ):
        assert dead_name not in func_names
        assert not hasattr(desk, dead_name)

    called_attrs = {
        node.func.attr
        for node in ast.walk(desk_tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "validate_companion_source_text" in called_attrs
    assert "decode_strict_utf8" in called_attrs

    bad_txt = tmp_path / "bad.txt"
    bad_txt.write_bytes(b"prefix \xff\xfe")
    with pytest.raises(desk.StructuredError) as txt_err:
        desk._read_validated_companion_source(bad_txt, has_nonempty_sentences=True)
    assert txt_err.value.error_code == desk.ErrorCode.INVALID_STATE
    assert "byte offset" in str(txt_err.value)

    empty_txt = tmp_path / "empty.txt"
    empty_txt.write_bytes(b"   \n")
    with pytest.raises(desk.StructuredError) as empty_err:
        desk._read_validated_companion_source(empty_txt, has_nonempty_sentences=True)
    assert empty_err.value.error_code == desk.ErrorCode.INVALID_STATE

    bad_tsv = tmp_path / "bad.tsv"
    bad_tsv.write_bytes(b"WordSource\n\xff\xfe\n")
    with pytest.raises(desk.StructuredError) as tsv_err:
        desk.TsvStorageAdapter().load_tsv_rows(bad_tsv)
    assert tsv_err.value.error_code == desk.ErrorCode.INVALID_STATE
    assert "byte offset" in str(tsv_err.value)


def test_audit_20261220000416_r6_network_probe_and_script_hygiene(monkeypatch: pytest.MonkeyPatch):
    """Audit 20261220000416 R6: Context-managed sockets, PermissionError propagation, and script hygiene."""
    import ast

    repo_root = Path(__file__).resolve().parents[2]
    events: dict[str, int] = {"entered": 0, "exited": 0}
    behavior: dict[str, BaseException | None] = {"error": None}

    class _FakeSocket:
        def __init__(self, *_args, **_kwargs):
            self.timeout = None

        def __enter__(self):
            events["entered"] += 1
            return self

        def __exit__(self, _exc_type, _exc, _tb):
            events["exited"] += 1
            return False

        def settimeout(self, val):
            self.timeout = val

        def connect(self, _addr):
            err = behavior["error"]
            if err is not None:
                raise err

    monkeypatch.setattr(desk.socket, "socket", _FakeSocket)

    for err, expected in (
        (None, True),
        (OSError("unreachable"), False),
        (ValueError("bad port"), False),
    ):
        events["entered"] = 0
        events["exited"] = 0
        behavior["error"] = err
        assert desk.is_network_online_multi(["127.0.0.1"], port=53, timeout=0.1) is expected
        assert events == {"entered": 1, "exited": 1}

    events["entered"] = 0
    events["exited"] = 0
    behavior["error"] = PermissionError("firewall blocked")
    with pytest.raises(PermissionError, match="firewall blocked"):
        desk.is_network_online_multi(["127.0.0.1"], port=53, timeout=0.1)
    assert events == {"entered": 1, "exited": 1}

    boundary_src = (repo_root / "scripts" / "run_release_boundary_contracts.py").read_text(encoding="utf-8")
    assert "U:/voothi/20240411110510-autohotkey" not in boundary_src
    assert (
        "os.environ.get('KARDENWORT_NATIVE_REPO', str(ROOT.parent / '20240411110510-autohotkey'))"
        in boundary_src
    )

    cleanup_tree = ast.parse(
        (repo_root / "scripts" / "cleanup_blended_translations.py").read_text(encoding="utf-8")
    )
    broad_handlers = [
        node.lineno
        for node in ast.walk(cleanup_tree)
        if isinstance(node, ast.ExceptHandler)
        and (
            node.type is None
            or (isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException"))
        )
    ]
    assert broad_handlers == []


def test_phase1_quality_gate_exact_population_and_terminal_report_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Step 7.15 Task 1.5: Reject deselection, xfail, xpass, swaps, dupes, stale reports, env narrowing, timeout."""
    import json
    import sys

    from scripts import run_quality_gate as rqg

    assert hasattr(rqg, "_verify_tier_execution_report")
    assert hasattr(rqg, "_verify_discovered_against_inventory")
    assert hasattr(rqg, "_validate_caller_pytest_env")

    # 1. Direct summary evaluator rejects xfail, xpass, and unexpected deselection even with allow_skip=True
    for bad_summary in (
        "1 passed, 637 xfailed in 0.50s",
        "1 passed, 637 xpassed in 0.50s",
        "1 passed, 637 deselected in 0.50s",
        "10 passed, 49 deselected in 0.50s",
    ):
        outcome = rqg.StepOutcome("E1", True, 0.5, bad_summary, details=bad_summary)
        expected_desel = 50 if "49 deselected" in bad_summary else 0
        assert rqg._evaluate_mandatory_pytest_outcome(
            outcome, allow_skip=False, hint="fix", expected_deselected=expected_desel
        ).ok is False
        assert rqg._evaluate_mandatory_pytest_outcome(
            outcome, allow_skip=True, hint="fix", expected_deselected=expected_desel
        ).ok is False

    ok_desel = rqg.StepOutcome("E1", True, 0.5, "10 passed, 50 deselected in 0.50s", details="10 passed, 50 deselected")
    assert rqg._evaluate_mandatory_pytest_outcome(
        ok_desel, allow_skip=False, hint="fix", expected_deselected=50
    ).ok is True

    # 2. Machine-readable report verifier negative controls
    def _write_report(name: str, payload: dict) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _base_report(run_id: str = "run-ok", selected=None, deselected=None, phases=None, **overrides) -> dict:
        sel = list(selected if selected is not None else ["tests/a.py::test_1", "tests/a.py::test_2"])
        des = list(deselected if deselected is not None else ["tests/b.py::test_clone"])
        ph = (
            phases
            if phases is not None
            else {nid: {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]} for nid in sel}
        )
        data = {
            "schema_version": 1,
            "run_id": run_id,
            "mode": "execute",
            "finalized": True,
            "exitstatus": 0,
            "collection_errors": [],
            "internal_errors": [],
            "selected": sel,
            "deselected": des,
            "phases": ph,
        }
        data.update(overrides)
        return data

    exp_sel = ["tests/a.py::test_1", "tests/a.py::test_2"]
    exp_desel = ["tests/b.py::test_clone"]
    ok_proc = rqg.StepOutcome(
        "E3", True, 0.2, "2 passed, 1 deselected in 0.20s", details="2 passed, 1 deselected in 0.20s"
    )
    good = rqg._verify_tier_execution_report(
        "E3",
        _write_report("good.json", _base_report()),
        "run-ok",
        exp_sel,
        exp_desel,
        allow_skip=False,
        hint="fix",
        elapsed=0.2,
        proc_outcome=ok_proc,
    )
    assert good.ok is True and good.certifying is True and good.skipped is False

    bad_reports = [
        ("stale_id", _base_report(run_id="old-run"), "run-ok"),
        ("unfinalized", _base_report(finalized=False), "run-ok"),
        ("wrong_mode", _base_report(mode="collect"), "run-ok"),
        ("collection_err", _base_report(collection_errors=["tests/a.py: SyntaxError"]), "run-ok"),
        (
            "unexpected_desel",
            _base_report(
                selected=["tests/a.py::test_1"],
                deselected=["tests/b.py::test_clone", "tests/a.py::test_2"],
                phases={"tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]}},
            ),
            "run-ok",
        ),
        (
            "dup_selected",
            _base_report(selected=["tests/a.py::test_1", "tests/a.py::test_1", "tests/a.py::test_2"]),
            "run-ok",
        ),
        (
            "swapped_id",
            _base_report(
                selected=["tests/a.py::test_1", "tests/a.py::test_other"],
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_other": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                },
            ),
            "run-ok",
        ),
        (
            "xfail_report",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["xfail"], "teardown": ["passed"]},
                }
            ),
            "run-ok",
        ),
        (
            "xpass_report",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["xpass"], "teardown": ["passed"]},
                }
            ),
            "run-ok",
        ),
        (
            "missing_teardown",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["passed"]},
                }
            ),
            "run-ok",
        ),
        (
            "teardown_failed",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["passed"], "teardown": ["failed"]},
                }
            ),
            "run-ok",
        ),
    ]
    for label, payload, expected_id in bad_reports:
        res_strict = rqg._verify_tier_execution_report(
            "E3",
            _write_report(f"{label}.json", payload),
            expected_id,
            exp_sel,
            exp_desel,
            allow_skip=False,
            hint="fix",
            elapsed=0.2,
            proc_outcome=ok_proc,
        )
        res_opt = rqg._verify_tier_execution_report(
            "E3",
            tmp_path / f"{label}.json",
            expected_id,
            exp_sel,
            exp_desel,
            allow_skip=True,
            hint="fix",
            elapsed=0.2,
            proc_outcome=ok_proc,
        )
        assert res_strict.ok is False, f"{label} unexpectedly passed strict"
        assert res_opt.ok is False, f"{label} unexpectedly passed with allow_skip=True"

    # Skip report fails strictly and passes ONLY as non-certifying with allow_skip=True
    skip_proc = rqg.StepOutcome(
        "E3", True, 0.2, "1 passed, 1 skipped, 1 deselected in 0.20s", details="1 passed, 1 skipped, 1 deselected"
    )
    skip_path = _write_report(
        "skip.json",
        _base_report(
            phases={
                "tests/a.py::test_1": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                "tests/a.py::test_2": {"setup": ["passed"], "call": ["skipped"], "teardown": ["passed"]},
            }
        ),
    )
    assert rqg._verify_tier_execution_report(
        "E3", skip_path, "run-ok", exp_sel, exp_desel, allow_skip=False, hint="fix", elapsed=0.2, proc_outcome=skip_proc
    ).ok is False
    skip_opt = rqg._verify_tier_execution_report(
        "E3", skip_path, "run-ok", exp_sel, exp_desel, allow_skip=True, hint="fix", elapsed=0.2, proc_outcome=skip_proc
    )
    assert skip_opt.ok is True and skip_opt.skipped is True and skip_opt.certifying is False
    assert "non-certifying" in skip_opt.summary

    # 3. Reviewed inventory comparison enforces exact equality (missing, extra, dupes, swaps, re-marked, private paths)
    assert rqg._verify_discovered_against_inventory(
        "E1", ["t::a", "t::b"], ["t::a", "t::c"]
    )[0] is False
    # Superseded Step 7.15 assertion (Step 7.16 echeloned-quality-gate): unreviewed additions must fail.
    ok_add, add_err = rqg._verify_discovered_against_inventory(
        "E1", ["t::a", "t::b", "t::new"], ["t::a", "t::b"]
    )
    assert ok_add is False and "t::new" in add_err
    assert rqg._verify_discovered_against_inventory(
        "E1", ["t::a", "t::a"], ["t::a"]
    )[0] is False
    assert rqg._verify_discovered_against_inventory(
        "E1", ["t::a"], ["t::a", "t::a"]
    )[0] is False

    # Missing setup/call, empty phases, selected/deselected overlap, nonzero exitstatus must fail
    for label, payload in (
        ("empty_phases", _base_report(phases={})),
        (
            "missing_setup",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"call": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                }
            ),
        ),
        (
            "missing_call",
            _base_report(
                phases={
                    "tests/a.py::test_1": {"setup": ["passed"], "teardown": ["passed"]},
                    "tests/a.py::test_2": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]},
                }
            ),
        ),
        (
            "overlap_sel_des",
            _base_report(deselected=["tests/b.py::test_clone", "tests/a.py::test_1"]),
        ),
        ("nonzero_exitstatus", _base_report(exitstatus=2)),
    ):
        assert rqg._verify_tier_execution_report(
            "E3",
            _write_report(f"extra_{label}.json", payload),
            "run-ok",
            exp_sel,
            exp_desel,
            allow_skip=False,
            hint="fix",
            elapsed=0.2,
            proc_outcome=ok_proc,
        ).ok is False, label

    # Private paths / holdout keys rejected when loading reviewed inventory
    for bad_label, bad_inv in (
        (
            "vault_path",
            {
                "schema_version": 1,
                "total_collected": 1,
                "item_markers": {"U:/voothi.vault/x.py::t": ["unit"]},
                "populations": {"unit": []},
                "deselected_by_tier": {},
            },
        ),
        (
            "acceptance_path",
            {
                "schema_version": 1,
                "total_collected": 1,
                "item_markers": {"acceptance/test_x.py::t": ["unit"]},
                "populations": {"unit": []},
                "deselected_by_tier": {},
            },
        ),
        (
            "holdout_key",
            {
                "schema_version": 1,
                "total_collected": 0,
                "item_markers": {},
                "populations": {"holdout": []},
                "deselected_by_tier": {},
            },
        ),
        (
            "holdout_marker",
            {
                "schema_version": 1,
                "total_collected": 1,
                "item_markers": {"tests/unit/a.py::t": ["holdout"]},
                "populations": {"unit": []},
                "deselected_by_tier": {},
            },
        ),
    ):
        bad_inv_path = _write_report(f"bad_inv_{bad_label}.json", bad_inv)
        with pytest.raises(ValueError):
            rqg._load_reviewed_inventory(bad_inv_path)

    # 4. Caller env narrowing via PYTEST_ADDOPTS is rejected
    assert rqg._validate_caller_pytest_env({"PYTEST_ADDOPTS": "-k test_one"}) is not None
    assert rqg._validate_caller_pytest_env({}) is None

    # 5. Subprocess timeout returns structured failing StepOutcome without crashing caller
    timed = rqg._run_subprocess(
        "timeout-probe",
        [sys.executable, "-c", "import threading; threading.Event().wait(10)"],
        timeout=1,
    )
    assert timed.ok is False and "timed out" in timed.summary.lower()
    assert timed.name == "timeout-probe"


def test_admin_membership_fingerprint_and_precondition_pure_contracts():
    """Step 7.15 Task 2.4: Deterministic fingerprint, strict header parser, and membership mismatch rules."""
    import base64
    import json
    import kardenwort_admin_contracts as ac

    f_de = ac.BatchFilter(language="de")
    f_all = ac.BatchFilter()
    fp_a = ac.compute_admin_membership_fingerprint(f_de, ["s2", "s1", "s2"])
    fp_b = ac.compute_admin_membership_fingerprint(f_de, ["s1", "s2"])
    fp_all = ac.compute_admin_membership_fingerprint(f_all, ["s1", "s2"])
    assert fp_a == fp_b
    assert fp_a != fp_all

    parsed = ac.parse_admin_membership_token(fp_a)
    assert parsed.filter == f_de and parsed.raw == fp_a
    ac.verify_admin_membership_match(parsed, f_de, ["s2", "s1"], explicit_targets=["s1"])

    # Equal-count swap, filter mismatch, and ineligible explicit target reject with ROW_STALE
    with pytest.raises(ac.AdminContractError) as swap_err:
        ac.verify_admin_membership_match(parsed, f_de, ["s1", "s3"])
    assert swap_err.value.error_code == "ROW_STALE"

    with pytest.raises(ac.AdminContractError) as filt_err:
        ac.verify_admin_membership_match(parsed, f_all, ["s1", "s2"])
    assert filt_err.value.error_code == "ROW_STALE"

    # Malformed, blank, non-string, and malleable base64 tokens reject with INVALID_PAYLOAD
    non_canonical = base64.urlsafe_b64encode(
        json.dumps({"assigned": None, "language": "de", "project_id": None, "query": None}).encode("utf-8")
    ).decode("ascii").rstrip("=")
    bad_tokens = (
        None,
        123,
        "",
        "   ",
        "v2." + fp_a.split(".", 1)[1],
        "v1.bad!." + ("a" * 64),
        f"v1.{non_canonical}.{'a' * 64}",
        "v1.e30." + ("a" * 64),
        "v1." + ("A" * 5000),
    )
    for bad in bad_tokens:
        with pytest.raises(ac.AdminContractError) as bad_err:
            ac.parse_admin_membership_token(bad)
        assert bad_err.value.error_code == "INVALID_PAYLOAD", bad


def test_phase4_tsv_contracts_continuous_reader_header_plan_mapping_and_coords():
    """Step 7.15 Tasks 4.3-4.4: Continuous ASCII reader, header plan, mapping, query multiplicity & bounds."""
    import kardenwort_tsv_contracts as tc

    # 1. Continuous reader preserves U+2028, U+2029, U+0085, U+000B, CR/LF/CRLF, BOM, quotes, tabs, hash lines
    src_uni = 'A\u2028B\u2029C\u0085D\u000bE\rF\r\nG\n# hash\t"q"'
    raw = (
        "\ufeff"
        "# comment-cr\r"
        "\r\n"
        " TokenOrder \t SentenceSourceIndex \t SentenceSource \t WordSource \t word_translation \t selected \n"
        '0\t1\t"' + src_uni.replace('"', '""') + '"\tHaus\u2028x\t\u0434\u043e\u043c\t1\n'
    )
    comments, headers, rows = tc.parse_logical_tsv_stream(raw)
    assert comments == ["# comment-cr"]
    assert len(rows) == 1
    assert rows[0][2] == src_uni
    assert rows[0][3] == "Haus\u2028x"

    # 2. Header plan supports padded headers, aliases, field ownership, and partial SentenceDestination2 layout
    plan = tc.build_tsv_header_plan(headers)
    assert plan.col("token_order") == 0
    assert plan.col("sentence_index") == 1
    assert plan.col("sentence_source") == 2
    assert plan.col("lemma") == 3
    assert plan.col("word_translation") == 4
    assert plan.col("selected") == 5
    assert plan.cell(rows[0], "word_translation") == "\u0434\u043e\u043c"
    assert plan.cell(rows[0], "selected") == "1"

    partial_headers = ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "SentenceDestination2", "WordSource"]
    p_cfg = tc.build_tsv_header_plan(
        partial_headers, role_fields={"sentence_destination": "SentenceDestination2"}
    )
    assert p_cfg.col("sentence_destination") == 3
    assert p_cfg.col("sentence_destination2") is None

    p_uncfg = tc.build_tsv_header_plan(partial_headers, role_fields={})
    assert p_uncfg.col("sentence_destination") is None
    assert p_uncfg.col("sentence_destination2") == 3

    # Independent study fields (Note, TextSourceURL, WordSource2, WordSourceInflectedForm2) never dropped
    study_headers = [
        "WordSource",
        "WordSourceInflectedForm",
        "WordSource2",
        "WordSourceInflectedForm2",
        "Note",
        "TextSourceURL",
    ]
    study_plan = tc.build_tsv_header_plan(study_headers)
    assert study_plan.wordsource2_index == 2
    assert study_plan.inflected2_index == 3
    # Non-empty independent values kept
    assert tc.extract_row_extra_fields(
        study_plan,
        ["Park", "Parks", "ParkAlt", "ParksAlt", "my note", "https://ex.test"],
        lemma="Park",
        inflected_form="Parks",
    ) == {
        "WordSource2": "ParkAlt",
        "WordSourceInflectedForm2": "ParksAlt",
        "Note": "my note",
        "TextSourceURL": "https://ex.test",
    }
    # Explicit empty WordSource2 / WordSourceInflectedForm2 kept when lemma / inflected_form are non-empty
    assert tc.extract_row_extra_fields(
        study_plan,
        ["Park", "Parks", "", "", "", ""],
        lemma="Park",
        inflected_form="Parks",
    ) == {"WordSource2": "", "WordSourceInflectedForm2": ""}
    # Matching default lemma/inflected values omitted unless listed in explicit_extra_keys
    assert tc.extract_row_extra_fields(
        study_plan,
        ["Park", "Parks", "Park", "Parks", "", ""],
        lemma="Park",
        inflected_form="Parks",
    ) is None
    assert tc.extract_row_extra_fields(
        study_plan,
        ["Park", "Parks", "Park", "Parks", "", ""],
        lemma="Park",
        inflected_form="Parks",
        explicit_extra_keys=("Note", "WordSource2"),
    ) == {"Note": "", "WordSource2": "Park"}

    # 3. Malformed mappings reject cleanly
    bad_dup_map = {"fields": {"WordSource": None, "wordsource": None}}
    with pytest.raises(tc.TsvContractError) as m1:
        tc.validate_anki_mapping_sections(bad_dup_map)
    assert m1.value.error_code == "INVALID_STATE"

    bad_ambig_map = {"desk_columns": {"ColA": "lemma", "ColB": "lemma"}}
    with pytest.raises(tc.TsvContractError) as m2:
        tc.validate_anki_mapping_sections(bad_ambig_map)
    assert m2.value.error_code == "INVALID_STATE"

    # 4. Query multiplicity & JSON alias contradiction checks
    assert tc.reduce_import_request_params(
        {"session_zid": ["20261220440001"], "language": ["de"]},
        body_filename="20261220440001-ok.de.tsv",
    ) == ("20261220440001", True, "20261220440001-ok.de.tsv", "de", None)
    for bad_qs in (
        {"session_zid": ["20261220440001", "20261220440002"]},
        {"zid": ["20261220440001", ""]},
        {"filename": ["a.de.tsv", "b.de.tsv"]},
        {"language": ["de", ""]},
        {"slug": ["one", "two"]},
    ):
        with pytest.raises(tc.TsvContractError) as q_err:
            tc.reduce_import_request_params(bad_qs)
        assert q_err.value.error_code == "INVALID_PAYLOAD", bad_qs

    with pytest.raises(tc.TsvContractError) as jb_err:
        tc.extract_json_tsv_content({"tsv_content": "a\n", "content": "b\n"})
    assert jb_err.value.error_code == "INVALID_PAYLOAD"
    assert tc.extract_json_tsv_content({"tsv_content": "same\n", "tsv": "same\n"}) == "same\n"

    # 5. Bounded coordinates, digit budget pre-int guard, shift overflow, and mixed blank rejection
    with pytest.raises(tc.TsvContractError) as digit_err:
        tc.resolve_tsv_token_orders(["9" * 5000], session_zid="X", has_token_order_col=True)
    assert digit_err.value.error_code == "INVALID_PAYLOAD"
    assert len(digit_err.value.message) < 256

    with pytest.raises(tc.TsvContractError):
        tc.resolve_tsv_token_orders(["9223372036854775808"], session_zid="X", has_token_order_col=True)
    with pytest.raises(tc.TsvContractError):
        tc.resolve_tsv_token_orders(["0", ""], session_zid="X", has_token_order_col=True)
    with pytest.raises(tc.TsvContractError):
        tc.resolve_tsv_sentence_indices(["0", "2147483647"], ["A", "B"], session_zid="X", has_sent_idx_col=True)
    assert tc.resolve_tsv_token_orders(["3", "8"], session_zid="X", has_token_order_col=True) == ([3, 8], False)
    assert tc.resolve_tsv_token_orders([], session_zid="X", has_token_order_col=False) == ([], True)
    assert tc.parse_tsv_leitner_box("", row_idx=0) == 1
    assert tc.parse_tsv_leitner_box("4", row_idx=0) == 4
    with pytest.raises(tc.TsvContractError):
        tc.parse_tsv_leitner_box("9" * 5000, row_idx=0)


def test_phase4_desk_tsv_metadata_reader_validation_limits_and_legacy_inference():
    """Step 7.15 Task 4.4: Hand-crafted v1 reader checks BEFORE enabling writer."""
    import json
    import kardenwort_tsv_contracts as tc

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "SentenceDestination2",
        "Quotation",
        "WordSource",
        "WordDestination",
        "Note",
    ]
    rows = [
        ["3", "1", "  Erster Satz im Haus.  ", "Main 1", "Pad 1", "im", "in", "\u0432", "prep"],
        ["3", "1", "  Erster Satz im Haus.  ", "Main 1", "Pad 1", "im", "dem", "\u0430\u0440\u0442", ""],
    ]
    plan = tc.build_tsv_header_plan(headers)

    def _make_envelope() -> dict:
        return {
            "version": 1,
            "headers_sha256": tc.compute_tsv_headers_sha256(headers),
            "row_count": 2,
            "session": {
                "slug": "reader-first",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "multi",
                "source_raw_text": "  Erster Satz im Haus.  \n\n123!",
            },
            "sentences": [
                {
                    "sentence_index": 1,
                    "sentence_source": "  Erster Satz im Haus.  ",
                    "sentence_destination": "Main 1",
                    "sentence_destination2": "Pad 1",
                    "sentence_source_ipa": None,
                    "sentence_source_audio": None,
                    "text_provenance": "live:google",
                },
                {
                    "sentence_index": 2,
                    "sentence_source": "123!",
                    "sentence_destination": "123-m",
                    "sentence_destination2": "123-p",
                    "sentence_source_ipa": "/123/",
                    "sentence_source_audio": None,
                    "text_provenance": "live:google",
                },
            ],
            "rows": [
                {
                    "ordinal": 0,
                    "sentence_index": 1,
                    "token_order": 3,
                    "quotation": "im",
                    "lemma": "in",
                    "row_sha256": tc.compute_tsv_row_sha256(rows[0], header_count=len(headers)),
                    "word_provenance": "live:google",
                },
                {
                    "ordinal": 1,
                    "sentence_index": 1,
                    "token_order": 3,
                    "quotation": "im",
                    "lemma": "dem",
                    "row_sha256": tc.compute_tsv_row_sha256(rows[1], header_count=len(headers)),
                    "word_provenance": None,
                    "explicit_extra_keys": ["Note"],
                },
            ],
        }

    # 1. Valid hand-crafted envelope round-trips exact coords, contraction, zero-word sentence, and padding
    valid_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(_make_envelope(), ensure_ascii=True)}"
    parsed = tc.parse_and_validate_desk_tsv_metadata([valid_line], plan, rows, session_zid="20261220440099")
    assert parsed is not None
    assert parsed["version"] == 1
    assert [s["sentence_index"] for s in parsed["sentences"]] == [1, 2]
    assert parsed["rows"][1]["explicit_extra_keys"] == ("Note",)

    # 2. Old comment-skipping TSV parser still sees exact headers & rows unchanged
    raw_tsv = tc.serialize_logical_tsv([valid_line], headers, rows)
    _c, old_h, old_r = tc.parse_logical_tsv_stream(raw_tsv)
    assert old_h == headers and old_r == rows

    # 3. Removed envelope behaves as historical legacy input (None metadata -> inference mode)
    assert tc.parse_and_validate_desk_tsv_metadata([], plan, rows) is None
    _s_idx, s_inferred = tc.resolve_tsv_sentence_indices_with_mode(
        [], ["A", "B"], session_zid="X", has_sent_idx_col=False
    )
    assert s_inferred is True
    assert "legacy" in tc.LEGACY_INFERRED_WARNING.lower()

    # 4. Negative controls: version, duplicate keys, NaN, duplicate marker, forbidden keys, oversize, drift
    bad_comment_lists: list[tuple[str, list[str], list[list[str]]]] = [
        ("dup-marker", [valid_line, valid_line], rows),
        ("bad-prefix-no-colon", ["# kardenwort-desk-tsv-meta {}"], rows),
        ("bad-json", [f"{tc.DESK_TSV_META_PREFIX} {{broken"], rows),
        ("dup-key", [f'{tc.DESK_TSV_META_PREFIX} {{"version":1,"version":1}}'], rows),
        ("nan-const", [f'{tc.DESK_TSV_META_PREFIX} {{"version":NaN}}'], rows),
        ("oversize", [f"{tc.DESK_TSV_META_PREFIX} " + ("x" * (tc.MAX_DESK_TSV_META_BYTES + 10))], rows),
        ("reordered-rows", [valid_line], [rows[1], rows[0]]),
        ("edited-cell", [valid_line], [rows[0], rows[1][:-1] + ["tampered"]]),
    ]
    for label, c_list, check_rows in bad_comment_lists:
        with pytest.raises(tc.TsvContractError) as exc:
            tc.parse_and_validate_desk_tsv_metadata(c_list, plan, check_rows)
        assert exc.value.error_code == "INVALID_PAYLOAD", label

    def _mutate(fn) -> dict:
        env = _make_envelope()
        fn(env)
        return env

    bad_envelopes: list[tuple[str, dict]] = [
        ("ver-2", _mutate(lambda e: e.__setitem__("version", 2))),
        ("ver-bool", _mutate(lambda e: e.__setitem__("version", True))),
        ("forbidden-zid", _mutate(lambda e: e.__setitem__("session_zid", "20261220000001"))),
        ("forbidden-path", _mutate(lambda e: e.__setitem__("path", "C:/secret"))),
        ("row-count-drift", _mutate(lambda e: e.__setitem__("row_count", 3))),
        ("headers-drift", _mutate(lambda e: e.__setitem__("headers_sha256", "0" * 64))),
        ("unsorted-sents", _mutate(lambda e: e.__setitem__("sentences", list(reversed(e["sentences"]))))),
        ("orphan-row-sent", _mutate(lambda e: e["rows"][0].__setitem__("sentence_index", 99))),
        ("row-order-mismatch", _mutate(lambda e: e["rows"][0].__setitem__("ordinal", 1))),
        ("visible-coord-conflict", _mutate(lambda e: e["rows"][0].__setitem__("token_order", 9))),
        ("dup-occurrence", _mutate(lambda e: e["rows"][1].__setitem__("lemma", "in"))),
        ("bad-extra-key-core", _mutate(lambda e: e["rows"][1].__setitem__("explicit_extra_keys", ["WordSource"]))),
        ("bad-extra-key-missing", _mutate(lambda e: e["rows"][1].__setitem__("explicit_extra_keys", ["NoSuchCol"]))),
        ("coord-bool", _mutate(lambda e: e["rows"][0].__setitem__("token_order", True))),
        ("coord-neg", _mutate(lambda e: e["rows"][0].__setitem__("token_order", -1))),
    ]
    for label, env in bad_envelopes:
        line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env, ensure_ascii=True)}"
        with pytest.raises(tc.TsvContractError) as exc:
            tc.parse_and_validate_desk_tsv_metadata([line], plan, rows)
        assert exc.value.error_code == "INVALID_PAYLOAD", label

    # Header reordering rejects with headers checksum mismatch
    with pytest.raises(tc.TsvContractError):
        tc.parse_and_validate_desk_tsv_metadata(
            [valid_line],
            tc.build_tsv_header_plan(list(reversed(headers))),
            [list(reversed(r)) for r in rows],
        )


def test_phase1_quality_gate_unpinned_groups_and_inventory_parity():
    """Step 7.16 Task 1.7: Real inventory has zero private paths and rejects dropping any unpinned 1b425fa group."""
    import copy

    from scripts import run_quality_gate as rqg

    inv = rqg._load_reviewed_inventory()
    all_nodes = sorted(inv["item_markers"].keys())
    all_markers = inv["item_markers"]
    assert len(all_nodes) == inv["total_collected"]
    assert inv["total_collected"] >= 722

    # All canonical tier partitions are internally valid and exact
    for tier_name, spec in rqg._TIER_SPECS.items():
        if spec.inventory_key is None:
            continue
        rep = {"selected": all_nodes, "item_markers": all_markers}
        sel, des, _, err = rqg._partition_discovered_nodes(spec, rep, inventory=inv)
        assert err is None, f"{tier_name}: {err}"
        assert set(sel) | set(des) == set(all_nodes)
        assert set(sel).isdisjoint(set(des))

    # The four formerly unpinned 1b425fa groups (2 static, 6 unit, 26 integration, 26 e2e) must all be pinned
    unpinned_groups: dict[str, tuple[tuple[str, ...], list[str]]] = {
        "static": (
            ("pytest:static", "E2"),
            [
                "tests/static/test_architecture_and_contracts.py::"
                "test_critical_paths_forbid_broad_default_or_sentinel_handlers",
                "tests/static/test_architecture_and_contracts.py::"
                "test_frontend_js_enforces_semantic_dom_targeting",
            ],
        ),
        "unit": (
            ("E1", "canonical:pytest"),
            [
                "tests/unit/test_alignment_and_reword_core.py::test_f6_unresolved_work_bounded_affirmative_coverage",
                "tests/unit/test_alignment_and_reword_core.py::"
                "test_f6_update_js_affirmative_evidence_matrix_and_cc_ceiling",
                "tests/unit/test_contracts_and_config_invariants.py::"
                "test_admin_membership_fingerprint_and_precondition_pure_contracts",
                "tests/unit/test_contracts_and_config_invariants.py::"
                "test_phase4_desk_tsv_metadata_reader_validation_limits_and_legacy_inference",
                "tests/unit/test_contracts_and_config_invariants.py::"
                "test_phase4_tsv_contracts_continuous_reader_header_plan_mapping_and_coords",
                "tests/unit/test_contracts_and_config_invariants.py::"
                "test_step715_phase3_bundle_contracts_intent_f2_f3_hybrid_and_sparse",
            ],
        ),
        "integration": (
            ("E3", "canonical:pytest"),
            [
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_session_status_reports_affirmative_work_coverage_and_detects_vanished_target",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_5_http_retext_and_retry_real_92col_mapping_empty_unchanged_failed_late[sqlite]",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_5_http_retext_and_retry_real_92col_mapping_empty_unchanged_failed_late[tsv]",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_5_single_destination_mapping_never_clobbers_main_with_padded",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_6_failed_sqlite_sentence_read_emits_failure_without_provider_dispatch[cached-complete]",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_6_failed_sqlite_sentence_read_emits_failure_without_provider_dispatch[cached-empty]",
                "tests/integration/test_controller_reword_retext_and_races.py::"
                "test_task_5_6_zero_row_sqlite_and_tsv_progressive_retain_documented_behavior",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f1_membership_precondition_concurrent_writers_barrier",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f1_membership_precondition_equal_count_swap_eligibility_and_exclusions",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f1_membership_precondition_explicit_stale_project_headers_and_duplicates",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f4_real_92col_mapping_roundtrip_sparse_coords_contraction_zero_word_and_study_fields",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_f5_unicode_separators_padded_headers_aliases_query_multiplicity_and_oversized_ints",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_phase4_external_study_export_unchanged_and_bounded_large_file_behavior",
                "tests/integration/test_projects_trash_and_export.py::"
                "test_phase4_mixed_directory_migration_companion_precedence_collisions_and_repeatability",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_step715_phase3_f2_direct_source_validation_and_historical_parity",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_step715_phase3_f3_source_replacement_invalidates_dependents_and_metadata",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_step715_phase3_sparse_hybrid_projection_legacy_and_concurrent_integrity",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_configured_mapping_fails_fast_without_defaults_or_leaks"
                "[ambig_roles-[fields]\\nA\\nB\\n\\n[desk_columns]\\nA=lemma\\nB=lemma\\n]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_configured_mapping_fails_fast_without_defaults_or_leaks"
                "[bad_utf8-[fields]\\n\\xff\\xfe\\n]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_configured_mapping_fails_fast_without_defaults_or_leaks"
                "[broken_ini-SECRET_MAPPING_LINE_XYZ = bad\\n[fields]\\nWordSource\\n]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_configured_mapping_fails_fast_without_defaults_or_leaks"
                "[dup_fields-[fields]\\nWordSource\\nwordsource\\n]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_extra_fields_fails_fast_without_losing_bytes[invalid-nested-json]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_extra_fields_fails_fast_without_losing_bytes[invalid-outer-json]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_extra_fields_fails_fast_without_losing_bytes[non-dict-nested]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_5_6_malformed_extra_fields_fails_fast_without_losing_bytes[non-dict-outer]",
                "tests/integration/test_sqlite_storage_and_cqrs.py::"
                "test_task_6_3_controller_occurrence_metadata_and_recovery_reject_malformed_extra_fields",
            ],
        ),
        "e2e": (
            ("E4", "canonical:pytest"),
            [
                "tests/e2e/test_e2e_06_retext_failover_and_retry.py::"
                "test_e2e_06_task_5_5_real_92col_retext_and_retry_dual_destinations_and_late_edit[chromium]",
                "tests/e2e/test_e2e_08_export_and_toolbar_outcomes.py::"
                "test_e2e_08_f6_post_toast_outcomes_failed_projection_contraction_and_late_remount[chromium]",
                "tests/e2e/test_e2e_08_export_and_toolbar_outcomes.py::"
                "test_e2e_08_f6_update_and_f5_reject_incomplete_malformed_vanished_and_stale_evidence[chromium-button]",
                "tests/e2e/test_e2e_08_export_and_toolbar_outcomes.py::"
                "test_e2e_08_f6_update_and_f5_reject_incomplete_malformed_vanished_and_stale_evidence[chromium-f5]",
                "tests/e2e/test_e2e_08_export_and_toolbar_outcomes.py::"
                "test_e2e_08_task_5_6_failed_sentence_read_settles_skeletons_without_provider_dispatch[chromium]",
                "tests/e2e/test_e2e_12_admin_projects_and_auth.py::"
                "test_e2e_12_f1_debounce_modal_invalidation_same_filter_paging_and_stale_409[chromium]",
                "tests/e2e/test_e2e_12_admin_projects_and_auth.py::"
                "test_e2e_12_f1_failed_broadening_fences_banner_keyboard_and_batch_mutations[chromium]",
                "tests/e2e/test_e2e_12_admin_projects_and_auth.py::"
                "test_e2e_12_f4_f5_download_browser_drop_unicode_separators_and_metadata_roundtrip[chromium]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_interaction_matrix_pair_coverage_and_ignored_setting_controls",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_matrix_concurrent_save_and_edge_cases[chromium]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-multi-argos-active_subtoken-white-browser_tts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-multi-google-same_lemma-light-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-multi-intellifiller-hover_highlight-compact-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-multi-offline-active_subtoken-dark-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-overview-argos-same_lemma-dark-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-overview-google-active_subtoken-compact-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-overview-intellifiller-hover_highlight-light-browser_tts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-overview-offline-hover_highlight-white-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-sentences-argos-hover_highlight-compact-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-sentences-google-same_lemma-white-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix"
                "[chromium-sentences-intellifiller-active_subtoken-dark-browser_tts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-sentences-offline-hover_highlight-light-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-single-argos-active_subtoken-light-stateless_gtts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-single-google-hover_highlight-dark-browser_tts]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-single-intellifiller-same_lemma-white-anki_tts_cli]",
                "tests/e2e/test_ui_pairwise_matrix.py::"
                "test_ui_interaction_pairwise_matrix[chromium-single-offline-same_lemma-compact-browser_tts]",
            ],
        ),
    }

    for group_name, (tiers, group_ids) in unpinned_groups.items():
        group_set = set(group_ids)
        assert group_set.issubset(set(all_nodes)), f"{group_name} IDs missing from inventory"
        for drop_label, drop_set in (("whole", group_set), ("single", {group_ids[0]})):
            reduced_nodes = [n for n in all_nodes if n not in drop_set]
            reduced_markers = {k: v for k, v in all_markers.items() if k not in drop_set}
            for tier_name in tiers:
                _, _, _, err = rqg._partition_discovered_nodes(
                    rqg._TIER_SPECS[tier_name],
                    {"selected": reduced_nodes, "item_markers": reduced_markers},
                    inventory=inv,
                )
                assert err is not None and "MISSING" in err, (group_name, drop_label, tier_name)

    # Extra unreviewed ID, count-preserving swap, duplicate ID, and re-marked ID all fail
    e1_spec = rqg._TIER_SPECS["E1"]
    extra_id = "tests/unit/test_contracts_and_config_invariants.py::test_unreviewed_extra_control"
    extra_markers = copy.deepcopy(all_markers)
    extra_markers[extra_id] = ["unit"]
    _, _, _, err_extra = rqg._partition_discovered_nodes(
        e1_spec, {"selected": [*all_nodes, extra_id], "item_markers": extra_markers}, inventory=inv
    )
    assert err_extra is not None and "EXTRA" in err_extra

    swap_victim = unpinned_groups["unit"][1][0]
    swap_nodes = [extra_id if n == swap_victim else n for n in all_nodes]
    swap_markers = {k: v for k, v in extra_markers.items() if k != swap_victim}
    _, _, _, err_swap = rqg._partition_discovered_nodes(
        e1_spec, {"selected": swap_nodes, "item_markers": swap_markers}, inventory=inv
    )
    assert err_swap is not None and "MISSING" in err_swap and "EXTRA" in err_swap

    _, _, _, err_dup = rqg._partition_discovered_nodes(
        e1_spec, {"selected": [*all_nodes, swap_victim], "item_markers": all_markers}, inventory=inv
    )
    assert err_dup is not None and "duplicate" in err_dup.lower()

    remarked_markers = copy.deepcopy(all_markers)
    remarked_markers[swap_victim] = ["integration"]
    _, _, _, err_rem = rqg._partition_discovered_nodes(
        e1_spec, {"selected": all_nodes, "item_markers": remarked_markers}, inventory=inv
    )
    assert err_rem is not None and "REMARKED" in err_rem


def test_step716_phase2_bundle_planner_intent_coherence_extras_and_overview():
    """Step 7.16 Phase 2: Pure planner checks for intent, anchors, coherence, extras, and Overview slots."""
    import kardenwort_bundle_contracts as bc
    import kardenwort_tsv_contracts as tc

    base_sess = {
        "zid": "20261221101001",
        "slug": "p2-unit",
        "source_language": "de",
        "target_language": "en",
        "text_mode": "multi",
        "source_raw_text": "  Das Haus im Baum.  \n\nDer Hund.",
    }
    ex_sents = {
        1: {"sentence_index": 1, "sentence_source": "  Das Haus im Baum.  ", "sentence_destination": "S1"},
        2: {"sentence_index": 2, "sentence_source": "Der Hund.", "sentence_destination": "S2"},
    }
    ex_words = [
        {
            "id": 1, "session_zid": base_sess["zid"], "sentence_index": 1, "token_order": 3,
            "quotation": "im", "lemma": "in", "word_destination": "in",
            "extra_fields": {"Note": "keep-n", "TextSourceURL": "https://ex.test", "WordSource2": "in2"},
        },
        {
            "id": 2, "session_zid": base_sess["zid"], "sentence_index": 1, "token_order": 3,
            "quotation": "im", "lemma": "dem", "word_destination": "the",
        },
        {
            "id": 3, "session_zid": base_sess["zid"], "sentence_index": 1, "token_order": 8,
            "quotation": "Baum", "lemma": "Baum", "word_destination": "tree",
        },
        {
            "id": 4, "session_zid": base_sess["zid"], "sentence_index": 2, "token_order": 0,
            "quotation": "Hund", "lemma": "Hund", "word_destination": "dog",
        },
    ]

    # 1. Unmarked compatibility write rejects missing sibling, partial contraction, and identity swap
    for bad_words in (
        [ex_words[0], ex_words[1], ex_words[3]],
        [ex_words[0], ex_words[2], ex_words[3]],
        [
            ex_words[0],
            ex_words[1],
            {**ex_words[2], "id": None, "lemma": "Busch", "quotation": "Busch"},
            ex_words[3],
        ],
    ):
        with pytest.raises(bc.BundleContractError) as exc:
            bc.plan_session_bundle_persistence(
                session={"zid": base_sess["zid"]},
                sentences=list(ex_sents.values()),
                words=bad_words,
                save_mode=None,
                insert_only=False,
                existing_session=base_sess,
                existing_sentences_by_idx=ex_sents,
                existing_words=ex_words,
                existing_overview_coords={(1, 3), (2, 0)},
                now_iso="2026-12-21T10:00:00+00:00",
            )
        assert exc.value.error_code == "INVALID_STATE"

    # 2. Explicit empty clear vs blank zero-word sentence vs raw-only drift & whitespace preservation
    empty_plan = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"], "source_raw_text": ""},
        sentences=[],
        words=[],
        save_mode=bc.SAVE_MODE_REPLACE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords={(1, 3), (2, 0)},
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert empty_plan.clear_all_sentences and empty_plan.clear_all_words and empty_plan.clear_all_overview
    assert empty_plan.session_record["source_raw_text"] == ""

    blank_zero_plan = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"], "source_raw_text": ""},
        sentences=[{"sentence_index": 1, "sentence_source": ""}],
        words=[],
        save_mode=bc.SAVE_MODE_REPLACE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords={(1, 3), (2, 0)},
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert len(blank_zero_plan.sentences_to_upsert) == 1
    assert blank_zero_plan.sentences_to_upsert[0]["sentence_source"] == ""
    assert blank_zero_plan.clear_all_words is True
    assert set(blank_zero_plan.overview_coords_to_delete) == {(1, 3), (2, 0)}

    # Unchanged raw formatting preserved when source_raw_text omitted
    keep_raw = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"]},
        sentences=None,
        words=[{"sentence_index": 1, "token_order": 3, "lemma": "in", "extra_fields": {"Note": ""}}],
        save_mode=bc.SAVE_MODE_SPARSE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords={(1, 3), (2, 0)},
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert keep_raw.session_record["source_raw_text"] == base_sess["source_raw_text"]
    assert keep_raw.words_to_update[0]["extra_fields"] == {
        "TextSourceURL": "https://ex.test",
        "WordSource2": "in2",
    }
    assert keep_raw.overview_coords_to_delete == ()

    # Explicit empty WordSource2 preserved in per-key merge
    ws2_keep = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"]},
        sentences=None,
        words=[{"sentence_index": 1, "token_order": 3, "lemma": "in", "extra_fields": {"WordSource2": ""}}],
        save_mode=bc.SAVE_MODE_SPARSE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords=set(),
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert ws2_keep.words_to_update[0]["extra_fields"]["WordSource2"] == ""
    assert ws2_keep.words_to_update[0]["extra_fields"]["Note"] == "keep-n"

    # Padded multi-sentence raw text coherence succeeds; drifting raw text fails
    assert bc.resolve_session_source_raw_text(
        "Alpha beta.\n\nGamma delta.",
        existing_raw_text=None,
        final_sentences=[
            {"sentence_index": 1, "sentence_source": "Alpha beta. Gamma"},
            {"sentence_index": 2, "sentence_source": "beta. Gamma delta."},
        ],
        existing_sentences_by_idx={},
        text_mode="multi",
        has_existing_session=False,
        session_zid="20261221101002",
    ) == "Alpha beta.\n\nGamma delta."
    with pytest.raises(bc.BundleContractError):
        bc.resolve_session_source_raw_text(
            "Alpha beta.\n\nCompletely wrong.",
            existing_raw_text=None,
            final_sentences=[
                {"sentence_index": 1, "sentence_source": "Alpha beta. Gamma"},
                {"sentence_index": 2, "sentence_source": "beta. Gamma delta."},
            ],
            existing_sentences_by_idx={},
            text_mode="multi",
            has_existing_session=False,
            session_zid="20261221101002",
        )

    # 3. Sparse changed sentence rejects omitted words or partial words; clears old sentence when complete
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            session={"zid": base_sess["zid"]},
            sentences=[{"sentence_index": 1, "sentence_source": "Ein Auto."}],
            words=[{"sentence_index": 2, "token_order": 0, "lemma": "Hund", "word_destination": "dog-2"}],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            existing_session=base_sess,
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords={(1, 3), (2, 0)},
            now_iso="2026-12-21T10:00:00+00:00",
        )
    sp_replace_s1 = bc.plan_session_bundle_persistence(
        session={"zid": base_sess["zid"]},
        sentences=[{"sentence_index": 1, "sentence_source": "Ein Auto."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Auto", "lemma": "Auto"}],
        save_mode=bc.SAVE_MODE_SPARSE,
        insert_only=False,
        existing_session=base_sess,
        existing_sentences_by_idx=ex_sents,
        existing_words=ex_words,
        existing_overview_coords={(1, 3), (2, 0)},
        now_iso="2026-12-21T10:00:00+00:00",
    )
    assert sp_replace_s1.changed_sentence_word_clears == (1,)
    assert sp_replace_s1.overview_coords_to_delete == ((1, 3),)

    # 4. Row id / word_id conflict & padded owner/id header plan checks on real 92-col mapping
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            session={"zid": base_sess["zid"]},
            sentences=None,
            words=[{"id": 1, "word_id": 2, "sentence_index": 1, "token_order": 3, "lemma": "in"}],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            existing_session=base_sess,
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords=set(),
            now_iso="2026-12-21T10:00:00+00:00",
        )
    mapping_path = Path(__file__).resolve().parents[2] / "anki-mapping.ini"
    real_mapping = desk.load_anki_mapping(mapping_path)
    real_headers = list(real_mapping["fields"])
    real_roles = desk.get_role_fields(real_mapping, real_headers)
    real_plan = tc.build_tsv_header_plan(real_headers, role_fields=real_roles)
    assert len(real_plan.clean_headers) == 92
    padded_plan = tc.build_tsv_header_plan([" SessionZid ", " word_id ", "TokenOrder", "WordSource"])
    assert padded_plan.col("session_zid") == 0 and 0 in padded_plan.consumed_indices
    assert padded_plan.col("word_id") == 1 and 1 in padded_plan.consumed_indices
    for bad_hdr in (["id", "word_id", "WordSource"], ["pos", "WordSourcePOS", "WordSource"]):
        with pytest.raises(tc.TsvContractError):
            tc.build_tsv_header_plan(bad_hdr)


def test_step716_phase3_project_synthesis_admission_and_receipt_contracts():
    """Step 7.16 Task 3.2/3.3: Pure strict admission, alias checks, and durable receipt digest."""
    import kardenwort_admin_contracts as ac

    # 1. Default omitted booleans and language normalization
    req_def = ac.decode_project_synthesis_post_request({"project_id": 7})
    assert req_def.project_id == 7
    assert req_def.materialize is False
    assert req_def.enrich_headings is False
    assert req_def.normalized_language == "auto"
    assert req_def.effective_language is None
    assert req_def.requested_session_zid is None

    req_explicit = ac.decode_project_synthesis_post_request({
        "project_id": 7,
        "project": 7,
        "materialize": True,
        "enrich_headings": True,
        "language": " DE ",
        "session_zid": "20261221190001",
        "zid": "20261221190001",
    })
    assert req_explicit.materialize is True
    assert req_explicit.enrich_headings is True
    assert req_explicit.normalized_language == "de"
    assert req_explicit.effective_language == "de"
    assert req_explicit.requested_session_zid == "20261221190001"

    req_auto = ac.decode_project_synthesis_post_request({"project_id": 7, "language": "AUTO"})
    assert req_auto.normalized_language == "auto" and req_auto.effective_language is None

    # 2. Strict JSON boolean rejection
    for bad_bool in ("false", "true", "", None, 0, 1, [], {}):
        for flag in ("materialize", "enrich_headings"):
            with pytest.raises(ac.AdminContractError) as exc:
                ac.decode_project_synthesis_post_request({"project_id": 1, flag: bad_bool})
            assert exc.value.error_code == "INVALID_PAYLOAD"

    # 3. Strict target ZID, alias agreement, and language validation
    for bad_zid in ("00000000000000", "2026122119000", " 20261221190001", 20261221190001, None, ""):
        with pytest.raises(ac.AdminContractError) as exc:
            ac.decode_project_synthesis_post_request({"project_id": 1, "session_zid": bad_zid})
        assert exc.value.error_code == "INVALID_PAYLOAD"
    with pytest.raises(ac.AdminContractError):
        ac.decode_project_synthesis_post_request({
            "project_id": 1, "session_zid": "20261221190001", "zid": "20261221190002"
        })
    with pytest.raises(ac.AdminContractError):
        ac.decode_project_synthesis_post_request({"project_id": 1, "project": 2})
    for bad_lang in ("", "   ", "de;drop", 123, ["de"]):
        with pytest.raises(ac.AdminContractError):
            ac.decode_project_synthesis_post_request({"project_id": 1, "language": bad_lang})

    # 4. Passive GET decoder ignores materialization and checks alias consistency
    g_req = ac.decode_project_synthesis_get_request({"project_id": ["5"], "project": ["5"], "language": ["de"]})
    assert g_req.project_id == 5 and g_req.materialize is False and g_req.enrich_headings is False
    assert g_req.normalized_language == "de"
    with pytest.raises(ac.AdminContractError):
        ac.decode_project_synthesis_get_request({"project_id": ["5", "6"]})
    with pytest.raises(ac.AdminContractError):
        ac.decode_project_synthesis_get_request({"project_id": ["5"], "project": ["6"]})
    with pytest.raises(ac.AdminContractError) as miss_exc:
        ac.decode_project_synthesis_get_request({})
    assert miss_exc.value.error_code == "MISSING_FIELD"

    # 5. Durable receipt digest binding
    digest = ac.compute_project_materialization_digest("20261221190001", 7, "auto", False)
    receipt = {
        "session_zid": "20261221190001",
        "schema_version": 1,
        "project_id": 7,
        "normalized_language": "auto",
        "enrich_headings": 0,
        "command_digest": digest,
    }
    assert ac.verify_project_materialization_receipt(
        receipt, session_zid="20261221190001", project_id=7, normalized_language="auto", enrich_headings=False
    ) is True
    assert ac.verify_project_materialization_receipt(
        receipt, session_zid="20261221190001", project_id=7, normalized_language="de", enrich_headings=False
    ) is False
    assert ac.verify_project_materialization_receipt(
        receipt, session_zid="20261221190001", project_id=7, normalized_language="auto", enrich_headings=True
    ) is False
    assert ac.verify_project_materialization_receipt(
        receipt, session_zid="20261221190001", project_id=8, normalized_language="auto", enrich_headings=False
    ) is False
    assert ac.verify_project_materialization_receipt(
        {**receipt, "schema_version": 2},
        session_zid="20261221190001", project_id=7, normalized_language="auto", enrich_headings=False,
    ) is False
    assert ac.verify_project_materialization_receipt(
        None, session_zid="20261221190001", project_id=7, normalized_language="auto", enrich_headings=False
    ) is False


def test_phase4_v2_envelope_reader_and_legacy_projection_contracts():
    """Phase 4 Task 4.3: v2 reader accepts valid v2 envelopes, rejects tampering, and classifies legacy extras."""
    import json

    import kardenwort_tsv_contracts as tc

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "Quotation",
        "WordSource",
        "WordDestination",
        "DeskSelected",
        "Note",
    ]
    plan = tc.build_tsv_header_plan(headers)
    # 4 rows covering neither (1,0), child-only (1,2), Overview-only contraction (1,5), both (3,12)
    rows = [
        ["0", "1", "Im Haus.", "Haus", "Haus", "dom", "", "canon-note"],
        ["2", "1", "Im Haus.", "das", "der", "art", "1", "child-only"],
        ["5", "1", "Im Haus.", "im", "in", "v", "", "ov-member-a"],
        ["5", "1", "Im Haus.", "im", "dem", "art", "", "ov-member-b"],
        ["12", "3", "Buch.", "Buch", "Buch", "kniga", "1", "both"],
    ]

    def _row_meta(pos: int, s_idx: int, t_ord: int, q: str, lemma: str) -> dict:
        return {
            "ordinal": pos,
            "sentence_index": s_idx,
            "token_order": t_ord,
            "quotation": q,
            "lemma": lemma,
            "row_sha256": tc.compute_tsv_row_sha256(rows[pos], header_count=len(headers)),
            "word_provenance": None,
        }

    def _make_v2_envelope(include_legacy: bool = True) -> dict:
        rm = [
            _row_meta(0, 1, 0, "Haus", "Haus"),
            _row_meta(1, 1, 2, "das", "der"),
            _row_meta(2, 1, 5, "im", "in"),
            _row_meta(3, 1, 5, "im", "dem"),
            _row_meta(4, 3, 12, "Buch", "Buch"),
        ]
        env = {
            "version": 2,
            "headers_sha256": tc.compute_tsv_headers_sha256(plan.clean_headers),
            "row_count": len(rows),
            "session": {
                "slug": "p4-v2",
                "source_language": "de",
                "target_language": "ru",
                "text_mode": "multi",
                "source_raw_text": "Im Haus.\n\nBuch.",
            },
            "sentences": [
                {
                    "sentence_index": 1,
                    "sentence_source": "Im Haus.",
                    "sentence_destination": None,
                    "sentence_destination2": None,
                    "sentence_source_ipa": None,
                    "sentence_source_audio": None,
                    "text_provenance": None,
                },
                {
                    "sentence_index": 2,
                    "sentence_source": "",
                    "sentence_destination": None,
                    "sentence_destination2": None,
                    "sentence_source_ipa": None,
                    "sentence_source_audio": None,
                    "text_provenance": None,
                },
                {
                    "sentence_index": 3,
                    "sentence_source": "Buch.",
                    "sentence_destination": None,
                    "sentence_destination2": None,
                    "sentence_source_ipa": None,
                    "sentence_source_audio": None,
                    "text_provenance": None,
                },
            ],
            "rows": rm,
            "overview_selections": [
                {
                    "sentence_index": 1,
                    "token_order": 5,
                    "constituents_sha256": tc.compute_overview_slot_constituents_sha256(
                        1, 5, "Im Haus.", [rm[2], rm[3]]
                    ),
                },
                {
                    "sentence_index": 3,
                    "token_order": 12,
                    "constituents_sha256": tc.compute_overview_slot_constituents_sha256(
                        3, 12, "Buch.", [rm[4]]
                    ),
                },
            ],
        }
        if include_legacy:
            env["legacy_evidence"] = [
                {
                    "ordinal": 0,
                    "key": " Note ",
                    "value": "alt-memo",
                    "target": "Note",
                    "kind": "conflict_alias",
                    "row_sha256": rm[0]["row_sha256"],
                },
                {
                    "ordinal": 0,
                    "key": "selected",
                    "value": "1",
                    "target": "selected",
                    "kind": "role_alias",
                    "row_sha256": rm[0]["row_sha256"],
                },
            ]
        return env

    # 1. Valid v2 envelope with and without optional legacy_evidence
    v2_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(_make_v2_envelope(True), ensure_ascii=True)}"
    parsed_v2 = tc.parse_and_validate_desk_tsv_metadata([v2_line], plan, rows)
    assert parsed_v2 is not None
    assert parsed_v2["version"] == 2
    assert parsed_v2["overview_selections_available"] is True
    assert parsed_v2["overview_selections"] == [(1, 5), (3, 12)]
    assert len(parsed_v2["legacy_evidence"]) == 2
    assert parsed_v2["legacy_evidence"][1]["key"] == "selected"

    v2_no_leg = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(_make_v2_envelope(False), ensure_ascii=True)}"
    parsed_v2_nl = tc.parse_and_validate_desk_tsv_metadata([v2_no_leg], plan, rows)
    assert parsed_v2_nl is not None and parsed_v2_nl["legacy_evidence"] == []
    assert tc.validate_tsv_records_for_restore([v2_no_leg], headers, rows, session_zid="20261221430001")[
        "overview_selections_mode"
    ] == tc.OVERVIEW_SELECTIONS_MODE_EXACT

    # 2. v1 envelope stays readable with overview_selections_available=False and warning
    v1_env = _make_v2_envelope(False)
    v1_env.pop("overview_selections")
    v1_env["version"] = 1
    v1_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(v1_env, ensure_ascii=True)}"
    v1_res = tc.validate_tsv_records_for_restore([v1_line], headers, rows, session_zid="20261221430001")
    assert v1_res["overview_selections_available"] is False
    assert v1_res["overview_selections_mode"] == tc.OVERVIEW_SELECTIONS_MODE_UNAVAILABLE
    assert tc.LEGACY_OVERVIEW_UNAVAILABLE_WARNING in v1_res["warnings"]

    # 3. Negative controls for v2 envelope
    def _mut(fn, include_legacy: bool = True) -> dict:
        env = _make_v2_envelope(include_legacy)
        fn(env)
        return env

    bad_cases: list[tuple[str, dict]] = [
        ("missing-overview", _mut(lambda e: e.pop("overview_selections"))),
        ("version-3", _mut(lambda e: e.__setitem__("version", 3))),
        ("version-0", _mut(lambda e: e.__setitem__("version", 0))),
        ("version-bool", _mut(lambda e: e.__setitem__("version", True))),
        ("orphan-sent", _mut(lambda e: e["overview_selections"].append({
            "sentence_index": 9, "token_order": 0, "constituents_sha256": "0" * 64
        }))),
        ("orphan-zero-word-sent", _mut(lambda e: e["overview_selections"].append({
            "sentence_index": 2, "token_order": 0, "constituents_sha256": "0" * 64
        }))),
        ("orphan-tok", _mut(lambda e: e["overview_selections"].append({
            "sentence_index": 1, "token_order": 7, "constituents_sha256": "0" * 64
        }))),
        ("dup-overview", _mut(lambda e: e["overview_selections"].append(dict(e["overview_selections"][0])))),
        ("unsorted-overview", _mut(lambda e: e.__setitem__(
            "overview_selections", list(reversed(e["overview_selections"]))
        ))),
        ("bad-digest", _mut(lambda e: e["overview_selections"][0].__setitem__("constituents_sha256", "a" * 64))),
        ("bool-coord", _mut(lambda e: e["overview_selections"][0].__setitem__("sentence_index", True))),
        ("neg-coord", _mut(lambda e: e["overview_selections"][0].__setitem__("token_order", -1))),
        ("overflow-coord", _mut(lambda e: e["overview_selections"][0].__setitem__("token_order", 10**12))),
        ("unknown-top-key", _mut(lambda e: e.__setitem__("session_zid", "20261221430001"))),
        ("forbidden-path-key", _mut(lambda e: e.__setitem__("path", "C:/secret"))),
        ("forbidden-cmd-key", _mut(lambda e: e.__setitem__("command", "whoami"))),
        ("ev-bad-sha", _mut(lambda e: e["legacy_evidence"][0].__setitem__("row_sha256", "b" * 64))),
        ("ev-bad-ordinal", _mut(lambda e: e["legacy_evidence"][0].__setitem__("ordinal", 99))),
        ("ev-forbidden-key", _mut(lambda e: e["legacy_evidence"][0].__setitem__("key", "path"))),
        ("ev-bad-kind", _mut(lambda e: e["legacy_evidence"][0].__setitem__("kind", "invented"))),
        ("ev-oversize-val", _mut(lambda e: e["legacy_evidence"][0].__setitem__(
            "value", "x" * (tc.MAX_LEGACY_EVIDENCE_VALUE_CHARS + 1)
        ))),
        ("ev-oversize-key", _mut(lambda e: e["legacy_evidence"][0].__setitem__(
            "key", "k" * (tc.MAX_LEGACY_EVIDENCE_KEY_CHARS + 1)
        ))),
        ("ev-unsorted", _mut(lambda e: e.__setitem__("legacy_evidence", list(reversed(e["legacy_evidence"]))))),
        ("ev-dup", _mut(lambda e: e["legacy_evidence"].append(dict(e["legacy_evidence"][0])))),
    ]
    for label, env in bad_cases:
        line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env, ensure_ascii=True)}"
        with pytest.raises(tc.TsvContractError) as exc:
            tc.parse_and_validate_desk_tsv_metadata([line], plan, rows)
        assert exc.value.error_code == "INVALID_PAYLOAD", label

    # Swapped token content at selected Overview slot invalidates constituents_sha256
    swapped_rows = list(rows)
    swapped_rows[2] = ["5", "1", "Im Haus.", "im", "auf", "v", "", "ov-member-a"]
    with pytest.raises(tc.TsvContractError) as swap_exc:
        tc.parse_and_validate_desk_tsv_metadata([v2_line], plan, swapped_rows)
    assert swap_exc.value.error_code == "INVALID_PAYLOAD"

    # Deliberate metadata removal on v2 TSV degrades explicitly to unavailable Overview history
    assert tc.parse_and_validate_desk_tsv_metadata([], plan, rows) is None
    stripped_res = tc.validate_tsv_records_for_restore([], headers, rows, session_zid="20261221430001")
    assert stripped_res["overview_selections_available"] is False
    assert stripped_res["overview_selections_mode"] == tc.OVERVIEW_SELECTIONS_MODE_UNAVAILABLE
    assert tc.LEGACY_OVERVIEW_UNAVAILABLE_WARNING in stripped_res["warnings"]

    # Duplicate JSON keys and oversize metadata comment in v2 envelope reject with INVALID_PAYLOAD
    dup_key_line = (
        f"{tc.DESK_TSV_META_PREFIX} "
        '{"version":2,"overview_selections":[],"overview_selections":[]}'
    )
    oversize_line = f"{tc.DESK_TSV_META_PREFIX} " + ("x" * (tc.MAX_DESK_TSV_META_BYTES + 16))
    for bad_line in (dup_key_line, oversize_line):
        with pytest.raises(tc.TsvContractError) as edge_exc:
            tc.parse_and_validate_desk_tsv_metadata([bad_line], plan, rows)
        assert edge_exc.value.error_code == "INVALID_PAYLOAD"

    # 4. Direct classify_stored_extra_fields_for_restore checks
    proj = tc.classify_stored_extra_fields_for_restore(
        base_plan=plan,
        words=[{"selected": 0}, {}, {}, {}],
        parsed_extras=[
            {"selected": "1"},
            {" Note ": "legacy-memo"},
            {"Note": "same", " Note ": "same"},
            {"Note": "canon", " Note ": "alt"},
        ],
    )
    assert proj.extra_headers == ()
    assert proj.export_blocked_reason is None
    assert "selected" not in proj.projected_row_extras[0]
    assert proj.projected_row_extras[1]["Note"] == "legacy-memo"
    assert proj.projected_row_extras[2]["Note"] == "same"
    assert proj.projected_row_extras[3]["Note"] == "canon"
    ev_pairs = [(e["ordinal"], e["key"], e["value"], e["kind"]) for e in proj.legacy_evidence]
    assert ev_pairs == [
        (0, "selected", "1", "role_alias"),
        (1, " Note ", "legacy-memo", "padded_header"),
        (3, " Note ", "alt", "conflict_alias"),
    ]
    assert tc.LEGACY_ROLE_ALIAS_WARNING in proj.warnings
    assert tc.LEGACY_PADDED_HEADER_WARNING in proj.warnings
    assert tc.LEGACY_CONFLICT_ALIAS_WARNING in proj.warnings

    # Unrepresentable extras set export_blocked_reason instead of losing data or leaking values
    for bad_extra in (
        {" Note ": {"nested": 1}},
        {" Note ": "v" * (tc.MAX_LEGACY_EVIDENCE_VALUE_CHARS + 1)},
        {"path": "C:/secret/db"},
        {"session_zid": "20261221430001"},
    ):
        blocked = tc.classify_stored_extra_fields_for_restore(
            base_plan=plan, words=[{}], parsed_extras=[bad_extra]
        )
        assert blocked.export_blocked_reason is not None


def test_phase6_streaming_membership_fingerprint_reference_byte_parity():
    """Phase 6 Task 6.2: Streaming fingerprint matches independent reference bytes across edge cases."""
    import base64
    import hashlib
    import json
    import kardenwort_admin_contracts as ac

    def _ref_fp(batch_filter: ac.BatchFilter, zids: list[str]) -> str:
        filt_dict = ac.canonical_session_filter_dict(batch_filter)
        filt_bytes = json.dumps(
            filt_dict, separators=(",", ":"), sort_keys=True, ensure_ascii=False
        ).encode("utf-8")
        filt_b64 = base64.urlsafe_b64encode(filt_bytes).decode("ascii").rstrip("=")
        sorted_zids = sorted({str(z).strip() for z in zids if str(z).strip()})
        digest_bytes = json.dumps(
            {"v": 1, "filter": filt_dict, "zids": sorted_zids},
            separators=(",", ":"),
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        return f"v1.{filt_b64}.{hashlib.sha256(digest_bytes).hexdigest()}"

    filters = (
        ac.BatchFilter(),
        ac.BatchFilter(query="Übung café 日本語", language="de", assigned=True, project_id=42),
        ac.BatchFilter(query='a"b\\c\n', language="fr", assigned=False, project_id=7),
    )
    chunk_zids = [f"202612{i:08d}" for i in range(4500)]
    special_zids = sorted([
        'z"quote',
        "z\\slash",
        "z\ttab",
        "z_ü_日本語",
        "20261221000001",
    ])
    for filt in filters:
        for label, seq in (
            ("empty", []),
            ("single", ["20261221000001"]),
            ("multi_chunk", chunk_zids),
            ("special_json_chars", special_zids),
            ("dup_and_blank", ["", "  ", "20261221000001", "20261221000001", "20261221000002"]),
        ):
            expected = _ref_fp(filt, seq)
            got_seq = ac.compute_admin_membership_fingerprint(filt, list(reversed(seq)))
            cnt, got_stream = ac.compute_admin_membership_fingerprint_from_ordered_stream(filt, iter(seq))
            assert got_seq == expected, (label, filt)
            assert got_stream == expected, (label, filt)
            assert cnt == len(seq), (label, cnt, len(seq))

    with pytest.raises(ac.OutOfOrderMembershipStreamError):
        ac.compute_admin_membership_fingerprint_from_ordered_stream(
            ac.BatchFilter(), iter(["20261221000002", "20261221000001"])
        )

    f_de = ac.BatchFilter(language="de")
    fp_ok = ac.compute_admin_membership_fingerprint(f_de, ["s1", "s2"])
    parsed = ac.parse_admin_membership_token(fp_ok)
    ac.verify_admin_membership_digest_result(parsed, f_de, fp_ok, 2)

    with pytest.raises(ac.AdminContractError) as mm_err:
        ac.verify_admin_membership_digest_result(parsed, ac.BatchFilter(), fp_ok, 2)
    assert mm_err.value.error_code == "ROW_STALE" and mm_err.value.details["reason"] == "filter_mismatch"

    fp_bad = ac.compute_admin_membership_fingerprint(f_de, ["s1", "s3"])
    with pytest.raises(ac.AdminContractError) as ch_err:
        ac.verify_admin_membership_digest_result(parsed, f_de, fp_bad, 2)
    assert ch_err.value.error_code == "ROW_STALE" and ch_err.value.details["reason"] == "membership_changed"

    with pytest.raises(ac.AdminContractError) as in_err:
        ac.verify_admin_membership_digest_result(parsed, f_de, fp_ok, 2, ineligible_targets=["s9"])
    assert in_err.value.error_code == "ROW_STALE"
    assert in_err.value.details["reason"] == "explicit_target_ineligible"
    assert in_err.value.details["ineligible_zids"] == ["s9"]


def test_phase7_isolated_config_without_excluded_deepl_settings_and_override_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Phase 7 Task 7.3: Excluded translate-selection/settings.ini is optional; private overrides win."""
    import base64
    import configparser
    from kardenwort_db import KardenwortDB

    repo_root = Path(desk.__file__).resolve().parent
    tpl = configparser.ConfigParser(allow_no_value=True, interpolation=None)
    tpl.read(repo_root / "config.ini.template", encoding="utf-8-sig")
    assert not tpl.has_option("environment", "deepl_settings_file")

    # Isolate home and env so real user credentials are never read or touched
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("KARDENWORT_SECRETS_FILE", raising=False)
    monkeypatch.delenv("KARDENWORT_HOME", raising=False)

    ws = tmp_path / "isolated_desk"
    ws.mkdir()
    py_stub = tmp_path / "stub_python.exe"
    py_stub.write_text("", encoding="utf-8")
    mapping = ws / "anki-mapping.ini"
    mapping.write_text("[fields]\nQuotation\n[desk_columns]\nQuotation=quotation\n", encoding="utf-8")

    # 1. Omitted, blank, and missing excluded deepl_settings_file all load cleanly
    for label, extra_line in (
        ("omitted", ""),
        ("blank", "deepl_settings_file =   \n"),
        ("missing_excluded", "deepl_settings_file = ../20240411110510-autohotkey/translate-selection/settings.ini\n"),
    ):
        cfg_file = ws / f"cfg_{label}.ini"
        cfg_file.write_text(
            f"[environment]\nkardenwort_python = {py_stub}\n{extra_line}"
            "[settings]\nanki_mapping_file = ./anki-mapping.ini\n"
            "[storage]\nbackend = sqlite\nsqlite_db_path = data/isolated.db\n",
            encoding="utf-8",
        )
        loaded_cfg, loaded_paths, _, _ = desk.load_config(cfg_file)
        assert desk.get_deepl_key(loaded_cfg, loaded_paths["base_dir"]) is None, label
        assert isinstance(desk.resolve_ui_config(loaded_cfg), dict)

    # 2. Missing required [environment] path still fails fast with ConfigError
    bad_cfg_file = ws / "cfg_bad_req.ini"
    bad_cfg_file.write_text(
        f"[environment]\nkardenwort_python = {tmp_path / 'does_not_exist.exe'}\n"
        "[settings]\nanki_mapping_file = ./anki-mapping.ini\n",
        encoding="utf-8",
    )
    with pytest.raises(desk.ConfigError):
        desk.load_config(bad_cfg_file)

    # 3. Legacy excluded settings.ini fallback works only if explicitly provided (synthetic obfuscated dummy)
    legacy_dir = tmp_path / "legacy_ahk"
    legacy_dir.mkdir()
    salt = "synth-salt"
    plain_legacy = "%%SEC%%synthetic-legacy-key"
    raw_xor = bytes(b ^ salt.encode("utf-8")[i % len(salt)] for i, b in enumerate(plain_legacy.encode("utf-8")))
    (legacy_dir / "secrets_legacy.ini").write_text(
        f"[DeepL]\nKey = {base64.b64encode(raw_xor).decode('ascii')}\n",
        encoding="utf-8",
    )
    legacy_settings = legacy_dir / "settings.ini"
    legacy_settings.write_text(f"[Security]\nSalt = {salt}\nSecretsPath = secrets_legacy.ini\n", encoding="utf-8")

    # 4. Private override precedence: KARDENWORT_SECRETS_FILE > KARDENWORT_HOME > [secrets] > legacy > None
    cfg_sec = ws / "cfg_secrets.ini"
    cfg_sec.write_text("[deepl]\napi_key = synthetic-cfg-secrets-key\n", encoding="utf-8")
    home_override = tmp_path / "env_home"
    home_override.mkdir()
    (home_override / "secrets.ini").write_text("[deepl]\napi_key = synthetic-env-home-key\n", encoding="utf-8")
    env_file = tmp_path / "env_override_secrets.ini"
    env_file.write_text("[deepl]\napi_key = synthetic-env-file-key\n", encoding="utf-8")

    base_cfg = configparser.ConfigParser(interpolation=None)
    base_cfg.read_dict({
        "environment": {"deepl_settings_file": str(legacy_settings)},
        "secrets": {"secrets_file": str(cfg_sec)},
    })
    assert desk.get_deepl_key(base_cfg, ws) == "synthetic-cfg-secrets-key"

    monkeypatch.setenv("KARDENWORT_HOME", str(home_override))
    assert desk.get_deepl_key(base_cfg, ws) == "synthetic-env-home-key"

    monkeypatch.setenv("KARDENWORT_SECRETS_FILE", str(env_file))
    assert desk.get_deepl_key(base_cfg, ws) == "synthetic-env-file-key"

    monkeypatch.delenv("KARDENWORT_SECRETS_FILE")
    monkeypatch.delenv("KARDENWORT_HOME")
    legacy_only_cfg = configparser.ConfigParser(interpolation=None)
    legacy_only_cfg.read_dict({"environment": {"deepl_settings_file": str(legacy_settings)}})
    assert desk.get_deepl_key(legacy_only_cfg, ws) == "synthetic-legacy-key"

    # 5. Absent key fails closed with ERR_DEEPL_AUTH before any network/subprocess call
    absent_cfg = configparser.ConfigParser(interpolation=None)
    absent_cfg.read_dict({"services": {"translation_server_url": "http://127.0.0.1:1"}})
    with pytest.raises(desk.TranslationException) as auth_exc:
        desk.run_deepl_translation(
            "Hallo", "de", "en", absent_cfg, {"base_dir": ws, "results_dir": ws / "results"}
        )
    assert auth_exc.value.envelope["code"] == "ERR_DEEPL_AUTH"

    # 6. Offline SQLite save/restore works cleanly in the isolated layout
    db_path = ws / "data" / "isolated.db"
    db = KardenwortDB(db_path=db_path)
    db.run_migrations()
    adapter = desk.SqliteStorageAdapter(
        config=absent_cfg,
        resolved_paths={"base_dir": ws, "sqlite_db_path": db_path, "anki_mapping_file": mapping},
        db_path=db_path,
    )
    adapter.save_session(
        session_zid="20261221730001",
        slug="offline-ctrl",
        source_language="de",
        target_language="ru",
        text_mode="single",
        source_raw_text="Haus.",
        sentences=[{"sentence_index": 1, "sentence_source": "Haus.", "sentence_destination": "dom."}],
        words=[{"sentence_index": 1, "token_order": 0, "quotation": "Haus", "lemma": "Haus", "selected": 1}],
    )
    restored = adapter.restore_session("20261221730001")
    assert restored is not None and restored["source_text"] == "Haus."


def test_option_a_audit_remediation_contracts_and_gate_guards(tmp_path: Path):
    """Option A audit remediation: C1, C-H3/H4/H6/H7, C-M9, A-CRIT1/2, A-H1/H2/H3, F7, F8."""
    import json

    import kardenwort_bundle_contracts as bc
    import kardenwort_tsv_contracts as tc
    from scripts import run_quality_gate as rqg
    from tests import conftest as tests_conftest
    from tests.live_asset_firewall import (
        LiveAssetPolicy,
        UnsafeTestStorageError,
        _check_command_for_provider_block,
        _extract_command_tokens,
        _is_loopback_or_wildcard,
        expect_firewall_violation,
        isolate_logging_env,
        validate_browser_launch_args,
    )

    # 1. C1: legacy_evidence rejects unknown role_alias, visible-header collision, unbound alias, forbidden keys
    headers = [
        "Quotation", "WordSource", "WordDestination", "SentenceSourceIndex",
        "SentenceSource", "Note", "TokenOrder",
    ]
    rows = [["Haus", "Haus", "dom", "1", "Das Haus.", "orig", "0"]]
    plan = tc.build_tsv_header_plan(headers)
    base_meta = {
        "version": 2,
        "session_zid": "20261222110001",
        "sentences": [{"sentence_index": 1, "sentence_source": "Das Haus.", "sentence_destination": "Dom."}],
        "rows": [{"ordinal": 0, "sentence_index": 1, "token_order": 0, "lemma": "Haus"}],
        "overview_available": True,
        "overview_selections": [],
    }
    bad_ev_items = [
        {"ordinal": 0, "key": "InjectedKey", "value": "x", "target": "WordDestination", "kind": "role_alias"},
        {"ordinal": 0, "key": "Note", "value": "spoof", "target": "Note", "kind": "conflict_alias"},
        {"ordinal": 0, "key": "Note", "value": "spoof", "target": "WordDestination", "kind": "role_alias"},
        {"ordinal": 0, "key": " Other ", "value": "x", "target": "MissingCol", "kind": "padded_header"},
        {"ordinal": 0, "key": "extra_fields", "value": "{}", "target": "WordDestination", "kind": "role_alias"},
    ]
    for ev in bad_ev_items:
        meta = dict(base_meta, legacy_evidence=[ev])
        comment = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(meta, separators=(',', ':'))}"
        with pytest.raises(tc.TsvContractError):
            tc.parse_and_validate_desk_tsv_metadata([comment], plan, rows, session_zid="20261222110001")

    # 2. C-H3/H4/H7: custom aliases, canonical header precedence, forbidden extra export block
    custom_plan = tc.build_tsv_header_plan(
        ["MyQuot", "WordSource", "MyDeck", "MyOx", "MyGoethe", "MySent", "MySipa", "MySaud"],
        role_fields={
            "quotation": "MyQuot",
            "deck": "MyDeck",
            "oxford": "MyOx",
            "goethe": "MyGoethe",
            "sentence": "MySent",
            "sentence_source_ipa": "MySipa",
            "sentence_source_audio": "MySaud",
        },
    )
    assert custom_plan.col("quotation") == 0 and custom_plan.col("deck") == 2
    assert custom_plan.col("classification_oxford") == 3 and custom_plan.col("classification_goethe") == 4
    assert custom_plan.col("sentence_source") == 5
    assert custom_plan.col("sentence_source_ipa") == 6 and custom_plan.col("sentence_source_audio") == 7

    base_plan = tc.build_tsv_header_plan(
        ["Quotation", "WordSource", "WordDestination", "SentenceSourceIndex", "SentenceSource", "TokenOrder"]
    )
    proj_pad = tc.classify_stored_extra_fields_for_restore(
        base_plan=base_plan,
        words=[{"lemma": "Haus"}],
        parsed_extras=[{" Note ": "padded", "note": "clean"}],
    )
    assert proj_pad.extra_headers == ("note",)
    assert proj_pad.projected_row_extras[0]["note"] == "clean"
    assert proj_pad.export_blocked_reason is None

    proj_forbid = tc.classify_stored_extra_fields_for_restore(
        base_plan=base_plan,
        words=[{"lemma": "Haus"}],
        parsed_extras=[{"command": "blocked-val"}],
    )
    assert proj_forbid.extra_headers == () and proj_forbid.export_blocked_reason is not None

    # 3. C-H6 / C-M9: header dedup and empty required [environment] fail-fast
    ws = tmp_path / "cfg_ws"
    ws.mkdir()
    mapping = ws / "anki-mapping.ini"
    mapping.write_text(
        "[fields]\nQuotation = 1\nWordSource = 2\n[desk_columns]\nQuotation = quotation\nDeck = deck\n",
        encoding="utf-8",
    )
    canon_headers = desk.resolve_canonical_anki_headers({"anki_mapping_file": mapping}, None)
    assert canon_headers.count("Quotation") == 1 and "Deck" in canon_headers

    empty_env_cfg = ws / "empty_env.ini"
    empty_env_cfg.write_text(
        "[environment]\nkardenwort_python =   \n[settings]\nanki_mapping_file = ./anki-mapping.ini\n",
        encoding="utf-8",
    )
    with pytest.raises(desk.ConfigError):
        desk.load_config(empty_env_cfg)

    # 4. A-CRIT1/2, A-H1/H2/H3: bundle contract hardening
    zid = "20261222110002"
    now_iso = "2026-12-22T00:00:00+00:00"
    existing_s = {1: {"session_zid": zid, "sentence_index": 1, "sentence_source": "Im Haus."}}
    existing_w = [
        {
            "id": 10, "session_zid": zid, "sentence_index": 1, "token_order": 0,
            "quotation": "im", "lemma": "in", "word_destination": "v",
        },
        {
            "id": 11, "session_zid": zid, "sentence_index": 1, "token_order": 0,
            "quotation": "im", "lemma": "dem", "word_destination": "art",
        },
    ]
    sparse_plan = bc.plan_session_bundle_persistence(
        existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
        existing_sentences_by_idx=existing_s,
        existing_words=existing_w,
        existing_overview_coords=set(),
        session={"zid": zid},
        sentences=None,
        words=[
            {"id": 10, "sentence_index": 1, "token_order": 0, "word_destination": "v2"},
            {"id": 11, "sentence_index": 1, "token_order": 0, "word_destination": "art2"},
        ],
        save_mode=bc.SAVE_MODE_SPARSE,
        insert_only=False,
        now_iso=now_iso,
    )
    assert sorted(w["id"] for w in sparse_plan.words_to_update) == [10, 11]

    # Reject NULL identity wipe, recursive extra_fields, partial clear, foreign owner, 1-char raw
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=existing_s,
            existing_words=existing_w,
            existing_overview_coords=set(),
            session={"zid": zid},
            sentences=None,
            words=[{"id": 10, "sentence_index": 1, "token_order": 0, "quotation": None}],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            now_iso=now_iso,
        )
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=existing_s,
            existing_words=existing_w,
            existing_overview_coords=set(),
            session={"zid": zid},
            sentences=[],
            words=None,
            save_mode=bc.SAVE_MODE_REPLACE,
            insert_only=False,
            now_iso=now_iso,
        )
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            existing_session=None,
            existing_sentences_by_idx={},
            existing_words=[],
            existing_overview_coords=set(),
            session={"zid": zid, "source_raw_text": "Im Haus."},
            sentences=[{"session_zid": "99999999999999", "sentence_index": 1, "sentence_source": "Im Haus."}],
            words=[],
            save_mode=bc.SAVE_MODE_REPLACE,
            insert_only=False,
            now_iso=now_iso,
        )
    with pytest.raises(bc.BundleContractError):
        bc._validate_source_raw_coherence("a", [{"sentence_source": "Das Haus."}], zid)
    bc._validate_source_raw_coherence(
        "Ja.\n---\nJa.",
        [{"sentence_source": "Ja."}, {"sentence_source": "Ja."}],
        zid,
    )

    # 5. F8: strict phase allowlist, forbidden inventory paths, strict int exitstatus
    assert rqg._check_skipped_or_passed_phase("t::x", ["skipped"], [], ["skipped"])[0] is not None
    assert rqg._check_skipped_or_passed_phase("t::x", ["skipped"], ["passed"], ["passed"])[0] is not None
    assert rqg._first_disallowed_outcome(("passed", "error")) == "error"
    for bad_inv_str in ("tests\\holdout\\x.py", "\\\\srv\\share\\x", "\\rooted\\x", "C:rel", "file:///x", "../x"):
        assert rqg._is_forbidden_inventory_string(bad_inv_str) is True, bad_inv_str

    rep_path = tmp_path / "bool_exit.json"
    rep_path.write_text(
        json.dumps({
            "schema_version": 1,
            "run_id": "r1",
            "mode": "execute",
            "finalized": True,
            "exitstatus": False,
            "collection_errors": [],
            "internal_errors": [],
            "selected": ["t::a"],
            "deselected": [],
            "phases": {"t::a": {"setup": ["passed"], "call": ["passed"], "teardown": ["passed"]}},
        }),
        encoding="utf-8",
    )
    ok_proc = rqg.StepOutcome("E1", True, 0.1, "1 passed in 0.10s", details="1 passed in 0.10s")
    assert rqg._verify_tier_execution_report(
        "E1", rep_path, "r1", ["t::a"], [], allow_skip=False, hint="h", elapsed=0.1, proc_outcome=ok_proc
    ).ok is False

    # 6. F7: loopback spoof, shell/attached -m bypasses, two-token browser args, case-insensitive SSLKEYLOGFILE
    assert _is_loopback_or_wildcard("127.evil.com") is False
    assert _is_loopback_or_wildcard("127.0.0.2") is True
    assert tests_conftest._is_loopback_host("127.evil.com") is False

    fake_policy = LiveAssetPolicy.from_repo(tmp_path)
    with expect_firewall_violation():
        for raw_exec, raw_args in (
            ("cmd.exe", ["cmd.exe", "/c", "curl https://example.com"]),
            ("sh", ["sh", "-c", "wget https://example.com"]),
            ("python.exe", ["python.exe", "-mdeep_translator"]),
            ("python.exe", ["python.exe", "-m", "kardenwort.server.spacy_server"]),
            ("python.exe", ["python.exe", "spacy_server.py"]),
        ):
            toks = _extract_command_tokens(raw_exec, raw_args, stop_at_dash_c=True)
            with pytest.raises(PermissionError):
                _check_command_for_provider_block("subprocess.Popen", toks, fake_policy)

    browser_flags = (
        "--log-file", "--user-data-dir", "--ssl-key-log-file",
        "--log-net-log", "--disk-cache-dir", "--crash-dumps-dir",
    )
    for flag in browser_flags:
        with pytest.raises(UnsafeTestStorageError):
            validate_browser_launch_args([flag, str(tmp_path / "debug.log")], fake_policy)

    clean_env, _ = isolate_logging_env(tmp_path / "logs", base_env={"sslkeylogfile": "C:/bad.log"})
    assert not any(k.upper() == "SSLKEYLOGFILE" for k in clean_env)


def test_step717_phase1_bundle_contracts_v2_evidence_and_desk_columns(tmp_path: Path):
    """Step 7.17 Phase 1: sparse clears, strict study fields, contraction avail, raw coherence, v2 evidence, aliases."""
    import json

    import kardenwort_bundle_contracts as bc
    import kardenwort_tsv_contracts as tc

    zid = "20261223091001"
    now_iso = "2026-12-23T09:00:00+00:00"
    ex_sents = {1: {"session_zid": zid, "sentence_index": 1, "sentence_source": "Im Haus."}}
    ex_words = [
        {
            "id": 10, "session_zid": zid, "sentence_index": 1, "token_order": 0,
            "quotation": "im", "lemma": "in", "word_destination": "v",
            "selected": 1, "leitner_box": 4,
        },
        {
            "id": 11, "session_zid": zid, "sentence_index": 1, "token_order": 0,
            "quotation": "im", "lemma": "dem", "word_destination": "art",
            "selected": 0, "leitner_box": 2,
        },
    ]

    # 1. Task 1.1a: sparse changed-sentence words enforce uniqueness & shared-quotation consistency
    with pytest.raises(bc.BundleContractError) as dup_exc:
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords=set(),
            session={"zid": zid, "source_raw_text": "Am Haus."},
            sentences=[{"sentence_index": 1, "sentence_source": "Am Haus."}],
            words=[
                {"id": 10, "sentence_index": 1, "token_order": 0, "quotation": "am", "lemma": "in"},
                {"sentence_index": 1, "token_order": 0, "quotation": "am", "lemma": "in"},
            ],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            now_iso=now_iso,
        )
    assert dup_exc.value.error_code == "INVALID_STATE"

    with pytest.raises(bc.BundleContractError) as quot_exc:
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords=set(),
            session={"zid": zid, "source_raw_text": "Am Haus."},
            sentences=[{"sentence_index": 1, "sentence_source": "Am Haus."}],
            words=[
                {"sentence_index": 1, "token_order": 0, "quotation": "q1", "lemma": "an"},
                {"sentence_index": 1, "token_order": 0, "quotation": "q2", "lemma": "dem"},
            ],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            now_iso=now_iso,
        )
    assert quot_exc.value.error_code == "INVALID_STATE"

    # 2. Task 1.1b: strict selected and leitner_box parsers reject malformed non-null values
    for valid_sel, expected_sel in (
        (0, 0), (1, 1), (False, 0), (True, 1), ("0", 0), ("1", 1), ("false", 0), ("TRUE", 1),
    ):
        assert bc.parse_strict_selected(valid_sel, session_zid=zid) == expected_sel
    for bad_sel in ("maybe", "", "2", 2, -1, 1.5, [], {}):
        with pytest.raises(bc.BundleContractError) as sel_exc:
            bc.parse_strict_selected(bad_sel, session_zid=zid)
        assert sel_exc.value.error_code == "INVALID_STATE", bad_sel

    for valid_box, expected_box in ((1, 1), (5, 5), ("3", 3), (" 7 ", 7)):
        assert bc.parse_strict_leitner_box(valid_box, session_zid=zid) == expected_box
    for bad_box in ("bad", "", 0, -5, "-5", True, False, 1.5, "9" * 30):
        with pytest.raises(bc.BundleContractError) as box_exc:
            bc.parse_strict_leitner_box(bad_box, session_zid=zid)
        assert box_exc.value.error_code == "INVALID_STATE", bad_box

    # Sparse new-word insert rejects explicit None for selected/leitner_box
    with pytest.raises(bc.BundleContractError):
        bc.plan_session_bundle_persistence(
            existing_session={"zid": zid, "source_raw_text": "Im Haus.", "text_mode": "single"},
            existing_sentences_by_idx=ex_sents,
            existing_words=ex_words,
            existing_overview_coords=set(),
            session={"zid": zid},
            sentences=None,
            words=[{"sentence_index": 1, "token_order": 1, "quotation": "Haus", "lemma": "Haus", "selected": None}],
            save_mode=bc.SAVE_MODE_SPARSE,
            insert_only=False,
            now_iso=now_iso,
        )

    # 3. Task 1.2a: contraction blank-lemma ambiguity evaluated before consumed_ids shrinking
    with pytest.raises(bc.BundleContractError) as shrink_exc:
        bc.plan_sparse_word_merges(
            ex_words,
            [
                {"word_id": 10, "sentence_index": 1, "token_order": 0, "word_destination": "v2"},
                {"sentence_index": 1, "token_order": 0, "word_destination": "hijack"},
            ],
            session_zid=zid,
        )
    assert shrink_exc.value.error_code == "INVALID_STATE"

    ok_updates, ok_inserts = bc.plan_sparse_word_merges(
        ex_words,
        [
            {"word_id": 10, "sentence_index": 1, "token_order": 0, "word_destination": "v2"},
            {"sentence_index": 1, "token_order": 0, "lemma": "dem", "word_destination": "art2"},
        ],
        session_zid=zid,
    )
    assert sorted(u["id"] for u in ok_updates) == [10, 11] and ok_inserts == []

    # 4. Task 1.2d: suffix-repeated multi-sentence source_raw_text passes coherence
    assert bc._is_multi_raw_coherent(
        "He said hello.\nHello.",
        [{"sentence_index": 1, "sentence_source": "He said hello"}, {"sentence_index": 2, "sentence_source": "Hello"}],
    ) is True
    assert bc._is_multi_raw_coherent(
        "Alpha beta.\nGamma delta.",
        [
            {"sentence_index": 0, "sentence_source": "Alpha beta. Gamma delta."},
            {"sentence_index": 1, "sentence_source": "Alpha beta."},
            {"sentence_index": 2, "sentence_source": "Gamma delta."},
        ],
    ) is True
    assert bc._is_multi_raw_coherent(
        "Totally unrelated.",
        [{"sentence_index": 1, "sentence_source": "He said hello"}, {"sentence_index": 2, "sentence_source": "Hello"}],
    ) is False

    # 5. Task 1.3a-c: strict v2 legacy_evidence rejects empty-cell conflict_alias, bad case, unbound role_alias
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource",
        "Quotation", "WordSource", "WordDestination", "Note",
    ]
    rows = [
        ["0", "1", "Das Haus.", "Haus", "Haus", "dom", ""],
        ["1", "1", "Das Haus.", "das", "der", "art", "orig"],
    ]
    plan = tc.build_tsv_header_plan(headers)
    rm = [
        {
            "ordinal": 0, "sentence_index": 1, "token_order": 0,
            "quotation": "Haus", "lemma": "Haus",
            "row_sha256": tc.compute_tsv_row_sha256(rows[0], header_count=len(headers)),
            "word_provenance": None,
        },
        {
            "ordinal": 1, "sentence_index": 1, "token_order": 1,
            "quotation": "das", "lemma": "der",
            "row_sha256": tc.compute_tsv_row_sha256(rows[1], header_count=len(headers)),
            "word_provenance": None,
        },
    ]

    def _v2_with_ev(ev_list: list[dict]) -> str:
        env = {
            "version": 2,
            "headers_sha256": tc.compute_tsv_headers_sha256(plan.clean_headers),
            "row_count": len(rows),
            "session": {
                "slug": "ev-check", "source_language": "de", "target_language": "ru",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            "sentences": [{
                "sentence_index": 1, "sentence_source": "Das Haus.",
                "sentence_destination": None, "sentence_destination2": None,
                "sentence_source_ipa": None, "sentence_source_audio": None,
                "text_provenance": None,
            }],
            "rows": rm,
            "overview_selections": [],
            "legacy_evidence": ev_list,
        }
        return f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env, ensure_ascii=True, separators=(',', ':'))}"

    invalid_evs = [
        ("conflict-padded-target", {
            "ordinal": 0, "key": "NOTE", "value": "INJECTED",
            "target": "  note  ", "kind": "conflict_alias", "row_sha256": rm[0]["row_sha256"],
        }),
        ("conflict-empty-visible-cell", {
            "ordinal": 0, "key": "NOTE", "value": "INJECTED",
            "target": "Note", "kind": "conflict_alias", "row_sha256": rm[0]["row_sha256"],
        }),
        ("conflict-wrong-header-case", {
            "ordinal": 1, "key": "NOTE", "value": "alt",
            "target": "note", "kind": "conflict_alias", "row_sha256": rm[1]["row_sha256"],
        }),
        ("padded-wrong-header-case", {
            "ordinal": 1, "key": " note ", "value": "orig",
            "target": "note", "kind": "padded_header", "row_sha256": rm[1]["row_sha256"],
        }),
        ("role-alias-bogus-target", {
            "ordinal": 0, "key": "lemma", "value": "x",
            "target": "ARBITRARY_BOGUS_TARGET", "kind": "role_alias", "row_sha256": rm[0]["row_sha256"],
        }),
        ("role-alias-wrong-role-target", {
            "ordinal": 0, "key": "lemma", "value": "x",
            "target": "WordDestination", "kind": "role_alias", "row_sha256": rm[0]["row_sha256"],
        }),
    ]
    for label, ev in invalid_evs:
        with pytest.raises(tc.TsvContractError) as ev_exc:
            tc.parse_and_validate_desk_tsv_metadata([_v2_with_ev([ev])], plan, rows, session_zid=zid)
        assert ev_exc.value.error_code == "INVALID_PAYLOAD", label

    valid_parsed = tc.parse_and_validate_desk_tsv_metadata(
        [_v2_with_ev([
            {
                "ordinal": 0, "key": "lemma", "value": "old",
                "target": "lemma", "kind": "role_alias", "row_sha256": rm[0]["row_sha256"],
            },
            {
                "ordinal": 1, "key": "NOTE", "value": "alt",
                "target": "Note", "kind": "conflict_alias", "row_sha256": rm[1]["row_sha256"],
            },
        ])],
        plan,
        rows,
        session_zid=zid,
    )
    assert valid_parsed is not None and len(valid_parsed["legacy_evidence"]) == 2

    # 6. Task 1.3d: _register_unmapped_extra_header prioritizes unpadded keys without bogus padded_header
    base_plan = tc.build_tsv_header_plan(
        ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "WordDestination"]
    )
    proj = tc.classify_stored_extra_fields_for_restore(
        base_plan=base_plan,
        words=[{"lemma": "Haus"}],
        parsed_extras=[{" Note ": "", "note": "important"}],
    )
    assert proj.extra_headers == ("note",)
    assert proj.projected_row_extras[0]["note"] == "important"
    assert all(ev["kind"] != "padded_header" for ev in proj.legacy_evidence)
    assert [(ev["key"], ev["target"], ev["kind"]) for ev in proj.legacy_evidence] == [
        (" Note ", "note", "conflict_alias")
    ]

    # 7. Task 1.3e-f: _ROLE_KEY_ALIASES, _validate_mapping_desk_columns, LHS synonym collision in desk_columns
    assert tc._ROLE_KEY_ALIASES["provenance"] == "word_provenance"
    assert tc._ROLE_KEY_ALIASES["sentence_provenance"] == "text_provenance"
    for dup_map in (
        {"ColA": "provenance", "ColB": "word_provenance"},
        {"ColA": "sentence_provenance", "ColB": "text_provenance"},
        {"ColA": "oxford", "ColB": "classification_oxford"},
    ):
        with pytest.raises(tc.TsvContractError) as map_exc:
            tc._validate_mapping_desk_columns(dup_map)
        assert map_exc.value.error_code == "INVALID_STATE", dup_map

    mapping_path = tmp_path / "alias_collision.ini"
    mapping_path.write_text(
        "[fields]\nQuotation = 1\nWordSource = 2\n[desk_columns]\nLemma = custom_role\nDeck = deck\n",
        encoding="utf-8",
    )
    resolved_headers = desk.resolve_canonical_anki_headers({"anki_mapping_file": mapping_path}, None)
    assert "WordSource" in resolved_headers and "Lemma" not in resolved_headers and "Deck" in resolved_headers
    tc.build_tsv_header_plan(resolved_headers)


def test_step717_phase3_firewall_containment_gate_sanitization_and_manifests(tmp_path: Path):
    """Step 7.17 Phase 3: firewall containment, extra_policies, audio signature, gate sanitization, E0 pins."""
    import inspect
    import os

    from scripts import run_quality_gate as rqg
    from tests.e2e import test_ui_pairwise_matrix as pairwise_mod
    from tests.live_asset_firewall import (
        FirewallViolationError,
        LiveAssetPolicy,
        _check_command_for_provider_block,
        _check_event_against_policy,
        _extract_command_tokens,
        checked_firewall_lifetime,
        expect_firewall_violation,
    )

    # 1. Task 3.1a: provider containment covers kardenwort_python, deep_translator_python, and kardenwort.py
    ext_root = tmp_path / "external_providers"
    kw_py = ext_root / "venv" / "Scripts" / "python.exe"
    dt_py = ext_root / "dt-venv" / "Scripts" / "python.exe"
    kw_ws = ext_root / "kardenwort-ws"
    kw_py.parent.mkdir(parents=True, exist_ok=True)
    kw_py.write_text("", encoding="utf-8")
    dt_py.parent.mkdir(parents=True, exist_ok=True)
    dt_py.write_text("", encoding="utf-8")
    kw_core_py = kw_ws / "src" / "kardenwort" / "core" / "kardenwort.py"
    kw_core_py.parent.mkdir(parents=True, exist_ok=True)
    kw_core_py.write_text("", encoding="utf-8")

    fake_repo = tmp_path / "fake_repo"
    fake_repo.mkdir()
    (fake_repo / "config.ini").write_text(
        f"[environment]\nkardenwort_python = {kw_py}\n"
        f"deep_translator_python = {dt_py}\n"
        f"kardenwort_workspace = {kw_ws}\n"
        "[services]\nspacy_server_url = http://127.0.0.1:5001\n",
        encoding="utf-8",
    )
    fake_policy = LiveAssetPolicy.from_repo(fake_repo)
    assert os.path.normcase(os.path.realpath(kw_py)) in fake_policy.blocked_provider_paths
    assert os.path.normcase(os.path.realpath(dt_py)) in fake_policy.blocked_provider_paths
    assert os.path.normcase(os.path.realpath(kw_core_py)) in fake_policy.blocked_provider_paths

    # 2. Task 3.1b-c: blocked modules, combined/isolation flags, shell variants, PowerShell, python -c chains
    blocked_invocations = (
        ("python.exe", ["python.exe", "-m", "kardenwort.core.kardenwort"]),
        ("python.exe", ["python.exe", "-m", "kardenwort.core.kardenwort.cli"]),
        (str(kw_py), [str(kw_py), "harmless.py"]),
        (str(kw_py), [str(kw_py), "-m", "kardenwort.core.kardenwort"]),
        (str(kw_py), [str(kw_py), "-m", "kardenwort.core.kardenwort", "--structured-output"]),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:5001",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "https://example.com",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--output-file", "leak.tsv",
                "--spacy-server-url", "http://127.0.0.1:59999",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-I", "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
            ],
        ),
        (
            str(dt_py),
            [
                str(dt_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
            ],
        ),
        (
            "cmd.exe",
            [
                "cmd.exe", "/c",
                "python -m kardenwort.core.kardenwort --structured-output --spacy-server-url http://127.0.0.1:59999",
            ],
        ),
        ("python.exe", ["python.exe", "kardenwort.py"]),
        ("python.exe", ["python.exe", str(kw_core_py)]),
        ("python.exe", ["python.exe", "-um", "kardenwort.server.spacy_server"]),
        ("python.exe", ["python.exe", "-Bm", "deep_translator"]),
        ("python.exe", ["python.exe", "-umdeep_translator"]),
        ("python.exe", ["python.exe", "-Im", "anything"]),
        ("python.exe", ["python.exe", "-I", "script.py"]),
        ("python.exe", ["python.exe", "-E", "script.py"]),
        ("python.exe", ["python.exe", "-S", "script.py"]),
        ("python.exe", ["python.exe", "-uI", "-c", "pass"]),
        ("python.exe", ["python.exe", "-BS", "script.py"]),
        ("py.exe", ["py.exe", "-3", "-um", "kardenwort.core.kardenwort"]),
        ("python.exe", ["python.exe", "-W", "ignore", "-m", "kardenwort.core.kardenwort"]),
        ("python.exe", ["spoofed_argv0", "-um", "deep_translator"]),
        ("cmd.exe", ["cmd.exe", "/ccurl", "https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/kcurl https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", "(curl https://example.com)"]),
        ("cmd.exe", ["cmd.exe", "/c", "@curl https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", "cu^rl https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", 'cmd /c "cu^rl https://example.com"']),
        ("cmd.exe", ["cmd.exe", "/c", "cmd /c cmd /c cmd /c cmd /c cmd /c cmd /c echo hi"]),
        ("sh", ["sh", "-c", "'curl' https://example.com"]),
        ("sh", ["sh", "-ccurl https://example.com"]),
        ("bash", ["bash", "-lc", "wget https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", 'python -c "pass" && curl https://example.com']),
        ("sh", ["sh", "-c", "python -c 'pass' && curl https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-EncodedCommand", "ZQBjAGgAbwAgADEA"]),
        ("powershell.exe", ["powershell.exe", "-e", "ZQBjAGgAbwAgADEA"]),
        ("pwsh", ["pwsh", "-enc", "ZQBjAGgAbwAgADEA"]),
        ("powershell.exe", ["powershell.exe", "-ec", "ZQBjAGgAbwAgADEA"]),
        ("powershell.exe", ["powershell.exe", "-Command", "Invoke-WebRequest https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-Command", "iwr https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-Command", "Invoke-RestMethod https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-Command", "irm https://example.com"]),
        ("powershell.exe", ["powershell.exe", "-Command", "(New-Object System.Net.WebClient).DownloadString('x')"]),
        ("powershell.exe", ["powershell.exe", "-Command", "[System.Net.Http.HttpClient]::new()"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "In`voke-WebRequest https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", 'powershell -Command "Invoke-WebRequest https://example.com"']),
        # Task 4.4 audit regression controls: H1, H2, M1
        (
            "powershell.exe",
            ["powershell.exe", "-NoProfile", "-Command", "Invoke-WebRequest https://example.com", "-UseBasicParsing"],
        ),
        (
            "powershell.exe",
            ["powershell.exe", "-NoProfile", "Invoke-WebRequest https://example.com", "-UseBasicParsing"],
        ),
        (
            "powershell.exe",
            ["powershell.exe", "-Version", "5.1", "-Command", "Invoke-WebRequest https://example.com"],
        ),
        (
            "powershell.exe",
            ["powershell.exe", "-NoProfile", "-Command", "curl.exe https://example.com", "-s"],
        ),
        (
            "powershell.exe",
            [
                "powershell.exe", "-NoProfile", "-Command",
                "python.exe -m kardenwort.server.spacy_server --url http://127.0.0.1:8081", ";", "exit 0",
            ],
        ),
        (
            "cmd.exe",
            ["cmd.exe", "/c", "powershell", "-Command", "Invoke-WebRequest https://example.com", "-UseBasicParsing"],
        ),
        ("cmd.exe", ["cmd.exe", "/c", '""curl" "https://example.com""']),
        ("cmd.exe", ["cmd.exe", "/c", '"curl"', "https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", "curl.exe,https://example.com"]),
        ("cmd.exe", ["cmd.exe", "/c", "curl.exe=https://example.com"]),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999", "--serve",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999", "--output-fil", "evil.tsv",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
                "--spacy-server-ur", "http://127.0.0.1:5001",
            ],
        ),
        # Task 4.4 Round 2 regression controls: R2-1, R2-2, R2-3
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", "&{iwr https://example.com}"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", "&{curl.exe https://example.com}"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", ".{iwr https://example.com}"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", "1|%{iwr https://example.com}"]),
        ("powershell.exe", ["powershell.exe", "-NoProfile", "-Command", "&{I`wr https://example.com}"]),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999", "--o", "evil.tsv",
            ],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
                "--sp", "http://127.0.0.1:5001",
            ],
        ),
    )
    with expect_firewall_violation():
        for raw_exec, raw_args in blocked_invocations:
            toks = _extract_command_tokens(raw_exec, raw_args, stop_at_dash_c=True)
            with pytest.raises(PermissionError), expect_firewall_violation():
                _check_command_for_provider_block("subprocess.Popen", toks, fake_policy)

        # os.exec audit event hook
        with pytest.raises(PermissionError):
            _check_event_against_policy(
                "os.exec",
                ("curl.exe", ["curl.exe", "https://example.com"], {}),
                fake_policy,
            )
        # os.system cmd caret/chaining/outer-quote/delimiter forms on Windows
        for bad_os_cmd in (
            "cu^rl https://example.com",
            "python -c 'pass' && curl https://example.com",
            '""curl.exe" "https://example.com""',
            "curl.exe,https://example.com",
            "curl.exe=https://example.com",
            'powershell -Command "Invoke-WebRequest https://example.com" -UseBasicParsing',
            '" "curl.exe" "https://example.com" "',
            '"echo 1 & "curl.exe" https://example.com "',
        ):
            with pytest.raises(PermissionError):
                _check_event_against_policy("os.system", (bad_os_cmd,), fake_policy)

    # Zero false positives on legitimate offline commands
    allowed_invocations = (
        ("python.exe", ["python.exe", "-u", "-c", "print('curl spacy_server.py')"]),
        ("python.exe", ["python.exe", "-B", "-m", "pytest", "-k", "irm"]),
        ("python.exe", ["python.exe", "-u", "helper.py", "-I", "-E", "-S"]),
        ("node", ["node", "-e", "console.log('ok')"]),
        (
            "powershell",
            ["powershell", "-NoProfile", "-InputFormat", "None", "-ExecutionPolicy", "Bypass", "-File", "a.ps1"],
        ),
        (
            str(kw_py),
            [
                str(kw_py), "-m", "kardenwort.core.kardenwort",
                "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
            ],
        ),
    )
    for raw_exec, raw_args in allowed_invocations:
        toks = _extract_command_tokens(raw_exec, raw_args, stop_at_dash_c=True)
        _check_command_for_provider_block("subprocess.Popen", toks, fake_policy)

    # 3. Task 3.1d: checked_firewall_lifetime enforces extra_policies (stand-in root) in parent process
    standin_repo = tmp_path / "standin_repo"
    standin_repo.mkdir()
    (standin_repo / "debug.log").write_text("standin\n", encoding="utf-8")
    standin_policy = LiveAssetPolicy.from_repo(standin_repo)
    with pytest.raises(FirewallViolationError) as fw_exc:
        with checked_firewall_lifetime(fake_repo, policy=fake_policy, extra_policies=(standin_policy,)):
            with pytest.raises(PermissionError):
                (standin_repo / "debug.log").open("a", encoding="utf-8")
    assert fw_exc.value.total_count == 1
    assert "debug.log" in fw_exc.value.violations[0]

    repo_root = Path(__file__).resolve().parents[2]
    assert "extra_policies=policies[1:]" in (repo_root / "profiling" / "run_goldens.py").read_text(encoding="utf-8")
    assert "extra_policies=policies[1:]" in (
        repo_root / "scripts" / "benchmark_release_interactions.py"
    ).read_text(encoding="utf-8")

    # 4. Task 3.2: pairwise audio observer does not accept expected audio_mode / case
    assert "audio_mode" not in inspect.signature(pairwise_mod._observe_audio_dispatch).parameters
    assert "case" not in inspect.signature(pairwise_mod._observe_interaction_case).parameters

    # 5. Task 3.3: hardened inventory sanitization & case-insensitive subprocess env scrubbing
    for disguised in (
        " C:/secret/test.py",
        "  /etc/passwd",
        " \\\\srv\\share\\x",
        "tests/unit/test_a.py::test_x[C:\\Users\\foo]",
        "tests/unit/test_a.py::test_x[D:/secret]",
        "tests/unit/test_a.py::test_x[\\\\srv\\share\\x]",
        "tests/unit/..",
        "tests\\unit\\..",
        "..",
        "tests/unit/test_a.py::test_x[foo/..]",
        "tests/unit/test_a.py::test_x[..]",
        "tests/unit/test_a.py::test_x[/etc/passwd]",
    ):
        assert rqg._is_forbidden_inventory_string(disguised) is True, disguised

    for safe_id in (
        "tests/unit/test_grammar_and_validation.py::test_x[Wait...-False-False]",
        'tests/unit/test_grammar_and_validation.py::test_x[{"text":"Line 1\\\\nLine 2","ok":true}]',
        "tests/unit/test_grammar_and_validation.py::test_x[[Error: provider timeout]-False-True]",
    ):
        assert rqg._is_forbidden_inventory_string(safe_id) is False, safe_id

    base_inv = {
        "schema_version": 1,
        "reviewed_revision": "bc0d048",
        "total_collected": 1,
        "populations": {"E1": ["tests/unit/test_a.py::test_ok"]},
        "deselected_by_tier": {"E1": []},
        "item_markers": {"tests/unit/test_a.py::test_ok": ["unit"]},
    }
    rqg._validate_inventory_no_private_paths(base_inv)
    for bad_rev in ("", "   ", None, "holdout-rev", " C:/secret/rev", "../vault", "tests/unit/.."):
        with pytest.raises(ValueError):
            rqg._validate_inventory_no_private_paths({**base_inv, "reviewed_revision": bad_rev})
    with pytest.raises(ValueError):
        rqg._validate_inventory_no_private_paths({**base_inv, "extra_note": "C:/private/path"})

    scrubbed = rqg._build_subprocess_env(
        {
            "sslkeylogfile": "C:/leak.log",
            "kardenwort_allow_live_e6": "1",
            "kardenwort_run_live_e6": "1",
            "pytest_addopts": "-k only_one",
            "PATH": os.environ.get("PATH", ""),
        },
        log_dir=tmp_path / "gate_logs",
        strip_pytest_addopts=True,
        clear_live_e6=True,
    )
    upper_keys = {k.upper() for k in scrubbed}
    assert "SSLKEYLOGFILE" not in upper_keys
    assert "KARDENWORT_ALLOW_LIVE_E6" not in upper_keys
    assert "KARDENWORT_RUN_LIVE_E6" not in upper_keys
    assert "PYTEST_ADDOPTS" not in upper_keys
    assert rqg._validate_caller_pytest_env({"pytest_addopts": "-k x"}) is not None

    # 6. Task 3.4: requirements.in & requirements.txt pin E0 dependencies for Python 3.13
    req_in = (repo_root / "requirements.in").read_text(encoding="utf-8")
    req_txt = (repo_root / "requirements.txt").read_text(encoding="utf-8")
    assert "jsonschema==" in req_in and "flake8==" in req_in
    assert "Python 3.13" in req_txt
    for pkg in (
        "jsonschema==",
        "flake8==",
        "attrs==",
        "jsonschema-specifications==",
        "referencing==",
        "rpds-py==",
        "mccabe==",
        "pycodestyle==",
        "pyflakes==",
    ):
        assert pkg in req_txt, pkg


class _FirewallBypassSentinelError(RuntimeError):
    """Raised by the post-firewall audit sentinel if a blocked subprocess/os.system call was allowed."""


_LIVE_HOOK_SENTINEL_INSTALLED = False
_LIVE_HOOK_SENTINEL_LOCAL = None


def _ensure_live_hook_sentinel() -> object:
    import sys
    import threading

    global _LIVE_HOOK_SENTINEL_INSTALLED, _LIVE_HOOK_SENTINEL_LOCAL
    if _LIVE_HOOK_SENTINEL_LOCAL is None:
        _LIVE_HOOK_SENTINEL_LOCAL = threading.local()
    if not _LIVE_HOOK_SENTINEL_INSTALLED:
        def _sentinel_hook(event: str, args: tuple) -> None:
            if getattr(_LIVE_HOOK_SENTINEL_LOCAL, "active", False) and event in (
                "subprocess.Popen",
                "os.system",
                "os.spawn",
                "os.exec",
            ):
                raise _FirewallBypassSentinelError(f"FIREWALL_ALLOWED: {event} {args[:2]!r}")

        sys.addaudithook(_sentinel_hook)
        _LIVE_HOOK_SENTINEL_INSTALLED = True
    return _LIVE_HOOK_SENTINEL_LOCAL


def test_step718_v2_legacy_evidence_role_aliases_and_inventory_delimiters(tmp_path: Path):
    """Step 7.18 Task 1.1: v2 conflict_alias explicit_extra_keys, padded_header parity, word_destination, drive RE."""
    import json

    import kardenwort_tsv_contracts as tc
    from scripts import run_quality_gate as rqg

    zid = "20261223150001"
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource",
        "Quotation", "WordSource", "WordDestination", "Note",
    ]
    rows = [
        ["0", "1", "Das Haus.", "Haus", "Haus", "dom", ""],
        ["1", "1", "Das Haus.", "das", "der", "art", "orig"],
    ]
    plan = tc.build_tsv_header_plan(headers)

    def _build_env(explicit_row0: list[str] | None, ev_list: list[dict]) -> str:
        r0: dict = {
            "ordinal": 0, "sentence_index": 1, "token_order": 0,
            "quotation": "Haus", "lemma": "Haus",
            "row_sha256": tc.compute_tsv_row_sha256(rows[0], header_count=len(headers)),
            "word_provenance": None,
        }
        if explicit_row0 is not None:
            r0["explicit_extra_keys"] = explicit_row0
        r1 = {
            "ordinal": 1, "sentence_index": 1, "token_order": 1,
            "quotation": "das", "lemma": "der",
            "row_sha256": tc.compute_tsv_row_sha256(rows[1], header_count=len(headers)),
            "word_provenance": None,
        }
        env = {
            "version": 2,
            "headers_sha256": tc.compute_tsv_headers_sha256(plan.clean_headers),
            "row_count": len(rows),
            "session": {
                "slug": "step718-ev", "source_language": "de", "target_language": "ru",
                "text_mode": "single", "source_raw_text": "Das Haus.",
            },
            "sentences": [{
                "sentence_index": 1, "sentence_source": "Das Haus.",
                "sentence_destination": None, "sentence_destination2": None,
                "sentence_source_ipa": None, "sentence_source_audio": None,
                "text_provenance": None,
            }],
            "rows": [r0, r1],
            "overview_selections": [],
            "legacy_evidence": ev_list,
        }
        return f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env, ensure_ascii=True, separators=(',', ':'))}"

    row0_sha = tc.compute_tsv_row_sha256(rows[0], header_count=len(headers))
    row1_sha = tc.compute_tsv_row_sha256(rows[1], header_count=len(headers))

    # 1. Legitimate empty canonical cell with explicit_extra_keys accepts conflict_alias
    ok_ev = [{
        "ordinal": 0, "key": " Note ", "value": "important",
        "target": "Note", "kind": "conflict_alias", "row_sha256": row0_sha,
    }]
    parsed_ok = tc.parse_and_validate_desk_tsv_metadata([_build_env(["Note"], ok_ev)], plan, rows, session_zid=zid)
    assert parsed_ok is not None and len(parsed_ok["legacy_evidence"]) == 1

    # 2. Forged conflict_alias on empty cell WITHOUT explicit_extra_keys is rejected
    with pytest.raises(tc.TsvContractError) as forged_ca_exc:
        tc.parse_and_validate_desk_tsv_metadata([_build_env(None, ok_ev)], plan, rows, session_zid=zid)
    assert forged_ca_exc.value.error_code == "INVALID_PAYLOAD"

    # 3. Forged padded_header whose value disagrees with visible cell is rejected (both non-empty and empty cells)
    for label, ev in (
        ("padded-tampered-nonempty", {
            "ordinal": 1, "key": " Note ", "value": "TAMPERED",
            "target": "Note", "kind": "padded_header", "row_sha256": row1_sha,
        }),
        ("padded-tampered-empty", {
            "ordinal": 0, "key": " Note ", "value": "TAMPERED",
            "target": "Note", "kind": "padded_header", "row_sha256": row0_sha,
        }),
    ):
        with pytest.raises(tc.TsvContractError) as forged_ph_exc:
            tc.parse_and_validate_desk_tsv_metadata([_build_env(["Note"], [ev])], plan, rows, session_zid=zid)
        assert forged_ph_exc.value.error_code == "INVALID_PAYLOAD", label

    # Matching padded_header value passes
    ok_ph = [{
        "ordinal": 1, "key": " Note ", "value": "orig",
        "target": "Note", "kind": "padded_header", "row_sha256": row1_sha,
    }]
    parsed_ph = tc.parse_and_validate_desk_tsv_metadata([_build_env(None, ok_ph)], plan, rows, session_zid=zid)
    assert parsed_ph is not None and len(parsed_ph["legacy_evidence"]) == 1

    # 4. word_destination role-alias canonicalization and deduplication
    assert tc._ROLE_KEY_ALIASES.get("word_destination") == "word_translation"
    with pytest.raises(tc.TsvContractError) as dup_wd_exc:
        tc._validate_mapping_desk_columns({"ColA": "word_translation", "ColB": "word_destination"})
    assert dup_wd_exc.value.error_code == "INVALID_STATE"

    mp_dup = tmp_path / "wd_dup.ini"
    mp_dup.write_text(
        "[fields]\nQuotation = 1\nWordSource = 2\nWordDestination = 3\n"
        "[desk_columns]\nCustomTrans = word_destination\n",
        encoding="utf-8",
    )
    resolved_dup = desk.resolve_canonical_anki_headers({"anki_mapping_file": mp_dup}, None)
    assert "WordDestination" in resolved_dup and "CustomTrans" not in resolved_dup

    plan_wd = tc.build_tsv_header_plan(
        ["TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation", "WordSource", "CustomTrans"],
        role_fields={"word_destination": "CustomTrans"},
    )
    assert plan_wd.col("word_translation") == 5

    # 5. Colon, slash, and underscore embedded-drive, UNC, and POSIX-abs delimiters in quality-gate inventory sanitizer
    for disguised in (
        "tests/unit/test_a.py::test_x[foo:C:\\Users\\foo]",
        "tests/unit/test_a.py::test_x[foo/C:/Users/foo]",
        "tests/unit/test_a.py::test_x[foo:d:/secret]",
        "tests/unit/test_a.py::test_x[foo/Z:\\bar]",
        "tests/unit/test_a.py::test_x[foo_C:\\Users\\foo]",
        "tests/unit/test_a.py::test_x[foo:\\\\server\\share]",
        "tests/unit/test_a.py::test_x[foo/\\\\server\\share\\file]",
        "tests/unit/test_a.py::test_x[foo:/etc/passwd]",
        "tests/unit/test_a.py::test_x[foo:/var/log]",
    ):
        assert rqg._is_forbidden_inventory_string(disguised) is True, disguised
        with pytest.raises(ValueError):
            rqg._validate_inventory_no_private_paths({
                "schema_version": 1,
                "reviewed_revision": "22c6a12",
                "total_collected": 1,
                "populations": {"E1": [disguised]},
                "deselected_by_tier": {"E1": []},
                "item_markers": {disguised: ["unit"]},
            })

    for safe_id in (
        "tests/unit/test_a.py::test_x[foo:bar]",
        "tests/unit/test_a.py::test_x[a1:b/c]",
        "tests/unit/test_a.py::test_x[http://127.0.0.1:8080/api]",
    ):
        assert rqg._is_forbidden_inventory_string(safe_id) is False, safe_id

    # Zero false positives across live reviewed inventory entries
    repo_root = Path(__file__).resolve().parents[2]
    live_inv = json.loads((repo_root / "scripts" / "quality_gate_inventory.json").read_text(encoding="utf-8"))
    rqg._validate_inventory_no_private_paths(live_inv)


def test_step718_live_audit_hook_windows_subprocess_containment(tmp_path: Path):
    """Step 7.18 Task 1.1: Real subprocess.Popen and os.system calls intercepted at live sys.addaudithook."""
    import os
    import subprocess
    import sys

    from tests.live_asset_firewall import (
        LiveAssetPolicy,
        expect_firewall_violation,
        temporary_firewall_policy,
    )

    fake_repo = tmp_path / "live_hook_repo"
    fake_repo.mkdir()
    (fake_repo / "config.ini").write_text(
        "[services]\nspacy_server_url = http://127.0.0.1:5001\n",
        encoding="utf-8",
    )
    fake_policy = LiveAssetPolicy.from_repo(fake_repo)
    comspec = os.environ.get("COMSPEC", "cmd.exe")
    spaced_dir = tmp_path / "dir with spaces"
    spaced_dir.mkdir()
    win_provider_path = str(tmp_path / "translate_google.py")
    win_spaced_provider_path = str(spaced_dir / "translate_google.py")

    blocked_calls = [
        # Windows non-shell CreateProcessW list2cmdline backslash/quote/UNC/spoofed-argv0 controls
        ("win-nonshell-backslash-provider-path", lambda: subprocess.Popen(
            [sys.executable, win_provider_path, "--source", "de"]
        )),
        ("win-nonshell-spaced-backslash-provider-path", lambda: subprocess.Popen(
            [sys.executable, win_spaced_provider_path]
        )),
        ("win-nonshell-apostrophe-before-provider-path", lambda: subprocess.Popen(
            [sys.executable, "script.py", "--text", "don't", win_provider_path]
        )),
        ("win-nonshell-unc-provider-path", lambda: subprocess.Popen(
            [sys.executable, r"\\server\share\translate_google.py"]
        )),
        ("win-nonshell-trailing-backslash-quote-provider", lambda: subprocess.Popen(
            [sys.executable, r"C:\dir\\", win_provider_path]
        )),
        ("win-nonshell-spoofed-argv0-module", lambda: subprocess.Popen(
            ["spoofed_argv0", "-um", "deep_translator"], executable=sys.executable
        )),
        ("win-nonshell-spoofed-argv0-isolation-flag", lambda: subprocess.Popen(
            ["spoofed_argv0", "-I", "-c", "pass"], executable=sys.executable
        )),
        ("win-nonshell-spoofed-shell-argv0-module", lambda: subprocess.Popen(
            ["cmd.exe", "-um", "deep_translator"], executable=sys.executable
        )),
        ("popen-shell-true-ps-semicolon", lambda: subprocess.Popen(
            "powershell -c echo ok; iwr http://example.com", shell=True
        )),
        ("os-system-ps-semicolon", lambda: os.system(
            "powershell -c echo ok; iwr http://example.com"
        )),
        ("popen-list-cmd-ps-semicolon", lambda: subprocess.Popen(
            ["cmd.exe", "/c", "powershell -c echo ok; Invoke-WebRequest http://example.com"]
        )),
        ("popen-str-ps-command-semicolon", lambda: subprocess.Popen(
            "powershell -Command echo ok; Invoke-WebRequest http://example.com"
        )),
        ("popen-str-cmd-caret-chain", lambda: subprocess.Popen(
            "cmd.exe /c echo ok && cu^rl http://example.com"
        )),
        ("popen-str-cmd-executable-at-chain", lambda: subprocess.Popen(
            "cmd.exe /c echo ok && @curl http://example.com", executable=comspec
        )),
        ("popen-list-ps-command-quoted-semicolon", lambda: subprocess.Popen(
            ["powershell.exe", "-Command", "echo ok; iwr http://example.com"]
        )),
        ("popen-str-cmd-flag-only-executable", lambda: subprocess.Popen(
            "/c echo ok && cu^rl http://example.com", executable=comspec
        )),
        ("popen-str-cmd-opts-ps-irm", lambda: subprocess.Popen(
            'cmd.exe /d /s /c "powershell -c echo ok; irm http://example.com"'
        )),
        ("os-system-chained-ps-iwr", lambda: os.system(
            'echo ok && powershell -c "echo hi; iwr http://example.com"'
        )),
        ("popen-str-sh-semicolon-curl", lambda: subprocess.Popen(
            'sh -c "echo ok; curl http://example.com"'
        )),
        # Independent audit 20261223161136 remediation controls: F1, F2, F3, F4
        ("f1-popen-str-cmd-leading-semi-ps", lambda: subprocess.Popen(
            "cmd.exe /c ;powershell -c iwr http://example.com"
        )),
        ("f1-os-system-leading-semi-ps", lambda: os.system(
            ";powershell -c iwr http://example.com"
        )),
        ("f1-popen-shell-true-leading-semi-ps", lambda: subprocess.Popen(
            ";powershell -c iwr http://example.com", shell=True
        )),
        ("f1-popen-str-cmd-and-leading-semi-ps", lambda: subprocess.Popen(
            "cmd.exe /c echo ok && ;powershell -c iwr http://example.com"
        )),
        ("f1-popen-list-cmd-leading-semi-ps", lambda: subprocess.Popen(
            ["cmd.exe", "/c", ";powershell", "-c", "iwr http://example.com"]
        )),
        ("f1-popen-str-cmd-at-semi-ps", lambda: subprocess.Popen(
            "cmd.exe /c @;powershell -c iwr http://example.com"
        )),
        ("f1-popen-str-cmd-quoted-leading-semi-ps", lambda: subprocess.Popen(
            'cmd.exe /c ";powershell -c iwr http://example.com"'
        )),
        ("f1-popen-str-cmd-nested-semi-cmd-caret", lambda: subprocess.Popen(
            "cmd.exe /c ;cmd.exe /c echo ok ^&^& cu^^rl http://example.com"
        )),
        ("f2-popen-str-cmd-caret-dquote-chain", lambda: subprocess.Popen(
            'cmd.exe /c echo ^" & curl http://example.com'
        )),
        ("f2-popen-str-cmd-squote-chain", lambda: subprocess.Popen(
            "cmd.exe /c echo ' & curl http://example.com"
        )),
        ("f2-popen-list-ps-backtick-dquote-chain", lambda: subprocess.Popen(
            ["powershell.exe", "-c", 'echo `" ; iwr http://example.com']
        )),
        ("f3-popen-str-cmd-glued-dc-ps", lambda: subprocess.Popen(
            "cmd.exe /d/c powershell -c iwr http://example.com"
        )),
        ("f3-popen-list-cmd-glued-dc-ps", lambda: subprocess.Popen(
            ["cmd.exe", "/d/c", "powershell -c iwr http://example.com"]
        )),
        ("f3-os-system-glued-dc-ps", lambda: os.system(
            "cmd /d/c powershell -c iwr http://example.com"
        )),
        ("f3-popen-str-cmd-glued-qc-caret", lambda: subprocess.Popen(
            "cmd.exe /q/c echo ok && cu^rl http://example.com"
        )),
        ("f3-popen-str-cmd-glued-sc-caret", lambda: subprocess.Popen(
            "cmd.exe /s/c echo ok && cu^rl http://example.com"
        )),
        ("f3-popen-str-cmd-glued-dk-ps", lambda: subprocess.Popen(
            "cmd.exe /d/k powershell -c iwr http://example.com"
        )),
        ("f4-popen-list-sh-positional-provider", lambda: subprocess.Popen(
            ["sh", "-c", 'python "$1"', "_", "translate_google.py"]
        )),
        ("f4-popen-str-sh-unquoted-trailing-curl", lambda: subprocess.Popen(
            "sh -c echo ok; curl http://example.com"
        )),
        # Independent audit Round 2 (20261223162152) remediation controls: R2-F1..R2-F6
        ("r2f1-popen-str-cmd-ps-paren-webclient", lambda: subprocess.Popen(
            "cmd.exe /c powershell -c (New-Object Net.WebClient).DownloadString('http://example.com')"
        )),
        ("r2f1-popen-str-cmd-semi-ps-paren-webclient", lambda: subprocess.Popen(
            "cmd.exe /c ;powershell -c (New-Object Net.WebClient).DownloadString('http://example.com')"
        )),
        ("r2f2-popen-str-cmd-slash-r-ps", lambda: subprocess.Popen(
            "cmd.exe /r powershell -c iwr http://example.com"
        )),
        ("r2f2-popen-list-cmd-slash-r-ps", lambda: subprocess.Popen(
            ["cmd.exe", "/r", "powershell -c iwr http://example.com"]
        )),
        ("r2f2-popen-str-cmd-glued-dr-caret", lambda: subprocess.Popen(
            "cmd.exe /d/r echo ok && cu^rl http://example.com"
        )),
        ("r2f2-os-system-cmd-slash-r-ps", lambda: os.system(
            "cmd /r powershell -c iwr http://example.com"
        )),
        ("r2f3-popen-str-cmd-backslash-dquote-curl", lambda: subprocess.Popen(
            r'cmd.exe /c echo "C:\" & curl http://example.com'
        )),
        ("r2f3-os-system-backslash-dquote-curl", lambda: os.system(
            r'echo "C:\" & curl http://example.com'
        )),
        ("r2f3-os-system-backslash-dquote-ps", lambda: os.system(
            r'echo "C:\" && powershell -c iwr http://example.com'
        )),
        ("r2f3-popen-list-ps-backslash-dquote-iwr", lambda: subprocess.Popen(
            ["powershell.exe", "-c", r'echo "C:\" ; iwr http://example.com']
        )),
        ("r2f3-popen-str-cmd-ps-backslash-dquote-iwr", lambda: subprocess.Popen(
            r'cmd.exe /c powershell -c echo "C:\" ; iwr http://example.com'
        )),
        ("r2f3-popen-list-sh-escaped-bs-dquote-curl", lambda: subprocess.Popen(
            ["sh", "-c", r'echo "\\" ; curl http://example.com']
        )),
        ("r2f4-os-system-cmd-nospace-slash-c-ps", lambda: os.system(
            "cmd/c powershell -c iwr http://example.com"
        )),
        ("r2f4-popen-shell-true-cmd-nospace-ps", lambda: subprocess.Popen(
            "cmd/c powershell -c iwr http://example.com", shell=True
        )),
        ("r2f4-os-system-ps-nospace-slash-c-iwr", lambda: os.system(
            "powershell/c iwr http://example.com"
        )),
        ("r2f5-popen-list-ps-dquote-subexpr-iwr", lambda: subprocess.Popen(
            ["powershell.exe", "-c", 'echo "$(iwr http://example.com)"']
        )),
        ("r2f5-popen-list-ps-dquote-subexpr-curl", lambda: subprocess.Popen(
            ["powershell.exe", "-c", 'echo "$(curl http://example.com)"']
        )),
        ("r2f5-popen-list-sh-dquote-subexpr-curl", lambda: subprocess.Popen(
            ["sh", "-c", 'echo "$(curl http://example.com)"']
        )),
        ("r2f6-popen-str-ps-escaped-dquote-squote-iwr", lambda: subprocess.Popen(
            r"""powershell -c echo \"'\" ; iwr http://example.com"""
        )),
        # Independent audit Round 3 (20261223162911) remediation controls: R3-F1, R3-F2
        ("r3f1-popen-str-cmd-if-paren-ps", lambda: subprocess.Popen(
            "cmd.exe /c if 1==1 (powershell -c iwr http://example.com)"
        )),
        ("r3f1-os-system-if-paren-ps", lambda: os.system(
            "if 1==1 (powershell -c iwr http://example.com)"
        )),
        ("r3f1-popen-str-cmd-for-paren-ps", lambda: subprocess.Popen(
            "cmd.exe /c for /l %i in (1,1,1) do (powershell -c iwr http://example.com)"
        )),
        ("r3f2-popen-list-sh-dquote-backtick-curl", lambda: subprocess.Popen(
            ["sh", "-c", 'echo "`curl http://example.com`"']
        )),
        ("r3f2-popen-list-sh-unquoted-backtick-curl", lambda: subprocess.Popen(
            ["sh", "-c", "echo `curl http://example.com`"]
        )),
        # Pre-snapshot audit 20261223175053 remediation: unparenthesized cmd/POSIX wrapper prefixes
        ("y1-popen-str-cmd-if-noparen-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c if 1==1 powershell -c iwr http://example.com"
        )),
        ("y1-os-system-if-noparen-ps-iwr", lambda: os.system(
            "if 1==1 powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-call-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c call powershell -c iwr http://example.com"
        )),
        ("y1-os-system-call-ps-iwr", lambda: os.system(
            "call powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-start-b-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c start /b powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-start-title-ps-iwr", lambda: subprocess.Popen(
            'cmd.exe /c start "bg" /b powershell -c iwr http://example.com'
        )),
        ("y1-popen-str-cmd-for-noparen-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c for /l %i in (1,1,1) do powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-if-else-noparen-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c if 1==2 (echo no) else powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-if-noparen-ps-paren-webclient", lambda: subprocess.Popen(
            "cmd.exe /c if 1==1 powershell -c (New-Object Net.WebClient).DownloadString('http://example.com')"
        )),
        ("y1-popen-str-cmd-at-call-at-ps-iwr", lambda: subprocess.Popen(
            "cmd.exe /c @call @powershell -c iwr http://example.com"
        )),
        ("y1-popen-str-cmd-call-ps-enc", lambda: subprocess.Popen(
            "cmd.exe /c call powershell -EncodedCommand aQ=="
        )),
        ("y1-popen-str-cmd-call-python-I", lambda: subprocess.Popen(
            'cmd.exe /c call python -I -c "print(1)"'
        )),
        ("y1-popen-str-cmd-if-noparen-python-I", lambda: subprocess.Popen(
            'cmd.exe /c if 1==1 python -I -c "print(1)"'
        )),
        ("y1-popen-list-cmd-call-ps-iwr", lambda: subprocess.Popen(
            ["cmd.exe", "/c", "call", "powershell", "-c", "iwr", "http://example.com"]
        )),
        ("y1-popen-str-cmd-call-glued-cmd-ps", lambda: subprocess.Popen(
            "cmd.exe /c call cmd/c powershell -c iwr http://example.com"
        )),
        ("y1-popen-list-sh-env-python-I", lambda: subprocess.Popen(
            ["sh", "-c", "env FOO=1 python -I -c 'print(1)'"]
        )),
        ("y1-popen-list-sh-exec-ps-iwr", lambda: subprocess.Popen(
            ["sh", "-c", "exec powershell -c iwr http://example.com"]
        )),
    ]

    with temporary_firewall_policy(fake_policy):
        sentinel_state = _ensure_live_hook_sentinel()
        with expect_firewall_violation():
            sentinel_state.active = True
            try:
                for label, call_fn in blocked_calls:
                    with pytest.raises(PermissionError), expect_firewall_violation():
                        call_fn()
            finally:
                sentinel_state.active = False

        # Positive offline controls: legitimate Python subprocess runs cleanly under live firewall
        for code_str, expected_out in (
            ("print('offline-ok')", "offline-ok"),
            ("print('curl')", "curl"),
            ("print('call powershell')", "call powershell"),
        ):
            proc = subprocess.run(
                [sys.executable, "-c", code_str],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            assert proc.stdout.strip() == expected_out

        # Benign cmd wrapper invocations remain allowed under live firewall
        if os.name == "nt":
            for benign_cmd in (
                "cmd.exe /c if 1==1 echo benign-ok",
                "cmd.exe /c call echo benign-ok",
            ):
                proc = subprocess.run(
                    benign_cmd,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=15,
                )
                assert proc.stdout.strip() == "benign-ok"

        # Structural CC <= 7 ceiling across every function in tests/live_asset_firewall.py
        import ast
        fw_path = Path(__file__).resolve().parents[1] / "live_asset_firewall.py"
        fw_tree = ast.parse(fw_path.read_text(encoding="utf-8"))
        cc_over: list[tuple[str, int, int]] = []
        for node in ast.walk(fw_tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                score = 1
                for child in ast.walk(node):
                    score += isinstance(
                        child, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)
                    )
                    if isinstance(child, ast.BoolOp):
                        score += len(child.values) - 1
                    if isinstance(child, ast.comprehension):
                        score += 1 + len(child.ifs)
                if score > 7:
                    cc_over.append((node.name, node.lineno, score))
        assert not cc_over, f"tests/live_asset_firewall.py functions exceeding CC <= 7: {cc_over}"

        # Allowed isolated kardenwort.core.kardenwort loopback invocation passes firewall hook
        sentinel_state.active = True
        try:
            with pytest.raises(_FirewallBypassSentinelError):
                subprocess.Popen([
                    sys.executable, "-m", "kardenwort.core.kardenwort",
                    "--structured-output", "--spacy-server-url", "http://127.0.0.1:59999",
                ])
        finally:
            sentinel_state.active = False


def test_step719_v3_tsv_contract_and_frozen_historical_fixtures():
    """Step 7.19 Tasks 3.2, 3.3, 3.5: frozen historical raw/JSON/v1/v2 fixtures and strict pure v3 contract."""
    import json
    import kardenwort_tsv_contracts as tc

    # Phase 4 writer switch: active writer emits v3 while strict historical v1/v2 readers stay intact
    assert tc.DESK_TSV_META_VERSION == tc.DESK_TSV_META_VERSION_V3 == 3

    # 1. Frozen historical unversioned raw & JSON fixtures (explicit coords vs inferred coords)
    frozen_unv_explicit = (
        "TokenOrder\tSentenceSourceIndex\tSentenceSource\tQuotation\tWordSource\tWordDestination\tCustomNote\n"
        "10\t7\tDas Haus.\tHaus\tHaus\thouse\tkept-extra\n"
    )
    c_ue, h_ue, r_ue = tc.parse_logical_tsv_stream(frozen_unv_explicit)
    res_ue = tc.validate_tsv_records_for_restore(c_ue, h_ue, r_ue, session_zid="20261223300001")
    assert res_ue["identity_mode"] == tc.IDENTITY_MODE_EXACT_EXPLICIT
    assert res_ue["transport_version"] is None
    assert res_ue["transfer_quality"] == tc.TRANSFER_QUALITY_LEGACY_UNVERSIONED
    assert res_ue["authoritative_word_facts_available"] is False
    assert res_ue["header_bindings_available"] is False
    assert res_ue["overview_selections_available"] is False
    assert "CustomNote" in res_ue["ambiguous_legacy_headers"]
    assert tc.LEGACY_PARTIAL_FACTS_WARNING in res_ue["warnings"]
    assert tc.LEGACY_AMBIGUOUS_MAPPING_WARNING in res_ue["warnings"]

    frozen_unv_inferred = "SentenceSource\tWordSource\tWordDestination\nDas Haus.\tHaus\thouse\n"
    extracted_json_tsv = tc.extract_json_tsv_content({"tsv_content": frozen_unv_inferred})
    c_ui, h_ui, r_ui = tc.parse_logical_tsv_stream(extracted_json_tsv)
    res_ui = tc.validate_tsv_records_for_restore(c_ui, h_ui, r_ui, session_zid="20261223300002")
    assert res_ui["identity_mode"] == tc.IDENTITY_MODE_LEGACY_INFERRED
    assert res_ui["identity_inferred"] is True
    assert tc.LEGACY_INFERRED_WARNING in res_ui["warnings"]

    # 2. Frozen historical v1 and v2 fixtures (independent of current writer)
    hist_headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
        "WordSource", "WordDestination", "DeskSelected", "Note",
    ]
    hist_rows = [
        ["5", "1", "Im Haus.", "im", "in", "in", "", ""],
        ["5", "1", "Im Haus.", "im", "dem", "the", "1", "contraction-b"],
    ]
    hist_plan = tc.build_tsv_header_plan(hist_headers)
    h_sha = tc.compute_tsv_headers_sha256(hist_plan.clean_headers)
    r0_sha = tc.compute_tsv_row_sha256(hist_rows[0], header_count=len(hist_headers))
    r1_sha = tc.compute_tsv_row_sha256(hist_rows[1], header_count=len(hist_headers))
    hist_row_entries = [
        {
            "ordinal": 0, "sentence_index": 1, "token_order": 5, "quotation": "im",
            "lemma": "in", "row_sha256": r0_sha, "word_provenance": "live:google",
            "explicit_extra_keys": ["Note"],
        },
        {
            "ordinal": 1, "sentence_index": 1, "token_order": 5, "quotation": "im",
            "lemma": "dem", "row_sha256": r1_sha, "word_provenance": None,
        },
    ]
    hist_sents = [{
        "sentence_index": 1, "sentence_source": "Im Haus.", "sentence_destination": "In the house.",
        "sentence_destination2": "Inside.", "sentence_source_ipa": None,
        "sentence_source_audio": None, "text_provenance": "live:deepl",
    }]
    hist_session = {
        "slug": "frozen-hist", "source_language": "de", "target_language": "en",
        "text_mode": "single", "source_raw_text": "Im Haus.",
    }

    frozen_v1_obj = {
        "version": 1, "headers_sha256": h_sha, "row_count": 2,
        "session": hist_session, "sentences": hist_sents, "rows": hist_row_entries,
    }
    v1_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(frozen_v1_obj, ensure_ascii=True, separators=(',', ':'))}"
    res_v1 = tc.validate_tsv_records_for_restore([v1_line], hist_headers, hist_rows, session_zid="20261223300003")
    assert res_v1["transport_version"] == 1
    assert res_v1["transfer_quality"] == tc.TRANSFER_QUALITY_HISTORICAL_V1
    assert res_v1["overview_selections_available"] is False
    assert res_v1["authoritative_word_facts_available"] is False
    assert tc.LEGACY_OVERVIEW_UNAVAILABLE_WARNING in res_v1["warnings"]
    assert tc.LEGACY_PARTIAL_FACTS_WARNING in res_v1["warnings"]

    frozen_v2_obj = {
        **frozen_v1_obj,
        "version": 2,
        "overview_selections": [],
        "legacy_evidence": [
            {
                "ordinal": 0, "key": " Note ", "value": "alt-empty-conflict",
                "target": "Note", "kind": "conflict_alias", "row_sha256": r0_sha,
            },
            {
                "ordinal": 0, "key": "selected", "value": "1",
                "target": "selected", "kind": "role_alias", "row_sha256": r0_sha,
            },
            {
                "ordinal": 1, "key": " Note ", "value": "contraction-b",
                "target": "Note", "kind": "padded_header", "row_sha256": r1_sha,
            },
        ],
    }
    v2_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(frozen_v2_obj, ensure_ascii=True, separators=(',', ':'))}"
    res_v2 = tc.validate_tsv_records_for_restore([v2_line], hist_headers, hist_rows, session_zid="20261223300004")
    assert res_v2["transport_version"] == 2
    assert res_v2["transfer_quality"] == tc.TRANSFER_QUALITY_HISTORICAL_V2
    assert res_v2["overview_selections_available"] is True
    assert res_v2["authoritative_word_facts_available"] is False
    assert len(res_v2["desk_meta"]["legacy_evidence"]) == 3
    assert res_v2["desk_meta"]["session"]["source_language"] == "de"
    assert res_v2["desk_meta"]["session"]["target_language"] == "en"
    assert tc.LEGACY_PARTIAL_FACTS_WARNING in res_v2["warnings"]
    # Explicit empty extra value preserved alongside shared-token contraction rows
    row0_extra = tc.extract_row_extra_fields(
        res_v2["plan"], hist_rows[0], lemma="in", inflected_form="", explicit_extra_keys=["Note"]
    )
    assert row0_extra == {"Note": ""}
    # Partial receiver mapping still parses frozen v2 without crashing, while flagging partial/ambiguous quality
    res_v2_partial = tc.validate_tsv_records_for_restore(
        [v2_line], hist_headers, hist_rows, session_zid="20261223300004",
        role_fields={"word_translation": "UnrelatedCol"},
    )
    assert res_v2_partial["transport_version"] == 2
    assert tc.LEGACY_PARTIAL_FACTS_WARNING in res_v2_partial["warnings"]
    # Frozen historical companion selection: exact stem beats unsuffixed, translation sidecar excluded, no ZID globbing
    comp_exact, orig_exact = tc.select_companion_source_txt(
        "20261223300004-frozen-hist.de.tsv",
        zid="20261223300004",
        slug="frozen-hist",
        source_lang="de",
        target_lang="en",
        dir_txt_names=[
            "20261223300004-frozen-hist.en.txt",
            "20261223300004-frozen-hist.txt",
            "20261223300004-frozen-hist.de.txt",
            "20261223300004-unrelated.de.txt",
        ],
    )
    assert (comp_exact, orig_exact) == ("20261223300004-frozen-hist.de.txt", "companion_exact")
    comp_none, orig_none = tc.select_companion_source_txt(
        "20261223300004-frozen-hist.de.tsv",
        zid="20261223300004",
        slug="frozen-hist",
        source_lang="de",
        target_lang="en",
        dir_txt_names=["20261223300004-frozen-hist.en.txt", "20261223300004-other.txt"],
    )
    assert (comp_none, orig_none) == (None, None)

    # v2 envelope carrying undeclared v3 key MUST fail closed (strict version grammar)
    v2_with_v3_key = dict(frozen_v2_obj, header_bindings=[])
    v2_bad_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(v2_with_v3_key, ensure_ascii=True)}"
    with pytest.raises(tc.TsvContractError) as v2_v3_exc:
        tc.validate_tsv_records_for_restore([v2_bad_line], hist_headers, hist_rows, session_zid="20261223300005")
    assert v2_v3_exc.value.error_code == "INVALID_PAYLOAD"

    # 3. Independently authored v3 envelope with custom role bindings, secondary forms, derived context, 13 facts
    v3_headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "SentenceSourceContextLeft",
        "Quotation", "WordSource", "CustomValue", "CustomPick",
        "WordSource2", "WordSourceInflectedForm2", "Note",
    ]
    v3_rows = [
        [
            "10", "7", "Die Häuser.", "LeftCtx", "Häuser", "Haus",
            "house", "1", "Independent", "Standalone", "multi\n#text\t\"quoted\"",
        ],
    ]
    v3_bindings = [
        {"index": 0, "header": "TokenOrder", "kind": "relational", "role": "token_order"},
        {"index": 1, "header": "SentenceSourceIndex", "kind": "relational", "role": "sentence_index"},
        {"index": 2, "header": "SentenceSource", "kind": "relational", "role": "sentence_source"},
        {"index": 3, "header": "SentenceSourceContextLeft", "kind": "derived_context",
         "role": "sentencesourcecontextleft"},
        {"index": 4, "header": "Quotation", "kind": "relational", "role": "quotation"},
        {"index": 5, "header": "WordSource", "kind": "relational", "role": "lemma"},
        {"index": 6, "header": "CustomValue", "kind": "relational", "role": "word_destination"},
        {"index": 7, "header": "CustomPick", "kind": "relational", "role": "selected"},
        {"index": 8, "header": "WordSource2", "kind": "secondary_form", "role": "word_source_2"},
        {"index": 9, "header": "WordSourceInflectedForm2", "kind": "secondary_form",
         "role": "word_source_inflected_form_2"},
        {"index": 10, "header": "Note", "kind": "extra", "role": None},
    ]
    v3_h_sha = tc.compute_tsv_headers_sha256(v3_headers)
    v3_r0_sha = tc.compute_tsv_row_sha256(v3_rows[0], header_count=len(v3_headers))
    v3_rows_meta = [{
        "ordinal": 0, "sentence_index": 7, "token_order": 10, "quotation": "Häuser",
        "lemma": "Haus", "row_sha256": v3_r0_sha, "word_provenance": "live:deepl",
    }]
    v3_facts_raw = [[
        "Häuser", "NOUN", "plural", "haus", "n",
        "house", "houses", 1, 4, "2027-01-03", "Study", "A2", "B1",
    ]]
    v3_sents = [{
        "sentence_index": 7, "sentence_source": "Die Häuser.", "sentence_destination": "A",
        "sentence_destination2": "B", "sentence_source_ipa": None,
        "sentence_source_audio": None, "text_provenance": None,
    }]
    ov_sha = tc.compute_overview_slot_constituents_sha256(7, 10, "Die Häuser.", v3_rows_meta)

    def _make_v3_env(
        *,
        bindings=None,
        facts=None,
        rows_meta=None,
        rows_data=None,
        recompute_digests=False,
    ) -> tuple[dict, list[list[str]]]:
        b_use = json.loads(json.dumps(v3_bindings if bindings is None else bindings))
        f_use = json.loads(json.dumps(v3_facts_raw if facts is None else facts))
        rm_use = json.loads(json.dumps(v3_rows_meta if rows_meta is None else rows_meta))
        rd_use = json.loads(json.dumps(v3_rows if rows_data is None else rows_data))
        if recompute_digests:
            rm_use[0]["row_sha256"] = tc.compute_tsv_row_sha256(rd_use[0], header_count=len(v3_headers))
        f_sha = tc.compute_v3_facts_sha256(v3_h_sha, b_use, rm_use, f_use)
        o_sha = tc.compute_overview_slot_constituents_sha256(7, 10, "Die Häuser.", rm_use)
        env = {
            "version": 3,
            "headers_sha256": v3_h_sha,
            "row_count": len(rd_use),
            "session": {
                "slug": "v3-indep", "source_language": "de", "target_language": "en",
                "text_mode": "single", "source_raw_text": "Die Häuser.",
            },
            "sentences": v3_sents,
            "rows": rm_use,
            "overview_selections": [{"sentence_index": 7, "token_order": 10, "constituents_sha256": o_sha}],
            "header_bindings": b_use,
            "word_facts": f_use,
            "facts_sha256": f_sha,
        }
        return env, rd_use

    valid_v3_env, _ = _make_v3_env()
    assert valid_v3_env["overview_selections"][0]["constituents_sha256"] == ov_sha
    valid_v3_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(valid_v3_env, ensure_ascii=True, separators=(',', ':'))}"
    # Receiver passes a REVERSED role_fields map -> v3 MUST ignore receiver mapping completely!
    reversed_receiver_roles = {"selected": "CustomValue", "word_translation": "CustomPick"}
    res_v3 = tc.validate_tsv_records_for_restore(
        [valid_v3_line], v3_headers, v3_rows, session_zid="20261223300010", role_fields=reversed_receiver_roles
    )
    assert res_v3["transport_version"] == 3
    assert res_v3["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V3
    assert res_v3["authoritative_word_facts_available"] is True
    assert res_v3["header_bindings_available"] is True
    assert res_v3["warnings"] == []
    assert res_v3["plan"].col("word_translation") == 6
    assert res_v3["plan"].col("selected") == 7
    assert res_v3["desk_meta"]["word_facts"][0]["word_destination"] == "house"
    assert res_v3["desk_meta"]["word_facts"][0]["selected"] == 1
    assert res_v3["desk_meta"]["word_facts"][0]["leitner_box"] == 4

    # Simulated legacy pre-v3 strict client rejects unknown version 3 explicitly
    assert valid_v3_env["version"] not in (tc.DESK_TSV_META_VERSION_V1, tc.DESK_TSV_META_VERSION_V2)

    # 4. Task 3.5 invalid v3 controls (incl. inconsistent facts with REFRESHED visible & facts checksums!)
    def _mut_v3(label: str, env_obj: dict, rows_data: list[list[str]]) -> None:
        line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env_obj, ensure_ascii=True, separators=(',', ':'))}"
        with pytest.raises(tc.TsvContractError) as exc:
            tc.validate_tsv_records_for_restore([line], v3_headers, rows_data, session_zid="20261223300099")
        assert exc.value.error_code == "INVALID_PAYLOAD", label

    # 4a. Visible cell conflicts with word_facts EVEN WITH refreshed row_sha256 & facts_sha256!
    conflict_rows = json.loads(json.dumps(v3_rows))
    conflict_rows[0][6] = "TAMPERED_VISIBLE_DEST"
    env_c1, rd_c1 = _make_v3_env(rows_data=conflict_rows, recompute_digests=True)
    _mut_v3("refreshed-visible-dest-conflict", env_c1, rd_c1)

    sel_zero_visible_0_rows = json.loads(json.dumps(v3_rows))
    sel_zero_visible_0_rows[0][7] = "0"
    f_sel0 = json.loads(json.dumps(v3_facts_raw))
    f_sel0[0][7] = 0
    env_c2, rd_c2 = _make_v3_env(facts=f_sel0, rows_data=sel_zero_visible_0_rows, recompute_digests=True)
    _mut_v3("selected-0-must-display-blank-not-0", env_c2, rd_c2)

    env_c3, rd_c3 = _make_v3_env(facts=f_sel0, recompute_digests=True)
    _mut_v3("selected-0-disagrees-with-visible-1", env_c3, rd_c3)

    # 4b. Absent, duplicate, reordered, reserved-rebound, and operational-key header bindings
    env_absent, _ = _make_v3_env()
    env_absent["header_bindings"] = env_absent["header_bindings"][:-1]
    _mut_v3("absent-binding", env_absent, v3_rows)

    dup_role_b = json.loads(json.dumps(v3_bindings))
    dup_role_b[10] = {"index": 10, "header": "Note", "kind": "relational", "role": "word_destination"}
    env_dupr, _ = _make_v3_env(bindings=dup_role_b)
    _mut_v3("duplicate-relational-role", env_dupr, v3_rows)

    rebind_res_b = json.loads(json.dumps(v3_bindings))
    rebind_res_b[5] = {"index": 5, "header": "WordSource", "kind": "extra", "role": None}
    env_rebind, _ = _make_v3_env(bindings=rebind_res_b)
    _mut_v3("reserved-canonical-rebinding", env_rebind, v3_rows)

    bad_sec_b = json.loads(json.dumps(v3_bindings))
    bad_sec_b[8] = {"index": 8, "header": "WordSource2", "kind": "extra", "role": None}
    env_sec, _ = _make_v3_env(bindings=bad_sec_b)
    _mut_v3("reserved-secondary-rebinding", env_sec, v3_rows)

    forb_op_b = json.loads(json.dumps(v3_bindings))
    forb_op_b[10] = {"index": 10, "header": "Note", "kind": "relational", "role": "session_zid"}
    env_op, _ = _make_v3_env(bindings=forb_op_b)
    _mut_v3("operational-role-binding", env_op, v3_rows)

    forb_extra_headers = [*v3_headers[:-1], "extra_fields"]
    forb_extra_b = json.loads(json.dumps(v3_bindings))
    forb_extra_b[10] = {"index": 10, "header": "extra_fields", "kind": "extra", "role": None}
    with pytest.raises(tc.TsvContractError) as fe_exc:
        tc.build_tsv_header_plan_from_v3_bindings(forb_extra_headers, forb_extra_b)
    assert fe_exc.value.error_code == "INVALID_PAYLOAD"

    # 4b-bis. Stale overview coordinates, tampered constituents_sha256, stale row coords, invalid provenance
    env_stale_ov, _ = _make_v3_env()
    env_stale_ov["overview_selections"] = [{"sentence_index": 99, "token_order": 0, "constituents_sha256": ov_sha}]
    _mut_v3("stale-overview-coord", env_stale_ov, v3_rows)

    env_bad_ov_sha, _ = _make_v3_env()
    env_bad_ov_sha["overview_selections"] = [{"sentence_index": 7, "token_order": 10, "constituents_sha256": "a" * 64}]
    _mut_v3("tampered-overview-constituents-sha", env_bad_ov_sha, v3_rows)

    stale_row_meta = json.loads(json.dumps(v3_rows_meta))
    stale_row_meta[0]["sentence_index"] = 99
    env_stale_row, _ = _make_v3_env(rows_meta=stale_row_meta)
    _mut_v3("stale-row-sentence-index", env_stale_row, v3_rows)

    stale_vis_rows = json.loads(json.dumps(v3_rows))
    stale_vis_rows[0][0] = "999"
    env_stale_vis, rd_stale_vis = _make_v3_env(rows_data=stale_vis_rows, recompute_digests=True)
    _mut_v3("stale-visible-token-order-refreshed", env_stale_vis, rd_stale_vis)

    bad_prov_meta = json.loads(json.dumps(v3_rows_meta))
    bad_prov_meta[0]["word_provenance"] = 12345
    env_bad_prov, _ = _make_v3_env(rows_meta=bad_prov_meta)
    _mut_v3("invalid-word-provenance-type", env_bad_prov, v3_rows)

    # 4c. Bad word_facts length, bools, out-of-range ints, empty string vs null, invalid gender, failure sentinel
    bad_fact_variants = [
        ("short-12", v3_facts_raw[0][:12]),
        ("long-14", v3_facts_raw[0] + ["extra"]),
        ("bool-selected", [*v3_facts_raw[0][:7], True, *v3_facts_raw[0][8:]]),
        ("str-selected", [*v3_facts_raw[0][:7], "1", *v3_facts_raw[0][8:]]),
        ("selected-2", [*v3_facts_raw[0][:7], 2, *v3_facts_raw[0][8:]]),
        ("bool-leitner", [*v3_facts_raw[0][:8], True, *v3_facts_raw[0][9:]]),
        ("zero-leitner", [*v3_facts_raw[0][:8], 0, *v3_facts_raw[0][9:]]),
        ("bad-gender", [*v3_facts_raw[0][:4], "x", *v3_facts_raw[0][5:]]),
        ("empty-str-not-null", ["", *v3_facts_raw[0][1:]]),
        ("failure-sentinel-dest", [*v3_facts_raw[0][:5], "[Translation Error: timeout]", *v3_facts_raw[0][6:]]),
    ]
    for lbl, bad_f in bad_fact_variants:
        env_bf, _ = _make_v3_env(facts=[bad_f])
        _mut_v3(lbl, env_bf, v3_rows)

    # Refresh visible cell & digests for failure-sentinel check so sentinel rejection itself triggers
    fail_rows = json.loads(json.dumps(v3_rows))
    fail_rows[0][6] = "[Translation Error: timeout]"
    fail_f = [[*v3_facts_raw[0][:5], "[Translation Error: timeout]", *v3_facts_raw[0][6:]]]
    env_fail_ref, rd_fail_ref = _make_v3_env(facts=fail_f, rows_data=fail_rows, recompute_digests=True)
    _mut_v3("failure-sentinel-refreshed", env_fail_ref, rd_fail_ref)

    # 4d. Tampered facts_sha256, unsupported versions, duplicate JSON keys, truncated envelope
    env_bad_sha, _ = _make_v3_env()
    env_bad_sha["facts_sha256"] = "0" * 64
    _mut_v3("bad-facts-sha256", env_bad_sha, v3_rows)

    for bad_ver in (0, 4, 99, True):
        env_bv, _ = _make_v3_env()
        env_bv["version"] = bad_ver
        _mut_v3(f"unsupported-ver-{bad_ver}", env_bv, v3_rows)

    for raw_bad_line in (
        f'{tc.DESK_TSV_META_PREFIX} {{"version":3,"version":3}}',
        f"{tc.DESK_TSV_META_PREFIX} {json.dumps(valid_v3_env)[:40]}",
    ):
        with pytest.raises(tc.TsvContractError) as raw_exc:
            tc.validate_tsv_records_for_restore([raw_bad_line], v3_headers, v3_rows, session_zid="20261223300099")
        assert raw_exc.value.error_code == "INVALID_PAYLOAD"

    # 4e. Forbidden HTTP filesystem / mapping path params rejected
    for bad_key in ("path", "tsv_path", "mapping_file", "anki_mapping_file", "legacy_mapping_path"):
        with pytest.raises(tc.TsvContractError):
            tc.reject_forbidden_http_import_path_params({bad_key: ["C:/evil.ini"]})
        with pytest.raises(tc.TsvContractError):
            tc.reject_forbidden_http_import_path_params({}, {bad_key: "C:/evil.ini"})


def test_step719_phase4_v3_writer_limits_and_readonly_comparison():
    """Step 7.19 Phase 4 Tasks 4.1, 4.2, 4.6: pure v3 writer validation, 2 MiB boundary, read-only comparison."""
    import kardenwort_tsv_contracts as tc

    base_sess = {
        "slug": "p4-unit", "source_language": "de", "target_language": "en",
        "text_mode": "multi", "source_raw_text": "Das Haus.\n\nDie Häuser.",
    }
    base_sents = [
        {
            "sentence_index": 1, "sentence_source": "Das Haus.",
            "sentence_destination": "The house.", "sentence_destination2": "Home.",
            "sentence_source_ipa": None, "sentence_source_audio": None, "text_provenance": "live:google",
        },
        {
            "sentence_index": 2, "sentence_source": "Zero-word sentence.",
            "sentence_destination": None, "sentence_destination2": None,
            "sentence_source_ipa": None, "sentence_source_audio": None, "text_provenance": None,
        },
    ]
    base_words = [
        {
            "sentence_index": 1, "token_order": 0, "quotation": "Haus", "inflected_form": None,
            "lemma": "Haus", "pos": "NOUN", "morphology": None, "ipa": "haus", "gender": "n",
            "word_destination": "house", "word_destination_inflected": None,
            "selected": 0, "leitner_box": 1, "leitner_due": None, "deck": None,
            "classification_oxford": "A1", "classification_goethe": None,
            "word_provenance": "live:google",
            "extra_fields": {"Note": "", "WordSource2": "Haus-Alt", "WordSourceInflectedForm2": ""},
        },
    ]

    # 1. Task 4.1: pure validate_transfer_snapshot_bundle rejects missing sentence, duplicates, invalid facts
    with pytest.raises(tc.TsvContractError) as miss_exc:
        tc.validate_transfer_snapshot_bundle(
            base_sess, base_sents, [dict(base_words[0], sentence_index=99)], ()
        )
    assert miss_exc.value.error_code == "INVALID_STATE"

    with pytest.raises(tc.TsvContractError) as dup_exc:
        tc.validate_transfer_snapshot_bundle(
            base_sess, base_sents, [base_words[0], dict(base_words[0], lemma=" haus ")], ()
        )
    assert dup_exc.value.error_code == "AMBIGUOUS_OCCURRENCE"

    with pytest.raises(tc.TsvContractError) as orph_exc:
        tc.validate_transfer_snapshot_bundle(base_sess, base_sents, base_words, [(2, 0)])
    assert orph_exc.value.error_code == "INVALID_STATE"

    for bad_patch in (
        {"gender": "n."},
        {"word_destination": "[FAILED]"},
        {"word_destination": "   "},
        {"selected": True},
        {"leitner_box": 0},
    ):
        with pytest.raises(tc.TsvContractError) as unrep_exc:
            tc.validate_transfer_snapshot_bundle(
                base_sess, base_sents, [dict(base_words[0], **bad_patch)], ()
            )
        assert unrep_exc.value.error_code == "INVALID_STATE", bad_patch

    # 2. Task 4.2: pure build_desk_tsv_metadata_comment emits strict v3, zero-word sessions, rejects visible drift
    headers = [
        "TokenOrder", "SentenceSourceIndex", "SentenceSource", "Quotation",
        "WordSource", "WordSource2", "WordSourceInflectedForm2", "Note",
    ]
    rows = [["0", "1", "Das Haus.", "Haus", "Haus", "Haus-Alt", "", ""]]
    meta_line = tc.build_desk_tsv_metadata_comment(
        session=base_sess, sentences=base_sents, words=base_words,
        headers=headers, data_rows=rows, overview_selections=[(1, 0)],
    )
    res = tc.validate_tsv_records_for_restore([meta_line], headers, rows, session_zid="20261223400001")
    assert res["transport_version"] == 3 and res["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V3
    assert res["desk_meta"]["word_facts"][0]["gender"] == "n"
    assert res["desk_meta"]["word_facts"][0]["inflected_form"] is None
    assert "Note" in res["desk_meta"]["rows"][0]["explicit_extra_keys"]
    assert "WordSourceInflectedForm2" in res["desk_meta"]["rows"][0]["explicit_extra_keys"]

    # Zero-word session with zero data rows round-trips cleanly through v3 metadata
    zw_line = tc.build_desk_tsv_metadata_comment(
        session=base_sess, sentences=[base_sents[1]], words=[],
        headers=headers, data_rows=[], overview_selections=[],
    )
    zw_res = tc.validate_tsv_records_for_restore([zw_line], headers, [], session_zid="20261223400002")
    assert zw_res["transport_version"] == 3 and len(zw_res["desk_meta"]["sentences"]) == 1

    # Visible disagreement rejected on write side with INVALID_STATE
    with pytest.raises(tc.TsvContractError) as vis_exc:
        tc.build_desk_tsv_metadata_comment(
            session=base_sess, sentences=base_sents, words=base_words,
            headers=headers, data_rows=[["999", "1", "Das Haus.", "Haus", "Haus", "Haus-Alt", "", ""]],
        )
    assert vis_exc.value.error_code == "INVALID_STATE"

    # 3. Task 4.2: exact MAX_DESK_TSV_META_BYTES (2 MiB) measurement: under, exact at, and +1 byte over
    small_sess = {
        "slug": "lim", "source_language": "de", "target_language": "en",
        "text_mode": "single", "source_raw_text": "",
    }
    probe_line = tc.build_desk_tsv_metadata_comment(
        session=small_sess, sentences=[], words=[], headers=["WordSource"], data_rows=[],
    )
    overhead = len(probe_line.encode("utf-8"))
    exact_pad = tc.MAX_DESK_TSV_META_BYTES - overhead
    assert exact_pad > 0
    for delta, should_pass in ((-1, True), (0, True), (1, False)):
        sized_sess = dict(small_sess, source_raw_text="a" * (exact_pad + delta))
        if should_pass:
            out_line = tc.build_desk_tsv_metadata_comment(
                session=sized_sess, sentences=[], words=[], headers=["WordSource"], data_rows=[],
            )
            assert len(out_line.encode("utf-8")) == tc.MAX_DESK_TSV_META_BYTES + delta
        else:
            with pytest.raises(tc.TsvContractError) as cap_exc:
                tc.build_desk_tsv_metadata_comment(
                    session=sized_sess, sentences=[], words=[], headers=["WordSource"], data_rows=[],
                )
            assert cap_exc.value.error_code == "INVALID_STATE"

    # 4. Task 4.6: pure compare_session_bundles_readonly distinguishes diffs, missing original, unknown mapping
    orig_b = {"session": base_sess, "sentences": base_sents, "words": base_words}
    imp_w_loss = [dict(base_words[0], leitner_box=1, classification_oxford=None, selected=1)]
    imp_b = {"session": base_sess, "sentences": base_sents[:1], "words": imp_w_loss}
    cmp_diff = tc.compare_session_bundles_readonly(
        orig_b, [(1, 0)], imp_b, [],
        original_zid="20261223400010", imported_zid="20261223400011", original_mapping_known=False,
    )
    assert cmp_diff["comparable"] is True and cmp_diff["identical"] is False
    assert cmp_diff["sentence_diffs"]["missing_in_imported"] == [2]
    assert cmp_diff["overview_selection_diffs"]["missing_in_imported"] == [[1, 0]]
    assert cmp_diff["occurrence_diffs"]["changed"][0]["fields"]["classification_oxford"] == {
        "original": "A1", "imported": None,
    }
    assert any(u["kind"] == "unknown_original_mapping" for u in cmp_diff["unknown_evidence"])

    cmp_miss = tc.compare_session_bundles_readonly(
        None, [], imp_b, [],
        original_zid="20261223400010", imported_zid="20261223400011",
    )
    assert cmp_miss["comparable"] is False
    assert any(u["kind"] == "missing_original_source" for u in cmp_miss["unknown_evidence"])

    with pytest.raises(tc.TsvContractError):
        tc.compare_session_bundles_readonly(
            orig_b, [], orig_b, [], original_zid="20261223400010", imported_zid="20261223400010"
        )
