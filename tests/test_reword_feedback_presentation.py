"""Visible production feedback, retained outcomes and request ownership."""
import re
import threading

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from tests.reword_contract_support import backend, provider_name, world
from tests.test_reword_desktop_persistence import open_generated_desktop
from tests.test_reword_operation_feedback import selected_word


GEOMETRY = '''() => Array.from(document.querySelectorAll(
    '#source-container .word, #lemma-table td, #kw-action-toolbar')).map(el => {
    const r=el.getBoundingClientRect(); return [r.x,r.y,r.width,r.height];
})'''


def assert_on_screen(locator):
    assert locator.evaluate('''el => {
        const r=el.getBoundingClientRect();
        const top=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
        return r.width>0 && r.height>0 && r.x>=0 && r.y>=0 &&
            r.right<=innerWidth && r.bottom<=innerHeight && top && el.contains(top);
    }''')


@pytest.mark.parametrize('theme', ['dark', 'light', 'white', 'compact'])
@pytest.mark.parametrize('dock', ['top', 'bottom', 'inline'])
@pytest.mark.parametrize('width', [1280, 420])
def test_shared_feedback_visible_dismissible_and_geometry_stable(page, world, theme, dock, width):
    page.set_viewport_size({'width': width, 'height': 900})
    world.config.add_section('ui')
    world.config.set('ui', 'theme', theme)
    world.config.set('sentences_mode', 'tab_bar_position', dock)
    errors = open_generated_desktop(page, world, 'Haus. Baum.')
    expect(page.locator('body')).to_have_class(re.compile('theme-' + theme))
    assert page.locator('#tab-bar-position').text_content() == dock
    before = page.evaluate(GEOMETRY)
    try:
        page.evaluate("window.showToast('Fixture action complete', 'success')")
        toast = page.get_by_role('button', name='Fixture action complete', exact=False)
        expect(toast).to_have_css('opacity', '1')
        assert_on_screen(toast)
        assert page.evaluate(GEOMETRY) == before
        toast.focus()
        toast.press('Enter')
        expect(toast).to_have_count(0)
        page.evaluate("window.fixtureClicks=0; window.showToast('Fixture retry', 'warning', 3000, function(){window.fixtureClicks++;})")
        retry = page.get_by_role('button', name='Fixture retry', exact=False)
        expect(retry).to_have_css('opacity', '1')
        assert_on_screen(retry)
        retry.click()
        expect(retry).to_have_count(0)
        assert page.evaluate('window.fixtureClicks') == 1
        assert page.evaluate(GEOMETRY) == before
        assert errors == []
    finally:
        page.close()


