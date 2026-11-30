"""Exact TSV export admission through the main toolbar and both HTTP routes."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

import kardenwort_desk as desk
from tests.test_controller_integration import running_controller
from tests.test_export_button_busy_state import HEADERS, TOKEN, ZID, _configure_world, _read_exported_tsv, _seed_session
from tests.test_export_occurrence_identity import _open_session_page
from tests.test_release_boundary_contracts import post, use_backend


ALPHA = {'sentence_idx': 2, 'token_order': 0}


@pytest.fixture
def tsv_world(tmp_path, running_controller, monkeypatch):
    url, server, adapter = running_controller
    favorites = _configure_world(server, adapter, tmp_path)
    rows = _seed_session(adapter)
    use_backend(server, 'tsv')
    path = Path(server.resolved_paths['results_dir']) / f'{ZID}-export-busy-state.de.tsv'
    desk.save_tsv_rows_safely(path, [], HEADERS, rows)
    server.config.read_dict({'settings': {'send_to_anki_after_export': 'true', 'detach_import_on_send': 'false'}})
    imports = []

    def controlled_import(prepared, *args, **kwargs):
        imports.append(prepared.read_bytes())
        return True, 'Owned importer completed'

    monkeypatch.setattr(desk, 'run_synchronous_import', controlled_import)
    return url, server, path, favorites, rows, imports


def test_main_toolbar_exports_reordered_tsv_occurrence(page, tsv_world):
    url, server, path, favorites, rows, imports = tsv_world
    doc = desk.run_render_flow(
        text='Zebra.\nAlpha.', language='de', zid=ZID, text_mode='multi',
        config=server.config, resolved_paths=server.resolved_paths, tsv_path=path,
        spawn_children=False, api_token=TOKEN, server_enabled=True,
    )
    errors = _open_session_page(page, url, doc)
    row = page.locator('#lemma-table tbody tr[data-row-id="0"]')
    expect(row).to_contain_text('Alpha')
    row.click()
    with page.expect_response('**/session/export') as exported:
        page.locator('#kw-btn-export').click()
    assert exported.value.ok, exported.value.text()
    assert exported.value.request.post_data_json['target_coordinates'] == [ALPHA]
    assert [(item['WordSource'], item['SentenceSource'], item['SentenceDestination'])
            for item in _read_exported_tsv(favorites)] == [('Alpha', 'Alpha.', 'Альфа.')]
    assert imports == [next(favorites.glob('*.tsv')).read_bytes()]
    _, _, persisted = desk.load_tsv_rows(path)
    assert persisted[0] == rows[0]
    assert errors == []


@pytest.mark.parametrize('endpoint', ['/session/export', '/api/v1/export'])
@pytest.mark.parametrize('bad', [
    'missing', 'ambiguous', 'duplicate', 'contradictory', 'stale', 'incomplete',
    'unknown-manifest', 'stale-manifest', 'contradictory-manifest',
])
def test_invalid_export_has_no_effects(tsv_world, endpoint, bad):
    url, server, path, favorites, rows, imports = tsv_world
    server.config.set('settings', 'export_selection_mode', 'all')
    payload = dict(session_zid=ZID, language='de', selected_row_ids=[0])
    if bad == 'missing':
        payload['target_coordinates'] = [dict(ALPHA, sentence_idx=9)]
    elif bad == 'ambiguous':
        payload['token_orders'] = [0]
        payload['selected_row_ids'] = None
    elif bad == 'duplicate':
        desk.save_tsv_rows_safely(path, [], HEADERS, [*rows, rows[1]])
        payload['target_coordinates'] = [ALPHA]
    elif bad == 'contradictory':
        payload['target_coordinates'] = [dict(ALPHA, session_zid='20261130000000')]
    elif bad == 'stale':
        payload.update(target_coordinates=[ALPHA], fingerprint='0' * 40)
    elif bad == 'incomplete':
        payload['target_coordinates'] = [{'token_order': 0}]
    elif bad == 'stale-manifest':
        old_rows = [row.copy() for row in rows]
        old_rows[1][HEADERS.index('SentenceDestination')] = 'Older context'
        server.arbiter.sessions[ZID] = dict(language='de', headers=HEADERS, data_rows=old_rows)
    elif bad == 'contradictory-manifest':
        server.arbiter.sessions[ZID] = dict(language='de', headers=HEADERS, data_rows=rows)
        payload['token_orders'] = [7]
    before = path.read_bytes()
    status, result = post(url, endpoint, payload)
    stale = bad in ('stale', 'stale-manifest')
    assert status == (409 if stale else 400), result
    assert result['error_code'] == ('ROW_STALE' if stale else 'INVALID_PAYLOAD')
    assert path.read_bytes() == before
    assert list(favorites.iterdir()) == []
    assert imports == []


@pytest.mark.parametrize('mode,selector,expected', [
    ('selected', 'coordinates', ['Alpha']),
    ('unselected', 'coordinates', ['Zebra']),
    ('all', 'coordinates', ['Zebra', 'Alpha']),
    ('selected', 'manifest', ['Alpha']),
    ('selected', 'empty', []),
    ('unselected', 'empty', ['Zebra', 'Alpha']),
    ('selected', 'implicit', ['Alpha']),
    ('selected', 'visual', ['Alpha']),
    ('selected', 'file', ['Zebra']),
])
def test_tsv_selection_modes_and_compatibility(tsv_world, mode, selector, expected):
    url, server, path, favorites, rows, imports = tsv_world
    server.config.set('settings', 'export_selection_mode', mode)
    payload = dict(session_zid=ZID, language='de', selected_row_ids=[0])
    if selector == 'coordinates':
        payload['target_coordinates'] = [ALPHA]
    elif selector == 'empty':
        payload['selected_row_ids'] = []
    elif selector == 'implicit':
        payload.pop('selected_row_ids')
        rows[1][HEADERS.index('DeskSelected')] = '1'
        desk.save_tsv_rows_safely(path, [], HEADERS, rows)
    elif selector in ('manifest', 'visual'):
        server.arbiter.sessions[ZID] = dict(language='de', headers=HEADERS, data_rows=rows, text='Zebra.\nAlpha.')
        if selector == 'visual':
            tokens = desk.tok.build_word_list_internal('Zebra.\nAlpha.', keep_spaces=True)
            alpha = next(token['visual_idx'] for token in tokens if token['text'] == 'Alpha')
            payload['target_coordinates'] = [{'sentence_idx': 2, 'visual_idx': alpha}]
    if selector == 'file':
        result = desk.core_export(path, [0], server.config, server.resolved_paths, language='de')
        assert result['import_complete'] is True
    else:
        status, result = post(url, '/session/export', payload)
        assert status == 200, result
    if expected:
        assert [item['WordSource'] for item in _read_exported_tsv(favorites)] == expected
        assert imports == [next(favorites.glob('*.tsv')).read_bytes()]
    else:
        assert result['data']['status'] == 'skipped'
        assert list(favorites.iterdir()) == []
        assert imports == []


def test_mapped_tsv_identity_keeps_original_output_headers(tsv_world):
    url, server, path, favorites, rows, imports = tsv_world
    original_map = Path(server.resolved_paths['anki_mapping_file'])
    owned_map = path.parent / 'mapped-anki.ini'
    owned_map.write_text(original_map.read_text(encoding='utf-8').replace(
        'SentenceSourceIndex=sentence_index', 'LocalSentence=sentence_index'), encoding='utf-8')
    server.resolved_paths['anki_mapping_file'] = owned_map
    headers = ['LocalSentence' if field == 'SentenceSourceIndex' else
               'tokenorder' if field == 'TokenOrder' else field for field in HEADERS]
    desk.save_tsv_rows_safely(path, [], headers, rows)
    status, result = post(url, '/api/v1/export', dict(
        session_zid=ZID, language='de', selected_row_ids=[0], target_coordinates=[ALPHA],
    ))
    assert status == 200, result
    artifact = next(favorites.glob('*.tsv'))
    _, exported_headers, exported_rows = desk.load_tsv_rows(artifact)
    assert exported_headers == headers
    assert exported_rows == [[*rows[1][:7], '1', '0']]
    assert imports == [artifact.read_bytes()]
