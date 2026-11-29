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


def lemma_work(headers, rows, roles, provenances):
    output = []
    for index, row in enumerate(rows):
        state = value_state(cell(row, headers, roles.get('word_translation', 'WordDestination')),
                            provenances.get(index, provenances.get(str(index), '')))
        if state == 'complete':
            continue
        sentence = cell(row, headers, roles.get('sentence_index', 'SentenceSourceIndex'))
        token = cell(row, headers, 'TokenOrder')
        if sentence is None or token is None:
            continue  # Missing identity cannot authorize mutation.
        output.append(dict(sentence_idx=coordinate(sentence, 1),
                           token_order=coordinate(token, 0), state=state))
    return output


def sentence_states(sentences):
    return [(coordinate(record['sentence_index'], 1),
             value_state(record.get('sentence_destination'), record.get('text_provenance', '')))
            for record in sentences]


def text_work(sentences):
    states = sentence_states(sentences)
    if not states:
        return dict(state='unknown', sentence_indices=[])
    for state in ('failed', 'missing', 'unknown'):
        indices = [index for index, actual in states if actual == state]
        if indices:
            return dict(state=state, sentence_indices=indices)
    return dict(state='complete', sentence_indices=[])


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


def project_sqlite_work(bundle):
    words = bundle['words']
    restored = dict(headers=['TokenOrder', 'SentenceSourceIndex', 'WordDestination'],
        data_rows=[[word['token_order'], word['sentence_index'], word.get('word_destination')] for word in words],
        row_provenances={index: word.get('word_provenance', '') for index, word in enumerate(words)},
        sentences=bundle['sentences'], session=bundle['session'])
    return project_work(restored, {})
