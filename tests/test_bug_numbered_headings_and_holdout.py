"""End-to-end contract tests for numbered heading sentence alignment and tests/holdout/ extraction."""
import re
import pytest

import kardenwort_desk as desk
from tests.controller_test_support import (
    DeterministicTranslationHandler,
    controller_lifetime,
    translation_service,
)
from tests.render_pipeline_support import configure_render_pipeline


NUMBERED_HEADINGS = [
    ('20261213162351', '3. Clean Multi-Layer Documentation (Not "The Same Eggs from the Other Side")'),
    ('20261213164242', '5. Mining conversations/ and project/: High-ROI Tiered Strategy'),
    ('20261213173232', '2. Eight High-ROI Upgrades to Adopt (Zero Heavy Dependencies)'),
    ('20261213184802', '1. Commentary: Single-Root Harness-Agnostic Monorepo, Private Brain IP, and Lean AGENTS.md'),
]

HOLDOUT_SENTENCE = (
    'Add 5-8 human-governed tests/holdout/ scenarios (protected from agent edits) '
    'alongside E2E-01..E2E-12 and < 45s E2 smoke; reuse sidecar_twins.py for '
    'deterministic E2E failover/429 journeys.'
)


def _clear_spacy_server_url(config):
    if config.has_section('services') and config.has_option('services', 'spacy_server_url'):
        config.remove_option('services', 'spacy_server_url')


@pytest.mark.parametrize('zid,heading', NUMBERED_HEADINGS)
def test_numbered_heading_progressive_and_monolithic_translation_succeeds(tmp_path, zid, heading):
    """Bug 1A: Numbered headings must stay sentence_index=1 and translate cleanly in progressive and monolithic modes."""
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator) as (_, server):
            config, paths = server.config, server.resolved_paths
            configure_render_pipeline(server)
            _clear_spacy_server_url(config)
            config.set('wordfill', 'enabled', 'false')
            config.set('storage', 'cache_ttl_seconds', '0')
            config.set('rendering', 'display_mode', 'progressive')
            config.set('triggers', 'run_text_translation', 'auto')
            config.set('triggers', 'run_lemma_base_translation', 'auto')

            # 1. Progressive extraction + background worker
            identity = desk.prepare_lookup_tsv(
                heading, 'en', 'ru', config, paths, zid,
                ttl_seconds=0, cache_key=f'{zid}-heading.en.tsv', text_mode='single',
            )
            assert identity == zid

            adapter = desk.SqliteStorageAdapter(config, paths)
            server.arbiter.storage_adapter = adapter
            sentences_before = adapter.db.get_sentences_by_session(zid)
            words_before = adapter.db.get_words_by_session(zid)
            assert [s['sentence_index'] for s in sentences_before] == [1]
            assert sentences_before[0]['sentence_source'] == heading
            assert len(words_before) > 0
            assert {w['sentence_index'] for w in words_before} == {1}

            server.arbiter.enrichment_queue._execute_progressive_task(
                zid, server.arbiter, language='en', target_lang='ru',
                text_mode='single', skip_intellifiller=True,
            )

            status_row = adapter.db.get_worker_status(zid)
            assert status_row['worker_status'] == 'finished'
            sentences_after = adapter.db.get_sentences_by_session(zid)
            assert [s['sentence_index'] for s in sentences_after] == [1]
            assert sentences_after[0]['sentence_destination'] == f'google: {heading}'
            assert sentences_after[0]['text_provenance'] == 'live:google'

            # 2. Monolithic flow on a fresh ZID
            mono_zid = f'{zid[:-2]}99'
            config.set('rendering', 'display_mode', 'monolithic')
            config.set('triggers', 'run_lemma_base_translation', 'manual')
            html = desk.run_render_flow(
                heading, 'en', mono_zid, 'single', config, paths,
                spawn_children=False, wordfill_cfg={'enabled': False},
            )
            mono_sents = adapter.db.get_sentences_by_session(mono_zid)
            assert [s['sentence_index'] for s in mono_sents] == [1]
            assert mono_sents[0]['sentence_source'] == heading
            assert mono_sents[0]['sentence_destination'] == f'google: {heading}'
            assert mono_sents[0]['sentence_destination2'] == f'google: {heading}'
            assert f'google: {heading}' in html or 'google:' in html


