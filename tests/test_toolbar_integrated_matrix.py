"""Pair-covered toolbar interleavings through the generated browser and real HTTP."""

import itertools
import json
import re

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from kardenwort_events import EventDispatcher
from tests.controller_test_support import controller_world
from tests.reword_contract_support import TOKEN, ZID
from tests.test_export_button_busy_state import _read_exported_tsv
from tests.test_release_boundary_contracts import use_backend, wait_for_held
from tests.test_reliability_action_matrix import configure, flush, open_card
from tests.test_reword_desktop_persistence import open_generated_desktop
from tests.test_reword_feedback_presentation import assert_on_screen
from tests.test_toolbar_feedback_integration import ERROR, safe_message
from tests.test_toolbar_outcome_reproductions import operation_page


AXES = {
    'theme': ('dark', 'light', 'white', 'compact'),
    'dock': ('top', 'bottom', 'inline'),
    'width': (1280, 420),
    'scope': ('overview', 'child'),
    'selector': ('row', 'visual'),
    'timing': ('held', 'aged'),
    'reword': ('rejected', 'unknown'),
    'export': ('saved', 'unknown'),
    'storage': ('sqlite', 'tsv'),
}


def pairs(row):
    return set(itertools.combinations(row.items(), 2))


def matrix():
    names = tuple(AXES)
    candidates = [dict(zip(names, values)) for values in itertools.product(*AXES.values())]
    required = set().union(*(pairs(row) for row in candidates))
    # Keep the complete theme/dock/width cross regardless of its pair coverage.
    critical = itertools.product(AXES['theme'], AXES['dock'], AXES['width'])
    rows = [
        dict(zip(names, (*layout, AXES['scope'][i % 2], AXES['selector'][(i // 2) % 2],
                         'aged', 'rejected', 'unknown' if i % 3 == 0 else 'saved', 'sqlite')))
        for i, layout in enumerate(critical)
    ]
    remaining = required - set().union(*(pairs(row) for row in rows))
    while remaining:
        row = max(candidates, key=lambda candidate: len(pairs(candidate) & remaining))
        rows.append(row)
        remaining.difference_update(pairs(row))
    return rows, required


CASES, REQUIRED = matrix()


def case_id(row):
    return '-'.join(map(str, row.values()))


def test_integrated_matrix_plan_has_all_valid_pairs(tmp_path):
    assert set().union(*(pairs(row) for row in CASES)) == REQUIRED
    assert len({case_id(row) for row in CASES}) == len(CASES)
    (tmp_path / 'toolbar-matrix-plan.json').write_text(json.dumps({
        'axes': AXES, 'rows': CASES, 'required_pairs': sorted(REQUIRED, key=str),
        'host': 'main',
    }, indent=2), encoding='utf-8')


GEOMETRY = """() => {
    const box = r => [r.x + scrollX, r.y + scrollY, r.width, r.height];
    const source = document.getElementById('source-container');
    const range = document.createRange();
    range.selectNodeContents(source);
    return {
        lines: Array.from(range.getClientRects(), box),
        content: Array.from(document.querySelectorAll(
            '#source-container, #lemma-table, #lemma-table td, #kw-action-toolbar'), el => {
            const r = el.getBoundingClientRect();
            return document.getElementById('kw-action-toolbar').contains(el) ?
                [r.x, r.y, r.width, r.height] : box(r);
        })
    };
}"""


def check_theme(status):
    assert status.evaluate("""el => {
        const style = getComputedStyle(el);
        const probe = document.createElement('span');
        probe.style.backgroundColor = 'var(--bg-card)';
        probe.style.color = 'var(--text-color)';
        el.appendChild(probe);
        const expected = getComputedStyle(probe);
        const matches = style.backgroundColor === expected.backgroundColor &&
                        style.color === expected.color &&
                        style.backgroundColor !== style.color;
        probe.remove();
        return matches;
    }""")


def reachable_controls(status):
    expect(status).to_be_visible()
    for button in status.get_by_role('button').all():
        if button.is_visible():
            button.scroll_into_view_if_needed()
            assert_on_screen(button)


def select_haus(page, selector):
    if selector == 'row':
        page.locator('#lemma-table tr[data-row-id]').filter(has_text='Haus').click()
    else:
        page.locator('#source-container .word:visible').filter(has_text=re.compile('^Haus$')).click()
    flush(page)


def publish_finished(page):
    # Observe delivery through the real stream callback while preserving its logic.
    page.evaluate("""() => {
        const apply = window.receiveUpdate;
        window.fixtureFinishEvents = 0;
        window.receiveUpdate = payload => {
            if (payload.toolbarMatrixFinished) window.fixtureFinishEvents++;
            return apply(payload);
        };
    }""")
    EventDispatcher.get_instance().publish(ZID, {
        'stage': 'finished', 'status': 'success', 'session_zid': ZID, 'toolbarMatrixFinished': True,
    })
    page.wait_for_function('fixtureFinishEvents === 1')


@pytest.mark.parametrize('case', CASES, ids=case_id)
def test_export_pending_across_reword_and_read_only_recovery(page, controller_world, tmp_path, case, record_property):
    url, server = controller_world
    adapter, world = configure(server, dict(provider='google', theme=case['theme'], audio='off'))
    if case['storage'] == 'tsv':
        path = world.path(ZID)
        desk.save_tsv_rows_safely(path, *adapter.load_tsv_rows(path))
        adapter = use_backend(server, 'tsv')
    record_property('toolbar_matrix', json.dumps(case))
    favorites = tmp_path / 'favorites'
    server.config.read_dict({
        'ui': {'theme': case['theme']},
        'sentences_mode': {'tab_bar_position': case['dock']},
        'settings': {'favorites_output_dir': str(favorites), 'save_to_favorites_on_export': 'true',
                     'send_to_anki_after_export': 'false'},
    })
    server.resolved_paths['favorites_output_dir'] = favorites
    adapter.resolved_paths['favorites_output_dir'] = favorites
    page.set_viewport_size({'width': case['width'], 'height': 900})
    errors = open_generated_desktop(page, world, 'Haus. Baum.')
    active = 1 if case['scope'] == 'overview' else 2
    open_card(page, active)
    expect(page.locator('body')).to_have_class(re.compile('theme-' + case['theme']))
    assert page.locator('#tab-bar-position').text_content() == case['dock']
    page.evaluate('token => window.API_TOKEN = token', TOKEN)
    page.evaluate('args => SSEBridge.connect(args.zid,args.url,args.token)', dict(zid=ZID, url=url, token=TOKEN))
    page.wait_for_function("document.getElementById('sse-status-indicator').dataset.sync === 'synced'")
    select_haus(page, case['selector'])
    stored = adapter.load_tsv_rows(world.path(ZID))
    _, headers, rows = stored
    assert [
        (int(row[headers.index('SentenceSourceIndex')]), int(row[headers.index('TokenOrder')]))
        for row in rows
    ] == [(1, 0), (2, 0)]
    geometry = page.evaluate(GEOMETRY)
    requests, held = [], []
    page.on('request', lambda request: requests.append(request.url.split('?')[0].removeprefix(url)))
    page.route('**/session/export', lambda route: held.append(route))
    rejected = lambda route: route.fulfill(status=503, json=ERROR)
    page.route('**/session/reword', rejected if case['reword'] == 'rejected' else lambda route: route.abort('failed'))
    page.clock.install()
    try:
        page.get_by_role('button', name='Send to Anki', exact=True).click()
        wait_for_held(page, held, 1)
        expect(page.locator('#kw-btn-export')).to_be_disabled()
        page.get_by_role('button', name='Re-word', exact=True).click()
        reword = page.get_by_role('status', name='Re-word status', exact=True)
        if case['reword'] == 'rejected':
            expect(reword).to_contain_text('Quota unavailable')
            safe_message(reword.inner_text())
        else:
            expect(reword).to_contain_text('server may still be processing')
        if case['timing'] == 'aged':
            page.clock.run_for(26000)
        expect(page.locator('#kw-btn-export')).to_be_disabled()
        page.evaluate("document.getElementById('kw-btn-export').click(); void onSendToAnkiClick()")
        assert requests.count('/session/export') == 1
        assert requests.count('/session/reword') == 1
        assert held[0].request.post_data_json['target_coordinates'] == [{'sentence_idx': 1, 'token_order': 0}]
        assert not list(favorites.glob('*.tsv'))
        reachable_controls(reword)
        check_theme(reword)
        refresh = reword.get_by_role('button', name='Refresh view', exact=True)
        with page.expect_response('**/session/status?*') as refreshed:
            refresh.press('Enter')
        assert refreshed.value.ok
        expect(page.get_by_role('region', name='Action notifications')).to_contain_text('View refreshed')
        publish_finished(page)
        page.evaluate('WorkspaceTabs.projectActiveMetadata()')
        expect(reword).to_be_visible()
        expect(page.locator('#kw-btn-export')).to_be_disabled()
        tabs = page.get_by_role('navigation')
        tabs.get_by_role('button', name='3', exact=True).click()
        page.wait_for_function('WorkspaceTabs.getActiveTabSeq() === 3')
        expect(page.locator('#kw-btn-export')).to_be_disabled()
        expect(reword).to_be_visible()
        tabs.get_by_role('button', name=str(active), exact=True).click()
        page.wait_for_function('seq => WorkspaceTabs.getActiveTabSeq() === seq', arg=active)
        assert page.evaluate(GEOMETRY) == geometry
        assert requests.count('/session/retext') == 0
        assert requests.count('/session/reword') == 1
        assert requests.count('/session/export') == 1

        route = held.pop()
        result = route.fetch()
        assert result.ok, result.text()
        assert result.json()['data']['delivery_state'] == 'favorites_saved'
        if case['export'] == 'unknown':
            route.abort('failed')
            export = page.get_by_role('status', name='Export status', exact=True)
            expect(export).to_contain_text('result unknown')
            reachable_controls(export)
            reachable_controls(reword)
            check_theme(export)
            export.get_by_role('button', name='Dismiss', exact=True).press('Enter')
            expect(export).to_be_hidden()
            expect(reword).to_be_visible()
        else:
            route.fulfill(response=result)
            expect(page.get_by_role('region', name='Action notifications')).to_contain_text('saved to favorites')
        assert [row['WordSource'] for row in _read_exported_tsv(favorites)] == ['Haus']
        assert adapter.load_tsv_rows(world.path(ZID)) == stored
        assert server.translation_service.provider_calls == []
        assert page.evaluate(GEOMETRY) == geometry
        reword.get_by_role('button', name='Dismiss', exact=True).press('Enter')
        expect(reword).to_be_hidden()
        assert errors == []
    finally:
        for route in held:
            route.abort('failed')
        page.close()


def test_repeated_f5_has_one_status_read_while_update_is_pending(operation_page):
    page, server, adapter, errors = operation_page
    before = adapter.db.get_session_bundle(ZID)
    held = []
    page.route('**/session/status?*', lambda route: held.append(route))
    page.evaluate("""() => {
        window.f5Repeats = 0;
        document.addEventListener('keydown', event => {
            if (event.key === 'F5' && event.repeat) window.f5Repeats++;
        }, true);
    }""")
    page.keyboard.down('F5')
    try:
        wait_for_held(page, held, 1)
        page.keyboard.down('F5')
        page.keyboard.down('F5')
        assert page.evaluate('f5Repeats') == 2
        expect(page.locator('#kw-btn-update')).to_be_disabled()
        assert len(held) == 1
        response = held[0].fetch()
        assert response.ok
        held[0].fulfill(response=response)
        expect(page.get_by_role('region', name='Action notifications')).to_contain_text('Session updated')
        assert len(held) == 1
        assert adapter.db.get_session_bundle(ZID) == before
        assert server.translation_service.provider_calls == []
        assert errors == []
    finally:
        page.keyboard.up('F5')
