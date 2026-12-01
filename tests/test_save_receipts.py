"""Deletion recovery across real HTTP, SQLite and mounted browser history."""

import shutil
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
import requests
from playwright.sync_api import expect

import kardenwort_save_receipts as receipts
from kardenwort_db import KardenwortDB
from tests.controller_test_support import controller_world
from tests.reword_contract_support import ZID
from tests.sqlite_document_support import wait_state
from tests.test_daily_control_persistence import daily_page
from tests.test_reliability_action_matrix import MATRIX, configure, flush
from tests.test_release_boundary_contracts import wait_for_held


@pytest.fixture
def receipt_world(controller_world):
    url, server = controller_world
    case = next(row for row in MATRIX['rows'] if row['audio'] == 'disabled')
    adapter, _ = configure(server, case)
    return url, server.api_key, adapter.db


def snapshot(**changes):
    return dict(session_zid=ZID, language='de',
                save_request_id=f'{int(time.time())}-{uuid.uuid4().hex}',
                deltas=[dict(row_id=0, sentence_idx=1, token_order=0, column='_delete', value=True)]) | changes


def post(world, body, route='save', *, authenticated=True):
    url, token, _ = world
    return requests.post(f'{url}/session/{route}', json=body, timeout=5,
                         headers={'X-API-Token': token} if authenticated else {})


def test_receipt_reads_require_auth_and_match_snapshot(receipt_world):
    _, _, db = receipt_world
    before = db.get_words_by_session(ZID, parse_json=False)
    body = snapshot()
    for path in ('save', 'save-receipt'):
        assert post(receipt_world, body, path, authenticated=False).status_code in (401, 403)
    committed = post(receipt_world, body)
    assert committed.ok, committed.text
    result = committed.json()['data']
    assert result['deleted_rows'][0]['restore'] == before[:1]
    assert post(receipt_world, body).json()['data'] == result
    assert post(receipt_world, body, 'save-receipt').json()['data'] == {
        'status': 'committed', 'result': result,
    }
    for route in ('save', 'save-receipt'):
        assert post(receipt_world, body | {'language': 'en'}, route).status_code == 409
    other_session = '20261130000000'
    db.insert_session(dict(zid=other_session, slug='owned', source_language='de', source_raw_text='Haus.'))
    for route in ('save', 'save-receipt'):
        assert post(receipt_world, body | {'session_zid': other_session}, route).status_code == 409
    assert db.get_words_by_session(ZID, parse_json=False) == before[1:]


