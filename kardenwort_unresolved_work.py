"""Read-only work evidence from raw stored values, before display sanitization."""
import re

from kardenwort_translation_validation import is_stored_translation_failure


COVERAGE_VERSION = 1
MAX_COVERAGE_SENTENCES = 512
MAX_COVERAGE_LEMMAS = 4096
MAX_COORD_INT = 2_147_483_647
MAX_REVISION_INT = (1 << 53) - 1
WORK_STATES = frozenset({'complete', 'pending', 'missing', 'failed', 'unknown'})
BUCKET_ORDER = ('failed', 'missing', 'unknown')
BUCKET_KEYS = frozenset(BUCKET_ORDER)
_CANONICAL_UINT_RE = re.compile(r'^(?:0|[1-9][0-9]*)$')


def value_state(value, provenance=''):
    if is_stored_translation_failure(value):
        return 'failed'
    if value is None:
        return 'missing'
    if str(value).strip() or provenance:
        return 'complete'
    return 'unknown'


def committed_sentence_record(records, index):
    record = next((item for item in records if item['sentence_index'] == index), None)
    if record is None:
        return None
    state = value_state(record.get('sentence_destination'), record.get('text_provenance', ''))
    return record if state == 'complete' else None


def coordinate(value, minimum, maximum=MAX_COORD_INT):
    if type(value) is int:
        number = value
    elif type(value) is str and _CANONICAL_UINT_RE.fullmatch(value) is not None:
        number = int(value)
    else:
        raise ValueError('Invalid occurrence coordinate')
    if number < minimum or number > maximum:
        raise ValueError('Invalid occurrence coordinate')
    return number


def _lemma_identity_key(item):
    raw_lemma = item.get('target_lemma')
    norm = raw_lemma.strip().lower() if isinstance(raw_lemma, str) else ''
    return (int(item['sentence_idx']), int(item['token_order']), norm)


def _assert_unique_sentence_states(states):
    seen = set()
    for index, _state in states:
        if index in seen:
            raise ValueError('Duplicate sentence coordinate')
        seen.add(index)


def _assert_no_blank_lemma_collision(coord_lemmas):
    for lemmas in coord_lemmas.values():
        if len(lemmas) > 1 and '' in lemmas:
            raise ValueError('Ambiguous blank target_lemma sharing occurrence coordinate')


def _assert_unique_lemma_items(items):
    seen = set()
    coord_lemmas = {}
    for item in items:
        key = _lemma_identity_key(item)
        if key in seen:
            raise ValueError('Duplicate occurrence identity')
        seen.add(key)
        coord_lemmas.setdefault((key[0], key[1]), set()).add(key[2])
    _assert_no_blank_lemma_collision(coord_lemmas)


def cell(row, headers, column):
    if column not in headers:
        return None
    index = headers.index(column)
    return row[index] if index < len(row) else None


def tsv_sentence_records(headers, rows, roles):
    """Read exact sentence groups from legacy storage without cache inference."""
    if roles.get('sentence_destination', 'SentenceDestination') not in headers:
        return []
    values = {}
    for row in rows:
        index = coordinate(cell(row, headers, roles.get('sentence_index', 'SentenceSourceIndex')), 1)
        value = cell(row, headers, roles.get('sentence_destination', 'SentenceDestination'))
        if value is None:
            raise ValueError('Stored sentence destination is unavailable')
        if index in values and values[index] != value:
            raise ValueError('Conflicting stored sentence destinations')
        values[index] = value
    return [dict(sentence_index=index, sentence_destination=value) for index, value in sorted(values.items())]


def tsv_sentence_projection(headers, rows, roles):
    records = tsv_sentence_records(headers, rows, roles)
    if not records:
        return {}  # Unavailable evidence must not assert an empty committed translation.
    return dict(sentences=records,
                sentence_translation='\n'.join(item['sentence_destination'] for item in records))


