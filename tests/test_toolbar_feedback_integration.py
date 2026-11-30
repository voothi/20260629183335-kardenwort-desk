"""Concurrent generated-browser feedback; real owned storage and HTTP boundaries."""
import json
from pathlib import Path
import re
import subprocess

import pytest
from playwright.sync_api import expect
from tests.controller_test_support import controller_world
from tests.test_toolbar_outcome_reproductions import operation_page
from tests.test_reliability_action_matrix import configure,open_card,flush
from tests.test_reword_desktop_persistence import open_generated_desktop
from tests.test_reword_feedback_presentation import GEOMETRY,assert_on_screen
from tests.test_export_operation_outcomes import select_first
from tests.test_preference_js_structure import function_body
from tests.reword_contract_support import ZID,TOKEN

BAD = 'Quota unavailable https://private.invalid/key password=hidden-pass token=hidden-token ' + TOKEN + ' raw_body: PRIVATE_SOURCE_AND_PROMPT'
ERROR = dict(status='error',message=BAD,trace_id='safe-feedback-trace',error_trace='PRIVATE_STACK',error_code='DESK_FAILED')


@pytest.fixture
def feedback_page(operation_page):
    # The reused host fixture authenticates HTTP with context headers; expose the
    # same owned credential through the application's supported token boundary.
    operation_page[0].evaluate('token=>window.API_TOKEN=token',TOKEN)
    return operation_page


def safe_message(text):
    assert 'Quota unavailable' in text
    assert 'safe-feedback-trace' in text
    for forbidden in ['private.invalid','hidden-pass','hidden-token',TOKEN,'PRIVATE_SOURCE','PRIVATE_STACK']:
        assert forbidden not in text,text
    assert len(text)<700


@pytest.mark.parametrize('theme',['dark','light','white','compact'])
@pytest.mark.parametrize('dock',['top','bottom','inline'])
@pytest.mark.parametrize('width',[1280,420])
def test_concurrent_retained_entries_title_keyboard_and_geometry(page,controller_world,theme,dock,width):
    _,server=controller_world
    adapter,world=configure(server,dict(provider='google',theme=theme,audio='off'))
    server.config.set('ui','theme',theme) if server.config.has_section('ui') else server.config.read_dict({'ui':{'theme':theme}})
    server.config.set('sentences_mode','tab_bar_position',dock)
    page.set_viewport_size(dict(width=width,height=900))
    errors=open_generated_desktop(page,world,'Haus. Baum.')
    open_card(page)
    page.evaluate('token=>window.API_TOKEN=token',TOKEN)
    select_first(page)
    before=page.evaluate(GEOMETRY)
    stored=adapter.restore_session(ZID)
    held=[]
    page.route('**/session/status?*',lambda route:route.fulfill(status=503,json=ERROR))
    page.route('**/session/retext',lambda route:held.append(route))
    page.route('**/session/export',lambda route:route.fulfill(status=200,json={'unexpected':True}))
    page.route('**/session/reword',lambda route:route.fulfill(status=503,json=ERROR))
    try:
        page.evaluate('void onUpdateClick()')
        update=page.get_by_role('status',name='Update status',exact=True)
        expect(update).to_contain_text('Quota unavailable')
        safe_message(update.inner_text())
        page.evaluate('void onRetextClick(); void onSendToAnkiClick(); void onRewordClick()')
        page.wait_for_function("document.getElementById('kw-btn-retext').disabled")
        export=page.get_by_role('status',name='Export status',exact=True)
        reword=page.get_by_role('status',name='Re-word status',exact=True)
        expect(export).to_contain_text('result unknown')
        expect(reword).to_contain_text('Re-word failed')
        expect(page).to_have_title(re.compile('Update failed.*Re-text pending.*Export needs attention.*Re-word failed$'))
        assert len(held)==1
        assert page.evaluate(GEOMETRY)==before
        page.clock.install()
        page.clock.fast_forward(4000)
        expect(page.locator('.kw-toast')).to_have_count(0)
        page.evaluate("receiveUpdate({stage:'finished',status:'success'}); WorkspaceTabs.projectActiveMetadata(); showToast('Unrelated success','success')")
        expect(page).to_have_title(re.compile('Re-text pending.*Export needs attention.*Re-word failed$'))
        for region in [update,export,reword]:
            expect(region).to_be_visible()
            for button in region.get_by_role('button').all():
                if button.is_visible():
                    button.scroll_into_view_if_needed()
                    assert_on_screen(button)
        assert page.evaluate(GEOMETRY)==before
        # Keyboard query recovery must remain query-only and preserve other owners.
        page.unroute('**/session/status?*')
        refresh=update.get_by_role('button',name='Refresh view',exact=True)
        refresh.focus()
        refresh.press('Enter')
        expect(page.locator('.kw-toast-info').last).to_contain_text('refreshed')
        expect(page).to_have_title(re.compile('Update failed.*Re-text pending.*Export needs attention.*Re-word failed$'))
        assert len(held)==1
        # Independent dismissal removes just that title label and entry.
        dismiss=export.get_by_role('button',name='Dismiss',exact=True)
        dismiss.focus()
        dismiss.press('Enter')
        expect(export).to_be_hidden()
        assert 'Export' not in page.title()
        expect(update).to_be_visible()
        expect(reword).to_be_visible()
        held.pop().fulfill(status=503,json=ERROR)
        expect(page).to_have_title(re.compile('Re-text failed.*Re-word failed$'))
        assert adapter.restore_session(ZID)==stored
        assert errors==[]
    finally:
        for route in held: route.abort('failed')
        page.close()


