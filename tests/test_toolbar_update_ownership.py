"""Update contracts on generated assets, real controller and owned SQLite."""
import ast
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.test_toolbar_outcome_reproductions import operation_page
from tests.controller_test_support import controller_world
from tests.reword_contract_support import ZID
from tests.test_release_boundary_contracts import wait_for_held
from tests.test_intent_architecture import complexity, functions
from kardenwort_unresolved_work import value_state, project_work, project_sqlite_work


def fail_text(adapter):
    adapter.persist_retext(ZID, {1: '[FAILED]', 2: 'Tree.'}, {1: '[FAILED]', 2: 'Tree.'}, provenance='live:fixture')


@pytest.mark.parametrize('value,provenance,expected', [
    ('A pause... then more.', '', 'complete'), ('', 'live:google', 'complete'),
    ('', '', 'unknown'), (None, '', 'missing'), ('[FAILED]', '', 'failed'),
])
def test_raw_work_evidence_does_not_guess_from_prose(value, provenance, expected):
    assert value_state(value, provenance) == expected


def test_work_projection_preserves_repeated_local_occurrence_identity():
    bundle = dict(headers=['TokenOrder', 'SentenceSourceIndex', 'WordDestination'],
                  data_rows=[['0', '1', '[FAILED]'], ['0', '2', 'valid...']],
                  sentences=[dict(sentence_index=1, sentence_destination='')])
    assert project_work(bundle, {}) == dict(text=dict(state='unknown', sentence_indices=[1]),
        lemmas=[dict(sentence_idx=1, token_order=0, state='failed')])


@pytest.mark.parametrize('destination', ['', 'unchanged...'])
def test_raw_sqlite_acknowledged_values_remain_complete(destination):
    bundle = dict(session={}, words=[dict(token_order=0, sentence_index=1,
        word_destination=destination, word_provenance='live:google')],
        sentences=[dict(sentence_index=1, sentence_destination=destination, text_provenance='live:google')])
    assert project_sqlite_work(bundle) == dict(text=dict(state='complete', sentence_indices=[]), lemmas=[])


def test_work_projection_core_is_pure_and_bounded():
    tree = ast.parse(Path('kardenwort_unresolved_work.py').read_text(encoding='utf-8'))
    assert {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)} == {'kardenwort_translation_validation'}
    assert not any(isinstance(node, ast.Import) for node in ast.walk(tree))
    assert max(complexity(node) for node in functions(tree)) <= 7


def test_update_observes_rejected_recovery_after_real_status_read(operation_page):
    page, server, adapter, errors = operation_page
    fail_text(adapter)
    snapshot = adapter.restore_session(ZID)
    calls = []

    def reject(route):
        calls.append(route.request.post_data_json)
        route.fulfill(status=503, json=dict(status='error', message='Fixture recovery rejected', trace_id='fixture-recovery-trace'))

    page.route('**/session/retext', reject)
    page.locator('#kw-btn-update').click()
    region = page.get_by_role('status', name='Update status', exact=True)
    expect(region).to_contain_text('recovery failed')
    expect(region).to_contain_text('fixture-recovery-trace')
    assert len(calls) == 1
    assert adapter.restore_session(ZID) == snapshot
    assert page.evaluate('fixtureReloads') == 0
    assert server.translation_service.provider_calls == []
    assert errors == []


def test_update_joins_owned_retext_and_blocks_duplicates_beyond_25_seconds(operation_page):
    page, _, adapter, errors = operation_page
    fail_text(adapter)
    held = []
    page.route('**/session/retext', lambda route: held.append(route))
    page.clock.install()
    page.evaluate('void onRetextClick()')
    wait_for_held(page, held, 1)
    page.evaluate('void onUpdateClick()')
    expect(page.get_by_role('status', name='Update status', exact=True)).to_contain_text('recovery pending')
    page.clock.run_for(26000)
    expect(page.locator('#kw-btn-update')).to_be_disabled()
    expect(page.locator('#kw-btn-retext')).to_be_disabled()
    page.evaluate('void onUpdateClick(); void onUpdateClick(); void onRetextClick()')
    assert len(held) == 1
    held[0].fulfill(response=held[0].fetch())
    expect(page.locator('#kw-btn-update')).to_be_enabled()
    assert adapter.restore_session(ZID)['sentences'][0]['sentence_destination'] == 'google: Haus.'
    assert errors == []


