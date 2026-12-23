"""Pairwise UI geometry and stationary-scroll E2E matrix across theme, zoom, dock, filter, and gesture."""
from __future__ import annotations

import itertools
from typing import Any

import pytest

import kardenwort_desk as desk
from tests.e2e.conftest import E2EWorld


pytestmark = pytest.mark.e2e

AXES: dict[str, tuple[Any, ...]] = {
    "theme": ("dark", "light", "white", "compact"),
    "zoom": (100, 125),
    "dock": ("top", "bottom"),
    "filter": ("off", "on"),
    "gesture": ("click", "drag", "deselect"),
}

# Exact 12-row pairwise covering array covering all 66/66 2-way interactions (vs 96 cartesian combinations).
PAIRWISE_CASES: tuple[dict[str, Any], ...] = (
    {"theme": "dark", "zoom": 100, "dock": "top", "filter": "off", "gesture": "click"},
    {"theme": "dark", "zoom": 125, "dock": "bottom", "filter": "on", "gesture": "drag"},
    {"theme": "dark", "zoom": 100, "dock": "bottom", "filter": "on", "gesture": "deselect"},
    {"theme": "light", "zoom": 125, "dock": "top", "filter": "on", "gesture": "click"},
    {"theme": "light", "zoom": 100, "dock": "bottom", "filter": "off", "gesture": "drag"},
    {"theme": "light", "zoom": 125, "dock": "top", "filter": "off", "gesture": "deselect"},
    {"theme": "white", "zoom": 100, "dock": "bottom", "filter": "on", "gesture": "click"},
    {"theme": "white", "zoom": 125, "dock": "top", "filter": "off", "gesture": "drag"},
    {"theme": "white", "zoom": 100, "dock": "top", "filter": "on", "gesture": "deselect"},
    {"theme": "compact", "zoom": 125, "dock": "bottom", "filter": "off", "gesture": "click"},
    {"theme": "compact", "zoom": 100, "dock": "top", "filter": "on", "gesture": "drag"},
    {"theme": "compact", "zoom": 125, "dock": "bottom", "filter": "off", "gesture": "deselect"},
)

WORD_COUNT = 120


def _pairs_of(row: dict[str, Any]) -> set[tuple[str, Any, str, Any]]:
    keys = sorted(row)
    return {(a, row[a], b, row[b]) for a, b in itertools.combinations(keys, 2)}


def _case_id(case: dict[str, Any]) -> str:
    return f"{case['theme']}-z{case['zoom']}-{case['dock']}-f{case['filter']}-{case['gesture']}"


def _settle_frames(page: Any) -> None:
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


