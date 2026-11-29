"""Re-text owned outcomes: real generated browser/controller/storage boundaries."""
import builtins
import json
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect
import kardenwort_desk as desk

from tests.controller_test_support import controller_world
from tests.test_toolbar_outcome_reproductions import operation_page
from tests.reword_contract_support import ZID, TOKEN, HEADERS, ROWS
from tests.test_reword_desktop_persistence import open_generated_desktop
from tests.test_reliability_action_matrix import open_card, flush
from tests.test_release_boundary_contracts import wait_for_held
from tests.test_preference_js_structure import function_body
from kardenwort_unresolved_work import tsv_sentence_records, tsv_sentence_projection


def test_tsv_recovery_reads_unique_sentence_groups_and_preserves_empty_values():
    headers=['SentenceSourceIndex','SentenceDestination']
    rows=[['2',''],['1','same'],['1','same']]
    assert tsv_sentence_records(headers,rows,{}) == [
        dict(sentence_index=1,sentence_destination='same'),dict(sentence_index=2,sentence_destination='')]
    assert tsv_sentence_records(['WordSource'],[['Haus']],{}) == []
    assert tsv_sentence_projection(['WordSource'],[['Haus']],{}) == {}
    assert tsv_sentence_projection(headers,[['1','']],{}) == dict(
        sentences=[dict(sentence_index=1,sentence_destination='')],sentence_translation='')


def test_tsv_recovery_rejects_conflicting_sentence_groups():
    with pytest.raises(ValueError,match='Conflicting stored'):
        tsv_sentence_records(['SentenceSourceIndex','SentenceDestination'],[['1','a'],['1','b']],{})


