"""Pure Re-word identity resolution; visual positions never become write keys."""
from dataclasses import dataclass

from kardenwort_bundle_contracts import (
    BundleContractError,
    normalize_lemma_key,
    parse_word_id_aliases,
)
from kardenwort_translation_validation import is_unfinished_translation


class InvalidRewordTarget(ValueError):
    """Malformed or contradictory request, translated at the application boundary."""


class StaleRewordTarget(InvalidRewordTarget):
    """Well-formed occurrence target whose authoritative owner changed or disappeared."""


@dataclass(frozen=True)
class RewordSelection:
    keys: tuple
    rows: tuple
    visuals: tuple
    visual_keys: tuple = ()
    word_ids: tuple = ()


@dataclass(frozen=True)
class ProviderResult:
    success: bool
    fields: dict

    def __bool__(self):
        return self.success


def index_value(value, minimum=0):
    text = str(value).strip()
    if isinstance(value, bool) or not text.isascii() or not text.isdigit():
        raise InvalidRewordTarget(f'Invalid coordinate: {value!r}')
    number = int(text)
    if number < minimum:
        raise InvalidRewordTarget(f'Coordinate below {minimum}: {number}')
    return number


def descriptors(value):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise InvalidRewordTarget('Re-word targets must be a list of descriptors')
    kinds = {descriptor_kind(item) for item in value}
    if len(kinds) > 1:
        raise InvalidRewordTarget('Mixed visual and persistence descriptor formats')
    return value


def validate_session_targets(session_zid, targets):
    for target in descriptors(targets):
        if 'session_zid' in target and target['session_zid'] != session_zid:
            raise InvalidRewordTarget('Occurrence belongs to a different session')


def _norm_target_lemma(item):
    raw = item.get('target_lemma') if item.get('target_lemma') is not None else item.get('lemma')
    if raw is None:
        return None
    clean = normalize_lemma_key(raw)
    return clean or None


def _key_descriptor(key, session_zid=None, word_id=None):
    item = dict(sentence_idx=key[0], token_order=key[1])
    if len(key) > 2:
        item['target_lemma'] = key[2]
    if session_zid is not None:
        item['session_zid'] = session_zid
    if word_id is not None:
        item['word_id'] = word_id
    return item


def _validated_occurrence_lemma(pair):
    lemma = normalize_lemma_key(pair[2] or '')
    if not lemma:
        raise InvalidRewordTarget('Malformed SQLite occurrence identity')
    return lemma


def _validated_occurrence_pair(occurrence_keys, index):
    row_index = index_value(index, 0)
    if not isinstance(occurrence_keys, (list, tuple)) or row_index >= len(occurrence_keys):
        raise InvalidRewordTarget('Missing SQLite occurrence identity')
    pair = occurrence_keys[row_index]
    if not isinstance(pair, (tuple, list)) or len(pair) not in (2, 3):
        raise InvalidRewordTarget('Malformed SQLite occurrence identity')
    sentence_idx, token_order = index_value(pair[0], 1), index_value(pair[1], 0)
    if len(pair) == 3:
        return (sentence_idx, token_order, _validated_occurrence_lemma(pair))
    return (sentence_idx, token_order)


def occurrence_target_descriptors(session_zid, occurrence_keys, selected_rows):
    """Validate exact, unique SQLite occurrence keys and adapt sentence_index -> sentence_idx once."""
    if not isinstance(session_zid, str) or not session_zid.strip():
        raise InvalidRewordTarget('Missing session_zid for SQLite occurrence targeting')
    keys = [_validated_occurrence_pair(occurrence_keys, index) for index in selected_rows]
    if len(set(keys)) != len(keys):
        raise InvalidRewordTarget('Duplicate SQLite occurrence target coordinate')
    return [_key_descriptor(key, session_zid=session_zid) for key in keys]


def descriptor_kind(item):
    if 'token_order' in item:
        index_value(item.get('sentence_idx'), 1)
        index_value(item['token_order'])
        return 'occurrence'
    if 'visual_idx' in item:
        index_value(item['visual_idx'])
        if 'sentence_idx' in item:
            index_value(item['sentence_idx'], 1)
        return 'visual'
    raise InvalidRewordTarget('Incomplete Re-word occurrence descriptor')


