"""Canonical pure unit suite for preference, state, theme, boundary, and config invariants (UC-09, UC-01, UC-03)."""
from __future__ import annotations

import configparser
import itertools
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

import kardenwort_configuration as cfg_patch
import kardenwort_controller_routes as ctrl_routes
import kardenwort_desk as desk
import kardenwort_isolation as isolation_cfg
import kardenwort_lemma_routing as lemma_routing
import kardenwort_lookup_flow as lookup_flow
from kardenwort_preference_contract import configured_preferences, parse_preference_command
import kardenwort_restore_projection as restore_proj
import kardenwort_secrets as secrets_store
import kardenwort_state_contract as state_contract
import kardenwort_state_runtime as state_runtime
import kardenwort_theme as theme_contract
import kardenwort_workspace_paths as workspace_paths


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

    # 5. Audit hardening: strict 14-digit ZID, duplicate comparison identities, single-parse envelope contract
    assert tc.validate_strict_14digit_zid("20261223400099") == "20261223400099"
    for bad_zid in ("", "abc", "2026122340009", "20261223400099\n", "20261223400099x", None, 20261223400099):
        with pytest.raises(tc.TsvContractError) as zid_exc:
            tc.validate_strict_14digit_zid(bad_zid, field_name="target_zid")
        assert zid_exc.value.error_code == "INVALID_PAYLOAD", bad_zid

    dup_sent_b = {"session": base_sess, "sentences": [base_sents[0], dict(base_sents[0])], "words": base_words}
    cmp_dup_s = tc.compare_session_bundles_readonly(
        dup_sent_b, [], dup_sent_b, [],
        original_zid="20261223400010", imported_zid="20261223400011",
    )
    assert cmp_dup_s["identical"] is False
    sent_unk_kinds = {u["kind"] for u in cmp_dup_s["unknown_evidence"]}
    assert {"duplicate_original_sentence_identities", "duplicate_imported_sentence_identities"} <= sent_unk_kinds

    dup_word_b = {"session": base_sess, "sentences": base_sents, "words": [base_words[0], dict(base_words[0])]}
    cmp_dup_w = tc.compare_session_bundles_readonly(
        dup_word_b, [], dup_word_b, [],
        original_zid="20261223400010", imported_zid="20261223400011",
    )
    assert cmp_dup_w["identical"] is False
    word_unk_kinds = {u["kind"] for u in cmp_dup_w["unknown_evidence"]}
    assert {"duplicate_original_occurrence_identities", "duplicate_imported_occurrence_identities"} <= word_unk_kinds

    parsed_env = tc.parse_raw_desk_tsv_meta_envelope([meta_line])
    assert parsed_env is not None and parsed_env[0] == 3 and isinstance(parsed_env[1], dict)
    res_preparsed = tc.validate_tsv_records_for_restore(
        [meta_line], headers, rows, session_zid="20261223400001", _parsed_root=parsed_env
    )
    assert res_preparsed == res
    assert tc.filter_http_safe_receiver_role_fields({
        "word_destination": "CustomPick",
        "selected": "CustomTrans",
        "word_translation": "Quotation",
        "sentence_destination": "SentenceDestination2",
        "lemma": "WordSource",
    }) == {"sentence_destination": "SentenceDestination2", "lemma": "WordSource"}


def test_step719_snapshot_check_catalog_collisions_and_handoff_pure_contracts():
    """Step 7.19 Phase 7 Tasks 7.1-7.3: Pure 20/15/13 catalog, collisions, log parser, read-only guard, and handoff."""
    from scripts import snapshot_check as sc

    # 1. Exact 20-name registry = 15 recovery members (13 imports + vault + sync) + 5 excluded personal utilities
    assert len(sc.EXPECTED_REGISTRY_20_NAMES) == 20
    assert len(sc.EXPECTED_RECOVERY_15_NAMES) == 15
    assert len(sc.EXPECTED_IMPORT_13_NAMES) == 13
    assert len(sc.EXCLUDED_5_UTILITY_NAMES) == 5
    assert sc.EXPECTED_IMPORT_13_NAMES < sc.EXPECTED_RECOVERY_15_NAMES < sc.EXPECTED_REGISTRY_20_NAMES
    assert sc.EXPECTED_RECOVERY_15_NAMES.isdisjoint(sc.EXCLUDED_5_UTILITY_NAMES)
    assert sc.EXPECTED_RECOVERY_15_NAMES | sc.EXCLUDED_5_UTILITY_NAMES == sc.EXPECTED_REGISTRY_20_NAMES

    dests = [e.destination for e in sc.REPO_CATALOG_20 if e.in_import_13]
    assert len(dests) == 13 and len(set(dests)) == 13
    assert sc.CATALOG_BY_NAME["deep-translator-44"].destination == "vendor/deep-translator/lib/"
    assert sc.CATALOG_BY_NAME["deep-translator-11"].destination == "vendor/deep-translator/server/"

    # Constant-count registry substitution MUST fail reconciliation
    fake_reg = {name: Path(name) for name in sc.EXPECTED_REGISTRY_20_NAMES}
    assert sc._reconcile_registry_membership(fake_reg) == []
    swapped_reg = {("rogue-repo" if k == "zid" else k): v for k, v in fake_reg.items()}
    assert sc._reconcile_registry_membership(swapped_reg) != []

    # 2. Case-folded destination collisions MUST fail explicitly
    assert sc.check_projected_destination_collisions(
        {"kardenwort-desk": ["apps/desk/a.py"], "autohotkey": ["apps/ahk-host/a.ahk"]}
    ) == []
    col_errs = sc.check_projected_destination_collisions(
        {"kardenwort-desk": ["apps/desk/README.md"], "anki-templates": ["apps/desk/readme.md"]}
    )
    assert len(col_errs) == 1 and "case-collision" in col_errs[0]

    # 3. Release-log predecessor parser & drift detector
    rows = "\n".join(
        f"{name} clean main {'a' * 9} msg -"
        for name in sorted(sc.EXPECTED_REGISTRY_20_NAMES)
    )
    log_txt = (
        "## Release 20261224060638 (2026-12-24 06:06:43)\n\n"
        f"```text\nREPOSITORY STATUS BRANCH COMMIT MESSAGE TAGS\n{rows}\n```\n"
    )
    parsed = sc.parse_latest_release_log_entry(log_txt)
    assert parsed is not None and parsed["release_id"] == "20261224060638" and len(parsed["repos"]) == 20
    obs_ok = {n: {"commit_sha": "a" * 40} for n in sc.EXPECTED_REGISTRY_20_NAMES}
    assert sc.check_release_log_predecessor(parsed, obs_ok) == []
    obs_drift = dict(obs_ok, **{"kardenwort-desk": {"commit_sha": "b" * 40}})
    assert any("kardenwort-desk" in e for e in sc.check_release_log_predecessor(parsed, obs_drift))

    # 4. Read-only git guard rejects every mutating subcommand fail-fast before subprocess
    mut_cmds = (
        ["commit"],
        ["tag", "v1"],
        ["push"],
        ["add", "."],
        ["merge", "x"],
        ["checkout", "main"],
        ["bundle", "unbundle"],
    )
    for mut_cmd in mut_cmds:
        with pytest.raises(ValueError, match="Refused"):
            sc._run_readonly_git(Path("."), mut_cmd)

    # 5. Owner-only 15-target handoff includes all 15 exact targets and excludes all 5 personal utilities
    approved = {
        n: {"role": sc.CATALOG_BY_NAME[n].role, "branch": "main", "commit_sha": "c" * 40, "tree_sha": "d" * 40}
        for n in sc.EXPECTED_RECOVERY_15_NAMES
    }
    handoff = sc.format_owner_15_target_handoff("20261224-snapshot-desk", approved)
    assert "Do NOT substitute generic all-repo multi-repo-sync" in handoff
    assert "Stop-and-Reconciliation" in handoff
    for name in sc.EXPECTED_RECOVERY_15_NAMES:
        assert f"`{name}`" in handoff
    for excluded in sc.EXCLUDED_5_UTILITY_NAMES:
        assert f"| `{excluded}` |" not in handoff


def test_step720_phase1_v3_sentence_symmetry_path_ids_and_leitner_box_contracts():
    """Step 7.20 Phase 1: Pure unit controls for B2 v3 symmetry, B4 path IDs, and LeitnerBox >= 1."""
    import json
    import kardenwort_bundle_contracts as bc
    import kardenwort_tsv_contracts as tc

    base_sess = {
        "slug": "sym-test",
        "source_language": "de",
        "target_language": "en",
        "text_mode": "single",
        "source_raw_text": "Das Haus.",
    }
    base_sent = {
        "sentence_index": 1,
        "sentence_source": "Das Haus.",
        "sentence_destination": "The house.",
        "sentence_destination2": "Home.",
        "sentence_source_ipa": "/das haʊs/",
        "sentence_source_audio": "[sound:s1.mp3]",
        "text_provenance": "live:google",
    }
    base_word = {
        "sentence_index": 1,
        "token_order": 0,
        "quotation": "Haus",
        "inflected_form": None,
        "lemma": "Haus",
        "pos": "NOUN",
        "gender": "n",
        "morphology": None,
        "ipa": None,
        "word_destination": "house",
        "word_destination_inflected": None,
        "selected": 0,
        "leitner_box": 1,
        "leitner_due": None,
        "deck": None,
        "classification_oxford": None,
        "classification_goethe": None,
        "word_provenance": None,
        "extra_fields": {},
    }
    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "SentenceDestination2",
        "Quotation",
        "WordSource",
        "WordDestination",
    ]
    rows = [["0", "1", "Das Haus.", "The house.", "Home.", "Haus", "Haus", "house"]]

    # 1. Task 1.2 (B2): v3 writer rejects failure markers, whitespace-only, and oversized text on sentence fields
    oversized = "x" * (tc.MAX_V3_FACT_TEXT_CHARS + 1)
    bad_sent_patches = (
        {"sentence_destination": "[Translation Error: timeout]"},
        {"sentence_destination": "[FAILED]"},
        {"sentence_destination": "[Error: 500]"},
        {"sentence_destination": "HTTP 429 Too Many Requests"},
        {"sentence_destination": "   "},
        {"sentence_destination": oversized},
        {"sentence_destination2": "[Translation Error: timeout]"},
        {"sentence_destination2": "[FAILED]"},
        {"sentence_destination2": "   "},
        {"sentence_destination2": oversized},
        {"sentence_source_ipa": "   "},
        {"sentence_source_ipa": oversized},
        {"sentence_source_audio": "   "},
        {"sentence_source_audio": oversized},
        {"text_provenance": "   "},
        {"text_provenance": oversized},
        {"sentence_source": oversized},
    )
    for bad_patch in bad_sent_patches:
        bad_sent = dict(base_sent, **bad_patch)
        with pytest.raises(tc.TsvContractError) as w_exc:
            tc.validate_transfer_snapshot_bundle(base_sess, [bad_sent], [base_word], ())
        assert w_exc.value.error_code == "INVALID_STATE", bad_patch
        with pytest.raises(tc.TsvContractError) as m_exc:
            tc.build_desk_tsv_metadata_comment(
                session=base_sess,
                sentences=[bad_sent],
                words=[base_word],
                headers=headers,
                data_rows=rows,
            )
        assert m_exc.value.error_code == "INVALID_STATE", bad_patch

    # 2. Task 1.2 (B2): v3 reader rejects failure markers, empty/whitespace-only, and oversized optional sentence fields
    valid_meta_line = tc.build_desk_tsv_metadata_comment(
        session=base_sess,
        sentences=[base_sent],
        words=[base_word],
        headers=headers,
        data_rows=rows,
    )
    valid_meta_obj = json.loads(valid_meta_line[len(tc.DESK_TSV_META_PREFIX):].strip())

    def _build_tampered_v3_tsv(sent_patch: dict, cell_col: int | None = None, cell_val: str | None = None):
        tampered = json.loads(json.dumps(valid_meta_obj))
        tampered["sentences"][0].update(sent_patch)
        t_rows = [list(rows[0])]
        if cell_col is not None and cell_val is not None:
            t_rows[0][cell_col] = cell_val
            tampered["rows"][0]["row_sha256"] = tc.compute_tsv_row_sha256(t_rows[0], header_count=len(headers))
            tampered["facts_sha256"] = tc.compute_v3_facts_sha256(
                tampered["headers_sha256"],
                tampered["header_bindings"],
                tampered["rows"],
                tampered["word_facts"],
            )
        line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(tampered, ensure_ascii=True, separators=(',', ':'))}"
        return [line], t_rows

    bad_reader_cases = (
        ({"sentence_destination": "[Translation Error: injected]"}, 3, "[Translation Error: injected]"),
        ({"sentence_destination": "[FAILED]"}, 3, "[FAILED]"),
        ({"sentence_destination": ""}, 3, ""),
        ({"sentence_destination": "   "}, 3, "   "),
        ({"sentence_destination": oversized}, 3, oversized),
        ({"sentence_destination2": "[Translation Error: injected]"}, 4, "[Translation Error: injected]"),
        ({"sentence_destination2": "[FAILED]"}, 4, "[FAILED]"),
        ({"sentence_destination2": ""}, 4, ""),
        ({"sentence_destination2": "   "}, 4, "   "),
        ({"sentence_source_ipa": ""}, None, None),
        ({"sentence_source_ipa": "   "}, None, None),
        ({"sentence_source_audio": ""}, None, None),
        ({"text_provenance": "   "}, None, None),
    )
    for patch, col, val in bad_reader_cases:
        t_comments, t_rows = _build_tampered_v3_tsv(patch, col, val)
        with pytest.raises(tc.TsvContractError) as r_exc:
            tc.validate_tsv_records_for_restore(t_comments, headers, t_rows, session_zid="20261225090001")
        assert r_exc.value.error_code == "INVALID_PAYLOAD", patch

    # Historical v1 & v2 reader compatibility remains intact for pre-v3 sentence fields
    plan_v12 = tc.build_tsv_header_plan(headers)
    for hist_ver in (1, 2):
        hist_rows = [["0", "1", "Das Haus.", "[Translation Error: legacy]", "", "Haus", "Haus", "house"]]
        hist_row_sha = tc.compute_tsv_row_sha256(hist_rows[0], header_count=len(headers))
        hist_obj = {
            "version": hist_ver,
            "headers_sha256": tc.compute_tsv_headers_sha256(headers),
            "row_count": 1,
            "session": base_sess,
            "sentences": [{
                "sentence_index": 1,
                "sentence_source": "Das Haus.",
                "sentence_destination": "[Translation Error: legacy]",
                "sentence_destination2": "",
                "sentence_source_ipa": "",
                "sentence_source_audio": None,
                "text_provenance": None,
            }],
            "rows": [{
                "ordinal": 0,
                "sentence_index": 1,
                "token_order": 0,
                "quotation": "Haus",
                "lemma": "Haus",
                "row_sha256": hist_row_sha,
                "word_provenance": None,
            }],
        }
        if hist_ver == 2:
            hist_obj["overview_selections"] = []
        hist_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(hist_obj, ensure_ascii=True, separators=(',', ':'))}"
        hist_res = tc.parse_and_validate_desk_tsv_metadata([hist_line], plan_v12, hist_rows)
        assert hist_res is not None and hist_res["version"] == hist_ver

    # 3. Task 1.4 (B4): Strict safe path-component validation on ZID, slug, language, and v3 session metadata
    assert tc.validate_explicit_import_zid("20261225094324", field_name="session_zid") == "20261225094324"
    assert tc.validate_explicit_import_zid("sess_ok-1", field_name="session_zid") == "sess_ok-1"
    assert bc.validate_parent_session_zid("20261225094324") == "20261225094324"
    for bad_zid in (
        "../../escaped_zid",
        "C:\\Temp\\pwn",
        "a/b",
        "a\\b",
        "2026:01",
        "2026.01",
        "has space",
        "ctrl\x00id",
        "20261225094324\n",
        "00000000000000",
        "a" * 129,
        123,
        True,
    ):
        with pytest.raises(tc.TsvContractError) as z_exc:
            tc.validate_explicit_import_zid(bad_zid, field_name="session_zid")
        assert z_exc.value.error_code == "INVALID_PAYLOAD", bad_zid
        with pytest.raises(bc.BundleContractError):
            bc.validate_parent_session_zid(bad_zid)

    for ok_comp in ("das-haus", "привет-мир", "v1.2", "de", "en-US", "zh_Hans"):
        assert tc.validate_optional_safe_path_param(ok_comp, field_name="slug") == ok_comp
    assert tc.validate_optional_safe_path_param(None, field_name="slug") is None
    assert tc.validate_optional_safe_path_param("", field_name="slug") is None
    for bad_comp in (
        "a/../../../escaped_slug",
        "C:\\Temp\\pwn",
        "foo\\bar",
        "foo/bar",
        "foo:bar",
        "..",
        ".hidden",
        "trailing.",
        "has space",
        "   ",
        "ctrl\x00char",
        "line\nbreak",
        "a" * 129,
        123,
        True,
    ):
        with pytest.raises(tc.TsvContractError) as s_exc:
            tc.validate_optional_safe_path_param(bad_comp, field_name="slug")
        assert s_exc.value.error_code == "INVALID_PAYLOAD", bad_comp
        with pytest.raises(tc.TsvContractError) as q_exc:
            tc.reduce_import_request_params(
                {"slug": [bad_comp]} if isinstance(bad_comp, str) else {}, body_slug=bad_comp
            )
        assert q_exc.value.error_code == "INVALID_PAYLOAD", bad_comp
        with pytest.raises(tc.TsvContractError) as l_exc:
            tc.reduce_import_request_params(
                {"language": [bad_comp]} if isinstance(bad_comp, str) else {}, body_language=bad_comp
            )
        assert l_exc.value.error_code == "INVALID_PAYLOAD", bad_comp

    # Crafted v3 metadata session.slug traversal rejected fail-fast
    bad_slug_meta = json.loads(json.dumps(valid_meta_obj))
    bad_slug_meta["session"]["slug"] = "a/../../../escaped_slug"
    bad_slug_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(bad_slug_meta, ensure_ascii=True, separators=(',', ':'))}"
    with pytest.raises(tc.TsvContractError) as ms_exc:
        tc.validate_tsv_records_for_restore([bad_slug_line], headers, rows, session_zid="20261225090002")
    assert ms_exc.value.error_code == "INVALID_PAYLOAD"

    # 4. Task 1.5: parse_tsv_leitner_box enforces minimum=1 (HTTP 400 INVALID_PAYLOAD instead of 500)
    assert tc.parse_tsv_leitner_box("", row_idx=0) == 1
    assert tc.parse_tsv_leitner_box("1", row_idx=0) == 1
    assert tc.parse_tsv_leitner_box("5", row_idx=0) == 5
    for bad_box in ("0", "-1", "abc"):
        with pytest.raises(tc.TsvContractError) as b_exc:
            tc.parse_tsv_leitner_box(bad_box, row_idx=0)
        assert b_exc.value.error_code == "INVALID_PAYLOAD", bad_box


