"""Cross-control acceptance through generated gestures and owned persistence."""

import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from kardenwort_state_runtime import preference_store
from tests.controller_test_support import controller_world
from tests.reword_contract_support import ZID
from tests.sqlite_document_support import wait_state
from tests.test_daily_control_persistence import daily_page
from tests.test_export_button_busy_state import (
    ZID as LOOKUP_ZID,
    _configure_world,
    _open_page,
    _read_exported_tsv,
    _render_host_html,
    _seed_session,
)
from tests.test_controller_integration import running_controller
from tests.test_preference_acknowledgments import preference_page, preference_world
from tests.test_release_boundary_contracts import wait_for_held
from tests.test_reliability_action_matrix import flush
from tests.test_toolbar_outcome_reproductions import operation_page


class MissingPrerequisiteDiagnostic(AssertionError):
    """A stopped action omitted the failed Save stage from its explanation."""


class LostDeletionReversal(AssertionError):
    """The desired inverse disappeared from the dirty snapshot after a lost acknowledgement."""


class UnhandledCloseDelivery(AssertionError):
    """The best-effort pagehide request produced an unhandled rejection."""


class DuplicateRetryDispatch(AssertionError):
    """The Retry helper started another request for an origin already pending."""


def edit_translation(page, value):
    cell = page.locator('#lemma-table td[data-col="WordDestination"]')
    cell.dblclick()
    editor = cell.locator('input.cell-editor')
    editor.fill(value)
    editor.press('Enter')
    return cell.locator('.scrollable-cell')


@pytest.mark.parametrize('control,endpoint', [
    pytest.param('Update', '/session/status', marks=pytest.mark.xfail(
        strict=True, raises=MissingPrerequisiteDiagnostic, reason='Update labels the failed prerequisite as Update failure',
    )),
    pytest.param('Re-text', '/session/retext', marks=pytest.mark.xfail(
        strict=True, raises=MissingPrerequisiteDiagnostic, reason='Re-text omits the failed Save stage',
    )),
    ('Re-word', '/session/reword'),
    ('Send to Anki', '/session/export'),
])
def test_registered_command_stops_after_save_transport_failure(operation_page, control, endpoint):
    page, server, adapter, errors = operation_page
    page.locator('#source-container .word[data-word-idx]').first.click()
    flush(page)
    before = adapter.db.get_session_bundle(ZID)
    cell = edit_translation(page, 'owned pending edit')
    requests = []
    page.on('request', lambda request: requests.append(request.url.split('?')[0]))
    page.route('**/session/save', lambda route: route.abort('failed'))
    with page.expect_event('requestfailed', predicate=lambda request: request.url.endswith('/session/save')):
        if control == 'Update':
            page.keyboard.press('F5')
        else:
            page.get_by_role('button', name=control, exact=True).click()
    notifications = page.get_by_role('region', name='Action notifications')
    expect(notifications).to_contain_text('Failed to fetch')
    expect(cell).to_have_text('owned pending edit')
    assert page.evaluate('isDirty()')
    assert sum(url.endswith('/session/save') for url in requests) == 1
    assert not any(url.endswith(endpoint) for url in requests)
    assert adapter.db.get_session_bundle(ZID) == before
    assert server.translation_service.provider_calls == []
    assert errors == []
    messages = notifications.locator('[id$="-message"], .kw-toast-error').all_inner_texts()
    if not any('Failed to fetch' in message and re.search(r'\bsav(?:e|ing)\b', message, re.IGNORECASE)
               for message in messages):
        raise MissingPrerequisiteDiagnostic(messages)


def test_committed_save_with_lost_ack_preserves_newer_edit_and_reloads(daily_page):
    page, _, adapter = daily_page
    before = adapter.db.get_words_by_session(ZID)
    cell = edit_translation(page, 'first snapshot')
    held = []
    page.route('**/session/save', lambda route: held.append(route))
    with page.expect_request('**/session/save'):
        page.keyboard.press('Control+s')
    wait_for_held(page, held, 1)
    cell = edit_translation(page, 'newer snapshot')
    first = held[0].fetch()
    assert first.ok, first.text()
    words = adapter.db.get_words_by_session(ZID)
    assert words[0]['word_destination'] == 'first snapshot'
    assert words[1] == before[1]
    held[0].abort('failed')
    expect(page.locator('#kw-toast-container')).to_contain_text('Save failed')
    assert page.evaluate('isDirty()')
    expect(cell).to_have_text('newer snapshot')
    with page.expect_request('**/session/save'):
        page.keyboard.press('Control+s')
    wait_for_held(page, held, 2)
    second = held[1].fetch()
    assert second.ok, second.text()
    held[1].fulfill(response=second)
    page.wait_for_function('!isDirty()')
    page.reload()
    wait_state(page)
    expect(cell).to_have_text('newer snapshot')
    words = adapter.db.get_words_by_session(ZID)
    assert words[0]['word_destination'] == 'newer snapshot'
    assert words[1] == before[1]
    assert len(held) == 2


