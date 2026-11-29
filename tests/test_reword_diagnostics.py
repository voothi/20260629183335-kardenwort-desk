"""Provider wire failures through real controller HTTP and isolated SQLite."""
import json
import threading
from http.server import BaseHTTPRequestHandler

import pytest

import kardenwort_desk as desk
import kardenwort_provider_diagnostics as diagnostics
from tests.browser_test_server import create_browser_test_server
from tests.reword_contract_support import ZID, SIBLING, backend, provider_name, world, drain

REAL_QUERY = desk.query_intellifiller_server


@pytest.fixture
def provider_http(world, monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            server.calls.append(request)
            if server.release is not None:
                server.entered.set()
                assert server.release.wait(10)
            response = server.reply(request) if callable(server.reply) else server.reply
            body = response if isinstance(response, bytes) else json.dumps(response).encode()
            self.send_response(server.status)
            self.send_header('Content-Length', str(len(body) + server.extra_length))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass  # The timeout contract deliberately closes the HTTP client.

    server = create_browser_test_server(Handler)
    server.calls, server.status = [], 200
    server.extra_length = 0
    server.release, server.entered = None, threading.Event()
    server.reply = lambda request: dict(status='success', enriched_rows=[dict(
        row_id=row['row_id'], WordDestination='fresh-' + row['WordSource'],
        WordSourceIPA='/fresh/', WordSourceMorphologyAI='fresh-noun') for row in request['rows']])
    world.config.set('services', 'intellifiller_server_url', 'http://127.0.0.1:' + str(server.server_port))
    monkeypatch.setattr(desk, 'query_intellifiller_server', REAL_QUERY)
    thread = server.start()
    try:
        yield server
    finally:
        server.server_close()
        assert not thread.is_alive()


@pytest.mark.parametrize('provider_name', ['intellifiller'])
@pytest.mark.parametrize('case,http_status,code,kind', [
    ('rejected', 500, 'DESK_FAILED', 'provider_rejected'),
    ('timeout', 504, 'TIMEOUT', 'timeout'),
    ('offline', 500, 'DEPENDENCY_MISSING', 'unavailable'),
    ('configuration', 500, 'CONFIGURATION_ERROR', 'configuration'),
    ('malformed', 500, 'DESK_FAILED', 'malformed_response'),
    ('partial', 500, 'DESK_FAILED', 'invalid_batch'),
])
def test_provider_failure_has_safe_cause_and_zero_committed_effect(world, provider_http, case, http_status, code, kind):
    provider_http.status = 504 if case == 'timeout' else 429
    provider_http.reply = {'status': 'error', 'message': 'Quota exhausted', 'trace_id': 'fixture-wire-trace'}
    if case in ('malformed', 'partial'):
        provider_http.status = 200
        provider_http.reply = b'<html>private upstream body</html>' if case == 'malformed' else dict(status='success', enriched_rows=[])
    if case == 'configuration':
        world.config.set('services', 'intellifiller_server_url', '')
    if case == 'offline':
        provider_http.server_close()
    channel = world.subscribe(ZID)
    before = world.snapshot()
    status, payload = world.post(world.payload())
    assert status == http_status, payload
    assert payload['error_code'] == code
    assert payload['details']['diagnostic_kind'] == kind
    assert payload['trace_id']
    assert world.snapshot() == before
    assert drain(channel) == []
    assert len(provider_http.calls) == (0 if case in ('offline', 'configuration') else 1)


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_rejected_wire_diagnostics_are_bounded_redacted_and_traceable(world, provider_http, caplog):
    world.config.add_section('intellifiller')
    world.config.set('intellifiller', 'api_key', 'fixture-private-key')
    provider_http.status = 429
    provider_http.reply = dict(status='error', trace_id='fixture-safe-trace', error_trace='RAW_PRIVATE_TRACE',
        message='Quota exhausted; api_key=fixture-private-key Authorization: Bearer fixture-header-secret '
                'https://user:pass@host/path?token=fixture-url-secret prompt: PrivateCorpusPhrase')
    status, payload = world.post(world.payload())
    assert status == 500
    assert 'Quota exhausted' in payload['message']
    assert payload['trace_id'] == 'fixture-safe-trace'
    rendered = json.dumps(payload) + caplog.text
    for secret in ('fixture-private-key', 'fixture-header-secret', 'fixture-url-secret',
                   'PrivateCorpusPhrase', 'RAW_PRIVATE_TRACE', 'user:pass@host'):
        assert secret not in rendered
    assert len(payload['message']) <= 420


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_wire_success_projects_exact_committed_enrichment_and_provenance(world, provider_http):
    channel = world.subscribe(ZID)
    status, payload = world.post(world.payload())
    assert status == 200, payload
    payload = payload['data']
    assert payload['status'] == 'success'
    assert payload['affected_count'] == 1
    assert world.values() == {(1, 0): 'fresh-Haus', (2, 0): 'tree'}
    words = world.adapter.db.get_words_by_session(ZID)
    assert words[0]['word_provenance'] == 'live:intellifiller'
    _, headers, rows = world.adapter.load_tsv_rows(world.path(ZID))
    assert rows[0][headers.index('WordSourceIPA')] == '/fresh/'
    assert rows[0][headers.index('WordSourceMorphologyAI')] == 'fresh-noun'
    assert words[1]['word_provenance'] == 'fixture:initial'
    updates = [event for event in drain(channel) if event.get('type') == 'update']
    assert updates
    assert json.loads(json.dumps(updates[-1]['rows'])) == payload['rows']
    assert len(provider_http.calls) == 1


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_actual_provider_read_timeout_has_no_commit(world, provider_http):
    world.config.add_section('timeouts')
    world.config.set('timeouts', 'intellifiller_timeout', '0.05')
    provider_http.release = threading.Event()
    before = world.snapshot()
    try:
        status, payload = world.post(world.payload())
        assert provider_http.entered.is_set()
        assert status == 504, payload
        assert payload['error_code'] == 'TIMEOUT'
        assert payload['details']['diagnostic_kind'] == 'timeout'
        assert world.snapshot() == before
    finally:
        provider_http.release.set()


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_legacy_helper_returns_none_when_http_error_body_disconnects(world, provider_http):
    provider_http.status, provider_http.extra_length = 429, 100
    provider_http.reply = b'{"status":"error"'
    result = desk.query_intellifiller_server(rows=[], prompt='fixture',
        server_url=world.config.get('services', 'intellifiller_server_url'))
    assert result is None


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_invalid_target_is_rejected_before_provider_dispatch(world, provider_http):
    before = world.snapshot()
    status, payload = world.post(world.payload(target_coordinates=[dict(sentence_idx=99, token_order=0)]))
    assert status == 400, payload
    assert payload['error_code'] == 'INVALID_PAYLOAD'
    assert world.snapshot() == before
    assert provider_http.calls == []


@pytest.mark.parametrize('provider_name', ['none'])
def test_disabled_provider_is_explicit_no_work_without_writes_or_events(world):
    before = world.snapshot()
    channel = world.subscribe(ZID)
    status, payload = world.post(world.payload())
    assert status == 200
    payload = payload['data']
    assert payload['status'] == 'skipped'
    assert payload['reason'] == 'provider_disabled'
    assert payload['affected_count'] == 0
    assert world.snapshot() == before
    assert drain(channel) == []


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_empty_explicit_targets_are_no_work(world, provider_http):
    before = world.snapshot()
    status, payload = world.post(world.payload(row_ids=[], target_coordinates=[]))
    assert status == 200, payload
    assert payload['data']['reason'] == 'no_targets'
    assert payload['data']['status'] == 'skipped'
    assert world.snapshot() == before
    assert provider_http.calls == []


@pytest.mark.parametrize('provider_name', ['google'])
@pytest.mark.parametrize('backend', ['tsv'])
def test_empty_selected_lemma_is_no_work(world):
    world.seed(SIBLING, [['0', '', '', 'house', '1', 'Haus.', '/haus/', 'noun']], text='Haus.')
    before = world.snapshot()
    status, payload = world.post(world.payload(session_zid=SIBLING))
    assert status == 200, payload
    assert payload['data']['reason'] == 'no_lemmas'
    assert payload['data']['status'] == 'skipped'
    assert world.snapshot() == before
    assert world.provider.calls == []


@pytest.mark.parametrize('text', ['<html>private</html>', '', None, {'raw': 'private'}])
def test_unusable_provider_messages_use_safe_fallback(text):
    assert diagnostics.safe_message(text, 'Safe cause') == 'Safe cause'


def test_sanitization_bounds_text_and_rejects_secret_trace():
    assert len(diagnostics.safe_message('a' * 5000, 'fallback')) == 400
    assert diagnostics.safe_trace('key-secret', 'local-trace', secrets=['secret']) == 'local-trace'
    assert diagnostics.safe_trace('unsafe trace\n', 'local-trace') == 'local-trace'
