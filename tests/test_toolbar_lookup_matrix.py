"""Outcome and persistence pairs for the standalone lookup export hosts."""

import itertools
import json
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from tests.test_controller_integration import running_controller
from tests.test_export_button_busy_state import (
    HEADERS, TOKEN, ZID, _configure_world, _open_page, _read_exported_tsv, _seed_session,
)
from tests.test_release_boundary_contracts import use_backend, wait_for_held
from tests.test_reliability_action_matrix import flush
from tests.test_toolbar_integrated_matrix import case_id, check_theme, pairs, reachable_controls


AXES = {
    'host': ('canonical', 'legacy'),
    'storage': ('sqlite', 'tsv'),
    'theme': ('dark', 'light', 'white', 'compact'),
    'width': (1280, 420),
    'timing': ('immediate', 'aged'),
    'outcome': ('ready', 'favorites', 'partial', 'unknown'),
}


def matrix():
    candidates = [dict(zip(AXES, values)) for values in itertools.product(*AXES.values())]
    required = set().union(*(pairs(row) for row in candidates))
    remaining = required.copy()
    rows = []
    while remaining:
        row = max(candidates, key=lambda candidate: len(pairs(candidate) & remaining))
        rows.append(row)
        remaining.difference_update(pairs(row))
    return rows, required


CASES, REQUIRED = matrix()


class WrongTsvExportOccurrence(AssertionError):
    """TSV export wrote the physical row at a rendered row's position."""


def lookup_case(row):
    marks = []
    if row['storage'] == 'tsv' and row['outcome'] != 'ready':
        marks.append(pytest.mark.xfail(
            strict=True, raises=WrongTsvExportOccurrence,
            reason='TSV export does not apply explicit occurrence coordinates before positional selection',
        ))
    return pytest.param(row, id=case_id(row), marks=marks)


def test_lookup_matrix_plan_has_all_valid_pairs(tmp_path):
    assert set().union(*(pairs(row) for row in CASES)) == REQUIRED
    (tmp_path / 'toolbar-lookup-matrix.json').write_text(json.dumps({
        'axes': AXES, 'rows': CASES, 'required_pairs': sorted(REQUIRED, key=str),
        'scope': 'standalone', 'selector': 'row-checkbox',
    }, indent=2), encoding='utf-8')


def lookup_html(server, rows, case):
    html = desk.render_lookup_html(
        'Zebra.\nAlpha.', 'de', 'ru', server.config, server.resolved_paths, ZID,
        {'theme': case['theme'], 'sections': ['source', 'translation', 'lemmas'],
         'lemma_columns': ['inflected', 'lemma', 'translation'], 'server_port': server.server_port,
         'server_enabled': True},
        [], HEADERS, rows, 'Зебра.\nАльфа.', session_zid=ZID, api_token=TOKEN, server_enabled=True,
        fingerprint=desk.compute_content_fingerprint(rows),
    )
    if case['host'] == 'legacy':
        # Use the retained compatibility button and its registered lookup handler.
        html = html.replace('id="kw-btn-export"', 'id="kw-export-btn" onclick="kwExportSelected()"', 1)
    return html


def faulted_import(calls):
    def run(path, *args, **kwargs):
        calls.append(path.read_bytes())
        return False, 'Owned importer rejected'
    return run


def check_lookup_outcome(page, imports, requests, outcome):
    expected_status = {'ready': 200, 'favorites': 200, 'partial': 500, 'unknown': 200}
    assert len(requests) == 1
    payload, status_code = requests[0]
    assert status_code == expected_status[outcome]
    assert payload['target_coordinates'] == [{'sentence_idx': 2, 'token_order': 0}]
    if outcome in ('partial', 'unknown'):
        status = page.get_by_role('status', name='Export status', exact=True)
        expect(status).to_contain_text('Favorites saved' if outcome == 'partial' else 'result unknown')
        reachable_controls(status)
        check_theme(status)
        page.evaluate('kwExportSelected()')
        assert len(requests) == 1
        status.get_by_role('button', name='Dismiss', exact=True).press('Enter')
        expect(status).to_be_hidden()
    assert len(imports) == (1 if outcome == 'partial' else 0)


def check_lookup_artifact(favorites, imports, case):
    if case['outcome'] == 'ready':
        assert not list(favorites.glob('*.tsv'))
        return
    found = [(row['WordSource'], row['SentenceSource']) for row in _read_exported_tsv(favorites)]
    if imports:
        assert imports == [next(favorites.glob('*.tsv')).read_bytes()]
    if case['storage'] == 'tsv' and found == [('Zebra', 'Zebra.')]:
        raise WrongTsvExportOccurrence(found)
    assert found == [('Alpha', 'Alpha.')]


@pytest.mark.parametrize('case', [lookup_case(row) for row in CASES])
def test_standalone_lookup_export_outcome_pairs(page, tmp_path, running_controller, monkeypatch, case, record_property):
    url, server, adapter = running_controller
    favorites = _configure_world(server, adapter, tmp_path)
    rows = _seed_session(adapter)
    record_property('toolbar_lookup_matrix', json.dumps(case))
    if case['storage'] == 'tsv':
        use_backend(server, 'tsv')
        path = Path(server.resolved_paths['results_dir']) / (ZID + '-export-busy-state.de.tsv')
        desk.save_tsv_rows_safely(path, [], HEADERS, rows)
    page.set_viewport_size({'width': case['width'], 'height': 900})
    errors = _open_page(page, url, lookup_html(server, rows, case))
    expect(page.locator('body')).to_have_class(re.compile('theme-' + case['theme']))
    page.locator('#lemma-table tr[data-row-id]').filter(has_text='Alpha').get_by_role('checkbox').check()
    flush(page)
    outcome = case['outcome']
    server.config.set('settings', 'save_to_favorites_on_export', str(outcome != 'ready').lower())
    server.config.set('settings', 'send_to_anki_after_export', str(outcome == 'partial').lower())
    server.config.set('settings', 'detach_import_on_send', 'false')
    imports = []
    monkeypatch.setattr(desk, 'run_synchronous_import', faulted_import(imports))
    held, requests = [], []

    def deliver(route):
        result = route.fetch()
        requests.append((route.request.post_data_json, result.status))
        if outcome == 'unknown':
            route.abort('failed')
        else:
            route.fulfill(response=result)

    aged = case['timing'] == 'aged'
    page.route('**/api/v1/export', (lambda route: held.append(route)) if aged else deliver)
    if aged:
        page.clock.install()
    button = page.locator('#kw-export-btn' if case['host'] == 'legacy' else '#kw-btn-export')
    try:
        if case['host'] == 'legacy':
            button.click()
        else:
            page.evaluate('kwExportSelected()')
        if aged:
            wait_for_held(page, held, 1)
            page.clock.run_for(26000)
            expect(button).to_be_disabled()
            assert not list(favorites.glob('*.tsv'))
            deliver(held.pop())
        if outcome in ('ready', 'favorites'):
            expect(page.get_by_role('region', name='Action notifications')).to_contain_text(
                'prepared for export' if outcome == 'ready' else 'saved to favorites',
            )
        else:
            # The transport callback may follow the browser's request notification.
            expect(page.get_by_role('status', name='Export status', exact=True)).to_be_visible()
        expect(button).to_be_enabled()
        check_lookup_outcome(page, imports, requests, outcome)
        assert errors == []
        check_lookup_artifact(favorites, imports, case)
    finally:
        for route in held:
            route.abort('failed')
        page.close()