def classify(payload, ok=True):
    script = """const fs=require('fs'),vm=require('vm');const context={window:{}};
    vm.runInNewContext(fs.readFileSync('web/js/features/retext.js','utf8'),context);
    const input=JSON.parse(process.argv[1]);
    process.stdout.write(JSON.stringify(context.window.RetextOperation.classify(input.response,input.origin)));"""
    data = dict(response=dict(ok=ok, data=payload), origin=dict(session=ZID, id='fixture:1', manifest=[1, 2]))
    result = subprocess.run(['node', '-e', script, json.dumps(data)], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


@pytest.mark.parametrize('sentences', [{'1':'same','2':''}, {'0':'same','1':''}])
def test_pure_retext_mapping_preserves_valid_empty_and_unchanged_values(sentences):
    result = classify(dict(status='success', session_zid=ZID, sentences=sentences, translatedText='same\n'))
    assert result['phase'] == 'committed'
    assert result['sentences'] == {'1':'same','2':''}


@pytest.mark.parametrize('payload', [
    {'status':'success'}, {'sentences':['bad','array'],'translatedText':'bad'},
    {'sentences':{'1':'missing second'},'translatedText':'bad'},
    {'sentences':{'1':None,'2':'other'},'translatedText':'bad'},
    {'session_zid':'different','sentences':{'1':'a','2':'b'},'translatedText':'bad'},
    {'retext_request_id':'obsolete:1','sentences':{'1':'a','2':'b'},'translatedText':'bad'},
    {'sentences':{'01':'alias','2':'b'},'translatedText':'bad'},
])
def test_pure_retext_malformed_acknowledgement_is_unknown(payload):
    assert classify(payload)['phase'] == 'unknown'


def test_pure_committed_delivery_error_is_saved_instead_of_rollback():
    result = classify(dict(status='error', message='Delivery unavailable', details=dict(
        committed=True, session_zid=ZID, fingerprint='fixture-committed')), ok=False)
    assert result['phase'] == 'saved_view_failed'


def test_retext_javascript_pure_contract_and_owner_functions_have_bounded_branches():
    source = Path('web/js/features/retext.js').read_text()
    names = ['unwrap','assertMapping','sentenceManifest','mismatched','rejected','acknowledged','mapping','wrongOrigin','committedFailure','text','classify','validated',
             'transition','busy','blocked','active','publish','notify','finish','apply','receive',
             'send','settled','submit','repeat','refresh','ignoreStream','dismiss']
    measured = {name:1+len(re.findall(r'\b(?:if|for|while|case|catch)\b|&&|\|\||\?',function_body(source,name))) for name in names}
    assert max(measured.values()) <= 7, measured
    assert not re.search(r'\b(?:fetch|document|localStorage|sessionStorage)\b',source)
    host = Path('web/js/app.js').read_text(encoding='utf-8')
    helpers = ['captureRetext','projectRetext','sendRetext','patchRetextCard','applyRetext','retextRecovery']
    host_branches = {name:1+len(re.findall(r'\b(?:if|for|while|case|catch)\b|&&|\|\||\?',function_body(host,name))) for name in helpers}
    assert max(host_branches.values()) <= 7,host_branches


def test_real_retext_saves_before_visible_success_and_cold_reload_agrees(operation_page):
    page, server, adapter, errors = operation_page
    page.locator('#kw-btn-retext').click()
    expect(page.locator('.kw-toast-success').last).to_contain_text('Retext completed')
    before = adapter.db.get_session_bundle(ZID)
    assert [item['sentence_destination'] for item in before['sentences']] == ['google: Haus.','google: Baum.']
    assert all(item['text_provenance'] == 'live:google' for item in before['sentences'])
    assert len(server.translation_service.provider_calls) == 1
    page.reload()
    page.wait_for_function('window.WorkspaceTabs && WorkspaceTabs.getCards().length >= 3')
    page.evaluate('WorkspaceTabs.switchToTab(2)')
    expect(page.locator('#translation-container')).to_contain_text('google: Haus.')
    assert adapter.db.get_session_bundle(ZID) == before
    assert errors == []


def test_lost_acknowledgement_after_real_commit_is_unknown_and_query_does_not_retranslate(operation_page):
    page, server, adapter, errors = operation_page
    calls = []

    def lose(route):
        response = route.fetch()
        assert response.ok, response.text()
        calls.append(response.json())
        route.abort('failed')

    page.route('**/session/retext',lose)
    page.locator('#kw-btn-retext').click()
    status = page.get_by_role('status',name='Re-text status',exact=True)
    expect(status).to_contain_text('result unknown')
    before = adapter.db.get_session_bundle(ZID)
    page.evaluate('void onRetextClick()')
    assert len(calls) == 1
    status.get_by_role('button',name='Refresh view',exact=True).click()
    expect(page.locator('#translation-container')).to_contain_text('google: Haus.')
    expect(status).to_contain_text('result unknown')
    assert adapter.db.get_session_bundle(ZID) == before
    assert len(calls) == 1
    assert len(server.translation_service.provider_calls) == 1
    assert errors == []


@pytest.mark.parametrize('kind',['reject','malformed'])
def test_retext_response_failure_is_retained_without_success(operation_page,kind):
    page, server, adapter, errors = operation_page
    before = adapter.db.get_session_bundle(ZID)
    if kind == 'reject':
        page.route('**/session/retext',lambda route:route.fulfill(status=503,json={'status':'error','message':'Fixture pre-commit rejection','trace_id':'fixture-retext-trace'}))
    else:
        page.route('**/session/retext',lambda route:route.fulfill(status=200,json={'status':'success'}))
    page.locator('#kw-btn-retext').click()
    status = page.get_by_role('status',name='Re-text status',exact=True)
    expect(status).to_contain_text('failed')
    if kind == 'reject':
        expect(status).to_contain_text('fixture-retext-trace')
    else:
        expect(status).to_contain_text('result unknown')
    assert not page.evaluate("fixtureToasts.some(text=>text.includes('Retext completed'))")
    assert adapter.db.get_session_bundle(ZID) == before
    assert server.translation_service.provider_calls == []
    assert errors == []


def test_committed_projection_failure_can_be_refreshed_without_provider_replay(operation_page):
    page, server, adapter, errors = operation_page
    page.evaluate('''() => {
        const descriptor=Object.getOwnPropertyDescriptor(Element.prototype,'innerHTML');
        window.fixtureDomFault=true; window.fixtureDomFailures=0;
        Object.defineProperty(Element.prototype,'innerHTML',{configurable:true,get:descriptor.get,set(value){
            if(fixtureDomFault && String(value).includes('google: Haus.')){
                fixtureDomFailures++; throw new DOMException('Fixture projection failure','InvalidStateError');
            }
            return descriptor.set.call(this,value);
        }});
    }''')
    page.locator('#kw-btn-retext').click()
    status = page.get_by_role('status',name='Re-text status',exact=True)
    expect(status).to_contain_text('Re-text saved; view refresh failed')
    assert page.evaluate('fixtureDomFailures') > 0
    before = adapter.db.get_session_bundle(ZID)
    assert before['sentences'][0]['sentence_destination'] == 'google: Haus.'
    assert not page.evaluate("fixtureToasts.some(text=>text.includes('Retext completed'))")
    page.evaluate('fixtureDomFault=false')
    status.get_by_role('button',name='Refresh view',exact=True).click()
    expect(page.locator('#translation-container')).to_contain_text('google: Haus.')
    assert adapter.db.get_session_bundle(ZID) == before
    assert len(server.translation_service.provider_calls) == 1
    assert errors == []


def test_held_retext_keeps_pending_across_card_switch_and_duplicate_sse(operation_page):
    page, server, adapter, errors = operation_page
    held=[]
    page.route('**/session/retext',lambda route:held.append(route))
    page.clock.install()
    page.evaluate('void onRetextClick()')
    wait_for_held(page,held,1)
    page.clock.run_for(26000)
    expect(page.locator('#kw-btn-retext')).to_be_disabled()
    page.evaluate("receiveUpdate({stage:'finished',status:'success',translatedText:'Unrelated stream value'})")
    expect(page.locator('#kw-btn-retext')).to_be_disabled()
    page.evaluate('WorkspaceTabs.switchToTab(3)')
    response=held[0].fetch()
    payload=response.json()['data']
    held[0].fulfill(response=response)
    expect(page.locator('#kw-btn-retext')).to_be_enabled()
    expect(page.locator('#translation-container')).to_contain_text('google: Baum.')
    before=adapter.db.get_session_bundle(ZID)
    count=page.evaluate("fixtureToasts.filter(text=>text.includes('Retext completed')).length")
    page.evaluate('payload=>{receiveUpdate(payload);receiveUpdate(payload)}',payload)
    assert page.evaluate("fixtureToasts.filter(text=>text.includes('Retext completed')).length") == count == 1
    assert adapter.db.get_session_bundle(ZID) == before
    assert page.evaluate('WorkspaceTabs.getActiveSentenceIdx()') == 2
    assert errors == []


def test_held_retext_cannot_apply_to_a_different_root(operation_page):
    page, _, adapter, errors = operation_page
    held=[]
    page.route('**/session/retext',lambda route:held.append(route))
    page.evaluate('window.fixtureSettled=false; void onRetextClick().then(()=>fixtureSettled=true,()=>fixtureSettled=true)')
    wait_for_held(page,held,1)
    response=held[0].fetch()
    page.evaluate("document.getElementById('session-zid').textContent='20261129233418'")
    before=page.locator('#translation-container').inner_html()
    held[0].fulfill(response=response)
    page.wait_for_function('fixtureSettled')
    assert page.locator('#translation-container').inner_html() == before
    assert not page.evaluate("fixtureToasts.some(text=>text.includes('Retext completed'))")
    assert adapter.db.get_session_bundle(ZID)['sentences'][0]['sentence_destination'] == 'google: Haus.'
    assert errors == []


@pytest.mark.parametrize('empty_sentence',[1,2])
def test_valid_empty_sentence_keeps_its_identity_and_provenance_after_cold_reload(operation_page,empty_sentence):
    page, server, adapter, errors = operation_page

    def acknowledge_empty(route):
        response=route.fetch()
        assert response.ok
        payload=response.json()['data']
        mapping={1:'google: Haus.',2:'google: Baum.'}
        mapping[empty_sentence]=''
        # Fixture establishes an acknowledged stored empty result. Empty command
        # input intentionally keeps the old value under the maintained contract.
        with adapter.db.get_connection() as connection:
            connection.execute('UPDATE sentences SET sentence_destination=?,sentence_destination2=?,text_provenance=? '
                'WHERE session_zid=? AND sentence_index=?',('', '', 'live:google', ZID, empty_sentence))
        payload['sentences']={str(key):value for key,value in mapping.items()}
        payload['translatedText']=''.join('<div>'+mapping[key]+'</div>' for key in (1,2))
        payload['translated_text']=payload['translatedText']
        route.fulfill(status=200,json={'status':'success','data':payload})

    page.route('**/session/retext',acknowledge_empty)
    page.locator('#kw-btn-retext').click()
    expect(page.locator('.kw-toast-success').last).to_contain_text('Retext completed')
    for cold in (False,True):
        if cold:
            page.reload()
            page.wait_for_function('window.WorkspaceTabs && WorkspaceTabs.getCards().length >= 3')
        page.evaluate('seq=>WorkspaceTabs.switchToTab(seq)',empty_sentence+1)
        expect(page.locator('#translation-container')).not_to_contain_text('google:')
        records=adapter.db.get_session_bundle(ZID)['sentences']
        assert records[empty_sentence-1]['sentence_destination'] == ''
        assert records[empty_sentence-1]['text_provenance'] == 'live:google'
    assert len(server.translation_service.provider_calls) == 1
    assert errors == []


def test_late_retext_does_not_overwrite_unrelated_new_word_edit(operation_page):
    page, _, adapter, errors = operation_page
    held=[]
    page.route('**/session/retext',lambda route:held.append(route))
    page.evaluate('void onRetextClick()')
    wait_for_held(page,held,1)
    response=held[0].fetch()
    cell=page.locator('#lemma-table tr[data-sentence-idx="1"][data-token-order="0"] td[data-col="WordDestination"]')
    cell.dblclick()
    editor=cell.locator('input.cell-editor')
    editor.fill('newer-user-edit')
    editor.press('Enter')
    held[0].fulfill(response=response)
    expect(page.locator('#kw-btn-retext')).to_be_enabled()
    expect(cell).to_contain_text('newer-user-edit')
    assert page.evaluate('isDirty()') is True
    page.evaluate('flushPendingSaves()')
    words=adapter.db.get_session_bundle(ZID)['words']
    assert words[0]['word_destination'] == 'newer-user-edit'
    assert errors == []


@pytest.mark.parametrize('controller_world',[{'backend':'tsv'}],indirect=True)
def test_real_post_commit_delivery_failure_explains_saved_data_and_query_recovers(page,controller_world,monkeypatch):
    _,server=controller_world
    server.api_key=TOKEN
    server.config.read_dict({'server':{'enabled':'true','api_key':TOKEN},
        'rendering':{'auto_save_on_edit':'false','filter_selected_only':'false'},
        'sentences_mode':{'enabled':'true','delivery_mode':'container'},
        'audio':{'lmb_play':'false','rmb_play':'false'},
        'triggers':{'run_text_translation':'manual','run_lemma_base_translation':'manual','run_lemma_enrichment':'manual'}})
    adapter=desk.TsvStorageAdapter(server.config,server.resolved_paths)
    server.arbiter.storage_adapter=adapter
    path=Path(server.resolved_paths['results_dir'])/(ZID+'.de.tsv')
    adapter.save_session(session_zid=ZID,slug='fixture',source_language='de',target_language='ru',
        text_mode='single',source_raw_text='Haus. Baum.',headers=HEADERS+['SentenceDestination'],
        data_rows=[row+[value] for row,value in zip(ROWS,['House.','Tree.'])],working_tsv_path=path)
    world=SimpleNamespace(config=server.config,paths=server.resolved_paths,port=server.server_port,path=lambda zid:path)
    errors=open_generated_desktop(page,world,'Haus. Baum.')
    open_card(page)
    flush(page)
    server.config.set('server','update_delivery','desktop_file')
    results=Path(server.resolved_paths['results_dir']).resolve()
    original_open=builtins.open
    fault={'active':True,'calls':0}

    def failing_file(file,*args,**kwargs):
        if isinstance(file,(str,Path)):
            path=Path(file)
            if fault['active'] and path.name.endswith('.js.tmp') and path.resolve().is_relative_to(results):
                fault['calls']+=1
                raise OSError('Fixture desktop delivery unavailable')
        return original_open(file,*args,**kwargs)

    monkeypatch.setattr(builtins,'open',failing_file)
    with page.expect_response('**/session/retext') as response:
        page.locator('#kw-btn-retext').click()
    assert response.value.status == 500,response.value.text()
    payload=response.value.json()
    assert payload['details']['committed'] is True
    assert payload['details']['retext_request_id']
    status=page.get_by_role('status',name='Re-text status',exact=True)
    expect(status).to_contain_text('Re-text saved; view refresh required')
    assert fault['calls'] == 1
    before=adapter.restore_session(ZID)
    column=before['headers'].index('SentenceDestination')
    assert before['data_rows'][0][column] == 'google: Haus.'
    fault['active']=False
    status.get_by_role('button',name='Refresh view',exact=True).click()
    expect(page.locator('#translation-container')).to_contain_text('google: Haus.')
    assert adapter.restore_session(ZID) == before
    assert len(server.translation_service.provider_calls) == 1
    assert errors == []
