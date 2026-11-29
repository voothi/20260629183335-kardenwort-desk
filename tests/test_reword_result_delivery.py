"""Truthful outcomes after commit, lost acknowledgements and view failures."""
import re
import threading

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from tests.reword_contract_support import ZID, TOKEN, backend, provider_name, world
from tests.test_reword_operation_feedback import selected_word
from tests.sqlite_document_support import wait_state
from tests.test_reword_diagnostics import provider_http


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_lost_ack_after_commit_refreshes_without_enrichment_retry(page, world, selected_word):
    button, errors = selected_word
    calls = []

    def lose_ack(route):
        response = route.fetch()
        assert response.status == 200
        calls.append(response.json())
        route.abort('failed')

    page.route('**/session/reword', lose_ack)
    button.click()
    status = page.get_by_role('status', name='Re-word status', exact=True)
    expect(status).to_contain_text('result unknown')
    assert world.values() == {(1, 0): 'fresh-Haus', (2, 0): 'tree'}
    page.evaluate('window.onRewordClick()')
    assert len(calls) == len(world.provider.calls) == 1
    status.get_by_role('button', name='Refresh view', exact=True).click()
    expect(page.locator('#lemma-table td.col-translation')).to_contain_text('fresh-Haus')
    expect(status).to_contain_text('result unknown')
    assert len(calls) == len(world.provider.calls) == 1
    page.reload()
    wait_state(page)
    page.wait_for_function('WorkspaceTabs.getCards().length >= 3')
    page.evaluate('WorkspaceTabs.switchToTab(2)')
    expect(page.locator('#lemma-table td.col-translation')).to_contain_text('fresh-Haus')
    assert errors == []


@pytest.mark.parametrize('provider_name', ['intellifiller'])
@pytest.mark.parametrize('payload,expected', [
    ({'status': 'success', 'reprocess_started': True}, 'result unknown'),
    ({'status': 'success', 'rows': {'0': True}}, 'result unknown'),
    ({'status': 'success', 'rows': [{'trans': 'invalid'}]}, 'result unknown'),
    ({'status': 'success', 'session_zid': ZID, 'rows': {'0': {'trans': 'invalid', 'token_order': None, 'sentence_idx': 1}}}, 'result unknown'),
    ({'status': 'success', 'rows': {'0': {'trans': 'wrong'}}, 'session_zid': 'other'}, 'result unknown'),
    ({'status': 'error', 'message': 'Fixture rejected', 'trace_id': 'fixture-trace'}, 'Re-word failed: Fixture rejected'),
])
def test_http_200_without_committed_result_never_claims_completion(page, world, selected_word, payload, expected):
    button, errors = selected_word
    page.route('**/session/reword', lambda route: route.fulfill(status=200, json={'status': 'success', 'data': payload}))
    before = world.snapshot()
    button.click()
    status = page.get_by_role('status', name='Re-word status', exact=True)
    expect(status).to_contain_text(expected)
    expect(page.locator('.kw-toast-success')).to_have_count(0)
    assert world.snapshot() == before
    assert world.provider.calls == []
    assert errors == []


