"""Export outcomes across real HTTP/storage and controlled unmanaged importers."""
import ast
import json
from pathlib import Path
import re
import subprocess

import pytest
from playwright.sync_api import expect
import kardenwort_desk as desk

from tests.test_toolbar_outcome_reproductions import operation_page
from tests.controller_test_support import controller_world
from tests.test_release_boundary_contracts import wait_for_held,post
from tests.reword_contract_support import ZID,TOKEN,HEADERS,ROWS
from tests.test_reliability_action_matrix import flush
from tests.test_preference_js_structure import function_body
from tests.test_intent_architecture import complexity,functions
from tests.test_export_button_busy_state import _configure_world,_seed_session,_render_host_html,_open_page
from tests.test_controller_integration import running_controller


def classify(payload,ok=True):
    script="""const vm=require('vm'),fs=require('fs'),c={window:{}};
    vm.runInNewContext(fs.readFileSync('web/js/features/export.js','utf8'),c);
    process.stdout.write(JSON.stringify(c.window.ExportOperation.classify(JSON.parse(process.argv[1]),{session:'fixture'})));"""
    response=dict(ok=ok,data=payload)
    return json.loads(subprocess.run(['node','-e',script,json.dumps(response)],check=True,capture_output=True,text=True).stdout)


@pytest.mark.parametrize('stage,wording',[
    ('ready','prepared for export'),('favorites_saved','saved to favorites'),
    ('import_started','queued for Anki import'),('import_complete','exported to Anki')])
def test_pure_acknowledged_export_stages_remain_distinct(stage,wording):
    assert classify(dict(delivery_state=stage,exported_count=2)) == dict(phase='succeeded',message='2 cards '+wording)


@pytest.mark.parametrize('payload',[
    {},{'status':'success'},{'delivery_state':'unexpected','exported_count':1},
    {'delivery_state':'import_complete','exported_count':0},
    {'delivery_state':'favorites_saved','exported_count':'1'},
    {'session_zid':'different','delivery_state':'ready','exported_count':1},
])
def test_pure_malformed_acknowledgement_cannot_claim_effects(payload):
    assert classify(payload)['phase']=='unknown'


def test_pure_partial_envelope_cannot_claim_import_completion():
    payload=dict(status='error',details=dict(export_effects=dict(prepared=True,favorites_saved=True,import_state='unknown')))
    result=classify(payload,False)
    assert result['phase']=='partial'
    assert 'Favorites saved' in result['message'] and 'outcome unknown' in result['message']


def test_export_slice_has_bounded_pure_contracts_and_host_helpers():
    source=Path('web/js/features/export.js').read_text()
    names=['unwrap','effects','partial','classify','rejected','feedbackKind','acknowledged','busy','risky',
           'transition','active','publish','blocked','repeat','finish','diagnostic','send','begin','prepare','submit','resend','dismiss']
    measured={name:1+len(re.findall(r'\b(?:if|for|while|case|catch)\b|&&|\|\||\?',function_body(source,name))) for name in names}
    assert max(measured.values())<=7,measured
    assert not re.search(r'\b(?:fetch|document|localStorage|sessionStorage)\b',source)
    host=Path('web/js/app.js').read_text(encoding='utf-8')
    names=['projectExport','sendExport','startExport','prepareExport','captureLookupExport','acknowledgeFingerprint',
           'appendExportRowId','selectedExportRows','exportTokenItemIds','visualExportRowIds','activeExportRows',
           'appendExportTokenOrder','exportSelection','filterExportScope','exportSelectionTargets','exportSelectionPayload','captureMainExport']
    measured={name:1+len(re.findall(r'\b(?:if|for|while|case|catch)\b|&&|\|\||\?',function_body(host,name))) for name in names}
    assert max(measured.values())<=7,measured
    tree=ast.parse(Path('kardenwort_desk.py').read_text(encoding='utf-8'))
    assert max(complexity(f) for f in functions(tree) if f.name in {'dispatch_export_import','export_import_failure'})<=7


def select_first(page):
    page.locator('#source-container .word[data-word-idx]').first.click()
    flush(page)


def boxes(page):
    return page.evaluate("""() => Object.fromEntries(['#source-container','#translation-container','#lemma-table','.kw-action-toolbar'].map(selector=> {
        const element=document.querySelector(selector); if (!element) throw new Error(selector);
        const r=element.getBoundingClientRect(); return [selector,[r.x,r.y,r.width,r.height]];
    }))""")


