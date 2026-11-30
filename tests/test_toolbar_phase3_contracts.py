"""Stage-specific feedback, Retry ownership and best-effort lifecycle delivery."""

import pytest
from playwright.sync_api import expect

from tests.controller_test_support import controller_world
from tests.reword_contract_support import ZID
from tests.sqlite_document_support import wait_state
from tests.test_daily_control_persistence import daily_page
from tests.test_release_boundary_contracts import wait_for_held
from tests.test_reliability_action_matrix import flush
from tests.test_toolbar_boundary_acceptance import edit_translation
from tests.test_toolbar_outcome_reproductions import operation_page


def track_requests(page):
    requests = []
    page.on('request', lambda request: requests.append(request.url.split('?')[0].rsplit('/session/', 1)[-1]))
    return requests


@pytest.mark.parametrize('action,dependent', [('Update', 'status'), ('Re-text', 'retext')])
@pytest.mark.parametrize('status_code', [409, 422])
def test_structured_save_rejection_stops_action_and_allows_explicit_retry(operation_page, action, dependent, status_code):
    page, server, adapter, errors = operation_page
    before = adapter.db.get_session_bundle(ZID)
    edit_translation(page, 'edited household')
    page.evaluate('token => { window.API_TOKEN = token; }', server.api_key)
    requests = track_requests(page)
    scope = page.evaluate('WorkspaceTabs.getActiveSentenceIdx()')
    button = page.get_by_role('button', name=action, exact=True)

    def reject(route):
        route.fulfill(status=status_code, json=dict(status='error', error_code='ROW_STALE',
                                           message=f'Owned edit conflict {server.api_key}'))

    page.route('**/session/save', reject)
    button.click()
    status = page.get_by_role('status', name=action + ' status', exact=True)
    expect(status).to_contain_text(action + ' stopped because Save failed')
    expect(status).to_contain_text('Owned edit conflict')
    assert server.api_key not in status.inner_text()
    assert requests.count('save') == 1
    assert requests.count(dependent) == 0
    assert page.evaluate('isDirty()')
    assert page.evaluate('WorkspaceTabs.getActiveSentenceIdx()') == scope
    assert adapter.db.get_session_bundle(ZID) == before
    assert server.translation_service.provider_calls == []
    page.unroute('**/session/save', reject)
    button.click()
    expect(page.get_by_role('region', name='Action notifications')).to_contain_text(
        'Session updated' if action == 'Update' else 'Retext completed',
    )
    assert requests.count('save') == 2
    assert requests.count(dependent) == 1
    assert adapter.db.get_words_by_session(ZID)[0]['word_destination'] == 'edited household'
    assert not page.evaluate('isDirty()')
    assert page.evaluate('WorkspaceTabs.getActiveSentenceIdx()') == scope
    assert errors == []


def test_retry_releases_rejection_and_fences_late_origin(daily_page):
    page, server, adapter = daily_page
    edit_translation(page, '')
    flush(page)
    before = adapter.db.get_words_by_session(ZID)
    requests = track_requests(page)
    held = []
    page.route('**/session/retry', lambda route: held.append(route))
    notifications = page.get_by_role('region', name='Action notifications')
    page.evaluate('window.firstRetry = retrySession(); void 0')
    wait_for_held(page, held, 1)
    held[0].fulfill(status=503, json=dict(status='error', message='Owned definitive Retry rejection'))
    page.evaluate('firstRetry')
    expect(notifications).to_contain_text('Owned definitive Retry rejection')
    assert adapter.db.get_words_by_session(ZID) == before
    assert server.translation_service.provider_calls == []

    page.evaluate('window.secondRetry = retrySession(); void 0')
    wait_for_held(page, held, 2)
    response = held[1].fetch()
    assert response.ok, response.text()
    assert len(server.translation_service.provider_calls) == 1
    after = adapter.db.get_words_by_session(ZID)
    assert after == [before[0] | {'word_destination': 'google: Haus', 'word_provenance': 'live:google'}, before[1]]
    page.evaluate("""() => {
        document.getElementById('session-zid').textContent = '20261130000000';
        window.lateRetryUpdates = 0;
        window.receiveUpdate = () => { lateRetryUpdates++; };
    }""")
    held[1].fulfill(response=response)
    page.evaluate('secondRetry')
    assert page.evaluate('lateRetryUpdates') == 0
    expect(notifications).not_to_contain_text('Retry complete')
    assert requests.count('retry') == 2
    page.reload()
    wait_state(page)
    expect(page.locator('#lemma-table td[data-col="WordDestination"]')).to_contain_text('google: Haus')
    assert adapter.db.get_words_by_session(ZID) == after


@pytest.mark.parametrize('case', ['clean', 'disabled', 'committed-lost'])
def test_close_save_lifecycle_owns_one_attempt(operation_page, case):
    page, _, adapter, errors = operation_page
    before = adapter.db.get_session_bundle(ZID)
    if case != 'clean':
        edit_translation(page, 'close lifecycle edit')
    page.evaluate('enabled => { window.__CONFIG__.auto_save_on_close = enabled; }', case != 'disabled')
    held = []
    page.route('**/session/save', lambda route: held.append(route))
    requests = track_requests(page)
    page.evaluate("""() => {
        Object.defineProperty(document, 'visibilityState', {configurable: true, value: 'hidden'});
        window.dispatchEvent(new Event('visibilitychange'));
        window.dispatchEvent(new PageTransitionEvent('pagehide'));
    }""")
    if case == 'committed-lost':
        wait_for_held(page, held, 1)
        assert held[0].fetch().ok
        with page.expect_event('requestfailed', predicate=lambda request: request.url.endswith('/session/save')):
            held[0].abort('failed')
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
        assert adapter.db.get_words_by_session(ZID)[0]['word_destination'] == 'close lifecycle edit'
        assert requests.count('save') == 1
    else:
        assert 'save' not in requests
        assert adapter.db.get_session_bundle(ZID) == before
    assert page.evaluate('isDirty()') is (case != 'clean')
    assert page.evaluate("!fixtureToasts.some(text => text.includes('Edits saved successfully'))")
    assert errors == []


def test_update_recovers_missing_text_after_watchdog_cleanup(operation_page):
    page, server, adapter, errors = operation_page
    adapter.persist_retext(ZID, {1: '[FAILED]', 2: 'Tree.'}, {1: '[FAILED]', 2: 'Tree.'}, provenance='live:fixture')
    page.evaluate("""() => {
        const pending = document.createElement('span');
        pending.className = 'skeleton-loader';
        pending.dataset.pending = 'true';
        document.getElementById('translation-container').append(pending);
        initWatchdog();
        cleanupOrphanSkeletons();
    }""")
    page.wait_for_function('window._kwWatchdogResolved === true')
    expect(page.locator('#translation-container .skeleton-loader')).to_have_count(0)
    expect(page.get_by_role('button', name='Retry', exact=True)).to_have_count(0)
    requests = track_requests(page)
    page.keyboard.press('F5')
    expect(page.get_by_role('region', name='Action notifications')).to_contain_text('Session updated')
    assert requests.count('retext') == 1
    assert requests.count('retry') == 0
    assert len(server.translation_service.provider_calls) == 1
    assert 'google: Haus.' in adapter.db.get_session_bundle(ZID)['sentences'][0]['sentence_destination']
    assert errors == []
