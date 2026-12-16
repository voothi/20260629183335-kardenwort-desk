"""Read-only work evidence from raw stored values, before display sanitization."""
from kardenwort_translation_validation import is_stored_translation_failure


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


def coordinate(value, minimum):
    if isinstance(value, bool):
        raise ValueError('Boolean occurrence coordinate')
    number = int(str(value))
    if number < minimum:
        raise ValueError('Invalid occurrence coordinate')
    return number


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
    output = []
    lemma_col = roles.get('lemma', 'WordSource')
    for index, row in enumerate(rows):
        state = value_state(cell(row, headers, roles.get('word_translation', 'WordDestination')),
                            provenances.get(index, provenances.get(str(index), '')))
        if state == 'complete':
            continue
        sentence = cell(row, headers, roles.get('sentence_index', 'SentenceSourceIndex'))
        token = cell(row, headers, 'TokenOrder')
        if sentence is None or token is None:
            continue  # Missing identity cannot authorize mutation.
        output.append(_lemma_work_item(sentence, token, state, cell(row, headers, lemma_col)))
    return output


def sentence_states(sentences):
    return [(coordinate(record['sentence_index'], 1),
             value_state(record.get('sentence_destination'), record.get('text_provenance', '')))
            for record in sentences]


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


def project_sqlite_work(bundle):
    # Legacy root index zero cannot authorize positive occurrence recovery.
    if not bundle or any(record['sentence_index'] == 0 for record in bundle['sentences']):
        return unavailable_work()
    words = bundle['words']
    restored = dict(
        headers=['TokenOrder', 'SentenceSourceIndex', 'WordSource', 'WordDestination'],
        data_rows=[
            [word['token_order'], word['sentence_index'], word.get('lemma'), word.get('word_destination')]
            for word in words
        ],
        row_provenances={index: word.get('word_provenance', '') for index, word in enumerate(words)},
        sentences=bundle['sentences'],
        session=bundle['session'],
    )
    return project_work(restored, {})