def test_step720_phase3_snapshot_check_and_quality_gate_pure_guards():
    """Step 7.20 Phase 3: Pure unit controls for B5 snapshot-check, E1 sentinel, E7 bool-as-zero, & dead code."""
    import os
    import sys
    from scripts import quality_gate_report_plugin as qgrp
    from scripts import run_quality_gate as rqg
    from scripts import snapshot_check as sc

    # 1. Task 3.3: Rehearsal dirty-vault filter accepts ONLY exact root modified multi-repo-sync.md
    for ok_line in (" M multi-repo-sync.md", "M  multi-repo-sync.md", "MM multi-repo-sync.md"):
        assert sc._is_allowed_dirty_vault_log("vault", [ok_line], True) is True, ok_line
        assert sc._is_allowed_dirty_vault_log("vault", [ok_line], False) is False, ok_line
        assert sc._is_allowed_dirty_vault_log("kardenwort-desk", [ok_line], True) is False, ok_line
    for bad_line in (
        "?? foo/multi-repo-sync.md",
        "?? xmulti-repo-sync.md",
        " D multi-repo-sync.md",
        "UU multi-repo-sync.md",
        "R  old.md -> multi-repo-sync.md",
        " M subdir/multi-repo-sync.md",
        "?? multi-repo-sync.md",
    ):
        assert sc._is_allowed_dirty_vault_log("vault", [bad_line], True) is False, bad_line
    assert sc._is_allowed_dirty_vault_log("vault", [], True) is False

    # 2. Task 3.3: Read-only git validator forbids remote/ls-remote/diff/log/show and any disallowed -c/--config
    sc._validate_readonly_git_args(["-c", "core.quotepath=false", "ls-files", "-s"])
    sc._validate_readonly_git_args(["clone", "-c", "core.longpaths=true", "-b", "main", "a.bundle", "dst"])
    for bad_argv in (
        ["remote", "set-url", "origin", "https://evil.invalid/repo.git"],
        ["remote", "remove", "origin"],
        ["ls-remote", "origin", "refs/heads/main"],
        ["diff", "HEAD"],
        ["log", "-1"],
        ["show", "HEAD"],
        ["clone", "-c", "core.fsmonitor=evil", "a", "b"],
        ["clone", "-ccore.fsmonitor=evil", "a", "b"],
        ["clone", "--config", "core.fsmonitor=evil", "a", "b"],
        ["clone", "--config=core.fsmonitor=evil", "a", "b"],
        ["-c", "core.fsmonitor=evil", "status"],
        ["status", "-c"],
    ):
        with pytest.raises(ValueError, match="Refused"):
            sc._validate_readonly_git_args(bad_argv)

    # 3. Task 3.3: _FORBIDDEN_PUBLIC_PATH_PARTS includes "skills" and ".venvs"
    assert "skills" in sc._FORBIDDEN_PUBLIC_PATH_PARTS and ".venvs" in sc._FORBIDDEN_PUBLIC_PATH_PARTS
    assert sc._is_forbidden_public_rel_path("tools/skills/helper.md") is True
    assert sc._is_forbidden_public_rel_path(".venvs/desk/pyvenv.cfg") is True

    # 4. Task 3.3: Release-log predecessor rejects non-clean status and branch drift
    rows = "\n".join(
        f"{name} clean main {'a' * 9} msg -" for name in sorted(sc.EXPECTED_REGISTRY_20_NAMES)
    )
    log_txt = (
        "## Release 20261225110000 (2026-12-25 11:00:00)\n\n"
        f"```text\nREPOSITORY STATUS BRANCH COMMIT MESSAGE TAGS\n{rows}\n```\n"
    )
    parsed = sc.parse_latest_release_log_entry(log_txt)
    assert parsed is not None
    obs_ok = {n: {"commit_sha": "a" * 40, "branch": "main"} for n in sc.EXPECTED_REGISTRY_20_NAMES}
    assert sc.check_release_log_predecessor(parsed, obs_ok) == []

    dirty_parsed = sc.parse_latest_release_log_entry(
        log_txt.replace("kardenwort-desk clean main", "kardenwort-desk dirty main", 1)
    )
    assert any("non-clean status" in e for e in sc.check_release_log_predecessor(dirty_parsed, obs_ok))
    obs_wrong_branch = dict(obs_ok, **{"kardenwort-desk": {"commit_sha": "a" * 40, "branch": "feature"}})
    assert any("branch drift" in e for e in sc.check_release_log_predecessor(parsed, obs_wrong_branch))

    # 5. Task 3.1: Final-mode policy forbids skipping bundle drill, release log, or stages (100% offline)
    assert sc._collect_final_mode_policy_errors(
        "rehearsal", run_bundle_drill=False, has_release_log=False, complete_ladder=False
    ) == []
    final_errs = sc._collect_final_mode_policy_errors(
        "final", run_bundle_drill=False, has_release_log=False, complete_ladder=False
    )
    assert len(final_errs) == 3

    # 6. Task 3.4: E1 open filter never ignores write/append/create opens under sys.prefix/.pyc or int fds
    prefix_target = os.path.join(sys.prefix, "evil_write_probe.txt")
    assert qgrp._is_ignored_open_target((prefix_target, "r", 0)) is True
    assert qgrp._is_ignored_open_target(("mod.pyc", "rb", 0)) is True
    for bad_open_args in (
        (prefix_target, "w", 0),
        (prefix_target, "a", 0),
        (prefix_target, "x", 0),
        (prefix_target, "r+", 0),
        (prefix_target, None, getattr(os, "O_WRONLY", 1)),
        (prefix_target, None, getattr(os, "O_RDWR", 2)),
        ("mod.pyc", "wb", 0),
        (3, "r", 0),
        (),
    ):
        assert qgrp._is_ignored_open_target(bad_open_args) is False, bad_open_args

    # 7. Task 3.4: E7 bool-as-zero checks, holdout item_markers list[str] validation, and dead helper removal
    assert rqg._check_e7_benchmark_status(
        {"exit_code": False, "error": None, "enforce_budgets": True, "release_certifying": True}
    ) is not None
    assert rqg._check_e7_benchmark_status(
        {
            "exit_code": 0,
            "error": None,
            "enforce_budgets": True,
            "release_certifying": True,
            "firewall_violations": [],
            "firewall_violation_total": False,
        }
    ) is not None
    assert rqg._check_e7_golden_errors(
        {"firewall_violations": [], "firewall_violation_total": False, "completeness_errors": [], "error": None}
    ) is not None
    assert rqg._validate_holdout_baseline_nodes({
        "node_ids": ["t::a"],
        "total_collected": 1,
        "item_markers": {"t::a": "holdout"},
    }) is not None
    assert rqg._validate_holdout_baseline_nodes({
        "node_ids": ["t::a"],
        "total_collected": 1,
        "item_markers": {"t::a": [123]},
    }) is not None
    assert rqg._validate_holdout_baseline_nodes({
        "node_ids": ["t::a"],
        "total_collected": 1,
        "item_markers": {"t::a": ["holdout"]},
    }) is None
    for removed in (
        "_redact_public_text",
        "_check_holdout_file_integrity",
        "_pytest_has_skips",
        "_extract_pytest_counts",
        "_resolve_snapshot_release_log_text",
    ):
        assert not hasattr(rqg, removed), removed


def test_step721_phase1_windows_reserved_stems_tsv_paths_and_dead_kwarg():
    """Step 7.21 Phase 1 (Items 1, 3, 4): Windows DOS stems, v1/v2/v3 safe-path symmetry, and removed kwarg."""
    import inspect
    import json
    import kardenwort_bundle_contracts as bc
    import kardenwort_tsv_contracts as tc

    # 1. Item 3: Pure Windows reserved DOS device stem rejection across path and ZID validators
    reserved_samples = (
        "CON", "con", "PRN", "prn", "AUX", "aux", "NUL", "nul",
        "COM1", "com5", "COM9", "LPT1", "lpt4", "LPT9",
        "CON.txt", "nul.de.tsv", "COM1.txt", "Lpt9.foo.bar",
    )
    for stem in reserved_samples:
        assert bc.is_windows_reserved_device_name(stem) is True, stem
        assert bc.is_safe_path_component(stem) is False, stem
        with pytest.raises(bc.BundleContractError) as sp_exc:
            bc.validate_safe_path_component(stem, field_name="slug")
        assert sp_exc.value.error_code == "INVALID_PAYLOAD", stem

    for zid_stem in ("CON", "con", "PRN", "AUX", "nul", "COM1", "COM9", "LPT1", "LPT9"):
        with pytest.raises(bc.BundleContractError) as pz_exc:
            bc.validate_parent_session_zid(zid_stem)
        assert pz_exc.value.error_code == "INVALID_STATE", zid_stem
        with pytest.raises(tc.TsvContractError) as iz_exc:
            tc.validate_explicit_import_zid(zid_stem, field_name="session_zid")
        assert iz_exc.value.error_code == "INVALID_PAYLOAD", zid_stem

    for safe_ident in ("console", "com0", "com10", "lpt0", "lpt10", "20261225-con", "dr.smith"):
        assert bc.is_windows_reserved_device_name(safe_ident) is False, safe_ident
        assert bc.is_safe_path_component(safe_ident) is True, safe_ident
        assert bc.validate_safe_path_component(safe_ident, field_name="slug") == safe_ident

    assert bc.is_windows_reserved_device_name("") is False
    for safe_zid in ("console", "com10", "20261225-con", "20261225140001"):
        assert bc.validate_parent_session_zid(safe_zid) == safe_zid
        assert tc.validate_explicit_import_zid(safe_zid, field_name="session_zid") == safe_zid

    # 2. Item 1: v1 and v2 metadata enforce the same safe-path validation on session.slug and session.source_language
    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "Quotation",
        "WordSource",
        "WordDestination",
    ]
    rows = [["0", "1", "Das Haus.", "Haus", "Haus", "house"]]
    hdr_sha = tc.compute_tsv_headers_sha256(headers)
    row_sha = tc.compute_tsv_row_sha256(rows[0], header_count=len(headers))

    def _build_legacy_meta_line(version: int, slug_val: str, lang_val: str) -> str:
        env = {
            "version": version,
            "headers_sha256": hdr_sha,
            "row_count": 1,
            "session": {
                "slug": slug_val,
                "source_language": lang_val,
                "target_language": "en",
                "text_mode": "single",
                "source_raw_text": "Das Haus.",
            },
            "sentences": [
                {
                    "sentence_index": 1,
                    "sentence_source": "Das Haus.",
                    "sentence_destination": None,
                    "sentence_destination2": None,
                    "sentence_source_ipa": None,
                    "sentence_source_audio": None,
                    "text_provenance": None,
                }
            ],
            "rows": [
                {
                    "ordinal": 0,
                    "sentence_index": 1,
                    "token_order": 0,
                    "quotation": "Haus",
                    "lemma": "Haus",
                    "row_sha256": row_sha,
                    "word_provenance": None,
                }
            ],
        }
        if version == 2:
            env["overview_selections"] = []
        return f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env, ensure_ascii=True, separators=(',', ':'))}"

    for ver in (1, 2):
        # Valid dotted slug and BCP-47 language pass on v1 and v2
        ok_line = _build_legacy_meta_line(ver, "dr.smith", "zh-Hans")
        ok_res = tc.validate_tsv_records_for_restore([ok_line], headers, rows, session_zid="20261225140001")
        assert ok_res["desk_meta"]["session"]["slug"] == "dr.smith"
        assert ok_res["desk_meta"]["session"]["source_language"] == "zh-Hans"

        # Unsafe slug or source_language fails fast with INVALID_PAYLOAD on both v1 and v2
        for bad_slug, bad_lang in (
            ("../../v2_escaped", "de"),
            ("has space", "de"),
            ("CON", "de"),
            ("COM1.txt", "de"),
            ("a" * (bc.MAX_PATH_COMPONENT_CHARS + 1), "de"),
            ("ok-slug", "../de"),
            ("ok-slug", "LPT9"),
            ("ok-slug", "de en"),
        ):
            bad_line = _build_legacy_meta_line(ver, bad_slug, bad_lang)
            with pytest.raises(tc.TsvContractError) as leg_exc:
                tc.validate_tsv_records_for_restore([bad_line], headers, rows, session_zid="20261225140001")
            assert leg_exc.value.error_code == "INVALID_PAYLOAD", (ver, bad_slug, bad_lang)

    # 3. Item 1: v3 writer (_build_meta_session_obj / build_desk_tsv_metadata_comment) fails fast with INVALID_STATE
    base_sess = {
        "slug": "safe-slug",
        "source_language": "de",
        "target_language": "en",
        "text_mode": "single",
        "source_raw_text": "Das Haus.",
    }
    base_sent = {
        "sentence_index": 1,
        "sentence_source": "Das Haus.",
        "sentence_destination": None,
        "sentence_destination2": None,
        "sentence_source_ipa": None,
        "sentence_source_audio": None,
        "text_provenance": None,
    }
    base_word = {
        "sentence_index": 1,
        "token_order": 0,
        "quotation": "Haus",
        "inflected_form": None,
        "lemma": "Haus",
        "pos": None,
        "gender": None,
        "morphology": None,
        "ipa": None,
        "word_destination": "house",
        "word_destination_inflected": None,
        "selected": 0,
        "leitner_box": 1,
        "leitner_due": None,
        "deck": None,
        "classification_oxford": None,
        "classification_goethe": None,
        "word_provenance": None,
        "extra_fields": {},
    }
    # 3. Item 1 (Owner Option 1): HTTP TSV metadata emission preserves historical Unicode/quoted slugs while ingest
    # validation still rejects unsafe v3 session.slug and session.source_language fail-fast with INVALID_PAYLOAD
    for compat_patch in (
        {"slug": ""},
        {"slug": None},
        {"slug": 'привет"мир'},
        {"source_language": ""},
        {"source_language": None},
    ):
        ok_comment = tc.build_desk_tsv_metadata_comment(
            session=dict(base_sess, **compat_patch),
            sentences=[base_sent],
            words=[base_word],
            headers=headers,
            data_rows=rows,
        )
        assert ok_comment.startswith(tc.DESK_TSV_META_PREFIX)

    quoted_v3_comment = tc.build_desk_tsv_metadata_comment(
        session=dict(base_sess, slug='привет"мир'),
        sentences=[base_sent],
        words=[base_word],
        headers=headers,
        data_rows=rows,
    )
    with pytest.raises(tc.TsvContractError) as reimp_exc:
        tc.validate_tsv_records_for_restore([quoted_v3_comment], headers, rows, session_zid="20261225140001")
    assert reimp_exc.value.error_code == "INVALID_PAYLOAD"

    # 4. Item 4: sanitize_translation_fn removed from build_desk_tsv_metadata_comment
    assert "sanitize_translation_fn" not in inspect.signature(tc.build_desk_tsv_metadata_comment).parameters
    with pytest.raises(TypeError):
        tc.build_desk_tsv_metadata_comment(
            session=base_sess,
            sentences=[base_sent],
            words=[base_word],
            headers=headers,
            data_rows=rows,
            sanitize_translation_fn=lambda v: v,
        )