def test_receipt_failure_rolls_back_deletion(receipt_world):
    _, _, db = receipt_world
    before = db.get_words_by_session(ZID)
    with db.transaction() as conn:
        conn.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON save_receipts
                        BEGIN SELECT RAISE(ABORT, 'owned receipt failure'); END""")
    body = snapshot()
    assert not post(receipt_world, body).ok
    assert db.get_words_by_session(ZID) == before
    with db.transaction() as conn:
        assert conn.execute('SELECT count(*) FROM save_receipts').fetchone()[0] == 0
        conn.execute('DROP TRIGGER reject_receipt')
    assert post(receipt_world, body).ok
    assert db.get_words_by_session(ZID) == before[1:]


def test_legacy_save_keeps_its_acknowledgement(receipt_world):
    _, _, db = receipt_world
    before = db.get_words_by_session(ZID, parse_json=False)
    body = snapshot()
    del body['save_request_id']
    saved = post(receipt_world, body)
    assert saved.ok, saved.text
    assert saved.json()['data']['deleted_rows'] == [body['deltas'][0] | {'restore': before[:1]}]
    assert db.get_words_by_session(ZID, parse_json=False) == before[1:]
    with db.transaction() as conn:
        assert conn.execute('SELECT count(*) FROM save_receipts').fetchone()[0] == 0


def test_original_and_resolution_serialize_under_one_writer(receipt_world):
    _, _, db = receipt_world
    before = db.get_words_by_session(ZID)
    body = snapshot()
    start = Barrier(3)

    def dispatch(route):
        start.wait(timeout=5)
        response = post(receipt_world, body, route)
        assert response.ok, response.text
        return response.json()['data']

    with ThreadPoolExecutor(max_workers=3) as pool:
        original, first, second = [pool.submit(dispatch, route) for route in ('save', 'save-receipt', 'save-receipt')]
        outcome = first.result(timeout=10)
        assert second.result(timeout=10) == outcome
        if outcome['status'] == 'committed':
            assert original.result(timeout=10) == outcome['result']
            assert db.get_words_by_session(ZID) == before[1:]
        else:
            assert outcome == original.result(timeout=10) == {'status': 'uncommitted'}
            assert db.get_words_by_session(ZID) == before


def test_fence_survives_until_original_expires(receipt_world, monkeypatch):
    _, _, db = receipt_world
    before = db.get_words_by_session(ZID)
    issued = int(time.time())
    now = [issued]
    monkeypatch.setattr(receipts, 'time', lambda: now[0])
    fenced = snapshot()
    assert post(receipt_world, fenced, 'save-receipt').json()['data'] == {'status': 'uncommitted'}
    now[0] = issued + receipts.RECOVERY_SECONDS - 1
    assert post(receipt_world, fenced).json()['data'] == {'status': 'uncommitted'}
    now[0] += 1
    current = snapshot(save_request_id=f'{now[0]}-{uuid.uuid4().hex}')
    assert post(receipt_world, current, 'save-receipt').ok
    with db.transaction() as conn:
        assert conn.execute('SELECT request_id FROM save_receipts').fetchone()[0] == current['save_request_id']
    for route in ('save', 'save-receipt'):
        assert post(receipt_world, fenced, route).status_code == 409
    now[0] = issued
    assert post(receipt_world, fenced).status_code == 409
    assert db.get_words_by_session(ZID) == before


def test_existing_database_receives_only_additive_migration(tmp_path):
    previous = tmp_path / 'migrations'
    previous.mkdir()
    migrations = Path(__file__).resolve().parents[1] / 'schemas' / 'migrations'
    for migration in migrations.glob('*.sql'):
        if not migration.name.endswith('_save_receipts.sql'):
            shutil.copyfile(migration, previous / migration.name)
    path = tmp_path / 'previous.db'
    db = KardenwortDB(path, migrations_dir=previous, resolved_paths={'results_dir': tmp_path})
    db.run_migrations()
    db.insert_session(dict(zid=ZID, slug='owned', source_language='de', source_raw_text='Haus.'))
    with db.transaction() as conn:
        before = dict(conn.execute('SELECT * FROM sessions').fetchone())
    upgraded = KardenwortDB(path, resolved_paths={'results_dir': tmp_path})
    upgraded.run_migrations()
    with upgraded.transaction() as conn:
        assert dict(conn.execute('SELECT * FROM sessions').fetchone()) == before
        assert conn.execute('SELECT count(*) FROM save_receipts').fetchone()[0] == 0


@pytest.mark.parametrize('latest', ['undo', 'redo', 'conflict', 'other-edit'])
def test_recover_lost_delete_preserves_latest_intent(daily_page, latest):
    page, _, adapter = daily_page
    page.locator('#source-container .word:visible').first.click()
    flush(page)
    before = adapter.db.get_words_by_session(ZID)
    raw_target = adapter.db.get_words_by_session(ZID, parse_json=False)[0]
    held = []
    page.route('**/session/save', lambda route: held.append(route))
    page.keyboard.press('Delete')
    page.keyboard.press('Control+s')
    wait_for_held(page, held, 1)
    page.keyboard.press('Control+z')
    if latest == 'redo':
        page.keyboard.press('Control+y')
    if latest != 'undo':
        assert held[0].fetch().ok
    if latest == 'conflict':
        with adapter.db.transaction() as conn:
            record = raw_target | {'word_destination': 'replacement'}
            adapter._insert_restored_word(conn, ZID, record['token_order'], record, set(record))
    if latest == 'other-edit':
        page.evaluate('WorkspaceTabs.switchToTab(3)')
        cell = page.locator('#lemma-table td[data-col="WordDestination"]:visible')
        cell.dblclick()
        editor = cell.locator('input.cell-editor')
        editor.fill('edited tree')
        editor.press('Enter')
    held[0].abort('failed')
    notifications = page.locator('#kw-toast-container')
    expect(notifications).to_contain_text('Save failed')
    assert page.evaluate('isDirty()')
    if latest == 'undo':
        requests = []
        page.on('request', lambda request: requests.append(request.url.split('?')[0]))
        page.keyboard.press('F5')
        expect(notifications).to_contain_text('Delete Save outcome is unresolved')
        assert not any(url.endswith(('/session/status', '/session/save', '/session/save-receipt')) for url in requests)
    with page.expect_response('**/session/save-receipt') as resolution:
        page.keyboard.press('Control+s')
    assert resolution.value.ok
    if latest == 'conflict':
        wait_for_held(page, held, 2)
        response = held[1].fetch()
        assert response.status == 409
        held[1].fulfill(response=response)
        expect(notifications).to_contain_text('replaced by another writer')
        assert page.evaluate('isDirty()')
        assert adapter.db.get_words_by_session(ZID) == [
            before[0] | {'word_destination': 'replacement'}, *before[1:],
        ]
        return
    if latest == 'other-edit':
        wait_for_held(page, held, 2)
        response = held[1].fetch()
        assert response.ok, response.text()
        held[1].fulfill(response=response)
        page.wait_for_function('!isDirty()')
        assert adapter.db.get_words_by_session(ZID) == [before[0], before[1] | {'word_destination': 'edited tree'}]
        return
    page.wait_for_function('!isDirty()')
    assert len(held) == 1
    assert adapter.db.get_words_by_session(ZID) == (before if latest == 'undo' else before[1:])
    page.reload()
    wait_state(page)
    assert not page.evaluate('isDirty()')


@pytest.mark.parametrize('daily_page', ['repeated-lemma'], indirect=True)
def test_recover_lost_grouped_delete_restores_membership_and_focus(daily_page):
    page, _, adapter = daily_page
    page.evaluate('WorkspaceTabs.switchToTab(1)')
    page.locator('#source-container .word:visible').first.click()
    flush(page)
    before = adapter.db.get_words_by_session(ZID)
    assert [(row['sentence_index'], row['token_order'], row['selected']) for row in before] == [(1, 0, 0), (2, 0, 0)]
    assert adapter.get_overview_selection_coords(ZID) == {(1, 0), (2, 0)}
    selection = page.evaluate('getSelectedRows()')
    focus = page.evaluate('AppState.activeTokenSelections')
    held = []
    page.route('**/session/save', lambda route: held.append(route))
    page.keyboard.press('Delete')
    page.keyboard.press('Control+s')
    wait_for_held(page, held, 1)
    page.keyboard.press('Control+z')
    assert held[0].fetch().ok
    assert adapter.db.get_words_by_session(ZID) == []
    held[0].abort('failed')
    expect(page.locator('#kw-toast-container')).to_contain_text('Save failed')
    page.keyboard.press('Control+s')
    wait_for_held(page, held, 2)
    recovered = held[1].fetch()
    assert recovered.ok, recovered.text()
    held[1].fulfill(response=recovered)
    page.wait_for_function('!isDirty()')
    assert page.evaluate('getSelectedRows()') == selection
    assert page.evaluate('AppState.activeTokenSelections') == focus
    assert adapter.db.get_words_by_session(ZID) == before
    page.reload()
    wait_state(page)
    assert adapter.db.get_words_by_session(ZID) == before
    assert adapter.get_overview_selection_coords(ZID) == {(1, 0), (2, 0)}
