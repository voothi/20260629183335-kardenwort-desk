"""Public Re-word feedback contracts with real HTTP and isolated SQLite.

Only the unmanaged provider response and browser clock are controlled. These
regressions intentionally fail before the operation-feedback repair is applied.
"""
import threading

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from tests.reword_contract_support import backend, provider_name, world
from tests.sqlite_document_support import wait_state
from tests.test_reword_desktop_persistence import open_generated_desktop


@pytest.fixture
def selected_word(page, world):
    errors = open_generated_desktop(page, world, 'Haus. Baum.')
    wait_state(page)
    page.evaluate('WorkspaceTabs.switchToTab(2)')
    page.locator(f'#source-container .word[data-word-idx="{world.visual("Haus")}"]').click()
    # Selection persistence is real and must finish before the no-write snapshot.
    page.evaluate('window.flushPendingSaves()')
    yield page.locator('#kw-btn-reword'), errors
    page.close()


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_reword_rejection_is_visibly_reported(page, world, selected_word, monkeypatch):
    button, errors = selected_word
    page.clock.install()
    page.clock.pause_at(page.evaluate('Date.now()'))

    def rejected_provider(**kwargs):
        return {'status': 'error', 'message': 'Fixture provider quota exhausted',
                'trace_id': 'fixture-reword-rejected'}

    monkeypatch.setattr(desk, 'query_intellifiller_server', rejected_provider)
    before = world.snapshot()
    with page.expect_response(lambda response: '/session/reword' in response.url) as response:
        button.click()
    assert response.value.status == 500
    assert response.value.json()['error_code'] == 'DESK_FAILED'
    expect(button).to_be_enabled()
    assert world.snapshot() == before
    assert errors == []
    toast = page.locator('#kw-toast-container .kw-toast-error').last
    expect(toast).to_contain_text('Re-word failed')
    page.clock.fast_forward(250)
    # Text presence and Playwright visibility alone both accept opacity: 0.
    expect(toast).to_have_css('opacity', '1', timeout=500)


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_reword_stays_pending_until_provider_completion(page, world, selected_word, monkeypatch):
    button, errors = selected_word
    entered, release = threading.Event(), threading.Event()
    original_provider = world.provider.query
    observed_responses = []

    def held_provider(**kwargs):
        entered.set()
        assert release.wait(20), 'Owned provider gate was not released'
        return original_provider(**kwargs)

    monkeypatch.setattr(desk, 'query_intellifiller_server', held_provider)
    page.on('response', lambda response: observed_responses.append(response)
            if '/session/reword' in response.url else None)
    page.clock.install()
    page.clock.pause_at(page.evaluate('Date.now()'))
    before = world.snapshot()
    try:
        button.click()
        assert entered.wait(6), 'Re-word did not reach the unmanaged provider'
        expect(button).to_be_disabled()
        assert world.snapshot() == before
        page.clock.fast_forward(25001)
        assert not observed_responses, 'The provider must remain held across the old deadline'
        assert world.snapshot() == before
        assert errors == []
        expect(button).to_be_disabled(timeout=500)
    finally:
        with page.expect_response(lambda response: '/session/reword' in response.url):
            release.set()
        page.clock.resume()


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_reword_fixture_success_commits_and_survives_reload(page, world, selected_word):
    button, errors = selected_word
    with page.expect_response(lambda response: '/session/reword' in response.url) as response:
        button.click()
    assert response.value.status == 200
    assert response.value.json()['status'] == 'success'
    assert world.values() == {(1, 0): 'fresh-Haus', (2, 0): 'tree'}
    cell = page.locator('#lemma-table tr[data-sentence-idx="1"][data-token-order="0"] td.col-translation')
    expect(cell).to_contain_text('fresh-Haus')
    page.reload()
    wait_state(page)
    page.wait_for_function('window.WorkspaceTabs && WorkspaceTabs.getCards().length >= 3')
    page.evaluate('WorkspaceTabs.switchToTab(2)')
    expect(cell).to_contain_text('fresh-Haus')
    assert world.values() == {(1, 0): 'fresh-Haus', (2, 0): 'tree'}
    assert errors == []