def _seed_scrollable_container_session(world: E2EWorld, zid: str) -> str:
    words = [f"wort{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(WORD_COUNT)]
    s1_src = " ".join(words) + "."
    s1_dst = "Перевод длинного предложения."
    s2_src = "Haus Baum."
    s2_dst = "Дом дерево."
    rows: list[list[str]] = [
        [str(i), w, w, w, f"перевод{i}", "", "", "n.", "", "1", s1_src, s1_dst, "0"]
        for i, w in enumerate(words)
    ]
    rows.extend(
        [
            ["0", "Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "2", s2_src, s2_dst, "0"],
            ["1", "Baum", "Baum", "Baum", "дерево", "", "", "n.", "m", "2", s2_src, s2_dst, "0"],
        ]
    )
    sentences = [
        {
            "session_zid": zid,
            "sentence_index": 1,
            "sentence_source": s1_src,
            "sentence_destination": s1_dst,
            "sentence_destination2": s1_dst,
        },
        {
            "session_zid": zid,
            "sentence_index": 2,
            "sentence_source": s2_src,
            "sentence_destination": s2_dst,
            "sentence_destination2": s2_dst,
        },
    ]
    return world.seed_session(
        zid,
        f"{s1_src}\n{s2_src}",
        rows,
        sentences=sentences,
        text_mode="multi",
        row_provenances={i: "google" for i in range(len(rows))},
    )


def _geometry_snapshot(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const src = document.querySelector('[data-testid="kw-source-container"]').getBoundingClientRect();
            const tb = document.querySelector('[data-testid="kw-action-toolbar"]').getBoundingClientRect();
            const visibleTokens = Array.from(document.querySelectorAll('[data-testid="kw-source-token"]'))
                .filter(el => el.offsetParent !== null);
            const tokens = visibleTokens
                .slice(110, 120)
                .map(el => {
                    const r = el.getBoundingClientRect();
                    return [r.x, r.y, r.width, r.height];
                });
            return {
                scrollX: window.scrollX,
                scrollY: window.scrollY,
                source: [src.x, src.y, src.width, src.height],
                toolbar: [tb.x, tb.y, tb.width, tb.height],
                tokens,
            };
        }"""
    )


def _token_center(page: Any, index: int) -> tuple[float, float]:
    coords = page.evaluate(
        """idx => {
            const visible = Array.from(document.querySelectorAll('[data-testid="kw-source-token"]'))
                .filter(el => el.offsetParent !== null);
            const r = visible[idx].getBoundingClientRect();
            return [r.x + r.width / 2, r.y + r.height / 2];
        }""",
        index,
    )
    return float(coords[0]), float(coords[1])


def _find_three_token_line_start(page: Any) -> int:
    return int(
        page.evaluate(
            """() => {
                const els = Array.from(document.querySelectorAll('[data-testid="kw-source-token"]'))
                    .filter(el => el.offsetParent !== null);
                for (let i = 117; i >= 85; i--) {
                    const r0 = els[i].getBoundingClientRect();
                    const r2 = els[i + 2].getBoundingClientRect();
                    if (Math.abs(r0.y - r2.y) < 1.0 && r0.y > 20 && r0.bottom < 520) {
                        return i;
                    }
                }
                throw new Error('No visible three-token line found in source container');
            }"""
        )
    )


def _assert_stationary(page: Any, before: dict[str, Any]) -> dict[str, Any]:
    after = _geometry_snapshot(page)
    assert after["scrollX"] == pytest.approx(before["scrollX"], abs=0.1)
    assert after["scrollY"] == pytest.approx(before["scrollY"], abs=0.1)
    assert after["source"] == pytest.approx(before["source"], abs=0.1)
    assert after["toolbar"][1] == pytest.approx(before["toolbar"][1], abs=0.1)
    assert after["toolbar"][3] == pytest.approx(before["toolbar"][3], abs=0.1)
    assert len(after["tokens"]) == len(before["tokens"])
    for tok_before, tok_after in zip(before["tokens"], after["tokens"]):
        assert tok_after == pytest.approx(tok_before, abs=0.1)
    return after


def test_pairwise_ui_covering_array_covers_all_pairs() -> None:
    """Verify the 12-case pairwise array covers 100% of 2-way pairs across all 5 orthogonal UI axes."""
    assert len(PAIRWISE_CASES) == 12
    all_candidates = [dict(zip(AXES, vals)) for vals in itertools.product(*AXES.values())]
    required_pairs = set().union(*(_pairs_of(row) for row in all_candidates))
    covered_pairs = set().union(*(_pairs_of(row) for row in PAIRWISE_CASES))
    assert len(required_pairs) == 66
    assert covered_pairs == required_pairs


@pytest.mark.parametrize("case", PAIRWISE_CASES, ids=_case_id)
def test_ui_pairwise_geometry_and_stationary_scroll(
    e2e_world: E2EWorld,
    e2e_page: Any,
    case: dict[str, Any],
) -> None:
    """Verify zero subpixel reflow and stationary scroll across pairwise theme/zoom/dock/filter/gesture modes."""
    case_idx = PAIRWISE_CASES.index(case)
    zid = f"202612150700{case_idx + 1:02d}"
    e2e_world.config.set("sentences_mode", "tab_bar_position", case["dock"])
    _seed_scrollable_container_session(e2e_world, zid)

    e2e_page.set_viewport_size({"width": 800, "height": 600})
    e2e_world.open_desk(e2e_page, zid, theme=case["theme"])
    e2e_page.wait_for_function(
        f"() => Array.from(document.querySelectorAll('[data-testid=\"kw-source-token\"]'))"
        f".filter(el => el.offsetParent !== null).length === {WORD_COUNT}"
    )

    e2e_page.evaluate(
        """z => {
            document.documentElement.style.setProperty('--zoom-level', z + '%');
            document.documentElement.style.setProperty('--inverse-zoom-width', (10000 / z) + '%');
        }""",
        case["zoom"],
    )
    _settle_frames(e2e_page)

    body_classes = e2e_page.evaluate("() => Array.from(document.body.classList)")
    assert f"theme-{case['theme']}" in body_classes
    assert f"has-dock-{case['dock']}" in body_classes

    chip_box = e2e_page.get_by_test_id("kw-tab-chip-2").bounding_box()
    assert chip_box is not None
    if case["dock"] == "top":
        assert chip_box["y"] < 100
    else:
        assert chip_box["y"] > 400

    if case["gesture"] == "deselect":
        e2e_page.evaluate("() => { window.toggleRowSelection(118, true); window.toggleRowSelection(119, true); }")

    if case["filter"] == "on":
        with e2e_page.expect_response(lambda r: "/api/v1/config" in r.url and r.status == 200):
            e2e_page.get_by_test_id("kw-btn-filter-selected").click()
        e2e_page.wait_for_function("() => window.AppState && window.AppState.filterSelectedOnly === true")

    e2e_page.evaluate(
        """() => {
            const r = document.querySelector('[data-testid="kw-source-container"]').getBoundingClientRect();
            window.scrollTo(0, Math.max(0, r.bottom + window.scrollY - 150));
        }"""
    )
    _settle_frames(e2e_page)

    before = _geometry_snapshot(e2e_page)
    gesture = case["gesture"]
    if gesture == "drag":
        start_idx = _find_three_token_line_start(e2e_page)
        end_idx = start_idx + 2
        start_xy = _token_center(e2e_page, start_idx)
        end_xy = _token_center(e2e_page, end_idx)
        assert 0 < start_xy[1] < 540
        e2e_page.mouse.move(*start_xy)
        e2e_page.mouse.down()
        _settle_frames(e2e_page)
        _assert_stationary(e2e_page, before)
        e2e_page.mouse.move(*end_xy, steps=5)
        _settle_frames(e2e_page)
        _assert_stationary(e2e_page, before)
        e2e_page.mouse.up()
        _settle_frames(e2e_page)
        _assert_stationary(e2e_page, before)
        expected_ids = [start_idx, start_idx + 1, end_idx]
    else:
        target_idx = 118 if gesture == "deselect" else 117
        target_xy = _token_center(e2e_page, target_idx)
        assert 0 < target_xy[1] < 540
        e2e_page.mouse.move(*target_xy)
        e2e_page.mouse.down()
        _settle_frames(e2e_page)
        _assert_stationary(e2e_page, before)
        e2e_page.mouse.up()
        _settle_frames(e2e_page)
        _assert_stationary(e2e_page, before)
        expected_ids = [119] if gesture == "deselect" else [117]

    selected_ids = e2e_page.locator(
        '[data-testid="kw-lemma-table"] tbody tr[data-testid="kw-lemma-row"][data-selected="1"]'
    ).evaluate_all("rows => rows.map(r => Number(r.getAttribute('data-row-id'))).sort((a, b) => a - b)")
    assert selected_ids == expected_ids
    e2e_world.flush_pending_saves(e2e_page)
    persisted_selected = sorted(w["token_order"] for w in e2e_world.get_words(zid) if int(w.get("selected") or 0) == 1)
    assert persisted_selected == expected_ids


def test_ui_hover_pins_rmb_flip_and_alt_pointer_toggle_zero_reflow(
    e2e_world: E2EWorld,
    e2e_page: Any,
) -> None:
    """Step 7.5 Task 5.3: Hover highlight, hover pin/bookmark, RMB flip, and Alt pointer toggle stay <= 0.1px."""
    zid = "20261216070099"
    _seed_scrollable_container_session(e2e_world, zid)
    e2e_page.set_viewport_size({"width": 800, "height": 600})
    e2e_world.open_desk(e2e_page, zid, theme="dark")
    e2e_page.wait_for_function(
        f"() => Array.from(document.querySelectorAll('[data-testid=\"kw-source-token\"]'))"
        f".filter(el => el.offsetParent !== null).length === {WORD_COUNT}"
    )
    e2e_page.evaluate(
        """() => {
            const r = document.querySelector('[data-testid="kw-source-container"]').getBoundingClientRect();
            window.scrollTo(0, Math.max(0, r.bottom + window.scrollY - 150));
        }"""
    )
    _settle_frames(e2e_page)
    before = _geometry_snapshot(e2e_page)

    target_xy = _token_center(e2e_page, 115)
    assert 0 < target_xy[1] < 540

    # 1. Hover highlight preserves stationary geometry <= 0.1px
    e2e_page.mouse.move(*target_xy)
    _settle_frames(e2e_page)
    _assert_stationary(e2e_page, before)

    # 2. Middle-click hover bookmark/pin preserves stationary geometry <= 0.1px
    e2e_page.mouse.click(*target_xy, button="middle")
    _settle_frames(e2e_page)
    _assert_stationary(e2e_page, before)

    # 3. Alt pointer toggle preserves stationary geometry <= 0.1px
    e2e_page.keyboard.down("Alt")
    _settle_frames(e2e_page)
    _assert_stationary(e2e_page, before)
    e2e_page.keyboard.up("Alt")
    _settle_frames(e2e_page)
    _assert_stationary(e2e_page, before)

    # 4. RMB word flip & restore preserves stationary scroll and container bounds
    e2e_page.mouse.click(*target_xy, button="right")
    _settle_frames(e2e_page)
    after_flip = _geometry_snapshot(e2e_page)
    assert after_flip["scrollX"] == pytest.approx(before["scrollX"], abs=0.1)
    assert after_flip["scrollY"] == pytest.approx(before["scrollY"], abs=0.1)
    e2e_page.mouse.click(*target_xy, button="right")
    _settle_frames(e2e_page)
    _assert_stationary(e2e_page, before)


# ---------------------------------------------------------------------------
# Task 6.2: 5-axis pairwise interaction matrix across runtime config axes
# ---------------------------------------------------------------------------

INTERACTION_AXES: dict[str, tuple[str, ...]] = {
    "display_mode": ("single", "multi", "sentences", "overview"),
    "provider": ("google", "argos", "intellifiller", "offline"),
    "highlight": ("hover_highlight", "same_lemma", "active_subtoken"),
    "theme": ("dark", "light", "white", "compact"),
    "audio": ("anki_tts_cli", "browser_tts", "stateless_gtts"),
}

EXCLUDED_INTERACTION_COMBINATIONS: tuple[dict[str, str], ...] = (
    {
        "combination": "audio=piper",
        "reason": "Piper executes inside anki_tts_cli pipeline; Desk exposes no standalone piper playback_engine.",
    },
    {
        "combination": "audio=mpv",
        "reason": "mpv is not a supported Desk browser playback_engine value (VALID_PLAYBACK_ENGINES has 3 modes).",
    },
    {
        "combination": "display_mode=single + sentences_mode.container tab bar",
        "reason": "Single-sentence sessions contain one sentence and never render multi-sentence container tab chips.",
    },
    {
        "combination": "audio=browser_tts + POST /api/v1/audio/synthesize",
        "reason": (
            "Backend synthesis is rejected with CONFIGURATION_ERROR when playback_engine=browser_tts."
        ),
    },
)

# Optimal 16-row covering array covering 129/129 2-way pairs across INTERACTION_AXES (4 x 4 x 3 x 4 x 3).
INTERACTION_PAIRWISE_CASES: tuple[dict[str, str], ...] = (
    {"display_mode": "single", "provider": "google", "theme": "dark",
     "highlight": "hover_highlight", "audio": "browser_tts"},
    {"display_mode": "single", "provider": "argos", "theme": "light",
     "highlight": "active_subtoken", "audio": "stateless_gtts"},
    {"display_mode": "single", "provider": "intellifiller", "theme": "white",
     "highlight": "same_lemma", "audio": "anki_tts_cli"},
    {"display_mode": "single", "provider": "offline", "theme": "compact",
     "highlight": "same_lemma", "audio": "browser_tts"},
    {"display_mode": "multi", "provider": "google", "theme": "light",
     "highlight": "same_lemma", "audio": "anki_tts_cli"},
    {"display_mode": "multi", "provider": "argos", "theme": "white",
     "highlight": "active_subtoken", "audio": "browser_tts"},
    {"display_mode": "multi", "provider": "intellifiller", "theme": "compact",
     "highlight": "hover_highlight", "audio": "stateless_gtts"},
    {"display_mode": "multi", "provider": "offline", "theme": "dark",
     "highlight": "active_subtoken", "audio": "anki_tts_cli"},
    {"display_mode": "sentences", "provider": "google", "theme": "white",
     "highlight": "same_lemma", "audio": "stateless_gtts"},
    {"display_mode": "sentences", "provider": "argos", "theme": "compact",
     "highlight": "hover_highlight", "audio": "anki_tts_cli"},
    {"display_mode": "sentences", "provider": "intellifiller", "theme": "dark",
     "highlight": "active_subtoken", "audio": "browser_tts"},
    {"display_mode": "sentences", "provider": "offline", "theme": "light",
     "highlight": "hover_highlight", "audio": "stateless_gtts"},
    {"display_mode": "overview", "provider": "google", "theme": "compact",
     "highlight": "active_subtoken", "audio": "anki_tts_cli"},
    {"display_mode": "overview", "provider": "argos", "theme": "dark",
     "highlight": "same_lemma", "audio": "stateless_gtts"},
    {"display_mode": "overview", "provider": "intellifiller", "theme": "light",
     "highlight": "hover_highlight", "audio": "browser_tts"},
    {"display_mode": "overview", "provider": "offline", "theme": "white",
     "highlight": "hover_highlight", "audio": "stateless_gtts"},
)

_BROWSER_TTS_STUB_JS = """
window.__kwSpeechCalls = [];
window.SpeechSynthesisUtterance = function(text) {
    this.text = text;
    this.lang = '';
    this.onstart = null;
    this.onend = null;
    this.onerror = null;
};
Object.defineProperty(window, 'speechSynthesis', {
    configurable: true,
    value: {
        cancel: function() {},
        speak: function(u) {
            window.__kwSpeechCalls.push({ text: u.text, lang: u.lang });
            if (typeof u.onstart === 'function') u.onstart();
            if (typeof u.onend === 'function') u.onend();
        }
    }
});
"""


def _interaction_case_id(case: dict[str, str]) -> str:
    return f"{case['display_mode']}-{case['provider']}-{case['highlight']}-{case['theme']}-{case['audio']}"


def _find_uncovered_pairs(
    axes: dict[str, tuple[str, ...]],
    cases: tuple[dict[str, str], ...] | list[dict[str, str]],
    excluded_pairs: set[tuple[str, str, str, str]] | None = None,
) -> set[tuple[str, str, str, str]]:
    excluded = excluded_pairs or set()
    all_candidates = [dict(zip(axes, vals)) for vals in itertools.product(*axes.values())]
    required = set().union(*(_pairs_of(row) for row in all_candidates)) - excluded
    covered = set().union(*(_pairs_of(row) for row in cases)) if cases else set()
    return required - covered


def _assert_effective_runtime_settings(expected: dict[str, str], observed: dict[str, Any]) -> None:
    mismatches: list[str] = []
    for axis_name in sorted(INTERACTION_AXES):
        val = observed.get(axis_name)
        if val == "unknown" or val is None:
            mismatches.append(f"{axis_name}: expected={expected[axis_name]!r} observed={val!r}")
        elif val != expected[axis_name]:
            mismatches.append(f"{axis_name}: expected={expected[axis_name]!r} observed={val!r}")
    assert not mismatches, "Ignored or mismatched runtime configuration setting(s): " + "; ".join(mismatches)


def _evaluate_observed_matrix_coverage(
    observed_tuples: list[dict[str, Any]],
) -> set[tuple[str, str, str, str]]:
    unknown_entries = [
        (idx, axis, row.get(axis))
        for idx, row in enumerate(observed_tuples)
        for axis in sorted(INTERACTION_AXES)
        if row.get(axis) not in INTERACTION_AXES[axis]
    ]
    assert not unknown_entries, f"Unknown or unsupported observed axis value(s): {unknown_entries}"
    projected = [{axis: str(row[axis]) for axis in INTERACTION_AXES} for row in observed_tuples]
    return _find_uncovered_pairs(INTERACTION_AXES, projected)


def test_interaction_matrix_pair_coverage_and_ignored_setting_controls() -> None:
    """Task 6.2 / Phase 5 F9: 16-row covering array hits 129/129 observed pairs and catches falsifications."""
    assert len(INTERACTION_PAIRWISE_CASES) == 16
    assert len(EXCLUDED_INTERACTION_COMBINATIONS) >= 4
    for excl in EXCLUDED_INTERACTION_COMBINATIONS:
        assert excl.get("combination", "").strip() and excl.get("reason", "").strip()
    uncovered = _find_uncovered_pairs(INTERACTION_AXES, INTERACTION_PAIRWISE_CASES)
    assert uncovered == set(), f"Uncovered 2-way pairs: {sorted(uncovered)}"

    # Negative control 1: removing any single row exposes uncovered 2-way pair(s).
    for drop_idx in range(len(INTERACTION_PAIRWISE_CASES)):
        reduced = [row for idx, row in enumerate(INTERACTION_PAIRWISE_CASES) if idx != drop_idx]
        missing = _find_uncovered_pairs(INTERACTION_AXES, reduced)
        assert missing, f"Removing matrix row {drop_idx} did not expose an uncovered pair"

    # Negative control 2: no-tab DOM falsification (same no-tab DOM with unknown/wrong runtime mode fails both).
    no_tab_single_dom = {
        "tab_bar_present": False,
        "ov_selected": False,
        "s1_selected": False,
        "text_mode": "single",
        "row_sentence_indices": [1],
        "source_line_indices": [0],
        "source_br_count": 0,
    }
    no_tab_multi_dom = {
        "tab_bar_present": False,
        "ov_selected": False,
        "s1_selected": False,
        "text_mode": "multi",
        "row_sentence_indices": [1, 2],
        "source_line_indices": [0, 1],
        "source_br_count": 1,
    }
    assert _classify_observed_display_mode(no_tab_single_dom) == "single"
    assert _classify_observed_display_mode(no_tab_multi_dom) == "multi"
    for bad_mode in ("", "unknown", "multi"):
        assert _classify_observed_display_mode(dict(no_tab_single_dom, text_mode=bad_mode)) == "unknown"
    for bad_mode in ("", "unknown", "single"):
        assert _classify_observed_display_mode(dict(no_tab_multi_dom, text_mode=bad_mode)) == "unknown"

    # Negative control 3: provider boundary falsification catches wrong twin, missing IPA, and bad probe.
    assert _classify_observed_provider({
        "new_trans_reqs": [{"provider": "google"}], "new_if_reqs": [],
        "offline_probe_false_count": 0, "rendered_text": "google: Tisch",
        "db_word_destination": "google: Tisch", "db_ipa": "",
    }) == "google"
    assert _classify_observed_provider({
        "new_trans_reqs": [{"provider": "argos"}], "new_if_reqs": [],
        "offline_probe_false_count": 0, "rendered_text": "argos: Tisch",
        "db_word_destination": "argos: Tisch", "db_ipa": "",
    }) == "argos"
    assert _classify_observed_provider({
        "new_trans_reqs": [{"provider": "argos"}], "new_if_reqs": [],
        "offline_probe_false_count": 1, "rendered_text": "argos: Tisch",
        "db_word_destination": "argos: Tisch", "db_ipa": "",
    }) == "offline"
    assert _classify_observed_provider({
        "new_trans_reqs": [], "new_if_reqs": [{"lemma": "Tisch"}],
        "offline_probe_false_count": 0, "rendered_text": "trans_Tisch",
        "db_word_destination": "trans_Tisch", "db_ipa": "/ipa_Tisch/",
    }) == "intellifiller"
    # Wrong/incomplete boundary evidence yields "unknown" or wrong provider, never expected substitution.
    assert _classify_observed_provider({
        "new_trans_reqs": [], "new_if_reqs": [{"lemma": "Tisch"}],
        "offline_probe_false_count": 0, "rendered_text": "trans_Tisch",
        "db_word_destination": "trans_Tisch", "db_ipa": "",
    }) == "unknown"
    assert _classify_observed_provider({
        "new_trans_reqs": [{"provider": "google"}], "new_if_reqs": [],
        "offline_probe_false_count": 1, "rendered_text": "google: Tisch",
        "db_word_destination": "google: Tisch", "db_ipa": "",
    }) == "unknown"
    assert _classify_observed_provider({
        "new_trans_reqs": [{"provider": "google"}], "new_if_reqs": [],
        "offline_probe_false_count": 0, "rendered_text": "stale",
        "db_word_destination": "google: Tisch", "db_ipa": "",
    }) == "unknown"

    # Negative control 4: mutating any declared axis or observed tuple exposes mismatch & uncovered pairs.
    sample = dict(INTERACTION_PAIRWISE_CASES[0])
    _assert_effective_runtime_settings(sample, dict(sample))
    for axis_name, bad_val in (
        ("display_mode", "overview"),
        ("provider", "argos"),
        ("highlight", "same_lemma"),
        ("theme", "white"),
        ("audio", "anki_tts_cli"),
        ("display_mode", "unknown"),
        ("provider", "unknown"),
    ):
        with pytest.raises(AssertionError, match=axis_name):
            _assert_effective_runtime_settings(sample, dict(sample, **{axis_name: bad_val}))

    # Even while static INTERACTION_PAIRWISE_CASES covers 129/129, one ignored observed setting drops coverage.
    assert _evaluate_observed_matrix_coverage(list(INTERACTION_PAIRWISE_CASES)) == set()
    drifted_obs = [dict(r) for r in INTERACTION_PAIRWISE_CASES]
    drifted_obs[0]["provider"] = "argos"
    assert _evaluate_observed_matrix_coverage(drifted_obs) != set()
    unknown_obs = [dict(r) for r in INTERACTION_PAIRWISE_CASES]
    unknown_obs[0]["display_mode"] = "unknown"
    with pytest.raises(AssertionError, match="Unknown or unsupported"):
        _evaluate_observed_matrix_coverage(unknown_obs)


def _apply_interaction_case_config(
    world: E2EWorld,
    case: dict[str, str],
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> dict[str, int]:
    offline_probe_state = {"false_count": 0}
    dm = case["display_mode"]
    if dm == "single":
        world.config.set("sentences_mode", "enabled", "false")
        world.config.set("sentences_mode", "delivery_mode", "container")
        world.config.set("rendering", "display_mode", "monolithic")
    elif dm == "multi":
        world.config.set("sentences_mode", "enabled", "false")
        world.config.set("sentences_mode", "delivery_mode", "multi_window")
        world.config.set("rendering", "display_mode", "monolithic")
    elif dm == "sentences":
        world.config.set("sentences_mode", "enabled", "true")
        world.config.set("sentences_mode", "delivery_mode", "container")
        world.config.set("rendering", "display_mode", "progressive")
    else:
        world.config.set("sentences_mode", "enabled", "true")
        world.config.set("sentences_mode", "delivery_mode", "container")
        world.config.set("rendering", "display_mode", "monolithic")

    provider = case["provider"]
    if provider == "google":
        world.config.set("pipeline", "text_provider_chain", "google")
        world.config.set("pipeline", "lemma_provider_chain", "google")
        world.config.set("pipeline", "text_reprocess_provider", "google")
        world.config.set("pipeline", "lemma_reprocess_provider", "google")
        world.config.set("pipeline", "failover_strategy", "strict")
    elif provider == "argos":
        world.config.set("pipeline", "text_provider_chain", "argos")
        world.config.set("pipeline", "lemma_provider_chain", "argos")
        world.config.set("pipeline", "text_reprocess_provider", "argos")
        world.config.set("pipeline", "lemma_reprocess_provider", "argos")
        world.config.set("pipeline", "failover_strategy", "strict")
    elif provider == "intellifiller":
        world.config.set("pipeline", "text_provider_chain", "google, argos")
        world.config.set("pipeline", "lemma_provider_chain", "google, argos")
        world.config.set("pipeline", "text_reprocess_provider", "google")
        world.config.set("pipeline", "lemma_reprocess_provider", "intellifiller")
        world.config.set("pipeline", "failover_strategy", "chain")
    else:
        world.config.set("pipeline", "text_provider_chain", "google, argos")
        world.config.set("pipeline", "lemma_provider_chain", "google, argos")
        world.config.set("pipeline", "text_reprocess_provider", "google")
        world.config.set("pipeline", "lemma_reprocess_provider", "google")
        world.config.set("pipeline", "failover_strategy", "offline_fallback")
        world.config.set("pipeline", "fast_connectivity_check_ips", "127.0.0.1")
        world.twins.translation.set_provider_mode("google", "503")

    if monkeypatch is not None:
        real_probe = desk.is_network_online_multi

        def _wrapped_probe(hosts: Any, **kw: Any) -> bool:
            if provider == "offline":
                offline_probe_state["false_count"] += 1
                return False
            online = bool(real_probe(hosts, **kw))
            if not online:
                offline_probe_state["false_count"] += 1
            return online

        monkeypatch.setattr(desk, "is_network_online_multi", _wrapped_probe)

    hl = case["highlight"]
    world.config.set("rendering", "hover_highlight", "true" if hl != "active_subtoken" else "false")
    world.config.set("rendering", "highlight_same_lemma", "true" if hl == "same_lemma" else "false")

    world.config.set("ui", "theme", case["theme"])

    world.config.set("audio", "playback_engine", case["audio"])
    world.config.set("audio", "lmb_play", "true")
    world.config.set("audio", "lmb_source", "lemma")
    world.config.set("audio", "rmb_play", "false")
    return offline_probe_state


def _seed_interaction_matrix_session(world: E2EWorld, zid: str, *, single_sentence: bool) -> str:
    s1_src = "Der Tisch im Haus, der Baum, camelCase und das Haus..."
    s1_dst = "Стол в доме, дерево, верблюд-случай и дом..."
    rows: list[list[str]] = [
        ["0", "Der", "Der", "der", "этот", "", "", "art.", "", "1", s1_src, s1_dst, "0"],
        ["1", "Tisch", "Tisch", "Tisch", "стол", "", "", "n.", "der", "1", s1_src, s1_dst, "0"],
        ["2", "im", "im", "in", "в", "", "", "prep.", "", "1", s1_src, s1_dst, "0"],
        ["2", "im", "im", "der", "в (арт.)", "", "", "art.", "", "1", s1_src, s1_dst, "0"],
        ["3", "Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "1", s1_src, s1_dst, "0"],
        ["5", "Baum", "Baum", "Baum", "дерево", "", "", "n.", "m.", "1", s1_src, s1_dst, "0"],
        ["6", "camelCase", "camelCase", "camel", "верблюд", "", "", "n.", "", "1", s1_src, s1_dst, "0"],
        ["7", "camelCase", "camelCase", "case", "", "", "", "n.", "", "1", s1_src, s1_dst, "0"],
    ]
    sentences = [
        {
            "session_zid": zid,
            "sentence_index": 1,
            "sentence_source": s1_src,
            "sentence_destination": s1_dst,
            "sentence_destination2": s1_dst,
        }
    ]
    full_text = s1_src
    if not single_sentence:
        s2_src = "Das Haus im Garten!"
        s2_dst = "Дом в саду!"
        full_text = f"{s1_src}\n{s2_src}"
        rows.extend(
            [
                ["1", "Haus", "Haus", "Haus", "дом", "", "", "n.", "n", "2", s2_src, s2_dst, "0"],
                ["3", "Garten", "Garten", "Garten", "сад", "", "", "n.", "m.", "2", s2_src, s2_dst, "0"],
            ]
        )
        sentences.append(
            {
                "session_zid": zid,
                "sentence_index": 2,
                "sentence_source": s2_src,
                "sentence_destination": s2_dst,
                "sentence_destination2": s2_dst,
            }
        )
    return world.seed_session(
        zid,
        full_text,
        rows,
        sentences=sentences,
        text_mode="single" if single_sentence else "multi",
        row_provenances={i: "google" for i in range(len(rows)) if rows[i][4]},
    )


def _full_line_geometry_snapshot(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const tokens = Array.from(document.querySelectorAll('[data-testid="kw-source-token"]'))
                .filter(el => el.offsetParent !== null)
                .map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                        text: (el.textContent || '').trim(),
                        x: r.x,
                        y: r.y,
                        w: r.width,
                        h: r.height,
                        line: Math.round(r.y)
                    };
                });
            return { scrollX: window.scrollX, scrollY: window.scrollY, tokens };
        }"""
    )


def _assert_lines_and_rects_unchanged(before: dict[str, Any], after: dict[str, Any]) -> None:
    assert after["scrollX"] == pytest.approx(before["scrollX"], abs=0.1)
    assert after["scrollY"] == pytest.approx(before["scrollY"], abs=0.1)
    assert len(after["tokens"]) == len(before["tokens"])
    for tb, ta in zip(before["tokens"], after["tokens"]):
        assert ta["line"] == tb["line"], f"Line break drifted for {tb['text']!r}: {tb['line']} -> {ta['line']}"
        assert ta["x"] == pytest.approx(tb["x"], abs=0.1), tb
        assert ta["y"] == pytest.approx(tb["y"], abs=0.1), tb
        assert ta["w"] == pytest.approx(tb["w"], abs=0.1), tb
        assert ta["h"] == pytest.approx(tb["h"], abs=0.1), tb


def _read_effective_runtime_dom(page: Any) -> dict[str, Any]:
    return page.evaluate(
        """() => {
            const bodyCls = Array.from(document.body.classList);
            const themeCls = bodyCls.find(c => c.startsWith('theme-')) || '';
            const hlScript = document.getElementById('hl-mvp-script');
            const tabBar = document.querySelector('[data-testid="kw-workspace-tab-bar"]');
            const chipCount = document.querySelectorAll('[data-testid^="kw-tab-chip-"]').length;
            const tabVisible = Boolean(tabBar && getComputedStyle(tabBar).display !== 'none' && chipCount > 1);
            const ovTab = document.querySelector('[data-testid="kw-tab-chip-1"]');
            const s1Tab = document.querySelector('[data-testid="kw-tab-chip-2"]');
            const cfg = window.__CONFIG__ || {};
            const rowSentSet = new Set();
            document.querySelectorAll('[data-testid="kw-lemma-row"]').forEach(el => {
                const raw = Number(el.getAttribute('data-sentence-idx'));
                if (Number.isInteger(raw) && raw > 0) rowSentSet.add(raw);
            });
            const lineSet = new Set();
            document.querySelectorAll('[data-testid="kw-source-token"]').forEach(el => {
                if (el.offsetParent === null) return;
                const raw = Number(el.getAttribute('data-line-idx'));
                if (Number.isInteger(raw) && raw >= 0) lineSet.add(raw);
            });
            const brCount = document.querySelectorAll('[data-testid="kw-source-container"] br').length;
            return {
                theme: themeCls.replace(/^theme-/, ''),
                hover_enabled: hlScript ? hlScript.getAttribute('data-enabled') === '1' : null,
                same_lemma: Boolean(cfg.highlight_same_lemma),
                audio_engine: String(cfg.audio_playback_engine || ''),
                tab_bar_present: tabVisible,
                ov_selected: ovTab ? ovTab.getAttribute('aria-selected') === 'true' : false,
                s1_selected: s1Tab ? s1Tab.getAttribute('aria-selected') === 'true' : false,
                text_mode: (window.AppState && window.AppState.bootstrap && window.AppState.bootstrap.text_mode) || '',
                row_sentence_indices: Array.from(rowSentSet).sort((a, b) => a - b),
                source_line_indices: Array.from(lineSet).sort((a, b) => a - b),
                source_br_count: brCount,
            };
        }"""
    )


def _classify_observed_display_mode(dom: dict[str, Any]) -> str:
    row_sents = dom.get("row_sentence_indices") or []
    src_lines = dom.get("source_line_indices") or []
    br_count = int(dom.get("source_br_count") or 0)
    if dom.get("tab_bar_present"):
        if dom.get("ov_selected") and not dom.get("s1_selected") and len(src_lines) >= 2 and br_count >= 1:
            return "overview"
        if dom.get("s1_selected") and not dom.get("ov_selected") and row_sents == [1] and len(src_lines) == 1:
            return "sentences"
        return "unknown"
    text_mode = dom.get("text_mode")
    if text_mode == "single" and len(row_sents) == 1 and len(src_lines) == 1 and br_count == 0:
        return "single"
    if text_mode == "multi" and len(row_sents) >= 2 and len(src_lines) >= 2 and br_count >= 1:
        return "multi"
    return "unknown"


def _classify_observed_highlight(dom: dict[str, Any], probe: dict[str, Any]) -> str:
    if dom.get("hover_enabled") is True and bool(dom.get("same_lemma")) is True:
        return "same_lemma" if (probe.get("hovered_highlighted") and probe.get("peer_highlighted")) else "unknown"
    if dom.get("hover_enabled") is True and bool(dom.get("same_lemma")) is False:
        ok = bool(probe.get("hovered_highlighted")) and probe.get("peer_highlighted") is False
        return "hover_highlight" if ok else "unknown"
    if dom.get("hover_enabled") is False and bool(dom.get("same_lemma")) is False:
        ok = (
            bool(probe.get("hover_suppressed"))
            and bool(probe.get("active_subtoken_marked"))
            and bool(probe.get("camel_selected"))
            and bool(probe.get("case_unselected"))
        )
        return "active_subtoken" if ok else "unknown"
    return "unknown"


def _classify_observed_provider(evidence: dict[str, Any]) -> str:
    rendered = evidence.get("rendered_text")
    db_dest = evidence.get("db_word_destination")
    if not rendered or rendered != db_dest:
        return "unknown"
    new_trans_reqs = evidence.get("new_trans_reqs") or []
    new_if_reqs = evidence.get("new_if_reqs") or []
    offline_false = int(evidence.get("offline_probe_false_count") or 0)
    if (
        new_if_reqs
        and not new_trans_reqs
        and offline_false == 0
        and db_dest == "trans_Tisch"
        and evidence.get("db_ipa") == "/ipa_Tisch/"
    ):
        return "intellifiller"
    trans_providers = {r.get("provider") for r in new_trans_reqs}
    if not new_if_reqs and trans_providers == {"google"} and offline_false == 0 and db_dest == "google: Tisch":
        return "google"
    if not new_if_reqs and trans_providers == {"argos"} and db_dest == "argos: Tisch":
        return "offline" if offline_false >= 1 else "argos"
    return "unknown"


def _classify_observed_audio(evidence: dict[str, Any]) -> str:
    speech_calls = evidence.get("speech_calls") or []
    new_tts_calls = evidence.get("new_tts_calls") or []
    audio_reqs = evidence.get("audio_reqs") or []
    if speech_calls and not new_tts_calls and not audio_reqs:
        first = speech_calls[0]
        if first.get("text") == "Tisch" and first.get("lang") == "de":
            return "browser_tts"
        return "unknown"
    if (
        not speech_calls
        and audio_reqs
        and evidence.get("synth_status") == 200
        and str(evidence.get("synth_content_type") or "").startswith("audio/wav")
        and evidence.get("synth_text") == "Tisch"
        and new_tts_calls
    ):
        stateless_flags = {bool(c.get("stateless")) for c in new_tts_calls}
        if stateless_flags == {True}:
            return "stateless_gtts"
        if stateless_flags == {False}:
            return "anki_tts_cli"
    return "unknown"


def _verify_german_edge_case_dom(page: Any) -> None:
    tisch_row = page.locator('[data-testid="kw-lemma-row"]').filter(
        has=page.locator('[data-testid="kw-cell-lemma"]', has_text="Tisch")
    ).first
    baum_row = page.locator('[data-testid="kw-lemma-row"]').filter(
        has=page.locator('[data-testid="kw-cell-lemma"]', has_text="Baum")
    ).first
    assert tisch_row.locator('.kw-gender-m').count() == 1
    assert baum_row.locator('.kw-gender-m').count() == 1
    tisch_title = (tisch_row.locator('[data-testid="kw-cell-lemma"]').get_attribute("title") or "").lower()
    baum_title = (baum_row.locator('[data-testid="kw-cell-lemma"]').get_attribute("title") or "").lower()
    assert "der tisch" in tisch_title, tisch_title
    assert "der baum" in baum_title, baum_title
    im_tokens = page.locator('[data-testid="kw-source-token"][data-lower-clean="im"]:visible')
    assert im_tokens.count() >= 1


def _observe_audio_dispatch(
    world: E2EWorld,
    page: Any,
    tisch_tok: Any,
    audio_reqs: list[str],
) -> dict[str, Any]:
    before_calls = len(world.tts.read_calls())
    before_reqs = len(audio_reqs)
    before_perf = int(
        page.evaluate(
            "() => performance.getEntriesByType('resource')"
            ".filter(e => e.name.includes('/api/v1/audio/synthesize')).length"
        )
    )
    synth_responses: list[dict[str, Any]] = []

    def _on_response(resp: Any) -> None:
        if "/api/v1/audio/synthesize" in resp.url:
            synth_responses.append(
                {
                    "status": resp.status,
                    "content_type": resp.headers.get("content-type") or "",
                    "text": (resp.request.post_data_json or {}).get("text", ""),
                }
            )

    page.evaluate("() => { window.__kwSpeechCalls = []; }")
    page.on("response", _on_response)
    try:
        tisch_tok.click()
        page.wait_for_function(
            """(prevPerf) => {
                const speech = Array.isArray(window.__kwSpeechCalls) && window.__kwSpeechCalls.length >= 1;
                const synth = performance.getEntriesByType('resource')
                    .filter(e => e.name.includes('/api/v1/audio/synthesize')).length > prevPerf;
                return speech || synth;
            }""",
            arg=before_perf,
        )
        _settle_frames(page)
    finally:
        page.remove_listener("response", _on_response)

    speech_calls = page.evaluate("() => window.__kwSpeechCalls || []")
    last_synth = synth_responses[-1] if synth_responses else None
    return {
        "speech_calls": speech_calls,
        "audio_reqs": list(audio_reqs[before_reqs:]),
        "new_tts_calls": world.tts.read_calls()[before_calls:],
        "synth_status": last_synth["status"] if last_synth else None,
        "synth_content_type": last_synth["content_type"] if last_synth else "",
        "synth_text": last_synth["text"] if last_synth else "",
    }


def _observe_highlight_axis_behavior(
    page: Any, dom_state: dict[str, Any], before_geom: dict[str, Any]
) -> dict[str, Any]:
    haus_tokens = page.locator('[data-testid="kw-source-token"][data-lower-clean="haus"]:visible')
    assert haus_tokens.count() >= 2
    if dom_state.get("hover_enabled") is True:
        haus_tokens.first.hover()
        _settle_frames(page)
        hovered_cls = haus_tokens.first.get_attribute("class") or ""
        peer_cls = haus_tokens.nth(1).get_attribute("class") or ""
        _assert_lines_and_rects_unchanged(before_geom, _full_line_geometry_snapshot(page))
        return {
            "hovered_highlighted": "hl-mvp-hover" in hovered_cls,
            "peer_highlighted": "lemma-peer-highlight" in peer_cls,
        }
    haus_tokens.first.hover()
    _settle_frames(page)
    hovered_cls = haus_tokens.first.get_attribute("class") or ""
    peer_cls = haus_tokens.nth(1).get_attribute("class") or ""
    hover_suppressed = ("hl-mvp-hover" not in hovered_cls) and ("lemma-peer-highlight" not in peer_cls)
    camel_tok = page.locator('[data-testid="kw-source-token"][data-lower-clean="camel"]:visible').first
    camel_tok.click()
    _settle_frames(page)
    camel_cls = camel_tok.get_attribute("class") or ""
    camel_row = page.locator('[data-testid="kw-lemma-row"]').filter(
        has=page.locator('[data-testid="kw-cell-lemma"]', has_text="camel")
    ).first
    case_row = page.locator('[data-testid="kw-lemma-row"]').filter(
        has=page.locator('[data-testid="kw-cell-lemma"]', has_text="case")
    ).first
    _assert_lines_and_rects_unchanged(before_geom, _full_line_geometry_snapshot(page))
    return {
        "hover_suppressed": hover_suppressed,
        "active_subtoken_marked": "active-subtoken" in camel_cls,
        "camel_selected": camel_row.get_attribute("data-selected") == "1",
        "case_unselected": case_row.get_attribute("data-selected") == "0",
    }


def _observe_reword_provider_outcome(
    world: E2EWorld,
    page: Any,
    zid: str,
    offline_probe_state: dict[str, int],
) -> dict[str, Any]:
    trans_before = len(world.twins.translation.requests)
    if_before = len(world.twins.intellifiller.requests)
    probe_before = int(offline_probe_state.get("false_count") or 0)
    tisch_row = page.locator('[data-testid="kw-lemma-row"]').filter(
        has=page.locator('[data-testid="kw-cell-lemma"]', has_text="Tisch")
    ).first
    if tisch_row.get_attribute("data-selected") != "1":
        tisch_row.click()
    assert tisch_row.get_attribute("data-selected") == "1"

    with page.expect_response(lambda r: "/session/reword" in r.url and r.status == 200):
        page.get_by_test_id("kw-btn-reword").click()

    page.wait_for_function(
        """() => {
            const rows = Array.from(document.querySelectorAll('[data-testid="kw-lemma-row"]'));
            const row = rows.find(r => {
                const l = r.querySelector('[data-testid="kw-cell-lemma"]');
                return l && l.textContent.trim() === 'Tisch';
            });
            const c = row && row.querySelector('[data-testid="kw-cell-translation"]');
            const txt = c ? c.textContent.trim() : '';
            return Boolean(txt && txt !== 'стол');
        }"""
    )
    rendered_text = (tisch_row.locator('[data-testid="kw-cell-translation"]').text_content() or "").strip()
    world.flush_pending_saves(page)
    tisch_word = next(w for w in world.get_words(zid) if w["sentence_index"] == 1 and w["token_order"] == 1)
    return {
        "new_trans_reqs": list(world.twins.translation.requests[trans_before:]),
        "new_if_reqs": list(world.twins.intellifiller.requests[if_before:]),
        "offline_probe_false_count": int(offline_probe_state.get("false_count") or 0) - probe_before,
        "rendered_text": rendered_text,
        "db_word_destination": str(tisch_word.get("word_destination") or ""),
        "db_ipa": str(tisch_word.get("ipa") or ""),
    }


@pytest.fixture(scope="module")
def _observed_interaction_registry():
    registry: dict[str, dict[str, str]] = {}
    yield registry
    if len(registry) == len(INTERACTION_PAIRWISE_CASES):
        uncovered = _evaluate_observed_matrix_coverage(list(registry.values()))
        assert uncovered == set(), f"Observed pairwise matrix missed 2-way pairs: {sorted(uncovered)}"


def _observe_interaction_case(
    e2e_world: E2EWorld,
    e2e_page: Any,
    zid: str,
    offline_probe_state: dict[str, int],
    audio_reqs: list[str],
    *,
    click_overview: bool,
) -> dict[str, str]:
    # Intentionally omit ?theme= so [ui] theme config is verified as actually honored at runtime.
    e2e_world.open_desk(e2e_page, zid)
    if click_overview:
        e2e_page.get_by_test_id("kw-tab-chip-1").click()
        assert e2e_page.get_by_test_id("kw-tab-chip-1").get_attribute("aria-selected") == "true"
    _settle_frames(e2e_page)

    dom_state = _read_effective_runtime_dom(e2e_page)
    _verify_german_edge_case_dom(e2e_page)

    before_geom = _full_line_geometry_snapshot(e2e_page)
    tisch_tok = e2e_page.locator('[data-testid="kw-source-token"][data-lower-clean="tisch"]:visible').first
    audio_evidence = _observe_audio_dispatch(e2e_world, e2e_page, tisch_tok, audio_reqs)
    _assert_lines_and_rects_unchanged(before_geom, _full_line_geometry_snapshot(e2e_page))

    tisch_tok.click(button="right")
    _settle_frames(e2e_page)
    tisch_tok.click(button="right")
    _settle_frames(e2e_page)
    _assert_lines_and_rects_unchanged(before_geom, _full_line_geometry_snapshot(e2e_page))

    hl_probe = _observe_highlight_axis_behavior(e2e_page, dom_state, before_geom)
    provider_evidence = _observe_reword_provider_outcome(e2e_world, e2e_page, zid, offline_probe_state)
    _assert_lines_and_rects_unchanged(before_geom, _full_line_geometry_snapshot(e2e_page))
    return {
        "display_mode": _classify_observed_display_mode(dom_state),
        "provider": _classify_observed_provider(provider_evidence),
        "highlight": _classify_observed_highlight(dom_state, hl_probe),
        "theme": dom_state["theme"],
        "audio": _classify_observed_audio(audio_evidence),
    }


@pytest.mark.parametrize("case", INTERACTION_PAIRWISE_CASES, ids=_interaction_case_id)
def test_ui_interaction_pairwise_matrix(
    e2e_world: E2EWorld,
    e2e_page: Any,
    monkeypatch: pytest.MonkeyPatch,
    _observed_interaction_registry: dict[str, dict[str, str]],
    case: dict[str, str],
) -> None:
    """Task 6.2 / Phase 5 F9: Verify 129/129 observed 2-way pairs with zero expected-value substitution."""
    case_idx = INTERACTION_PAIRWISE_CASES.index(case)
    zid = f"202612200620{case_idx + 1:02d}"
    console_errors: list[str] = []
    audio_reqs: list[str] = []
    e2e_page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
    e2e_page.on("request", lambda req: audio_reqs.append(req.url) if "/api/v1/audio/synthesize" in req.url else None)
    e2e_page.add_init_script(_BROWSER_TTS_STUB_JS)

    offline_probe_state = _apply_interaction_case_config(e2e_world, case, monkeypatch=monkeypatch)
    _seed_interaction_matrix_session(e2e_world, zid, single_sentence=(case["display_mode"] == "single"))
    e2e_page.set_viewport_size({"width": 1024, "height": 768})
    observed = _observe_interaction_case(
        e2e_world,
        e2e_page,
        zid,
        offline_probe_state,
        audio_reqs,
        click_overview=(case["display_mode"] == "overview"),
    )
    _assert_effective_runtime_settings(case, observed)
    _observed_interaction_registry[_interaction_case_id(case)] = observed
    assert console_errors == [], f"Unexpected console errors in {case}: {console_errors}"


def test_ui_interaction_matrix_forced_ignored_settings_detected_live(
    e2e_world: E2EWorld,
    e2e_page: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 5 Task 5.5 / Step 7.17 Task 3.2: Live ignored provider, display_mode, and audio fail immediately."""
    # 1. Expected provider='google', forced runtime provider='argos' -> AssertionError mentions 'provider'
    fake_google_case = {
        "display_mode": "single",
        "provider": "google",
        "highlight": "hover_highlight",
        "theme": "dark",
        "audio": "browser_tts",
    }
    e2e_page.add_init_script(_BROWSER_TTS_STUB_JS)
    audio_reqs: list[str] = []
    e2e_page.on("request", lambda req: audio_reqs.append(req.url) if "/api/v1/audio/synthesize" in req.url else None)
    offline_state = _apply_interaction_case_config(e2e_world, fake_google_case, monkeypatch=monkeypatch)
    e2e_world.config.set("pipeline", "lemma_reprocess_provider", "argos")
    zid_p = "20261221550001"
    _seed_interaction_matrix_session(e2e_world, zid_p, single_sentence=True)
    e2e_page.set_viewport_size({"width": 1024, "height": 768})
    obs_p = _observe_interaction_case(
        e2e_world, e2e_page, zid_p, offline_state, audio_reqs, click_overview=False
    )
    assert obs_p["display_mode"] == "single"
    assert obs_p["provider"] == "argos"
    assert obs_p["audio"] == "browser_tts"
    with pytest.raises(AssertionError, match="provider"):
        _assert_effective_runtime_settings(fake_google_case, obs_p)

    # 2. Expected display_mode='multi', seeded single-sentence no-tab DOM -> AssertionError mentions 'display_mode'
    fake_multi_case = dict(fake_google_case, display_mode="multi", provider="argos")
    with pytest.raises(AssertionError, match="display_mode"):
        _assert_effective_runtime_settings(fake_multi_case, obs_p)

    # 3. Expected audio='stateless_gtts' while runtime actually used 'browser_tts' -> fails immediately with 'audio'
    fake_stateless_case = dict(fake_google_case, provider="argos", audio="stateless_gtts")
    with pytest.raises(AssertionError, match="audio"):
        _assert_effective_runtime_settings(fake_stateless_case, obs_p)

    # 4. Expected audio='browser_tts', forced runtime audio='stateless_gtts' -> observed immediately without timeout
    e2e_world.config.set("audio", "playback_engine", "stateless_gtts")
    zid_a = "20261223550002"
    _seed_interaction_matrix_session(e2e_world, zid_a, single_sentence=True)
    obs_a = _observe_interaction_case(
        e2e_world, e2e_page, zid_a, offline_state, audio_reqs, click_overview=False
    )
    assert obs_a["audio"] == "stateless_gtts"
    with pytest.raises(AssertionError, match="audio"):
        _assert_effective_runtime_settings(dict(fake_google_case, provider="argos", audio="browser_tts"), obs_a)


def test_ui_interaction_matrix_concurrent_save_and_edge_cases(
    e2e_world: E2EWorld,
    e2e_page: Any,
) -> None:
    """Task 6.2: Concurrent Re-word + manual save preserves contractions, der/m., repeated Haus, and geometry."""
    zid = "20261220062099"
    console_errors: list[str] = []
    e2e_page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

    e2e_world.config.set("sentences_mode", "enabled", "true")
    e2e_world.config.set("sentences_mode", "delivery_mode", "container")
    e2e_world.config.set("pipeline", "lemma_reprocess_provider", "intellifiller")
    e2e_world.config.set("rendering", "hover_highlight", "true")
    e2e_world.config.set("rendering", "highlight_same_lemma", "true")
    e2e_world.config.set("audio", "lmb_play", "false")
    e2e_world.config.set("audio", "rmb_play", "false")
    e2e_world.config.set("ui", "theme", "dark")

    _seed_interaction_matrix_session(e2e_world, zid, single_sentence=False)
    e2e_page.set_viewport_size({"width": 1024, "height": 768})
    e2e_world.open_desk(e2e_page, zid)
    _settle_frames(e2e_page)
    _verify_german_edge_case_dom(e2e_page)
    before_geom = _full_line_geometry_snapshot(e2e_page)

    e2e_world.twins.intellifiller.gate_event.clear()
    e2e_world.twins.intellifiller.on_request_event.clear()
    tisch_row = e2e_page.locator('[data-testid="kw-lemma-row"]').filter(
        has=e2e_page.locator('[data-testid="kw-cell-lemma"]', has_text="Tisch")
    ).first
    baum_row = e2e_page.locator('[data-testid="kw-lemma-row"]').filter(
        has=e2e_page.locator('[data-testid="kw-cell-lemma"]', has_text="Baum")
    ).first
    tisch_row.click()
    assert tisch_row.get_attribute("data-selected") == "1"

    with e2e_page.expect_response(lambda r: "/session/reword" in r.url and r.status == 200):
        e2e_page.get_by_test_id("kw-btn-reword").click()
        assert e2e_world.twins.intellifiller.on_request_event.wait(5.0)
        baum_trans = baum_row.get_by_test_id("kw-cell-translation")
        baum_trans.dblclick()
        editor = e2e_page.get_by_test_id("kw-cell-editor")
        editor.wait_for(state="visible")
        editor.fill("ручное дерево")
        e2e_page.keyboard.press("Enter")
        e2e_world.twins.intellifiller.gate_event.set()

    e2e_page.wait_for_function(
        """() => {
            const rows = Array.from(document.querySelectorAll('[data-testid="kw-lemma-row"]'));
            const t = rows.find(r => r.querySelector('[data-testid="kw-cell-lemma"]').textContent.trim() === 'Tisch');
            const b = rows.find(r => r.querySelector('[data-testid="kw-cell-lemma"]').textContent.trim() === 'Baum');
            return t && t.querySelector('[data-testid="kw-cell-translation"]').textContent.trim() === 'trans_Tisch'
                && b && b.querySelector('[data-testid="kw-cell-translation"]').textContent.trim() === 'ручное дерево';
        }"""
    )
    e2e_world.flush_pending_saves(e2e_page)
    _assert_lines_and_rects_unchanged(before_geom, _full_line_geometry_snapshot(e2e_page))

    s1_words = [w for w in e2e_world.get_words(zid) if w["sentence_index"] == 1]
    by_coord = {(w["token_order"], w["lemma"]): w for w in s1_words}
    assert by_coord[(1, "Tisch")]["word_destination"] == "trans_Tisch"
    assert by_coord[(5, "Baum")]["word_destination"] == "ручное дерево"
    assert by_coord[(2, "in")]["word_destination"] == "в"
    assert by_coord[(2, "der")]["word_destination"] == "в (арт.)"
    assert by_coord[(0, "der")]["word_destination"] == "этот"
    assert by_coord[(3, "Haus")]["word_destination"] == "дом"
    assert (by_coord[(7, "case")]["word_destination"] or "") == ""

    e2e_world.reload_desk(e2e_page)
    _settle_frames(e2e_page)
    _verify_german_edge_case_dom(e2e_page)
    assert console_errors == [], f"Unexpected console errors: {console_errors}"