def test_step721_phase2_e7_helpers_and_snapshot_exact_type_and_final_policy_guards():
    """Step 7.21 Phase 2 (Items 6-7): _run_e7 helpers, exact non-bool int/bool checks, and final-mode policy."""
    from scripts import run_quality_gate as rqg
    from scripts import snapshot_check as sc

    # 1. Item 6: Decomposed _run_e7 helpers are present and callable
    for fn_name in ("_resolve_e7_base_dir", "_build_e7_steps", "_execute_e7_steps", "_run_e7"):
        assert callable(getattr(rqg, fn_name, None)), fn_name

    # 2. Item 7: Exact non-bool int and exact bool helpers reject Python bool/int coercion
    for ok_int in (0, 1, -1, 42):
        assert sc._is_exact_int(ok_int) is True, ok_int
    for bad_int in (True, False, 1.0, 0.0, "1", None):
        assert sc._is_exact_int(bad_int) is False, bad_int

    assert sc._is_zero_int(0) is True
    for bad_zero in (False, True, 0.0, "0", 1, None):
        assert sc._is_zero_int(bad_zero) is False, bad_zero

    assert sc._both_exact_bool(True, True, True) is True
    assert sc._both_exact_bool(False, False, False) is True
    for a, b, exp in (
        (1, True, True),
        (True, 1, True),
        (1, 1, True),
        (0, False, False),
        (False, 0, False),
        (0, 0, False),
    ):
        assert sc._both_exact_bool(a, b, exp) is False, (a, b, exp)

    # 3. Item 7: _check_verdict_artifact_fields rejects schema_version=True/1.0/"1"
    desk_sha = "a" * 40
    vault_sha = "b" * 40
    heads = {"kardenwort-desk": (desk_sha, "c" * 40), "vault": (vault_sha, "d" * 40)}
    base_receipt = {"run_id": "snap-final-test"}
    base_verdict = {
        "schema_version": 1,
        "verdict": "GREEN",
        "auditor_evidence_zid": "20261225150000",
        "recorded_at": "2026-12-25T15:00:00+00:00",
        "run_id": "snap-final-test",
        "manifest_sha256": "m" * 64,
        "receipt_sha256": "r" * 64,
        "desk_commit_sha": desk_sha,
        "vault_commit_sha": vault_sha,
    }
    assert sc._check_verdict_artifact_fields(
        base_verdict,
        manifest_sha="m" * 64,
        receipt_sha="r" * 64,
        receipt=base_receipt,
        current_candidate_heads=heads,
    ) == []
    for bad_sv in (True, False, 1.0, "1", 2, None):
        errs = sc._check_verdict_artifact_fields(
            dict(base_verdict, schema_version=bad_sv),
            manifest_sha="m" * 64,
            receipt_sha="r" * 64,
            receipt=base_receipt,
            current_candidate_heads=heads,
        )
        assert any("schema_version" in e for e in errs), (bad_sv, errs)

    # 4. Item 7: _bundle_entry_matches rejects ok=1, fsck_rc=False, non-mappings; remote proof helpers removed
    good_br = {"ok": True, "fsck_rc": 0, "verified_commit_sha": desk_sha, "verified_tree_sha": "c" * 40}
    assert sc._bundle_entry_matches(good_br, desk_sha, "c" * 40) is True
    for bad_br in (
        dict(good_br, ok=1),
        dict(good_br, fsck_rc=False),
        dict(good_br, fsck_rc=0.0),
        None,
        "bad",
    ):
        assert sc._bundle_entry_matches(bad_br, desk_sha, "c" * 40) is False, bad_br

    assert not hasattr(sc, "run_readonly_remote_head_proof")
    assert not hasattr(sc, "_remote_entry_matches")
    assert "ls-remote" not in sc._ALLOWED_GIT_SUBCOMMANDS

    # 5. Item 7: _verify_detached_mode_and_finalization rejects finalized=1 and provisional=0
    good_m = {"mode": "final", "finalized": True, "provisional": False, "run_id": "run-1"}
    good_r = {"mode": "final", "finalized": True, "provisional": False, "run_id": "run-1"}
    assert sc._verify_detached_mode_and_finalization(good_m, good_r, "final") == []
    for m_patch, r_patch, expect_substr in (
        ({"finalized": 1}, {}, "unfinalized"),
        ({}, {"finalized": 1}, "unfinalized"),
        ({"provisional": 0}, {}, "provisional"),
        ({}, {"provisional": 0}, "provisional"),
    ):
        errs = sc._verify_detached_mode_and_finalization(
            dict(good_m, **m_patch), dict(good_r, **r_patch), "final"
        )
        assert any(expect_substr in e for e in errs), (m_patch, r_patch, errs)

    # 6. Item 7: _collect_final_mode_policy_errors enforces 3 final-mode invariants; root vault release log allowed
    assert sc._collect_final_mode_policy_errors(
        "rehearsal",
        run_bundle_drill=True,
        has_release_log=True,
        complete_ladder=True,
    ) == []
    assert sc._collect_final_mode_policy_errors(
        "final",
        run_bundle_drill=True,
        has_release_log=True,
        complete_ladder=True,
    ) == []
    all_final_errs = sc._collect_final_mode_policy_errors(
        "final",
        run_bundle_drill=False,
        has_release_log=False,
        complete_ladder=False,
    )
    assert len(all_final_errs) == 3
    assert sc._is_allowed_dirty_vault_log("vault", [" M multi-repo-sync.md"], True) is True
    assert sc._is_allowed_dirty_vault_log("vault", [" M multi-repo-sync.md", "?? extra.md"], True) is False

    # 7. Fail-fast pre-stage proofs and zero redundant triple-runs (strictly 100% offline ladder)
    assert sc.REQUIRED_CERTIFYING_STAGES == (
        "entropy", "E0", "E1", "E2", "E5", "combined", "clone", "holdout", "E7",
    )
    assert sc._pre_stage_proofs_failed({"ok": False}, {"ok": True}, run_bundle_drill=False) is True
    assert sc._pre_stage_proofs_failed({"ok": True}, {"ok": False}, run_bundle_drill=True) is True
    assert sc._pre_stage_proofs_failed({"ok": True}, {"ok": False}, run_bundle_drill=False) is False


def test_step722_phase2_save_target_and_selector_pure_contracts() -> None:
    """Step 7.22 Phase 2: Pure E1 contracts for exact-key Save routing and strict selector parsing."""
    import kardenwort_bundle_contracts as bc

    # 1. Exact session key vs genuine file classification (zero prefix extraction or fallback)
    assert bc.resolve_save_session_target("20261225224309") == ("session", "20261225224309")
    assert bc.resolve_save_session_target("20261225224309-1") == ("session", "20261225224309-1")
    assert bc.resolve_save_session_target("lesson") == ("session", "lesson")
    assert bc.resolve_save_session_target("project_7") == ("session", "project_7")
    assert bc.resolve_save_session_target("Lesson_One", explicit_session_key=True) == ("session", "Lesson_One")
    assert bc.resolve_save_session_target("results/20261225224309-demo.en.tsv") == ("file", None)
    assert bc.resolve_save_session_target("20261225224309-demo.en.tsv") == ("file", None)
    for bad_key in ("", "00000000000000", "bad/key", "CON", "a b", 123, None):
        with pytest.raises(bc.BundleContractError):
            bc.resolve_save_session_target(bad_key, explicit_session_key=True)

    # 2. Strict selector integer & word_id/id alias agreement
    assert bc.parse_word_id_aliases({"word_id": 5, "id": "5"}) == 5
    assert bc.parse_word_id_aliases({"id": 7}) == 7
    assert bc.parse_word_id_aliases({}) is None
    with pytest.raises(bc.BundleContractError):
        bc.parse_word_id_aliases({"word_id": 5, "id": 6})
    for bad_id in (True, False, 0, -1, 1.5, "", "abc", "0", "-5", []):
        with pytest.raises(bc.BundleContractError):
            bc.parse_word_id_aliases({"word_id": bad_id})
        with pytest.raises(bc.BundleContractError):
            bc.parse_word_id_aliases({"id": bad_id})

    # 3. Optional target_lemma strict string validation
    assert bc.parse_optional_target_lemma("  Haus ") == "haus"
    assert bc.parse_optional_target_lemma("   ") is None
    assert bc.parse_optional_target_lemma(None) is None
    for bad_lem in (123, True, ["a"], {"a": 1}):
        with pytest.raises(bc.BundleContractError):
            bc.parse_optional_target_lemma(bad_lem)


def test_step722_phase3_working_study_and_transfer_tsv_pure_contracts() -> None:
    """Step 7.22 Phase 3 (Task 3.2/3.4): Lossless working TSV, study formatting, and transfer classification."""
    import kardenwort_tsv_contracts as tc

    # 1. Lossless working round-trip: CR/LF/CRLF, tabs, quotes, Unicode, preamble, comment-like data, unknown cols
    comments = ["# preamble-a", "# preamble-b"]
    headers = ["#HashHeader", "WordSource", "WordDestination", "Note", "UnknownExtra"]
    rows = [
        [
            "#row-comment-like",
            "alpha",
            "alpha-tr",
            'line1\nline2\r\nline3\rlone-cr\ttab "quoted" Привет 日本語',
            "[Error] use the red key",
        ],
        [
            "plain",
            "beta",
            "[Error] Google timeout",
            "[Error] keep literal note",
            "extra-val",
        ],
    ]
    raw_crlf_bom = tc.serialize_logical_tsv(
        comments, headers, rows, line_ending="\r\n", include_bom=True
    ).encode("utf-8")
    has_bom, eol = tc.detect_tsv_file_conventions(raw_crlf_bom)
    assert has_bom is True and eol == "\r\n"

    classified = tc.classify_tsv_bytes(raw_crlf_bom)
    assert classified["kind"] == "plain_working"
    assert classified["version"] is None
    assert classified["comments"] == comments
    assert classified["headers"] == headers
    assert classified["data_rows"] == rows

    # 2. Study TSV confines flattening to study output & marker stripping strictly to mapped translation cols
    study_text = tc.serialize_study_tsv(headers, rows, sanitize_translations=True)
    study_lines = study_text.splitlines()
    assert len(study_lines) == 3  # header + 2 single-line data rows
    c_s, h_s, r_s = tc.parse_logical_tsv_stream(study_text)
    assert c_s == [] and h_s == headers
    assert "\n" not in r_s[0][3] and "\r" not in r_s[0][3]
    assert r_s[0][4] == "[Error] use the red key"  # non-translation column preserved
    assert r_s[1][2] == ""  # mapped WordDestination stored translation failure cleared
    assert r_s[1][3] == "[Error] keep literal note"  # non-translation Note preserved

    # 3. Transfer classification fails closed on corrupt, duplicate, or unsupported future version envelopes
    v3_meta = tc.build_desk_tsv_metadata_comment(
        session={
            "zid": "20261225230150", "slug": "demo",
            "source_language": "de", "target_language": "ru", "text_mode": "single",
        },
        sentences=[{"sentence_index": 1, "sentence_source": "Haus."}],
        headers=["SentenceSourceIndex", "TokenOrder", "Quotation", "WordSource", "WordDestination"],
        data_rows=[["1", "0", "Haus", "Haus", "dom"]],
        words=[{
            "sentence_index": 1, "token_order": 0, "quotation": "Haus",
            "lemma": "Haus", "word_destination": "dom", "selected": 0, "leitner_box": 1,
        }],
    )
    v3_bytes = tc.serialize_logical_tsv(
        [v3_meta],
        ["SentenceSourceIndex", "TokenOrder", "Quotation", "WordSource", "WordDestination"],
        [["1", "0", "Haus", "Haus", "dom"]],
    ).encode("utf-8")
    v3_cls = tc.classify_tsv_bytes(v3_bytes)
    assert v3_cls["kind"] == "versioned_transfer" and v3_cls["version"] == 3

    for bad_bytes in (
        v3_bytes.replace(b"dom", b"BAD", 1),
        (v3_meta + "\n").encode("utf-8") + v3_bytes,
        v3_bytes.replace(b'"version":3', b'"version":4', 1),
        b"# kardenwort-desk-tsv-meta: {not-json}\nWordSource\nHaus\n",
    ):
        with pytest.raises(tc.TsvContractError):
            tc.classify_tsv_bytes(bad_bytes)


