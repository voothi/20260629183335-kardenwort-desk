"""Phase 1 contracts: generated pages, real HTTP/SQLite, transport/DOM faults only.

Known failures intentionally stay ordinary failing assertions until repaired.
No maintained test is changed by this evidence phase.
"""
import pytest
import kardenwort_desk as desk
from playwright.sync_api import expect

from tests.controller_test_support import controller_world
from tests.test_reliability_action_matrix import configure, open_card, flush
from tests.test_reword_desktop_persistence import open_generated_desktop
from tests.reword_contract_support import ZID
from tests.test_export_button_busy_state import (
    _configure_world, _seed_session, _render_host_html, _open_page,
)
from tests.test_controller_integration import running_controller


@pytest.fixture
def operation_page(page, controller_world, tmp_path):
    _, server = controller_world
    adapter, world = configure(server, dict(provider='google', theme='dark', audio='off'))
    favorites = tmp_path / 'favorites'
    server.resolved_paths['favorites_output_dir'] = favorites
    adapter.resolved_paths['favorites_output_dir'] = favorites
    server.config.set('settings', 'favorites_output_dir', str(favorites))
    server.config.set('settings', 'send_to_anki_after_export', 'false')
    errors = open_generated_desktop(page, world, 'Haus. Baum.')
    open_card(page)
    flush(page)
    page.evaluate('''() => {
        window.fixtureReloads = 0;
        window.onSessionReload = () => { window.fixtureReloads++; };
        window.fixtureToasts = [];
        document.getElementById('kw-toast-container') && new MutationObserver(records => {
            for (const record of records) for (const node of record.addedNodes)
                if (node.nodeType === 1) fixtureToasts.push(node.textContent);
        }).observe(document.getElementById('kw-toast-container'), {childList:true});
    }''')
    yield page, server, adapter, errors
    page.close()


def test_valid_update_reads_real_committed_view(operation_page):
    page, server, adapter, errors = operation_page
    before = adapter.restore_session(ZID)
    with page.expect_response('**/session/status?*') as response:
        page.locator('#kw-btn-update').click()
    assert response.value.ok
    expect(page.locator('.kw-toast-success')).to_contain_text('Session updated')
    assert adapter.restore_session(ZID) == before
    assert page.evaluate('fixtureReloads') == 0
    assert server.translation_service.provider_calls == []
    assert errors == []


def test_update_recovery_rejection_cannot_be_hidden_by_old_status(operation_page):
    page, server, adapter, errors = operation_page
    adapter.persist_retext(ZID, {1: '[FAILED]', 2: 'Tree.'}, {1: '[FAILED]', 2: 'Tree.'}, provenance='live:fixture')
    before = adapter.restore_session(ZID)
    rejected = []

    def reject(route):
        rejected.append(route.request.post_data_json)
        route.fulfill(status=503, json=dict(status='error', message='Fixture recovery rejected',
                                          trace_id='fixture-recovery-trace'))

    page.route('**/session/retext', reject)
    page.evaluate("document.getElementById('translation-container').textContent = 'Loading translation'")
    with page.expect_response('**/session/status?*') as response:
        page.locator('#kw-btn-update').click()
    assert response.value.ok
    expect(page.locator('#kw-btn-update')).to_be_enabled()
    assert len(rejected) == 1
    assert adapter.restore_session(ZID) == before
    assert server.translation_service.provider_calls == []
    assert errors == []
    expect(page.get_by_role('status', name='Update status', exact=True)).to_contain_text('recovery')


def test_update_status_transport_failure_preserves_workspace(operation_page):
    page, _, adapter, errors = operation_page
    before = adapter.restore_session(ZID)
    page.route('**/session/status?*', lambda route: route.abort('failed'))
    page.locator('#kw-btn-update').click()
    page.wait_for_function("!document.getElementById('kw-btn-update').disabled")
    assert adapter.restore_session(ZID) == before
    assert errors == []
    assert page.evaluate('fixtureReloads') == 0


@pytest.mark.parametrize('action,endpoint,button', [
    ('onUpdateClick', '/session/status', '#kw-btn-update'),
    ('onRetextClick', '/session/retext', '#kw-btn-retext'),
    ('onSendToAnkiClick', '/session/export', '#kw-btn-export'),
])
def test_pending_action_retains_ownership_past_25_seconds(operation_page, action, endpoint, button):
    page, _, _, errors = operation_page
    if action == 'onSendToAnkiClick':
        page.locator('#source-container .word[data-word-idx]').first.click()
        flush(page)
    held = []
    page.route('**' + endpoint + '*', lambda route: held.append(route))
    page.clock.install()
    page.evaluate('name => { void window[name](); }', action)
    page.wait_for_function("selector => document.querySelector(selector).disabled", arg=button)
    # Browser virtual time advances the real production timer; no wall-clock sleep.
    page.clock.run_for(26000)
    try:
        assert len(held) == 1
        assert errors == []
        assert page.locator(button).is_disabled(), 'Open request became idle after elapsed time alone'
    finally:
        for route in held:
            route.abort('failed')


def test_valid_retext_commits_real_sentences(operation_page):
    page, server, adapter, errors = operation_page
    with page.expect_response('**/session/retext') as response:
        page.locator('#kw-btn-retext').click()
    assert response.value.ok, response.value.text()
    expect(page.locator('.kw-toast-success')).to_contain_text('Retext completed')
    sentences = adapter.restore_session(ZID)['sentences']
    assert [item['sentence_destination'] for item in sentences] == ['google: Haus.', 'google: Baum.']
    assert server.translation_service.provider_calls
    assert errors == []