def _lemma_work_item(sentence, token, state, lemma):
    item = dict(sentence_idx=coordinate(sentence, 1),
                token_order=coordinate(token, 0), state=state)
    clean_lemma = str(lemma).strip() if lemma is not None else ''
    if clean_lemma:
        item['target_lemma'] = clean_lemma
    return item


def lemma_work(headers, rows, roles, provenances):
    all_items = []
    lemma_col = roles.get('lemma', 'WordSource')
    for index, row in enumerate(rows):
        sentence = cell(row, headers, roles.get('sentence_index', 'SentenceSourceIndex'))
        token = cell(row, headers, 'TokenOrder')
        if sentence is None or token is None:
            continue  # Missing identity cannot authorize mutation.
        prov = provenances.get(index, provenances.get(str(index), ''))
        state = value_state(cell(row, headers, roles.get('word_translation', 'WordDestination')), prov)
        all_items.append(_lemma_work_item(sentence, token, state, cell(row, headers, lemma_col)))
    _assert_unique_lemma_items(all_items)
    return [item for item in all_items if item['state'] != 'complete']


def sentence_states(sentences):
    states = [
        (
            coordinate(record['sentence_index'], 1),
            value_state(record.get('sentence_destination'), record.get('text_provenance', '')),
        )
        for record in sentences
    ]
    _assert_unique_sentence_states(states)
    return states


def _unresolved_buckets(states):
    buckets = {}
    for state in ('failed', 'missing', 'unknown'):
        indices = [index for index, actual in states if actual == state]
        if indices:
            buckets[state] = indices
    return buckets


def text_work(sentences):
    states = sentence_states(sentences)
    if not states:
        return dict(state='unknown', sentence_indices=[])
    buckets = _unresolved_buckets(states)
    if not buckets:
        return dict(state='complete', sentence_indices=[])
    primary = next(iter(buckets))
    if len(buckets) == 1:
        return dict(state=primary, sentence_indices=buckets[primary])
    indices = sorted(index for group in buckets.values() for index in group)
    return dict(state=primary, sentence_indices=indices, buckets=buckets)


def stored_work(restored, roles):
    headers = restored.get('headers') or []
    rows = restored.get('data_rows') or []
    text = text_work(restored.get('sentences') or [])
    lemmas = lemma_work(headers, rows, roles, restored.get('row_provenances') or {})
    return dict(text=text, lemmas=lemmas)


def project_work(restored, roles):
    result = stored_work(restored, roles)
    worker = (restored.get('session') or {}).get('worker_status')
    if worker in ('queued', 'running'):
        return dict(text=dict(state='pending', sentence_indices=[]),
                    lemmas=[dict(item, state='pending') for item in result['lemmas']])
    return result


def unavailable_work():
    return dict(text=dict(state='unknown', sentence_indices=[]), lemmas=[])


def unavailable_coverage():
    return dict(version=COVERAGE_VERSION, available=False, truncated=False, sentences=[], lemmas=[])


def _bounded_items(items, limit):
    if len(items) > limit:
        return items[:limit], True
    return items, False


def _sentence_coverage_items(sentences, pending):
    return [
        dict(sentence_index=index, state='pending' if pending else state)
        for index, state in sentence_states(sentences)
    ]


def _lemma_coverage_item(row, headers, roles, index, provenances, pending):
    sentence = cell(row, headers, roles.get('sentence_index', 'SentenceSourceIndex'))
    token = cell(row, headers, 'TokenOrder')
    if sentence is None or token is None:
        return None
    prov = provenances.get(index, provenances.get(str(index), ''))
    state = value_state(cell(row, headers, roles.get('word_translation', 'WordDestination')), prov)
    lemma = cell(row, headers, roles.get('lemma', 'WordSource'))
    return _lemma_work_item(sentence, token, 'pending' if pending else state, lemma)


def lemma_coverage(headers, rows, roles, provenances, pending):
    items = []
    for index, row in enumerate(rows):
        item = _lemma_coverage_item(row, headers, roles, index, provenances, pending)
        if item is not None:
            items.append(item)
    _assert_unique_lemma_items(items)
    return items