def test_step722_phase4_bounded_export_destination_policy_pure_contracts() -> None:
    """Step 7.22 Phase 4 (Task 4.2): Bounded distinct export destination policy and owner digest separation."""
    import kardenwort_tsv_contracts as tc

    # 1. Ambiguous Cat/Dog concatenation & case-only differences produce distinct contained destinations
    p_cat = tc.plan_session_export_destination("lesson-one", "test", "en")
    p_dog = tc.plan_session_export_destination("lesson", "one-test", "en")
    p_case = tc.plan_session_export_destination("Lesson", "one-test", "en")
    assert p_cat["mode"] == "owner_contained" and p_dog["mode"] == "owner_contained"
    assert len({p_cat["rel_parts"], p_dog["rel_parts"], p_case["rel_parts"]}) == 3
    assert p_cat["basename"].endswith(".en.tsv") and p_dog["basename"].endswith(".en.tsv")

    # Same-owner repeat call is 100% deterministic
    assert tc.plan_session_export_destination("lesson-one", "test", "en") == p_cat

    # 2. Unambiguous 14-digit ZID preserves legacy flat name; suffixed twin uses distinct owner_contained path
    p_14 = tc.plan_session_export_destination("20261225231001", "1-fox", "en")
    p_twin = tc.plan_session_export_destination("20261225231001-1", "fox", "en")
    assert p_14["mode"] == "legacy_flat" and p_14["rel_parts"] == ("20261225231001-1-fox.en.tsv",)
    assert p_twin["mode"] == "owner_contained" and p_twin["rel_parts"] != p_14["rel_parts"]
    assert p_twin["basename"].startswith("20261225231001") and p_twin["basename"].endswith(".en.tsv")

    # 3. Overlength 128-char ZID + 128-char slug stays bounded; unsafe prefix/slug/lang fails closed
    p_long = tc.plan_session_export_destination("z" * 128, "s" * 128, "de")
    assert p_long["mode"] == "owner_contained" and len(p_long["basename"]) <= 140
    for bad_args in (
        ("20261225231001", 'bad"slug', "de", ""),
        ("20261225231001", "ok", "de", "../escape_"),
        ("20261225231001", "ok", "CON", ""),
        ("CON", "ok", "de", ""),
    ):
        with pytest.raises(tc.TsvContractError):
            tc.plan_session_export_destination(*bad_args)

    # 4. Detached import rel parts are bounded and contained
    det = tc.plan_detached_import_rel_parts("op_12345_abcdef", "20261225231001-fox.en.tsv")
    assert det == ("_kardenwort_exports", "detached_import", "op_12345_abcdef", "20261225231001-fox.en.tsv")


def test_step723_phase2_d1_strict_selectors_flags_lemmas_and_tsv_undo_pure_contracts() -> None:
    """Step 7.23 Phase 2 (Task 2.2): Pure E1 contracts for D1 flags, lemmas, sentence agreement, and Undo."""
    import kardenwort_bundle_contracts as bc

    # 1. Existing parse_optional_target_lemma("   ") is None preserved; strict boundary parser rejects blanks
    assert bc.parse_optional_target_lemma("   ") is None
    assert bc.parse_optional_target_lemma(None) is None
    assert bc.parse_strict_supplied_target_lemma(None) is None
    assert bc.parse_strict_supplied_target_lemma("  Haus ") == "haus"
    assert bc.parse_strict_supplied_target_lemma("u\u0308ber") == "\u00fcber"
    assert bc.normalize_lemma_key("U\u0308ber ") == "\u00fcber"
    assert bc.normalize_lemma_key(None) == ""
    for bad_lem in ("", "   ", "\t\n", 123, True, False, ["a"], {"a": 1}):
        with pytest.raises(bc.BundleContractError) as lem_exc:
            bc.parse_strict_supplied_target_lemma(bad_lem)
        assert lem_exc.value.error_code == "INVALID_PAYLOAD"

    # 2. Strict boolean flag parsing (never coercing "false", 0, 1)
    assert bc.parse_strict_bool_flag(True, field_name="value") is True
    assert bc.parse_strict_bool_flag(False, field_name="value") is False
    for bad_flag in (None, "false", "true", "0", "1", 0, 1, [], {}):
        with pytest.raises(bc.BundleContractError) as flag_exc:
            bc.parse_strict_bool_flag(bad_flag, field_name="value")
        assert flag_exc.value.error_code == "INVALID_PAYLOAD"

    assert bc.parse_optional_bool_flag(None, field_name="overview") is False
    assert bc.parse_optional_bool_flag(None, field_name="overview", default=True) is True
    assert bc.parse_optional_bool_flag(True, field_name="overview") is True
    assert bc.parse_optional_bool_flag(False, field_name="overview") is False
    for bad_ov in ("false", "true", 0, 1, "", []):
        with pytest.raises(bc.BundleContractError) as ov_exc:
            bc.parse_optional_bool_flag(bad_ov, field_name="overview")
        assert ov_exc.value.error_code == "INVALID_PAYLOAD"

    # 3. Effective sentence agreement rejects positive contradictions unconditionally (overview True or False)
    assert bc.resolve_effective_sentence_selector(0, 2, True) == (0, 2, True, 2)
    assert bc.resolve_effective_sentence_selector(0, 2, False) == (0, 2, False, 2)
    assert bc.resolve_effective_sentence_selector(0, None, None) == (0, None, False, None)
    assert bc.resolve_effective_sentence_selector(None, 2, False) == (None, 2, False, 2)
    assert bc.resolve_effective_sentence_selector(2, 2, True) == (2, 2, True, 2)
    assert bc.resolve_effective_sentence_selector(2, 2, False) == (2, 2, False, 2)
    assert bc.resolve_effective_sentence_selector(None, None, None) == (None, None, False, None)
    for bad_combo in (
        (1, 2, True),
        (1, 2, False),
        (1, 2, None),
        (1, 2, "false"),
        (1, 0, True),
        (0, 0, False),
        (True, 1, False),
        (1, False, True),
        (-1, None, False),
    ):
        with pytest.raises(bc.BundleContractError) as sent_exc:
            bc.resolve_effective_sentence_selector(*bad_combo)
        assert sent_exc.value.error_code == "INVALID_PAYLOAD", bad_combo

    # 4. Save deltas batch validation preserves [] and rejects non-list / non-dict
    assert list(bc.validate_save_deltas_batch([])) == []
    assert len(bc.validate_save_deltas_batch([{"row_id": 0}])) == 1
    for bad_batch in (None, "[]", 123, {}, ["not-dict"], [{"ok": 1}, None]):
        with pytest.raises(bc.BundleContractError) as b_exc:
            bc.validate_save_deltas_batch(bad_batch)
        assert b_exc.value.error_code == "INVALID_PAYLOAD", bad_batch

    # 5. Multi-row TSV Undo reconstruction against final length (including deleted tail row in reverse order)
    rem = [["0", "1", "bei"], ["1", "1", "Haus"]]
    rec_tail = {"row_id": 3, "values": ["2", "1", "Baum"]}
    rec_mid = {"row_id": 1, "values": ["0", "1", "der"]}
    reconstructed = bc.reconstruct_tsv_undo_rows(rem, [rec_tail, rec_mid])
    assert reconstructed == [
        ["0", "1", "bei"],
        ["0", "1", "der"],
        ["1", "1", "Haus"],
        ["2", "1", "Baum"],
    ]
    for bad_restores in (
        [rec_mid, rec_mid],  # duplicate position
        [{"row_id": 4, "values": ["x"]}],  # impossible gap beyond final_len=3
        [{"row_id": True, "values": ["x"]}],  # bool row_id
        [{"row_id": -1, "values": ["x"]}],  # negative row_id
        [{"row_id": 0, "values": "not-list"}],  # non-list values
        [{"row_id": 0, "values": [123]}],  # non-string cell
        ["not-a-mapping"],
    ):
        with pytest.raises(bc.BundleContractError) as u_exc:
            bc.reconstruct_tsv_undo_rows(rem, bad_restores)
        assert u_exc.value.error_code == "INVALID_PAYLOAD", bad_restores

    # 6. SQLite Undo record shape & strict non-boolean integer columns
    allowed = frozenset({
        "id", "session_zid", "sentence_index", "token_order", "quotation", "lemma",
        "word_destination", "selected", "leitner_box", "extra_fields",
    })
    good_rec = {
        "id": 10, "session_zid": "20261226024227", "sentence_index": 1, "token_order": 0,
        "quotation": "Cat", "lemma": "Cat", "word_destination": "kot",
        "selected": 0, "leitner_box": 1, "extra_fields": None, "_overview_selected": True,
    }
    assert bc.validate_sqlite_restore_record_shape(
        good_rec, session_zid="20261226024227", allowed_columns=allowed
    ) == good_rec
    for bad_rec in (
        "not-dict",
        dict(good_rec, session_zid="other"),
        dict(good_rec, unknown_col="x"),
        dict(good_rec, _overview_selected="true"),
        dict(good_rec, sentence_index=True),
        dict(good_rec, token_order=False),
        dict(good_rec, id=True),
        dict(good_rec, selected=True),
        dict(good_rec, selected=2),
        dict(good_rec, leitner_box=0),
        dict(good_rec, leitner_box=True),
        {k: v for k, v in good_rec.items() if k != "quotation"},
        {k: v for k, v in good_rec.items() if k != "lemma"},
        dict(good_rec, word_destination=123),
    ):
        with pytest.raises(bc.BundleContractError) as sr_exc:
            bc.validate_sqlite_restore_record_shape(
                bad_rec, session_zid="20261226024227", allowed_columns=allowed
            )
        assert sr_exc.value.error_code == "INVALID_PAYLOAD", bad_rec


def test_step723_phase3_d2_owner_tuples_bounded_paths_and_utf16_budgets_pure_contracts() -> None:
    """Step 7.23 Phase 3 (Task 3.2): Pure E1 contracts for D2 owner tuples, pairs, and UTF-16 budgets."""
    import kardenwort_tsv_contracts as tc

    # 1. Backward-compatible signatures preserved + distinct db_identity separation
    p_default = tc.plan_session_export_destination("20261226024227", "lesson", "en")
    p_db_a = tc.plan_session_export_destination("20261226024227", "lesson", "en", db_identity="c:/db_a/kw.db")
    p_db_b = tc.plan_session_export_destination("20261226024227", "lesson", "en", db_identity="c:/db_b/kw.db")
    assert p_default["mode"] == "legacy_flat" and p_default["rel_parts"] == ("20261226024227-lesson.en.tsv",)
    assert p_db_a["owner"]["db_identity"] == "c:/db_a/kw.db"
    assert p_db_b["owner"]["db_identity"] == "c:/db_b/kw.db"
    assert p_db_a["owner_digest"] != p_db_b["owner_digest"]
    assert p_db_a["owner_rel_parts"] != p_db_b["owner_rel_parts"]
    assert p_db_a["owner_rel_parts"][:2] == ("_kardenwort_exports", "session")
    assert tc.plan_detached_import_rel_parts("op_1", "20261226024227-lesson.en.tsv") == (
        "_kardenwort_exports", "detached_import", "op_1", "20261226024227-lesson.en.tsv"
    )

    # Case sensitivity & prefixes & namespaces remain strictly distinct
    p_lo = tc.plan_session_export_destination("lesson", "s", "en", "", db_identity="db1")
    p_hi = tc.plan_session_export_destination("Lesson", "s", "en", "", db_identity="db1")
    p_pref = tc.plan_session_export_destination("lesson", "s", "en", "fav_", db_identity="db1")
    p_tmp = tc.plan_session_export_destination("lesson", "s", "en", "", save_to_favorites=False, db_identity="db1")
    assert len({
        p_lo["owner_rel_parts"], p_hi["owner_rel_parts"], p_pref["owner_rel_parts"], p_tmp["owner_rel_parts"]
    }) == 4

    # 2. Working TSV + paired companion TXT planning (shared owner dir and matching bounded stems)
    w_a = tc.plan_tsv_working_export_destination(
        "20261226024227-lesson.en.tsv",
        canonical_source_path="c:/dira/20261226024227-lesson.en.tsv",
        lang="en",
        fav_prefix="",
        save_to_favorites=True,
        companion_source_basename="20261226024227-lesson.en.txt",
        companion_canonical_source_path="c:/dira/20261226024227-lesson.en.txt",
    )
    w_b = tc.plan_tsv_working_export_destination(
        "20261226024227-lesson.en.tsv",
        canonical_source_path="c:/dirb/20261226024227-lesson.en.tsv",
        lang="en",
        fav_prefix="",
        save_to_favorites=True,
        companion_source_basename="20261226024227-lesson.en.txt",
        companion_canonical_source_path="c:/dirb/20261226024227-lesson.en.txt",
    )
    assert w_a["mode"] == "legacy_flat" and len(w_a["members"]) == 2
    assert w_a["owner_digest"] != w_b["owner_digest"]
    assert w_a["study"]["owner_rel_parts"][:-1] == w_a["companion"]["owner_rel_parts"][:-1]
    assert w_a["study"]["owner_basename"][:-4] == w_a["companion"]["owner_basename"][:-4]
    assert w_a["study"]["owner_rel_parts"] != w_b["study"]["owner_rel_parts"]
    assert w_a["companion"]["owner_rel_parts"] != w_b["companion"]["owner_rel_parts"]
    assert w_a["study"]["owner"]["kind"] == "tsv_working"
    assert w_a["companion"]["owner"]["kind"] == "companion_txt"

    # Disabled Favorites uses temp namespace and omits companion
    w_nofav = tc.plan_tsv_working_export_destination(
        "20261226024227-lesson.en.tsv",
        canonical_source_path="c:/dira/20261226024227-lesson.en.tsv",
        lang="en",
        save_to_favorites=False,
        companion_source_basename="20261226024227-lesson.en.txt",
        companion_canonical_source_path="c:/dira/20261226024227-lesson.en.txt",
    )
    assert w_nofav["companion"] is None and w_nofav["study"]["owner"]["namespace"] == "temp"
    assert w_nofav["study"]["basename"].startswith("temp_import_")

    # 3. Project deck paired planning (project_tsv + project_json share owner dir & bounded stem)
    proj_a = tc.plan_project_deck_export_destination(7, "book-one", "de", db_identity="c:/db_a/kw.db")
    proj_b = tc.plan_project_deck_export_destination(7, "book-one", "de", db_identity="c:/db_b/kw.db")
    assert proj_a["mode"] == "legacy_flat"
    assert proj_a["tsv"]["rel_parts"] == ("7-book-one.de.tsv",)
    assert proj_a["json"]["rel_parts"] == ("7-book-one.de.json",)
    assert proj_a["owner_digest"] != proj_b["owner_digest"]
    assert proj_a["tsv"]["owner_rel_parts"][:-1] == proj_a["json"]["owner_rel_parts"][:-1]
    assert proj_a["tsv"]["owner_basename"][:-4] == proj_a["json"]["owner_basename"][:-5]
    assert proj_a["tsv"]["owner"]["component"] == "project_tsv"
    assert proj_a["json"]["owner"]["component"] == "project_json"

    # 4. Windows 250-unit UTF-16 budget including supplementary Unicode characters (2 UTF-16 units per char)
    sup = "\U0001f600"
    assert len(sup) == 1 and tc.utf16_code_unit_len(sup) == 2
    assert tc.validate_windows_utf16_path_budget("C:\\" + ("a" * 247), label="test") == 250
    with pytest.raises(tc.TsvContractError):
        tc.validate_windows_utf16_path_budget("C:\\" + ("a" * 248), label="test")
    # 125 supplementary chars = 250 UTF-16 units (+ "C:\\" = 253 > 250) MUST fail even though len() == 128!
    sup_path = "C:\\" + (sup * 125)
    assert len(sup_path) == 128
    with pytest.raises(tc.TsvContractError):
        tc.validate_windows_utf16_path_budget(sup_path, label="supplementary")
    # Overlength supplementary slug forces owner_contained with bounded ASCII stem & preserved lang suffix
    sup_slug = sup * 100
    assert len(sup_slug) == 100 and tc.utf16_code_unit_len(sup_slug) == 200
    p_sup = tc.plan_session_export_destination("20261226024227", sup_slug, "en")
    assert p_sup["mode"] == "owner_contained"
    assert p_sup["basename"].endswith(".en.tsv")
    assert tc.utf16_code_unit_len(p_sup["basename"]) <= 140
    # Paired working TSV with overlength supplementary basename moves BOTH TSV and TXT to owner_contained
    w_sup = tc.plan_tsv_working_export_destination(
        f"20261226024227-{sup * 95}.en.tsv",
        canonical_source_path="c:/dira/sup.en.tsv",
        lang="en",
        companion_source_basename=f"20261226024227-{sup * 95}.en.txt",
        companion_canonical_source_path="c:/dira/sup.en.txt",
    )
    assert w_sup["mode"] == "owner_contained"
    assert w_sup["study"]["mode"] == "owner_contained" and w_sup["companion"]["mode"] == "owner_contained"
    assert w_sup["study"]["basename"].endswith(".en.tsv") and w_sup["companion"]["basename"].endswith(".en.txt")

    # 5. Private metadata path planning emits zero .tsv/.json/.txt/.kwtmp extensions
    for kind, expected_ext in (
        ("proof", ".kwmeta"),
        ("pending", ".kwpend"),
        ("staging", ".kwstage"),
        ("journal", ".kwjournal"),
        ("backup", ".kwbak"),
    ):
        rel = tc.plan_private_metadata_rel_parts(kind, "abc123")
        assert rel[:2] == ("_kardenwort_exports", ".m")
        assert rel[-1].endswith(expected_ext)
        assert not rel[-1].endswith((".tsv", ".json", ".txt", ".tmp"))
    with pytest.raises(tc.TsvContractError):
        tc.plan_private_metadata_rel_parts("unknown_kind", "abc")
    with pytest.raises(tc.TsvContractError):
        tc.plan_private_metadata_rel_parts("proof", "../escape")