def manifest_columns(rows, headers, sentence_field):
    token_field = 'TokenOrder' if 'TokenOrder' in headers else 'token_order'
    if sentence_field not in headers or token_field not in headers:
        raise InvalidRewordTarget('Missing occurrence manifest columns')
    sent_col, token_col = headers.index(sentence_field), headers.index(token_field)
    if any(len(row) <= max(sent_col, token_col) for row in rows):
        raise InvalidRewordTarget('Incomplete occurrence manifest row')
    return sent_col, token_col


def restored_manifest_rows(restored):
    headers, rows = list(restored.get('headers', [])), restored.get('data_rows', [])
    if 'TokenOrder' in headers or 'token_order' in headers or 'words' not in restored:
        return headers, rows
    words = restored['words']
    if len(words) != len(rows):
        raise InvalidRewordTarget('Restored word manifest does not match its rows')
    return (
        [*headers, 'TokenOrder'],
        [list(row) + [str(index_value(word['token_order']))] for row, word in zip(rows, words)],
    )


def _lemma_column(headers, lemma_field=None):
    candidates = (lemma_field, 'WordSource', 'lemma') if lemma_field else ('WordSource', 'lemma')
    return next((headers.index(name) for name in candidates if name in headers), -1)


def _pair_counts(pairs):
    counts = {}
    for pair in pairs:
        counts[pair] = counts.get(pair, 0) + 1
    return counts


def _row_lemma_key(row, lemma_col):
    if lemma_col < 0 or len(row) <= lemma_col:
        raise InvalidRewordTarget('Duplicate occurrence identity in manifest')
    lemma = normalize_lemma_key(row[lemma_col])
    if not lemma:
        raise InvalidRewordTarget('Duplicate occurrence identity in manifest')
    return lemma


def _quotation_column(headers, quotation_field=None):
    candidates = (quotation_field, 'Quotation', 'quotation') if quotation_field else ('Quotation', 'quotation')
    return next((headers.index(name) for name in candidates if name in headers), -1)


def _row_quotation(row, quot_col):
    if len(row) <= quot_col:
        raise InvalidRewordTarget('Duplicate occurrence identity in manifest')
    quot = str(row[quot_col]).strip().lower()
    if not quot:
        raise InvalidRewordTarget('Duplicate occurrence identity in manifest')
    return quot


def _check_shared_quotations(rows, pairs, counts, quot_col):
    if quot_col < 0:
        return
    seen = {}
    for row, pair in zip(rows, pairs):
        if counts[pair] <= 1:
            continue
        quot = _row_quotation(row, quot_col)
        if seen.setdefault(pair, quot) != quot:
            raise InvalidRewordTarget('Duplicate occurrence identity in manifest')


def _disambiguated_row_keys(rows, headers, pairs, lemma_field=None):
    counts = _pair_counts(pairs)
    if len(counts) == len(pairs):
        return pairs
    _check_shared_quotations(rows, pairs, counts, _quotation_column(headers))
    lemma_col = _lemma_column(headers, lemma_field)
    keys = [
        (*pair, _row_lemma_key(row, lemma_col)) if counts[pair] > 1 else pair
        for row, pair in zip(rows, pairs)
    ]
    if len(set(keys)) != len(keys):
        raise InvalidRewordTarget('Duplicate occurrence identity in manifest')
    return keys


def row_keys(rows, headers, sentence_field='SentenceSourceIndex', min_sentence=1, lemma_field=None):
    sent_col, token_col = manifest_columns(rows, headers, sentence_field)
    pairs = [(index_value(row[sent_col], min_sentence), index_value(row[token_col])) for row in rows]
    return _disambiguated_row_keys(rows, headers, pairs, lemma_field=lemma_field)


def list_indices(values, size):
    if values is None:
        return None
    if not isinstance(values, list):
        raise InvalidRewordTarget('Selected rows must be a list')
    indices = tuple(dict.fromkeys(index_value(value) for value in values))
    if any(index >= size for index in indices):
        raise InvalidRewordTarget('Selected row absent from the rendered manifest')
    return indices