def test_lost_real_ack_blocks_repeated_gestures_and_only_explicit_risk_resend_dispatches(operation_page):
    page,server,adapter,errors=operation_page
    select_first(page)
    before_boxes=boxes(page)
    effects=[]

    def lose(route):
        response=route.fetch()
        assert response.ok,response.text()
        effects.append(response.json())
        route.abort('failed')

    page.route('**/session/export',lose)
    page.locator('#kw-btn-export').click()
    status=page.get_by_role('status',name='Export status',exact=True)
    expect(status).to_contain_text('result unknown')
    assert boxes(page)==before_boxes
    before=list(Path(server.resolved_paths['favorites_output_dir']).glob('*.tsv'))
    assert len(before)==1
    data=before[0].read_bytes()
    page.evaluate('void onSendToAnkiClick(); kwExportSelected()')
    assert len(effects)==1
    status.get_by_role('button',name='Dismiss',exact=True).click()
    page.evaluate('void onSendToAnkiClick()')
    assert len(effects)==1
    page.route('**/session/export',lambda route:route.fulfill(response=route.fetch()))
    expect(status).to_be_visible()
    status.get_by_role('button',name='Resend export (may duplicate)',exact=True).click()
    expect(page.locator('.kw-toast-success').last).to_contain_text('saved to favorites')
    assert before[0].read_bytes()==data
    assert errors==[]


@pytest.mark.parametrize('host',['canonical','legacy'])
def test_lookup_body_pending_beyond_timer_keeps_single_owner(page,tmp_path,running_controller,host):
    url,server,adapter=running_controller
    _configure_world(server,adapter,tmp_path)
    _seed_session(adapter)
    errors=_open_page(page,url,_render_host_html(server,adapter,host))
    page.locator('#lemma-table tbody tr[data-row-id="0"] input.kw-tag-checkbox').check()
    flush(page)
    page.clock.install()
    page.evaluate("""() => {
        const original=fetch.bind(window); window.fixtureBodyReads=0;
        window.fetch=async (...args) => {
            const response=await original(...args);
            if (String(args[0]).includes('/api/v1/export')) {
                const read=response.json.bind(response);
                response.json=()=>new Promise(resolve=>{ fixtureBodyReads++; window.fixtureRelease=()=>read().then(resolve); });
            }
            return response;
        };
    }""")
    page.evaluate('kwExportSelected()')
    page.wait_for_function('fixtureBodyReads===1')
    page.clock.run_for(26000)
    selector='#kw-btn-export' if host=='canonical' else '#kw-export-btn'
    expect(page.locator(selector)).to_be_disabled()
    page.evaluate('kwExportSelected(); void onSendToAnkiClick()')
    assert page.evaluate('fixtureBodyReads')==1
    page.evaluate('fixtureRelease()')
    expect(page.locator(selector)).to_be_enabled()
    assert errors==[]


@pytest.mark.parametrize('delivery',['ready','favorites_saved','import_started','import_complete'])
def test_real_http_success_feedback_matches_configured_effect(operation_page,monkeypatch,delivery):
    page,server,adapter,errors=operation_page
    select_first(page)
    server.config.set('settings','save_to_favorites_on_export',str(delivery!='ready').lower())
    server.config.set('settings','send_to_anki_after_export',str(delivery.startswith('import_')).lower())
    server.config.set('settings','detach_import_on_send',str(delivery=='import_started').lower())
    calls=[]

    def importer(path,*args,**kwargs):
        assert path.is_file()
        calls.append(path.read_bytes())
        return (12345,'owned.log') if delivery=='import_started' else (True,'ok')

    monkeypatch.setattr(desk,'run_detached_import' if delivery=='import_started' else 'run_synchronous_import',importer)
    with page.expect_response('**/session/export') as response:
        page.locator('#kw-btn-export').click()
    assert response.value.ok,response.value.text()
    payload=response.value.json()['data']
    assert payload['delivery_state']==delivery
    wording=dict(ready='prepared for export',favorites_saved='saved to favorites',
        import_started='queued for Anki import',import_complete='exported to Anki')[delivery]
    expect(page.locator('.kw-toast-success').last).to_contain_text(wording)
    assert len(calls)==int(delivery.startswith('import_'))
    assert errors==[]