@pytest.mark.parametrize('text_mode,source_text,expected_sources', [
    ('multi', '123!\nHello world.', ['123!', 'Hello world.']),
    ('single', '123! Hello world.', ['123!', 'Hello world.']),
])
def test_zero_word_sentence_in_multi_sentence_persists_and_translates(
    tmp_path, text_mode, source_text, expected_sources
):
    """Bug 1B: Zero-word authoritative sentences must be persisted so translation updates succeed in both modes."""
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator) as (_, server):
            config, paths = server.config, server.resolved_paths
            configure_render_pipeline(server)
            _clear_spacy_server_url(config)
            config.set('wordfill', 'enabled', 'false')
            config.set('storage', 'cache_ttl_seconds', '0')
            config.set('sentences_mode', 'enabled', 'false')
            config.set('settings', 'anki_context_words_before', '0')
            config.set('settings', 'anki_context_words_after', '0')
            config.set('settings', 'anki_translated_context_words_before', '0')
            config.set('settings', 'anki_translated_context_words_after', '0')

            adapter = desk.SqliteStorageAdapter(config, paths)
            server.arbiter.storage_adapter = adapter

            # 1. Progressive path
            prog_zid = '20261213220001'
            config.set('rendering', 'display_mode', 'progressive')
            config.set('triggers', 'run_text_translation', 'auto')
            config.set('triggers', 'run_lemma_base_translation', 'manual')
            desk.prepare_lookup_tsv(
                source_text, 'en', 'ru', config, paths, prog_zid,
                ttl_seconds=0, cache_key=f'{prog_zid}-zero-word.en.tsv', text_mode=text_mode,
            )
            sents_before = adapter.db.get_sentences_by_session(prog_zid)
            assert [s['sentence_index'] for s in sents_before] == [1, 2]
            assert [s['sentence_source'] for s in sents_before] == expected_sources

            server.arbiter.enrichment_queue._execute_progressive_task(
                prog_zid, server.arbiter, language='en', target_lang='ru',
                text_mode=text_mode, skip_intellifiller=True,
            )
            assert adapter.db.get_worker_status(prog_zid)['worker_status'] == 'finished'
            sents_after = adapter.db.get_sentences_by_session(prog_zid)
            assert [s['sentence_index'] for s in sents_after] == [1, 2]
            assert all(s['sentence_destination'] and s['sentence_destination'].strip() for s in sents_after)

            # 2. Monolithic path
            mono_zid = '20261213220002'
            config.set('rendering', 'display_mode', 'monolithic')
            desk.run_render_flow(
                source_text, 'en', mono_zid, text_mode, config, paths,
                spawn_children=False, wordfill_cfg={'enabled': False},
            )
            mono_sents = adapter.db.get_sentences_by_session(mono_zid)
            assert [s['sentence_index'] for s in mono_sents] == [1, 2]
            assert [s['sentence_source'] for s in mono_sents] == expected_sources
            assert all(s['sentence_destination'] and s['sentence_destination'].strip() for s in mono_sents)


def test_holdout_in_slash_path_extracted_persisted_and_highlighted_in_html(tmp_path):
    """Bug 2: 'holdout' in 'tests/holdout/ scenarios' must be extracted by real en_core_web_lg and highlighted in HTML."""
    with translation_service(DeterministicTranslationHandler) as translator:
        with controller_lifetime(tmp_path, translator) as (_, server):
            config, paths = server.config, server.resolved_paths
            configure_render_pipeline(server)
            _clear_spacy_server_url(config)
            config.set('wordfill', 'enabled', 'false')
            config.set('settings', 'preserve_composite_tokens', 'true')
            config.set('rendering', 'display_mode', 'monolithic')
            config.set('triggers', 'run_text_translation', 'auto')
            config.set('triggers', 'run_lemma_base_translation', 'manual')

            zid = '20261213180128'
            html = desk.run_render_flow(
                HOLDOUT_SENTENCE, 'en', zid, 'single', config, paths,
                spawn_children=False, wordfill_cfg={'enabled': False},
            )

            adapter = desk.SqliteStorageAdapter(config, paths)
            words = adapter.db.get_words_by_session(zid)
            by_lemma = {w['lemma']: w for w in words}
            assert 'holdout' in by_lemma, f"Expected 'holdout' in SQLite words, got: {sorted(by_lemma)}"
            assert by_lemma['holdout']['inflected_form'] == 'holdout'
            assert by_lemma['holdout']['pos'] == 'n.'
            assert 'test' in by_lemma
            assert 'scenario' in by_lemma

            # Verify rendered source viewer span and vocabulary table entry for holdout
            assert 'data-lower-clean="holdout"' in html
            assert re.search(r'>holdout<', html) is not None