def coordinate_list(values, label):
    if values is None:
        return None
    if not isinstance(values, list):
        raise InvalidRewordTarget(label + ' must be a list')
    return tuple(dict.fromkeys(index_value(value) for value in values))


def validate_token_matches(keys, orders, matches, selected):
    if {keys[index][1] for index in matches} != orders:
        raise InvalidRewordTarget('Token selector contradicts the rendered rows')
    if selected is None and len(matches) != len(orders):
        raise InvalidRewordTarget('Ambiguous token order across sentences')
    if selected is not None and set(matches) != set(selected):
        raise InvalidRewordTarget('Token selector omits a selected row')


def token_indices(keys, tokens, selected):
    orders = coordinate_list(tokens, 'Token orders')
    if not orders:
        return selected
    candidates = range(len(keys)) if selected is None else selected
    matches = tuple(index for index in candidates if keys[index][1] in orders)
    validate_token_matches(keys, set(orders), matches, selected)
    return matches


def unique_visual(visual, manifest, allowed=None):
    matches = set(manifest.get(visual, ()))
    if allowed is not None:
        matches.intersection_update(allowed)
    if len(matches) != 1:
        raise ValueError(f'Coordinate alignment violation: target visual indices [{visual}] '
                         f'resolve to {len(matches)} occurrences')
    return next(iter(matches))


def request_visuals(targets, visual_indices):
    embedded = tuple(dict.fromkeys(index_value(item['visual_idx']) for item in targets if 'visual_idx' in item))
    explicit = coordinate_list(visual_indices, 'Visual indices')
    if embedded and explicit:
        agree(embedded, explicit)
    return explicit or embedded


def _visual_sentence_constraints(targets):
    constraints = {}
    for item in targets:
        if 'visual_idx' not in item or 'sentence_idx' not in item:
            continue
        visual = index_value(item['visual_idx'])
        sentence = index_value(item['sentence_idx'], 1)
        if visual in constraints and constraints[visual] != sentence:
            raise InvalidRewordTarget('Contradictory Re-word visual sentence_idx')
        constraints[visual] = sentence
    return constraints


def _check_visual_sentences(keys, indices, visuals, constraints):
    for index, visual in zip(indices, visuals):
        expected = constraints.get(visual)
        if expected is not None and keys[index][0] != expected:
            raise InvalidRewordTarget(
                f'Visual target {visual} resolves to sentence {keys[index][0]}, not {expected}'
            )


def _manifest_lemmas(rows, headers, lemma_field=None):
    lemma_col = _lemma_column(headers, lemma_field)
    if lemma_col < 0:
        return None
    return tuple(
        normalize_lemma_key(row[lemma_col]) if len(row) > lemma_col and row[lemma_col] is not None else ''
        for row in rows
    )


def _extract_target_word_id(item):
    try:
        return parse_word_id_aliases(item)
    except BundleContractError as exc:
        raise InvalidRewordTarget(exc.message) from exc


def _build_word_id_index(row_word_ids, expected_len):
    if row_word_ids is None:
        return None
    if len(row_word_ids) != expected_len:
        raise InvalidRewordTarget('Authoritative word_id manifest does not match session rows')
    return {
        wid: idx
        for idx, wid in enumerate(row_word_ids)
        if wid is not None
    }


def _validate_target_word_ids_absent(targets):
    for item in targets:
        if _extract_target_word_id(item) is not None:
            raise InvalidRewordTarget("Field 'word_id' is not supported for working TSV targets")


def _collect_visual_word_ids(targets):
    expected_by_visual = {}
    for item in targets:
        if 'visual_idx' not in item:
            continue
        wid = _extract_target_word_id(item)
        if wid is None:
            continue
        vis = index_value(item['visual_idx'])
        if vis in expected_by_visual and expected_by_visual[vis] != wid:
            raise InvalidRewordTarget('Contradictory Re-word visual word_id')
        expected_by_visual[vis] = wid
    return expected_by_visual


