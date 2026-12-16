"""Structured IntelliFiller dispatch and complete-batch validation; no file protocol."""
import logging
import kardenwort_reword as reword
from kardenwort_grammar import normalize_gender_code
from kardenwort_secrets import resolve_secret


logger = logging.getLogger(__name__)


class EnrichmentFailure(reword.InvalidRewordTarget):
    """Carry provider evidence inward without exposing its raw text in logs."""
    def __init__(self, envelope):
        super().__init__('IntelliFiller structured request failed')
        self.envelope = envelope if isinstance(envelope, dict) else {}


def provider_options(config, base_dir=None):
    options = {key: config.get('intellifiller', key, fallback=None)
               for key in ('model', 'base_url', 'prompt_template')}
    options['api_key'] = resolve_secret(config, 'intellifiller', 'api_key', base_dir=base_dir) or None
    temperature = config.get('intellifiller', 'temperature', fallback=None)
    options['temperature'] = float(temperature) if temperature else None
    options['timeout'] = config.getfloat('timeouts', 'intellifiller_timeout', fallback=120)
    return options


DEFAULT_INTELLIFILLER_BATCH_SIZE = 25
MAX_INTELLIFILLER_BATCH_SIZE = 25
_METADATA_FIELDS = frozenset({'row_id', 'status', 'zid', 'trace_id'})


def resolve_intellifiller_batch_size(config) -> int:
    """Resolve bounded safe IntelliFiller batch size below output-token truncation thresholds."""
    raw = DEFAULT_INTELLIFILLER_BATCH_SIZE
    if config is not None and hasattr(config, 'getint'):
        raw = config.getint('settings', 'intellifiller_batch_size', fallback=DEFAULT_INTELLIFILLER_BATCH_SIZE)
    parsed = int(raw)
    clamped = max(1, min(parsed, MAX_INTELLIFILLER_BATCH_SIZE))
    if clamped != parsed:
        logger.warning(
            'Clamping settings.intellifiller_batch_size from %s to %s (valid range 1..%s)',
            parsed,
            clamped,
            MAX_INTELLIFILLER_BATCH_SIZE,
        )
    return clamped


def _validate_subset_identities(requested_ids, returned_ids):
    if len(set(returned_ids)) != len(returned_ids):
        raise reword.InvalidRewordTarget('Provider changed the requested row batch')
    if not set(returned_ids).issubset(requested_ids):
        raise reword.InvalidRewordTarget('Provider changed the requested row batch')


def _trailing_missing_rows(chunk_rows, items):
    reword.validate_http_items(items)
    requested_ids = [reword.index_value(row['row_id']) for row in chunk_rows]
    returned_ids = [reword.index_value(item.get('row_id')) for item in items]
    _validate_subset_identities(requested_ids, returned_ids)
    if len(returned_ids) == len(requested_ids):
        return []
    if len(chunk_rows) <= 1 or not returned_ids:
        raise reword.InvalidRewordTarget('Provider changed the requested row batch')
    if set(returned_ids) != set(requested_ids[:len(returned_ids)]):
        raise reword.InvalidRewordTarget('Provider changed the requested row batch')
    return list(chunk_rows[len(returned_ids):])


def _validated_chunk_patches(items, chunk_rows, roles=None):
    originals = {reword.index_value(row['row_id']): row for row in chunk_rows}
    patches = {}
    for item in items:
        idx = reword.index_value(item['row_id'])
        patches[idx] = checked_fields(item, originals[idx], set(item) - _METADATA_FIELDS, roles=roles)
    return patches


def _retry_truncated_rows(missing_rows, send_chunk, roles=None):
    if len(missing_rows) <= 1:
        return _request_chunk_with_split(missing_rows, send_chunk, roles=roles)
    mid = len(missing_rows) // 2
    combined = _request_chunk_with_split(missing_rows[:mid], send_chunk, roles=roles)
    combined.update(_request_chunk_with_split(missing_rows[mid:], send_chunk, roles=roles))
    return combined


def _request_chunk_with_split(chunk_rows, send_chunk, roles=None):
    items = send_chunk(chunk_rows)
    missing_rows = _trailing_missing_rows(chunk_rows, items)
    patches = _validated_chunk_patches(items, chunk_rows, roles=roles)
    if missing_rows:
        patches.update(_retry_truncated_rows(missing_rows, send_chunk, roles=roles))
    return patches


def execute_chunked_batch(rows, batch_size, send_chunk, roles=None):
    """Execute structured enrichment in bounded chunks, splitting and retrying truncated tails."""
    if not rows:
        return {}
    size = max(1, int(batch_size))
    patches = {}
    for start in range(0, len(rows), size):
        patches.update(_request_chunk_with_split(rows[start:start + size], send_chunk, roles=roles))
    return patches


