"""Recorded valid pairs and critical Re-word browser journeys, with real storage."""
import itertools
import json
import re
import threading

import pytest
from playwright.sync_api import expect

import kardenwort_controller as controller
import kardenwort_desk as desk
from tests.reword_contract_support import backend, provider_name, world
from tests.sqlite_document_support import wait_state
from tests.test_reword_desktop_persistence import open_generated_desktop
from tests.test_reword_feedback_presentation import GEOMETRY, assert_on_screen

AXES = dict(theme=['dark', 'light', 'white', 'compact'], dock=['top', 'bottom', 'inline'],
            scope=['overview', 'child'], selector=['row', 'visual'],
            provider=['google', 'intellifiller'], timing=['immediate', 'held'],
            outcome=['success', 'failure', 'lost'])


def pairs(row):
    return {(a, row[a], b, row[b]) for a, b in itertools.combinations(AXES, 2)}


def matrix():
    candidates = [dict(zip(AXES, values)) for values in itertools.product(*AXES.values())]
    # An aborted-before-dispatch request cannot also hold a provider invocation.
    candidates = [row for row in candidates if row['outcome'] != 'lost' or row['timing'] == 'immediate']
    rows = []
    for index, values in enumerate(itertools.product(AXES['scope'], AXES['selector'], AXES['timing'], AXES['outcome'])):
        scope, selector, timing, outcome = values
        if outcome == 'lost' and timing == 'held':
            continue
        rows.append(dict(theme=AXES['theme'][index % 4], dock=AXES['dock'][index % 3],
                         scope=scope, selector=selector, timing=timing, outcome=outcome,
                         provider=AXES['provider'][index % 2]))
    required = set().union(*(pairs(row) for row in candidates))
    uncovered = required - set().union(*(pairs(row) for row in rows))
    while uncovered:
        row = max(candidates, key=lambda row: len(pairs(row) & uncovered))
        rows.append(row)
        uncovered -= pairs(row)
    return rows, required


CASES, REQUIRED = matrix()


def test_reword_matrix_covers_valid_pairs_and_direct_critical_combinations(tmp_path):
    assert set().union(*(pairs(row) for row in CASES)) == REQUIRED
    critical = {(row['scope'], row['selector'], row['timing'], row['outcome']) for row in CASES}
    assert len(critical) == 20
    (tmp_path / 'reword-matrix.json').write_text(json.dumps(dict(axes=AXES, rows=CASES,
        valid_pairs=len(REQUIRED), critical_combinations=len(critical)), indent=2), encoding='utf-8')


@pytest.mark.parametrize('provider_name,case', [(row['provider'], row) for row in CASES],
                         ids=['-'.join(row.values()) for row in CASES])
def test_reword_configuration_journey(page, world, case, monkeypatch, tmp_path):
    world.config.read_dict({'ui': {'theme': case['theme']},
                            'sentences_mode': {'tab_bar_position': case['dock']}})
    errors = open_generated_desktop(page, world, 'Haus. Baum.')
    wait_state(page)
    page.evaluate('seq => WorkspaceTabs.switchToTab(seq)', 1 if case['scope'] == 'overview' else 2)
    expect(page.locator('body')).to_have_class(re.compile('theme-' + case['theme']))
    assert page.locator('#tab-bar-position').text_content() == case['dock']
    if case['selector'] == 'row':
        page.locator('#lemma-table tr[data-row-id="0"]').click()
    else:
        page.locator(f'#source-container .word[data-word-idx="{world.visual("Haus")}"]').click()
    page.evaluate('window.flushPendingSaves()')
    before, geometry = world.snapshot(), page.evaluate(GEOMETRY)
    entered, release, calls = threading.Event(), threading.Event(), []
    original = world.provider.query if case['provider'] == 'intellifiller' else world.provider.translate

    def provider(*args, **kwargs):
        calls.append(True)
        entered.set()
        if case['timing'] == 'held':
            assert release.wait(15)
        if case['outcome'] == 'failure':
            raise RuntimeError('Matrix provider rejected')
        return original(*args, **kwargs)

    module = desk if case['provider'] == 'intellifiller' else controller
    method = 'query_intellifiller_server' if case['provider'] == 'intellifiller' else 'translate_lemmas_fast_path'
    monkeypatch.setattr(module, method, provider)
    if case['outcome'] == 'lost':
        page.route('**/session/reword', lambda route: route.abort('failed'))
    button = page.locator('#kw-btn-reword')
    try:
        if case['timing'] == 'held':
            page.clock.install()
            page.clock.pause_at(page.evaluate('Date.now()'))
            button.click()
            assert entered.wait(6)
            page.clock.fast_forward(25001)
            expect(button).to_be_disabled()
            assert world.snapshot() == before
            with page.expect_response('**/session/reword'):
                release.set()
            page.clock.resume()
        else:
            button.click()
        expect(button).to_be_enabled()
        status = page.get_by_role('status', name='Re-word status', exact=True)
        if case['outcome'] == 'success':
            toast = page.locator('.kw-toast-success')
            expect(toast).to_contain_text('Re-word completed')
            assert world.values() == {(1, 0): 'fresh-Haus', (2, 0): 'tree'}
            expect(status).to_be_hidden()
        else:
            toast = page.locator('.kw-toast-error')
            expect(status).to_contain_text('result unknown' if case['outcome'] == 'lost' else 'Matrix provider rejected')
            assert_on_screen(status)
            assert world.snapshot() == before
        expect(toast).to_have_css('opacity', '1')
        assert_on_screen(toast)
        assert page.evaluate(GEOMETRY) == geometry
        assert len(calls) == (0 if case['outcome'] == 'lost' else 1)
        page.screenshot(path=str(tmp_path / 'feedback.png'))
        assert errors == []
    finally:
        release.set()
        page.close()