@pytest.mark.parametrize('provider_name', ['intellifiller'])
@pytest.mark.parametrize('width', [1280, 420])
def test_failure_persists_after_toast_expiry_and_card_metadata_change(page, world, selected_word, monkeypatch, width, tmp_path):
    button, errors = selected_word
    page.set_viewport_size({'width': width, 'height': 900})
    monkeypatch.setattr(desk, 'query_intellifiller_server', lambda **kwargs: {'status': 'error', 'message': 'Fixture rejected'})
    before = page.evaluate(GEOMETRY)
    page.clock.install()
    page.clock.pause_at(page.evaluate('Date.now()'))
    with page.expect_response('**/session/reword'):
        button.click()
    status = page.get_by_role('status', name='Re-word status', exact=True)
    expect(status).to_contain_text('Re-word failed')
    expect(page).to_have_title(re.compile('Re-word failed$'))
    page.clock.fast_forward(250)
    toast = page.locator('.kw-toast-error')
    expect(toast).to_have_css('opacity', '1')
    assert_on_screen(toast)
    assert_on_screen(status)
    page.screenshot(path=str(tmp_path / 'retained-feedback.png'))
    assert page.evaluate(GEOMETRY) == before
    page.clock.fast_forward(3001)
    page.clock.fast_forward(251)
    expect(page.locator('#kw-toast-container .kw-toast')).to_have_count(0)
    expect(status).to_be_visible()
    assert_on_screen(status)
    page.evaluate('WorkspaceTabs.switchToTab(3); WorkspaceTabs.projectActiveMetadata(); showToast("Unrelated information", "info")')
    expect(status).to_contain_text('Re-word failed')
    expect(page).to_have_title(re.compile('Re-word failed$'))
    status.get_by_role('button', name='Dismiss', exact=True).click()
    expect(status).to_be_hidden()
    expect(page).to_have_title(re.compile(' - Ready$'))
    assert errors == []


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_uncertain_transport_requires_explicit_dismissal_before_retry(page, world, selected_word):
    button, errors = selected_word
    requests = []
    page.route('**/session/reword', lambda route: route.abort('failed'))
    page.on('request', lambda request: requests.append(request) if '/session/reword' in request.url else None)
    before = world.snapshot()
    button.click()
    status = page.get_by_role('status', name='Re-word status', exact=True)
    expect(status).to_contain_text('server may still be processing')
    expect(page).to_have_title(re.compile('Re-word needs attention$'))
    page.evaluate('window.onRewordClick()')
    assert len(requests) == 1
    assert world.snapshot() == before
    status.get_by_role('button', name='Dismiss', exact=True).click()
    expect(status).to_be_hidden()
    button.click()
    expect(status).to_contain_text('server may still be processing')
    assert len(requests) == 2
    assert world.snapshot() == before
    assert errors == []


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_pending_card_switch_blocks_duplicate_and_preserves_origin(page, world, selected_word, monkeypatch):
    button, errors = selected_word
    entered, release = threading.Event(), threading.Event()
    calls = []
    query = world.provider.query

    def held(**kwargs):
        calls.append(kwargs['rows'])
        entered.set()
        assert release.wait(20), 'Provider gate was not released'
        return query(**kwargs)

    monkeypatch.setattr(desk, 'query_intellifiller_server', held)
    try:
        button.click()
        assert entered.wait(6)
        page.evaluate('WorkspaceTabs.switchToTab(3); WorkspaceTabs.projectActiveMetadata()')
        expect(page).to_have_title(re.compile('Rewording\\.\\.\\.$'))
        page.evaluate('window.onRewordClick(); window.onRewordClick()')
        expect(button).to_be_disabled()
        assert len(calls) == 1
    finally:
        with page.expect_response('**/session/reword'):
            release.set()
    expect(button).to_be_enabled()
    expect(page).to_have_title(re.compile(' - Ready$'))
    expect(page.locator('#lemma-table td.col-translation')).to_contain_text('tree')
    assert world.values() == {(1, 0): 'fresh-Haus', (2, 0): 'tree'}
    page.evaluate('WorkspaceTabs.switchToTab(2)')
    expect(page.locator('#lemma-table td.col-translation')).to_contain_text('fresh-Haus')
    assert len(calls) == 1
    assert errors == []


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_valid_unchanged_result_is_successful(page, world, selected_word, monkeypatch):
    button, errors = selected_word
    monkeypatch.setattr(desk, 'query_intellifiller_server', lambda rows, **kwargs: {
        'status': 'success', 'enriched_rows': [dict(row_id=row['row_id'], WordDestination='house') for row in rows]})
    with page.expect_response('**/session/reword'):
        button.click()
    expect(button).to_be_enabled()
    expect(page.locator('.kw-toast-success')).to_contain_text('Re-word completed')
    expect(page.get_by_role('status', name='Re-word status', exact=True)).to_be_hidden()
    assert world.values() == {(1, 0): 'house', (2, 0): 'tree'}
    assert errors == []


def test_late_callback_cannot_project_or_apply_into_new_session(page):
    page.goto('about:blank')
    page.add_script_tag(path='web/js/features/reword.js')
    result = page.evaluate('''async () => {
        let session='old'; const projects=[], applications=[]; let finishOld, finishNew;
        const owner=RewordOperation.create({session:()=>session,
            project:s=>projects.push([session,s.phase]), notify:()=>{}, error:String,
            apply:(response,origin)=>applications.push(origin.session)});
        const old=owner.submit({session:'old',count:1},()=>new Promise(r=>finishOld=r));
        await Promise.resolve(); session='new';
        const current=owner.submit({session:'new',count:1},()=>new Promise(r=>finishNew=r));
        await Promise.resolve(); finishOld({ok:true}); await old;
        const pending=owner.snapshot().phase;
        finishNew({ok:true}); await current;
        return {projects,applications,pending,phase:owner.snapshot().phase};
    }''')
    assert result == {'projects': [['old', 'pending'], ['new', 'pending'], ['new', 'applying'], ['new', 'succeeded']],
                      'applications': ['new'], 'pending': 'pending', 'phase': 'succeeded'}