def project_work_coverage(restored, roles):
    headers = restored.get('headers') or []
    rows = restored.get('data_rows') or []
    worker = (restored.get('session') or {}).get('worker_status')
    pending = worker in ('queued', 'running')
    raw_sentences = _sentence_coverage_items(restored.get('sentences') or [], pending)
    raw_lemmas = lemma_coverage(headers, rows, roles, restored.get('row_provenances') or {}, pending)
    sentences, sent_trunc = _bounded_items(raw_sentences, MAX_COVERAGE_SENTENCES)
    lemmas, lem_trunc = _bounded_items(raw_lemmas, MAX_COVERAGE_LEMMAS)
    return dict(
        version=COVERAGE_VERSION,
        available=True,
        truncated=sent_trunc or lem_trunc,
        sentences=sentences,
        lemmas=lemmas,
    )


def _sqlite_bundle_to_restored(bundle):
    words = bundle['words']
    return dict(
        headers=['TokenOrder', 'SentenceSourceIndex', 'WordSource', 'WordDestination'],
        data_rows=[
            [word['token_order'], word['sentence_index'], word.get('lemma'), word.get('word_destination')]
            for word in words
        ],
        row_provenances={index: word.get('word_provenance', '') for index, word in enumerate(words)},
        sentences=bundle['sentences'],
        session=bundle['session'],
    )


def project_sqlite_work(bundle):
    # Legacy root index zero cannot authorize positive occurrence recovery.
    if not bundle or any(record['sentence_index'] == 0 for record in bundle['sentences']):
        return unavailable_work()
    return project_work(_sqlite_bundle_to_restored(bundle), {})


def project_sqlite_work_coverage(bundle):
    if not bundle or any(record['sentence_index'] == 0 for record in bundle['sentences']):
        return unavailable_coverage()
    return project_work_coverage(_sqlite_bundle_to_restored(bundle), {})


def _unique_index_list(raw_list, minimum):
    if not isinstance(raw_list, list):
        raise ValueError('Invalid recovery sentence index list')
    seen = set()
    parsed = []
    for raw in raw_list:
        idx = coordinate(raw, minimum)
        if idx in seen:
            raise ValueError('Duplicate recovery sentence index')
        seen.add(idx)
        parsed.append(idx)
    return parsed


def _validate_single_bucket(key, raw_values, seen_indices):
    if key not in BUCKET_KEYS:
        raise ValueError('Malformed unresolved work bucket key')
    indices = _unique_index_list(raw_values, 1)
    if not indices:
        raise ValueError('Empty unresolved work bucket')
    for idx in indices:
        if idx in seen_indices:
            raise ValueError('Duplicate index across unresolved work buckets')
        seen_indices[idx] = key


def _expected_primary_bucket(raw_buckets):
    for key in BUCKET_ORDER:
        if key in raw_buckets:
            return key
    return None


def _check_bucket_union(text, sent_indices, raw_buckets, seen_indices):
    if sorted(seen_indices) != sorted(sent_indices):
        raise ValueError('Unresolved work buckets disagree with sentence_indices')
    if text['state'] in BUCKET_KEYS and text['state'] != _expected_primary_bucket(raw_buckets):
        raise ValueError('Unresolved work state violates bucket precedence')


def _validate_work_buckets(text, sent_indices):
    if 'buckets' not in text:
        return {}
    raw_buckets = text['buckets']
    if text['state'] in ('complete', 'pending') or not isinstance(raw_buckets, dict) or not raw_buckets:
        raise ValueError('Malformed unresolved work buckets')
    seen_indices = {}
    for key, values in raw_buckets.items():
        _validate_single_bucket(key, values, seen_indices)
    _check_bucket_union(text, sent_indices, raw_buckets, seen_indices)
    return seen_indices


