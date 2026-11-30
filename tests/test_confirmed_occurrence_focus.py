"""Confirmed occurrence focus survives a real controller/SQLite reload."""
from kardenwort_client_views import ClientViewAdapter
from tests.test_preference_commands import preference_world  # noqa: F401
from tests.test_same_lemma_toggle import _row_highlight_document
from tests.sqlite_document_support import serve_document, wait_state


def test_confirmed_second_same_lemma_occurrence_restores_exact_focus(page, tmp_path, preference_world):
    html, stored = _row_highlight_document(tmp_path, 'Er geht und ging.',
        [('geht', 'gehen', 'verb', 1), ('ging', 'gehen', 'verb', 1)])
    adapter = serve_document(page, preference_world, html, stored)
    zid = '20261117225056'
    second = page.locator('#source-container .word[data-lower-clean="ging"]')
    second.click()
    page.evaluate('flushPendingSaves()')
    focus = page.evaluate('AppState.activeTokenSelections')
    assert len(focus) == 1
    assert int(focus[0]['token_order']) == 1
    assert int(focus[0]['sentence_idx']) == 1
    words = adapter.db.get_words_by_session(zid)
    # Strict occurrence isolation confirms only the clicked occurrence (token_order=1).
    assert [(word['token_order'], word['selected']) for word in words] == [(0, 0), (1, 1)]
    client = page.url.split('kw-client=')[1]
    view = ClientViewAdapter(adapter.db).get(zid, client)
    assert view['active_tokens'] == focus
    page.reload()
    wait_state(page)
    assert page.evaluate('AppState.activeTokenSelections') == focus
    assert 'highlight-orange-active' in second.get_attribute('class')
    first = page.locator('#source-container .word[data-lower-clean="geht"]')
    assert 'highlight-orange-active' not in first.get_attribute('class')
    assert adapter.db.get_words_by_session(zid) == words
    assert ClientViewAdapter(adapter.db).get(zid, client) == view