def test_title_restoration_priority_success_and_repeated_metadata(feedback_page):
    page,_,_,errors=feedback_page
    select_first(page)
    page.route('**/session/retext',lambda route:route.fulfill(status=503,json=ERROR))
    page.route('**/session/export',lambda route:route.fulfill(status=200,json={}))
    page.evaluate('void onRetextClick(); void onSendToAnkiClick()')
    expect(page).to_have_title(re.compile('Re-text failed.*Export needs attention'))
    page.evaluate("""() => {
        document.documentElement.setAttribute('data-workspace-identity','unknown');
        document.title='Kardenwort - Restoring view';
        WorkspaceTabs.projectActiveMetadata(); projectRewordTitle();
    }""")
    expect(page).to_have_title('Kardenwort - Restoring view')
    page.evaluate("WorkspacePresentation.project('ready'); WorkspaceTabs.switchToTab(3); WorkspaceTabs.projectActiveMetadata()")
    expect(page).to_have_title(re.compile('Re-text failed.*Export needs attention'))
    page.unroute('**/session/retext')
    page.evaluate('void onRetextClick()')
    expect(page.locator('.kw-toast-success').last).to_contain_text('Retext completed')
    expect(page).to_have_title(re.compile('Export needs attention'))
    assert 'Re-text' not in page.title()
    page.evaluate("""() => {
        window.titleChanges=0;
        new MutationObserver(records=>window.titleChanges+=records.length).observe(document.querySelector('title'),{childList:true});
        WorkspaceTabs.projectActiveMetadata(); WorkspaceTabs.projectActiveMetadata();
    }""")
    assert page.evaluate('titleChanges')==0
    assert errors==[]


@pytest.mark.parametrize('action',['save','retry-row','retry-session','preference'])
def test_actual_failure_boundary_keeps_cause_trace_and_unsaved_intent(feedback_page,action):
    page,server,adapter,errors=feedback_page
    before=adapter.restore_session(ZID)
    endpoint={'save':'session/save','retry-row':'session/retry','retry-session':'session/retry','preference':'api/v1/config'}[action]
    calls=[]
    def rejected(route):
        if route.request.method != 'POST':
            route.continue_()
            return
        calls.append(route.request.post_data_json)
        route.fulfill(status=503,json=ERROR)
    page.route('**/'+endpoint,rejected)
    if action=='save':
        cell=page.locator('#lemma-table td[data-col="WordDestination"]')
        cell.dblclick()
        editor=cell.locator('input.cell-editor')
        editor.fill('Local unsaved value')
        editor.press('Enter')
        page.locator('#kw-btn-save').click()
    elif action=='retry-row':
        page.evaluate('retryRow(0,null)')
    elif action=='retry-session':
        page.evaluate('zid=>retrySession(zid)',ZID)
    else:
        page.locator('#kw-btn-same-lemma').click()
    toast=page.locator('.kw-toast-error').last
    expect(toast).to_contain_text('Quota unavailable')
    safe_message(toast.inner_text())
    assert len(calls)==1
    assert adapter.restore_session(ZID)==before
    if action=='save':
        assert 'Local unsaved value' in page.evaluate('getDeltas()')
        expect(page.locator('#kw-btn-save')).to_be_enabled()
    if action=='preference':
        expect(page.locator('#kw-btn-same-lemma')).to_have_attribute('data-preference-state','failed')
        expect(toast).to_contain_text('not saved')
        assert page.evaluate('AppState.highlightSameLemma') is True
    assert errors==[]


def test_delete_invalid_occurrence_and_final_toast_boundary_are_safe(feedback_page):
    page,_,adapter,errors=feedback_page
    select_first(page)
    before=adapter.restore_session(ZID)

    # The existing delete target validator is exercised with real malformed DOM identity.
    page.locator('#lemma-table tr[data-row-id]').first.evaluate("el=>{el.removeAttribute('data-occurrence-targets');el.removeAttribute('data-token-order');}")
    page.locator('#kw-btn-delete').click()
    expect(page.locator('.kw-toast-error').last).to_contain_text('Delete')
    assert adapter.restore_session(ZID)==before
    page.evaluate('message=>showToast(message,"error")',BAD)
    text=page.locator('.kw-toast-error').last.inner_text()
    assert 'Quota unavailable' in text
    for forbidden in ['private.invalid','hidden-pass','hidden-token',TOKEN,'PRIVATE_SOURCE']:
        assert forbidden not in text
    assert errors==[]


