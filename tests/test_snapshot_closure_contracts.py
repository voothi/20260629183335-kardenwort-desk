"""Snapshot closure at real controller/storage and browser component boundaries."""
import csv
import ast
import json
import re
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import Error as BrowserError

import kardenwort_desk as desk
import kardenwort_reword as reword
from tests.controller_test_support import (controller_world, controller_lifetime,
    translation_service, token_service, DeterministicTranslationHandler)
from tests.render_pipeline_support import configure_render_pipeline
from tests.test_spacy_service import MockSpacyRequestHandler
from tests.test_release_audit_regressions import audit_page
from tests.test_release_boundary_contracts import post
from tests.test_sqlite_migration_and_cache_reproductions import MAPPING_WITHOUT_TOKEN_ORDER
from tests.test_preference_commands import preference_world
from tests.test_initial_selection_baseline import initial_html
from tests.sqlite_document_support import serve_document, island, wait_state
from kardenwort_client_views import ClientViewAdapter


@pytest.mark.parametrize('coherent', [True, False], ids=['coherent-reordered', 'missing-coordinates'])
def test_export_repeated_lemma_keeps_rendered_occurrence(controller_world, tmp_path, coherent):
    url, server = controller_world
    mapping = tmp_path/'mapping.ini'
    mapping.write_text(MAPPING_WITHOUT_TOKEN_ORDER, encoding='utf-8')
    server.config.read_dict({'settings': {'anki_mapping_file': str(mapping),
        'save_to_favorites_on_export': 'true', 'send_to_anki_after_export': 'false',
        'export_selection_mode': 'selected'}})
    server.resolved_paths.update(anki_mapping_file=mapping, favorites_output_dir=tmp_path/'favorites')
    adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
    server.arbiter.storage_adapter = adapter
    zid = '20261129071501'
    headers = ['TokenOrder','Quotation','WordSource','WordDestination','SentenceSourceIndex','SentenceSource','DeskSelected']
    adapter.save_session(session_zid=zid, slug='repeat', source_language='de', target_language='en',
        text_mode='single', source_raw_text='Er geht und ging.', headers=headers,
        data_rows=[['10','geht','gehen','first','1','Er geht und ging.','0'],
                   ['20','ging','gehen','second','1','Er geht und ging.','0']])
    restored = adapter.restore_session(zid)
    manifest_headers, rows = reword.restored_manifest_rows(restored) if coherent else (restored['headers'], restored['data_rows'])
    with server.arbiter._lock:
        server.arbiter.sessions[zid] = dict(headers=manifest_headers, data_rows=list(reversed(rows)), language='de')
    before = adapter.db.get_words_by_session(zid)
    status, response = post(url, '/session/export', dict(session_zid=zid, language='de', selected_row_ids=[0]))
    files = list((tmp_path/'favorites').glob('*.tsv'))
    if not coherent:
        assert status == 400, response
        assert adapter.db.get_words_by_session(zid) == before
        assert files == []
        return
    assert status == 200, response
    assert len(files) == 1
    lines = [line for line in files[0].read_text(encoding='utf-8-sig').splitlines() if not line.startswith('#')]
    exported = list(csv.DictReader(lines, delimiter='\t'))
    assert 'TokenOrder' not in exported[0]
    assert [(row['Quotation'], row['WordDestination']) for row in exported] == [('ging','second')]
    assert [(word['token_order'], word['selected']) for word in adapter.db.get_words_by_session(zid)] == [(10,0),(20,1)]


@pytest.mark.parametrize('keys', [(0,1,2),(0,2,3)], ids=['compact','absolute'])
def test_authoritative_blank_line_main_and_padded_persist(controller_world, keys):
    _, server = controller_world
    zid = '20261129071502'
    text = 'Alpha.\n\nBeta.\nGamma.'
    translations = dict(zip(keys, ['A','B','C']))
    translations['PADDED'] = dict(zip(keys, ['PA','PB','PC']))
    sentences = desk._build_authoritative_sentences(zid, text, 'multiline', server.config,
        translations_raw=translations, provenance='live:fixture')
    adapter = desk.SqliteStorageAdapter(server.config, server.resolved_paths)
    adapter.save_session(session_zid=zid, slug='blank-lines', source_language='en', target_language='de',
        text_mode='multiline', source_raw_text=text, sentences=sentences, words=[])
    stored = adapter.db.get_sentences_by_session(zid)
    assert [(row['sentence_index'],row['sentence_destination'],row['sentence_destination2']) for row in stored] == [(1,'A','PA'),(2,'B','PB'),(3,'C','PC')]
    assert [row['text_provenance'] for row in stored] == ['live:fixture']*3