def _validate_work_text_envelope(text):
    if not isinstance(text, dict) or text.get('state') not in WORK_STATES:
        raise ValueError('Invalid unresolved text evidence')
    indices = _unique_index_list(text.get('sentence_indices'), 1)
    state = text['state']
    if state == 'complete' and indices:
        raise ValueError('Complete text evidence cannot list unresolved sentences')
    if state in ('missing', 'failed') and not indices:
        raise ValueError('Missing recovery sentence identity')
    bucket_map = _validate_work_buckets(text, indices)
    return state, indices, bucket_map


def _validate_lemma_entry(item):
    if not isinstance(item, dict) or item.get('state') not in WORK_STATES:
        raise ValueError('Invalid lemma work evidence')
    raw_lemma = item.get('target_lemma')
    if raw_lemma is not None and not isinstance(raw_lemma, str):
        raise ValueError('Invalid target_lemma type')
    norm = raw_lemma.strip().lower() if isinstance(raw_lemma, str) else ''
    s_idx = coordinate(item.get('sentence_idx'), 1)
    t_ord = coordinate(item.get('token_order'), 0)
    return (s_idx, t_ord, norm), item['state']


def _validate_unique_lemma_list(raw_lemmas):
    if not isinstance(raw_lemmas, list):
        raise ValueError('Invalid lemma evidence list')
    by_key = {}
    coord_lemmas = {}
    for item in raw_lemmas:
        key, state = _validate_lemma_entry(item)
        if key in by_key:
            raise ValueError('Duplicate lemma identity')
        by_key[key] = state
        coord_lemmas.setdefault((key[0], key[1]), set()).add(key[2])
    _assert_no_blank_lemma_collision(coord_lemmas)
    return by_key


def _validate_coverage_revision(cov, min_revision):
    if 'revision' not in cov:
        if min_revision is not None:
            raise ValueError('Missing required coverage revision')
        return None
    rev = coordinate(cov['revision'], 0, MAX_REVISION_INT)
    if min_revision is not None and rev < coordinate(min_revision, 0, MAX_REVISION_INT):
        raise ValueError('Stale coverage revision')
    return rev


def _assert_coverage_flags_and_origin(cov, session_zid):
    if type(cov.get('available')) is not bool or type(cov.get('truncated')) is not bool:
        raise ValueError('Malformed work_coverage flags')
    if session_zid is not None and cov.get('session_zid') != session_zid:
        raise ValueError('Coverage session origin mismatch')


def _validate_coverage_header(cov, session_zid, min_revision):
    if not isinstance(cov, dict) or type(cov.get('version')) is not int:
        raise ValueError('Malformed work_coverage envelope')
    if cov['version'] != COVERAGE_VERSION:
        raise ValueError('Incompatible work_coverage version')
    _assert_coverage_flags_and_origin(cov, session_zid)
    return _validate_coverage_revision(cov, min_revision)


def _validate_coverage_sentences(raw_sentences):
    if not isinstance(raw_sentences, list):
        raise ValueError('Malformed work_coverage sentences')
    by_idx = {}
    for item in raw_sentences:
        if not isinstance(item, dict) or item.get('state') not in WORK_STATES:
            raise ValueError('Malformed work_coverage sentence entry')
        s_idx = coordinate(item.get('sentence_index'), 1)
        if s_idx in by_idx:
            raise ValueError('Duplicate work_coverage sentence entry')
        by_idx[s_idx] = item['state']
    return by_idx


def _expected_work_sent_state(s_idx, text_state, sent_indices, bucket_map):
    if s_idx in bucket_map:
        return bucket_map[s_idx]
    if s_idx in sent_indices:
        return text_state
    if not sent_indices and text_state == 'pending':
        return 'pending'
    return 'complete'


def _check_single_sentence_agreement(text_info, s_idx, cov_state):
    text_state, sent_indices, bucket_map = text_info
    expected = _expected_work_sent_state(s_idx, text_state, sent_indices, bucket_map)
    if expected != cov_state:
        raise ValueError('Coverage disagrees with unresolved text buckets')


def _has_missing_sent_coverage(sent_indices, cov_sents, truncated):
    if truncated:
        return False
    return any(idx not in cov_sents for idx in sent_indices)


