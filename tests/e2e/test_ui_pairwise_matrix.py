"""Pairwise UI geometry and stationary-scroll E2E matrix across theme, zoom, dock, filter, and gesture."""
from __future__ import annotations

import itertools
from typing import Any

import pytest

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