def _verify_visual_target_word_ids(targets, indices, visuals, row_word_ids):
    if row_word_ids is None:
        _validate_target_word_ids_absent(targets)
        return
    expected_by_visual = _collect_visual_word_ids(targets)
    for idx, vis in zip(indices, visuals):
        expected_wid = expected_by_visual.get(vis)
        if expected_wid is not None and row_word_ids[idx] != expected_wid:
            raise StaleRewordTarget(f'Visual target {vis} no longer belongs to word_id {expected_wid}')


def _selection_word_ids(requested, row_word_ids):
    if row_word_ids is None:
        return ()
    return tuple(row_word_ids[index] for index in requested)


def resolve_selection(rows, headers, targets=None, selected_rows=None, token_orders=None,
                      visual_indices=None, visual_manifest=None, all_rows=False,
                      sentence_field='SentenceSourceIndex', lemma_field=None, row_word_ids=None):
    targets = descriptors(targets)
    keys = row_keys(rows, headers, sentence_field, lemma_field=lemma_field)
    row_lemmas = _manifest_lemmas(rows, headers, lemma_field=lemma_field)
    selected = token_indices(keys, token_orders, list_indices(selected_rows, len(rows)))
    visuals = request_visuals(targets, visual_indices)
    visual_sentences = _visual_sentence_constraints(targets)
    requested = occurrence_indices(targets, keys, row_lemmas=row_lemmas, row_word_ids=row_word_ids)
    requested, visual_keys = resolve_visual_selection(
        keys, requested, selected, visuals, visual_manifest,
        visual_sentences=visual_sentences, targets=targets, row_word_ids=row_word_ids,
    )
    requested = agree(selected, requested)
    if requested is None:
        requested = tuple(range(len(rows))) if all_rows else ()
    return RewordSelection(
        tuple(keys[index] for index in requested),
        tuple(requested),
        visuals,
        visual_keys,
        _selection_word_ids(requested, row_word_ids),
    )


def _verify_visual_constraints(keys, indices, visuals, visual_sentences, targets, row_word_ids):
    if visual_sentences:
        _check_visual_sentences(keys, indices, visuals, visual_sentences)
    if targets:
        _verify_visual_target_word_ids(targets, indices, visuals, row_word_ids)


def resolve_visual_selection(keys, requested, selected, visuals, manifest,
                             visual_sentences=None, targets=None, row_word_ids=None):
    if not visuals:
        return requested, ()
    allowed = requested if requested is not None else selected
    indices = tuple(unique_visual(value, manifest or {}, allowed) for value in visuals)
    _verify_visual_constraints(keys, indices, visuals, visual_sentences, targets, row_word_ids)
    requested = agree(requested, tuple(dict.fromkeys(indices)))
    return requested, tuple((keys[index], visual) for index, visual in zip(indices, visuals))


def _target_occurrence_key(item):
    sentence_idx = index_value(item['sentence_idx'], 1)
    token_order = index_value(item['token_order'])
    target_lemma = _norm_target_lemma(item)
    return (sentence_idx, token_order, target_lemma) if target_lemma else (sentence_idx, token_order)


def _resolve_target_by_word_id(key, wid, keys, row_lemmas, wid_to_idx):
    if wid not in wid_to_idx:
        raise StaleRewordTarget(f'Requested word_id {wid} is absent from the current session')
    idx = wid_to_idx[wid]
    if keys[idx][:2] != (key[0], key[1]):
        raise StaleRewordTarget(f'Target word_id {wid} no longer matches coordinates ({key[0]}, {key[1]})')
    if len(key) == 3 and not _fallback_lemma_matches(key, idx, row_lemmas):
        raise StaleRewordTarget(f'Target word_id {wid} no longer owns lemma {key[2]!r}')
    return idx


def _resolve_target_index(item, exact, by_pair, keys, row_lemmas, wid_to_idx):
    key = _target_occurrence_key(item)
    wid = _extract_target_word_id(item)
    if wid is not None:
        if wid_to_idx is None:
            raise InvalidRewordTarget("Field 'word_id' is not supported for working TSV targets")
        return _resolve_target_by_word_id(key, wid, keys, row_lemmas, wid_to_idx)
    return _resolve_lookup_key(key, exact, by_pair, keys, row_lemmas=row_lemmas)