def test_step723_phase4_d3_language_and_detached_basename_pure_contracts() -> None:
    """Step 7.23 Phase 4 (D3): Pure E1 contracts for export language validation and bounded detached basenames."""
    import kardenwort_tsv_contracts as tc

    assert tc.validate_optional_export_language(None) is None
    assert tc.validate_optional_export_language("en") == "en"
    assert tc.validate_optional_export_language("  DE ") == "de"
    assert tc.validate_optional_export_language("zh-CN") == "zh-cn"
    for bad_lang in ("", "   ", 42, True, ["en"], "../evil", "en/de", "a", "en bad"):
        with pytest.raises(tc.TsvContractError) as exc:
            tc.validate_optional_export_language(bad_lang)
        assert exc.value.error_code == "INVALID_PAYLOAD", bad_lang

    short_name = "20261226024227-lesson.en.tsv"
    assert tc.bound_detached_import_basename(short_name, max_utf16_units=80) == short_name

    long_tsv = f"temp_import_20261226024227-{'word' * 30}.de.tsv"
    bounded_tsv = tc.bound_detached_import_basename(long_tsv, max_utf16_units=64)
    assert tc.utf16_code_unit_len(bounded_tsv) <= 64
    assert bounded_tsv.startswith("temp_import_20261226024227-")
    assert bounded_tsv.endswith(".de.tsv")

    long_proj_tsv = f"12-{'chapter' * 20}.en.tsv"
    bounded_proj = tc.bound_detached_import_basename(long_proj_tsv, max_utf16_units=56)
    assert tc.utf16_code_unit_len(bounded_proj) <= 56
    assert bounded_proj.startswith("12-") and bounded_proj.endswith(".en.tsv")


def test_step723_phase5_d4_overview_membership_and_comparison_pure_contracts() -> None:
    """Step 7.23 Phase 5 (D4): Pure E1 contracts for sparse Overview planning, slot helpers, and comparison diffs."""
    import kardenwort_bundle_contracts as bc
    import kardenwort_overview_membership as om
    import kardenwort_tsv_contracts as tc

    # 1. Pure Overview slot helpers (partial vs whole, collisions, NFC, entry matching)
    slot_map = {(1, 0): frozenset({"der"}), (1, 1): None}
    assert om.has_partial_slots(slot_map) is True
    assert om.has_partial_slots({(1, 1): None}) is False
    assert om.is_word_selected(slot_map, 1, 0, "Der") is True
    assert om.is_word_selected(slot_map, 1, 0, "bei") is False
    assert om.is_word_selected(slot_map, 1, 1, "Haus") is True
    assert om.is_word_selected(slot_map, 2, 0, "der") is False

    entries = om.slot_map_to_entries(slot_map)
    assert entries == [(1, 0, "der"), (1, 1)]
    entry_set = set(entries)
    assert om.entry_matches_row(entry_set, 1, 0, "der") is True
    assert om.entry_matches_row(entry_set, 1, 0, "bei") is False
    assert om.entry_matches_row(entry_set, 1, 1, "Haus") is True

    assert om.has_lemma_collision(["bei", "der"]) is False
    assert om.has_lemma_collision(["der", "der"]) is True
    assert om.has_lemma_collision(["", "der"]) is True
    assert om.has_lemma_collision([""]) is False

    # 2. Pure NFC normalization in bundle uniqueness checks rejects NFC+NFD collision at shared slot
    nfc_lem = "\u00fcber"
    nfd_lem = "u\u0308ber"
    assert bc.normalize_lemma_key(nfc_lem) == bc.normalize_lemma_key(nfd_lem)
    with pytest.raises(bc.BundleContractError) as col_exc:
        bc.validate_unique_occurrence_coords(
            [(1, 0, nfc_lem, "über"), (1, 0, nfd_lem, "über")],
            "20261226060001",
        )
    assert col_exc.value.error_code == "INVALID_STATE"

    # 3. Pure PersistencePlan sparse sibling insertion preserves S_old without widening
    plan = bc.plan_session_bundle_persistence(
        session={"zid": "20261226060001", "slug": "beim", "source_language": "de", "source_raw_text": "Beim."},
        sentences=None,
        words=[
            {
                "sentence_index": 1, "token_order": 0, "quotation": "Beim",
                "lemma": "bei", "word_destination": "at", "selected": 0,
            },
        ],
        save_mode=bc.SAVE_MODE_SPARSE,
        insert_only=False,
        existing_session={
            "zid": "20261226060001", "slug": "beim", "source_language": "de",
            "target_language": "ru", "text_mode": "single", "source_raw_text": "Beim.",
            "synthesized_project_id": None, "created_at": "2026-12-26T00:00:00Z",
        },
        existing_sentences_by_idx={1: {"sentence_index": 1, "sentence_source": "Beim."}},
        existing_words=[
            {
                "id": 10, "session_zid": "20261226060001", "sentence_index": 1, "token_order": 0,
                "quotation": "Beim", "lemma": "der", "word_destination": "the", "selected": 0,
            },
        ],
        existing_overview_coords={(1, 0)},
        existing_overview_membership={(1, 0): None},
        now_iso="2026-12-26T00:01:00Z",
    )
    assert plan.overview_coords_to_delete == ()
    assert plan.overview_slots_to_reconcile == ((1, 0, ("der",)),)

    # 4. Pure comparison report detects member-level diff at identical (1, 0) slot
    base_bundle = {
        "session": {
            "zid": "20261226060001", "slug": "beim", "source_language": "de",
            "target_language": "ru", "text_mode": "single", "source_raw_text": "Beim.",
        },
        "sentences": [{"sentence_index": 1, "sentence_source": "Beim."}],
        "words": [
            {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "bei", "selected": 0},
            {"sentence_index": 1, "token_order": 0, "quotation": "Beim", "lemma": "der", "selected": 0},
        ],
    }
    cmp_res = tc.compare_session_bundles_readonly(
        base_bundle,
        [(1, 0, "der")],
        base_bundle,
        [(1, 0, "bei")],
        original_zid="20261226060001",
        imported_zid="20261226060002",
    )
    assert cmp_res["comparable"] is True and cmp_res["identical"] is False
    assert cmp_res["overview_selection_diffs"] == {
        "missing_in_imported": [[1, 0, "der"]],
        "additional_in_imported": [[1, 0, "bei"]],
    }


