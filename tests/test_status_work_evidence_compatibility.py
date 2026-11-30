"""Optional recovery evidence must preserve supported read-only status journeys."""
import json
import subprocess
from urllib.request import Request, urlopen

import pytest
import kardenwort_desk as desk
from tests.controller_test_support import controller_world
from tests.test_preference_commands import preference_world
from tests.test_sqlite_state_browser import sqlite_page, ready


@pytest.mark.parametrize('origin', ['memory_only', 'legacy_zero'])
def test_unavailable_recovery_identity_keeps_status_readable_without_authorizing_mutation(controller_world, origin):
    url, server = controller_world
    zid = '20261130132600'
    adapter = desk.get_storage_adapter(server.config, server.resolved_paths)
    headers, rows = ['WordSource', 'WordDestination', 'TokenOrder'], [['Hund', '', '0']]
    if origin == 'memory_only':
        server.arbiter.sessions[zid] = dict(session_zid=zid, language='de', target_lang='en',
            text='Der Hund.', headers=headers, data_rows=rows, sentence_translation='The dog.')
    else:
        adapter.save_session(session_zid=zid, source_language='de', target_language='en',
            source_raw_text='Der Hund.', text_mode='single', headers=headers, data_rows=rows,
            sentences=[dict(sentence_index=0, sentence_source='Der Hund.', sentence_destination='The dog.')])
    before = adapter.db.get_session_bundle(zid)
    request = Request(url + '/session/status?zid=' + zid, headers={'X-API-Token': server.api_key})
    with urlopen(request, timeout=5) as response:
        assert response.status == 200
        payload = json.load(response)['data']
    assert payload['rows']
    assert 'The dog.' in payload['translatedText']
    work = payload['unresolved_work']
    assert work['text']['state'] == 'unknown'
    script = """const fs=require('fs'),vm=require('vm'),context={window:{}};
vm.runInNewContext(fs.readFileSync('web/js/features/update.js','utf8'),context);
process.stdout.write(JSON.stringify(context.window.UpdateOperation.targets(JSON.parse(process.argv[1]))));"""
    targets = subprocess.run(['node', '-e', script, json.dumps(work)], check=True, capture_output=True, text=True)
    assert json.loads(targets.stdout) == dict(text=False, lemmas=[])
    assert server.translation_service.provider_calls == []
    assert adapter.db.get_session_bundle(zid) == before


def test_query_refresh_keeps_committed_overview_geometry(sqlite_page):
    from tests.test_release_boundary_contracts import wait_for_held
    page, url, server, adapter, _ = sqlite_page
    page.set_viewport_size(dict(width=180, height=900))
    page.goto(url + '/')
    ready(page)
    page.evaluate('WorkspaceTabs.switchToTab(1)')
    page.evaluate('flushPendingSaves()')
    held = []
    page.route('**/session/status?*', lambda route: held.append(route))
    requests = []
    page.on('request', lambda request: requests.append(request.url))
    geometry = """() => ['source-container','translation-container'].map(id => {
        const element=document.getElementById(id),range=document.createRange();
        range.selectNodeContents(element);
        const rect=box=>[box.x,box.y,box.width,box.height];
        return {text:element.textContent,box:rect(element.getBoundingClientRect()),
                lines:[...range.getClientRects()].map(rect)};
    })"""
    before = page.evaluate(geometry)
    stored = adapter.restore_session('20261026055331')
    assert before[1]['text'] == stored['sentence_translation']
    page.evaluate('window.refreshSettled=false; void refreshUpdateView().then(()=>refreshSettled=true)')
    wait_for_held(page, held, 1)
    held[0].fulfill(response=held[0].fetch())
    page.wait_for_function('window.refreshSettled')
    assert page.evaluate(geometry) == before
    assert adapter.restore_session('20261026055331') == stored
    assert not any(path in request for request in requests for path in ('/session/retext', '/session/reword', '/session/export'))