@pytest.mark.parametrize('mode',['sync-failure','detached-lost'])
def test_real_partial_import_keeps_saved_artifact_and_requires_risk_ack(operation_page,monkeypatch,mode):
    page,server,adapter,errors=operation_page
    select_first(page)
    server.config.set('settings','send_to_anki_after_export','true')
    server.config.set('settings','detach_import_on_send',str(mode=='detached-lost').lower())
    calls=[]

    def importer(path,*args,**kwargs):
        assert path.is_file()
        calls.append(path.read_bytes())
        if mode=='detached-lost':
            raise OSError('unmanaged endpoint secret=do-not-show https://private.example/prompt')
        return False,'raw importer output api_key=do-not-show'

    monkeypatch.setattr(desk,'run_detached_import' if mode=='detached-lost' else 'run_synchronous_import',importer)
    with page.expect_response('**/session/export') as response:
        page.locator('#kw-btn-export').click()
    assert response.value.status==500
    body=response.value.json()
    payload=body.get('data') or body
    assert payload['details']['export_effects']==dict(prepared=True,favorites_saved=True,
        import_state='unknown' if mode=='detached-lost' else 'failed')
    assert 'do-not-show' not in response.value.text()
    status=page.get_by_role('status',name='Export status',exact=True)
    expect(status).to_contain_text('Favorites saved')
    assert 'do-not-show' not in status.inner_text()
    page.evaluate('void onSendToAnkiClick()')
    assert len(calls)==1
    assert list(Path(server.resolved_paths['favorites_output_dir']).glob('*.tsv'))
    assert errors==[]


def test_pending_export_keeps_captured_targets_across_card_and_root_switch(operation_page):
    page,server,adapter,errors=operation_page
    select_first(page)
    held=[]
    page.route('**/session/export',lambda route:held.append(route))
    page.evaluate('window.fixtureExportSettled=false; void onSendToAnkiClick().then(()=>fixtureExportSettled=true)')
    wait_for_held(page,held,1)
    targets=held[0].request.post_data_json['target_coordinates']
    page.evaluate('WorkspaceTabs.switchToTab(3); void onSendToAnkiClick(); kwExportSelected()')
    assert len(held)==1
    assert targets==[dict(sentence_idx=1,token_order=0)]
    page.evaluate("document.getElementById('session-zid').textContent='20990101000000'")
    held[0].fulfill(response=held[0].fetch())
    page.wait_for_function('fixtureExportSettled')
    assert not page.evaluate("fixtureToasts.some(text=>text.includes('saved to favorites'))")
    assert errors==[]


@pytest.mark.parametrize('lookup',[False,True])
def test_malformed_http_ack_is_retained_and_cannot_replay_export(operation_page,lookup):
    page,server,adapter,errors=operation_page
    select_first(page)
    endpoint='/api/v1/export' if lookup else '/session/export'
    calls=[]

    def malformed(route):
        calls.append(route.request.post_data_json)
        route.fulfill(status=200,json={'status':'success'})

    page.route('**'+endpoint,malformed)
    command='kwExportSelected()' if lookup else 'void onSendToAnkiClick()'
    page.evaluate(command)
    status=page.get_by_role('status',name='Export status',exact=True)
    expect(status).to_contain_text('result unknown')
    page.evaluate(command)
    assert len(calls)==1
    assert not list(Path(server.resolved_paths['favorites_output_dir']).glob('*.tsv'))
    assert errors==[]


@pytest.mark.parametrize('save_favorites',[True,False])
def test_tsv_import_failure_retains_exact_effects_and_artifact(controller_world,monkeypatch,save_favorites):
    url,server=controller_world
    config=server.config
    config.set('storage','backend','tsv')
    server.resolved_paths['storage_backend']='tsv'
    config.set('settings','send_to_anki_after_export','true')
    config.set('settings','detach_import_on_send','false')
    config.set('settings','save_to_favorites_on_export',str(save_favorites).lower())
    config.set('server','api_key',TOKEN)
    results=Path(server.resolved_paths['results_dir'])
    path=results/(ZID+'-fixture.de.tsv')
    desk.save_tsv_rows_safely(path,[],HEADERS,ROWS)
    imports=[]

    def importer(source,*args,**kwargs):
        imports.append(Path(source))
        return False,'raw private output'

    monkeypatch.setattr(desk,'run_synchronous_import',importer)
    code,body=post(url,'/session/export',dict(session_zid=ZID,selected_row_ids=[0],language='de'))
    assert code==500,body
    assert body['details']['export_effects']==dict(prepared=True,favorites_saved=save_favorites,import_state='failed')
    assert len(imports)==1 and imports[0].is_file()
    assert ('temp_import_' in imports[0].name) is not save_favorites
    assert 'raw private output' not in json.dumps(body)