def occurrence_indices(targets, keys, row_lemmas=None, row_word_ids=None):
    if not targets or descriptor_kind(targets[0]) == 'visual':
        return None
    wid_to_idx = _build_word_id_index(row_word_ids, len(keys))
    exact = {key: index for index, key in enumerate(keys)}
    by_pair = {}
    for index, key in enumerate(keys):
        by_pair.setdefault((key[0], key[1]), []).append(index)
    return tuple(
        dict.fromkeys(
            _resolve_target_index(item, exact, by_pair, keys, row_lemmas, wid_to_idx)
            for item in targets
        )
    )


def _is_unique_pair_fallback(item, matches, keys):
    return len(item) == 3 and len(matches) == 1 and len(keys[matches[0]]) == 2


def _fallback_lemma_matches(item, idx, row_lemmas):
    if row_lemmas is None or idx >= len(row_lemmas) or not row_lemmas[idx]:
        return True
    return row_lemmas[idx] == item[2]


def _lookup_fallback_index(item, matches, keys, row_lemmas=None):
    if _is_unique_pair_fallback(item, matches, keys) and _fallback_lemma_matches(item, matches[0], row_lemmas):
        return matches[0]
    if len(item) == 2 and len(matches) > 1:
        raise InvalidRewordTarget('Ambiguous shared occurrence target requires target_lemma or explicit row selection')
    raise InvalidRewordTarget('Requested occurrence absent from the session manifest')


def _resolve_lookup_key(item, exact, by_pair, keys, row_lemmas=None):
    if item in exact:
        return exact[item]
    return _lookup_fallback_index(item, by_pair.get((item[0], item[1]), ()), keys, row_lemmas=row_lemmas)


def lookup_occurrences(wanted, keys, row_lemmas=None):
    exact = {key: index for index, key in enumerate(keys)}
    by_pair = {}
    for index, key in enumerate(keys):
        by_pair.setdefault((key[0], key[1]), []).append(index)
    return tuple(
        dict.fromkeys(
            _resolve_lookup_key(item, exact, by_pair, keys, row_lemmas=row_lemmas)
            for item in wanted
        )
    )


def agree(first, second):
    if first is not None and second is not None and set(first) != set(second):
        raise InvalidRewordTarget('Contradictory Re-word selectors')
    return second if second is not None else first


def sentence_offsets(sentences, source_text, tokenize):
    offsets, cursor, total = {}, 0, 0
    for sentence, text in sorted(sentences.items()):
        start = source_text.find(text, cursor)
        if not text or start < 0:
            raise ValueError('Coordinate alignment violation: source sentence absent from session text')
        total += len(tokenize(source_text[cursor:start]))
        offsets[sentence] = total
        total += len(tokenize(text))
        cursor = start + len(text)
    return offsets


def row_forms(row, headers, lemma_field, quotation_field, article_forms):
    lemma = str(row[headers.index(lemma_field)]).strip().lower()
    quotation = str(row[headers.index(quotation_field)]) if quotation_field in headers else ''
    forms = {lemma, *(part.strip().lower() for part in quotation.split(','))}
    if lemma == 'der':
        forms.update(article_forms)
    return forms


def visual_manifest(rows, headers, source_text, tokenize, sentence_field='SentenceSourceIndex',
                    source_field='SentenceSource', lemma_field='WordSource', quotation_field='Quotation',
                    article_forms=()):
    keys = row_keys(rows, headers, sentence_field, lemma_field=lemma_field)
    sentences = source_sentences(rows, headers, keys, source_field, lemma_field, source_text)
    offsets = sentence_offsets(sentences, source_text, tokenize)
    positions = {sentence: visual_word_positions(tokenize(text)) for sentence, text in sentences.items()}
    result = {}
    for index, (key, row) in enumerate(zip(keys, rows)):
        forms = row_forms(row, headers, lemma_field, quotation_field, article_forms)
        add_visual_row(result, positions[key[0]], forms, offsets[key[0]], index)
    return result