@pytest.mark.xfail(
    strict=True, raises=LostDeletionReversal, reason='Undo loses its inverse after committed Delete acknowledgement is lost',
)
def test_delete_undo_during_lost_save_restores_exact_occurrence(daily_page):
    page, _, adapter = daily_page
    page.locator('#source-container .word:visible').first.click()
    flush(page)
    before = adapter.db.get_words_by_session(ZID)
    held = []
    page.route('**/session/save', lambda route: held.append(route))
    page.keyboard.press('Delete')
    with page.expect_request('**/session/save'):
        page.keyboard.press('Control+s')
    wait_for_held(page, held, 1)
    page.keyboard.press('Control+z')
    saved = held[0].fetch()
    assert saved.ok, saved.text()
    assert adapter.db.get_words_by_session(ZID) == before[1:]
    held[0].abort('failed')
    expect(page.locator('#kw-toast-container')).to_contain_text('Save failed')
    if not page.evaluate('isDirty()'):
        raise LostDeletionReversal(page.evaluate('getDeltas()'))
    with page.expect_request('**/session/save'):
        page.keyboard.press('Control+s')
    wait_for_held(page, held, 2)
    restored = held[1].fetch()
    assert restored.ok, restored.text()
    held[1].fulfill(response=restored)
    page.wait_for_function('!isDirty()')
    page.reload()
    wait_state(page)
    expect(page.locator('#lemma-table td[data-col="WordDestination"] .scrollable-cell')).to_have_text('house')
    assert adapter.db.get_words_by_session(ZID) == before
    assert len(held) == 2


def test_show_all_alias_preserves_unsaved_intent_and_retries_same_value(preference_page):
    page, _, held, server = preference_page
    store = preference_store(server.config, server.resolved_paths)
    selected = page.get_by_role('button', name='Selected', exact=True)
    selected.click()
    wait_for_held(page, held, 1)
    page.get_by_role('button', name='show all words', exact=True).click()
    first = held[0].fetch()
    assert first.ok, first.text()
    held.pop(0).fulfill(response=first)
    wait_for_held(page, held, 1)
    assert store.get('filter_selected_only') is True
    held.pop(0).abort('failed')
    expect(selected).to_have_attribute('data-preference-state', 'failed')
    assert page.evaluate('AppState.filterSelectedOnly') is False
    assert store.get('filter_selected_only') is True
    selected.click()
    wait_for_held(page, held, 1)
    retried = held.pop(0)
    response = retried.fetch()
    assert response.ok, response.text()
    retried.fulfill(response=response)
    expect(selected).to_have_attribute('data-preference-state', 'saved')
    assert not held
    assert store.get('filter_selected_only') is False
    page.reload()
    wait_state(page)
    assert page.evaluate('AppState.filterSelectedOnly') is False


def test_update_and_retry_with_no_eligible_work_do_not_retranslate(operation_page):
    page, server, adapter, errors = operation_page
    before = adapter.db.get_session_bundle(ZID)
    requests = []
    page.on('request', lambda request: requests.append(request.url.split('?')[0]))
    with page.expect_response('**/session/status?*') as status:
        page.keyboard.press('F5')
    assert status.value.ok
    expect(page.get_by_role('region', name='Action notifications')).to_contain_text('Session updated')
    with page.expect_response('**/session/retry') as retried:
        page.evaluate('zid => retrySession(zid)', ZID)
    assert retried.value.ok, retried.value.text()
    expect(page.get_by_role('region', name='Action notifications')).to_contain_text('Retry complete')
    assert not any(url.endswith(('/session/retext', '/session/reword')) for url in requests)
    assert sum(url.endswith('/session/retry') for url in requests) == 1
    assert adapter.db.get_session_bundle(ZID) == before
    assert server.translation_service.provider_calls == []
    assert errors == []


@pytest.mark.xfail(
    strict=True, raises=DuplicateRetryDispatch, reason='Session Retry has no pending request owner',
)
def test_second_session_retry_joins_pending_origin(daily_page):
    page, server, adapter = daily_page
    edit_translation(page, '')
    flush(page)
    before = adapter.db.get_words_by_session(ZID)
    assert before[0]['word_destination'] == ''
    page.evaluate("""() => {
        const send = window.fetch.bind(window);
        window.retryDispatches = 0;
        window.fetch = (url, options) => {
            if (new URL(url, location.href).pathname === '/session/retry') window.retryDispatches++;
            return send(url, options);
        };
    }""")
    held = []
    page.route('**/session/retry', lambda route: held.append(route))
    page.evaluate('zid => retrySession(zid)', ZID)
    wait_for_held(page, held, 1)
    page.evaluate('zid => retrySession(zid)', ZID)
    count = page.evaluate('retryDispatches')
    wait_for_held(page, held, count)
    for route in held:
        result = route.fetch()
        assert result.ok, result.text()
        route.fulfill(response=result)
    expect(page.get_by_role('region', name='Action notifications')).to_contain_text('Retry complete')
    words = adapter.db.get_words_by_session(ZID)
    assert words[0]['word_destination'] == 'google: Haus'
    assert words[0]['word_provenance'] == 'live:google'
    assert words[1] == before[1]
    if count > 1:
        raise DuplicateRetryDispatch(f'{count} real requests for one pending origin')
    assert count == 1
    assert len(server.translation_service.provider_calls) == 1