def test_authoritative_blank_line_ambiguity_rejects():
    with pytest.raises(ValueError, match='Ambiguous'):
        desk._build_authoritative_sentences('20261129071503','Alpha.\n\nBeta.\nGamma.', 'multiline', None,
            translations_raw={2:'ambiguous'})


@pytest.mark.parametrize('keys',[(0,1,2),(0,2,3)],ids=['compact','absolute'])
def test_authoritative_blank_line_failures_do_not_shift_successes(keys):
    translations = dict(zip(keys,['A','[FAILED]','C']))
    translations['PADDED'] = dict(zip(keys,['PA','PB','[FAILED]']))
    rows = desk._build_authoritative_sentences('20261129071505','Alpha.\n\nBeta.\nGamma.',
        'multiline', None, translations_raw=translations, provenance='live:fixture')
    assert [(row['sentence_destination'],row['sentence_destination2']) for row in rows] == [('A','PA'),('','PB'),('C',None)]
    assert [row['text_provenance'] for row in rows] == ['live:fixture',None,'live:fixture']


class EmptyTokenHandler(MockSpacyRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        body = json.dumps(dict(status='success',zid=request.get('zid',''),tokens=[])).encode()
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_monolithic_empty_extraction_saves_blank_line_translation_through_real_engines(tmp_path):
    text = 'Alpha.\n\nBeta.\nGamma.'
    with translation_service(DeterministicTranslationHandler) as translator, token_service(EmptyTokenHandler) as tokenizer:
        with controller_lifetime(tmp_path,translator) as (_,server):
            configure_render_pipeline(server)
            server.config.set('services','spacy_server_url',f'http://127.0.0.1:{tokenizer.server_port}')
            server.config.set('wordfill','enabled','false')
            html = desk.run_render_flow(text,'en','20261129071506','multiline',server.config,
                server.resolved_paths,spawn_children=False,wordfill_cfg={'enabled':False})
            cold = desk.SqliteStorageAdapter(server.config,server.resolved_paths)
            rows = cold.db.get_sentences_by_session('20261129071506')
            assert cold.db.get_words_by_session('20261129071506') == []
            assert [row['sentence_source'] for row in rows] == ['Alpha.','Beta.','Gamma.']
            assert [row['sentence_destination'] for row in rows] == ['google: Alpha.','google: Beta.','google: Gamma.']
            assert all(row['text_provenance']=='live:google' for row in rows)
            assert translator.provider_calls
            assert 'Alpha.' in html and 'Gamma.' in html


@pytest.mark.parametrize('audit_page',[True],indirect=True)
def test_actual_workspace_cards_require_language_without_metadata_hosts(audit_page):
    result = audit_page.evaluate('''() => {
        delete AppState.bootstrap; delete AppState.language; delete AppState.lang; delete AppState.text_mode;
        delete window.__CONFIG__.language; delete window.__CONFIG__.lang; delete window.__CONFIG__.text_mode;
        for (const id of ['session-lang','text-mode','kardenwort-bootstrap']) document.getElementById(id)?.remove();
        let error='';
        try { WorkspaceTabs.switchToTab(1,true); } catch(e) { error=String(e.message||e); }
        return {error,cardCount:WorkspaceTabs.getCards().length};
    }''')
    assert result['cardCount'] == 3
    assert 'Missing session language' in result['error']


def test_enabled_sqlite_tracing_has_owned_observable_output(controller_world):
    _, server = controller_world
    server.config.read_dict({'profiling': {'enable_performance_tracing':'true'}})
    output = server.resolved_paths['results_dir']/'speed_trace.jsonl'
    with desk.TraceTimer('snapshot-probe','20261129071504',server.config,server.resolved_paths):
        pass
    assert output.is_file()
    entries = [json.loads(line) for line in output.read_text(encoding='utf-8').splitlines()]
    assert entries[-1]['phase'] == 'snapshot-probe'
    assert entries[-1]['status'] == 'success'


def test_explicit_enqueue_heals_from_session_language_corpus_while_get_is_read_only(controller_world,page):
    url,server = controller_world
    server.config.read_dict({'wordfill':{'enabled':'true'},'triggers':{
        'run_text_translation':'manual','run_lemma_base_translation':'auto','run_lemma_enrichment':'manual'}})
    server.arbiter.wordfill_cfg = desk.resolve_wordfill_config(server.config,server.resolved_paths)
    adapter = desk.SqliteStorageAdapter(server.config,server.resolved_paths)
    server.arbiter.storage_adapter = adapter
    zid,donor,foreign = '20261129071510','20261129071511','20261129071512'
    headers = ['TokenOrder','WordSource','WordDestination','WordSourceIPA','WordSourceMorphologyAI',
        'SentenceSourceIndex','SentenceSource','SentenceDestination']
    for identity,target,destination in [(donor,'en','cat'),(foreign,'ru','wrong-target')]:
        adapter.save_session(session_zid=identity,slug='donor',source_language='de',target_language=target,
            text_mode='single',source_raw_text='Katze.',headers=headers,
            data_rows=[['0','Katze',destination,'/cat/','Noun','1','Katze.','translated']])
    adapter.save_session(session_zid=zid,slug='target',source_language='de',target_language='en',
        text_mode='single',source_raw_text='Katze. Baum.',headers=headers,
        data_rows=[['0','Katze','','','','1','Katze.','Cat.'],
                   ['1','Baum','keep','/keep/','KeepMorph','2','Baum.','Tree.']])
    before = adapter.db.get_session_bundle(zid)
    donor_before = {identity:adapter.db.get_session_bundle(identity) for identity in (donor,foreign)}
    page.goto(url+'/session/render?session_zid='+zid)
    assert adapter.db.get_session_bundle(zid) == before
    status,payload = post(url,'/session/progressive/enqueue',dict(session_zid=zid,language='de',target_lang='en',skip_intellifiller=True))
    assert status == 200,payload
    # Observe the owned command's actual completion, including a worker not yet started at admission.
    queue = server.arbiter.enrichment_queue
    with queue._lock:
        future = queue._active_progressive_sessions.get(zid)
    if future is not None:
        future.result(timeout=10)
    assert adapter.db.get_worker_status(zid)['worker_status'] == 'finished'
    words = adapter.db.get_words_by_session(zid)
    assert [(w['word_destination'],w['ipa'],w['morphology']) for w in words] == [('cat','/cat/','Noun'),('keep','/keep/','KeepMorph')]
    assert words[0]['word_provenance'] == 'corpus:wordfill'
    committed = adapter.db.get_session_bundle(zid)
    page.reload()
    assert adapter.db.get_session_bundle(zid) == committed
    assert {identity:adapter.db.get_session_bundle(identity) for identity in (donor,foreign)} == donor_before


def test_disabled_trace_and_sink_failure_preserve_domain_contract(controller_world,tmp_path,caplog):
    _,server = controller_world
    blocked = tmp_path/'not-a-directory'
    blocked.write_text('retained',encoding='utf-8')
    paths = dict(server.resolved_paths,results_dir=blocked,generated_results_dir=blocked)
    server.config.read_dict({'profiling':{'enable_performance_tracing':'false'}})
    with desk.TraceTimer('disabled','20261129071513',server.config,paths):
        pass
    assert blocked.read_text(encoding='utf-8') == 'retained'
    server.config.set('profiling','enable_performance_tracing','true')
    with pytest.raises(ValueError,match='original domain failure'):
        with desk.TraceTimer('failed','20261129071513',server.config,paths):
            raise ValueError('original domain failure')
    assert 'Unable to write enabled performance timing diagnostics' in caplog.text
    assert blocked.read_text(encoding='utf-8') == 'retained'


@pytest.mark.parametrize('reverse',[False,True])
@pytest.mark.parametrize('explicit',[1,3])
def test_declarative_default_and_explicit_restored_card(page,preference_world,reverse,explicit):
    boot = island(initial_html(False,transport=False),'kardenwort-bootstrap')
    if reverse:
        boot['sentence_cards'] = [boot['sentence_cards'][0],*reversed(boot['sentence_cards'][1:])]
    html = desk.render_declarative_web_shell(boot)
    adapter = serve_document(page,preference_world,html)
    assert page.evaluate('WorkspaceTabs.getActiveTabSeq()') == 2
    client = page.url.split('kw-client=')[1]
    zid = boot['session_data']['session_zid']
    ClientViewAdapter(adapter.db).set(zid,client,explicit,[])
    page.reload(); wait_state(page)
    assert page.evaluate('WorkspaceTabs.getActiveTabSeq()') == explicit


@pytest.mark.parametrize('theme',['dark','light','white','compact'])
@pytest.mark.parametrize('audit_page',[True],indirect=True)
def test_chip_baseline_and_switch_geometry_remain_independent(audit_page,theme):
    result = audit_page.evaluate('''theme => {
        document.body.className='theme-'+theme;
        const chips=[...document.querySelectorAll('.kw-tab-chip')];
        const boxes=()=>chips.map(chip=>{const b=chip.getBoundingClientRect();return [b.x,b.y,b.width,b.height];});
        const before=boxes(); WorkspaceTabs.switchToTab(1,true);
        return {before,after:boxes(),weights:chips.map(chip=>getComputedStyle(chip).fontWeight),
            toolbar:getComputedStyle(document.getElementById('kw-btn-same-lemma')).fontWeight};
    }''',theme)
    assert result['before'] == result['after']
    assert set(result['weights']) == {'400'}
    assert result['toolbar'] == '500'


def child_parser_source():
    """Execute the actual pure production boundary definitions, without a DOM or storage substitute."""
    source = (Path(desk.__file__).parent/'web/js/app.js').read_text(encoding='utf-8')
    definitions = [re.search(r'^        function '+name+r'\([^)]*\) \{.*?^        \}',source,re.M|re.S).group(0)
        for name in ('childSessionZid','extractChildSessions')]
    return '(children)=>{'+ '\n'.join(definitions)+'; return extractChildSessions(children);}'


@pytest.mark.parametrize('children,sequence',[
    ([{'zid':'20261129071520','seq_num':3}],3),
    (['--seq-num','3','--restore',r'U:\20260629183335-repo\20261129071520-child.de.tsv'],'3'),
    (['--seq-num','3','--restore','/20260629183335-repo/20261129071520-child.de.tsv'],'3'),
    (['/20260629183335-repo/20261129071520-child.de.tsv'],'1'),
])
def test_child_descriptor_boundary_ignores_parent_timestamps(page,children,sequence):
    assert page.evaluate(child_parser_source(),children) == [{'zid':'20261129071520','seq_num':sequence}]


@pytest.mark.parametrize('children',[
    ['/20260629183335-repo/not-a-session.tsv'],[{'zid':'not-a-session','seq_num':3}],
])
def test_invalid_child_identity_is_not_repaired_from_parent(page,children):
    with pytest.raises(BrowserError,match='child session'):
        page.evaluate(child_parser_source(),children)


def test_enabled_trace_rotation_keeps_bounded_valid_diagnostics(controller_world):
    _,server = controller_world
    output = server.resolved_paths['results_dir']/'speed_trace.jsonl'
    output.write_text(''.join(json.dumps({'phase':'old','padding':'x'*80})+'\n' for _ in range(100)),encoding='utf-8')
    server.config.read_dict({'profiling':{'enable_performance_tracing':'true','trace_log_max_mb':'0.001'}})
    with desk.TraceTimer('rotated','20261129071514',server.config,server.resolved_paths):
        pass
    records = [json.loads(line) for line in output.read_text(encoding='utf-8').splitlines()]
    assert records[-1]['phase'] == 'rotated'
    assert output.stat().st_size < 1024


def test_snapshot_boundary_helpers_keep_branch_ceiling_and_coordinate_purity():
    from tests.test_intent_architecture import complexity
    root = Path(desk.__file__).parent
    boundaries = {
        'kardenwort_desk.py': {'_append_performance_trace','_authoritative_source_sentences',
            '_authoritative_translation_map','_build_authoritative_sentences'},
        'kardenwort_controller.py': {'_wordfill_stage_config','_session_rendered_manifest','_resolve_save_snapshot_rows'},
    }
    pure = {'_authoritative_source_sentences','_authoritative_translation_map','_build_authoritative_sentences'}
    forbidden = {'open','get_connection','save_session','urlopen','requests','subprocess'}
    for filename,names in boundaries.items():
        functions = {node.name:node for node in ast.walk(ast.parse((root/filename).read_text(encoding='utf-8')))
            if isinstance(node,ast.FunctionDef) and node.name in names}
        assert set(functions) == names
        assert max(map(complexity,functions.values())) <= 7
        for name in names & pure:
            used = {node.id for node in ast.walk(functions[name]) if isinstance(node,ast.Name)}
            used |= {node.attr for node in ast.walk(functions[name]) if isinstance(node,ast.Attribute)}
            assert not used & forbidden