def request_batch(rows, prompt, language, config, query, zid=None, trace_id=None, roles=None, base_dir=None):
    url = config.get('services', 'intellifiller_server_url', fallback='').strip()
    if not url:
        raise EnrichmentFailure({'diagnostic_kind': 'configuration'})
    options = provider_options(config, base_dir=base_dir)

    def _send_chunk(chunk_rows):
        response = query(rows=chunk_rows, prompt=prompt, language=language, server_url=url,
                         zid=zid, trace_id=trace_id, diagnostics=True, **options)
        if not isinstance(response, dict) or response.get('status') != 'success':
            raise EnrichmentFailure(response)
        return response.get('enriched_rows')

    return execute_chunked_batch(rows, resolve_intellifiller_batch_size(config), _send_chunk, roles=roles)


def _norm_col(name):
    return str(name or '').strip().lower().replace('_', '')


def _role_translation_cols(roles):
    base = {'worddestination'}
    col = (roles or {}).get('word_translation')
    return base | {_norm_col(col)} if col else base


def _role_gender_cols(roles):
    base = {'gender', 'wordsourcegender'}
    col = (roles or {}).get('gender')
    return base | {_norm_col(col)} if col else base


def _role_identity_fields(roles):
    base = {'tokenorder', 'sentencesourceindex', 'sentenceindex'}
    col = (roles or {}).get('sentence_index')
    return base | {_norm_col(col)} if col else base


def _identity_text(value):
    return '' if value is None else str(value)


def _original_identity_map(original):
    return {_norm_col(name): _identity_text(val) for name, val in (original or {}).items()}


def _assert_unchanged_identity(result, original, roles):
    identity_cols = _role_identity_fields(roles)
    orig_by_norm = _original_identity_map(original)
    for name, value in result.items():
        norm = _norm_col(name)
        if norm in identity_cols and _identity_text(value) != orig_by_norm.get(norm, ''):
            raise reword.InvalidRewordTarget('IntelliFiller changed occurrence identity')


def checked_fields(item, original, fields, roles=None):
    if not fields:
        raise reword.InvalidRewordTarget('IntelliFiller returned no produced fields')
    if item.get('status') in ('error', 'failed'):
        raise reword.InvalidRewordTarget('IntelliFiller returned a failed row')
    result = {name: checked_value(name, item[name], roles=roles) for name in fields}
    _assert_unchanged_identity(result, original, roles)
    return result


def checked_value(name, value, roles=None):
    if value is None:
        value = ''
    elif not isinstance(value, str):
        raise reword.InvalidRewordTarget('IntelliFiller field must be text or null')
    norm = _norm_col(name)
    if norm in _role_translation_cols(roles) and invalid_translation(value):
        raise reword.InvalidRewordTarget('IntelliFiller returned an empty or failed translation')
    if norm in _role_gender_cols(roles):
        return normalized_gender(value)
    return value


def invalid_translation(value):
    return reword.is_unfinished_translation(value)


def normalized_gender(value):
    return normalize_gender_code(value) or ''


PROMPT_TARGET_ROLES = {
    'ipa_extraction': ('ipa', 'WordSourceIPA'),
    'lemma_extraction': ('pos', 'WordSourcePOS'),
}

MULTI_FIELD_ROLES = (
    ('word_translation', 'WordDestination'),
    ('ipa', 'WordSourceIPA'),
    ('morphology', 'WordSourceMorphologyAI'),
)


def target_column(roles, prompt=''):
    """Resolve the configured primary target column for ordinary (reprocess=False) eligibility."""
    key = str(prompt or '').strip().lower().replace(' ', '_').replace('-', '_')
    role, default = PROMPT_TARGET_ROLES.get(key, ('word_translation', 'WordDestination'))
    return (roles or {}).get(role, default)


def _multi_field_candidates(roles):
    role_map = roles or {}
    return tuple(dict.fromkeys(role_map.get(role, default) for role, default in MULTI_FIELD_ROLES))


def target_columns(roles, prompt='', headers=None):
    """Resolve all configured target columns for ordinary (reprocess=False) eligibility."""
    key = str(prompt or '').strip().lower().replace(' ', '_').replace('-', '_')
    if key in PROMPT_TARGET_ROLES:
        return (target_column(roles, prompt),)
    candidates = _multi_field_candidates(roles)
    if headers is None:
        return candidates
    header_set = set(headers)
    present = tuple(col for col in candidates if col in header_set)
    return present or (target_column(roles, prompt),)


def _column_needs_enrichment(row, headers, column):
    if column not in headers:
        return True
    index = headers.index(column)
    value = row[index] if index < len(row) else ''
    return reword.is_unfinished_translation(value)