def _has_unknown_nonempty_cov(text_state, sent_indices, cov_sents):
    return text_state == 'unknown' and not sent_indices and bool(cov_sents)


def _has_complete_empty_cov(text_state, cov_sents, truncated):
    return text_state == 'complete' and not truncated and not cov_sents


def _assert_sentence_cross_consistency(text_info, cov_sents, truncated):
    text_state, sent_indices, _bucket_map = text_info
    if _has_unknown_nonempty_cov(text_state, sent_indices, cov_sents):
        raise ValueError('Unknown text state without indices contradicts non-empty coverage')
    if _has_complete_empty_cov(text_state, cov_sents, truncated):
        raise ValueError('Complete text state contradicts empty non-truncated coverage')
    for s_idx, cov_state in cov_sents.items():
        _check_single_sentence_agreement(text_info, s_idx, cov_state)
    if _has_missing_sent_coverage(sent_indices, cov_sents, truncated):
        raise ValueError('Unresolved sentence missing from coverage')


def _check_work_lemma_in_coverage(key, w_state, cov_lemmas, truncated):
    if key in cov_lemmas and cov_lemmas[key] != w_state:
        raise ValueError('Coverage disagrees with unresolved lemma state')
    if not truncated and key not in cov_lemmas:
        raise ValueError('Unresolved lemma missing from coverage')


def _assert_cross_blank_lemma_collision(work_lemmas, cov_lemmas):
    coord_lemmas = {}
    for s_idx, t_ord, norm in work_lemmas:
        coord_lemmas.setdefault((s_idx, t_ord), set()).add(norm)
    for s_idx, t_ord, norm in cov_lemmas:
        coord_lemmas.setdefault((s_idx, t_ord), set()).add(norm)
    _assert_no_blank_lemma_collision(coord_lemmas)


def _cov_lemma_matches_work(key, c_state, work_lemmas, session_pending):
    if c_state == 'complete':
        return True
    if session_pending and c_state == 'pending' and key not in work_lemmas:
        return True
    return work_lemmas.get(key) == c_state


def _assert_lemma_cross_consistency(work_lemmas, cov_lemmas, truncated, *, session_pending=False):
    _assert_cross_blank_lemma_collision(work_lemmas, cov_lemmas)
    for key, w_state in work_lemmas.items():
        _check_work_lemma_in_coverage(key, w_state, cov_lemmas, truncated)
    for key, c_state in cov_lemmas.items():
        if not _cov_lemma_matches_work(key, c_state, work_lemmas, session_pending):
            raise ValueError('Non-complete coverage lemma contradicts unresolved_work')


def validate_work_envelope(unresolved_work, work_coverage=None, *, session_zid=None, min_revision=None):
    """Validate unresolved_work and optional work_coverage in one strict typed pass."""
    if not isinstance(unresolved_work, dict):
        raise ValueError('Malformed unresolved_work envelope')
    text_info = _validate_work_text_envelope(unresolved_work.get('text'))
    work_lemmas = _validate_unique_lemma_list(unresolved_work.get('lemmas'))
    if work_coverage is None:
        return dict(sentences_by_idx={}, lemmas_by_key=work_lemmas, revision=None)
    rev = _validate_coverage_header(work_coverage, session_zid, min_revision)
    if not work_coverage['available']:
        return dict(sentences_by_idx={}, lemmas_by_key=work_lemmas, revision=rev)
    cov_sents = _validate_coverage_sentences(work_coverage.get('sentences'))
    cov_lemmas = _validate_unique_lemma_list(work_coverage.get('lemmas'))
    _assert_sentence_cross_consistency(text_info, cov_sents, work_coverage['truncated'])
    session_pending = text_info[0] == 'pending' and not text_info[1]
    _assert_lemma_cross_consistency(
        work_lemmas, cov_lemmas, work_coverage['truncated'], session_pending=session_pending
    )
    return dict(sentences_by_idx=cov_sents, lemmas_by_key=cov_lemmas, revision=rev)