@pytest.mark.xfail(
    strict=True, raises=UnhandledCloseDelivery, reason='The pagehide keepalive promise has no rejection handler',
)
def test_hand_tool_and_close_keep_pending_edit_without_unacknowledged_success(operation_page):
    page, _, adapter, errors = operation_page
    before = adapter.db.get_session_bundle(ZID)
    token = page.locator('#source-container .word:visible').first
    geometry = token.bounding_box()
    for control in ('Meta+Shift+a', 'Control+Shift+a'):
        page.keyboard.press(control)
        assert page.evaluate('window.__persistentSelectableMode') is (control == 'Meta+Shift+a')
        assert token.bounding_box() == geometry
    assert adapter.db.get_session_bundle(ZID) == before
    cell = edit_translation(page, 'unacknowledged close edit')
    page.evaluate("window.__CONFIG__.auto_save_on_close = true")
    held = []
    page.route('**/session/save', lambda route: held.append(route))
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
    wait_for_held(page, held, 1)
    assert held[0].request.post_data_json['deltas'][0]['value'] == 'unacknowledged close edit'
    expect(cell).to_have_text('unacknowledged close edit')
    assert page.evaluate("!fixtureToasts.some(text => text.includes('Edits saved successfully'))")
    assert page.evaluate('isDirty()')
    assert adapter.db.get_session_bundle(ZID) == before
    with page.expect_event('requestfailed', predicate=lambda request: request.url.endswith('/session/save')):
        held[0].abort('failed')
    assert page.evaluate("!fixtureToasts.some(text => text.includes('Edits saved successfully'))")
    if errors == ['Failed to fetch']:
        raise UnhandledCloseDelivery(errors[0])
    assert errors == []


@pytest.mark.parametrize('host', ['canonical', 'legacy'])
@pytest.mark.parametrize('outcome', ['partial', 'lost'])
def test_lookup_effects_use_exact_occurrence_and_never_repeat_without_consent(
    page, tmp_path, running_controller, monkeypatch, host, outcome,
):
    url, server, adapter = running_controller
    favorites = _configure_world(server, adapter, tmp_path)
    _seed_session(adapter)
    before = adapter.db.get_words_by_session(LOOKUP_ZID)
    html = _render_host_html(server, adapter, host)
    errors = _open_page(page, url, html)
    row = page.get_by_role('row').filter(has_text='Alpha')
    row.get_by_role('checkbox').check()
    flush(page)
    server.config.set('settings', 'send_to_anki_after_export', 'true')
    server.config.set('settings', 'detach_import_on_send', 'false')
    imports = []

    def import_owned_file(path, *args, **kwargs):
        imports.append(Path(path).read_bytes())
        return outcome == 'lost', 'controlled importer result'

    monkeypatch.setattr(desk, 'run_synchronous_import', import_owned_file)
    requests = []

    def deliver(route):
        response = route.fetch()
        requests.append((route.request.post_data_json, response.status))
        if outcome == 'lost':
            route.abort('failed')
        else:
            route.fulfill(response=response)

    page.route('**/api/v1/export', deliver)
    if host == 'legacy':
        page.locator('#kw-export-btn').click()
    else:
        page.evaluate('kwExportSelected()')
    status = page.get_by_role('status', name='Export status', exact=True)
    expect(status).to_contain_text('result unknown' if outcome == 'lost' else 'Favorites saved')
    assert len(requests) == 1
    payload, status_code = requests[0]
    assert status_code == (200 if outcome == 'lost' else 500)
    assert payload['target_coordinates'] == [{'sentence_idx': 2, 'token_order': 0}]
    assert [
        (record['WordSource'], record['SentenceSource'], record['SentenceSourceContextLeft'])
        for record in _read_exported_tsv(favorites)
    ] == [('Alpha', 'Alpha.', 'Zebra.')]
    assert imports == [next(favorites.glob('*.tsv')).read_bytes()]
    page.evaluate('kwExportSelected()')
    assert len(requests) == len(imports) == 1
    words = adapter.db.get_words_by_session(LOOKUP_ZID)
    assert [(word['id'], word['word_destination']) for word in words] == [
        (word['id'], word['word_destination']) for word in before
    ]
    assert errors == []