@pytest.mark.parametrize('marker',['prompt','source_text','raw_body','request_body','response_body','stack','traceback'])
def test_bounded_diagnostics_discard_sensitive_suffix_and_unsafe_trace(marker):
    script="""const vm=require('vm'),fs=require('fs'),c={window:{}};
    vm.runInNewContext(fs.readFileSync('web/js/features/reword.js','utf8'),c);
    process.stdout.write(c.window.RewordOperation.error(JSON.parse(process.argv[1]),['fixture-secret']));"""
    data=dict(message='Failure https://private.invalid password=hidden fixture-secret '+marker+': PRIVATE',trace_id='token=unsafe',error_trace='PRIVATE_STACK')
    value=subprocess.run(['node','-e',script,json.dumps(data)],capture_output=True,text=True,check=True).stdout
    assert value=='Failure [endpoint] password=[redacted] [redacted]'


def test_feedback_projection_remains_small_and_pure():
    source=Path('web/js/features/action-feedback.js').read_text()
    assert not re.search(r'\b(?:fetch|document|localStorage|sessionStorage)\b',source)
    host=Path('web/js/app.js').read_text()
    for name in ['recordActionFeedback','currentActionFeedback','dismissActionFeedback','formatErrorWithTrace','readRetryResponse']:
        body=function_body(host,name)
        assert 1+len(re.findall(r'\b(?:if|for|while|case|catch)\b|&&|\|\||\?',body))<=7,name
    assert 'getBoundingClientRect' not in host.split('window.projectRewordTitle = function',1)[1].split('function projectRewordButton',1)[0]


def test_dismissed_unknown_retext_reappears_without_duplicate_request(feedback_page):
    page,_,adapter,errors=feedback_page
    calls=[]
    def lost(route):
        calls.append(route.request.post_data_json)
        route.abort('failed')
    page.route('**/session/retext',lost)
    before=adapter.restore_session(ZID)
    page.evaluate('void onRetextClick()')
    status=page.get_by_role('status',name='Re-text status',exact=True)
    expect(status).to_contain_text('unknown')
    expect(page).to_have_title(re.compile('Re-text needs attention'))
    status.get_by_role('button',name='Dismiss',exact=True).click()
    expect(status).to_be_hidden()
    assert 'Re-text' not in page.title()
    page.evaluate('void onRetextClick()')
    expect(status).to_be_visible()
    expect(page).to_have_title(re.compile('Re-text needs attention'))
    assert len(calls)==1
    assert adapter.restore_session(ZID)==before
    assert errors==[]


@pytest.mark.parametrize('action,endpoint',[
    ('onUpdateClick','session/status?*'),('onRetextClick','session/retext'),
    ('onSendToAnkiClick','session/export'),('retrySession','session/retry'),
])
def test_non_json_http_body_never_becomes_visible_diagnostic(feedback_page,action,endpoint):
    page,_,adapter,errors=feedback_page
    select_first(page)
    before=adapter.restore_session(ZID)
    page.route('**/'+endpoint,lambda route:route.fulfill(status=502,content_type='text/html',
        body='<html>PRIVATE_RAW_BODY_AND_SOURCE</html>'))
    with page.expect_response('**/'+endpoint):
        page.evaluate('name=>{void window[name]();}',action)
    expect(page.locator('.kw-toast-error,.kw-toast-warning').last).to_be_visible()
    text=page.locator('#kw-toast-container').inner_text()
    assert 'PRIVATE_RAW_BODY_AND_SOURCE' not in text
    assert 'Unexpected token' not in text
    assert adapter.restore_session(ZID)==before
    assert errors==[]


def test_long_save_reason_keeps_validated_trace_within_toast_bound(feedback_page):
    page,_,adapter,errors=feedback_page
    before=adapter.restore_session(ZID)
    page.route('**/session/save',lambda route:route.fulfill(status=503,
        json=dict(status='error',message='Reason '+('x'*5000),trace_id='available-safe-trace')))
    cell=page.locator('#lemma-table td[data-col="WordDestination"]')
    cell.dblclick()
    editor=cell.locator('input.cell-editor')
    editor.fill('Not persisted')
    editor.press('Enter')
    page.locator('#kw-btn-save').click()
    toast=page.locator('.kw-toast-error').last
    expect(toast).to_contain_text('available-safe-trace')
    assert len(toast.inner_text())<=602
    assert adapter.restore_session(ZID)==before
    assert 'Not persisted' in page.evaluate('getDeltas()')
    assert errors==[]