@pytest.mark.parametrize('status,body', [(403, {'status': 'error', 'message': 'Fixture forbidden'}),
    (200, {'status': 'error', 'message': 'Fixture rejected'}), (200, {'unexpected': True})])
def test_update_rejects_status_failure_without_reload(operation_page, status, body):
    page, _, adapter, errors = operation_page
    before = adapter.restore_session(ZID)
    page.route('**/session/status?*', lambda route: route.fulfill(status=status, json=body))
    page.locator('#kw-btn-update').click()
    expect(page.get_by_role('status', name='Update status', exact=True)).to_contain_text('Update failed')
    assert page.evaluate('fixtureReloads') == 0
    assert adapter.restore_session(ZID) == before
    assert errors == []


def test_query_refresh_cannot_repeat_failed_recovery(operation_page):
    page, server, adapter, errors = operation_page
    fail_text(adapter)
    calls = []
    page.route('**/session/retext', lambda route: (calls.append(route.request), route.abort('failed')))
    page.locator('#kw-btn-update').click()
    status = page.get_by_role('status', name='Update status', exact=True)
    expect(status).to_contain_text('outcome unknown')
    status.get_by_role('button', name='Refresh view', exact=True).click()
    expect(page.locator('.kw-toast-info').last).to_contain_text('View refreshed')
    assert len(calls) == 1
    assert server.translation_service.provider_calls == []
    assert errors == []


def test_successful_update_promise_waits_for_recovery_and_keeps_card(operation_page):
    page, _, adapter, errors = operation_page
    fail_text(adapter)
    held = []
    page.route('**/session/retext', lambda route: held.append(route))
    page.evaluate('window.fixtureSettled=false; void onUpdateClick().then(() => fixtureSettled=true)')
    wait_for_held(page, held, 1)
    assert page.evaluate('fixtureSettled') is False
    page.evaluate('WorkspaceTabs.switchToTab(3)')
    held[0].fulfill(response=held[0].fetch())
    page.wait_for_function('fixtureSettled')
    assert page.evaluate('WorkspaceTabs.getActiveSentenceIdx()') == 2
    assert adapter.restore_session(ZID)['sentences'][1]['sentence_destination'] == 'google: Baum.'
    assert errors == []


def test_cold_and_warm_work_evidence_is_read_only(operation_page):
    page, server, adapter, errors = operation_page
    fail_text(adapter)
    before = adapter.restore_session(ZID)
    replies = []
    for cold in (False, True):
        if cold:
            server.arbiter.sessions.pop(ZID, None)
        reply = page.request.get(f'http://127.0.0.1:{server.server_port}/session/status?zid={ZID}', headers={'X-API-Token': server.api_key})
        assert reply.ok, reply.text()
        replies.append(reply.json()['data']['unresolved_work'])
    assert replies[0] == replies[1]
    assert replies[0]['text'] == dict(state='failed', sentence_indices=[1])
    assert adapter.restore_session(ZID) == before
    assert errors == []


@pytest.mark.parametrize('reload', [False, True])
def test_failed_prerequisite_preserves_selection_and_stops_update_or_reload(operation_page, reload):
    page, _, _, errors = operation_page
    reads, recoveries = [], []
    page.route('**/session/save', lambda route: route.fulfill(status=503, json={'status': 'error', 'message': 'Fixture save rejected'}))
    page.route('**/session/status?*', lambda route: (reads.append(route.request), route.abort('failed')))
    page.route('**/session/retext', lambda route: (recoveries.append(route.request), route.abort('failed')))
    page.locator('#source-container .word[data-word-idx]').first.click()
    page.evaluate('force => { void onUpdateClick(force); }', reload)
    expect(page.locator('.kw-toast-error').last).to_be_visible()
    assert page.evaluate('isDirty()') is True
    assert reads == recoveries == []
    assert page.evaluate('fixtureReloads') == 0
    assert errors == []


