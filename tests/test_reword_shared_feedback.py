"""Shared action feedback stays visible through actual controller actions."""
import pytest
from playwright.sync_api import expect

from tests.controller_test_support import controller_world, DeterministicTranslationHandler
from tests.test_daily_control_persistence import daily_page
from tests.test_reliability_action_matrix import flush
from tests.test_reword_feedback_presentation import GEOMETRY, assert_on_screen
from tests.reword_contract_support import ZID


@pytest.mark.parametrize('action', ['save', 'retext', 'export', 'retry'])
def test_other_toolbar_feedback_has_visible_opacity_without_reflow(daily_page, action, monkeypatch):
    page, server, adapter = daily_page
    flush(page)
    if action in ('save', 'retry'):
        cell = page.locator('#lemma-table td[data-col="WordDestination"]')
        cell.dblclick()
        editor = cell.locator('input.cell-editor')
        editor.fill('owned edit' if action == 'save' else '')
        editor.press('Enter')
    if action == 'retry':
        with page.expect_response('**/session/save'):
            page.locator('#kw-btn-save').click()
        flush(page)
        def unavailable(handler, provider, text, source, target):
            raise RuntimeError('Owned feedback engine failure')
        monkeypatch.setattr(DeterministicTranslationHandler, 'translate', unavailable)
    if action == 'export':
        destination = server.resolved_paths['base_dir'] / 'feedback-favorites'
        server.resolved_paths['favorites_output_dir'] = destination
        server.config.read_dict({'settings': {'save_to_favorites_on_export': 'true',
            'send_to_anki_after_export': 'false', 'favorites_output_dir': str(destination),
            'export_selection_mode': 'selected'}})
        page.locator('#source-container .word:visible').first.click()
        flush(page)
    geometry = page.evaluate(GEOMETRY)
    if action == 'retry':
        with page.expect_response('**/session/retry'):
            page.evaluate('zid => retrySession(zid)', ZID)
        toast = page.locator('.kw-toast-error').filter(has_text='Retry failed').last
    else:
        with page.expect_response('**/session/' + action):
            page.locator('#kw-btn-' + action).click()
        toast = page.locator('.kw-toast-success').last
    expect(toast).to_have_css('opacity', '1')
    assert_on_screen(toast)
    assert page.evaluate(GEOMETRY) == geometry
    toast.click()
    expect(toast).to_have_count(0)