def source_sentences(rows, headers, keys, source_field, lemma_field, source_text):
    if not source_text or source_field not in headers or lemma_field not in headers:
        raise ValueError('Coordinate alignment violation: missing authoritative source manifest')
    source_col = headers.index(source_field)
    sentences = {}
    for key, row in zip(keys, rows):
        text = str(row[source_col])
        if key[0] in sentences and sentences[key[0]] != text:
            raise ValueError('Coordinate alignment violation: conflicting source sentences')
        sentences[key[0]] = text
    return sentences


def visual_word_positions(tokens):
    result = {}
    for token in tokens:
        if token.get('is_word'):
            form = token.get('lower_clean', token['text'].lower())
            result.setdefault(form, []).append(token['visual_idx'])
    return result


def add_visual_row(result, positions, forms, offset, index):
    for form in forms:
        for visual in positions.get(form, ()):
            result.setdefault(offset + visual, []).append(index)


def provider_rows(original_rows, original_headers, updated_rows, updated_headers,
                  sentence_field='SentenceSourceIndex', lemma_field=None):
    validate_provider_columns(updated_rows, updated_headers)
    original = row_keys(original_rows, original_headers, sentence_field, lemma_field=lemma_field)
    updated = row_keys(updated_rows, updated_headers, sentence_field, lemma_field=lemma_field)
    if set(original) != set(updated):
        raise InvalidRewordTarget('Provider changed the occurrence manifest')
    if not set(original_headers).issubset(updated_headers):
        raise InvalidRewordTarget('Provider removed required columns')
    return dict(zip(updated, updated_rows))


def validate_provider_columns(rows, headers):
    if len(set(headers)) != len(headers):
        raise InvalidRewordTarget('Duplicate provider columns')
    if any(len(row) != len(headers) for row in rows):
        raise InvalidRewordTarget('Incomplete provider result row')


def _raise_unfinished_fast_provider(values):
    err_obj = getattr(values, 'error', None)
    if isinstance(err_obj, Exception):
        envelope = getattr(err_obj, 'envelope', None)
        if isinstance(envelope, dict) and envelope:
            raise err_obj
    envelope = getattr(values, 'envelope', None)
    exc = InvalidRewordTarget('Fast provider returned an incomplete translation batch')
    if isinstance(envelope, dict) and envelope:
        exc.envelope = dict(envelope)
    raise exc


def fast_provider_results(lemmas, values):
    if not isinstance(values, dict) or set(values) != set(lemmas):
        raise InvalidRewordTarget('Fast provider changed the requested lemma batch')
    if any(not isinstance(value, str) or is_unfinished_translation(value) for value in values.values()):
        _raise_unfinished_fast_provider(values)
    return values


def _change_for_key(changes, key):
    if key in changes:
        return changes[key]
    if len(key) == 2:
        return next((patch for c_key, patch in changes.items() if len(c_key) == 3 and c_key[:2] == key), {})
    return {}


def merge_changes(rows, headers, changes, sentence_field='SentenceSourceIndex', lemma_field=None):
    keys = row_keys(rows, headers, sentence_field, lemma_field=lemma_field)
    lookup_occurrences(list(changes), keys)
    columns = list(dict.fromkeys([*headers, *(name for patch in changes.values() for name in patch)]))
    result = []
    for key, row in zip(keys, rows):
        values = dict(zip(headers, row))
        values.update(_change_for_key(changes, key))
        result.append([values.get(name, '') for name in columns])
    return columns, result


def provider_changes(rows, headers, output, output_headers, selection, roles, produced=None):
    """HTTP owns explicit output keys; full-TSV producers own deltas and their target."""
    changes = {}
    for index, key in zip(selection.rows, selection.keys):
        before, after = dict(zip(headers, rows[index])), dict(zip(output_headers, output[key]))
        fields = produced[index] if produced is not None else None
        changes[key] = provider_values(before, after, roles, fields)
    return changes


