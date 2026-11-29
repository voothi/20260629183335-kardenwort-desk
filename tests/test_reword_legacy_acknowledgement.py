"""Legacy deltas resolve only from captured occurrence identity, after real commit."""
import pytest
from playwright.sync_api import expect

from tests.reword_contract_support import backend, provider_name, world
from tests.test_reword_operation_feedback import selected_word


@pytest.mark.parametrize('provider_name', ['intellifiller'])
def test_legacy_committed_response_uses_captured_manifest(page, world, selected_word):
    button, errors = selected_word
    def legacy_response(route):
        response = route.fetch()
        payload = response.json()
        payload['data'].pop('session_zid')
        for row in payload['data']['rows'].values():
            row.pop('sentence_idx', None)
        route.fulfill(response=response, json=payload)
    page.route('**/session/reword', legacy_response)
    button.click()
    expect(page.locator('.kw-toast-success')).to_contain_text('Re-word completed')
    expect(page.locator('#lemma-table td.col-translation')).to_contain_text('fresh-Haus')
    assert world.values() == {(1, 0): 'fresh-Haus', (2, 0): 'tree'}
    assert errors == []


@pytest.mark.parametrize('known_token,sentence,expected', [(0, 1, 'success'), (1, 1, 'unknown'),
                                                        (0, 0, 'unknown'), (0, None, 'unknown')])
def test_legacy_identity_cannot_be_guessed(page, known_token, sentence, expected):
    page.goto('about:blank')
    page.add_script_tag(path='web/js/features/reword.js')
    outcome = page.evaluate('''args => RewordOperation.response({ok:true,
        data:{status:'success',rows:{0:{trans:'fixture',token_order:0}}}}, 'fixture-session',
        {0:{token_order:args.token,sentence_idx:args.sentence}}).outcome''',
        dict(token=known_token, sentence=sentence))
    assert outcome == expected


@pytest.mark.parametrize('fields,expected', [({'pos': 'n.', 'gender': 'f'}, 'success'),
    ({'gender': ''}, 'success'), ({'status': 'success'}, 'unknown'), ({'pos': {'raw': 'invalid'}}, 'unknown')])
def test_partial_enrichment_requires_typed_produced_fields(page, fields, expected):
    page.goto('about:blank')
    page.add_script_tag(path='web/js/features/reword.js')
    outcome = page.evaluate('''fields => RewordOperation.response({ok:true, data:{status:'success',
        rows:{0:Object.assign({token_order:0,sentence_idx:1},fields)}}}, 'fixture-session').outcome''', fields)
    assert outcome == expected