def test_explicit_reload_and_f5_preserve_save_gates(operation_page):
    page, _, _, errors = operation_page
    page.locator('#source-container .word[data-word-idx]').first.click()
    page.keyboard.press('F5')
    expect(page.locator('.kw-toast-success').last).to_contain_text('Session updated')
    assert page.evaluate('isDirty()') is False
    assert page.evaluate('fixtureReloads') == 0
    page.evaluate('onUpdateClick(true)')
    assert page.evaluate('fixtureReloads') == 1
    assert errors == []


def test_obsolete_update_cannot_apply_or_announce_in_new_origin(operation_page):
    page, _, _, errors = operation_page
    held = []
    page.route('**/session/status?*', lambda route: held.append(route))
    page.evaluate('window.fixtureSettled=false; void onUpdateClick().then(() => fixtureSettled=true)')
    wait_for_held(page, held, 1)
    response = held[0].fetch()
    before = page.locator('#translation-container').inner_html()
    page.evaluate("document.getElementById('session-zid').textContent='20261129230725'")
    held[0].fulfill(response=response)
    page.wait_for_function('fixtureSettled')
    assert page.locator('#translation-container').inner_html() == before
    assert not page.evaluate("fixtureToasts.some(text => text.includes('Session updated'))")
    assert page.evaluate('fixtureReloads') == 0
    assert errors == []


def test_retained_update_failure_does_not_change_workspace_geometry(operation_page):
    page, _, _, errors = operation_page
    measure = '''() => ['#source-container','#translation-container','#lemma-table','#kw-action-toolbar'].map(selector => {
        const element = document.querySelector(selector), box = element.getBoundingClientRect();
        return [box.x,box.y,box.width,box.height];
    })'''
    before = page.evaluate(measure)
    page.route('**/session/status?*', lambda route: route.fulfill(status=500, json={'status':'error','message':'Fixture status failed'}))
    page.locator('#kw-btn-update').click()
    expect(page.get_by_role('status', name='Update status', exact=True)).to_be_visible()
    assert page.evaluate(measure) == before
    assert errors == []


def test_update_javascript_functions_have_bounded_branching():
    import re
    from tests.test_preference_js_structure import function_body
    source = Path('web/js/features/update.js').read_text(encoding='utf-8')
    names = ['coordinate','payload','hasProjection','validRows','wrongOrigin','rejected',
             'view','targets','textTarget','transition','busy','read','recover','failure','locked','submit','refresh']
    measured = {name: 1+len(re.findall(r'\b(?:if|for|while|case|catch)\b|&&|\|\||\?', function_body(source,name))) for name in names}
    assert max(measured.values()) <= 7, measured


@pytest.mark.parametrize('pending_sentence', [1, 2], ids=['matching-owner', 'conflicting-owner'])
def test_reword_recovery_observes_existing_owner_without_retargeting_selection(operation_page, pending_sentence):
    page, _, adapter, errors = operation_page
    # The raw marker must survive the status projection even though displayed cells sanitize it.
    with adapter.db.get_connection() as connection:
        connection.execute('UPDATE words SET word_destination=? WHERE session_zid=? AND sentence_index=1', ('[FAILED]', ZID))
    page.evaluate('seq => WorkspaceTabs.switchToTab(seq)', pending_sentence + 1)
    page.locator(f'#source-container .word[data-word-idx][data-sentence-idx="{pending_sentence}"]:visible').first.click()
    page.evaluate('flushPendingSaves()')
    before = page.locator('#source-container .word.selected').count()
    held = []
    page.route('**/session/reword', lambda route: held.append(route))
    page.evaluate('void onRewordClick()')
    wait_for_held(page, held, 1)
    page.evaluate('window.fixtureSettled=false; void onUpdateClick().then(() => fixtureSettled=true)')
    region = page.get_by_role('status', name='Update status', exact=True)
    if pending_sentence == 2:
        expect(region).to_contain_text('different occurrence')
    else:
        expect(region).to_contain_text('recovery pending')
        assert page.evaluate('fixtureSettled') is False
    assert len(held) == 1
    held[0].fulfill(status=503, json={'status':'error','message':'Fixture owner rejected'})
    page.wait_for_function('fixtureSettled')
    assert page.locator('#source-container .word.selected').count() == before
    assert errors == []