def provider_values(before, after, roles, fields):
    excluded = {'TokenOrder', 'token_order', 'word_provenance',
                roles.get('sentence_index', 'SentenceSourceIndex'),
                roles.get('sentence', 'SentenceSource')}
    if fields is None:
        target = roles.get('word_translation', 'WordDestination')
        fields = {
            name for name, value in after.items() if name == target or before.get(name) != value}
    values = {name: after[name] for name in fields - excluded
              if name.lower().replace('_', '') not in ('extrafields', 'occurrencedata')}
    return dict(values, word_provenance='live:intellifiller')


def http_provider_fields(items, requested):
    """Reject incomplete/duplicate HTTP batches before modifying scratch storage."""
    validate_http_items(items)
    indices = [index_value(item.get('row_id')) for item in items]
    if len(set(indices)) != len(indices) or set(indices) != set(requested):
        raise InvalidRewordTarget('Provider changed the requested row batch')
    metadata = {'row_id', 'status', 'zid', 'trace_id'}
    return {index: set(item) - metadata for index, item in zip(indices, items)}


def validate_http_items(items):
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise InvalidRewordTarget('Provider rows must be a list of objects')


def occurrence_changes(occurrences, values, identity, selection, roles, owned_visuals):
    """Replace only produced facts, retaining current facts at every other scope."""
    validate_occurrences(occurrences, owned_visuals)
    patch = occurrence_values(values, roles)
    targets = [str(visual) for key, visual in selection.visual_keys if key == identity]
    if not selection.visuals:
        targets = list(occurrences)
    result = {visual: dict(entry) for visual, entry in occurrences.items()}
    for visual in targets:
        result[visual] = dict(result.get(visual, {}), **patch)
    return result


def validate_occurrences(occurrences, owned_visuals):
    if not isinstance(occurrences, dict):
        raise InvalidRewordTarget('Malformed contextual occurrence facts')
    if any(index_value(visual) not in owned_visuals or not isinstance(entry, dict)
           for visual, entry in occurrences.items()):
        raise InvalidRewordTarget('Contextual facts contradict the authoritative source manifest')


def occurrence_values(values, roles):
    fields = {'worddestination': 'trans', 'wordsourcepos': 'pos', 'pos': 'pos',
              'wordsourcemorphologyai': 'morph', 'morphologyai': 'morph', 'morphology': 'morph',
              roles.get('word_translation', 'WordDestination'): 'trans',
              roles.get('pos', 'WordSourcePOS'): 'pos',
              roles.get('morphology', 'WordSourceMorphologyAI'): 'morph'}
    fields = {name.lower().replace('_', ''): field for name, field in fields.items()}
    return {fields[name.lower().replace('_', '')]: value for name, value in values.items()
            if name.lower().replace('_', '') in fields}


def project_occurrences(occurrences):
    """Read-only, ordered distinct display values; never used to build a write."""
    result = {}
    entries = [value for _, value in sorted(occurrences.items(), key=lambda item: index_value(item[0]))]
    for field, delimiter in [('trans', ', '), ('pos', ', '), ('morph', '; ')]:
        values = [entry[field] for entry in entries if entry.get(field)]
        result[field] = delimiter.join(dict.fromkeys(values))
    return result


def project_provenances(rows, headers, provenances, sentence_field='SentenceSourceIndex', lemma_field=None):
    keys = row_keys(rows, headers, sentence_field, lemma_field=lemma_field)
    return {tuple(map(str, key)): provenances.get(index, provenances.get(str(index)))
            for index, key in enumerate(keys)}


def _row_occurrence_projection(occurrences, key):
    str_key = tuple(map(str, key))
    entry = occurrences.get(str_key)
    if entry is None and len(str_key) > 2:
        entry = occurrences.get((str_key[0], str_key[1]))
    return project_occurrences(entry or {})


def project_rows(rows, headers, fields, occurrences, sentence_field='SentenceSourceIndex', lemma_field=None):
    if not occurrences:
        return [list(row) for row in rows]
    keys = row_keys(rows, headers, sentence_field, lemma_field=lemma_field)
    result = []
    for key, row in zip(keys, rows):
        values = dict(zip(headers, row))
        projection = _row_occurrence_projection(occurrences, key)
        values.update({fields[field]: value for field, value in projection.items()
                       if value})
        result.append([values.get(name, '') for name in headers])
    return result