def _phase6_build_independent_v4_fixture() -> tuple[list[str], list[list[str]], dict]:
    """Build an independent v4 fixture (2 partial Unicode slots + 1 whole slot) without calling writer helpers."""
    import hashlib
    import json
    import kardenwort_tsv_contracts as tc

    headers = [
        "TokenOrder",
        "SentenceSourceIndex",
        "SentenceSource",
        "SentenceDestination",
        "Quotation",
        "WordSource",
        "CustomTrans",
        "CustomSel",
        "LeitnerBox",
        "Note",
    ]
    rows = [
        ["0", "1", "\u00dcberm Haus.", "Above house.", "\u00dcberm", "\u00fcber", "over", "", "1", "n0"],
        ["0", "1", "\u00dcberm Haus.", "Above house.", "\u00dcberm", "der", "the", "1", "2", "n1"],
        ["1", "1", "\u00dcberm Haus.", "Above house.", "Haus", "Haus", "house", "", "1", "n2"],
        [
            "0", "2", "\u0414\u043e\u043c-\u0441\u0430\u0434.", "Home-garden.",
            "\u0414\u043e\u043c", "\u0434\u043e\u043c", "home", "", "1", "n3",
        ],
        [
            "0", "2", "\u0414\u043e\u043c-\u0441\u0430\u0434.", "Home-garden.",
            "\u0414\u043e\u043c", "\u0441\u0430\u0434", "garden", "", "1", "n4",
        ],
    ]
    bindings = [
        {"index": 0, "header": "TokenOrder", "kind": "relational", "role": "token_order"},
        {"index": 1, "header": "SentenceSourceIndex", "kind": "relational", "role": "sentence_index"},
        {"index": 2, "header": "SentenceSource", "kind": "relational", "role": "sentence_source"},
        {"index": 3, "header": "SentenceDestination", "kind": "relational", "role": "sentence_destination"},
        {"index": 4, "header": "Quotation", "kind": "relational", "role": "quotation"},
        {"index": 5, "header": "WordSource", "kind": "relational", "role": "lemma"},
        {"index": 6, "header": "CustomTrans", "kind": "relational", "role": "word_destination"},
        {"index": 7, "header": "CustomSel", "kind": "relational", "role": "selected"},
        {"index": 8, "header": "LeitnerBox", "kind": "relational", "role": "leitner_box"},
        {"index": 9, "header": "Note", "kind": "extra", "role": None},
    ]
    h_sha = hashlib.sha256(json.dumps(headers, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
    sents = [
        {
            "sentence_index": 1, "sentence_source": "\u00dcberm Haus.",
            "sentence_destination": "Above house.", "sentence_destination2": None,
            "sentence_source_ipa": None, "sentence_source_audio": None, "text_provenance": None,
        },
        {
            "sentence_index": 2, "sentence_source": "\u0414\u043e\u043c-\u0441\u0430\u0434.",
            "sentence_destination": "Home-garden.", "sentence_destination2": None,
            "sentence_source_ipa": None, "sentence_source_audio": None, "text_provenance": None,
        },
    ]
    rows_meta = []
    for idx, r in enumerate(rows):
        r_sha = hashlib.sha256(json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
        rows_meta.append({
            "ordinal": idx,
            "sentence_index": int(r[1]),
            "token_order": int(r[0]),
            "quotation": r[4],
            "lemma": r[5],
            "row_sha256": r_sha,
            "word_provenance": None,
        })
    word_facts = [
        [None, None, None, None, None, "over", None, 0, 1, None, None, None, None],
        [None, None, None, None, None, "the", None, 1, 2, None, None, None, None],
        [None, None, None, None, None, "house", None, 0, 1, None, None, None, None],
        [None, None, None, None, None, "home", None, 0, 1, None, None, None, None],
        [None, None, None, None, None, "garden", None, 0, 1, None, None, None, None],
    ]

    def _slot_sha(s_idx: int, t_ord: int, s_src: str, members: list[dict]) -> str:
        pay = {
            "s": s_idx, "t": t_ord, "src": s_src,
            "members": [[m["ordinal"], m["quotation"], m["lemma"], m["row_sha256"]] for m in members],
        }
        return hashlib.sha256(json.dumps(pay, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    c_sha_10 = _slot_sha(1, 0, "\u00dcberm Haus.", rows_meta[0:2])
    c_sha_11 = _slot_sha(1, 1, "\u00dcberm Haus.", rows_meta[2:3])
    c_sha_20 = _slot_sha(2, 0, "\u0414\u043e\u043c-\u0441\u0430\u0434.", rows_meta[3:5])

    # Independently precomputed UTF-8 (ensure_ascii=False) subset_sha256 & overview_members_sha256
    sub_10_bytes = json.dumps(
        [c_sha_10, 1, 0, ["\u00fcber"]], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    sub_10_ascii = json.dumps(
        [c_sha_10, 1, 0, ["\u00fcber"]], ensure_ascii=True, separators=(",", ":")
    ).encode("utf-8")
    assert sub_10_bytes != sub_10_ascii
    sub_10 = hashlib.sha256(sub_10_bytes).hexdigest()

    sub_20_bytes = json.dumps(
        [c_sha_20, 2, 0, ["\u0434\u043e\u043c"]], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    sub_20_ascii = json.dumps(
        [c_sha_20, 2, 0, ["\u0434\u043e\u043c"]], ensure_ascii=True, separators=(",", ":")
    ).encode("utf-8")
    assert sub_20_bytes != sub_20_ascii
    sub_20 = hashlib.sha256(sub_20_bytes).hexdigest()

    ov_slots = [
        {"sentence_index": 1, "token_order": 0, "constituents_sha256": c_sha_10, "scope": "partial"},
        {"sentence_index": 1, "token_order": 1, "constituents_sha256": c_sha_11, "scope": "whole"},
        {"sentence_index": 2, "token_order": 0, "constituents_sha256": c_sha_20, "scope": "partial"},
    ]
    ov_members = [
        {"sentence_index": 1, "token_order": 0, "target_lemmas": ["\u00fcber"], "subset_sha256": sub_10},
        {"sentence_index": 2, "token_order": 0, "target_lemmas": ["\u0434\u043e\u043c"], "subset_sha256": sub_20},
    ]
    ov_mem_sha = hashlib.sha256(
        json.dumps(
            [[c_sha_10, "partial", sub_10], [c_sha_11, "whole", None], [c_sha_20, "partial", sub_20]],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    facts_payload = {
        "v": 4,
        "headers_sha256": h_sha,
        "header_bindings": [[b["index"], b["header"], b["kind"], b["role"]] for b in bindings],
        "rows": [
            [r["ordinal"], r["sentence_index"], r["token_order"], r["quotation"], r["lemma"], r["row_sha256"], None, []]
            for r in rows_meta
        ],
        "word_facts": word_facts,
    }
    facts_sha = hashlib.sha256(
        json.dumps(facts_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    env = {
        "version": 4,
        "headers_sha256": h_sha,
        "row_count": len(rows),
        "session": {
            "slug": "v4-unicode", "source_language": "de", "target_language": "en",
            "text_mode": "multi", "source_raw_text": "\u00dcberm Haus.\n\u0414\u043e\u043c-\u0441\u0430\u0434.",
        },
        "sentences": sents,
        "rows": rows_meta,
        "overview_selections": ov_slots,
        "overview_members": ov_members,
        "overview_members_sha256": ov_mem_sha,
        "header_bindings": bindings,
        "word_facts": word_facts,
        "facts_sha256": facts_sha,
    }
    assert tc.DESK_TSV_META_VERSION == tc.DESK_TSV_META_VERSION_V3 == 3
    return headers, rows, env


def _phase6_recompute_v4_digests(env: dict, rows: list[list[str]], headers: list[str]) -> dict:
    """Recompute all v4 digests independently after a semantic tampering mutation."""
    import hashlib
    import json

    for idx, r in enumerate(rows):
        env["rows"][idx]["row_sha256"] = hashlib.sha256(
            json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    sents_by_idx = {s["sentence_index"]: s["sentence_source"] for s in env["sentences"]}
    by_slot: dict[tuple[int, int], list[dict]] = {}
    for rm in env["rows"]:
        by_slot.setdefault((rm["sentence_index"], rm["token_order"]), []).append(rm)
    c_by_slot: dict[tuple[int, int], str] = {}
    for slot in env["overview_selections"]:
        coord = (slot["sentence_index"], slot["token_order"])
        pay = {
            "s": coord[0], "t": coord[1], "src": sents_by_idx[coord[0]],
            "members": [[m["ordinal"], m["quotation"], m["lemma"], m["row_sha256"]] for m in by_slot[coord]],
        }
        c_sha = hashlib.sha256(json.dumps(pay, ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        slot["constituents_sha256"] = c_sha
        c_by_slot[coord] = c_sha
    sub_by_slot: dict[tuple[int, int], str] = {}
    for mem in env.get("overview_members", []):
        coord = (mem["sentence_index"], mem["token_order"])
        if coord in c_by_slot:
            sub_sha = hashlib.sha256(
                json.dumps(
                    [c_by_slot[coord], coord[0], coord[1], mem["target_lemmas"]],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            mem["subset_sha256"] = sub_sha
            sub_by_slot[coord] = sub_sha
    env["overview_members_sha256"] = hashlib.sha256(
        json.dumps(
            [
                [s["constituents_sha256"], s["scope"], sub_by_slot.get((s["sentence_index"], s["token_order"]))]
                for s in env["overview_selections"]
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    f_pay = {
        "v": env["version"],
        "headers_sha256": env["headers_sha256"],
        "header_bindings": [[b["index"], b["header"], b["kind"], b["role"]] for b in env["header_bindings"]],
        "rows": [
            [
                r["ordinal"], r["sentence_index"], r["token_order"], r["quotation"], r["lemma"],
                r["row_sha256"], r.get("word_provenance"), list(r.get("explicit_extra_keys") or ()),
            ]
            for r in env["rows"]
        ],
        "word_facts": env["word_facts"],
    }
    env["facts_sha256"] = hashlib.sha256(
        json.dumps(f_pay, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return env


def test_step723_phase6_d4_v3_v4_transfer_fixtures_and_strict_validation() -> None:
    """Step 7.23 Phase 6 (Task 6.1): Independent v3/v4 fixtures, UTF-8 ensure_ascii=False digests, & strict refusal."""
    import copy
    import json
    import kardenwort_tsv_contracts as tc

    headers, rows, valid_v4 = _phase6_build_independent_v4_fixture()
    assert tc.DESK_TSV_META_VERSION_V4 == 4
    assert tc.TRANSFER_QUALITY_EXACT_V4 == "exact_v4"

    # 1. Valid independent v4 fixture validates cleanly under reversed receiver mapping
    v4_line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(valid_v4, ensure_ascii=True, separators=(',', ':'))}"
    res_v4 = tc.validate_tsv_records_for_restore(
        [v4_line],
        headers,
        rows,
        session_zid="20261226061001",
        role_fields={"selected": "CustomTrans", "word_translation": "CustomSel"},
    )
    assert res_v4["transport_version"] == 4
    assert res_v4["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V4
    assert res_v4["warnings"] == []
    assert res_v4["overview_selections_available"] is True
    assert res_v4["desk_meta"]["overview_selections"] == [
        (1, 0, "\u00fcber"),
        (1, 1),
        (2, 0, "\u0434\u043e\u043c"),
    ]

    # Valid sibling: whole-slot session emits v3 (exact_v3) with zero v4-only keys
    words_for_writer = [
        {
            "sentence_index": int(r[1]), "token_order": int(r[0]), "quotation": r[4], "lemma": r[5],
            "word_destination": r[6], "selected": 1 if r[7] == "1" else 0, "leitner_box": int(r[8]),
            "extra_fields": {"Note": r[9]},
        }
        for r in rows
    ]
    whole_line = tc.build_desk_tsv_metadata_comment(
        session=valid_v4["session"],
        sentences=valid_v4["sentences"],
        words=words_for_writer,
        headers=headers,
        data_rows=rows,
        role_fields={"word_translation": "CustomTrans", "selected": "CustomSel"},
        overview_selections=[(1, 0), (1, 1)],
    )
    whole_obj = json.loads(whole_line[len(tc.DESK_TSV_META_PREFIX):].strip())
    assert whole_obj["version"] == 3
    assert "overview_members" not in whole_obj and "overview_members_sha256" not in whole_obj
    assert all("scope" not in slot for slot in whole_obj["overview_selections"])
    whole_res = tc.validate_tsv_records_for_restore([whole_line], headers, rows, session_zid="20261226061002")
    assert whole_res["transport_version"] == 3 and whole_res["transfer_quality"] == tc.TRANSFER_QUALITY_EXACT_V3

    # Writer emitting conditional v4 for mixed partial+whole matches the independent fixture digests verbatim!
    emitted_v4_line = tc.build_desk_tsv_metadata_comment(
        session=valid_v4["session"],
        sentences=valid_v4["sentences"],
        words=words_for_writer,
        headers=headers,
        data_rows=rows,
        role_fields={"word_translation": "CustomTrans", "selected": "CustomSel"},
        overview_selections=[(1, 0, "\u00fcber"), (1, 1), (2, 0, "\u0434\u043e\u043c")],
    )
    emitted_v4_obj = json.loads(emitted_v4_line[len(tc.DESK_TSV_META_PREFIX):].strip())
    assert emitted_v4_obj["version"] == 4
    assert emitted_v4_obj["overview_members"] == valid_v4["overview_members"]
    assert emitted_v4_obj["overview_members_sha256"] == valid_v4["overview_members_sha256"]
    assert emitted_v4_obj["facts_sha256"] == valid_v4["facts_sha256"]

    # 2. Strict refusal controls (every invalid case MUST fail with INVALID_PAYLOAD)
    def _reject(label: str, env_obj: dict, test_rows: list[list[str]] = rows) -> None:
        line = f"{tc.DESK_TSV_META_PREFIX} {json.dumps(env_obj, ensure_ascii=True, separators=(',', ':'))}"
        with pytest.raises(tc.TsvContractError) as exc:
            tc.validate_tsv_records_for_restore([line], headers, test_rows, session_zid="20261226061099")
        assert exc.value.error_code == "INVALID_PAYLOAD", label

    # 2a. v3 rejects v4-only top-level keys and slot scope
    v3_with_members = copy.deepcopy(whole_obj)
    v3_with_members["overview_members"] = []
    _reject("v3-with-overview_members", v3_with_members)

    v3_with_sha = copy.deepcopy(whole_obj)
    v3_with_sha["overview_members_sha256"] = "0" * 64
    _reject("v3-with-overview_members_sha256", v3_with_sha)

    v3_with_scope = copy.deepcopy(whole_obj)
    v3_with_scope["overview_selections"][0]["scope"] = "whole"
    _reject("v3-with-slot-scope", v3_with_scope)

    # 2b. Relabeled v3-as-4 fails
    relabeled_v3 = copy.deepcopy(whole_obj)
    relabeled_v3["version"] = 4
    _reject("relabeled-v3-as-4", relabeled_v3)

    # 2c. v4 with zero partial slots fails (even with validly recomputed digests)
    v4_zero_partial = copy.deepcopy(valid_v4)
    v4_zero_partial["overview_selections"] = [
        {**s, "scope": "whole"} for s in v4_zero_partial["overview_selections"]
    ]
    v4_zero_partial["overview_members"] = []
    _reject("v4-zero-partial", _phase6_recompute_v4_digests(v4_zero_partial, rows, headers))

    # 2d. Missing one of two partial records fails (even with recomputed overview_members_sha256)
    v4_missing_one = copy.deepcopy(valid_v4)
    v4_missing_one["overview_members"] = v4_missing_one["overview_members"][:1]
    _reject("v4-missing-one-partial", _phase6_recompute_v4_digests(v4_missing_one, rows, headers))

    # 2e. Swapped bindings / extra whole member / empty / whole / unsorted / dup / unnormalized / unknown
    v4_swapped = copy.deepcopy(valid_v4)
    v4_swapped["overview_members"][0]["subset_sha256"], v4_swapped["overview_members"][1]["subset_sha256"] = (
        v4_swapped["overview_members"][1]["subset_sha256"],
        v4_swapped["overview_members"][0]["subset_sha256"],
    )
    _reject("v4-swapped-subset-digests", v4_swapped)

    v4_extra_whole = copy.deepcopy(valid_v4)
    v4_extra_whole["overview_members"].insert(
        1, {"sentence_index": 1, "token_order": 1, "target_lemmas": ["haus"], "subset_sha256": "0" * 64}
    )
    _reject("v4-member-for-whole-slot", _phase6_recompute_v4_digests(v4_extra_whole, rows, headers))

    for bad_label, bad_lemmas in (
        ("empty-target-lemmas", []),
        ("whole-subset-not-proper", ["der", "\u00fcber"]),
        ("unsorted-target-lemmas", ["\u00fcber", "der"]),
        ("duplicate-target-lemmas", ["\u00fcber", "\u00fcber"]),
        ("unnormalized-upper", ["\u00dcber"]),
        ("unnormalized-nfd", ["u\u0308ber"]),
        ("unknown-lemma", ["ghost"]),
        ("non-string-lemma", [123]),
    ):
        v4_bad_lem = copy.deepcopy(valid_v4)
        v4_bad_lem["overview_members"][0]["target_lemmas"] = bad_lemmas
        _reject(bad_label, _phase6_recompute_v4_digests(v4_bad_lem, rows, headers))

    # 2f. ASCII-escaped subset_sha256 (wrong ensure_ascii=True) MUST fail!
    v4_ascii_digest = copy.deepcopy(valid_v4)
    import hashlib
    wrong_sub_10 = hashlib.sha256(
        json.dumps(
            [v4_ascii_digest["overview_selections"][0]["constituents_sha256"], 1, 0, ["\u00fcber"]],
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    v4_ascii_digest["overview_members"][0]["subset_sha256"] = wrong_sub_10
    _reject("v4-wrong-ensure-ascii-true-digest", v4_ascii_digest)

    # 2g. facts_sha256 bound to v=3 instead of v=4 MUST fail!
    v4_v3_facts_sha = copy.deepcopy(valid_v4)
    v4_v3_facts_sha["facts_sha256"] = tc.compute_v3_facts_sha256(
        v4_v3_facts_sha["headers_sha256"],
        v4_v3_facts_sha["header_bindings"],
        v4_v3_facts_sha["rows"],
        v4_v3_facts_sha["word_facts"],
        version=3,
    )
    _reject("v4-facts-sha-bound-to-v3", v4_v3_facts_sha)

    # 2h. Validly recomputed digests over semantically invalid facts (translation error & unsafe slug) MUST fail!
    bad_rows_tr = copy.deepcopy(rows)
    bad_rows_tr[0][6] = "[Translation Error: injected]"
    v4_bad_tr = copy.deepcopy(valid_v4)
    v4_bad_tr["word_facts"][0][5] = "[Translation Error: injected]"
    _reject(
        "v4-valid-digests-translation-error",
        _phase6_recompute_v4_digests(v4_bad_tr, bad_rows_tr, headers),
        bad_rows_tr,
    )

    v4_bad_slug = copy.deepcopy(valid_v4)
    v4_bad_slug["session"]["slug"] = "../escape"
    _reject("v4-valid-digests-unsafe-slug", _phase6_recompute_v4_digests(v4_bad_slug, rows, headers))

    # 2i. Unsupported future version 5 fails closed
    v5_env = copy.deepcopy(valid_v4)
    v5_env["version"] = 5
    _reject("unsupported-v5", v5_env)

    # 2j. Oversized metadata byte limit fails closed on both reader and writer
    huge_meta_line = f"{tc.DESK_TSV_META_PREFIX} " + ("x" * (tc.MAX_DESK_TSV_META_BYTES + 16))
    with pytest.raises(tc.TsvContractError) as lim_exc:
        tc.validate_tsv_records_for_restore([huge_meta_line], headers, rows, session_zid="20261226061098")
    assert lim_exc.value.error_code == "INVALID_PAYLOAD"


def test_step723_phase8c_validation_and_single_owner_redaction_pure_contracts():
    """Step 7.23 Phase 8C (SEC-8B-1..5, CODE-8B-1, ENV-8B-1): Pure validation, redaction, & bundle args contracts."""
    from pathlib import Path
    import kardenwort_bundle_contracts as bc
    from scripts import snapshot_check as sc

    # 1. SEC-8B-1: Optional session language validator accepts valid codes & rejects traversal/globs/reserved stems
    for ok_lang, exp_lang in (
        (None, None),
        ("", None),
        ("   ", None),
        ("en", "en"),
        ("de", "de"),
        ("und", "und"),
        ("zh-CN", "zh-CN"),
        ("pt_br", "pt_br"),
        ("zh-Hans-CN", "zh-Hans-CN"),
        ("German", "German"),
    ):
        assert bc.validate_optional_session_language(ok_lang) == exp_lang, ok_lang

    with pytest.raises(bc.BundleContractError) as empty_lang_exc:
        bc.validate_optional_session_language("", allow_empty=False)
    assert empty_lang_exc.value.error_code == "INVALID_PAYLOAD"

    for bad_lang in (
        "updates/../../victim",
        r"a\b",
        "..",
        "en.tsv",
        "*",
        "en*",
        "e?",
        "[a-z]",
        "-en",
        "en\x00de",
        "en\nde",
        "CON",
        "nul",
        "aux",
        123,
        True,
    ):
        with pytest.raises(bc.BundleContractError) as bad_lang_exc:
            bc.validate_optional_session_language(bad_lang)
        assert bad_lang_exc.value.error_code == "INVALID_PAYLOAD", bad_lang

    # 2. SEC-8B-3: Leading '-' rejected in parent session ZID and trace_id; CR/LF/NUL/control chars rejected
    for bad_dash_zid in ("-", "-a", "--evil-flag", "--import-only"):
        with pytest.raises(bc.BundleContractError) as dash_exc:
            bc.validate_parent_session_zid(bad_dash_zid)
        assert dash_exc.value.error_code == "INVALID_STATE", bad_dash_zid
    assert bc.validate_parent_session_zid("20261226-ok") == "20261226-ok"

    for ok_tid, exp_tid in ((None, None), ("", None), ("20261226:export:anki", "20261226:export:anki")):
        assert bc.validate_optional_trace_id(ok_tid) == exp_tid
    for bad_tid in (
        "-x", "--evil", " --flag", "a\x00b", "a\nb", "a\rb", "a\tb", "a\x1fb", "a\x7fb", "x" * 257, 42, True
    ):
        with pytest.raises(bc.BundleContractError) as tid_exc:
            bc.validate_optional_trace_id(bad_tid)
        assert tid_exc.value.error_code == "INVALID_PAYLOAD", bad_tid

    # 3. SEC-8B-5 / CODE-8B-1: Single-owner pure redaction preserves URLs & strips spaced/UNC/extended/secret leaks
    url_sample = "See http://localhost:8080/a and https://example.com/v1?api_key=sekret123&lang=de on route=/api/v1/tag"
    url_red = bc.redact_sensitive_text(url_sample)
    assert "http://localhost:8080/a" in url_red, url_red
    assert "https://example.com/v1?api_key=[REDACTED]&lang=de" in url_red, url_red
    assert "route=/api/v1/tag" in url_red and "sekret123" not in url_red, url_red

    spaced_sample = (
        'Read "C:\\Users\\John Smith\\secret.tsv" and "C:\\Users\\O\'Brien\\My Docs\\x.tsv" '
        'and "\\\\srv\\My Share\\a.tsv" and \'\\\\?\\C:\\Users\\Jane Doe\\b.tsv\''
    )
    spaced_red = bc.redact_sensitive_text(spaced_sample)
    assert spaced_red == 'Read "[PATH]" and "[PATH]" and "[PATH]" and \'[PATH]\'', spaced_red

    ext_sample = (
        r"Fail \\?\C:\Users\alice\b.tsv and \\?\UNC\filesrv\priv\c.tsv "
        r"and rel/_kardenwort_exports/.m/p/abc.kwmeta "
        r"Authorization: Bearer tok_999 api_key=my_secret_888"
    )
    ext_red = bc.redact_sensitive_text(ext_sample)
    assert "\\\\?\\" not in ext_red and "\\\\?\\[PATH]" not in ext_red, ext_red
    assert "tok_999" not in ext_red and "my_secret_888" not in ext_red, ext_red
    assert "alice" not in ext_red and "filesrv" not in ext_red and "_kardenwort_exports" not in ext_red, ext_red

    # 4. ENV-8B-1: Bundle clone args include leading -c core.longpaths=true & short relative names
    clone_args = sc._build_bundle_clone_args(Path("C:/deep/b.bundle"), Path("C:/deep/c"), "main")
    sc._validate_readonly_git_args(clone_args)
    assert clone_args[:3] == ["-c", "core.longpaths=true", "clone"]
    assert clone_args[-2:] == ["b.bundle", "c"]


def test_step723_phase8e_redaction_redos_spaced_tail_and_literal_secret_order_pure_contracts():
    """Step 7.23 Phase 8E (CODE-8D-1, SEC-8D-3, CODE-8D-3): Linear redaction, spaced export tail, & secret order."""
    import time
    import kardenwort_bundle_contracts as bc

    # 1. CODE-8D-1: Adversarial 20 KB inputs (with and without _kardenwort_exports) stay linear (< 250ms)
    for label, sample in (
        ("plain-20k", "a" * 20000),
        ("plain-20k-plus-priv", "a" * 20000 + " _kardenwort_exports/.m/p/abc.kwmeta"),
        ("slashes-20k-plus-priv", "a/" * 10000 + " _kardenwort_exports/.m/p/abc.kwmeta"),
        ("quotes-10k-plus-priv", '"a' * 5000 + " _kardenwort_exports/.m/p/abc.kwmeta"),
        ("priv-spaces-noext", "_kardenwort_exports/detached_import/" + "a " * 2000 + "noext"),
    ):
        t0 = time.perf_counter()
        out = bc.redact_sensitive_text(sample)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 250.0, (label, elapsed_ms)
        if "_kardenwort_exports" in sample:
            assert "_kardenwort_exports" not in out, (label, out[-120:])

    # 2. SEC-8D-3: Spaced Windows, POSIX, and relative private-export paths redact completely with zero tail leak
    for sample, expected in (
        (
            r"Err C:\tmp\_kardenwort_exports\detached_import\op1\my secret file.tsv failed",
            "Err [PATH] failed",
        ),
        (
            "Err /tmp/_kardenwort_exports/detached_import/op1/my secret file.tsv failed",
            "Err [PATH] failed",
        ),
        (
            "Err _kardenwort_exports/detached_import/op1/my secret file.tsv failed",
            "Err [PATH] failed",
        ),
        (
            "Err rel/_kardenwort_exports/.m/j/my op.kwjournal failed",
            "Err [PATH] failed",
        ),
        (
            "Err (_kardenwort_exports/.m/p/abc123.kwmeta) failed",
            "Err ([PATH]) failed",
        ),
    ):
        assert bc.redact_sensitive_text(sample) == expected, sample

    # 3. CODE-8D-3: Unquoted KV secret redaction stops before quotes & literal secrets redact longest-first
    assert bc.redact_sensitive_text('{"api_key": secret_val"trailing}') == '{"api_key": [REDACTED]"trailing}'
    assert bc.redact_sensitive_text("secret=val'tail") == "secret=[REDACTED]'tail"
    assert (
        bc.redact_sensitive_text("tok=super_secret_long", secrets=("super", "super_secret_long"))
        == "tok=[redacted]"
    )
    assert (
        bc.redact_sensitive_text("Visit https://example.org/ok?token=topsecret123&x=1 now")
        == "Visit https://example.org/ok?token=[REDACTED]&x=1 now"
    )


def test_step723_phase8g_redaction_unclosed_redos_truncated_kv_dos_stems_and_secret_tiebreak_pure_contracts():
    """Step 7.23 Phase 8G (CODE-8E-1, SEC-8F-1/CODE-8E-2, SEC-8F-2, CODE-8E-I1): Pure redaction & DOS guards."""
    import time
    import kardenwort_bundle_contracts as bc

    # 1. CODE-8E-1: Unclosed double/single-quoted repeated private-export markers stay linear O(N) (< 250ms)
    for label, sample, check_absent in (
        ("unclosed-dq-m", '"' + "_kardenwort_exports/.m" * 1500, False),
        ("unclosed-sq-det", "'" + "_kardenwort_exports/detached_import" * 1500, False),
        ("unclosed-dq-spaced", '"' + "_kardenwort_exports/.m " * 1000, True),
        ("unclosed-dq-trunc-path", 'err "rel/_kardenwort_exports/.m/p/my file.kwmeta', True),
        ("closed-dq-m", '"' + "_kardenwort_exports/.m" * 1000 + '"', True),
    ):
        t0 = time.perf_counter()
        out = bc.redact_sensitive_text(sample)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 250.0, (label, elapsed_ms)
        assert "[PATH]" in out, (label, out[:120])
        if check_absent:
            assert "_kardenwort_exports" not in out, (label, out[:120])

    assert bc.redact_sensitive_text('msg "rel/_kardenwort_exports/.m/p/a b.kwmeta" ok') == 'msg "[PATH]" ok'
    assert bc.redact_sensitive_text("msg 'rel/_kardenwort_exports/detached_import/op/a b.tsv' ok") == "msg '[PATH]' ok"

    # 2. SEC-8F-1 / CODE-8E-2: Truncated/unclosed quoted KV secrets redact cleanly while preserving closed & unquoted
    for sample, expected, forbidden in (
        ('{"api_key": "sk-live-secret12345', '{"api_key": [REDACTED]', "sk-live-secret12345"),
        ('password="unclosed_secret_value', "password=[REDACTED]", "unclosed_secret_value"),
        ("x-api-token: 'truncated_token_val", "x-api-token: [REDACTED]", "truncated_token_val"),
        ('password="line1_secret\nnext_line_safe"', 'password=[REDACTED]\nnext_line_safe"', "line1_secret"),
        ('{"api_key": "sk-live-secret12345"}', '{"api_key": [REDACTED]}', "sk-live-secret12345"),
        ('{"api_key": secret_val"trailing}', '{"api_key": [REDACTED]"trailing}', "secret_val"),
        ("secret=val'tail", "secret=[REDACTED]'tail", "=val"),
    ):
        got = bc.redact_sensitive_text(sample)
        assert got == expected, (sample, got)
        assert forbidden not in got, (sample, got)

    # 3. CODE-8E-I1: _redact_literal_secrets sorts deterministically by (-len(value), value)
    out_ab_first = bc.redact_sensitive_text("abc", secrets=("ab", "bc"))
    out_bc_first = bc.redact_sensitive_text("abc", secrets=("bc", "ab"))
    assert out_ab_first == "[redacted]c" and out_bc_first == out_ab_first

    # 4. SEC-8F-2 pure DOS device stem normalization (ADS colon, dot extension, trailing spaces/dots)
    for bad_dos in (
        "CON", "con.tsv", "CON:foo", "CON .tsv", "CON .", "NUL .txt", "LPT1:stream", "COM9..tsv", "aux :$DATA",
    ):
        assert bc.is_windows_reserved_device_name(bad_dos) is True, bad_dos
    for safe_name in ("", " . ", "console.tsv", "20261227000001-con.en.tsv", "my_nul.txt"):
        assert bc.is_windows_reserved_device_name(safe_name) is False, safe_name


def test_step723_phase8i_redaction_userinfo_auth_schemes_contract_keys_escaped_json_and_nt_paths_pure_contracts():
    """Step 7.23 Phase 8I (SEC-8H-4/CODE-8H-I2, SEC-8H-I3): Linear redaction for userinfo, auth, keys, JSON, NT/root."""
    import json
    import time
    import kardenwort_bundle_contracts as bc

    # 1. URL userinfo & contract query params redacted while preserving normal URLs & query emails
    for sample, expected in (
        ("http://alice:MySuperSecretPass@proxy.local:8080/api", "http://[REDACTED]@proxy.local:8080/api"),
        (
            "https://user:p@ss@proxy.local/v2?auth_key=dl-1&access_token=t2&access_key=a3&private_key=p4&lang=en",
            "https://[REDACTED]@proxy.local/v2?auth_key=[REDACTED]&access_token=[REDACTED]"
            "&access_key=[REDACTED]&private_key=[REDACTED]&lang=en",
        ),
        ("https://example.com/path?email=user@domain.com", "https://example.com/path?email=user@domain.com"),
        ("https://example.com?email=user@domain.com", "https://example.com?email=user@domain.com"),
        ("http://127.0.0.1:18335/api/v1/health", "http://127.0.0.1:18335/api/v1/health"),
    ):
        assert bc.redact_sensitive_text(sample) == expected, sample
        assert bc.redact_url_tokens(sample) == expected, sample

    # 2. Authorization schemes (Bearer, Basic, DeepL-Auth-Key, Token, raw, JSON/escaped) & prose preservation
    for sample, expected in (
        ("Authorization: DeepL-Auth-Key dl-secret-99999:fx", "Authorization: DeepL-Auth-Key [REDACTED]"),
        ("Authorization: Basic dXNlcjpwYXNzMTIz", "Authorization: Basic [REDACTED]"),
        ("Authorization: Bearer eyJ.abc.def", "Authorization: Bearer [REDACTED]"),
        ("Authorization: Token tok-123", "Authorization: Token [REDACTED]"),
        ("Authorization: raw_cred_only", "Authorization: [REDACTED]"),
        ('{"Authorization": "Basic dXNlcjpwYXNzMTIz", "ok": 1}', '{"Authorization": [REDACTED], "ok": 1}'),
        (r'{\"Authorization\": \"DeepL-Auth-Key dl-99\", \"ok\": 1}', r'{\"Authorization\": [REDACTED], \"ok\": 1}'),
        ("DeepL-Auth-Key dl-standalone:fx", "DeepL-Auth-Key [REDACTED]"),
        ("Basic check failed and Token order 0 invalid", "Basic check failed and Token order 0 invalid"),
    ):
        assert bc.redact_sensitive_text(sample) == expected, sample

    # 3. Contract-named keys & escape-aware JSON/double-encoded/truncated quoted secrets
    dbl_quote_json = json.dumps(json.dumps({"password": 'part1"part2', "safe": "ok"}))
    dbl_bs_json = json.dumps(json.dumps({"password": "ends_bs\\", "safe": "ok"}))
    for sample, expected in (
        (
            "auth_key=k1 access_key=k2 private_key=k3 access_token=k4",
            "auth_key=[REDACTED] access_key=[REDACTED] private_key=[REDACTED] access_token=[REDACTED]",
        ),
        (
            "auth-key: k1, access-key: k2, private-key: k3, access-token: k4",
            "auth-key: [REDACTED], access-key: [REDACTED], private-key: [REDACTED], access-token: [REDACTED]",
        ),
        (
            r'{\"api_key\": \"sk-escaped-json-secret\", \"safe\": \"ok\"}',
            r'{\"api_key\": [REDACTED], \"safe\": \"ok\"}',
        ),
        (r'{"password": "part1\"part2_secret", "safe": "ok"}', r'{"password": [REDACTED], "safe": "ok"}'),
        (r'{"password": "ends_bs\\", "safe": "ok"}', r'{"password": [REDACTED], "safe": "ok"}'),
        (dbl_quote_json, r'"{\"password\": [REDACTED], \"safe\": \"ok\"}"'),
        (dbl_bs_json, r'"{\"password\": [REDACTED], \"safe\": \"ok\"}"'),
        (r'{\"auth_key\": \"truncated_escaped_secret', r'{\"auth_key\": [REDACTED]'),
        (r'{"private_key": "part1\"truncated_secret', r'{"private_key": [REDACTED]'),
    ):
        assert bc.redact_sensitive_text(sample) == expected, sample

    # 4. SEC-8H-I3: POSIX /root/ & Windows NT \??\ prefix redaction
    for sample, expected in (
        ("Err /root/secret.ini failed", "Err [PATH] failed"),
        ('Err "/root/my dir/secret.ini" failed', 'Err "[PATH]" failed'),
        (r"Err \??\C:\Users\alice\secret.tsv failed", "Err [PATH] failed"),
        (r'Err "\??\C:\Users\John Doe\secret.tsv" failed', 'Err "[PATH]" failed'),
        (r"Err \??\UNC\filesrv\priv\secret.tsv failed", "Err [PATH] failed"),
        (r"Err \??\Volume{123}\secret.tsv failed", "Err [PATH] failed"),
    ):
        assert bc.redact_sensitive_text(sample) == expected, sample

    # 5. Strictly linear O(N) ReDoS safety up to 20k chars across all new regexes (< 250ms each)
    for label, sample in (
        ("userinfo-no-at-20k", "http://" + "a" * 20000),
        ("userinfo-many-http-20k", "http://a" * 3000),
        ("userinfo-many-at-20k", "http://" + "a@" * 10000),
        ("auth-unclosed-bs-20k", 'Authorization: "' + "\\" * 20000),
        ("auth-unclosed-esc-20k", r'\"Authorization\": \"' + "\\" * 19999),
        ("kv-unclosed-dq-esc-20k", '{"api_key": "' + r'a\"' * 7000),
        ("kv-unclosed-esc-dq-20k", r'{\"api_key\": \"' + r'a\\\"' * 5000),
        ("nt-spaces-20k", r"\??\C:\dir\\" + "a " * 3000 + "noext"),
        ("root-spaces-20k", "/root/" + "a " * 3000 + "noext"),
    ):
        t0 = time.perf_counter()
        _ = bc.redact_sensitive_text(sample)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 250.0, (label, elapsed_ms)


def test_save_admission_pure_contracts_d1_d2_d8_d10_d11() -> None:
    """Phase 2A pure contracts: D1 Unicode/roles, D2 selection domain, D8 text, D10 chains/cycles, D11 ordering."""
    import kardenwort_bundle_contracts as bc

    # 1. D1: Boundary trimming (Unicode White_Space + U+FEFF), NFC non-empty check, display preservation
    assert bc.trim_boundary_whitespace("\ufeff \u0085Heim\u00a0\ufeff ") == "Heim"
    assert bc.normalize_lemma_key("\ufeffHeim") == "heim"
    assert bc.normalize_lemma_key("\u0085Heim") == "heim"
    assert bc.normalize_lemma_key("U\u0308ber") == bc.normalize_lemma_key("\u00dcber")
    assert bc.parse_strict_lemma_write_value("\ufeffHeim") == "Heim"
    assert bc.parse_strict_lemma_write_value("\u0085U\u0308ber\u00a0") == "U\u0308ber"
    assert bc.parse_strict_lemma_write_value("a") == "a"
    assert bc.parse_strict_lemma_write_value("z.B.") == "z.B."
    for bad_lemma in ("", "   ", "\ufeff", "\u0085", "\u00a0", " \ufeff\u0085 ", False, 123, None, {}, []):
        with pytest.raises(bc.BundleContractError) as exc_info:
            bc.parse_strict_lemma_write_value(bad_lemma, field_name="WordSource")
        assert exc_info.value.error_code == "INVALID_PAYLOAD", bad_lemma

    # 2. D2: Closed selection write domain
    for true_val in (True, 1, "1", "true", " TRUE ", "\ufeff1\u0085"):
        assert bc.parse_strict_selection_write_value(true_val, field_name="DeskSelected") is True
    for false_val in (False, 0, "", "0", "false", " FALSE "):
        assert bc.parse_strict_selection_write_value(false_val, field_name="DeskSelected") is False
    for bad_sel in ("oops", "yes", "   ", "\ufeff", "\u00a0", 2, -1, 1.0, 0.0, None, [], {}):
        with pytest.raises(bc.BundleContractError) as exc_info:
            bc.parse_strict_selection_write_value(bad_sel, field_name="DeskSelected")
        assert exc_info.value.error_code == "INVALID_PAYLOAD", bad_sel

    # 3. D8: Role resolution and strict text values
    custom_cols = {"CustomLemma": "lemma", "CustomDest": "word_translation", "CustomSel": "selected"}
    assert bc.resolve_save_semantic_field("WordSource", custom_cols) == "lemma"
    assert bc.resolve_save_semantic_field("lemma", custom_cols) == "lemma"
    assert bc.resolve_save_semantic_field("CustomLemma", custom_cols) == "lemma"
    assert bc.resolve_save_semantic_field("CustomDest", custom_cols) == "word_destination"
    assert bc.resolve_save_semantic_field("CustomSel", custom_cols) == "selected"
    assert bc.resolve_save_semantic_field("WordSource2", custom_cols) == "extra:wordsource2"
    assert bc.validate_save_delta_value("", field_name="WordDestination") == ""
    for bad_txt in (False, 0, 1.5, None, [], {}):
        with pytest.raises(bc.BundleContractError) as exc_info:
            bc.validate_save_delta_value(bad_txt, field_name="WordDestination")
        assert exc_info.value.error_code == "INVALID_PAYLOAD", bad_txt

    # 4. D10: Acyclic dependent rename chain ordering and cycle rejection
    assert bc.order_dependent_lemma_renames([
        (0, (1, 0), "bei", "der"),
        (1, (1, 0), "der", "das"),
    ]) == [1, 0]
    assert bc.order_dependent_lemma_renames([
        (0, (1, 0), "der", "das"),
        (1, (1, 0), "bei", "der"),
    ]) == [0, 1]
    assert bc.order_dependent_lemma_renames([
        (0, (1, 0), "a", "b"),
        (1, (1, 0), "b", "c"),
        (2, (1, 0), "c", "d"),
    ]) == [2, 1, 0]
    with pytest.raises(bc.BundleContractError) as cyc_exc:
        bc.order_dependent_lemma_renames([
            (0, (1, 0), "bei", "der"),
            (1, (1, 0), "der", "bei"),
        ])
    assert cyc_exc.value.error_code == "INVALID_PAYLOAD"

    # 5. D11: Optional client_id + client_save_seq validation
    assert bc.parse_optional_client_save_ordering(None, None) == (None, None)
    assert bc.parse_optional_client_save_ordering("view-1", None) == ("view-1", None)
    assert bc.parse_optional_client_save_ordering(" view-1 ", 3) == ("view-1", 3)
    for bad_pair in ((None, 1), ("", 1), ("   ", 1), (123, 1), ("view-1", 0), ("view-1", True), ("view-1", "1")):
        with pytest.raises(bc.BundleContractError) as ord_exc:
            bc.parse_optional_client_save_ordering(*bad_pair)
        assert ord_exc.value.error_code == "INVALID_PAYLOAD", bad_pair


def test_save_admission_2b_pure_contracts_reword_export_sentinel_and_tag() -> None:
    """Phase 2B pure contracts: Tag fp/coords (F23), sentinel rejection (F24), Reword/Export word_id (F18-F20)."""
    import kardenwort_bundle_contracts as bc
    import kardenwort_reword as reword
    import kardenwort_translation_validation as tv

    # 1. F23: parse_required_tag_fingerprint + validate_tag_sentence_consistency
    assert bc.parse_required_tag_fingerprint({"fingerprint": "abc123"}) == "abc123"
    assert bc.parse_required_tag_fingerprint({"expected_fingerprint": "abc123"}) == "abc123"
    assert bc.parse_required_tag_fingerprint({"fingerprint": "abc123", "expected_fingerprint": "abc123"}) == "abc123"
    with pytest.raises(bc.BundleContractError) as miss_exc:
        bc.parse_required_tag_fingerprint({})
    assert miss_exc.value.error_code == "MISSING_FIELD"
    for bad_tag in (
        {"fingerprint": None},
        {"fingerprint": ""},
        {"fingerprint": "   "},
        {"fingerprint": 42},
        {"fingerprint": True},
        {"expected_fingerprint": None},
        {"expected_fingerprint": "  "},
        {"fingerprint": "fp1", "expected_fingerprint": "fp2"},
    ):
        with pytest.raises(bc.BundleContractError) as bad_exc:
            bc.parse_required_tag_fingerprint(bad_tag)
        assert bad_exc.value.error_code == "INVALID_PAYLOAD", bad_tag

    bc.validate_tag_sentence_consistency(1, [{"sentence_idx": 1, "token_order": 0}])
    bc.validate_tag_sentence_consistency(None, [{"sentence_idx": 1, "token_order": 0}])
    with pytest.raises(bc.BundleContractError) as sent_exc:
        bc.validate_tag_sentence_consistency(2, [{"sentence_idx": 1, "token_order": 0}])
    assert sent_exc.value.error_code == "INVALID_PAYLOAD"

    # 2. F24: is_valid_source_translation_output rejects sentinels & empty maps, accepts real prose
    assert tv.is_valid_source_translation_output({0: "Guten Tag."}) is True
    assert tv.is_valid_source_translation_output(
        {0: "One.", 1: "Two.", "PADDED": {0: "One. Two.", 1: "One. Two."}}
    ) is True
    for bad_out in (
        None,
        "",
        {},
        {0: ""},
        {0: "[Translation Error: socket failed]"},
        {0: "[Error: 429 Too Many Requests]"},
        {0: "[FAILED]"},
        {0: "HTTP 429 Too Many Requests"},
        {0: "Valid.", "PADDED": {0: "[Translation Error: bad]"}},
    ):
        assert tv.is_valid_source_translation_output(bad_out) is False, bad_out

    # 3. F18-F20: Pure word_id ownership on Re-word and Export (valid, stale, TSV-forbidden, visual)
    headers = ["SentenceSourceIndex", "TokenOrder", "WordSource", "Quotation"]
    rows = [
        ["1", "0", "neben", "Beim"],
        ["1", "0", "bei", "Beim"],
        ["1", "1", "Haus", "Haus"],
    ]
    wids = (101, 102, 103)
    sel_ok = reword.resolve_selection(
        rows, headers,
        targets=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "neben", "word_id": 101}],
        row_word_ids=wids,
    )
    assert sel_ok.rows == (0,) and sel_ok.word_ids == (101,)
    assert reword.resolve_export_selection(
        rows, headers,
        targets=[{"sentence_idx": 1, "token_order": 0, "word_id": 101}],
        row_word_ids=wids,
    ) == (0,)

    for stale_t in (
        [{"sentence_idx": 1, "token_order": 0, "target_lemma": "bei", "word_id": 101}],
        [{"sentence_idx": 1, "token_order": 0, "target_lemma": "neben", "word_id": 999}],
        [{"sentence_idx": 1, "token_order": 1, "target_lemma": "Haus", "word_id": 101}],
    ):
        with pytest.raises(reword.StaleRewordTarget):
            reword.resolve_selection(rows, headers, targets=stale_t, row_word_ids=wids)
        with pytest.raises(reword.StaleRewordTarget):
            reword.resolve_export_selection(rows, headers, targets=stale_t, row_word_ids=wids)

    # Working TSV (row_word_ids=None) forbids SQLite word_id
    with pytest.raises(reword.InvalidRewordTarget):
        reword.resolve_selection(
            rows, headers,
            targets=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "neben", "word_id": 101}],
            row_word_ids=None,
        )
    with pytest.raises(reword.InvalidRewordTarget):
        reword.resolve_export_selection(
            rows, headers,
            targets=[{"sentence_idx": 1, "token_order": 0, "target_lemma": "neben", "word_id": 101}],
            row_word_ids=None,
        )


# ---------------------------------------------------------------------------
# Step 8 Phase 1: Pure workspace-root path resolver contracts (zero mocks/I/O)
# ---------------------------------------------------------------------------


def test_workspace_paths_monorepo_detection_components_and_venvs():
    """Step 8 Task 1.2: Monorepo root, worktree isolation, component lookup, and venv resolution."""
    mono_win = PureWindowsPath("U:/voothi/20261220134408-kardenwort-purple")
    desk_win = mono_win / "apps" / "desk"
    existing_win = frozenset({
        desk_win / "kardenwort_desk.py",
        mono_win / "packages",
        mono_win / "vendor",
    })
    assert workspace_paths.detect_monorepo_root(desk_win, env={}, path_exists=existing_win.__contains__) == mono_win
    assert (
        workspace_paths.detect_monorepo_root(
            desk_win / "tests" / "unit",
            env={},
            path_exists=existing_win.__contains__,
        )
        == mono_win
    )

    layout = workspace_paths.resolve_workspace_layout(desk_win, env={}, path_exists=existing_win.__contains__)
    assert layout.is_monorepo is True
    assert layout.monorepo_root == mono_win
    assert layout.desk_root == desk_win

    # Isolated git worktree resolves strictly to worktree-local sources (never primary checkout)
    wt_posix = PurePosixPath("/worktrees/step8-wt1")
    wt_desk = wt_posix / "apps" / "desk"
    existing_wt = frozenset({wt_desk / "kardenwort_desk.py", wt_posix / "packages"})
    assert (
        workspace_paths.resolve_component_path("core_nlp", wt_desk, env={}, path_exists=existing_wt.__contains__)
        == wt_posix / "packages" / "core-nlp"
    )
    assert (
        workspace_paths.resolve_component_path(
            "deep_translator_server",
            wt_desk,
            env={},
            path_exists=existing_wt.__contains__,
        )
        == wt_posix / "vendor" / "deep-translator" / "server"
    )
    assert (
        workspace_paths.resolve_component_path(
            "deep_translator_lib",
            wt_desk,
            env={},
            path_exists=existing_wt.__contains__,
        )
        == wt_posix / "vendor" / "deep-translator" / "lib"
    )
    assert (
        workspace_paths.resolve_component_path("ahk_host", wt_desk, env={}, path_exists=existing_wt.__contains__)
        == wt_posix / "apps" / "ahk-host"
    )

    # All registered multi-Python venvs resolve cleanly under .venvs/ and honor KARDENWORT_VENVS_ROOT
    for venv_name in ("desk-313", "argos-312", "spacy-39", "core-312"):
        py_path = workspace_paths.resolve_venv_python(
            venv_name, desk_win, env={}, path_exists=existing_win.__contains__
        )
        assert py_path == mono_win / ".venvs" / venv_name / "Scripts" / "python.exe"

    custom_venvs = PureWindowsPath("D:/shared-venvs")
    assert (
        workspace_paths.resolve_venv_python(
            "desk-313",
            desk_win,
            env={"KARDENWORT_VENVS_ROOT": str(custom_venvs)},
            path_exists=existing_win.__contains__,
        )
        == custom_venvs / "desk-313" / "Scripts" / "python.exe"
    )

    # Standalone checkout returns None and fails fast without explicit override or fallback
    standalone = PureWindowsPath("U:/voothi/20260629183335-kardenwort-desk")
    no_exists = frozenset().__contains__
    standalone_layout = workspace_paths.resolve_workspace_layout(standalone, env={}, path_exists=no_exists)
    assert standalone_layout.is_monorepo is False
    assert standalone_layout.monorepo_root is None
    assert standalone_layout.desk_root == standalone
    with pytest.raises(ValueError, match="Cannot resolve workspace component"):
        workspace_paths.resolve_component_path("core_nlp", standalone, env={}, path_exists=no_exists)

    # Precedence: explicit_override > env var > monorepo root > fallback_dir
    assert (
        workspace_paths.resolve_component_path(
            "ahk_host",
            desk_win,
            env={"KARDENWORT_NATIVE_REPO": "D:/env-ahk"},
            path_exists=existing_win.__contains__,
            explicit_override="D:/explicit-ahk",
        )
        == PureWindowsPath("D:/explicit-ahk")
    )
    assert (
        workspace_paths.resolve_component_path(
            "ahk_host",
            desk_win,
            env={"KARDENWORT_NATIVE_REPO": "D:/env-ahk"},
            path_exists=existing_win.__contains__,
        )
        == PureWindowsPath("D:/env-ahk")
    )
    assert (
        workspace_paths.resolve_component_path(
            "core_nlp",
            standalone,
            env={},
            path_exists=no_exists,
            fallback_dir=standalone,
        )
        == standalone
    )


def test_workspace_paths_config_env_sidecars_and_fail_fast_guards():
    """Step 8 Task 1.2: Environment path resolution, sidecar paths, and fail-fast validation."""
    mono = PureWindowsPath("U:/voothi/20261220134408-kardenwort-purple")
    desk_dir = mono / "apps" / "desk"
    existing = frozenset({
        desk_dir / "kardenwort_desk.py",
        mono / "packages",
        mono / "vendor" / "deep-translator" / "server" / "translate_server.py",
        mono / "apps" / "intellifiller" / "IntelliFiller" / "headless_entrypoint.py",
    })

    # Explicit relative and absolute config paths resolve cleanly; empty falls back to monorepo defaults
    assert (
        workspace_paths.resolve_config_environment_path(
            "kardenwort_workspace", "../../packages/core-nlp", desk_dir, env={}, path_exists=existing.__contains__
        )
        == desk_dir / "../../packages/core-nlp"
    )
    assert (
        workspace_paths.resolve_config_environment_path(
            "kardenwort_workspace", "", desk_dir, env={}, path_exists=existing.__contains__
        )
        == mono / "packages" / "core-nlp"
    )
    assert (
        workspace_paths.resolve_config_environment_path(
            "unknown_key", "", desk_dir, env={}, path_exists=existing.__contains__
        )
        is None
    )

    # Monorepo sidecar resolution uses monorepo-relative paths with zero sibling escapes
    sidecars = workspace_paths.resolve_sidecar_paths(desk_dir, {}, env={}, path_exists=existing.__contains__)
    assert sidecars.kardenwort_workspace == mono / "packages" / "core-nlp"
    assert sidecars.spacy_script == mono / "packages" / "core-nlp" / "src" / "kardenwort" / "server" / "spacy_server.py"
    assert sidecars.translation_script == mono / "vendor" / "deep-translator" / "server" / "translate_server.py"
    assert sidecars.intellifiller_script == mono / "apps" / "intellifiller" / "IntelliFiller" / "headless_entrypoint.py"

    # Standalone transition checkout honors configured resolved_paths without hardcoded sibling escapes
    standalone_desk = PureWindowsPath("U:/voothi/standalone-desk")
    cfg_ws = PureWindowsPath("U:/voothi/custom-core")
    cfg_google = PureWindowsPath("U:/voothi/custom-translator/translate_google.py")
    cfg_intelli = PureWindowsPath("U:/voothi/custom-intelli/IntelliFiller/headless_entrypoint.py")
    standalone_existing = frozenset({cfg_intelli})
    standalone_sidecars = workspace_paths.resolve_sidecar_paths(
        standalone_desk,
        {
            "kardenwort_workspace": cfg_ws,
            "translate_google_script": cfg_google,
            "intellifiller_headless": cfg_intelli,
        },
        env={},
        path_exists=standalone_existing.__contains__,
    )
    assert standalone_sidecars.kardenwort_workspace == cfg_ws
    assert standalone_sidecars.translation_script == PureWindowsPath("U:/voothi/custom-translator/translate_server.py")
    assert standalone_sidecars.intellifiller_script == cfg_intelli

    # Fail-fast on unknown component, unknown venv, and multiline path injection
    with pytest.raises(ValueError, match="Unknown workspace component"):
        workspace_paths.resolve_component_path("nonexistent", desk_dir, env={}, path_exists=existing.__contains__)
    with pytest.raises(ValueError, match="Unknown workspace virtualenv"):
        workspace_paths.resolve_venv_python("python-99", desk_dir, env={}, path_exists=existing.__contains__)
    for bad_val in ("a\nb", "a\rb", "\n"):
        with pytest.raises(ValueError, match="single-line"):
            workspace_paths.detect_monorepo_root(desk_dir, env={"KARDENWORT_MONOREPO_ROOT": bad_val})
        with pytest.raises(ValueError, match="single-line"):
            workspace_paths.resolve_config_environment_path("kardenwort_workspace", bad_val, desk_dir)