@pytest.mark.parametrize('provider_name', ['none'])
def test_disabled_provider_is_visible_skipped_outcome(page, world, selected_word):
    button, errors = selected_word
    before = world.snapshot()
    button.click()
    expect(page.get_by_role('status', name='Re-word status', exact=True)).to_contain_text('Re-word skipped')
    expect(page).to_have_title(re.compile('Re-word skipped$'))
    expect(page.locator('.kw-toast-warning')).to_contain_text('disabled')
    expect(page.locator('.kw-toast-success')).to_have_count(0)
    assert world.snapshot() == before
    assert errors == []


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_provider_cause_and_trace_are_visible_without_private_body(page, world, selected_word, provider_http):
    button, errors = selected_word
    provider_http.status = 429
    provider_http.reply = dict(status='error', trace_id='fixture-visible-trace',
        message='Quota exhausted api_key=fixture-secret prompt: private-source-body',
        error_trace='private-raw-trace')
    button.click()
    status = page.get_by_role('status', name='Re-word status', exact=True)
    expect(status).to_contain_text('Quota exhausted')
    expect(status).to_contain_text('fixture-visible-trace')
    expect(page.locator('.kw-toast-error')).to_have_css('opacity', '1')
    text = page.locator('body').inner_text()
    assert all(value not in text for value in ('fixture-secret', 'private-source-body', 'private-raw-trace'))
    assert errors == []


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_unrelated_sse_finished_cannot_settle_request_and_duplicate_delivery_is_idempotent(page, world, selected_word, monkeypatch):
    button, errors = selected_word
    page.evaluate('args => SSEBridge.connect(args.zid,args.url,args.token)',
                  dict(zid=ZID, url='http://127.0.0.1:' + str(world.port), token=TOKEN))
    page.wait_for_function("document.getElementById('sse-status-indicator').dataset.sync === 'synced'")
    page.evaluate('WorkspaceTabs.switchToTab(2)')
    token = page.locator(f'#source-container .word[data-word-idx="{world.visual("Haus")}"]')
    if not token.evaluate("el => el.classList.contains('selected')"):
        token.click()
    page.evaluate('window.flushPendingSaves()')
    entered, release = threading.Event(), threading.Event()
    original = world.provider.query

    def held(**kwargs):
        entered.set()
        assert release.wait(20)
        return original(**kwargs)

    monkeypatch.setattr(desk, 'query_intellifiller_server', held)
    try:
        button.click()
        assert entered.wait(6)
        world.arbiter.emit_event(ZID, dict(type='update', stage='finished', status='success', translatedText='Unrelated SSE fixture'))
        expect(page.locator('#translation-container')).to_contain_text('Unrelated SSE fixture')
        expect(button).to_be_disabled()
        expect(page).to_have_title(re.compile(r'Rewording\.\.\.$'))
    finally:
        with page.expect_response('**/session/reword') as response:
            release.set()
    expect(button).to_be_enabled()
    payload = response.value.json()['data']
    before = world.snapshot()
    page.evaluate('data => {receiveUpdate(data);receiveUpdate(data);}', payload)
    expect(page.locator('#lemma-table td.col-translation')).to_contain_text('fresh-Haus')
    assert world.snapshot() == before
    assert len(world.provider.calls) == 1
    assert errors == []


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_committed_result_with_dom_failure_reports_saved_and_can_refresh(page, world, selected_word):
    button, errors = selected_word
    # Fault only the unmanaged browser DOM write; storage, merger and renderer run normally.
    page.evaluate('''() => {
        const descriptor = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
        window.fixtureDomFailures = 0;
        window.fixtureDomFault = true;
        Object.defineProperty(Element.prototype, 'innerHTML', {
            configurable: true, get: descriptor.get,
            set(value) {
                if (String(value).includes('fresh-Haus') && window.fixtureDomFault) {
                    window.fixtureDomFailures++;
                    throw new DOMException('Fixture DOM write unavailable', 'InvalidStateError');
                }
                return descriptor.set.call(this, value);
            }
        });
    }''')
    button.click()
    status = page.get_by_role('status', name='Re-word status', exact=True)
    expect(status).to_contain_text('Re-word saved; view refresh failed')
    assert page.evaluate('window.fixtureDomFailures') >= 1
    assert world.values() == {(1, 0): 'fresh-Haus', (2, 0): 'tree'}
    expect(page.locator('.kw-toast-success')).to_have_count(0)
    page.evaluate('window.fixtureDomFault = false')
    status.get_by_role('button', name='Refresh view', exact=True).click()
    expect(page.locator('#lemma-table td.col-translation')).to_contain_text('fresh-Haus')
    assert len(world.provider.calls) == 1
    # The concurrent SSE projection encounters the same deliberate platform fault.
    assert all(error == 'Fixture DOM write unavailable' for error in errors)