def manifest_occurrence_targets(manifest_rows, manifest_headers, selected_rows,
                                sentence_field='SentenceSourceIndex', lemma_field=None):
    """Convert visual row indices into immutable occurrence descriptors."""
    keys = row_keys(manifest_rows, manifest_headers, sentence_field, lemma_field=lemma_field)
    indices = list_indices(selected_rows, len(manifest_rows))
    return tuple(_key_descriptor(keys[index]) for index in indices)


def export_explicit_targets(keys, targets=None, visual_indices=None, visual_manifest=None,
                            row_lemmas=None, row_word_ids=None):
    """Resolve explicit occurrence or visual target descriptors against restored session keys."""
    target_list = descriptors(targets)
    visuals = request_visuals(target_list, visual_indices)
    visual_sentences = _visual_sentence_constraints(target_list)
    requested = occurrence_indices(target_list, keys, row_lemmas=row_lemmas, row_word_ids=row_word_ids)
    if visuals:
        requested, _ = resolve_visual_selection(
            keys, requested, None, visuals, visual_manifest,
            visual_sentences=visual_sentences, targets=target_list, row_word_ids=row_word_ids,
        )
    return requested


def export_manifest_indices(keys, selected_rows, rendered_manifest, sentence_field,
                            allow_unmapped_indices, lemma_field=None, row_lemmas=None):
    """Resolve visual selected_rows via an authoritative rendered manifest or unmapped check."""
    if rendered_manifest is not None:
        m_headers, m_rows = rendered_manifest
        m_targets = manifest_occurrence_targets(
            m_rows, m_headers, selected_rows, sentence_field, lemma_field=lemma_field
        )
        return occurrence_indices(list(m_targets), keys, row_lemmas=row_lemmas)
    indices = list_indices(selected_rows, len(keys))
    if indices and not allow_unmapped_indices:
        raise InvalidRewordTarget(
            'Explicit export selection requires occurrence coordinates or an authoritative manifest')
    return indices


def export_token_indices(keys, token_orders):
    """Resolve explicit token_orders for export; empty list resolves to () rather than None."""
    orders = coordinate_list(token_orders, 'Token orders')
    if not orders:
        return ()
    return token_indices(keys, token_orders, None)


def _empty_explicit_export(selected_rows, token_orders):
    if selected_rows or token_orders:
        raise InvalidRewordTarget('Contradictory export selectors')
    return ()


def resolve_export_selection(rows, headers, targets=None, selected_rows=None, token_orders=None,
                             visual_indices=None, visual_manifest=None, rendered_manifest=None,
                             sentence_field='SentenceSourceIndex', allow_unmapped_indices=False,
                             lemma_field=None, row_word_ids=None):
    """Resolve explicit export selectors to immutable DB row indices, or None for implicit mode.

    Authoritative occurrence or visual targets take precedence over legacy visual row and
    sentence-less token_order fields sent alongside them. An explicit empty list (e.g.
    ``selected_rows=[]`` or ``token_orders=[]``) resolves to ``()`` rather than ``None`` so
    callers never silently fall back to persisted ``DeskSelected`` rows when explicitly passing
    zero selections. Pass ``None`` for implicit persisted selection mode.
    """
    keys = row_keys(rows, headers, sentence_field, lemma_field=lemma_field)
    row_lemmas = _manifest_lemmas(rows, headers, lemma_field=lemma_field)
    requested = export_explicit_targets(
        keys, targets, visual_indices, visual_manifest,
        row_lemmas=row_lemmas, row_word_ids=row_word_ids,
    )
    if requested is not None:
        return requested
    if targets is not None or visual_indices is not None:
        return _empty_explicit_export(selected_rows, token_orders)
    if selected_rows is not None:
        return export_manifest_indices(
            keys, selected_rows, rendered_manifest, sentence_field, allow_unmapped_indices,
            lemma_field=lemma_field, row_lemmas=row_lemmas,
        )
    if token_orders is not None:
        return export_token_indices(keys, token_orders)
    return None