def row_needs_enrichment(row, headers, column):
    if isinstance(column, (tuple, list)):
        return any(_column_needs_enrichment(row, headers, col) for col in column)
    return _column_needs_enrichment(row, headers, column)


def _filtered_visuals(selection, retained_keys):
    if not selection.visual_keys:
        return (), ()
    visual_keys = tuple((key, visual) for key, visual in selection.visual_keys if key in retained_keys)
    visuals = tuple(dict.fromkeys(visual for _, visual in visual_keys))
    return visuals, visual_keys


def eligible_selection(rows, headers, selection, roles, prompt='', reprocess=False):
    """Filter selection rows, keys, and visuals in lockstep before provider dispatch."""
    if reprocess:
        return selection
    columns = target_columns(roles, prompt, headers)
    kept = [(index, key) for index, key in zip(selection.rows, selection.keys)
            if row_needs_enrichment(rows[index], headers, columns)]
    keys = tuple(key for _, key in kept)
    indices = tuple(index for index, _ in kept)
    visuals, visual_keys = _filtered_visuals(selection, set(keys))
    return reword.RewordSelection(keys, indices, visuals, visual_keys)


def enrich_rows(
    rows, headers, selection, language, prompt, config, query, zid=None, trace_id=None, roles=None, base_dir=None,
):
    batch = [dict(zip(headers, rows[index]), row_id=index) for index in selection.rows]
    patches = request_batch(batch, prompt, language, config, query, zid, trace_id, roles=roles, base_dir=base_dir)
    changes = {key: patches[index] for index, key in zip(selection.rows, selection.keys)}
    sentence_field = (roles or {}).get('sentence_index', 'SentenceSourceIndex')
    lemma_field = (roles or {}).get('lemma')
    columns, output = reword.merge_changes(
        rows, headers, changes, sentence_field=sentence_field, lemma_field=lemma_field
    )
    return columns, output, {index: set(patch) for index, patch in patches.items()}


IDENTITY_COLUMNS = frozenset({
    'row_id',
    'TokenOrder',
    'token_order',
    'SentenceSourceIndex',
    'sentence_index',
    'DeskSelected',
})


def _identity_columns(roles):
    role_map = roles or {}
    extra = {role_map[name] for name in ('sentence_index', 'selected') if role_map.get(name)}
    return IDENTITY_COLUMNS | extra


def _row_dict(headers, row, row_id):
    values = {name: (row[col] if col < len(row) else '') for col, name in enumerate(headers)}
    values['row_id'] = row_id
    return values


def canonical_batch(scratch, headers, selection):
    """Build normalized 0..N-1 batch rows for shared structured provider dispatch."""
    return [_row_dict(headers, scratch[index], pos) for pos, index in enumerate(selection.rows)]


def _canonical_row_key(row, identity_cols):
    return tuple((name, str(row[name])) for name in sorted(row) if name not in identity_cols)


def _semantic_role_key(roles):
    return tuple(sorted((str(k), str(v)) for k, v in (roles or {}).items() if str(k) != 'selected'))


def progressive_request_key(batch, prompt, source_language, target_language, config, roles=None, base_dir=None):
    """Build an immutable equivalence key covering all meaning-affecting request inputs."""
    url = config.get('services', 'intellifiller_server_url', fallback='').strip()
    opts = provider_options(config, base_dir=base_dir)
    provider_key = (
        url,
        opts['model'],
        opts['base_url'],
        opts['api_key'],
        opts['prompt_template'],
        opts['temperature'],
    )
    identity_cols = _identity_columns(roles)
    rows_key = tuple(_canonical_row_key(row, identity_cols) for row in batch)
    return (
        provider_key,
        str(prompt or '').strip(),
        str(source_language or '').strip().lower(),
        str(target_language or '').strip().lower(),
        _semantic_role_key(roles),
        rows_key,
    )


def subscriber_changes(selection, roles, patches_by_pos, sanitize=None):
    """Map validated canonical batch patches onto one subscriber's exact occurrence keys."""
    if len(patches_by_pos) != len(selection.keys):
        raise reword.InvalidRewordTarget('Shared enrichment batch size does not match subscriber selection')
    changes = {}
    for pos, key in enumerate(selection.keys):
        if pos not in patches_by_pos:
            raise reword.InvalidRewordTarget('Shared enrichment batch omitted a subscriber position')
        raw_patch = patches_by_pos[pos]
        cleaned = {name: (sanitize(value) if sanitize else value) for name, value in raw_patch.items()}
        changes[key] = reword.provider_values({}, cleaned, roles, set(cleaned))
    return changes