def test_retext_dom_failure_does_not_announce_applied_success(operation_page):
    page, server, adapter, _ = operation_page
    # Fail the browser DOM port, preserving the controller, translation and storage.
    page.evaluate('''() => {
        const descriptor = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
        window.fixtureDomFailures = 0;
        Object.defineProperty(Element.prototype, 'innerHTML', {
            configurable:true, get:descriptor.get, set(value) {
                if (String(value).includes('google: Haus.')) {
                    fixtureDomFailures++;
                    throw new DOMException('Fixture view write failed', 'InvalidStateError');
                }
                return descriptor.set.call(this,value);
            }
        });
    }''')
    with page.expect_response('**/session/retext') as response:
        page.locator('#kw-btn-retext').click()
    assert response.value.ok
    page.wait_for_function('fixtureDomFailures > 0')
    assert adapter.restore_session(ZID)['sentences'][0]['sentence_destination'] == 'google: Haus.'
    assert server.translation_service.provider_calls
    assert not page.evaluate("fixtureToasts.some(text => text.includes('Retext completed'))")


@pytest.mark.parametrize('host', ['canonical', 'legacy'])
def test_lookup_export_keeps_busy_through_real_body_parsing(page, tmp_path, running_controller, host):
    url, server, adapter = running_controller
    _configure_world(server, adapter, tmp_path)
    _seed_session(adapter)
    errors = _open_page(page, url, _render_host_html(server, adapter, host))
    # Hold the body reader after real HTTP headers arrive; do not replace its data.
    page.evaluate('''() => {
        const original = window.fetch.bind(window);
        window.fixtureBodyWaiting = false;
        window.fetch = async (...args) => {
            const response = await original(...args);
            if (String(args[0]).includes('/api/v1/export')) {
                const read = response.json.bind(response);
                response.json = () => new Promise(resolve => {
                    fixtureBodyWaiting = true;
                    window.fixtureReleaseBody = () => read().then(resolve);
                });
            }
            return response;
        };
    }''')
    page.evaluate('kwExportSelected()')
    page.wait_for_function('fixtureBodyWaiting')
    try:
        assert errors == []
        assert page.locator('#kw-btn-export' if host == 'canonical' else '#kw-export-btn').is_disabled()
    finally:
        page.evaluate('fixtureReleaseBody()')
        page.close()


@pytest.mark.parametrize('host', ['canonical', 'legacy'])
def test_lookup_export_does_not_call_skipped_work_started(page, tmp_path, running_controller, host):
    url, server, adapter = running_controller
    _configure_world(server, adapter, tmp_path)
    _seed_session(adapter)
    errors = _open_page(page, url, _render_host_html(server, adapter, host))
    page.evaluate('''() => {
        const span = document.createElement('span'); span.id='kw-interactive-status';
        document.body.appendChild(span);
    }''')
    with page.expect_response('**/api/v1/export') as response:
        page.evaluate('kwExportSelected()')
    assert response.value.ok
    body = response.value.json()
    assert (body.get('data') or body).get('status') == 'skipped', body
    page.wait_for_function("document.getElementById('kw-interactive-status').textContent !== 'Exporting...'")
    assert errors == []
    assert 'Export started' not in page.locator('#kw-interactive-status').inner_text()


@pytest.mark.parametrize('dispatch', ['favorites', 'detached-import'])
def test_lost_export_ack_retains_duplicate_risk_after_favorites_effect(operation_page, tmp_path, monkeypatch, dispatch):
    page, server, _, errors = operation_page
    imports = []
    if dispatch == 'detached-import':
        server.config.set('settings', 'send_to_anki_after_export', 'true')
        server.config.set('settings', 'detach_import_on_send', 'true')

        def controlled_import(path, config, paths, zid, **kwargs):
            # Unmanaged process boundary only: never launch a real Anki import.
            assert path.is_file()
            imports.append(path.read_text(encoding='utf-8'))
            return 12345, str(tmp_path / 'owned-import.log')

        monkeypatch.setattr(desk, 'run_detached_import', controlled_import)
    page.locator('#source-container .word[data-word-idx]').first.click()
    flush(page)
    effects = []

    def lose_ack(route):
        response = route.fetch()
        assert response.ok, response.text()
        effects.append(response.json())
        route.abort('failed')

    page.route('**/session/export', lose_ack)
    with page.expect_event('requestfailed', predicate=lambda request: '/session/export' in request.url):
        page.locator('#kw-btn-export').click()
    assert len(effects) == 1
    assert list((tmp_path / 'favorites').glob('*.tsv'))
    payload = effects[0].get('data', effects[0])
    assert payload['delivery_state'] == ('import_started' if dispatch == 'detached-import' else 'favorites_saved')
    assert len(imports) == (1 if dispatch == 'detached-import' else 0)
    assert errors == []
    expect(page.get_by_role('status', name='Export status', exact=True)).to_contain_text('unknown')


def test_valid_ellipsis_is_not_unresolved_translation(operation_page):
    page, _, _, errors = operation_page
    recoveries = []
    page.route('**/session/retext', lambda route: (recoveries.append(route.request), route.abort('failed')))
    page.evaluate("document.getElementById('translation-container').textContent='A valid pause... then more.'")
    with page.expect_response('**/session/status?*') as response:
        page.locator('#kw-btn-update').click()
    assert response.value.ok
    expect(page.locator('#kw-btn-update')).to_be_enabled()
    assert errors == []
    assert recoveries == []
